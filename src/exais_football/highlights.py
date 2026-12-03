"""Freeze playlist cuts and local audio together, then publish a verified highlight MP4."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, UploadFile
from pydantic import Field, TypeAdapter, ValidationError

from .highlight_media import (
    FPS,
    HOLD_FRAMES,
    cut_frame_count,
    highlight_hold_frame,
    probe_audio,
    render_highlight,
)
from .media import MAX_DURATION_SECONDS, MediaError
from .models import HighlightMarker
from .service import CatalogError, file_sha256
from .study_models import SelectedClip
from .workspace import managed_path, record_artifact, workspace_lock

AUDIO_LIMIT = 64 * 1024**2
KIND = "playlist_highlight"
Volume = Annotated[float, Form(ge=0, le=100, allow_inf_nan=False)]
Selection = TypeAdapter(Annotated[list[SelectedClip], Field(max_length=1000)])


def _stage_track(upload, target, limit):
    size, digest = 0, hashlib.sha256()
    with target.open("xb") as output:
        while chunk := upload.file.read(1024**2):
            size += len(chunk)
            if size > limit:
                raise CatalogError(
                    "audio_too_large", f"Each audio file must fit in {limit} bytes", 413
                )
            output.write(chunk)
            digest.update(chunk)
    if not size:
        raise CatalogError("empty_audio", "Choose a non-empty audio file", 422)
    metadata = probe_audio(target)
    name = (upload.filename or "Audio").replace("\\", "/").rsplit("/", 1)[-1]
    return {
        "name": "".join(c for c in name if c.isprintable())[:240],
        "sha256": digest.hexdigest(),
        "duration_seconds": metadata["duration_seconds"],
        "codec": metadata["codec_name"],
        "format": metadata["format_name"],
    }


def _queue(catalog, jobs, playlist_id, expected, uploads, mix):
    limit = min(AUDIO_LIMIT, catalog.settings.max_upload_bytes)
    with TemporaryDirectory(dir=catalog.settings.path("staging")) as folder:
        staged = {
            role: _stage_track(upload, Path(folder) / role, limit)
            for role, upload in uploads.items()
            if upload is not None
        }
        with workspace_lock(catalog), ExitStack() as rollback:

            def freeze(db):
                playlist = catalog._require(db, "playlists", playlist_id)
                segments = [
                    {
                        **row,
                        "mute_source_audio": bool(row["mute_source_audio"]),
                        "highlight_marker": HighlightMarker.from_storage(row["highlight_marker"]),
                    }
                    for row in db.execute(
                        "SELECT c.id AS clip_id,c.title,c.version,a.sha256 AS source_sha256,"
                        "c.start_seconds,c.end_seconds,c.mute_source_audio,c.highlight_marker "
                        "FROM playlist_items p "
                        "JOIN clips c ON c.id=p.clip_id JOIN assets a ON a.id=c.asset_id "
                        "WHERE p.playlist_id=? ORDER BY p.ordinal",
                        (playlist_id,),
                    )
                ]
                if not segments:
                    raise CatalogError("playlist_empty", "Add a clip to this playlist first", 422)
                if expected is not None and expected != [
                    (s["clip_id"], s["version"]) for s in segments
                ]:
                    raise CatalogError(
                        "version_conflict",
                        "The playlist order or a cut changed. Reopen Export playlist to review it.",
                        409,
                    )
                total_frames = 0
                marked_players = {}
                for segment in segments:
                    player_id = (segment["highlight_marker"] or {}).get("player_id")
                    if player_id and player_id not in marked_players:
                        player = catalog._require(db, "players", player_id)
                        marked_players[player_id] = {
                            key: player[key]
                            for key in ("id", "name", "jersey", "position", "stat_line")
                        }
                    segment["marked_player"] = marked_players.get(player_id)
                    frames = cut_frame_count(segment["start_seconds"], segment["end_seconds"])
                    if highlight_hold_frame(segment, frames) is not None:
                        frames += HOLD_FRAMES
                    total_frames += frames
                duration = total_frames / FPS
                if duration > MAX_DURATION_SECONDS:
                    raise CatalogError(
                        "highlight_too_long", "The highlight exceeds the local duration limit", 422
                    )
                if "voice" in staged and mix["voice_start"] >= duration:
                    raise CatalogError(
                        "voice_start", "Start narration before the highlight ends", 422
                    )
                tracks = {}
                for role, meta in staged.items():
                    relative = f"artifacts/{uuid4()}.audio"
                    destination = managed_path(
                        catalog.settings.data_dir, relative, must_exist=False
                    )
                    (Path(folder) / role).replace(destination)
                    rollback.callback(destination.unlink, missing_ok=True)
                    record = record_artifact(
                        db,
                        "highlight_audio",
                        None,
                        relative,
                        meta["sha256"],
                        {
                            **meta,
                            "role": role,
                            "playlist_id": playlist_id,
                            "segments": segments,
                        },
                    )
                    tracks[role] = {**meta, "artifact_id": record["id"]}
                return {
                    "schema_version": 4,
                    "playlist_id": playlist_id,
                    "playlist_title": playlist["title"],
                    "segments": segments,
                    "tracks": tracks,
                    "mix": mix,
                }

            job = jobs.enqueue(KIND, freeze)
            rollback.pop_all()
            return job


def _verify_track(path, track):
    if file_sha256(path) != track["sha256"]:
        raise CatalogError("audio_changed", "The saved highlight audio failed verification", 409)


def _output_path(attempt_id):
    return f"artifacts/highlight-{UUID(attempt_id)}.mp4"


def _discard_unregistered(catalog, db, relative):
    if db.execute("SELECT 1 FROM artifact_records WHERE path=?", (relative,)).fetchone() is None:
        managed_path(catalog.settings.data_dir, relative, must_exist=False).unlink(missing_ok=True)


def _recover_publications(catalog):
    # A hard stop after the rename and before SQLite commit can leave only the file.
    # Startup holds the instance lock. Examine only paths owned by in-flight attempts.
    with workspace_lock(catalog), catalog.db.connection() as db:
        running = db.execute("SELECT id FROM work_jobs WHERE kind=? AND status='running'", (KIND,))
        for row in running:
            _discard_unregistered(catalog, db, _output_path(row["id"]))


def _render(catalog, snapshot, cancel, stage):
    root = catalog.settings.data_dir
    segments = [
        {**s, "path": managed_path(root, catalog.asset(s["clip_id"])["path"])}
        for s in snapshot["segments"]
    ]
    if snapshot.get("schema_version", 1) < 3:
        # Retries and queued legacy exports retain the direction frozen by the old rule.
        for segment in segments:
            if marker := segment.get("highlight_marker"):
                segment["highlight_marker"] = {
                    **marker,
                    "direction": "up" if marker["y"] < 0.5 else "down",
                }
    tracks = {"music": None, "voice": None}
    for role, track in snapshot["tracks"].items():
        with catalog.db.connection() as db:
            row = db.execute(
                "SELECT path FROM artifact_records WHERE id=? AND kind='highlight_audio'",
                (track["artifact_id"],),
            ).fetchone()
        if not row:
            raise CatalogError("audio_missing", "The saved highlight audio is missing", 404)
        path = managed_path(root, row["path"])
        _verify_track(path, track)
        tracks[role] = path
    with TemporaryDirectory(dir=catalog.settings.path("staging")) as folder:
        output = Path(folder) / "highlight.mp4"
        try:
            validation = render_highlight(
                segments, output, **tracks, **snapshot["mix"], cancel=cancel, stage=stage
            )
        except MediaError as exc:
            raise CatalogError(exc.code, exc.message, 422) from exc
        manifest = {**snapshot, **validation, "work_attempt_id": stage.attempt_id}
        for frozen, rendered in zip(snapshot["segments"], manifest["segments"], strict=True):
            rendered.update(frozen)
        with workspace_lock(catalog):
            stage("publishing")
            for role, track in snapshot["tracks"].items():
                _verify_track(tracks[role], track)
            relative = _output_path(stage.attempt_id)
            destination = managed_path(root, relative, must_exist=False)
            try:
                with catalog.db.connection(write=True) as db:
                    result = record_artifact(
                        db, KIND, None, relative, validation["output_sha256"], manifest
                    )
                    stage.complete(db, result)
                    output.replace(destination)
            except BaseException:
                # The commit outcome can be ambiguous after an I/O error or interruption.
                with catalog.db.connection() as db:
                    _discard_unregistered(catalog, db, relative)
                raise
            return result


def router(catalog, jobs):
    routes = APIRouter(prefix="/api")
    jobs.register(
        KIND,
        lambda snapshot, cancel, stage: _render(catalog, snapshot, cancel, stage),
        recover_publications=lambda: _recover_publications(catalog),
    )

    @routes.post("/playlists/{playlist_id}/exports", status_code=202)
    def export_playlist(
        playlist_id: UUID,
        music: Annotated[UploadFile | None, File()] = None,
        voice: Annotated[UploadFile | None, File()] = None,
        source_volume: Volume = 100,
        music_volume: Volume = 25,
        voice_volume: Volume = 100,
        voice_start: Annotated[float, Form(ge=0, allow_inf_nan=False)] = 0,
        expected_clips: Annotated[str | None, Form(max_length=128 * 1024)] = None,
    ):
        expected = None
        if expected_clips is not None:
            try:
                expected = [
                    (str(c.clip_id), c.version) for c in Selection.validate_json(expected_clips)
                ]
            except ValidationError as exc:
                raise CatalogError(
                    "invalid_selection", "Provide the ordered clip IDs and versions", 422
                ) from exc
        return _queue(
            catalog,
            jobs,
            str(playlist_id),
            expected,
            {"music": music, "voice": voice},
            {
                "source_volume": source_volume,
                "music_volume": music_volume,
                "voice_volume": voice_volume,
                "voice_start": voice_start if voice is not None else 0,
            },
        )

    return routes
