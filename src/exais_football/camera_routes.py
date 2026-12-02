"""Read embedded camera metadata from the original shared by a clip and its alternate cuts."""

from uuid import UUID

from fastapi import APIRouter

from .media import probe_video
from .models import EmptyRequest
from .service import CatalogError, encode, file_sha256
from .workspace import managed_path


def router(catalog) -> APIRouter:
    api = APIRouter(prefix="/api")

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
