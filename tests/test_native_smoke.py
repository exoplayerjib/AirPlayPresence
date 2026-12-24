from __future__ import annotations

import pytest


@pytest.mark.native
def test_native_airplay_extension_import_and_lifecycle():
    from airplay_presence._airplay import NativeAirPlayServer

    server = NativeAirPlayServer(name="AirPlayPresenceTest", port=37000)
    assert server.name == "AirPlayPresenceTest"
    assert server.is_running is False
    server.set_callbacks(
        on_metadata=lambda _b: None,
        on_cover_art=lambda _b: None,
        on_progress=lambda _p, _d: None,
        on_playback_state=lambda _s: None,
        on_connection=lambda _c, _n: None,
        on_log=lambda _l, _m: None,
    )
    try:
        server.start()
        assert server.is_running is True
        assert server.port > 0
    except RuntimeError as exc:
        # In sandboxed/headless environments without Avahi daemon or audio plugins,
        # native start may fail cleanly with a descriptive RuntimeError.
        msg = str(exc).lower()
        assert any(tok in msg for tok in ("dnssd", "dns-sd", "avahi", "gstreamer"))
    finally:
        server.stop()
        assert server.is_running is False
        # Idempotent second stop
        server.stop()
