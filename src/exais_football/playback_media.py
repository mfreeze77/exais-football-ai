"""Silent study copies on the original playback clock and verified native working media."""

import json
import os
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory

from . import media
from .service import CatalogError, encode, file_sha256
from .workspace import managed_path, publish_artifact, run_bounded, workspace_lock

CLOCK_TOLERANCE = 0.001
CACHE_VERSION = 2


def native_copy_binding(catalog, clip_id, relative):
    """Look up the recorded bytes supplied to Kinovea independently of the playback cache."""
    with catalog.db.connection() as db:
        row = db.execute(
            "SELECT manifest FROM artifact_records WHERE kind='native_review_binding' "
            "AND clip_id=? AND json_extract(manifest,'$.working_path')=? LIMIT 1",
            (clip_id, relative),
        ).fetchone()
    return json.loads(row[0]) if row else None


def bind_native_copy(catalog, clip, target, digest):
    relative = target.relative_to(catalog.settings.data_dir).as_posix()
    with workspace_lock(catalog):
        existing = native_copy_binding(catalog, clip["id"], relative)
        if existing:
            if (existing["source_sha256"], existing["review_sha256"]) != (
                clip["source_sha256"],
                digest,
            ):
                raise CatalogError(
                    "review_copy_changed", "The saved native working copy differs", 409
                )
            return
        binding = {
            "clip_id": clip["id"],
            "source_sha256": clip["source_sha256"],
            "review_sha256": digest,
            "working_path": relative,
            "mute_source_audio": True,
            "start_seconds": 0,
            "end_seconds": clip["source_duration"],
        }
        publish_artifact(
            catalog, "native_review_binding", clip["id"], encode(binding).encode(), ".json", binding
        )


def _timeline(document):
    container = document.get("format", {})
    start = media._number(container.get("start_time"))
    duration = media._number(container.get("duration"))
    if start is None or duration is None or not 0 < duration <= media.MAX_DURATION_SECONDS:
        raise CatalogError(
            "playback_timing", "Cannot verify the source playback clock for muting", 422
        )
    return start, duration


def _mux(source, target, info, video_options, silence=None):
    audio_inputs, audio_output = [], ["-an"]
    if silence is not None:
        origin, duration = silence
        codec = {".webm": "libopus", ".mkv": "flac", ".avi": "pcm_s16le"}.get(target.suffix, "aac")
        audio_inputs = [
            "-itsoffset",
            f"{origin:.9f}",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r=48000:cl=mono:d={duration:.9f}",
        ]
        audio_output = ["-map", "1:a:0", "-c:a", codec, "-threads:a", "1"]
    media._run(
        [
            *media._ffmpeg_prefix(),
            *media._local_input_options(),
            "-copyts",
            "-i",
            str(source),
            *audio_inputs,
            "-map",
            f"0:{info['video_index']}",
            "-c:v",
            "copy",
            *video_options,
            *audio_output,
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-avoid_negative_ts",
            "disabled",
            "-fflags",
            "+bitexact",
            *(["-f", "mp4"] if source.suffix == ".m4v" else []),
            str(target),
        ],
        timeout=media.EXPORT_TIMEOUT,
        purpose="Prepare muted study playback",
    )
    return media._probe_document(target)


def _verify_silence(path):
    # Compare all decoded PCM against the same length of independently zeroed PCM.
    hash_output = ["-c:a", "pcm_s32le", "-f", "hash", "-hash", "sha256", "pipe:1"]
    hashes = media._run(
        [
            *media._ffmpeg_prefix(),
            *media._local_input_options(),
            "-i",
            str(path),
            "-filter_complex",
            "[0:a:0]aformat=sample_fmts=s32,asplit=2[actual][ref];[ref]volume=0:precision=fixed[zero]",
            "-map",
            "[actual]",
            *hash_output,
            "-map",
            "[zero]",
            *hash_output,
        ],
        timeout=media.VERIFY_TIMEOUT,
        purpose="Verify the generated silent timing track",
    ).splitlines()
    empty = b"SHA256=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    if len(hashes) != 2 or hashes[0] != hashes[1] or hashes[0] == empty:
        raise CatalogError(
            "playback_verification", "The timing track failed its silence check", 422
        )


def _picture_signatures(stream, decoded):
    time_base = None
    for raw in stream:
        line = raw.strip()
        if line.startswith(b"#tb 0:"):
            time_base = media._rate(line.split(b":", 1)[1].strip().decode("ascii"))
        if not line or line.startswith(b"#"):
            continue
        fields = [field.strip() for field in line.split(b",")]
        if decoded and time_base and len(fields) == 6:
            yield int(fields[2]) * time_base, fields[-1]
        elif not decoded and len(fields) == 3 and fields[-1].startswith(b"SHA256:"):
            yield media._number(fields[0]), (fields[1], fields[2])
        else:
            yield None, None


def _verify_video_clock(source, target, source_index, source_origin, target_origin, folder):
    # Ordinary remuxes preserve compressed packet payloads, presentation times and flags.
    # A container can change packet layout or edit-list discard flags: in that case
    # compare the actual decoded pictures and their PTS. Both comparisons stream from disk.
    clocks = folder / "clocks"
    clocks.mkdir()
    for decoded in (False, True):
        for path, index, name in ((source, source_index, "source"), (target, 0, "muted")):
            signature = str(clocks / name)
            if decoded:
                args = [
                    *media._ffmpeg_prefix(),
                    *media._local_input_options(),
                    "-copyts",
                    "-i",
                    str(path),
                    "-map",
                    f"0:{index}",
                    "-fps_mode",
                    "passthrough",
                    "-enc_time_base",
                    "demux",
                    "-c:v",
                    "rawvideo",
                    "-threads:v",
                    "1",
                    "-f",
                    "framehash",
                    signature,
                ]
            else:
                args = [
                    media._tool("ffprobe"),
                    "-v",
                    "error",
                    *media._local_input_options(),
                    "-select_streams",
                    str(index),
                    "-show_packets",
                    "-show_data_hash",
                    "sha256",
                    "-show_entries",
                    "packet=pts_time,flags,data_hash:packet_side_data=",
                    "-of",
                    "csv=p=0",
                    "-o",
                    signature,
                    str(path),
                ]
            run_bounded(
                args,
                cwd=clocks,
                timeout=media.VERIFY_TIMEOUT,
                quota_dir=clocks,
                quota_bytes=512 * 1024**2,
            )
        with (clocks / "source").open("rb") as original, (clocks / "muted").open("rb") as rendered:
            count = 0
            for a, b in zip_longest(
                _picture_signatures(original, decoded), _picture_signatures(rendered, decoded)
            ):
                if a is None or b is None or a[0] is None or b[0] is None or a[1] != b[1]:
                    break
                if abs((a[0] - source_origin) - (b[0] - target_origin)) > CLOCK_TOLERANCE:
                    break
                count += 1
            else:
                if count:
                    return "decoded_frames" if decoded else "copied_packets"
    raise CatalogError(
        "playback_timing", "The muted copy could not preserve every picture and timestamp", 422
    )


def _prepare(source, staged):
    document = media._probe_document(source)
    info = media._parse_probe(document)
    start, length = _timeline(document)
    video_options = []
    edit_end = None
    if source.suffix in {".mp4", ".m4v", ".mov"}:
        # These containers can store reference packets beyond the end of a video
        # edit, flagged discard by the demuxer. Remuxing can expose that last frame.
        stream = next(s for s in document["streams"] if s["index"] == info["video_index"])
        beginning = media._number(stream.get("start_time"))
        span = media._number(stream.get("duration"))
        if beginning is not None and span is not None:
            edit_end = beginning + span
            video_options = ["-bsf:v", f"noise=drop=gte(pts*tb\\,{edit_end:.9f})"]
    candidate = _mux(source, staged, info, video_options)
    out_start, out_length = _timeline(candidate)
    if edit_end is not None and out_length > length + CLOCK_TOLERANCE:
        # A QuickTime edit can end partway through a displayed picture. Packet
        # copy kept its presentation time but may have restored its full duration.
        # When the demuxer omits a duration, use the next decode time if present.
        # For the last packet use the remaining interval up to the edit end.
        packet_duration = "if(gt(DURATION,0),DURATION,if(gt(NEXT_DTS,DTS),NEXT_DTS-DTS,INF))"
        video_options[-1] += (
            f",setts=pts=PTS:dts=DTS:duration='min({packet_duration},"
            f"max(1,round({edit_end:.9f}/TB)-PTS))'"
        )
        candidate = _mux(source, staged, info, video_options)
        out_start, out_length = _timeline(candidate)
    mode = "video_only"
    if abs(out_start - start) > CLOCK_TOLERANCE or abs(out_length - length) > CLOCK_TOLERANCE:
        # Dropping the original sound can remove a leading gap or a trailing hold.
        # Supply an independent zero-valued track to carry the original container clock.
        mode = "generated_silence"
        audio_start, audio_length = start, length
        for _ in range(2):
            candidate = _mux(source, staged, info, video_options, (audio_start, audio_length))
            out_start, out_length = _timeline(candidate)
            if (
                abs(out_start - start) <= CLOCK_TOLERANCE
                and abs(out_length - length) <= CLOCK_TOLERANCE
            ):
                break
            # Some muxers include encoder delay or an absolute end time in format.duration.
            audio_start += start - out_start
            audio_length += length - out_length
            if not 0 < audio_length <= media.MAX_DURATION_SECONDS + abs(start):
                break
        if abs(out_start - start) > CLOCK_TOLERANCE or abs(out_length - length) > CLOCK_TOLERANCE:
            raise CatalogError(
                "playback_timing",
                "Cannot preserve this container's playback timing when muted",
                422,
            )
        _verify_silence(staged)
    check = media._parse_probe(candidate)
    if len(check["audio_streams"]) != int(mode == "generated_silence") or (
        check["width"],
        check["height"],
    ) != (info["width"], info["height"]):
        raise CatalogError("playback_verification", "The muted study copy failed verification", 422)
    verification = _verify_video_clock(
        source, staged, info["video_index"], start, out_start, staged.parent
    )
    return {
        "audio_mode": mode,
        "picture_verification": verification,
        "source_container_start_seconds": start,
        "source_container_duration_seconds": length,
        "frame_tolerance_seconds": CLOCK_TOLERANCE,
        "start_seconds": 0,
        "end_seconds": info["duration"],
    }


@lru_cache(maxsize=128)
def _digest(path: Path, fingerprint: tuple[int, ...]) -> str:
    return file_sha256(path)


def _file_digest(path: Path) -> str:
    stat = path.stat()
    return _digest(
        path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    )


def review_media(
    catalog, clip_id: str, *, mute_source_audio: bool | None = None
) -> tuple[Path, str]:
    clip = catalog.get_clip(clip_id)
    source = catalog.source_path(clip_id)
    source_hash = clip["source_sha256"]
    muted = clip["mute_source_audio"] if mute_source_audio is None else mute_source_audio
    if not muted:
        return source, source_hash
    if _file_digest(source) != source_hash:
        raise CatalogError("source_changed", "The original failed its saved hash check", 409)
    if not clip["has_audio"]:
        return source, source_hash
    root = catalog.settings.data_dir
    folder = f"cache/playback/{clip_id}/{source_hash}"
    output = managed_path(root, f"{folder}/study{source.suffix}", must_exist=False)
    receipt = managed_path(root, f"{folder}/manifest.json", must_exist=False)
    with workspace_lock(catalog):
        if output.is_file() and receipt.is_file():
            try:
                record = json.loads(receipt.read_text(encoding="utf-8"))
                digest = _file_digest(output)
                if (
                    record.get("schema_version") == CACHE_VERSION
                    and record.get("output_sha256") == digest
                    and record.get("source_sha256") == source_hash
                ):
                    return output, digest
            except (ValueError, AttributeError):
                pass
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output.parent) as tmp:
            staged = Path(tmp) / output.name
            timing = _prepare(source, staged)
            if _file_digest(source) != source_hash:
                raise CatalogError(
                    "source_changed", "The original changed during muted playback preparation", 409
                )
            digest = file_sha256(staged)
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(
                encode(
                    {
                        "schema_version": CACHE_VERSION,
                        **timing,
                        "clip_id": clip_id,
                        "source_sha256": source_hash,
                        "output_sha256": digest,
                        "mute_source_audio": True,
                    }
                ),
                encoding="utf-8",
            )
            os.replace(staged, output)
            os.replace(manifest, receipt)
            return output, digest
