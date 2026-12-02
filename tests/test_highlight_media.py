"""Decode actual highlight pixels and sound to check cuts, mixing and voice timing."""

from __future__ import annotations

import array
import hashlib
import math
import shutil
import subprocess
import threading

import pytest

from exais_football.highlight_media import FPS, probe_audio, render_highlight
from exais_football.media import MediaError
from exais_football.service import CatalogError

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg is required"
)


def ffmpeg(*arguments):
    return subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-threads",
            "2",
            "-filter_threads",
            "1",
            *map(str, arguments),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=40,
        shell=False,
    ).stdout


def segment(path, name, start, end):
    return {
        "path": path,
        "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "clip_id": name,
        "start_seconds": start,
        "end_seconds": end,
    }


def options(**changes):
    return {
        "music": None,
        "voice": None,
        "source_volume": 100,
        "music_volume": 100,
        "voice_volume": 100,
        "voice_start": 0,
        "cancel": None,
        "stage": lambda _: None,
        **changes,
    }


def color_at(video, time):
    return ffmpeg(
        "-ss",
        time,
        "-i",
        video,
        "-vf",
        "crop=2:2,scale=1:1",
        "-frames:v",
        "1",
        "-threads",
        "1",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    )


def amplitudes(video, time):
    raw = ffmpeg(
        "-ss",
        time,
        "-i",
        video,
        "-t",
        "0.1",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "pipe:1",
    )
    samples = array.array("h", raw)
    assert len(samples) == 800
    return [
        2
        / len(samples)
        * math.hypot(
            sum(s * math.cos(2 * math.pi * hz * i / 8000) for i, s in enumerate(samples)),
            sum(s * math.sin(2 * math.pi * hz * i / 8000) for i, s in enumerate(samples)),
        )
        for hz in (440, 660, 880)
    ]


def test_highlight_mixed_formats_sound_and_boundaries(tmp_path):
    first, second = tmp_path / "first.mp4", tmp_path / "second.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=red:s=96x64:r=25:d=1",
        "-f",
        "lavfi",
        "-i",
        "color=green:s=96x64:r=25:d=1",
        "-f",
        "lavfi",
        "-i",
        "sine=f=440:d=2",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        "2:a:0",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-c:a",
        "aac",
        first,
    )
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=blue:s=64x96:r=24:d=2",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        second,
    )
    music, voice = tmp_path / "music.wav", tmp_path / "voice.ogg"
    ffmpeg("-f", "lavfi", "-i", "sine=f=660:d=0.2", music)
    ffmpeg("-f", "lavfi", "-i", "sine=f=880:d=0.3", "-c:a", "libopus", voice)
    parts = [segment(first, "green", 1.05, 1.814), segment(second, "blue", 0.1, 1.12)]
    export = tmp_path / "export.mp4"
    result = render_highlight(
        parts, export, **options(music=music, voice=voice, music_volume=25, voice_start=1)
    )
    assert result["verification"]["full_decode"] == "passed"
    assert result["duration"] == pytest.approx(54 / FPS, abs=0.00001)
    assert result["segments"][0]["output_end_seconds"] == pytest.approx(23 / FPS)
    assert result["segments"][1]["output_start_seconds"] == pytest.approx(23 / FPS)
    assert [s["clip_id"] for s in result["segments"]] == ["green", "blue"]
    assert result["segments"][0]["start_seconds"] == 1.05
    assert result["segments"][0]["source_sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    assert result["output_sha256"] == hashlib.sha256(export.read_bytes()).hexdigest()
    red, green, blue = color_at(export, "0.5")
    assert green > max(red, blue) + 60
    red, green, blue = color_at(export, "0.80")
    assert blue > max(red, green) + 120
    original, backing, narration = amplitudes(export, "0.45")
    assert original > backing * 2 and backing > 200 and narration < 80
    original, backing, narration = amplitudes(export, "0.85")
    assert original < 80 and backing > 200 and narration < 80
    original, backing, narration = amplitudes(export, "1.07")
    assert original < 80 and narration > backing * 2 and backing > 200
    original, backing, narration = amplitudes(export, "1.52")
    assert original < 80 and backing > 200 and narration < 80


def test_recorder_audio_without_seekable_duration(tmp_path):
    recording = tmp_path / "recording"
    recording.write_bytes(
        ffmpeg("-f", "lavfi", "-i", "sine=f=640:d=0.32", "-c:a", "libopus", "-f", "webm", "pipe:1")
    )
    info = probe_audio(recording)
    assert info["codec_name"] == "opus" and info["duration_seconds"] == pytest.approx(
        0.32, abs=0.02
    )
    recording.write_bytes(b"Not audio")
    with pytest.raises(MediaError, match="supported"):
        probe_audio(recording)


def test_silent_highlight_tiny_last_cut_and_job_safety(tmp_path):
    first = tmp_path / "silent.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=32x32:r=10:d=1", "-threads", "1", first)
    part = segment(first, "tail", 0.99, 1)
    export = tmp_path / "highlight.mp4"
    result = render_highlight([part], export, **options())
    assert result["verification"]["frame_count"] == 1
    initial = export.read_bytes()
    with pytest.raises(MediaError, match="hash"):
        render_highlight([{**part, "source_sha256": "0" * 64}], export, **options())
    cancel = threading.Event()
    with pytest.raises(CatalogError, match="cancelled"):
        render_highlight(
            [part],
            export,
            **options(cancel=cancel, stage=lambda name: cancel.set() if "cut" in name else None),
        )
    assert export.read_bytes() == initial and not list(tmp_path.glob(".highlight-*"))


def test_rounding_holds_selected_picture_and_never_includes_excluded_audio(tmp_path):
    source = tmp_path / "boundary.mov"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=red:s=64x64:r=60:d=1",
        "-f",
        "lavfi",
        "-i",
        "aevalsrc='if(between(n,24720,24900),0.6*sin(2*PI*900*t),0)':s=48000:d=1",
        "-vf",
        "drawbox=color=blue:t=fill:enable='gte(n,31)'",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-c:a",
        "pcm_s16le",
        source,
    )
    # The sound exists only between these selections. Frame 31 turns blue at
    # 0.516667 s, between the first out-point and the second in-point.
    cuts = [segment(source, "before", 0.510, 0.515), segment(source, "after", 0.520, 0.526)]
    target = tmp_path / "highlight.mp4"
    result = render_highlight(cuts, target, **options())
    assert result["verification"]["frame_count"] == 2
    pixels = ffmpeg(
        "-i",
        target,
        "-vf",
        "crop=2:2,scale=1:1",
        "-threads",
        "1",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    )
    assert len(pixels) == 6
    assert pixels[0] > 200 and pixels[2] < 30
    assert pixels[3] < 30 and pixels[5] > 200
    pcm = ffmpeg("-i", target, "-map", "0:a:0", "-f", "s16le", "pipe:1")
    assert max(map(abs, array.array("h", pcm))) < 10
