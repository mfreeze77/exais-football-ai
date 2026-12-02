"""Recognized embedded camera tags, with their originating scope and time-zone evidence."""

from __future__ import annotations

import re
from datetime import date, datetime

LOCATION_TAGS = (
    "com.apple.quicktime.location.ISO6709",
    "location",
    "location-eng",
    "com.android.location",
    "android.location",
    "GPSCoordinates",
    "©xyz",
)
RECORDING_TAGS = (
    "com.apple.quicktime.creationdate",
    "DateTimeOriginal",
    "date_time_original",
    "date_recorded",
    "recording_time",
    "com.android.recordingdate",
)
CREATION_TAGS = ("creation_time", "creationdate", "date_created")
OFFSET_TAGS = ("OffsetTimeOriginal", "offset_time_original")
FFPROBE_TAGS = ",".join((*LOCATION_TAGS, *RECORDING_TAGS, *CREATION_TAGS, *OFFSET_TAGS))

# QuickTime uses signed ISO 6709 coordinates. The digits before the decimal
# distinguish degrees, degrees/minutes, and degrees/minutes/seconds.
ISO_LOCATION = re.compile(
    r"([+-][0-9]{1,6}(?:\.[0-9]{1,12})?)([+-][0-9]{1,7}(?:\.[0-9]{1,12})?)"
    r"([+-][0-9]{1,6}(?:\.[0-9]{1,6})?)?(?:CRSWGS_84)?/?",
    re.IGNORECASE,
)
PAIR_LOCATION = re.compile(
    r"(?:geo:)?([+-]?[0-9]{1,2}(?:\.[0-9]{1,12})?)\s*,\s*"
    r"([+-]?[0-9]{1,3}(?:\.[0-9]{1,12})?)"
    r"(?:\s*,\s*([+-]?[0-9]{1,6}(?:\.[0-9]{1,6})?))?",
    re.IGNORECASE,
)
STAMP = re.compile(
    r"(?P<year>[0-9]{4})(?P<sep>[-:]?)(?P<month>[0-9]{2})(?P=sep)(?P<day>[0-9]{2})"
    r"(?:[Tt ](?P<hour>[0-9]{2})(?P<clock>:?)(?P<minute>[0-9]{2})"
    r"(?:(?P=clock)(?P<second>[0-9]{2})(?P<fraction>\.[0-9]{1,9})?)?"
    r"\s*(?P<offset>Z|[+-][0-9]{2}:?[0-9]{2})?)?",
    re.IGNORECASE,
)


def _degrees(text, degree_digits):
    unsigned = text.lstrip("+-")
    whole = unsigned.partition(".")[0]
    if len(whole) <= degree_digits:
        return float(text)
    if len(whole) not in {degree_digits + 2, degree_digits + 4}:
        return None
    degrees = int(unsigned[:degree_digits])
    if len(whole) == degree_digits + 2:
        minutes, seconds = float(unsigned[degree_digits:]), 0.0
    else:
        minutes = int(unsigned[degree_digits : degree_digits + 2])
        seconds = float(unsigned[degree_digits + 2 :])
    if minutes >= 60 or seconds >= 60:
        return None
    return (-1 if text.startswith("-") else 1) * (degrees + minutes / 60 + seconds / 3600)


def _location(value):
    iso = ISO_LOCATION.fullmatch(value)
    if iso:
        latitude, longitude = _degrees(iso[1], 2), _degrees(iso[2], 3)
        altitude = iso[3]
    else:
        pair = PAIR_LOCATION.fullmatch(value)
        if not pair:
            return None
        latitude, longitude, altitude = float(pair[1]), float(pair[2]), pair[3]
    if latitude is None or longitude is None or abs(latitude) > 90 or abs(longitude) > 180:
        return None
    result = {"latitude": latitude, "longitude": longitude}
    if altitude is not None:
        result["altitude_m"] = float(altitude)
    return result


def _stamp(value, exif_offset):
    match = STAMP.fullmatch(value)
    if not match:
        return None
    fields = match.groupdict()
    try:
        day = date(*(int(fields[key]) for key in ("year", "month", "day"))).isoformat()
        if fields["hour"] is None:
            return {"value": day, "precision": "date", "timezone": "unknown"}
        clock = f"{fields['hour']}:{fields['minute']}"
        if fields["second"]:
            clock += ":" + fields["second"] + (fields["fraction"] or "")
        stamp = f"{day}T{clock}"
        datetime.fromisoformat(stamp)
    except ValueError:
        return None
    offset = fields["offset"]
    result = {"value": stamp, "precision": "datetime", "timezone": "unknown"}
    if not offset and exif_offset:
        offset = exif_offset[1]
    if offset:
        if offset.upper() == "Z":
            zone = "Z"
        elif re.fullmatch(r"[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9]", offset):
            zone = offset[:3] + ":" + offset[-2:]
        else:
            # A malformed explicit offset invalidates that timestamp. A separate
            # bad EXIF field does not invalidate the camera's valid local clock.
            return None if fields["offset"] else result
        result["value"] += zone
        if zone != "-00:00":
            result["timezone"] = "offset"
        if not fields["offset"] and exif_offset:
            result["timezone_source_tag"] = exif_offset[0]
    return result


def _known_tags(raw):
    if not isinstance(raw, dict):
        return {}
    return {
        key.casefold(): (key, value.strip())
        for key, value in raw.items()
        if isinstance(key, str)
        and len(key) <= 80
        and isinstance(value, str)
        and 0 < len(value) <= 128
        and value.isprintable()
    }


def extract_camera_metadata(format_tags, video_tags) -> dict:
    """Use explicit recording tags before creation fallbacks, leaving missing fields absent."""
    scopes = [("container", _known_tags(format_tags)), ("video_stream", _known_tags(video_tags))]
    metadata = {}
    for field, names in (
        ("location", LOCATION_TAGS),
        ("recorded_at", RECORDING_TAGS + CREATION_TAGS),
    ):
        for name in names:
            for scope, tags in scopes:
                entry = tags.get(name.casefold())
                if not entry:
                    continue
                key, value = entry
                if field == "location":
                    parsed = _location(value)
                else:
                    offset = None
                    if name in ("DateTimeOriginal", "date_time_original"):
                        offset = next(
                            (tags[k.casefold()] for k in OFFSET_TAGS if k.casefold() in tags), None
                        )
                    parsed = _stamp(value, offset)
                    if parsed:
                        parsed["kind"] = "recording" if name in RECORDING_TAGS else "creation"
                if parsed:
                    metadata[field] = {**parsed, "source_tag": key, "source_scope": scope}
                    break
            if field in metadata:
                break
    return metadata
