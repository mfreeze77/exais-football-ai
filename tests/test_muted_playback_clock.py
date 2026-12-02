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


@pytest.mark.parametrize("encoder_clock", ["fps=30/1:force-cfr=1", "force-cfr=0"])
def test_muted_mov_preserves_partial_final_picture(client, tmp_path, encoder_clock):
    source = tmp_path / "partial-picture.mov"
    # The camera edit ends at 0.98 s, between the last picture's presentation
    # at 29/30 s and the end of a full 1/30 s frame. B frames reorder decode time.
    # The bitstream clock determines whether the demuxer supplies a packet duration.
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=96x64:r=30:d=1",
        "-f",
        "lavfi",
        "-i",
        "sine=f=500:d=0.98",
        "-c:v",
        "libx264",
        "-bf",
        "1",
        "-x264-params",
        encoder_clock,
        "-threads",
        "1",
        "-c:a",
        "aac",
        "-enc_time_base:v",
        "1/30000",
        "-video_track_timescale",
        "30000",
        "-fps_mode",
        "passthrough",
        "-bsf:v",
        "setts=pts=PTS:dts=DTS:duration='min(DURATION,max(1,round(0.98/TB)-PTS))'",
        source,
    )
    response = client.post(
        "/api/imports",
        data={"mute_source_audio": "true"},
        files={"file": (source.name, source.read_bytes())},
    )
    assert response.status_code == 201, response.text
    clip = response.json()["clip"]
    assert clip["source_duration"] == pytest.approx(0.98, abs=0.001)
    playback = client.get(clip["playback_url"], headers={"Range": "bytes=0-63"})
    assert playback.status_code == 206, playback.content[:256]
    path, _ = review_media(client.app.state.catalog, clip["id"])
    assert not media.probe_video(path)["has_audio"]
    assert media.probe_video(path)["duration"] == pytest.approx(0.98, abs=0.001)
    original = probe_frame_timing(source)["timestamps"]
    assert len(original) == 30
    assert probe_frame_timing(path)["timestamps"] == pytest.approx(original, abs=0.001)
