from __future__ import annotations

import math
import random
import struct
import time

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


def _tone(left_hz: float, right_hz: float, seconds: float = 0.3, rate: int = 44100) -> bytes:
    return b"".join(
        struct.pack(
            "<hh",
            round(16000 * math.sin(2 * math.pi * left_hz * i / rate)),
            round(16000 * math.sin(2 * math.pi * right_hz * i / rate)),
        )
        for i in range(int(seconds * rate))
    )


@pytest.mark.native
def test_native_spectrum_separates_channels_and_goes_silent():
    from airplay_presence import _airplay

    bands = 32

    def band_of(hz: float) -> int:
        return int(bands * math.log(hz / 50.0) / math.log(12000.0 / 50.0))

    # covers both halves of the analyser: decimated bass and full-rate treble
    for left_hz, right_hz in ((110.0, 1000.0), (5000.0, 220.0)):
        _airplay._feed_spectrum(_tone(left_hz, right_hz), 44100)
        left, right = _airplay.spectrum(bands)
        assert len(left) == len(right) == bands
        assert abs(left.index(max(left)) - band_of(left_hz)) <= 1
        assert abs(right.index(max(right)) - band_of(right_hz)) <= 1
        # no crosstalk: each tone is far weaker in the other channel
        assert right[left.index(max(left))] < max(left) * 0.05

    # Playback stopped: the last samples must not be reported forever
    time.sleep(0.45)
    assert _airplay.spectrum(bands) is None

    for bad in (0, -1, 513):
        with pytest.raises(ValueError):
            _airplay.spectrum(bad)
    with pytest.raises(ValueError):
        _airplay._feed_spectrum(b"abc", 44100)


@pytest.mark.native
def test_native_spectrum_has_no_step_between_bass_and_treble_analysis():
    from airplay_presence import _airplay

    rng = random.Random(7)
    bands, rounds = 24, 60
    totals = [0.0] * bands
    for _ in range(rounds):
        noise = struct.pack("<16384h", *(rng.randint(-12000, 12000) for _ in range(16384)))
        _airplay._feed_spectrum(noise, 44100)
        left, right = _airplay.spectrum(bands)
        for i in range(bands):
            totals[i] += (left[i] ** 2 + right[i] ** 2) / (2 * rounds)
    levels = [math.sqrt(value) for value in totals]
    # White noise in log-spaced bands rises steadily; the 400 Hz crossover
    # (between bands 8 and 10) must not stand out from its neighbours.
    steps = [b / a for a, b in zip(levels, levels[1:])]
    typical = sorted(steps)[len(steps) // 2]
    assert all(step == pytest.approx(typical, rel=0.2) for step in steps[4:14]), steps
