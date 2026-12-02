"""Decoded arrow frames and soundtrack timing on a source-bound playlist timeline."""

import shutil

import pytest
from test_highlight_api import playlist, voice_upload, wait_for_job
from test_highlight_media import amplitudes, color_at, ffmpeg, options, segment

from exais_football.highlight_media import FPS, highlight_hold_frame, render_highlight

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required"
)


def test_arrow_freeze_on_portrait_film_keeps_both_mix_tracks(tmp_path):
    source, music, voice = (tmp_path / name for name in ("play.mp4", "music.wav", "voice.wav"))
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=blue:s=90x160:r=30:d=1.1",
        "-f",
        "lavfi",
        "-i",
        "sine=f=440:d=1.1",
        "-vf",
        "drawbox=c=red:t=fill:enable='gte(t,0.48)',drawbox=c=green:t=fill:enable='gte(t,0.6)'",
        "-af",
        "volume=0:enable='between(t,0.52,0.68)'",
        "-threads",
        "1",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        source,
    )
    ffmpeg("-f", "lavfi", "-i", "sine=f=660:d=0.4", music)
    ffmpeg("-f", "lavfi", "-i", "sine=f=880:d=0.5", voice)
    marked = {
        **segment(source, "first", 0.2, 1),
        "highlight_marker": {"at_seconds": 0.52, "x": 0.25, "y": 0.25},
    }
    second = {
        **segment(source, "second", 0, 0.2),
        "highlight_marker": {"at_seconds": 0.2, "x": 1, "y": 1},
        "mute_source_audio": True,
    }
    out = tmp_path / "highlight.mp4"
    result = render_highlight(
        [marked, second], out, **options(music=music, voice=voice, music_volume=25, voice_start=1)
    )
    assert result["verification"]["frame_count"] == 90
    first, second = result["segments"]
    assert first["arrow_freeze"] == {
        **marked["highlight_marker"],
        "source_sample_seconds": 0.5,
        "output_start_seconds": 0.3,
        "output_end_seconds": 2.3,
    }
    assert second["arrow_freeze"] is None
    assert second["output_start_seconds"] == 2.8

    # The source's active area within 1280x720 is 404x720, starting at x=438.
    # Read a small area inside the upward arrow's shaft at native output resolution.
    raw = ffmpeg(
        "-i",
        out,
        "-vf",
        "crop=2:2:538:214,scale=1:1",
        "-threads",
        "1",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    )
    gold_frames = [
        i
        for i, (r, g, b) in enumerate(zip(raw[::3], raw[1::3], raw[2::3], strict=True))
        if r > 170 and g > 140 and b < 90
    ]
    assert gold_frames == list(range(9, 69))
    for t, channel in [("0.1", 2), ("0.35", 0), ("2.27", 0), ("2.30", 0), ("2.55", 1), ("2.85", 2)]:
        pixel = color_at(out, t)
        assert pixel[channel] > max(v for i, v in enumerate(pixel) if i != channel) + 80, (t, pixel)
    for t, source_on, voice_on in [
        ("0.1", True, False),
        ("0.6", False, False),
        ("1.15", False, True),
        ("2.34", False, False),
        ("2.5", True, False),
        ("2.85", False, False),
    ]:
        film, backing, narration = amplitudes(out, t)
        assert film > 300 if source_on else film < 80
        assert narration > 300 if voice_on else narration < 80
        assert backing > 200


def test_last_fraction_of_a_frame_and_marker_outside_trim(tmp_path):
    path, out = tmp_path / "tiny.mp4", tmp_path / "result.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=green:s=32x32:r=10:d=1", "-threads", "1", path)
    clip = {
        **segment(path, "tail", 0.99, 1),
        "highlight_marker": {"at_seconds": 0.999, "x": 1, "y": 1},
    }
    result = render_highlight([clip], out, **options())
    assert result["verification"]["frame_count"] == 61
    assert result["segments"][0]["arrow_freeze"]["output_start_seconds"] == 0
    assert highlight_hold_frame({**clip, "start_seconds": 0.9995}, 1) is None
    assert highlight_hold_frame({**clip, "highlight_marker": None}, 1) is None


def test_marked_playlist_freezes_marker_at_enqueue(client, import_clip):
    clip = import_clip(client)
    url = f"/api/clips/{clip['id']}"
    marker = {"at_seconds": 0.51, "x": 0.5, "y": 0.7}
    response = client.patch(url, json={"version": clip["version"], "highlight_marker": marker})
    assert response.status_code == 200, response.text
    version = response.json()["version"]
    export_url = playlist(client, [clip["id"]]) + "/exports"
    jobs = client.app.state.work
    jobs.stop()
    job = client.post(
        export_url, data={"voice_start": clip["end_seconds"] + 0.2}, files={"voice": voice_upload()}
    )
    assert job.status_code == 202, job.text
    assert job.json()["snapshot"]["segments"][0]["highlight_marker"] == marker
    assert client.patch(url, json={"version": version, "highlight_marker": None}).status_code == 200
    jobs.run_once()
    finished = wait_for_job(client, job.json()["id"])
    assert finished["status"] == "complete", finished["error"]
    cut = finished["result"]["manifest"]["segments"][0]
    assert cut["version"] == version and cut["source_sha256"] == clip["source_sha256"]
    assert cut["arrow_freeze"]["output_start_seconds"] == pytest.approx(15 / FPS)
    assert cut["highlight_marker"] == marker
