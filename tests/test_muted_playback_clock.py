"""Generated timing fixtures for muted browser and native playback."""

import json
import shutil

import pytest
from test_highlight_media import ffmpeg

from exais_football import media
from exais_football.frames import probe_frame_timing
from exais_football.playback_media import review_media


@pytest.mark.parametrize("extension", ["mp4", "mkv"])
def test_muted_delayed_vfr_picture_keeps_original_clock_and_audio_is_silence(
    client, tmp_path, extension
):
    original = tmp_path / ("offset." + extension)
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=160x90:r=25:d=2",
        "-f",
        "lavfi",
        "-i",
        "sine=f=610:d=2.8",
        "-vf",
        "select='not(between(n,15,18))',setpts=PTS+0.6/TB",
        "-fps_mode",
        "vfr",
        "-threads",
        "1",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        original,
    )
    imported = client.post("/api/imports", files={"file": (original.name, original.read_bytes())})
    assert imported.status_code == 201, imported.text
    clip = imported.json()["clip"]
    catalog = client.app.state.catalog
    path, _ = review_media(catalog, clip["id"], mute_source_audio=True)
    receipt = json.loads(path.with_name("manifest.json").read_text())
    assert receipt["audio_mode"] == "generated_silence"
    source_doc, muted_doc = (media._probe_document(item)["format"] for item in (original, path))
    for field in ("start_time", "duration"):
        assert float(muted_doc[field]) == pytest.approx(float(source_doc[field]), abs=0.001)
    source_clock = probe_frame_timing(original)["timestamps"]
    assert (
        source_clock[0] >= 0.599
        and max(b - a for a, b in zip(source_clock, source_clock[1:], strict=False)) > 0.17
    )
    assert probe_frame_timing(path)["timestamps"] == pytest.approx(source_clock, abs=0.001)
    decoded = ffmpeg(
        "-i", path, "-map", "0:a:0", "-ar", "8000", "-ac", "1", "-f", "s16le", "pipe:1"
    )
    assert len(decoded) > 40_000 and not any(decoded)


def test_muted_video_only_receipt_has_stable_matroska_digest_after_cache_removal(client, tmp_path):
    source = tmp_path / "different-segment-uid.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=s=160x90:r=25:d=2",
        "-f",
        "lavfi",
        "-i",
        "sine=f=750:d=2",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-c:a",
        "flac",
        source,
    )
    clip = client.post("/api/imports", files={"file": (source.name, source.read_bytes())}).json()[
        "clip"
    ]
    catalog = client.app.state.catalog
    first, digest = review_media(catalog, clip["id"], mute_source_audio=True)
    assert json.loads(first.with_name("manifest.json").read_text())["audio_mode"] == "video_only"
    assert not media.probe_video(first)["has_audio"]
    shutil.rmtree(first.parent)
    second, recreated = review_media(catalog, clip["id"], mute_source_audio=True)
    assert second == first and recreated == digest
