"""Study playback and migration with real immutable camera footage."""

import json
import sqlite3
from contextlib import closing

from test_study import get, post, selection, view

from exais_football.db import SCHEMA, SCHEMA_VERSION, Database
from exais_football.evolution import migrate_v3
from exais_football.frames import probe_frame_timing
from exais_football.media import probe_video
from exais_football.recovery import verify_catalog
from exais_football.service import file_sha256
from exais_football.tagging import migrate_v2


def test_study_copy_has_original_frames_without_audio(client, import_clip, sample_video, tmp_path):
    clip = import_clip(client, mute_source_audio="true")
    cut = view(client, clip, inherit=False)
    assert cut["mute_source_audio"] and cut["source_sha256"] == file_sha256(sample_video)
    source = sample_video.read_bytes()
    assert client.get(clip["source_url"]).content == source
    play = client.get(clip["playback_url"])
    assert play.status_code == 200 and play.headers["cache-control"] == "no-store"
    copy = tmp_path / "study.mp4"
    copy.write_bytes(play.content)
    assert not probe_video(copy)["has_audio"]
    assert probe_frame_timing(copy)["timestamps"] == probe_frame_timing(sample_video)["timestamps"]
    partial = client.get(clip["playback_url"], headers={"Range": "bytes=0-31"})
    assert partial.status_code == 206 and partial.content == play.content[:32]
    body = {"clips": selection(clip, cut), "changes": {"mute_source_audio": False}}
    preview = post(client, "/batches/preview", body)
    receipt = post(client, "/batches", {**body, "preview_token": preview["preview_token"]}, 201)
    assert client.get(clip["playback_url"]).content == source
    assert not get(client, cut)["mute_source_audio"]
    post(client, f"/batches/{receipt['id']}/undo", {})
    assert client.get(clip["playback_url"]).content == play.content
    assert get(client, cut)["mute_source_audio"]
    cat = client.app.state.catalog
    with cat.db.connection(write=True) as db:
        # Revisions saved on schema 3 have no editorial audio choice.
        saved = dict(clip)
        del saved["mute_source_audio"]
        db.execute(
            "UPDATE revisions SET snapshot=? WHERE clip_id=? AND version=1",
            (json.dumps(saved), clip["id"]),
        )
    restored = cat.restore(clip["id"], 1, get(client, clip)["version"])
    assert restored["mute_source_audio"]


def test_v3_upgrade_preserves_catalog_and_recovery_point(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        migrate_v2(db)
        migrate_v3(db)
        db.execute(
            "INSERT INTO assets VALUES('a','hash','sources/x.mp4','x.mp4',1,10,1,1,25,1,'t')"
        )
        db.execute(
            "INSERT INTO clips(id,asset_id,title,start_seconds,end_seconds,created_at,updated_at) "
            "VALUES('c','a','Kickoff',0,3,'t','t')"
        )
        db.commit()
    assert verify_catalog(path) == 3
    database = Database(path)
    with database.connection() as db:
        assert db.execute("SELECT mute_source_audio FROM clips WHERE id='c'").fetchone()[0] == 0
        assert db.execute("SELECT camera_metadata FROM assets WHERE id='a'").fetchone()[0] is None
    assert verify_catalog(path) == SCHEMA_VERSION
    assert verify_catalog(next(tmp_path.glob("catalog.pre-study-v3.*.sqlite3"))) == 3
