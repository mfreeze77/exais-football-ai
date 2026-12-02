"""Resolve a camera pin against football fields saved in the local library."""

import math
from uuid import uuid4

from pydantic import Field, HttpUrl, field_validator

from .models import Contract

EARTH_RADIUS_M = 6_371_009
MAX_RADIUS_M = 150


class FieldReference(Contract):
    name: str = Field(min_length=1, max_length=180)
    locality: str = Field(default="", max_length=180)
    latitude: float = Field(strict=True, ge=-90, le=90)
    longitude: float = Field(strict=True, ge=-180, le=180)
    radius_m: int = Field(strict=True, ge=10, le=MAX_RADIUS_M)
    source_url: HttpUrl

    @field_validator("source_url")
    @classmethod
    def public_source(cls, url):
        if url.scheme != "https" or url.username is not None or url.password is not None:
            raise ValueError("Use an HTTPS source link without embedded credentials")
        return url


def distance_m(lat, lon, other_lat, other_lon):
    if None in (lat, lon, other_lat, other_lon):
        return None
    delta_lat = math.radians(other_lat - lat)
    delta_lon = math.radians(other_lon - lon)
    h = math.sin(delta_lat / 2) ** 2 + (
        math.cos(math.radians(lat))
        * math.cos(math.radians(other_lat))
        * math.sin(delta_lon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


RECORDING_DAY_SQL = """CASE WHEN json_extract(a.camera_metadata,'$.recorded_at.kind')='recording'
    THEN substr(json_extract(a.camera_metadata,'$.recorded_at.value'),1,10) END"""


def asset_category_sql(*, one_asset=False):
    # Share the exact field radius and ambiguity rules between filters and display.
    band = math.degrees(MAX_RADIUS_M / EARTH_RADIUS_M)
    return f"""
        SELECT p.id AS asset_id, count(f.id) AS field_count,
               CASE WHEN count(f.id)=1 THEN min(f.id) END AS field_id,
               CASE WHEN h.field_id IS NULL OR p.lat IS NULL OR p.lon IS NULL THEN 'unknown'
                    WHEN max(f.id=h.field_id)=1 AND count(f.id)>1 THEN 'unknown'
                    WHEN max(f.id=h.field_id)=1 THEN 'home' ELSE 'away' END AS game_site
        FROM (SELECT a.id, json_extract(a.camera_metadata,'$.location.latitude') AS lat,
                           json_extract(a.camera_metadata,'$.location.longitude') AS lon
              FROM assets a {"WHERE a.id=?" if one_asset else ""}) p
        LEFT JOIN film_home_field h ON h.singleton=1
        LEFT JOIN football_fields f ON f.latitude BETWEEN p.lat-{band} AND p.lat+{band}
               AND field_distance_m(p.lat,p.lon,f.latitude,f.longitude)<=f.radius_m
        GROUP BY p.id"""


def clip_field_and_site(db, asset_id, camera):
    location = camera.get("location")
    if not location:
        return None, "unknown"
    lat, lon = location["latitude"], location["longitude"]
    match = db.execute(
        f"""SELECT k.field_count,k.game_site,f.id,f.name,f.locality,f.source_url
            FROM ({asset_category_sql(one_asset=True)}) k
            LEFT JOIN football_fields f ON f.id=k.field_id""",
        (asset_id,),
    ).fetchone()
    field = None
    status = "unknown"
    if match["field_count"] == 1:
        status = "matched"
        field = {key: match[key] for key in ("id", "name", "locality", "source_url")}
    elif match["field_count"]:
        status = "ambiguous"
    return {
        "status": status,
        "latitude": lat,
        "longitude": lon,
        "field": field,
        "map_url": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=18/{lat}/{lon}",
    }, match["game_site"]


def store_field(db, reference: FieldReference) -> tuple[dict, bool]:
    values = {**reference.model_dump(mode="json"), "id": str(uuid4())}
    result = db.execute(
        """INSERT INTO football_fields(id,name,locality,latitude,longitude,radius_m,source_url)
           VALUES(:id,:name,:locality,:latitude,:longitude,:radius_m,:source_url)
           ON CONFLICT(name,latitude,longitude) DO NOTHING""",
        values,
    )
    record = db.execute(
        """SELECT * FROM football_fields
           WHERE name=:name AND latitude=:latitude AND longitude=:longitude""",
        values,
    ).fetchone()
    return dict(record), bool(result.rowcount)
