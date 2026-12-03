"""Durable human roster details and counts for active film."""

import sqlite3
from contextlib import closing
from uuid import uuid4

from test_recovery import artifact_path

from exais_football.config import Settings
from exais_football.db import SCHEMA, SCHEMA_VERSION, migrate_v4, migrate_v5, migrate_v6
from exais_football.evolution import migrate_v3
from exais_football.recovery import create_backup, restore_backup, verify_catalog
from exais_football.service import Catalog
from exais_football.tagging import migrate_v2


def test_player_profile_edits_and_film_counts(client, import_clip):
    clip = import_clip(client)
    created = client.post("/api/players", json={"name": "Scout", "position": "QB"}).json()
    player_url = "/api/players/" + created["id"]
    clip_url = "/api/clips/" + clip["id"]
    assert created["version"] == 1 and created["stat_line"] == ""
    assert created["assigned_clip_count"] == created["marked_clip_count"] == 0
    marker = {"at_seconds": 0.2, "x": 0.1, "y": 0.3, "player_id": created["id"]}
    saved = client.patch(
        clip_url,
        json={
            "version": clip["version"],
            "player_ids": [created["id"]],
            "highlight_marker": marker,
        },
    ).json()
    assert saved["highlight_marker"]["player_id"] == created["id"]
    edit = {
        "version": 1,
        "name": "Scout Jr.",
        "jersey": "7",
        "stat_line": "2025: 11 TD\n2026: 16 TD",
    }
    response = client.patch(player_url, json=edit)
    assert response.status_code == 200
    profile = response.json()
    assert profile["version"] == 2 and profile["position"] == "QB"
    assert profile["id"] == created["id"] and profile["stat_line"] == edit["stat_line"]
    assert profile["assigned_clip_count"] == profile["marked_clip_count"] == 1
    assert client.get(clip_url).json()["version"] == saved["version"]
    assert client.patch(player_url, json=edit).status_code == 409
    assert (
        client.patch(player_url, json={"version": 2, "stat_line": edit["stat_line"]}).json()
        == profile
    )
    for fields in (
        {},
        {"name": ""},
        {"position": None},
        {"stat_line": "a" * 2001},
        {"assigned_clip_count": 9},
    ):
        assert client.patch(player_url, json={"version": 2, **fields}).status_code == 422
    assert (
        client.patch("/api/players/" + str(uuid4()), json={"version": 1, "jersey": "3"}).status_code
        == 404
    )
    cleared = client.patch(player_url, json={"version": 2, "stat_line": ""}).json()
    assert cleared["stat_line"] == "" and cleared["version"] == 3
    assert (
        client.patch(clip_url, json={"version": saved["version"], "archived": True}).status_code
        == 200
    )
    [archived] = client.get("/api/players").json()
    assert archived["assigned_clip_count"] == archived["marked_clip_count"] == 0


def test_legacy_roster_migrates_and_updated_profile_survives_restore(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    player_id = str(uuid4())
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        for migrate in (migrate_v2, migrate_v3, migrate_v4, migrate_v5, migrate_v6):
            migrate(db)
        db.execute(
            "INSERT INTO players VALUES(?,?,?,?,?)", (player_id, "Scout", "18", "WR", "date")
        )
        db.commit()
    catalog = Catalog(Settings(tmp_path))
    [row] = catalog.list_entities("players")
    assert row["id"] == player_id and row["jersey"] == "18" and row["position"] == "WR"
    assert row["version"] == 1 and row["stat_line"] == ""
    assert verify_catalog(path) == SCHEMA_VERSION
    assert verify_catalog(next(tmp_path.glob("catalog.pre-study-v6.*.sqlite3"))) == 6
    from exais_football.models import PlayerPatch

    updated = catalog.patch_player(
        player_id, PlayerPatch(version=1, stat_line="2026: 43 receptions")
    )
    archive = artifact_path(catalog, create_backup(catalog))
    dest = tmp_path / "restored"
    preview = restore_backup(archive, dest)
    restore_backup(archive, dest, dry_run=False, expected_archive_sha256=preview["archive_sha256"])
    assert Catalog(Settings(dest)).list_entities("players") == [updated]
