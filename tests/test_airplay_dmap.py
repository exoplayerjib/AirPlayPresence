from __future__ import annotations

import struct

from airplay_presence.airplay.dmap import parse_dmap_metadata, parse_metadata_text


def _item(tag: bytes, value: str) -> bytes:
    encoded = value.encode("utf-8")
    return struct.pack(">4sI", tag, len(encoded)) + encoded


def _mlit(*items: bytes) -> bytes:
    body = b"".join(items)
    return struct.pack(">4sI", b"mlit", len(body)) + body


def test_parse_valid_dmap_metadata():
    payload = _mlit(
        _item(b"minm", "Midnight City"),
        _item(b"asar", "M83"),
        _item(b"asal", "Hurry Up, We're Dreaming"),
        _item(b"asaa", "M83"),
        _item(b"asgn", "Synth-pop"),
        _item(b"ascp", "Ignored Composer"),
    )
    meta = parse_dmap_metadata(payload)
    assert meta.title == "Midnight City"
    assert meta.artist == "M83"
    assert meta.album == "Hurry Up, We're Dreaming"
    assert meta.album_artist == "M83"
    assert meta.genre == "Synth-pop"
    assert meta.to_dict() == {
        "title": "Midnight City",
        "artist": "M83",
        "album": "Hurry Up, We're Dreaming",
        "album artist": "M83",
        "genre": "Synth-pop",
    }


def test_parse_dmap_strips_format_chars():
    payload = _mlit(_item(b"minm", "Song\u200b Title\ufeff"))
    meta = parse_dmap_metadata(payload)
    assert meta.title == "Song Title"


def test_parse_dmap_rejects_empty_non_mlit_and_truncated():
    assert not parse_dmap_metadata(b"").has_track
    assert not parse_dmap_metadata(b"short").has_track
    assert not parse_dmap_metadata(struct.pack(">4sI", b"xxxx", 0)).has_track
    # Declared length exceeds buffer
    assert not parse_dmap_metadata(struct.pack(">4sI", b"mlit", 50) + b"abc").has_track

    # Truncated inner item stops safely after prior valid fields
    partial = _mlit(_item(b"minm", "Valid") + struct.pack(">4sI", b"asar", 99) + b"short")
    meta = parse_dmap_metadata(partial)
    assert meta.title == "Valid"
    assert meta.artist == ""


def test_parse_metadata_text():
    text = "Title: Starlight\nArtist: Muse\nAlbum: Black Holes\nAlbum artist: Muse\nGenre: Rock\n"
    meta = parse_metadata_text(text)
    assert meta.title == "Starlight"
    assert meta.artist == "Muse"
    assert meta.album == "Black Holes"
    assert meta.album_artist == "Muse"
    assert meta.genre == "Rock"
