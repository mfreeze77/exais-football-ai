"""Resolve a camera pin against football fields saved in the local library."""

import math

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
    delta_lat = math.radians(other_lat - lat)
    delta_lon = math.radians(other_lon - lon)
    h = math.sin(delta_lat / 2) ** 2 + (
        math.cos(math.radians(lat))
        * math.cos(math.radians(other_lat))
        * math.sin(delta_lon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


def field_location(db, camera: dict) -> dict | None:
    location = camera.get("location")
    if not location:
        return None
    lat, lon = location["latitude"], location["longitude"]
    band = math.degrees(MAX_RADIUS_M / EARTH_RADIUS_M)
    candidates = db.execute(
        "SELECT * FROM football_fields WHERE latitude BETWEEN ? AND ?", (lat - band, lat + band)
    )
    matches = [
        row
        for row in candidates
        if distance_m(lat, lon, row["latitude"], row["longitude"]) <= row["radius_m"]
    ]
    status, field = "unknown", None
    if len(matches) == 1:
        status = "matched"
        field = {key: matches[0][key] for key in ("name", "locality", "source_url")}
    elif matches:
        status = "ambiguous"
    return {
        "status": status,
        "latitude": lat,
        "longitude": lon,
        "map_url": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=18/{lat}/{lon}",
        "field": field,
    }


def store_field(db, reference: FieldReference) -> tuple[dict, bool]:
    values = reference.model_dump(mode="json")
    result = db.execute(
        """INSERT INTO football_fields(name,locality,latitude,longitude,radius_m,source_url)
           VALUES(:name,:locality,:latitude,:longitude,:radius_m,:source_url)
           ON CONFLICT(name,latitude,longitude) DO NOTHING""",
        values,
    )
    record = db.execute(
        """SELECT * FROM football_fields
           WHERE name=:name AND latitude=:latitude AND longitude=:longitude""",
        values,
    ).fetchone()
    return dict(record), bool(result.rowcount)
