"""Read embedded camera metadata from the original shared by a clip and its alternate cuts."""

from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import ValidationError

from .field_locations import FieldReference, store_field
from .field_lookup import discover_mapped_fields
from .media import probe_video
from .models import EmptyRequest
from .service import CatalogError, encode, file_sha256
from .workspace import managed_path


def router(catalog) -> APIRouter:
    api = APIRouter(prefix="/api")

    @api.post("/fields", status_code=201)
    def register_field(body: FieldReference, response: Response):
        with catalog.db.connection(write=True) as db:
            field, created = store_field(db, body)
            if not created:
                if field != body.model_dump(mode="json"):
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
