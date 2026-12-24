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


@pytest.mark.native
def test_native_airplay_audio_sync_and_delay():
    from airplay_presence._airplay import NativeAirPlayServer

    default_server = NativeAirPlayServer(name="AirPlayDefault")
    assert default_server.audio_sync is True
    assert default_server.audio_delay_ms == 0.0

    unsynced_server = NativeAirPlayServer(name="AirPlayUnsynced", audio_sync=False)
    assert unsynced_server.audio_sync is False

    server = NativeAirPlayServer(
        name="AirPlaySyncTest",
        audio_sync=True,
        audio_delay_ms=-150.5,
    )
    assert server.audio_sync is True
    assert server.audio_delay_ms == pytest.approx(-150.5)

    server.set_audio_delay_ms(42.25)
    assert server.audio_delay_ms == pytest.approx(42.25)

    server.audio_delay_ms = -20.5
    assert server.audio_delay_ms == pytest.approx(-20.5)

    for bad in (1500.0, -1000.1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            NativeAirPlayServer(name="AirPlayBadDelay", audio_delay_ms=bad)
        with pytest.raises(ValueError):
            server.set_audio_delay_ms(bad)
