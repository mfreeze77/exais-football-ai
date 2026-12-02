"""Import ordinary camera ZIP files into the catalog one video at a time."""

from __future__ import annotations

import logging
import sqlite3
import stat
import struct
import threading
import unicodedata
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from .media import MediaError
from .service import VIDEO_EXTENSIONS, CatalogError
from .workspace import managed_path

MAX_ENTRIES = 512
MAX_PATH_BYTES = 1024
MAX_DIRECTORY_BYTES = 2 * 1024**2
MAX_EXPANDED_BYTES = 8 * 1024**3
CHUNK = 1024**2
LOCAL_HEADER = struct.Struct("<4s2xHH16xHH")
logger = logging.getLogger(__name__)


class ZipProgress:
    """Only active local requests have progress. The final response carries all outcomes."""

    def __init__(self):
        self._active = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            return self._active.get(key, {"active": False})

    @contextmanager
    def track(self, key):
        if key is None:
            yield None
            return
        with self._lock:
            if key in self._active:
                raise CatalogError("import_in_progress", "This ZIP import is already active", 409)
            self._active[key] = {"active": True, "completed": 0, "total": 0, "path": None}

        def update(completed, total, path):
            with self._lock:
                self._active[key] = {
                    "active": True,
                    "completed": completed,
                    "total": total,
                    "path": path,
                }

        try:
            yield update
        finally:
            with self._lock:
                self._active.pop(key, None)


def _check_envelope(stream, limit):
    if stream.seek(0, 2) > limit:
        raise CatalogError("upload_size", "The ZIP exceeds the upload size limit", 413)
    # Use the stdlib ZIP/ZIP64 footer parser before ZipFile allocates its central directory.
    footer = zipfile._EndRecData(stream)
    if not footer:
        raise zipfile.BadZipFile("Missing ZIP directory")
    entries = footer[zipfile._ECD_ENTRIES_TOTAL]
    if (
        footer[zipfile._ECD_DISK_NUMBER]
        or footer[zipfile._ECD_DISK_START]
        or footer[zipfile._ECD_ENTRIES_THIS_DISK] != entries
    ):
        raise CatalogError("archive_multipart", "Combine the ZIP parts before importing", 415)
    if entries > MAX_ENTRIES or footer[zipfile._ECD_SIZE] > MAX_DIRECTORY_BYTES:
        raise CatalogError("archive_limits", "ZIP directory exceeds supported batch limits", 413)
    stream.seek(0)


def _check_encoding(flags, method):
    if flags & (1 | 0x40 | 0x2000):
        raise CatalogError("archive_encrypted", "Choose an unencrypted camera ZIP", 422)
    if method not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED} or flags & ~0x80E:
        raise CatalogError(
            "archive_compression", "Use a ZIP with stored or Deflate-compressed files", 415
        )


def _check_layout(archive, entries):
    # Check every local header before the first ingest. Damaged payloads can then
    # fail independently without allowing overlapping entries or a second filename.
    if not entries:
        return
    ordered = sorted(entries, key=lambda member: member.header_offset)
    boundaries = [member.header_offset for member in ordered[1:]] + [archive.start_dir]
    for member, end in zip(ordered, boundaries, strict=True):
        start = member.header_offset
        if start < 0 or start >= end:
            raise CatalogError(
                "archive_layout", "ZIP entries have invalid or overlapping ranges", 422
            )
        archive.fp.seek(start)
        header = archive.fp.read(LOCAL_HEADER.size)
        if len(header) < LOCAL_HEADER.size or header[:4] != b"PK\x03\x04":
            continue  # archive.open reports this damaged member when it is processed.
        _, flags, method, name_bytes, extra_bytes = LOCAL_HEADER.unpack(header)
        _check_encoding(flags, method)
        if start + LOCAL_HEADER.size + name_bytes + extra_bytes + member.compress_size > end:
            raise CatalogError("archive_layout", "ZIP entries overlap other archive data", 422)
        if name_bytes > MAX_PATH_BYTES:
            raise CatalogError("unsafe_path", "The ZIP contains an overly long local path", 422)
        name = archive.fp.read(name_bytes).decode("utf-8" if flags & 0x800 else "cp437")
        if name != member.orig_filename or method != member.compress_type:
            raise CatalogError("archive_layout", "A ZIP entry disagrees with its directory", 422)


def _validate(archive, folder, member_limit):
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES:
        raise CatalogError("archive_limits", f"A ZIP may contain up to {MAX_ENTRIES} entries", 413)
    seen = set()
    directories = set()
    files = set()
    expanded = 0
    for info in entries:
        name = info.orig_filename.removesuffix("/")
        if (
            not name
            or len(name.encode("utf-8")) > MAX_PATH_BYTES
            or any(len(part.encode("utf-8")) > 255 for part in name.split("/"))
        ):
            raise CatalogError(
                "unsafe_path", "The ZIP contains an invalid or overly long path", 422
            )
        managed_path(folder, name, must_exist=False)
        key = unicodedata.normalize("NFC", name).casefold()
        parents = {str(p) for p in PurePosixPath(key).parents}
        if key in seen or files & parents or (not info.is_dir() and key in directories):
            raise CatalogError(
                "archive_duplicate", "ZIP paths must be distinct and unambiguous", 422
            )
        seen.add(key)
        directories.update(parents)
        (directories if info.is_dir() else files).add(key)
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (
            kind not in {0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG}
            or info.external_attr & 0x400  # Windows reparse point
        ):
            raise CatalogError(
                "archive_member_type", "ZIP links and special files cannot be imported", 422
            )
        _check_encoding(info.flag_bits, info.compress_type)
        if info.file_size > member_limit:
            raise CatalogError("archive_limits", "A ZIP entry exceeds the file size limit", 413)
        expanded += info.file_size
        if expanded > min(MAX_EXPANDED_BYTES, 4 * member_limit):
            raise CatalogError(
                "archive_limits", "The expanded ZIP exceeds the batch size limit", 413
            )
    _check_layout(archive, entries)
    return [entry for entry in entries if not entry.is_dir()]


def _skip(path):
    return path.suffix.lower() not in VIDEO_EXTENSIONS or any(
        part.startswith("._")
        or part.casefold() in {"__macosx", ".appledouble", ".spotlight-v100", ".trashes"}
        for part in path.parts
    )


def _import_member(catalog, archive, info, staged, game_id, mute):
    path = PurePosixPath(info.filename)
    row = {"path": info.filename}
    if _skip(path):
        return {**row, "status": "ignored"}
    try:
        with archive.open(info) as source, staged.open("xb") as output:
            size = 0
            while chunk := source.read(CHUNK):
                size += len(chunk)
                if size > info.file_size:
                    raise zipfile.BadZipFile("Member size mismatch")
                output.write(chunk)
            if size != info.file_size:
                raise zipfile.BadZipFile("Truncated ZIP member")
        imported = catalog.ingest(
            staged, path.name, "", game_id, **({"mute_source_audio": True} if mute else {})
        )
        return {
            **row,
            "status": "duplicate" if imported["duplicate"] else "imported",
            "clip_id": imported["clip"]["id"],
        }
    except (CatalogError, MediaError) as error:
        return {**row, "status": "failed", "error": {"code": error.code, "message": error.message}}
    except (zipfile.BadZipFile, zlib.error, EOFError):
        return {
            **row,
            "status": "failed",
            "error": {
                "code": "corrupt_member",
                "message": "This ZIP entry is damaged or incomplete.",
            },
        }
    except (OSError, sqlite3.Error):
        logger.exception("Storage failed during a ZIP video import")
        return {
            **row,
            "status": "failed",
            "error": {
                "code": "import_storage",
                "message": "Check library storage and permissions.",
            },
        }
    finally:
        staged.unlink(missing_ok=True)


def import_zip(catalog, stream, game_id, mute=False, progress=None):
    limit = catalog.settings.max_upload_bytes
    if game_id:
        with catalog.db.connection() as db:
            catalog._require(db, "games", game_id)
    try:
        _check_envelope(stream, limit)
        with (
            TemporaryDirectory(dir=catalog.settings.path("staging")) as folder,
            zipfile.ZipFile(stream) as archive,
        ):
            entries = _validate(archive, Path(folder), limit)
            rows = []
            for index, info in enumerate(entries):
                if progress:
                    progress(index, len(entries), info.filename)
                rows.append(
                    _import_member(
                        catalog, archive, info, Path(folder) / "clip.upload", game_id, mute
                    )
                )
    except (zipfile.BadZipFile, UnicodeError, NotImplementedError, EOFError, struct.error) as error:
        raise CatalogError(
            "invalid_archive", "Choose an intact, single-part camera ZIP", 422
        ) from error
    return {
        "imported": sum(item["status"] == "imported" for item in rows),
        "duplicates": sum(item["status"] == "duplicate" for item in rows),
        "failed": sum(item["status"] == "failed" for item in rows),
        "ignored": sum(item["status"] == "ignored" for item in rows),
        "items": rows,
    }
