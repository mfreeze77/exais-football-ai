"""On-demand lookup of named American-football pitches in public OpenStreetMap data."""

import http.client
import math
import time
import xml.etree.ElementTree as ET
from contextlib import closing

from .field_locations import EARTH_RADIUS_M, distance_m
from .service import CatalogError

MAP_HOST = "api.openstreetmap.org"
MAX_BYTES = 2 * 1024**2
TIMEOUT_SECONDS = 8
MAX_MATCH_METERS = 90


def _unavailable():
    return CatalogError(
        "field_lookup_unavailable", "Public field lookup is unavailable for this location.", 503
    )


def _bbox(latitude, longitude):
    if not math.isfinite(latitude) or not math.isfinite(longitude) or abs(latitude) > 85:
        raise _unavailable()
    # A way is returned if one of its vertices is inside the requested area.
    dy = math.degrees(180 / EARTH_RADIUS_M)
    dx = dy / math.cos(math.radians(latitude))
    edges = (longitude - dx, latitude - dy, longitude + dx, latitude + dy)
    if edges[0] < -180 or edges[2] > 180:
        raise _unavailable()
    return ",".join(f"{edge:.7f}" for edge in edges)


def _fetch(bounds):
    deadline = time.monotonic() + TIMEOUT_SECONDS
    # A fixed TLS origin and request path prevent redirection to any other host.
    with closing(http.client.HTTPSConnection(MAP_HOST, timeout=TIMEOUT_SECONDS)) as connection:
        connection.request(
            "GET",
            "/api/0.6/map?bbox=" + bounds,
            headers={
                "Accept": "application/xml",
                "User-Agent": "EXAIS-Football/0.1 (field lookup)",
            },
        )
        with connection.getresponse() as response:
            length_header = response.getheader("Content-Length")
            length = None if length_header is None else int(length_header)
            if response.status != 200 or (length is not None and not 0 <= length <= MAX_BYTES):
                raise _unavailable()
            data = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _unavailable()
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)
                part = response.read1(min(65536, MAX_BYTES + 1 - len(data)))
                if not part:
                    if length is not None and len(data) != length:
                        raise _unavailable()
                    return bytes(data)
                data.extend(part)
                if len(data) > MAX_BYTES:
                    raise _unavailable()


def _pitch_center(element, nodes):
    if element.tag == "node":
        return nodes[element.attrib["id"]], MAX_MATCH_METERS
    refs = [ref.get("ref") for ref in element.findall("nd")]
    if len(refs) < 4 or refs[0] != refs[-1]:
        return None
    latitudes, longitudes = zip(*(nodes[ref] for ref in refs), strict=True)
    low = min(latitudes), min(longitudes)
    high = max(latitudes), max(longitudes)
    diagonal = distance_m(*low, *high)
    if not 15 <= diagonal <= 190:
        return None
    center = (low[0] + high[0]) / 2, (low[1] + high[1]) / 2
    return center, min(MAX_MATCH_METERS, math.ceil(diagonal / 2 + 25))


def _parse(data, camera):
    xml = data.decode("utf-8-sig")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise _unavailable()
    root = ET.fromstring(xml)
    if root.tag != "osm" or root.find("error") is not None:
        raise _unavailable()
    nodes = {}
    for element in root.findall("node"):
        lat, lon = float(element.attrib["lat"]), float(element.attrib["lon"])
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise _unavailable()
        nodes[element.attrib["id"]] = (lat, lon)
    matches = []
    for element in root:
        if element.tag not in {"node", "way"}:
            continue
        tags = {tag.get("k"): tag.get("v", "") for tag in element.findall("tag")}
        name = (tags.get("name") or tags.get("name:en") or "").strip()
        sports = {s.strip() for s in tags.get("sport", "").split(";")}
        if tags.get("leisure") != "pitch" or "american_football" not in sports:
            continue
        geometry = _pitch_center(element, nodes)
        if geometry is None:
            continue
        center, radius = geometry
        if distance_m(*camera, *center) > radius:
            continue
        osm_id = element.attrib["id"]
        locality = tags.get("addr:city", "").strip()
        if not (osm_id.isascii() and osm_id.isdigit() and 0 < int(osm_id) < 2**63):
            raise _unavailable()
        if (
            not name
            or len(name) > 160
            or len(locality) > 160
            or not (name + locality).isprintable()
        ):
            # This pitch also covers the pin. Returning just its named neighbor
            # would produce a falsely unique match in the local catalog.
            return []
        matches.append(
            {
                "name": name,
                "locality": locality,
                "latitude": center[0],
                "longitude": center[1],
                "radius_m": radius,
                "source_url": f"https://www.openstreetmap.org/{element.tag}/{osm_id}",
            }
        )
    return matches


def discover_mapped_fields(latitude: float, longitude: float) -> list[dict]:
    """Send only a small bounding box. Return all nearby named football pitches."""
    try:
        return _parse(_fetch(_bbox(latitude, longitude)), (latitude, longitude))
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        TypeError,
        KeyError,
        ET.ParseError,
    ) as exc:
        raise _unavailable() from exc
