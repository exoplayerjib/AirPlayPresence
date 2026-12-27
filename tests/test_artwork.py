from __future__ import annotations

import itertools

from airplay_presence.artwork import (
    ArtworkService,
    DeezerArtSource,
    ITunesArtSource,
    ImageUrlNonce,
    InMemoryLocalArtSource,
    detect_image_mime,
    idle_image_target,
    local_idle_image_tag,
    read_idle_image,
    valid_art_bytes,
)
from airplay_presence.constants import ART_TTL, DISCORD_IMAGE_LIMIT
from tests.fakes import FakeClock, FakeTunnel, make_jpeg


def test_validation_and_idle_image_helpers(tmp_path):
    jpeg = make_jpeg()
    assert valid_art_bytes(jpeg)
    assert not valid_art_bytes(b"\xff\xd8tiny\xff\xd9")
    assert detect_image_mime(jpeg) == "image/jpeg"
    assert detect_image_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 10) == "image/png"
    assert detect_image_mime(b"not-an-image") is None

    assert idle_image_target("https://example.com/a.png") == ("url", None)
    assert idle_image_target("my_asset_key") == ("asset", None)
    assert idle_image_target("") == ("none", None)

    local = tmp_path / "idle.jpg"
    local.write_bytes(jpeg)
    kind, path = idle_image_target("idle.jpg", tmp_path)
    assert kind == "local" and path == local
    tag1 = local_idle_image_tag(local)
    assert tag1 is not None and len(tag1) == 12
    data, mime = read_idle_image("idle.jpg", tmp_path)
    assert data == jpeg and mime == "image/jpeg"


def test_image_url_nonce_stability_and_refresh():
    clock = FakeClock()
    nonce = ImageUrlNonce(refresh=60.0, clock=clock)
    u1 = nonce.url_for("https://t.trycloudflare.com/art?h=abc")
    assert u1 and "&v=" in u1
    # Same raw URL keeps same nonce
    clock.advance(10.0)
    assert nonce.url_for("https://t.trycloudflare.com/art?h=abc") == u1
    # Temporary None does not bust nonce when same URL returns
    assert nonce.url_for(None) is None
    assert nonce.url_for("https://t.trycloudflare.com/art?h=abc") == u1
    # New raw URL mints new nonce
    u2 = nonce.url_for("https://t.trycloudflare.com/art?h=def")
    assert u2 != u1
    # Refresh interval elapsing mints new nonce
    clock.advance(60.0)
    u3 = nonce.url_for("https://t.trycloudflare.com/art?h=def")
    assert u3 != u2


def test_image_url_nonce_never_exceeds_the_discord_limit(monkeypatch):
    # The suffix grows with the process-wide counter; start where it stays 6 characters
    monkeypatch.setattr("airplay_presence.artwork.nonce._image_nonce", itertools.count(100))
    clock = FakeClock()
    nonce = ImageUrlNonce(refresh=60.0, clock=clock)

    def url(length: int) -> str:
        base = "https://cdn.example/a.png?sig="
        return base + "f" * (length - len(base))

    # Room for the suffix: nonced as usual
    short = url(DISCORD_IMAGE_LIMIT - 20)
    nonced = nonce.url_for(short)
    assert nonced.startswith(f"{short}&v=") and len(nonced) <= DISCORD_IMAGE_LIMIT

    # No room: the plain URL, also after the refresh interval
    for length in (DISCORD_IMAGE_LIMIT - 3, DISCORD_IMAGE_LIMIT):
        full = url(length)
        assert nonce.url_for(full) == full
        clock.advance(60.0)
        assert nonce.url_for(full) == full

    # Exactly at the limit still counts as fitting
    exact = nonce.url_for(url(DISCORD_IMAGE_LIMIT - len("&v=100")))
    assert len(exact) == DISCORD_IMAGE_LIMIT and "&v=" in exact


def test_in_memory_local_art_owner_guard_and_stale_seq():
    clock = FakeClock()
    tunnel = FakeTunnel(url="https://t1.trycloudflare.com", generation=1)
    source = InMemoryLocalArtSource(tunnel, clock=clock)

    jpeg_a = make_jpeg(2100)
    assert source.update_bytes(jpeg_a) is True
    assert source.current_bytes() == jpeg_a

    seq1 = source.begin_track()
    res_a = source.url_and_digest(wait=False, owner="album a", seq=seq1)
    assert res_a is not None
    assert res_a[0].startswith("https://t1.trycloudflare.com/art?h=")

    # New album MUST NOT accept previous album's cover bytes
    seq2 = source.begin_track()
    assert source.is_stale(seq1) is True
    assert source.url_and_digest(wait=False, owner="album b", seq=seq2) is None
    # Stale sequence cannot claim even for matching owner
    assert source.url_and_digest(wait=False, owner="album a", seq=seq1) is None

    # New cover bytes accepted by album b
    jpeg_b = b"\xff\xd8\xff\xe0" + (b"\x01" * 2100) + b"\xff\xd9"
    assert source.update_bytes(jpeg_b) is True
    res_b = source.url_and_digest(wait=False, owner="album b", seq=seq2)
    assert res_b is not None and res_b[1] != res_a[1]


def test_artwork_service_cache_invalidation_and_fallbacks():
    clock = FakeClock()
    tunnel = FakeTunnel(url="https://t1.trycloudflare.com", generation=1)
    local = InMemoryLocalArtSource(tunnel, clock=clock)
    itunes = ITunesArtSource(http_get=lambda _u: {
        "results": [{
            "trackName": "Song X",
            "artistName": "Artist X",
            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/100x100bb.jpg",
        }]
    })
    deezer = DeezerArtSource(http_get=lambda _u: {
        "data": [{
            "title": "Song Y (Remix)",
            "artist": {"name": "Artist Y"},
            "album": {"cover_xl": "https://e-cdns-images.dzcdn.net/cover.jpg"},
        }]
    })
    resolver = ArtworkService(local, itunes=itunes, deezer=deezer, clock=clock)

    meta_a = {"title": "Song A", "artist": "Artist A", "album": "Album A"}
    local.update_bytes(make_jpeg(2200))
    seq = resolver.begin_track()
    u_local = resolver.url_for(meta_a, wait=False, seq=seq)
    assert u_local and u_local.startswith("https://t1.trycloudflare.com/art?h=")
    assert resolver.cached_url(meta_a) == u_local

    # Tunnel generation bump invalidates cached local URL
    tunnel.set_url("https://t2.trycloudflare.com")
    assert resolver.cached_url(meta_a) is None

    # iTunes fallback
    meta_x = {"title": "Song X", "artist": "Artist X"}
    assert resolver.url_for(meta_x, wait=False) == "https://is1-ssl.mzstatic.com/image/1000x1000bb.jpg"
    assert resolver.source_of(resolver.cached_url(meta_x)) == "iTunes"

    # TTL expiry
    clock.advance(ART_TTL + 1.0)
    assert resolver.cached_url(meta_x) is None

    # Deezer fallback with HTTP-200 error object returns None
    bad_deezer = DeezerArtSource(http_get=lambda _u: {"error": {"code": 4, "message": "Quota limit"}})
    assert bad_deezer.lookup("Song Y", "Artist Y") is None
    assert deezer.lookup("Song Y", "Artist Y") == "https://e-cdns-images.dzcdn.net/cover.jpg"
