"""Public field discovery uses generated map fragments and no external service."""

import http.client
import io
import math
import re
from unittest.mock import Mock

import pytest

from exais_football import field_lookup
from exais_football.service import CatalogError


def pitch_tags(name="Town Field", sport="american_football", leisure="pitch"):
    return (
        f'<tag k="leisure" v="{leisure}"/><tag k="sport" v="{sport}"/>'
        f'<tag k="name" v="{name}"/><tag k="addr:city" v="Town"/>'
    )


def way(tags):
    return (
        '<way id="10"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/>'
        + tags
        + "</way>"
    )


def map_data(*features):
    corners = [
        (35 - 0.0005, -101 - 0.00025),
        (35 + 0.0005, -101 - 0.00025),
        (35 + 0.0005, -101 + 0.00025),
        (35 - 0.0005, -101 + 0.00025),
    ]
    nodes = [f'<node id="{i}" lat="{lat}" lon="{lon}"/>' for i, (lat, lon) in enumerate(corners, 1)]
    return ("<osm>" + "".join(nodes) + "".join(features) + "</osm>").encode()


def discover(monkeypatch, data, latitude=35.0, longitude=-101.0):
    monkeypatch.setattr(field_lookup, "_fetch", lambda bounds: data)
    return field_lookup.discover_mapped_fields(latitude, longitude)


def test_named_public_pitch_center_comes_from_geometry(monkeypatch):
    (result,) = discover(monkeypatch, map_data(way(pitch_tags())), 35.0001, -101.0003)
    assert result["latitude"] == pytest.approx(35)
    assert result["longitude"] == pytest.approx(-101)
    assert result["source_url"] == "https://www.openstreetmap.org/way/10"
    assert result["name"] == "Town Field" and result["locality"] == "Town"
    assert 60 <= result["radius_m"] <= 90


def test_overlapping_named_fields_are_both_returned(monkeypatch):
    node = '<node id="20" lat="35.0001" lon="-101">'
    result = discover(
        monkeypatch,
        map_data(
            way(pitch_tags()),
            node + pitch_tags("Practice Field", "rugby;american_football") + "</node>",
        ),
    )
    assert {r["source_url"] for r in result} == {
        "https://www.openstreetmap.org/node/20",
        "https://www.openstreetmap.org/way/10",
    }


def test_no_guess_from_schools_soccer_unnamed_or_distant_pitches(monkeypatch):
    distant = '<node id="20" lat="35.003" lon="-101">' + pitch_tags() + "</node>"
    result = discover(
        monkeypatch,
        map_data(
            way(pitch_tags("")),
            way(pitch_tags("Football club", "soccer")),
            way(pitch_tags("North High", leisure="stadium")),
            distant,
        ),
    )
    assert result == []


def test_overlapping_unnamed_pitch_prevents_unique_named_match(monkeypatch):
    neighbor = '<node id="20" lat="35.0001" lon="-101">' + pitch_tags("") + "</node>"
    assert discover(monkeypatch, map_data(way(pitch_tags()), neighbor)) == []


@pytest.mark.parametrize(
    "data",
    [
        b"<html>error</html>",
        b"not XML",
        b"<osm><error>Too many objects</error></osm>",
        b"<!DOCTYPE osm><osm/>",
        b'<osm><node id="1" lat="nan" lon="1"/></osm>',
    ],
)
def test_invalid_responses_are_reported_as_unavailable(monkeypatch, data):
    with pytest.raises(CatalogError) as exc:
        discover(monkeypatch, data)
    assert exc.value.code == "field_lookup_unavailable" and exc.value.status == 503


class Response(io.BytesIO):
    def __init__(self, body, status=200, length=None):
        super().__init__(body)
        self.status, self.length = status, length

    def getheader(self, key):
        assert key == "Content-Length"
        return self.length


def connection(monkeypatch, response):
    conn = Mock()
    conn.getresponse.return_value = response
    factory = Mock(return_value=conn)
    monkeypatch.setattr(field_lookup.http.client, "HTTPSConnection", factory)
    return factory, conn


def test_lookup_sends_only_bbox_to_fixed_host(monkeypatch):
    factory, conn = connection(monkeypatch, Response(b"<osm/>"))
    assert field_lookup.discover_mapped_fields(35, -101) == []
    factory.assert_called_once_with("api.openstreetmap.org", timeout=field_lookup.TIMEOUT_SECONDS)
    method, path = conn.request.call_args.args
    assert method == "GET"
    assert re.fullmatch(r"/api/0.6/map\?bbox=[\d.,-]+", path)
    west, south, east, north = map(float, path.split("=")[1].split(","))
    assert west < -101 < east and south < 35 < north
    assert east - west < 0.01 and north - south < 0.01
    conn.close.assert_called_once()


@pytest.mark.parametrize(
    "response",
    [
        Response(b"", 302),
        Response(b"", 429),
        Response(b"", length="300000000"),
        Response(b"x" * 17),
    ],
)
def test_transport_is_bounded_including_unknown_length(monkeypatch, response):
    monkeypatch.setattr(field_lookup, "MAX_BYTES", 16)
    _, conn = connection(monkeypatch, response)
    with pytest.raises(CatalogError) as exc:
        field_lookup.discover_mapped_fields(35, -101)
    assert exc.value.status == 503
    conn.close.assert_called_once()


@pytest.mark.parametrize("error", [TimeoutError(), OSError(), http.client.RemoteDisconnected()])
def test_network_failure_is_recoverable(monkeypatch, error):
    _, conn = connection(monkeypatch, Response(b""))
    conn.request.side_effect = error
    with pytest.raises(CatalogError) as exc:
        field_lookup.discover_mapped_fields(35, -101)
    assert exc.value.code == "field_lookup_unavailable"
    conn.close.assert_called_once()


@pytest.mark.parametrize("coords", [(math.nan, 0), (0, -180), (0, 181), (90, 0)])
def test_unsupported_bounds_never_leave_the_app(monkeypatch, coords):
    fetch = Mock()
    monkeypatch.setattr(field_lookup, "_fetch", fetch)
    with pytest.raises(CatalogError):
        field_lookup.discover_mapped_fields(*coords)
    fetch.assert_not_called()
