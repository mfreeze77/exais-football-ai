"""Human metadata contracts. Model suggestions have separate contracts/storage."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .tagging import normalize_tag

Phase = Literal["offense", "defense", "special_teams", "other"]
ReviewStatus = Literal["new", "review", "approved", "needs_work"]
Title = Annotated[str, Field(min_length=1, max_length=240)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class GameCreate(Contract):
    title: Title
    opponent: Annotated[str, Field(min_length=1, max_length=160)]
    date: Annotated[str, Field(max_length=32)] = ""
    season: Annotated[str, Field(max_length=40)] = ""
    notes: Annotated[str, Field(max_length=10000)] = ""


PlayerName = Annotated[str, Field(min_length=1, max_length=160)]
Jersey = Annotated[str, Field(max_length=12)]
Position = Annotated[str, Field(max_length=64)]
StatLine = Annotated[str, Field(max_length=2000)]


class PlayerCreate(Contract):
    name: PlayerName
    jersey: Jersey = ""
    position: Position = ""
    stat_line: StatLine = ""


class PlayerPatch(Contract):
    version: Annotated[int, Field(strict=True, ge=1)]
    name: PlayerName | None = None
    jersey: Jersey | None = None
    position: Position | None = None
    stat_line: StatLine | None = None

    @model_validator(mode="after")
    def check_changes(self):
        changes = self.model_fields_set - {"version"}
        if not changes or any(getattr(self, key) is None for key in changes):
            raise ValueError("Supply at least one profile change. Use an empty string to clear it.")
        return self


class HighlightMarker(Contract):
    at_seconds: Annotated[float, Field(strict=True, ge=0)]
    x: Annotated[float, Field(strict=True, ge=0, le=1)]
    y: Annotated[float, Field(strict=True, ge=0, le=1)]
    direction: Literal["down", "up"] = "down"
    player_id: UUID | None = None

    @classmethod
    def from_storage(cls, raw: str | None) -> dict | None:
        """Apply current defaults to a live clip, including pre-direction markers."""
        if raw is None:
            return None
        return cls.model_validate_json(raw).model_dump(mode="json", exclude_none=True)


class ClipPatch(Contract):
    version: Annotated[int, Field(strict=True, ge=1)]
    title: Title | None = None
    game_id: UUID | None = None
    phase: Phase | None = None
    review_status: ReviewStatus | None = None
    favorite: bool | None = None
    mute_source_audio: bool | None = None
    highlight_marker: HighlightMarker | None = None
    archived: bool | None = None
    description: Annotated[str, Field(max_length=10000)] | None = None
    start_seconds: Annotated[float, Field(ge=0)] | None = None
    end_seconds: Annotated[float, Field(gt=0)] | None = None
    tags: Annotated[list[str], Field(max_length=40)] | None = None
    player_ids: Annotated[list[UUID], Field(max_length=40)] | None = None

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, value):
        if value is None:
            return value
        return sorted({normalize_tag(tag) for tag in value})

    @model_validator(mode="after")
    def reject_null_updates(self):
        for name in self.model_fields_set - {"game_id", "highlight_marker"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if self.player_ids is not None and len(set(self.player_ids)) != len(self.player_ids):
            raise ValueError("Player IDs must be unique")
        return self


class NoteCreate(Contract):
    body: Annotated[str, Field(min_length=1, max_length=10000)]
    at_seconds: Annotated[float, Field(ge=0)] | None = None


class RestoreRequest(Contract):
    version: Annotated[int, Field(strict=True, ge=1)]
    current_version: Annotated[int, Field(strict=True, ge=1)]


class PlaylistCreate(Contract):
    title: Title
    description: Annotated[str, Field(max_length=10000)] = ""


class PlaylistItems(Contract):
    clip_ids: Annotated[list[UUID], Field(max_length=1000)]

    @field_validator("clip_ids")
    @classmethod
    def unique_ids(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("A clip can only appear once in a playlist")
        return value


class AnalysisReview(Contract):
    status: Literal["accepted", "rejected", "unreviewed"]


class EmptyRequest(Contract):
    pass
