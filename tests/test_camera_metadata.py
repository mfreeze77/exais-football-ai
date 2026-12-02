"""Read camera tags from real local media; check shared-original backfill and unchanged sources."""

import hashlib
import shutil
import subprocess

import pytest

from exais_football import camera_routes, media
from exais_football.camera_metadata import extract_camera_metadata


@pytest.fixture
def tagged_phone_video(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg is required to create tagged camera media")
    path = tmp_path / "phone clip.MOV"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:size=64x48:rate=8:duration=0.5",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-movflags",
            "use_metadata_tags",
            "-metadata",
            "com.apple.quicktime.location.ISO6709=+38.9556-095.2678+0305.5CRSWGS_84/",
            "-metadata",
            "com.apple.quicktime.creationdate=2026-09-18T18:04:25-0500",
            "-metadata",
            "creation_time=2026-09-19T03:04:05Z",
            str(path),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=True,
        shell=False,
    )
    return path


def test_real_quicktime_camera_tags_and_offsets(tagged_phone_video):
    camera = media.probe_video(tagged_phone_video)["camera_metadata"]
    assert camera == {
        "location": {
            "latitude": 38.9556,
            "longitude": -95.2678,
            "altitude_m": 305.5,
            "source_tag": "com.apple.quicktime.location.ISO6709",
            "source_scope": "container",
        },
        "recorded_at": {
            "value": "2026-09-18T18:04:25-05:00",
            "precision": "datetime",
            "timezone": "offset",
            "kind": "recording",
            "source_tag": "com.apple.quicktime.creationdate",
            "source_scope": "container",
        },
    }


def test_android_mixed_case_and_time_zone_evidence():
    tags = {
        "com.android.location": "geo:38.5,-95.32,125.5",
        "CREATION_TIME": "20260417T210354.012Z",
    }
    data = extract_camera_metadata(tags, {})
    assert data["location"]["longitude"] == -95.32
    assert data["recorded_at"]["kind"] == "creation"
    assert data["recorded_at"]["source_tag"] == "CREATION_TIME"
    assert data["recorded_at"]["value"] == "2026-04-17T21:03:54.012Z"
    tag = {"DateTimeOriginal": "2026:04:17 15:03:54"}
    unknown = extract_camera_metadata(tags, tag)["recorded_at"]
    assert unknown["timezone"] == "unknown" and unknown["value"] == "2026-04-17T15:03:54"
    assert unknown["source_scope"] == "video_stream" and unknown["kind"] == "recording"
    tag["OffsetTimeOriginal"] = "-0600"
    resolved = extract_camera_metadata(tags, tag)["recorded_at"]
    assert (
        resolved["value"].endswith("-06:00")
        and resolved["timezone_source_tag"] == "OffsetTimeOriginal"
    )
    assert (
        extract_camera_metadata({"DATE_RECORDED": "2024-02-29"}, {})["recorded_at"]["precision"]
        == "date"
    )
    assert (
        extract_camera_metadata({"creation_time": "2024-03-14T01:02:03-00:00"}, {})["recorded_at"][
            "timezone"
        ]
        == "unknown"
    )


def test_bad_and_absent_tags_do_not_create_facts():
    assert extract_camera_metadata(None, ["unexpected"]) == {}
    for value in [
        "+90.10-179.00/",
        "+3899-09599/",
        "+39.00-195.00/",
        "NaN,Infinity",
        "0" * 140,
        "+38.1-095.2+4CRSEPSG9999/",
    ]:
        assert "location" not in extract_camera_metadata({"location": value}, {})
    for value in ["2026-02-29", "tomorrow", "2026-10-31T25:30", "2026-10-31T12:30+17:90"]:
        assert "recorded_at" not in extract_camera_metadata({"creation_time": value}, {})
    good = extract_camera_metadata(
        {"location": "bad", "location-eng": "+385930.0-0953015.0/"},
        {"date_recorded": "2026-04-17T15:03:54"},
    )
    assert good["location"]["latitude"] == pytest.approx(38 + 59 / 60 + 30 / 3600)
    assert good["location"]["longitude"] == pytest.approx(-(95 + 30 / 60 + 15 / 3600))
    assert good["recorded_at"]["timezone"] == "unknown"


def test_read_existing_original_shares_result_and_retains_edits(
    client, tagged_phone_video, monkeypatch
):
    contents = tagged_phone_video.read_bytes()
    imported = client.post(
        "/api/imports", files={"file": ("phone.mov", contents, "video/quicktime")}
    )
    assert imported.status_code == 201, imported.text
    clip = imported.json()["clip"]
    camera = clip["camera_metadata"]
    assert camera["location"]["latitude"] == 38.9556
    derived = client.post(
        f"/api/study/clips/{clip['id']}/views",
        json={
            "title": "Another cut",
            "version": 1,
            "start_seconds": 0.1,
            "end_seconds": 0.4,
            "inherit_labels": False,
        },
    )
    assert derived.status_code == 201
    view = derived.json()
    catalog = client.app.state.catalog
    with catalog.db.connection(write=True) as db:
        db.execute("UPDATE assets SET camera_metadata=NULL WHERE id=?", (clip["source_asset_id"],))
    assert client.get(f"/api/clips/{view['id']}").json()["camera_metadata"] == {}
    url = f"/api/clips/{view['id']}/camera-metadata"
    restored = client.post(url, json={})
    assert restored.status_code == 200, restored.text
    assert restored.json()["camera_metadata"] == camera
    assert restored.json()["version"] == view["version"]
    assert client.get(f"/api/clips/{clip['id']}").json()["camera_metadata"] == camera
    original = catalog.source_path(clip["id"])
    assert hashlib.sha256(original.read_bytes()).hexdigest() == clip["source_sha256"]
    actual_probe = camera_routes.probe_video

    def change_during_probe(path):
        data = actual_probe(path)
        path.write_bytes(contents + b"changed")
        return data

    monkeypatch.setattr(camera_routes, "probe_video", change_during_probe)
    assert client.post(url, json={}).json()["error"]["code"] == "source_changed"
    assert client.post(url, json={}).status_code == 409
    assert client.get(f"/api/clips/{clip['id']}").json()["camera_metadata"] == camera
