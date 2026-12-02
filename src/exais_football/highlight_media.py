"""Ordered highlight cuts with one stereo mix and source-bound timeline verification."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

from .media import (
    MAX_DURATION_SECONDS,
    PROBE_TIMEOUT,
    MediaError,
    _black_preroll,
    _commit_output,
    _ffmpeg_prefix,
    _local_input_options,
    _number,
    _parse_probe,
    _probe_document,
    _run,
    _sha256,
    _source,
    _target,
    _tool,
)
from .service import CatalogError
from .workspace import run_bounded

WIDTH, HEIGHT, FPS, SAMPLE_RATE = 1280, 720, 30, 48_000
HOLD_FRAMES = 2 * FPS
AUDIO_FORMATS = "mov,matroska,webm,mp3,wav,aiff,flac,ogg,aac"


def cut_frame_count(start: float, end: float) -> int:
    return max(1, math.floor((end - start) * FPS + 0.5))


def highlight_hold_frame(segment, frames):
    marker = segment.get("highlight_marker")
    if marker is None:
        return None
    if not isinstance(marker, dict):
        raise MediaError("invalid_marker", "The highlight arrow is invalid.")
    at, x, y = (_number(marker.get(k)) for k in ("at_seconds", "x", "y"))
    if at is None or x is None or y is None or not (0 <= x <= 1 and 0 <= y <= 1):
        raise MediaError("invalid_marker", "The highlight arrow needs a time and screen position.")
    if marker.get("direction", "down") not in ("down", "up"):
        raise MediaError(
            "invalid_marker", "Choose an up or down direction for the highlight arrow."
        )
    start, end = segment["start_seconds"], segment["end_seconds"]
    if not start <= at < end:
        return None
    return min(frames - 1, math.floor((at - start) * FPS + 1e-9))


def _write_arrow(path):
    """A transparent RGBA arrow with a dark outline. PAM needs no font or drawing library."""
    if path.exists():
        return

    def inside(x, y):
        return 0 <= y <= 50 and abs(x - 16) <= (4 if y < 29 else 16 * (50 - y) / 21)

    pixels = bytearray(
        b"P7\nWIDTH 33\nHEIGHT 51\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n"
    )
    for y in range(51):
        for x in range(33):
            if not inside(x, y):
                pixels.extend((0, 0, 0, 0))
            elif all(inside(x + dx, y + dy) for dx, dy in ((2, 0), (-2, 0), (0, 2), (0, -2))):
                pixels.extend((255, 218, 50, 255))
            else:
                pixels.extend((23, 23, 23, 255))
    path.write_bytes(pixels)


def _audio_options():
    return [
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        AUDIO_FORMATS,
        "-probesize",
        "10000000",
        "-analyzeduration",
        "10000000",
    ]


def probe_audio(path: Path) -> dict:
    """Inspect a local soundtrack, including browser recordings without a duration header."""
    path = _source(path)
    try:
        raw = _run(
            [
                _tool("ffprobe"),
                "-v",
                "error",
                "-max_alloc",
                "268435456",
                *_audio_options(),
                "-show_entries",
                "stream=codec_type,codec_name,duration:stream_disposition=attached_pic:"
                "format=format_name,duration",
                "-of",
                "json",
                "-i",
                str(path),
            ],
            timeout=PROBE_TIMEOUT,
            purpose="Soundtrack probing",
        )
        document = json.loads(raw)
        streams = document.get("streams", [])
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        if len(audio) != 1 or any(
            s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
            for s in streams
        ):
            raise MediaError("invalid_audio", "Choose an audio file with one soundtrack.")
        container = document["format"]
        duration = _number(audio[0].get("duration")) or _number(container.get("duration"))
        if duration is None:
            # MediaRecorder produces non-seekable WebM without final segment metadata.
            progress = _run(
                [
                    *_ffmpeg_prefix(),
                    *_audio_options(),
                    "-threads",
                    "2",
                    "-i",
                    str(path),
                    "-map",
                    "0:a:0",
                    "-af",
                    "asetpts=N/SR/TB",
                    "-t",
                    str(MAX_DURATION_SECONDS + 1),
                    "-progress",
                    "pipe:1",
                    "-nostats",
                    "-f",
                    "null",
                    "-",
                ],
                timeout=90,
                purpose="Measuring recorded audio",
            )
            times = [
                int(line.removeprefix(b"out_time_us="))
                for line in progress.splitlines()
                if line.startswith(b"out_time_us=") and line.split(b"=", 1)[1].isdigit()
            ]
            duration = max(times, default=0) / 1_000_000
        if not 0 < duration <= MAX_DURATION_SECONDS:
            raise MediaError("invalid_audio", "Soundtrack duration is unknown or outside limits.")
        return {
            "duration": duration,
            "duration_seconds": duration,
            "format_name": container["format_name"],
            "codec_name": audio[0]["codec_name"],
        }
    except (ValueError, UnicodeError, KeyError, TypeError) as exc:
        raise MediaError("invalid_audio", "Soundtrack metadata could not be read.") from exc
    except MediaError as exc:
        if exc.code == "media_process_failed":
            raise MediaError("invalid_audio", "The file is not supported, readable audio.") from exc
        raise


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise CatalogError("job_cancelled", "The owner cancelled this highlight export", 409)


def _encode_cut(source, info, start, end, frames, target, cancel, segment, hold_frame):
    # Keep keyframe preroll so a frame already on screen at the in-point can
    # still be sampled, even when a variable-rate source has a long hold.
    # Seeking the demuxer, even to 0, can jump to a late first video keyframe and
    # discard earlier audio packets. Read from the actual file start for those cuts.
    seek = 0.0 if start < info["video_delay"] else max(0.0, start - 1)
    input_seek = ["-ss", f"{seek:.9f}", "-noaccurate_seek"] if start >= info["video_delay"] else []
    samples = frames * (SAMPLE_RATE // FPS)
    audio_start = math.ceil((start - seek) * SAMPLE_RATE - 1e-7)
    audio_end = math.ceil((end - seek) * SAMPLE_RATE - 1e-7)
    scale = (
        f"scale=w='max(2,2*trunc(min({WIDTH},{HEIGHT}*dar)/2))':"
        f"h='max(2,2*trunc(min({HEIGHT},{WIDTH}/dar)/2))',setsar=1"
    )
    if end <= info["video_delay"]:
        video = (
            f"color=black:s=2x2:r={FPS},setsar={info['width']}/{info['height']}:max=32768,"
            f"trim=end_frame={frames},{scale}"
        )
    else:
        select = f"trim=end={end - seek:.9f}"
        if start < info["video_delay"]:
            # Feed the CFR sampler a frame beyond the final selected picture's PTS.
            # Hold that same picture, including when the source ends at the out-point.
            select += "," + _black_preroll(start - seek, pad_end=True)
        else:
            select = "settb=AVTB," + select
        video = (
            f"[0:{info['video_index']}]{select},"
            f"setpts=PTS-{round((start - seek) * 1_000_000)},tpad=stop_mode=clone:stop_duration=1,"
            f"fps={FPS}:start_time=0:round=up,trim=end_frame={frames},"
            f"setpts=PTS-STARTPTS,{scale}"
        )
    extra_input = []
    if hold_frame is not None:
        marker = segment["highlight_marker"]
        x, y = float(marker["x"]), float(marker["y"])
        arrow = target.parent / "arrow.pam"
        _write_arrow(arrow)
        extra_input = [
            "-protocol_whitelist",
            "file",
            "-f",
            "image2",
            "-pattern_type",
            "none",
            "-c:v",
            "pam",
            "-i",
            str(arrow),
        ]
        points_up = marker.get("direction", "down") == "up"
        direction = "vflip" if points_up else "null"
        top = f"(main_h-1)*{y:.12f}" + ("" if points_up else "-(overlay_h-1)")
        # Open a gap after the picked picture. CFR sampling holds it across the gap.
        # Padding also supplies that hold when the marker is on the final picture.
        video += (
            f",settb=1/{FPS},setpts='N+{HOLD_FRAMES}*gt(N,{hold_frame})',"
            f"tpad=stop_mode=clone:stop={HOLD_FRAMES},fps={FPS},"
            f"trim=end_frame={frames + HOLD_FRAMES}[held];"
            f"[1:v]{direction}[arrow];[held][arrow]overlay=x='(main_w-1)*{x:.12f}-(overlay_w-1)/2':"
            f"y='{top}':enable='between(n,{hold_frame},{hold_frame + HOLD_FRAMES - 1})'"
        )
    video += f",pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p[v]"
    if info["has_audio"] and not segment.get("mute_source_audio", False):
        audio = (
            f"[0:a:0]aresample={SAMPLE_RATE}:async=1:first_pts=0,"
            f"aformat=channel_layouts=stereo,apad,atrim=start_sample={audio_start}:"
            f"end_sample={audio_end},asetpts=N/SR/TB,apad=whole_len={samples},"
            f"atrim=end_sample={samples}"
        )
        if hold_frame == 0:
            audio += f",adelay={HOLD_FRAMES * (SAMPLE_RATE // FPS)}S:all=1"
        elif hold_frame is not None:
            split = hold_frame * (SAMPLE_RATE // FPS)
            audio += (
                f",asplit[pre][post];[pre]atrim=end_sample={split},asetpts=N/SR/TB[left];"
                f"[post]atrim=start_sample={split},asetpts=N/SR/TB[right];"
                f"anullsrc=r={SAMPLE_RATE}:cl=stereo,"
                f"atrim=end_sample={HOLD_FRAMES * (SAMPLE_RATE // FPS)}[silent];"
                "[left][silent][right]concat=n=3:v=0:a=1"
            )
        audio += "[a]"
    else:
        if hold_frame is not None:
            samples += HOLD_FRAMES * (SAMPLE_RATE // FPS)
        audio = f"anullsrc=r={SAMPLE_RATE}:cl=stereo,atrim=end_sample={samples}[a]"
    run_bounded(
        [
            *_ffmpeg_prefix(),
            *_local_input_options(),
            "-threads",
            "2",
            *input_seek,
            "-t",
            f"{end - seek + 1:.9f}",
            "-i",
            str(source),
            *extra_input,
            "-filter_complex",
            video + ";" + audio,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:v",
            "libx264",
            "-r",
            str(FPS),
            "-fps_mode",
            "cfr",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-threads",
            "2",
            "-bf",
            "0",
            "-video_track_timescale",
            "90000",
            "-movie_timescale",
            "90000",
            "-c:a",
            "pcm_s16le",
            str(target),
        ],
        cwd=target.parent,
        cancel=cancel,
        quota_dir=target.parent,
        timeout=600,
    )


def _stream_timing(path, cancel):
    raw = run_bounded(
        [
            _tool("ffprobe"),
            "-v",
            "error",
            *_local_input_options(),
            "-show_entries",
            "stream=codec_type,codec_name,nb_frames,start_time,duration,width,height,channels,sample_rate",
            "-of",
            "json",
            str(path),
        ],
        cwd=path.parent,
        cancel=cancel,
        timeout=PROBE_TIMEOUT,
    )
    try:
        streams = json.loads(raw)["streams"]
        video, audio = streams
        if (
            video["codec_name"] != "h264"
            or (video["width"], video["height"]) != (WIDTH, HEIGHT)
            or audio["codec_type"] != "audio"
            or audio["channels"] != 2
            or int(audio["sample_rate"]) != SAMPLE_RATE
        ):
            raise ValueError("Unexpected highlight stream profile")
        return {
            "frames": int(video["nb_frames"]),
            "duration": float(video["duration"]),
            "audio_duration": float(audio["duration"]),
            "audio_codec": audio["codec_name"],
            "video_start": float(video["start_time"]),
            "audio_start": float(audio["start_time"]),
        }
    except (ValueError, TypeError, KeyError) as exc:
        raise MediaError(
            "highlight_verification_failed", "Unexpected highlight stream data."
        ) from exc


def _verify_timing(path, frames, codec, cancel):
    timing = _stream_timing(path, cancel)
    duration = frames / FPS
    if (
        timing["frames"] != frames
        or abs(timing["duration"] - duration) > 0.00001
        or timing["audio_codec"] != codec
        or abs(timing["audio_duration"] - duration) > 0.002
        or abs(timing["video_start"]) > 0.00001
        or abs(timing["audio_start"]) > 0.002
    ):
        raise MediaError("highlight_timing_mismatch", "The rendered timeline failed verification.")
    return timing


def _mix(cuts, target, music, voice, gains, voice_start, total, cancel):
    # The concat demuxer only receives our private, generated relative filenames.
    # ffconcat stores microseconds. Round absolute boundaries so many short cuts
    # cannot accumulate timeline drift in the remuxed streams.
    listing = target.parent / "cuts.ffconcat"
    boundaries = ["ffconcat version 1.0"]
    elapsed_us = elapsed_frames = 0
    for path, frames in cuts:
        elapsed_frames += frames
        end_us = round(elapsed_frames * 1_000_000 / FPS)
        boundaries.extend([f"file {path.name}", f"duration {(end_us - elapsed_us) / 1e6:.6f}"])
        elapsed_us = end_us
    listing.write_text("\n".join(boundaries) + "\n", encoding="ascii")
    inputs = [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "concat,mov",
        "-f",
        "concat",
        "-safe",
        "1",
        "-i",
        str(listing),
    ]
    filters = [f"[0:a:0]volume={gains[0] / 100:.9f}[source]"]
    tracks = ["[source]"]
    for path, name, gain in [(music, "music", gains[1]), (voice, "voice", gains[2])]:
        if path is None:
            continue
        index = len(tracks)
        if name == "music":
            inputs += ["-stream_loop", "-1"]
        inputs += [*_audio_options(), "-threads", "2", "-i", str(path)]
        delay = f",adelay={round(voice_start * SAMPLE_RATE)}S:all=1" if name == "voice" else ""
        filters.append(
            f"[{index}:a:0]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo,"
            f"asetpts=N/SR/TB,volume={gain / 100:.9f}{delay},atrim=end={total:.9f}[{name}]"
        )
        tracks.append(f"[{name}]")
    filters.append(
        f"{''.join(tracks)}amix=inputs={len(tracks)}:duration=first:normalize=0,"
        "alimiter=limit=0.98:level=0:latency=1[mixed]"
    )
    run_bounded(
        [
            *_ffmpeg_prefix(),
            *inputs,
            "-filter_complex",
            ";".join(filters),
            "-map",
            "0:v:0",
            "-map",
            "[mixed]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-threads",
            "2",
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-movie_timescale",
            "90000",
            str(target),
        ],
        cwd=target.parent,
        cancel=cancel,
        quota_dir=target.parent,
        timeout=600,
    )


def render_highlight(
    segments,
    output: Path,
    *,
    music: Path | None,
    voice: Path | None,
    source_volume: float,
    music_volume: float,
    voice_volume: float,
    voice_start: float,
    cancel,
    stage,
) -> dict:
    """Create a verified, ordered MP4. Only publish after checks on all frozen sources."""
    if not segments:
        raise MediaError("empty_highlight", "Select at least one clip for the highlight.")
    gains = tuple(_number(value) for value in (source_volume, music_volume, voice_volume))
    if any(value is None or not 0 <= value <= 100 for value in gains):
        raise MediaError("invalid_volume", "Each soundtrack volume must be between 0 and 100.")
    offset = _number(voice_start)
    if offset is None or not 0 <= offset <= MAX_DURATION_SECONDS:
        raise MediaError("invalid_voice_start", "Voiceover start must be a valid timeline offset.")
    stage("preparing_highlight")
    sources = {}
    timeline = []
    total_frames = 0
    for segment in segments:
        _check_cancel(cancel)
        source = _source(segment["path"])
        output = _target(source, output, suffixes={".mp4"})
        if source not in sources:
            sources[source] = (_sha256(source), _parse_probe(_probe_document(source)))
        digest, info = sources[source]
        if digest != segment["source_sha256"]:
            raise MediaError("source_changed", "Highlight source differs from its saved hash.")
        start, end = _number(segment["start_seconds"]), _number(segment["end_seconds"])
        if start is None or end is None or not 0 <= start < end <= info["duration"] + 0.000001:
            raise MediaError("invalid_trim", "A highlight interval is outside its source video.")
        frames = cut_frame_count(start, end)
        hold_frame = highlight_hold_frame(segment, frames)
        timeline.append((source, segment, start, end, frames, hold_frame))
        total_frames += frames + (HOLD_FRAMES if hold_frame is not None else 0)
    duration = total_frames / FPS
    if duration > MAX_DURATION_SECONDS:
        raise MediaError("highlight_too_long", "The highlight exceeds the local duration limit.")
    if voice is not None and offset >= duration:
        raise MediaError("invalid_voice_start", "Voiceover must start before the highlight ends.")
    for soundtrack in (music, voice):
        if soundtrack is not None:
            _target(_source(soundtrack), output, suffixes={".mp4"})
    with tempfile.TemporaryDirectory(prefix=".highlight-", dir=output.parent) as temporary:
        root = Path(temporary)
        cuts, manifest = [], []
        elapsed_frames = 0
        for i, (source, segment, start, end, frames, hold_frame) in enumerate(timeline):
            stage(f"rendering_cut_{i + 1}_of_{len(timeline)}")
            digest, info = sources[source]
            path = root / f"cut{i}.mov"
            _encode_cut(source, info, start, end, frames, path, cancel, segment, hold_frame)
            arrow_freeze = None
            if hold_frame is not None:
                arrow_freeze = {
                    **segment["highlight_marker"],
                    "direction": segment["highlight_marker"].get("direction", "down"),
                    "source_sample_seconds": start + hold_frame / FPS,
                    "output_start_seconds": (elapsed_frames + hold_frame) / FPS,
                    "output_end_seconds": (elapsed_frames + hold_frame + HOLD_FRAMES) / FPS,
                }
                frames += HOLD_FRAMES
            timing = _verify_timing(path, frames, "pcm_s16le", cancel)
            cuts.append((path, timing["frames"]))
            manifest.append(
                {
                    "clip_id": segment["clip_id"],
                    "source_sha256": digest,
                    "start_seconds": start,
                    "end_seconds": end,
                    "output_start_seconds": elapsed_frames / FPS,
                    "output_end_seconds": (elapsed_frames + timing["frames"]) / FPS,
                    "source_has_audio": info["has_audio"],
                    "mute_source_audio": segment.get("mute_source_audio", False),
                    "arrow_freeze": arrow_freeze,
                }
            )
            elapsed_frames += timing["frames"]
        stage("mixing_highlight_audio")
        final = root / "highlight.mp4"
        _mix(cuts, final, music, voice, gains, offset, duration, cancel)
        stage("verifying_highlight")
        timing = _verify_timing(final, total_frames, "aac", cancel)
        run_bounded(
            [
                *_ffmpeg_prefix(),
                *_local_input_options(),
                "-threads",
                "2",
                "-i",
                str(final),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-threads",
                "2",
                "-f",
                "null",
                "-",
            ],
            cwd=root,
            timeout=600,
            cancel=cancel,
        )
        for source, (digest, _) in sources.items():
            _check_cancel(cancel)
            if _sha256(source) != digest:
                raise MediaError("source_changed", "A source changed during highlight rendering.")
        result = {
            "segments": manifest,
            "duration": timing["duration"],
            "width": WIDTH,
            "height": HEIGHT,
            "fps": FPS,
            "has_audio": True,
            "output_sha256": _sha256(final),
            "verification": {
                "full_decode": "passed",
                "video_codec": "h264",
                "audio_codec": "aac",
                "frame_count": total_frames,
                "audio_channels": 2,
                "audio_sample_rate": SAMPLE_RATE,
                "audio_duration_seconds": timing["audio_duration"],
            },
        }
        _check_cancel(cancel)
        _commit_output(final, output)
        return result
