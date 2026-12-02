"""Read embedded camera metadata from the original shared by a clip and its alternate cuts."""

from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import ValidationError

from .field_locations import RECORDING_DAY_SQL, FieldReference, store_field
from .field_lookup import discover_mapped_fields
from .media import probe_video
from .models import Contract, EmptyRequest
from .service import CatalogError, encode, file_sha256
from .workspace import managed_path


class HomeFieldChoice(Contract):
    field_id: UUID | None


def film_categories(db):
    home = db.execute("SELECT field_id FROM film_home_field WHERE singleton=1").fetchone()
    return {
        "home_field_id": home[0] if home else None,
        "fields": [
            dict(row)
            for row in db.execute(
                "SELECT id,name,locality FROM football_fields ORDER BY name,locality,id"
            )
        ],
        "recording_days": [
            row[0]
            for row in db.execute(
                f"SELECT DISTINCT {RECORDING_DAY_SQL} AS recording_day FROM assets a "
                "WHERE recording_day IS NOT NULL ORDER BY recording_day DESC"
            )
        ],
    }


def router(catalog) -> APIRouter:
    api = APIRouter(prefix="/api")

    @api.get("/film-categories")
    def get_categories():
        with catalog.db.connection() as db:
            return film_categories(db)

    @api.put("/film-categories/home")
    def set_home_field(body: HomeFieldChoice):
        with catalog.db.connection(write=True) as db:
            if body.field_id is None:
                db.execute("DELETE FROM film_home_field WHERE singleton=1")
            else:
                field_id = str(body.field_id)
                if not db.execute(
                    "SELECT id FROM football_fields WHERE id=?", (field_id,)
                ).fetchone():
                    raise CatalogError("unknown_field", "Choose a field saved in this library", 404)
                db.execute(
                    "INSERT INTO film_home_field VALUES(1,?) ON CONFLICT(singleton) "
                    "DO UPDATE SET field_id=excluded.field_id",
                    (field_id,),
                )
            return film_categories(db)

    @api.post("/fields", status_code=201)
    def register_field(body: FieldReference, response: Response):
        with catalog.db.connection(write=True) as db:
            field, created = store_field(db, body)
            if not created:
                if {key: value for key, value in field.items() if key != "id"} != body.model_dump(
                    mode="json"
                ):
                    raise CatalogError(
                        "field_conflict", "This field already has a different saved reference", 409
                    )
                response.status_code = 200
            return field

    @api.post("/clips/{clip_id}/field-lookup")
    def lookup_field(clip_id: UUID, body: EmptyRequest):
        clip_id = str(clip_id)
        clip = catalog.get_clip(clip_id)
        pin = clip["field_location"]
        if pin is None or pin["status"] != "unknown":
            return clip
        found = discover_mapped_fields(pin["latitude"], pin["longitude"])
        try:
            references = [FieldReference.model_validate(item) for item in found]
        except ValidationError as error:
            raise CatalogError(
                "field_lookup_unavailable", "The map returned invalid field data", 503
            ) from error
        with catalog.db.connection(write=True) as db:
            current = catalog._clip(db, clip_id)
            if current["field_location"] != pin:
                # A rescan or another user action may have resolved this pin during the lookup.
                return current
            for reference in references:
                store_field(db, reference)
            return catalog._clip(db, clip_id)

    @api.post("/clips/{clip_id}/camera-metadata")
    def read_camera_metadata(clip_id: UUID, body: EmptyRequest):
        clip_id = str(clip_id)
        asset = catalog.asset(clip_id)
        source = managed_path(catalog.settings.data_dir, asset["path"])
        if file_sha256(source) != asset["sha256"]:
            raise CatalogError(
                "source_changed", "The original no longer matches its saved hash", 409
            )
        camera = probe_video(source)["camera_metadata"]
        if file_sha256(source) != asset["sha256"]:
            raise CatalogError(
                "source_changed", "The original changed while reading camera tags", 409
            )
        with catalog.db.connection(write=True) as db:
            clip = catalog._require(db, "clips", clip_id)
            updated = db.execute(
                "UPDATE assets SET camera_metadata=? WHERE id=? AND sha256=?",
                (encode(camera), clip["asset_id"], asset["sha256"]),
            )
            if updated.rowcount != 1:
                raise CatalogError(
                    "source_changed", "The clip's source changed. Reopen the clip.", 409
                )
            return catalog._clip(db, clip_id)

    return api
