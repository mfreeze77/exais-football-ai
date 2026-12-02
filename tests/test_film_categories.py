"""Camera calendar, local venue selection and saved clip filters."""

import json
import sqlite3
from contextlib import closing
from uuid import uuid4

from test_field_locations import FIELD

from exais_football.db import SCHEMA, Database, migrate_v4, migrate_v5
from exais_football.evolution import migrate_v3
from exais_football.tagging import migrate_v2


def test_category_filters_agree_with_clip_and_saved_search(client, import_clip):
    clip = import_clip(client)
    endpoint = "/api/film-categories"
    home = client.post("/api/fields", json=FIELD).json()["id"]
    away = client.post("/api/fields", json={**FIELD, "latitude": 0, "name": "Visitor"}).json()["id"]
    assert client.get(endpoint).json()["home_field_id"] is None
    choice = client.put(endpoint + "/home", json={"field_id": home}).json()
    assert choice["home_field_id"] == home and len(choice["fields"]) == 2
    assert client.put(endpoint + "/home", json={"field_id": str(uuid4())}).status_code == 404
    assert client.put(endpoint + "/home", json={}).status_code == 422
    player = client.post("/api/players", json={"name": "Quarterback"}).json()["id"]
    clip = client.patch(
        "/api/clips/" + clip["id"], json={"version": clip["version"], "player_ids": [player]}
    ).json()
    family = client.post(
        f"/api/study/clips/{clip['id']}/views",
        json={
            "title": "Independent cut",
            "version": clip["version"],
            "start_seconds": 0.2,
            "end_seconds": 1.2,
        },
    ).json()

    def camera(lat, kind):
        tags = {"recorded_at": {"kind": kind, "value": "2026-09-10T23:50:00-05:00"}}
        if lat is not None:
            tags["location"] = {"latitude": lat, "longitude": FIELD["longitude"]}
        with client.app.state.catalog.db.connection(write=True) as db:
            db.execute(
                "UPDATE assets SET camera_metadata=? WHERE id=?",
                (json.dumps(tags), clip["source_asset_id"]),
            )

    def total(**params):
        return client.get("/api/clips", params=params).json()["total"]

    camera(FIELD["latitude"], "recording")
    filters = {
        "recording_day": "2026-09-10",
        "field_id": home,
        "game_site": "home",
        "player_id": player,
    }
    assert total(**filters) == 1
    assert total(field_id=home, game_site="home", limit=1, offset=1) == 2
    assert client.get(f"/api/clips/{family['id']}").json()["game_site"] == "home"
    assert client.get(endpoint).json()["recording_days"] == ["2026-09-10"]
    assert total(recording_day="2026-09-11") == 0
    search = client.post(
        "/api/study/searches", json={"title": "Home study", "filters": filters}
    ).json()
    result_url = f"/api/study/searches/{search['id']}/results"
    assert client.get(result_url).json()["total"] == 1
    camera(0, "recording")
    assert total(field_id=away, game_site="away") == 2
    assert client.get(result_url).json()["total"] == 0
    camera(12.5, "creation")
    assert total(recording_day="unknown", field_id="unknown", game_site="away") == 2
    assert not client.get(endpoint).json()["recording_days"]
    camera(None, "creation")
    assert total(game_site="unknown", field_id="unknown") == 2
    camera(FIELD["latitude"], "recording")
    client.post("/api/fields", json={**FIELD, "name": "Adjacent field"})
    assert total(game_site="unknown", field_id="unknown") == 2
    assert client.put(endpoint + "/home", json={"field_id": away}).json()["home_field_id"] == away
    assert total(game_site="away", field_id="unknown") == 2
    assert client.put(endpoint + "/home", json={"field_id": None}).json()["home_field_id"] is None
    assert total(game_site="unknown") == 2
    for key, value in (
        ("recording_day", "2026-02-30"),
        ("game_site", "nearby"),
        ("field_id", "invalid"),
    ):
        assert client.get("/api/clips", params={key: value}).status_code == 422


def test_schema_five_venues_gain_stable_ids(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        for migrate in (migrate_v2, migrate_v3, migrate_v4, migrate_v5):
            migrate(db)
        db.execute(
            "INSERT INTO football_fields VALUES"
            "(:name,:locality,:latitude,:longitude,:radius_m,:source_url)",
            FIELD,
        )
        db.commit()
    with Database(path).connection() as db:
        row = dict(db.execute("SELECT * FROM football_fields").fetchone())
    venue_id = row.pop("id")
    assert row == FIELD
    with Database(path).connection() as db:
        assert db.execute("SELECT id FROM football_fields").fetchone()[0] == venue_id
    with closing(sqlite3.connect(next(tmp_path.glob("catalog.pre-study-v5.*.sqlite3")))) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5


def test_clip_marker_versioning_and_source_bounds(client, import_clip):
    clip = import_clip(client)
    url = "/api/clips/" + clip["id"]
    marker = {"at_seconds": 0.5, "x": 0.0, "y": 1.0}
    assert clip["highlight_marker"] is None
    for invalid in (
        {**marker, "x": 1.1},
        {**marker, "y": False},
        {**marker, "direction": "left"},
        {**marker, "at_seconds": clip["source_duration"]},
    ):
        assert (
            client.patch(url, json={"version": 1, "highlight_marker": invalid}).status_code == 422
        )
    saved = client.patch(url, json={"version": 1, "highlight_marker": marker}).json()
    marker["direction"] = "down"
    assert saved["highlight_marker"] == marker and saved["version"] == 2
    assert client.patch(url, json={"version": 1, "highlight_marker": None}).status_code == 409
    trim = client.patch(url, json={"version": 2, "start_seconds": 1.0}).json()
    assert trim["highlight_marker"] == marker
    assert (
        client.patch(url, json={"version": 3, "highlight_marker": None}).json()["highlight_marker"]
        is None
    )
    restored = client.post(url + "/restore", json={"version": 2, "current_version": 4})
    assert restored.status_code == 200, restored.text
    assert restored.json()["highlight_marker"] == marker
    assert restored.json()["source_sha256"] == clip["source_sha256"]
