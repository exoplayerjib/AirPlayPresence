from __future__ import annotations

import threading

from pypresence.exceptions import InvalidID, PipeClosed, ServerError

from airplay_presence.presence import PresenceService
from tests.fakes import FakeClock, FakeTransport


def _payload(title: str, start: int | None = None, end: int | None = None) -> dict:
    p = {"name": "Apple Music", "details": title, "state": "Artist"}
    if start is not None:
        p["start"] = start
    if end is not None:
        p["end"] = end
    return p


def test_gating_blocks_updates_until_allow_ipc_and_activate():
    transport = FakeTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False, require_activation=True,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    assert svc.status == "waiting for tunnel"
    assert svc.ipc_open is False
    assert svc.activated is False

    # Dropped while gated
    svc.update(_payload("Blocked"))
    assert svc._queue.empty()

    assert svc.allow_ipc("idle enabled") is True
    assert svc.allow_ipc("again") is False
    assert svc.ipc_open is True
    assert svc.activated is False

    assert svc.activate("tunnel ready") is True
    assert svc.activate("again") is False
    assert svc.activated is True
    assert svc.activation_reason == "tunnel ready"


def test_identity_skip_and_has_timer_transition():
    clock = FakeClock()
    transport = FakeTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=clock,
    )
    svc._rpc = transport

    svc._process("update", _payload("Song", start=100, end=200), None, False)
    assert len(transport.calls) == 1

    # Recomputed start/end only -> skipped
    svc._process("update", _payload("Song", start=101, end=201), None, False)
    assert len(transport.calls) == 1

    # Forced heartbeat bypasses identity skip
    svc._process("update", _payload("Song", start=101, end=201), None, True)
    assert len(transport.calls) == 2

    # Transition timed -> timerless re-sends
    svc._process("update", _payload("Song"), None, False)
    assert len(transport.calls) == 3


def test_coalescing_rules_preserve_clear_then_update():
    clock = FakeClock()
    transport = FakeTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=clock,
    )
    svc._rpc = transport

    # update + update -> folds to newest
    svc._queue.put(("update", _payload("S2"), None, False))
    svc._queue.put(("update", _payload("S3"), None, False))
    out = svc._absorb("update", _payload("S1"), None, False)
    assert len(out) == 1 and out[0][1]["details"] == "S3"

    # update + clear -> folds to clear
    svc._queue.put(("clear", None, 2.0, False))
    out2 = svc._absorb("update", _payload("S1"), None, False)
    assert len(out2) == 1 and out2[0][0] == "clear"

    # clear + update -> BOTH preserved!
    svc._queue.put(("update", _payload("Resume"), None, False))
    out3 = svc._absorb("clear", None, 2.0, False)
    assert [it[0] for it in out3] == ["clear", "update"]
    assert out3[1][1]["details"] == "Resume"


def test_rate_limit_retry_and_invalid_id():
    clock = FakeClock()
    transport = FakeTransport(update_errors=[ServerError("Rate limit exceeded")])
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=clock,
    )
    svc._rpc = transport
    assert svc._send("update", _payload("Retry")) is True
    assert len(transport.calls) == 1
    assert 5.0 in clock.sleeps

    bad_svc = PresenceService(
        "bad", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: FakeTransport(connect_errors=[InvalidID()]),
        clock=clock,
    )
    assert bad_svc._connect() is False
    assert bad_svc.status == "rejected client ID"


def test_reconnect_on_pipe_closed():
    clock = FakeClock()
    t1 = FakeTransport(update_errors=[PipeClosed()])
    t2 = FakeTransport()
    transports = [t2]
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transports.pop(0), clock=clock,
    )
    svc._rpc = t1
    svc._stop_event = threading.Event()
    assert svc._send("update", _payload("After")) is True
    assert svc._rpc is t2
    assert len(t2.calls) == 1
