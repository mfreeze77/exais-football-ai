# First milestone implementation contract

## Goal and ownership

A local application for importing existing video clips, non-destructive in/out selection, football metadata, timed notes, favorites, playlists, exports, and durable review records. Python 3.11+, FastAPI, SQLite, FFmpeg/ffprobe. Browser JS has no remote runtime dependencies.

Root owns `src/exais_football/{app,config,db,models,service,jobs,cli}.py`, packaging and API/integration tests. Media agent owns `media.py`, `integrations/`, and tests for those modules. UI agent owns `static/` and its UI guide. Roadmap agent owns `docs/tickets/`, product/architecture/research docs; root owns this file and final qualification evidence.

## API conventions

Prefix `/api`. Errors: `{ "error": { "code": "machine_code", "message": "Human-readable message" } }`. Lists of games/players/playlists are arrays. Clip list is `{items: Clip[], total: number}`. All times are seconds relative to the original uploaded file, never relative to an exported edit. IDs are opaque UUID strings. A source SHA-256 identifies bytes, not a person. All core endpoints are local-only. No delete-source endpoint.

### Clip object

`id, title, game_id (nullable), phase (offense|defense|special_teams|other), review_status (new|review|approved|needs_work), favorite (bool), archived (bool), description, start_seconds, end_seconds, duration (selected interval), source_duration, source_sha256, original_filename, width, height, fps, has_audio, mute_source_audio, camera_metadata, field_location, tags (string[]), player_ids (string[]), version (int), created_at, updated_at, source_url, playback_url, thumbnail_url`.

### Core routes

- `GET /health`: `{status, version, capabilities:{ffmpeg, ffprobe, kinovea, football_cv}}`; capability values have `available` and optional `reason`.
- `GET /stats`: `{clips, games, players, favorites, total_seconds}` (active clips).
- `GET /games`, `POST /games {title, opponent, date, season, notes}`. Returns game (`id` plus fields). Date/season/notes default empty; title and opponent required.
- `GET /players`, `POST /players {name, jersey, position}`. Returns player; jersey/position default empty.
- `POST /imports` accepts multipart `file` and optional `title`, `game_id` and `mute_source_audio`. It returns `{clip, duplicate:bool}`. A duplicate returns its existing clip with its saved settings.
- `GET /clips?q=&game_id=&player_id=&tag=&phase=&review_status=&favorite=&archived=false&limit=100&offset=0`.
- `GET /clips/{id}`. `PATCH /clips/{id}` accepts any editable Clip fields plus REQUIRED current `version`; stale edits return 409. `tags` and `player_ids` replace those lists. Immutable media fields cannot be changed. Trim must satisfy `0 <= start < end <= source_duration`.
- `GET /clips/{id}/source`, `GET /clips/{id}/thumbnail`. Source supports byte ranges/HEAD; thumbnail is optional and may return 404 if unavailable.
- `GET /clips/{id}/notes`, `POST /clips/{id}/notes {body, at_seconds}`. Note: `{id,clip_id,body,at_seconds,created_at}`. Timestamp is optional; otherwise must be within source duration. `DELETE /clips/{id}/notes/{note_id}` removes only that note.
- `GET /clips/{id}/history`: revision snapshots newest first. `POST /clips/{id}/restore {version, current_version}` restores editable metadata from a previous version and creates a new revision.
- `POST /clips/{id}/exports` with `{}` enqueues an accurate trim using the frozen source interval and audio preference. It returns a job.
- `GET /jobs`, `GET /jobs/{id}`, `GET /jobs/{id}/file`. Job: `{id,clip_id,status:queued|running|complete|failed,kind,created_at,updated_at,error,download_url,clip_version}`. On restart, interrupted jobs become failed; do not pretend they completed. UI polls pending exports only.
- `GET /tags`: `[{name,count}]`.
- `GET /playlists`, `POST /playlists {title,description}`. `GET /playlists/{id}` returns `{id,title,description,clip_ids,clips}`. `PUT /playlists/{id}/clips {clip_ids:[...]}` saves the whole ordered list; validates IDs/duplicates. No source copies.

### Integration routes (initial scope)

- `GET /clips/{id}/kinovea`: capability and handoff description; `POST /clips/{id}/kinovea/launch {}` launches only a configured local executable on Windows. No arbitrary command/executable in requests.
- `POST /clips/{id}/kinovea/annotations` multipart `file`: preserve a validated `.kva` sidecar, size bounded; `GET` downloads it. No claim of native two-way tag sync.
- `POST /clips/{id}/analysis` accepts imported football-cv suggestions with `source_sha256`, `upstream_revision`, `positions` (mapping of per-clip tracking ID to DL/LB/CB/S/OL/QB/RB/WR), and `notes` optional. Reject mismatched sources, malformed IDs/labels, non-finite data and unknown provider schema. Returns immutable suggestion record with `status:unreviewed`.
- `GET /clips/{id}/analysis` returns records. `PATCH /clips/{id}/analysis/{analysis_id} {status:accepted|rejected|unreviewed}` records human review; does not silently add roster identity or play/technique tags.

## Media module contract

`MediaError(code, message)` with attributes `.code/.message`.

`probe_video(path: Path) -> dict` keys `duration,width,height,fps,has_audio`; validate finite positive duration and dimensions. `generate_thumbnail(source: Path, destination: Path, at_seconds:float=0) -> Path`. `export_trim(source:Path,destination:Path,start_seconds:float,end_seconds:float) -> dict` reports probe of output, H.264 MP4, optional source audio mapped and encoded AAC, accurate trim, atomic replacement only after verification. `media_capabilities() -> dict` ffmpeg/ffprobe capability entries. Use PATH-resolved executables, command arrays, timeouts, `-nostdin`, local file-only processing, bounded resources.

## Integration module contract

`integrations/kinovea.py`: `capability(executable: str|None) -> dict`; `validate_kva(content:bytes) -> dict` (safe XML, no DTD/entities, root/schema checks, preserve original bytes), `launch(executable:str,video:Path) -> None` Windows only, no shell. Root handles workspace copying and path allowlisting.

`integrations/football_cv.py`: `validate_positions(payload:dict,source_sha256:str) -> dict` validates imported suggestion bundle; `build_run_command(python_executable:Path, video:Path, calibration:Path, data_dir:Path, play_id:str) -> list[str]` for optional external toolkit runner if feasible. Actual heavy model execution is not part of M1 acceptance. Record upstream pinned revision and license boundaries in docs. Ensure persistent play IDs/directory when preparing runner; do not claim automatic named roster identity.

## UI

Deliver a polished local film-room UI: clip grid/list, search + filters, game/player management, batch uploads with progress, useful empty states, video review with looping between in/out, mark-in/mark-out, editable title/tags/phase/review/player, favorites/archive, timed notes, export status/download, and playlist viewing. Keep keyboard shortcuts inactive while editing text. Preserve unsaved changes and avoid racey clip-selection responses. Use `textContent` or DOM APIs for user-provided strings. No demo content presented as the user's film. Review UI should state the AI import feature is advanced and model execution requires external setup.

## Testing and delivery

Use synthetic FFmpeg video with an audio tone to verify import, range playback, persistence, trims, real export duration/audio and immutable source hash. Verify duplicate import, optimistic concurrency, invalid relationships, path traversal/unsafe uploads, wrong-source AI results and note timestamps. Preserve meaningful failures in jobs. Build/install wheel in an isolated environment and prove static assets are included. Automated UI smoke in a local headless browser if available; otherwise report that gate unrun. Test fixtures are generated into temporary directories. No real film, model weights, credentials or database enters git.

## Schema-2 terminology extension (EFA-017)

[TAG_TAXONOMY.md](TAG_TAXONOMY.md) specifies the additional owner-managed groups,
alias namespace, preset lifecycle, and preview/apply routes. The existing clip
PATCH, history, `/tags`, and search response shapes remain compatible. Clip writes
and history restore now resolve current canonical names; previously recorded
snapshots, original media, and frozen export jobs remain unchanged. This is an
additive schema-2 upgrade, not full backup/restore or native/model qualification.

## Playlist highlight exports (EFA-049)

`POST /api/playlists/{playlist_id}/exports` accepts a local multipart form and returns a durable work job with HTTP 202. All form fields are optional. The form accepts `music` and `voice` as audio files, and `source_volume`, `music_volume`, and `voice_volume` as finite percentages from 0 to 100, with defaults of 100, 25 and 100. `voice_start` is a nonnegative offset in highlight seconds. For a submitted narration track it must fall before the end of the rendered timeline. Each track is limited to the smaller of 64 MiB and the configured import limit.

The UI sends `expected_clips` as a JSON array of ordered `{clip_id,version}` pairs. The server reads the playlist and its saved source intervals in one transaction with the queue insert. A changed order or revision returns HTTP 409. An empty playlist, invalid audio, or invalid mix returns HTTP 422. Uploads exceeding the limit return HTTP 413. Retrying a failed attempt uses its original snapshot.

`GET /api/work?kind=playlist_highlight` lists the 100 most recent matching jobs. `GET /api/work/{id}` reports progress, failures and the completed artifact's `result.download_url`. The adjacent artifact manifest records the ordered source clip IDs, hashes, revisions, source-relative in/out points, output intervals and audio mix. Input music and voice recordings are local, hash-checked artifacts. Each finished MP4 has an output checksum and passes a full decode before download.

## Camera ZIP imports (EFA-050)

`POST /api/imports/zip` accepts multipart `file` and optional `game_id`, `mute_source_audio` (default false) and `progress_id` (UUID). A processed archive returns HTTP 201 with counts `imported`, `duplicates`, `ignored`, `failed` and an ordered `items` list. Each member has a relative `path` and a `status` of `imported`, `duplicate`, `ignored` or `failed`. Imported and duplicate entries include a clip ID. Failed entries include an error code and message. Individual media failures permit earlier and later successful imports. The standard video import and hash-deduplication rules apply to every supported member.

The archive must be a single unencrypted ZIP with stored or Deflate-compressed entries. The archive and each expanded member are limited to the configured maximum upload size. Aggregate expanded size is limited to the smaller of four times that limit and 8 GiB, with at most 512 entries. Structural validation precedes ingestion. Hidden metadata files and unsupported extensions are ignored. `GET /api/imports/zip/{progress_id}/progress` returns `active`, plus `completed`, `total` and the current relative `path` while indexing. The POST response contains the final report.

## Embedded camera tags (EFA-051)

Clip responses include a read-only `camera_metadata` object backed by the source asset. Missing data yields an empty object or an omitted field. `location` contains decimal `latitude` and `longitude` plus optional `altitude_m`. `recorded_at` contains the ISO `value`, `precision` (`date` or `datetime`), `timezone` (`offset` or `unknown`) and `kind` (`recording` or `creation`). Each field identifies its `source_tag` and `source_scope` (`container` or `video_stream`). A separately supplied EXIF offset also identifies its `timezone_source_tag`. A camera recording tag takes precedence over a media creation tag. A source clock without a zone stays local and unspecified.

Ingestion reads recognized tags from the original using bounded ffprobe output. `POST /api/clips/{id}/camera-metadata` with `{}` rereads an existing original and returns the refreshed clip. The operation verifies its source SHA-256 before and after probing. A mismatch returns HTTP 409 with `source_changed`. The result is shared by every cut of that asset. Human review fields and revision numbers retain their values.

## Saved original-audio preference (EFA-052)

`mute_source_audio` is a boolean clip field with a default of false, including for legacy clip and job records. Single-video and ZIP imports accept the same optional multipart field for new clips. `PATCH /api/clips/{id}` and the film-study batch preview/apply/undo workflow support versioned updates. Alternative cuts inherit the initial value and can be changed independently. The source asset’s `has_audio` describes its actual streams.

`GET` and `HEAD /api/clips/{id}/playback` serve study media for the saved audio choice, with byte-range support. `/api/clips/{id}/source` continues to serve the original. Muted native handoffs use distinct working copies and source-relative timing. Trim exports, packaged videos and overlays omit source audio when the frozen cut is muted. Playlist highlights retain their continuous stereo mix, supplying silence for the game sound on each muted segment. Music and narration retain their own mix settings.

Muted study and native working copies preserve the original clock, duration and frame positions. When removing the original audio would shift a delayed first picture or shorten the file after the last picture, the working copy uses a generated silence track. Verification checks decoded silence and the visible-frame timestamps. New full-cut exports retain the final frames of delayed camera video. A change to the saved settings applies to subsequent exports.

## GPS field lookup (EFA-053)

Clip reads return a derived `field_location` alongside the embedded `camera_metadata`. Valid GPS yields `latitude`, `longitude`, `map_url`, `status` and `field`. The map link places a pin at the recorded camera coordinates. A single matching entry in the local field directory sets `status` to `matched` and supplies the field’s `name`, `locality` and `source_url`. With zero matches (`unknown`) or several possible matches (`ambiguous`), `field` is null. Missing GPS yields `field_location: null`.

The lookup reads the local directory and requires no external request. Its result applies to existing clips and other cuts of the same original. Field names come from the directory. Camera coordinates and their tag provenance remain available in `camera_metadata`.

`POST /api/clips/{id}/field-lookup` with `{}` runs an explicit nearby search for an `unknown` pin. The server sends a small search area around the clip’s GPS coordinates to OpenStreetMap, saves qualifying named American-football pitches to the local field directory and returns the refreshed clip. For any other pin state the endpoint returns the clip directly. An unavailable public lookup returns HTTP 503. Map data is attributed to [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

`POST /api/fields` accepts `{name, locality, latitude, longitude, radius_m, source_url}` for a verified venue. Supply the field’s coordinates, an integer matching radius of 10–150 metres and an HTTPS source URL. The optional locality defaults to an empty string. A new entry returns HTTP 201. An identical request returns the existing entry with HTTP 200. Conflicting details for the same name and coordinates return HTTP 409. The schema-5 SQLite catalog stores the directory and a full-library backup includes it.

## Library categories (EFA-054)

`GET /api/film-categories` returns the library’s nullable `home_field_id`, saved fields with stable `id`, `name` and `locality`, and the available `recording_days` in descending order. `PUT /api/film-categories/home` accepts a saved field UUID in `field_id`, or explicit null to clear the choice. An unknown field returns HTTP 404. Schema 6 assigns stable IDs to existing fields and preserves the directory and home choice across backup and restore.

Each clip exposes `recording_day` (ISO calendar date or null) and `game_site` (`home`, `away` or `unknown`). The day uses the original camera clock and requires an explicit recording tag. With a chosen home field, a pin uniquely matching that field is home. A pin outside its radius is away, even if the visiting field has no saved name. Missing GPS, an unset home field, or overlapping matches that include the home field produce an unknown game site. Uniquely matched fields include their stable ID in `field_location.field.id`.

`GET /api/clips` and saved-search filters support `recording_day` (date or `unknown`), `field_id` (UUID or `unknown` for no unique field) and `game_site`. All combine with the existing roster-player and study filters before pagination. Player assignments are human clip labels. Changing the home field updates the derived categories for existing and future clips.

## Playlist highlight arrow and freeze (EFA-055)

`PATCH /api/clips/{id}` accepts the clip’s current `version` and nullable `highlight_marker`. A marker has finite numeric `at_seconds`, `x` and `y` and accepts `direction` as `down` or `up`. Omitting the direction defaults to `down`. Time is relative to the original video, from zero up to its exclusive end. The arrow tip uses fractional coordinates from 0 to 1 in the displayed camera picture, measured from the upper left. Saving, replacing and clearing a marker participate in revision history.

Review and new playlist exports default older saved markers to down. Each new export snapshots the direction. Previously queued exports retain the orientation used when they were queued, including on retry.

Each queued playlist highlight snapshots the marker with its clip revision and source hash. A marker within the saved in/out interval inserts 60 frames at 30 fps with the arrow on the held picture. Markers outside the cut are inactive. Game audio pauses for those two seconds and resumes with the picture. Music and narration use the extended highlight timeline. Each segment’s manifest records its source range, output interval and optional `arrow_freeze` with the effective sample time and hold interval. Ordinary study playback and individual trim exports use the saved source interval.

## Roster-linked arrows and marking progress (EFA-056)

A marker accepts an optional roster `player_id` UUID. Set it to null to detach
the name while preserving the point. Linking an arrow adds the player to the
clip's roster assignments. Removing that player from the clip roster also
detaches their arrow identity. Old saved arrows retain their geometry and can
be named later by a human.

Clip reads expose `arrow_status`. A missing marker yields `needs_arrow`. A marker
outside the half-open trim interval yields `outside_trim`. An in-range marker
yields `identified` when linked, or `unassigned` when anonymous. List and
saved-search filters accept `arrow_status`, `marked_player_id` and
`marked_position`. Position comparisons ignore case. The player and position
filters include linked markers outside the trim unless narrowed by status.

`GET /api/players` returns `stat_line`, profile `version`, `assigned_clip_count`
and `marked_clip_count` alongside name, jersey and position. Counts include
active clips. The latter counts named arrows, including those outside a trim.
`PATCH /api/players/{id}` accepts the current version and one or more profile
fields. A stale version returns HTTP 409. The coach can supply up to 2,000
characters of statistics in `stat_line`. Schema 7 adds the profile version
and stat line to existing roster entries.

New playlist jobs include `marked_player` on each segment. A linked arrow
freezes the roster ID, name, jersey, position and stat line with the clip
revision. Anonymous segments have a null profile. The presentation in the
video remains the two-second arrow hold. The manifest carries the roster data.
