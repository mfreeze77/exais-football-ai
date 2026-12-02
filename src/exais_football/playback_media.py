"""Full-length, video-only study copies on the source timeline."""

import json
import os
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from . import media
from .service import CatalogError, encode, file_sha256
from .workspace import managed_path, workspace_lock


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
                    record.get("output_sha256") == digest
                    and record.get("source_sha256") == source_hash
                ):
                    return output, digest
            except (ValueError, AttributeError):
                pass
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output.parent) as tmp:
            staged = Path(tmp) / output.name
            info = media._parse_probe(media._probe_document(source))
            media._run(
                [
                    *media._ffmpeg_prefix(),
                    *media._local_input_options(),
                    "-copyts",
                    "-i",
                    str(source),
                    "-map",
                    f"0:{info['video_index']}",
                    "-c:v",
                    "copy",
                    "-an",
                    "-map_metadata",
                    "-1",
                    "-map_chapters",
                    "-1",
                    "-avoid_negative_ts",
                    "disabled",
                    *(["-f", "mp4"] if source.suffix == ".m4v" else []),
                    str(staged),
                ],
                timeout=media.EXPORT_TIMEOUT,
                purpose="Prepare muted study playback",
            )
            probe = media.probe_video(staged)
            if probe["has_audio"] or (probe["width"], probe["height"]) != (
                info["width"],
                info["height"],
            ):
                raise CatalogError(
                    "playback_verification", "The silent study copy failed verification", 422
                )
            digest = file_sha256(staged)
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(
                encode(
                    {
                        "clip_id": clip_id,
                        "source_sha256": source_hash,
                        "output_sha256": digest,
                        "start_seconds": 0,
                        "end_seconds": clip["source_duration"],
                        "mute_source_audio": True,
                    }
                ),
                encoding="utf-8",
            )
            os.replace(staged, output)
            os.replace(manifest, receipt)
            return output, digest
