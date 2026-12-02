"""Generated camera archives exercise ordinary imports, audio preferences and safety limits."""

import hashlib
import io
import stat
import struct
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest

from exais_football import zip_import


def archive_bytes(entries, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buf.getvalue()


def submit(client, data, **fields):
    return client.post(
        "/api/imports/zip",
        files={"file": ("Game.ZIP", data, "application/zip")},
        data=fields,
    )


def test_nested_camera_zip_and_single_import_share_catalog_and_mute(client, sample_video):
    video = sample_video.read_bytes()
    game = client.post("/api/games", json={"title": "Friday", "opponent": "Away"}).json()["id"]
    archive = archive_bytes(
        [
            ("DCIM/", b""),
            ("DCIM/100MEDIA/Snap.MP4", video),
            ("endzone/Same.MOV", video),
            ("__MACOSX/DCIM/Snap.MP4", video),
            ("DCIM/._Snap.MP4", video),
            ("DCIM/Thumbs.db", b"desktop metadata"),
            ("playbook.pdf", b"other file"),
            ("damaged.mp4", b"unreadable video"),
        ]
    )
    response = submit(client, archive, game_id=game, mute_source_audio="true")
    assert response.status_code == 201, response.text
    data = response.json()
    assert [data[k] for k in ("imported", "duplicates", "ignored", "failed")] == [1, 1, 4, 1]
    rows = data["items"]
    assert [r["status"] for r in rows] == ["imported", "duplicate", *["ignored"] * 4, "failed"]
    assert rows[0]["path"] == "DCIM/100MEDIA/Snap.MP4"
    assert rows[1]["clip_id"] == rows[0]["clip_id"]
    clip = client.get("/api/clips/" + rows[0]["clip_id"]).json()
    assert clip["original_filename"] == "Snap.MP4" and clip["game_id"] == game
    assert clip["mute_source_audio"] and clip["has_audio"]
    assert clip["source_sha256"] == hashlib.sha256(video).hexdigest()
    assert client.get(clip["source_url"]).content == video
    again = client.post("/api/imports", files={"file": ("ordinary.mp4", video, "video/mp4")}).json()
    assert again["duplicate"] and again["clip"]["mute_source_audio"]
    assert not list(client.app.state.catalog.settings.path("staging").iterdir())


def test_mute_on_regular_import_and_existing_clip_preference(client, sample_video):
    video = sample_video.read_bytes()
    files = {"file": ("first.mp4", video, "video/mp4")}
    clip = client.post("/api/imports", files=files, data={"mute_source_audio": "true"}).json()[
        "clip"
    ]
    assert clip["mute_source_audio"]
    update = client.patch(
        f"/api/clips/{clip['id']}", json={"version": clip["version"], "mute_source_audio": False}
    )
    assert update.status_code == 200
    again = submit(
        client, archive_bytes([("folder/a.mp4", video)]), mute_source_audio="true"
    ).json()
    assert again["duplicates"] == 1 and again["items"][0]["clip_id"] == clip["id"]
    assert not client.get("/api/clips/" + clip["id"]).json()["mute_source_audio"]


def test_bad_member_crc_does_not_hide_other_valid_members(client, sample_video):
    bad = b"damage this stored payload"
    archive = archive_bytes(
        [("first.mp4", bad), ("folder/good.mp4", sample_video.read_bytes())], zipfile.ZIP_STORED
    ).replace(bad, b"x" * len(bad), 1)
    result = submit(client, archive).json()
    assert [r["status"] for r in result["items"]] == ["failed", "imported"]
    assert result["items"][0]["error"]["code"] == "corrupt_member"


@pytest.mark.parametrize("name", ["../escape.mp4", "/abs.mov", "drive:C.mp4", "folder\\bad.mp4"])
def test_unsafe_names_reject_entire_archive(client, sample_video, name):
    archive = archive_bytes([("good.mp4", sample_video.read_bytes()), (name, b"text")])
    assert submit(client, archive).json()["error"]["code"] == "unsafe_path"
    assert client.get("/api/stats").json()["clips"] == 0


def test_special_duplicate_encrypted_and_unsupported_archive_rejected(client, sample_video):
    link = zipfile.ZipInfo("link.mp4")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    good = ("good.mp4", sample_video.read_bytes())
    encrypted = bytearray(archive_bytes([good]))
    header = encrypted.index(b"PK\x01\x02")
    encrypted[header + 8] |= 1
    local_encrypted = bytearray(archive_bytes([good]))
    local_encrypted[6] |= 1
    disagree = archive_bytes([good, ("other.mp4", b"x")]).replace(b"other.mp4", b"../xx.mp4", 1)
    multipart = bytearray(archive_bytes([good]))
    struct.pack_into("<H", multipart, multipart.rfind(b"PK\x05\x06") + 4, 1)
    for data, code in [
        (archive_bytes([good, (link, b"target")]), "archive_member_type"),
        (archive_bytes([good, ("GOOD.MP4", b"collision")]), "archive_duplicate"),
        (archive_bytes([good], zipfile.ZIP_BZIP2), "archive_compression"),
        (encrypted, "archive_encrypted"),
        (local_encrypted, "archive_encrypted"),
        (disagree, "archive_layout"),
        (multipart, "archive_multipart"),
        (b"not a ZIP", "invalid_archive"),
    ]:
        response = submit(client, bytes(data))
        assert response.status_code in {415, 422}
        assert response.json()["error"]["code"] == code
    assert client.get("/api/stats").json()["clips"] == 0


def test_individual_member_limit_and_archive_upload_limit(client, monkeypatch):
    catalog = client.app.state.catalog
    monkeypatch.setattr(catalog, "settings", replace(catalog.settings, max_upload_bytes=1024))
    data = archive_bytes([("large.mp4", b"a" * 2000)])
    assert len(data) < 1024
    assert submit(client, data).json()["error"]["code"] == "archive_limits"
    data = archive_bytes([("large.mp4", b"a" * 2000)], zipfile.ZIP_STORED)
    assert submit(client, data).json()["error"]["code"] == "upload_size"
    assert not list(catalog.settings.path("staging").iterdir())


def test_archive_size_and_count_limits_are_enforced_before_ingest(
    client, sample_video, monkeypatch
):
    archive = archive_bytes([("first.mp4", sample_video.read_bytes()), ("later.txt", b"x" * 1000)])
    for option in ["MAX_ENTRIES", "MAX_DIRECTORY_BYTES", "MAX_EXPANDED_BYTES"]:
        with monkeypatch.context() as patch:
            patch.setattr(zip_import, option, 1)
            assert submit(client, archive).status_code == 413
    assert submit(client, archive, game_id=str(uuid4())).status_code == 404
    assert client.get("/api/stats").json()["clips"] == 0


def test_progress_reports_member_during_processing_and_expires(client, sample_video, monkeypatch):
    started, release = threading.Event(), threading.Event()
    catalog = client.app.state.catalog
    ingest = catalog.ingest

    def pause(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return ingest(*args, **kwargs)

    monkeypatch.setattr(catalog, "ingest", pause)
    archive = archive_bytes([("readme.txt", b""), ("camera/game.mp4", sample_video.read_bytes())])
    key = str(uuid4())
    route = f"/api/imports/zip/{key}/progress"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(submit, client, archive, progress_id=key)
        try:
            assert started.wait(10)
            assert client.get(route).json() == {
                "active": True,
                "completed": 1,
                "total": 2,
                "path": "camera/game.mp4",
            }
            assert submit(client, archive, progress_id=key).status_code == 409
        finally:
            release.set()
        assert future.result().status_code == 201
    assert client.get(route).json() == {"active": False}
