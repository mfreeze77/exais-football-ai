"""Exercise per-cut muting through real media export, packaging and overlay jobs."""

import hashlib
import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from types import SimpleNamespace

from test_api import wait_job
from test_cli_native import comparison
from test_cv_workflow import import_run
from test_highlight_api import playlist, wait_for_job
from test_highlight_media import amplitudes, ffmpeg
from test_kva_review import kva, preview, upload
from test_recovery import artifact_path

from exais_football import app, native_comparison
from exais_football.frames import probe_frame_timing
from exais_football.media import probe_video
from exais_football.portable import create_package, freeze_selection
from exais_football.recovery import create_backup


def set_mute(client, clip, mute):
    response = client.patch(
        f"/api/clips/{clip['id']}", json={"version": clip["version"], "mute_source_audio": mute}
    )
    assert response.status_code == 200, response.text
    assert response.json()["mute_source_audio"] is mute
    return response.json()


def test_muted_trim_and_portable_package_keep_original_audio_in_backup(
    client, import_clip, sample_video, tmp_path
):
    clip = set_mute(client, import_clip(client), True)
    catalog = client.app.state.catalog
    url = f"/api/clips/{clip['id']}/exports"
    queued = client.post(url, json={})
    assert queued.status_code == 202
    snapshot = freeze_selection(
        catalog, [{"clip_id": clip["id"], "version": clip["version"]}], True
    )
    backup = create_backup(catalog)
    set_mute(client, clip, False)
    job = wait_job(client, queued.json()["id"])
    assert job["status"] == "complete", job
    assert job["provenance"]["mute_source_audio"] and job["result"]["mute_source_audio"]
    assert job["result"]["verification"]["audio_stream_count"] == 0
    assert not probe_video(client.app.state.jobs.file(job["id"]))["has_audio"]
    record = create_package(catalog, snapshot)
    with zipfile.ZipFile(artifact_path(catalog, record)) as archive:
        metadata = json.loads(archive.read("metadata.json"))["clips"][0]
        assert metadata["clip"]["mute_source_audio"] and metadata["export"]["mute_source_audio"]
        output = tmp_path / "portable.mp4"
        output.write_bytes(archive.read(next(p for p in archive.namelist() if p.endswith(".mp4"))))
        assert not probe_video(output)["has_audio"]
    with zipfile.ZipFile(artifact_path(catalog, backup)) as archive:
        entries = json.loads(archive.read("manifest.json"))["files"]
        original = next(entry["path"] for entry in entries if entry["kind"] == "original")
        assert archive.read(original) == sample_video.read_bytes()
    assert probe_video(catalog.source_path(clip["id"]))["has_audio"]


def test_legacy_portable_snapshot_keeps_sound_after_live_clip_is_muted(client, import_clip):
    clip = import_clip(client)
    catalog = client.app.state.catalog
    snapshot = freeze_selection(catalog, [{"clip_id": clip["id"], "version": 1}], True)
    snapshot["schema_version"] = 1
    del snapshot["clips"][0]["clip"]["mute_source_audio"]
    set_mute(client, clip, True)
    record = create_package(catalog, snapshot)
    with zipfile.ZipFile(artifact_path(catalog, record)) as archive:
        rendered = json.loads(archive.read("metadata.json"))["clips"][0]["export"]
        assert rendered["has_audio"] and rendered["mute_source_audio"] is False


def test_overlay_freezes_clip_mute(client, import_clip, tmp_path):
    clip = set_mute(client, import_clip(client), True)
    run = import_run(client, clip, tmp_path)
    queued = client.post(
        f"/api/cv/runs/{run['id']}/overlays",
        json={"expected_review_revision": 0, "start_seconds": 0.4, "end_seconds": 2.4},
    )
    assert queued.status_code == 202, queued.text
    set_mute(client, clip, False)
    job = wait_for_job(client, queued.json()["id"])
    assert job["status"] == "complete", job
    artifact = job["result"]
    manifest = artifact["manifest"]
    assert manifest["mute_source_audio"] and manifest["clip_version"] == clip["version"]
    assert manifest["verification"]["verification"]["audio_stream_count"] == 0
    assert not probe_video(artifact_path(client.app.state.catalog, artifact))["has_audio"]


def test_playlist_mutes_only_the_selected_cut_under_music_and_narration(
    client, import_clip, tmp_path
):
    clip = import_clip(client)
    view = client.post(
        f"/api/study/clips/{clip['id']}/views",
        json={
            "title": "Sound on",
            "version": clip["version"],
            "start_seconds": 0,
            "end_seconds": 1,
            "inherit_labels": False,
        },
    ).json()
    muted = set_mute(client, clip, True)
    url = playlist(client, [clip["id"], view["id"]])
    uploads = {}
    for role, frequency in [("music", 660), ("voice", 880)]:
        path = tmp_path / f"{role}.wav"
        ffmpeg("-f", "lavfi", "-i", f"sine=f={frequency}:d=5", path)
        uploads[role] = (path.name, path.read_bytes(), "audio/wav")
    queued = client.post(
        url + "/exports", files=uploads, data={"source_volume": 100, "music_volume": 60}
    )
    assert queued.status_code == 202, queued.text
    set_mute(client, muted, False)
    job = wait_for_job(client, queued.json()["id"])
    assert job["status"] == "complete", job
    result = job["result"]
    cuts = result["manifest"]["segments"]
    assert [cut["mute_source_audio"] for cut in cuts] == [True, False]
    assert all(cut["source_has_audio"] for cut in cuts)
    target = artifact_path(client.app.state.catalog, result)
    original, music, narration = amplitudes(target, 1.0)
    assert original < 80 and min(music, narration) > 250
    original, music, narration = amplitudes(target, 3.45)
    assert min(original, music, narration) > 250
    assert (
        hashlib.sha256(client.get(clip["source_url"]).content).hexdigest() == clip["source_sha256"]
    )


def test_kinovea_muted_copy_and_its_sidecar_survive_later_unmute(
    client, sample_video, tmp_path, monkeypatch
):
    source = tmp_path / "different-time-base.mp4"
    ffmpeg("-i", sample_video, "-map", "0", "-c", "copy", "-video_track_timescale", "1000", source)
    imported = client.post("/api/imports", files={"file": (source.name, source.read_bytes())})
    assert imported.status_code == 201
    clip = imported.json()["clip"]
    launched = []
    monkeypatch.setattr(app.kinovea, "capability", lambda _: {"available": True})
    monkeypatch.setattr(app.kinovea, "launch", lambda _, path: launched.append(path))
    url = f"/api/clips/{clip['id']}/kinovea/launch"
    assert client.post(url, json={}).status_code == 200
    old_sidecar = launched[0].with_suffix(".kva")
    old_sidecar.write_bytes(b"Current native edits")
    muted = set_mute(client, clip, True)
    result = client.post(url, json={}).json()
    working = launched[1]
    assert result["launched"] and result["mute_source_audio"]
    assert working != launched[0] and not probe_video(working)["has_audio"]
    assert result["review_sha256"] == hashlib.sha256(working.read_bytes()).hexdigest()
    assert old_sidecar.read_bytes() == b"Current native edits"
    cache = client.app.state.catalog.settings.path(f"cache/playback/{clip['id']}")
    shutil.rmtree(cache)
    assert client.post(url, json={}).status_code == 200
    assert not cache.exists()
    set_mute(client, muted, False)
    clock = probe_frame_timing(working)["raw_timestamps"]
    doc = ET.fromstring(
        kva(
            client,
            clip,
            wrong={
                "OriginalFilename": working.stem,
                "ByteLength": str(working.stat().st_size),
                "FirstTimeStamp": str(clock[0]),
                "SelectionStart": str(clock[10]),
                "SelectionEnd": str(clock[59]),
            },
        )
    )
    doc.find("./Keyframes/Keyframe/Timestamp").text = str(clock[25])
    upload(client, clip, ET.tostring(doc))
    incoming = preview(client, clip)["incoming"]
    assert incoming["source_sha256"] == clip["source_sha256"]
    assert incoming["review_media_sha256"] == result["review_sha256"]
    assert incoming["range"] == {"start_seconds": 0.4, "end_seconds": 2.4}
    assert incoming["notes"]["keyframe-one"]["at_seconds"] == 1.0
    assert not cache.exists()
    working.write_bytes(b"replaced after review")
    assert preview(client, clip, status=409)["error"]["code"] == "kva_wrong_source"


def test_native_comparison_uses_current_mute_after_saving_comparison(
    client, import_clip, tmp_path, monkeypatch
):
    clip = import_clip(client)
    pair = comparison(client, clip)
    mute = set_mute(client, clip, True)
    catalog = client.app.state.catalog
    program = tmp_path / "Kinovea.exe"
    program.write_bytes(b"not executed")
    catalog.settings = replace(catalog.settings, kinovea_executable=str(program))
    monkeypatch.setattr(native_comparison, "capability", lambda _: {"available": True})
    monkeypatch.setattr(native_comparison, "executable_version", lambda _: (2025, 2, 0, 0))
    monkeypatch.setattr(
        native_comparison,
        "subprocess",
        SimpleNamespace(
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
            Popen=lambda *args, **kwargs: SimpleNamespace(wait=lambda timeout: 0),
        ),
    )
    response = client.post(f"/api/study/comparisons/{pair['id']}/kinovea/launch", json={})
    assert response.status_code == 200, response.text
    result = response.json()
    first, second = [catalog.settings.path(path) for path in result["copies"]]
    assert (
        first != second
        and not probe_video(first)["has_audio"]
        and not probe_video(second)["has_audio"]
    )
    data = result["review_media"]["left"]
    assert data["mute_source_audio"] and data["clip_version"] == mute["version"]
    assert data["source_sha256"] == clip["source_sha256"]
    upload(
        client,
        clip,
        kva(
            client,
            clip,
            wrong={
                "OriginalFilename": first.stem,
                "ByteLength": str(first.stat().st_size),
            },
        ),
    )
    assert preview(client, clip)["incoming"]["review_media_sha256"] == data["review_sha256"]
