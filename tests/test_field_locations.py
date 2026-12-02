"""GPS naming applies to shared originals without altering human clip revisions."""

import json
import sqlite3
from contextlib import closing

import pytest
from test_recovery import artifact_path

from exais_football import camera_routes
from exais_football.config import Settings
from exais_football.db import SCHEMA, SCHEMA_VERSION, Database, migrate_v4
from exais_football.evolution import migrate_v3
from exais_football.recovery import create_backup, restore_backup, verify_catalog
from exais_football.service import Catalog, CatalogError
from exais_football.tagging import migrate_v2

FIELD = {
    "name": "Training field",
    "locality": "Example district",
    "latitude": 42.001,
    "longitude": 179.9999,
    "radius_m": 80,
    "source_url": "https://example.org/athletics",
}


def set_coordinates(catalog, clip, lat, lon):
    data = {"location": {"latitude": lat, "longitude": lon}}
    with catalog.db.connection(write=True) as db:
        db.execute(
            "UPDATE assets SET camera_metadata=? WHERE id=?",
            (json.dumps(data), clip["source_asset_id"]),
        )


def test_saved_fields_resolve_existing_cuts_and_survive_restore(client, import_clip, tmp_path):
    clip = import_clip(client)
    url = "/api/clips/" + clip["id"]
    catalog = client.app.state.catalog
    assert clip["field_location"] is None
    set_coordinates(catalog, clip, 42.001, -179.9999)
    original = catalog.get_clip(clip["id"])
    assert original["field_location"]["status"] == "unknown"
    assert original["field_location"]["map_url"].endswith("#map=18/42.001/-179.9999")
    cut = client.post(
        f"/api/study/clips/{clip['id']}/views",
        json={
            "title": "Second look",
            "version": clip["version"],
            "start_seconds": 0.1,
            "end_seconds": 0.9,
        },
    ).json()
    assert client.post("/api/fields", json=FIELD).status_code == 201
    assert client.post("/api/fields", json=FIELD).status_code == 200
    assert client.post("/api/fields", json={**FIELD, "radius_m": 100}).status_code == 409
    matched = client.get(url).json()
    pin = matched["field_location"]
    assert pin["status"] == "matched" and pin["field"]["name"] == FIELD["name"]
    assert pin == catalog.get_clip(cut["id"])["field_location"]
    assert (
        matched["version"] == original["version"]
        and matched["camera_metadata"] == original["camera_metadata"]
    )
    assert matched["source_sha256"] == original["source_sha256"]
    archive = artifact_path(catalog, create_backup(catalog))
    recovered = tmp_path / "restored"
    preview = restore_backup(archive, recovered)
    restore_backup(
        archive, recovered, dry_run=False, expected_archive_sha256=preview["archive_sha256"]
    )
    assert Catalog(Settings(recovered)).get_clip(clip["id"])["field_location"] == pin
    assert (
        client.post(
            "/api/fields", json={**FIELD, "name": "Practice pitch", "latitude": 42.0013}
        ).status_code
        == 201
    )
    overlap = client.get(url).json()["field_location"]
    assert overlap["status"] == "ambiguous" and overlap["field"] is None
    set_coordinates(catalog, clip, 42.001, -179.997)
    assert client.get(url).json()["field_location"]["status"] == "unknown"


def test_lookup_only_contacts_map_after_explicit_request(client, import_clip, monkeypatch):
    clip = import_clip(client)
    url = "/api/clips/" + clip["id"]
    catalog = client.app.state.catalog
    calls = []

    def lookup(lat, lon):
        calls.append((lat, lon))
        return [FIELD]

    monkeypatch.setattr(camera_routes, "discover_mapped_fields", lookup)
    assert client.post(url + "/field-lookup", json={}).json()["field_location"] is None
    set_coordinates(catalog, clip, 42.001, 179.9999)
    assert client.get(url).json()["field_location"]["status"] == "unknown"
    assert client.get("/api/clips").json()["items"][0]["field_location"]["status"] == "unknown"
    assert not calls
    for _ in range(2):
        res = client.post(url + "/field-lookup", json={})
        assert res.status_code == 200 and res.json()["field_location"]["status"] == "matched"
    assert calls == [(42.001, 179.9999)]


def test_failed_lookup_keeps_camera_pin_and_clip(client, import_clip, monkeypatch):
    clip = import_clip(client)
    catalog = client.app.state.catalog
    set_coordinates(catalog, clip, 11.0, 12.0)
    before = catalog.get_clip(clip["id"])

    def offline(lat, lon):
        raise CatalogError("field_lookup_unavailable", "Map unavailable", 503)

    monkeypatch.setattr(camera_routes, "discover_mapped_fields", offline)
    assert client.post(f"/api/clips/{clip['id']}/field-lookup", json={}).status_code == 503
    assert catalog.get_clip(clip["id"]) == before


@pytest.mark.parametrize(
    "bad",
    [
        {"source_url": "javascript:alert(1)"},
        {"source_url": "https://a:b@example.org"},
        {"latitude": 91},
        {"longitude": -181},
        {"radius_m": 151},
    ],
)
def test_invalid_directory_input(client, bad):
    assert client.post("/api/fields", json={**FIELD, **bad}).status_code == 422


def test_v4_upgrade_adds_local_directory_and_recovery_point(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        migrate_v2(db)
        migrate_v3(db)
        migrate_v4(db)
        db.commit()
    assert verify_catalog(path) == 4
    Database(path)
    assert verify_catalog(path) == SCHEMA_VERSION
    assert verify_catalog(next(tmp_path.glob("catalog.pre-study-v4.*.sqlite3"))) == 4
