from __future__ import annotations

import logging
import struct

from ..core.models import TrackMetadata
from ..utils import clean_value

log = logging.getLogger("airplay-presence")

# Standard DAAP/DMAP 4-char string tags emitted by AirPlay clients
_DMAP_FIELDS: dict[bytes, str] = {
    b"minm": "title",
    b"asar": "artist",
    b"asal": "album",
    b"asaa": "album_artist",
    b"asgn": "genre",
}


def parse_dmap_metadata(data: bytes) -> TrackMetadata:
    """Parse a raw DMAP ``mlit`` container payload into ``TrackMetadata``.

    Mirrors UxPlay's ``audio_set_metadata`` / ``process_metadata`` parser:
    outer 8-byte header must be ``mlit`` + big-endian uint32 length, followed
    by flat tag/length/value items. Corrupt or truncated buffers return an
    empty ``TrackMetadata`` rather than raising.
    """
    if not data or len(data) < 8:
        return TrackMetadata()
    tag, length = struct.unpack_from(">4sI", data, 0)
    if tag != b"mlit":
        log.debug("ignoring non-mlit DMAP container: %r", tag)
        return TrackMetadata()
    end = 8 + length
    if end > len(data):
        log.debug("truncated DMAP mlit container: declared %d, have %d", length, len(data) - 8)
        return TrackMetadata()

    fields: dict[str, str] = {}
    offset = 8
    while offset + 8 <= end:
        item_tag, item_len = struct.unpack_from(">4sI", data, offset)
        offset += 8
        if offset + item_len > end:
            log.debug("truncated DMAP item %r: declared %d, remaining %d", item_tag, item_len, end - offset)
            break
        key = _DMAP_FIELDS.get(item_tag)
        if key and item_len > 0:
            raw = data[offset : offset + item_len]
            text = clean_value(raw.decode("utf-8", errors="replace"))
            if text:
                fields[key] = text
        offset += item_len
    return TrackMetadata(**fields)


def parse_metadata_text(text: str) -> TrackMetadata:
    """Parse UxPlay's ``Key: value`` metadata text format (used by FileReplayBackend)."""
    raw: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            raw[key.strip().lower()] = clean_value(value)
    return TrackMetadata.from_dict(raw)
