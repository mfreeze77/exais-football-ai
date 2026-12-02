"""Exercise the playlist snapshot, audio ownership, durable exports and failed submissions."""

import hashlib
import io
import json
import time
import wave
from contextlib import contextmanager
from uuid import uuid4

import pytest

from exais_football import highlights
from exais_football.recovery import create_backup, inspect_package


def voice_upload():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(b"\x00\x00" * 2000)
    return ("tips.wav", buffer.getvalue(), "audio/wav")


def wait_for_job(client, job_id):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        job = client.get(f"/api/work/{job_id}").json()
        if job["status"] not in {"queued", "running"}:
            return job
        time.sleep(0.05)
    pytest.fail("Highlight job did not finish")


def playlist(client, clip_ids):
    result = client.post("/api/playlists", json={"title": "Friday highlights"}).json()
    url = f"/api/playlists/{result['id']}"
    assert client.put(url + "/clips", json={"clip_ids": clip_ids}).status_code == 200
    return url


def test_frozen_highlight_and_audio_survive_playlist_edits(client, import_clip):
    clip = import_clip(client)
    view = client.post(
        f"/api/study/clips/{clip['id']}/views",
        json={
            "title": "Second view",
            "version": 1,
            "start_seconds": 1.25,
            "end_seconds": 1.85,
            "inherit_labels": False,
        },
    ).json()
    url = playlist(client, [view["id"], clip["id"]])
    voice = voice_upload()
    response = client.post(
        url + "/exports",
        files={"voice": voice},
        data={
            "voice_start": 0.5,
            "source_volume": 43,
            "expected_clips": json.dumps(
                [{"clip_id": c["id"], "version": 1} for c in (view, clip)]
            ),
        },
    )
    assert response.status_code == 202, response.text
    job = response.json()
    client.put(url + "/clips", json={"clip_ids": [clip["id"]]})
    assert (
        client.patch(f"/api/clips/{clip['id']}", json={"version": 1, "end_seconds": 1}).status_code
        == 200
    )
    finished = wait_for_job(client, job["id"])
    assert finished["status"] == "complete", finished["error"]
    result = finished["result"]
    manifest = client.get(f"/api/artifacts/{result['id']}/manifest").json()
    assert [s["clip_id"] for s in manifest["segments"]] == [view["id"], clip["id"]]
    assert [s["source_sha256"] for s in manifest["segments"]] == [clip["source_sha256"]] * 2
    assert [s["end_seconds"] for s in manifest["segments"]] == [1.85, clip["end_seconds"]]
    assert manifest["mix"]["voice_start"] == 0.5
    assert manifest["tracks"]["voice"]["sha256"] == hashlib.sha256(voice[1]).hexdigest()
    downloaded = client.get(result["download_url"])
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "video/mp4"
    assert "Friday" in downloaded.headers["content-disposition"]
    assert hashlib.sha256(downloaded.content).hexdigest() == manifest["artifact_sha256"]
    assert [r["id"] for r in client.get("/api/work?kind=playlist_highlight").json()] == [job["id"]]
    assert client.get("/api/work?kind=backup").json() == []
    catalog = client.app.state.catalog
    backup = create_backup(catalog)
    with catalog.db.connection() as db:
        path = db.execute(
            "SELECT path FROM artifact_records WHERE id=?", (backup["id"],)
        ).fetchone()[0]
    kinds = {
        item["kind"] for item in inspect_package(catalog.settings.path(path))["manifest"]["files"]
    }
    assert {"original", "highlight_audio", "playlist_highlight"} <= kinds


def test_invalid_submissions_leave_no_queued_work_or_audio(client, import_clip):
    clip = import_clip(client)
    url = playlist(client, []) + "/exports"
    assert client.post(url).json()["error"]["code"] == "playlist_empty"
    assert client.post(f"/api/playlists/{uuid4()}/exports").status_code == 404
    client.put(url.removesuffix("exports") + "clips", json={"clip_ids": [clip["id"]]})
    voice = voice_upload()
    for data, files, status in [
        ({"expected_clips": "[]"}, {"voice": voice}, 409),
        ({"expected_clips": "garbage"}, {}, 422),
        ({"voice_start": 10}, {"voice": voice}, 422),
        ({"music_volume": "nan"}, {}, 422),
        ({"voice_volume": 101}, {}, 422),
        ({}, {"music": voice, "voice": ("tips.mp3", b"not audio", "audio/mpeg")}, 422),
    ]:
        assert client.post(url, data=data, files=files).status_code == status
    assert client.get("/api/work").json() == []
    assert client.get("/api/artifacts").json() == []
    assert not list(client.app.state.catalog.settings.path("artifacts").glob("*.audio"))


def test_track_changed_during_render_prevents_publication(client, import_clip, monkeypatch):
    clip = import_clip(client)
    url = playlist(client, [clip["id"]])
    render = highlights.render_highlight

    def change_track_after_render(*args, **kwargs):
        result = render(*args, **kwargs)
        kwargs["music"].write_bytes(b"replaced while rendering")
        return result

    monkeypatch.setattr(highlights, "render_highlight", change_track_after_render)
    job = client.post(url + "/exports", files={"music": voice_upload()}).json()
    finished = wait_for_job(client, job["id"])
    assert finished["status"] == "failed"
    assert finished["error"]["code"] == "audio_changed"
    assert not list(client.app.state.catalog.settings.path("artifacts").glob("*.mp4"))
    assert [a["kind"] for a in client.get("/api/artifacts").json()] == ["highlight_audio"]


@pytest.mark.parametrize("failure", [SystemExit, RuntimeError])
def test_published_result_survives_worker_failure(client, import_clip, monkeypatch, failure):
    clip = import_clip(client)
    url = playlist(client, [clip["id"]])
    jobs = client.app.state.work
    jobs.stop()
    job = client.post(url + "/exports", data={"voice_start": 99999}).json()
    assert job["snapshot"]["mix"]["voice_start"] == 0
    handler = jobs.handlers[highlights.KIND]

    def stop_after_publication(*args):
        handler(*args)
        raise failure("simulated failure before worker finalization")

    monkeypatch.setitem(jobs.handlers, highlights.KIND, stop_after_publication)
    if failure is SystemExit:
        with pytest.raises(SystemExit):
            jobs.run_once()
    else:
        assert jobs.run_once()
    jobs.start()
    finished = jobs.get(job["id"])
    assert finished["status"] == "complete"
    result = finished["result"]
    assert result["manifest"]["work_attempt_id"] == job["id"]
    assert result["manifest"]["output_sha256"] == result["manifest"]["artifact_sha256"]
    assert [a["id"] for a in client.get("/api/artifacts").json()] == [result["id"]]
    assert client.get(result["download_url"]).status_code == 200
    assert client.post(f"/api/work/{job['id']}/retry", json={}).status_code == 409


def test_publication_rollback_and_attempt_scoped_restart_cleanup(client, import_clip, monkeypatch):
    clip = import_clip(client)
    url = playlist(client, [clip["id"]])
    jobs = client.app.state.work
    catalog = jobs.catalog
    jobs.stop()
    job = client.post(url + "/exports").json()
    destination = catalog.settings.path(f"artifacts/highlight-{job['id']}.mp4")
    connect = catalog.db.connection

    @contextmanager
    def stop_before_commit(*, write=False):
        with connect(write=write) as db:
            yield db
            if write and destination.exists():
                assert db.execute("SELECT status FROM work_jobs").fetchone()[0] == "complete"
                assert db.execute("SELECT count(*) FROM artifact_records").fetchone()[0] == 1
                raise SystemExit("simulated abort before commit")

    with monkeypatch.context() as patch:
        patch.setattr(catalog.db, "connection", stop_before_commit)
        with pytest.raises(SystemExit):
            jobs.run_once()
    assert jobs.get(job["id"])["status"] == "running"
    assert not destination.exists()
    assert client.get("/api/artifacts").json() == []

    # A hard process stop skips Python's rollback cleanup. Recreate its leftover file.
    destination.write_bytes(b"uncommitted highlight")
    unrelated = catalog.settings.path(f"artifacts/highlight-{uuid4()}.mp4")
    unrelated.write_bytes(b"unrelated file")
    jobs.start()
    assert jobs.get(job["id"])["status"] == "interrupted"
    assert not destination.exists()
    assert unrelated.read_bytes() == b"unrelated file"
    retry = client.post(f"/api/work/{job['id']}/retry", json={}).json()
    finished = wait_for_job(client, retry["id"])
    assert finished["status"] == "complete"
    assert finished["result"]["manifest"]["work_attempt_id"] == retry["id"]
    assert len(client.get("/api/artifacts").json()) == 1


def test_excess_playlist_duration_rejected_before_enqueue(client, import_clip, monkeypatch):
    clip = import_clip(client)
    url = playlist(client, [clip["id"]])
    monkeypatch.setattr(highlights, "MAX_DURATION_SECONDS", 1)
    response = client.post(url + "/exports", files={"voice": voice_upload()})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "highlight_too_long"
    assert client.get("/api/work").json() == []
    assert client.get("/api/artifacts").json() == []
