from __future__ import annotations

import json
import logging
import threading
import time

import pytest
from pypresence.exceptions import InvalidID, PipeClosed, PyPresenceException, ServerError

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


class _InstantStop(threading.Event):
    """Stop event whose timed waits return at once, so retry backoffs take no time."""

    def __init__(self) -> None:
        super().__init__()
        self.backoffs: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.backoffs.append(timeout)
        return self.is_set()


class _GatedTransport(FakeTransport):
    """Transport whose connect() blocks until Discord "opens"."""

    def __init__(self) -> None:
        super().__init__()
        self.connecting = threading.Event()
        self.opened = threading.Event()

    def connect(self) -> None:
        self.connecting.set()
        assert self.opened.wait(5)
        super().connect()


class _BrokenTransport(FakeTransport):
    """Connects fine, then fails every single send."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error
        self.attempts = 0

    def update(self, **payload) -> None:
        self.attempts += 1
        raise self._error


def _wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


def _titles(transport: FakeTransport) -> list[str | None]:
    return [payload["details"] if payload else None for _op, payload in transport.calls]


# what pypresence raises for a close frame, a truncated reply, and a closed loop
_LOST = [
    KeyError("evt"),
    json.JSONDecodeError("Unterminated string", '{"cmd": "SET', 8),
    RuntimeError("Event loop is closed"),
]


@pytest.mark.parametrize("error", _LOST, ids=lambda e: type(e).__name__)
def test_unexpected_send_error_reconnects_and_thread_survives(error):
    first = FakeTransport(update_errors=[error])
    second = FakeTransport()
    transports = [first, second]
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transports.pop(0), clock=FakeClock(),
    )
    failed, stop = threading.Event(), _InstantStop()
    svc.start(failed, stop)
    try:
        svc.update(_payload("Song A"))
        assert _wait_for(lambda: _titles(second) == ["Song A"])
        assert first.closed is True
        assert svc.status == "connected" and svc.connected is True

        svc.update(_payload("Song B"))
        assert _wait_for(lambda: _titles(second) == ["Song A", "Song B"])
        assert svc._thread.is_alive()
        assert not failed.is_set()
    finally:
        stop.set()
        svc.close()


def test_payload_that_always_fails_costs_one_reconnect():
    clock = FakeClock()
    broken = [_BrokenTransport(KeyError("evt")) for _ in range(3)]
    healthy = FakeTransport()
    transports = [*broken, healthy]
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transports.pop(0), clock=clock,
    )
    svc._stop_event = _InstantStop()
    assert svc._connect() is True

    svc._process("update", _payload("Bad"), None, True)
    assert [t.attempts for t in broken] == [1, 1, 0]
    # The second failure says nothing good about that connection either
    assert broken[1].closed is True
    assert svc.connected is False and svc.status == "disconnected"
    assert svc.last_send_age is None

    # The heartbeat brings the payload straight back: paced, and one connection each
    before = clock.monotonic()
    svc._process("update", _payload("Bad"), None, True)
    assert clock.monotonic() - before == pytest.approx(5.0)
    assert [t.attempts for t in broken] == [1, 1, 1]
    assert svc.status == "disconnected"

    # The next good payload gets through
    svc._process("update", _payload("Good"), None, False)
    assert _titles(healthy) == ["Good"]
    assert svc.status == "connected" and svc.connected is True


def test_giving_up_after_repeated_pipe_errors_is_paced():
    clock = FakeClock()
    transports: list[_BrokenTransport] = []

    def factory(_id: str) -> _BrokenTransport:
        transports.append(_BrokenTransport(PipeClosed()))
        return transports[-1]

    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False, transport_factory=factory, clock=clock,
    )
    svc._stop_event = _InstantStop()
    assert svc._connect() is True
    svc._process("update", _payload("Bad"), None, True)
    before = clock.monotonic()
    svc._process("update", _payload("Bad"), None, True)
    assert clock.monotonic() - before == pytest.approx(5.0)


@pytest.mark.parametrize(
    "error",
    [ServerError('child "activity" fails because "state" is too short'), PyPresenceException("no")],
    ids=lambda e: type(e).__name__,
)
def test_rejected_payload_is_not_retried_at_the_tick_rate(error):
    clock = FakeClock()
    transport = _BrokenTransport(error)
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=clock,
    )
    assert svc._connect() is True
    # The coordinator's heartbeat brings the payload back twice a second
    started = clock.monotonic()
    for _ in range(4):
        svc._process("update", _payload("Rejected"), None, True)
    assert transport.attempts == 4
    assert clock.monotonic() - started == pytest.approx(15.0)
    # Discord answered, so there is nothing wrong with the connection
    assert svc.connected is True and svc.status == "connected"


@pytest.mark.parametrize("error", _LOST, ids=lambda e: type(e).__name__)
def test_unexpected_connect_error_is_retried(error):
    transports = [FakeTransport(connect_errors=[error]), FakeTransport()]
    good = transports[1]
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transports.pop(0), clock=FakeClock(),
    )
    failed, stop = threading.Event(), _InstantStop()
    svc.start(failed, stop)
    try:
        svc.update(_payload("Song"))
        assert _wait_for(lambda: _titles(good) == ["Song"])
        assert stop.backoffs == [5.0]
        assert svc.status == "connected"
        assert not failed.is_set()
    finally:
        stop.set()
        svc.close()


def test_unexpected_reconnect_error_is_retried():
    lost = FakeTransport(update_errors=[PipeClosed()])
    transports = [FakeTransport(connect_errors=[KeyError("evt")]), FakeTransport()]
    good = transports[1]
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transports.pop(0), clock=FakeClock(),
    )
    svc._rpc = lost
    svc._stop_event = _InstantStop()
    assert svc._send("update", _payload("Song")) is True
    assert svc._stop_event.backoffs == [2.0]
    assert _titles(good) == ["Song"]
    assert svc.status == "connected"


def test_sender_thread_survives_and_logs_an_unexpected_error(caplog):
    transport = FakeTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    failed, stop = threading.Event(), _InstantStop()
    with caplog.at_level(logging.ERROR, logger="airplay-presence"):
        svc.start(failed, stop)
        try:
            svc.update(None)  # type: ignore[arg-type]
            assert _wait_for(lambda: any(r.exc_info for r in caplog.records))
            svc.update(_payload("Next"))
            assert _wait_for(lambda: _titles(transport) == ["Next"])
            assert svc._thread.is_alive()
        finally:
            stop.set()
            svc.close()


def test_status_after_close_is_not_connected():
    transport = FakeTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    svc.start(threading.Event(), threading.Event())
    assert _wait_for(lambda: svc.status == "connected")
    svc.close()
    assert svc.status == "disconnected" and svc.connected is False


def test_status_after_stopping_mid_reconnect_is_not_reconnecting():
    first = FakeTransport(update_errors=[PipeClosed()])
    stop = threading.Event()

    def factory(_id: str) -> FakeTransport:
        if first.connected or first.closed:
            stop.set()
            raise OSError("Discord is closed")
        return first

    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False, transport_factory=factory, clock=FakeClock(),
    )
    svc.start(threading.Event(), stop)
    thread = svc._thread
    svc.update(_payload("Song"))
    thread.join(5)
    assert not thread.is_alive()
    assert svc.status == "disconnected" and svc.connected is False


def _idle_service() -> PresenceService:
    return PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: FakeTransport(), clock=FakeClock(),
    )


def _drain(svc: PresenceService) -> list:
    out = []
    while not svc._queue.empty():
        out.append(svc._queue.get_nowait())
    return out


def test_backlog_stays_small_while_discord_is_closed():
    transport = _GatedTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    stop = threading.Event()
    svc.start(threading.Event(), stop)
    try:
        assert transport.connecting.wait(5)
        for n in range(100):
            svc.update(_payload(f"Beat {n}"), force=True)
        assert svc._queue.qsize() <= 2
        assert svc.status == "connecting"

        transport.opened.set()
        assert _wait_for(lambda: transport.calls)
        assert _wait_for(svc._queue.empty)
        assert _titles(transport) == ["Beat 99"]
    finally:
        transport.opened.set()
        stop.set()
        svc.close()


def test_backlog_stays_small_while_reconnecting():
    lost = FakeTransport(update_errors=[KeyError("evt")])
    back = _GatedTransport()
    transports = [lost, back]
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transports.pop(0), clock=FakeClock(),
    )
    stop = threading.Event()
    svc.start(threading.Event(), stop)
    try:
        svc.update(_payload("Before"))
        assert back.connecting.wait(5)
        assert svc.status == "reconnecting" and svc.connected is False
        for n in range(100):
            svc.update(_payload(f"Beat {n}"), force=True)
        assert svc._queue.qsize() <= 2

        back.opened.set()
        assert _wait_for(lambda: _titles(back)[-1:] == ["Beat 99"])
        assert len(back.calls) <= 2
    finally:
        back.opened.set()
        stop.set()
        svc.close()


def test_enqueue_folds_with_the_absorb_rules():
    svc = _idle_service()

    # update + update -> the newest, with its own force flag
    svc.update(_payload("Old"), force=True)
    svc.update(_payload("New"))
    svc.update(_payload("Newest"), force=True)
    assert _drain(svc) == [("update", _payload("Newest"), None, True)]

    # update + clear -> clear
    svc.update(_payload("Gone"))
    svc.clear()
    assert [it[0] for it in _drain(svc)] == ["clear"]

    # clear + update stays as two, in order, and later updates only replace the second
    svc.clear()
    svc.update(_payload("Resume"))
    svc.update(_payload("Resume 2"), force=True)
    items = _drain(svc)
    assert [it[0] for it in items] == ["clear", "update"]
    assert items[1][1]["details"] == "Resume 2" and items[1][3] is True

    # clear + clear adds nothing, also when it is an update in between that folds away
    svc.clear()
    svc.clear()
    svc.update(_payload("Blip"))
    svc.clear()
    assert [it[0] for it in _drain(svc)] == ["clear"]


def test_enqueue_folding_keeps_the_faster_throttle():
    """A seek waiting behind a slow Discord is not held back by the next heartbeat."""
    svc = _idle_service()
    svc.update(_payload("Seek"), throttle=2.0, force=True)
    svc.update(_payload("Heartbeat"), force=True)
    assert _drain(svc) == [("update", _payload("Heartbeat"), 2.0, True)]


def test_enqueue_never_touches_the_shutdown_sentinel():
    svc = _idle_service()
    svc.clear()
    svc.update(_payload("Last"))
    svc.close()
    svc.update(_payload("Too late"))
    svc.clear()
    items = _drain(svc)
    assert items.count(None) == 1
    assert [it[0] for it in items[: items.index(None)]] == ["clear", "update"]


def test_clear_then_update_order_survives_a_busy_sender():
    transport = _GatedTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    # Something is already showing, so the clear is not a no-op
    svc._cleared = False
    stop = threading.Event()
    svc.start(threading.Event(), stop)
    try:
        assert transport.connecting.wait(5)
        svc.update(_payload("Old"))
        svc.clear()
        svc.update(_payload("Resume"))
        transport.opened.set()
        assert _wait_for(lambda: len(transport.calls) == 2)
        assert _titles(transport) == [None, "Resume"]
    finally:
        transport.opened.set()
        stop.set()
        svc.close()


def test_close_works_with_a_full_queue():
    transport = _GatedTransport()
    svc = PresenceService(
        "123", min_interval=5.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    svc.start(threading.Event(), threading.Event())
    thread = svc._thread
    assert transport.connecting.wait(5)
    svc.clear()
    for n in range(50):
        svc.update(_payload(f"Beat {n}"), force=True)
    threading.Timer(0.05, transport.opened.set).start()
    svc.close()
    assert not thread.is_alive()
    # No stop event here: only the sentinel can have ended the loop
    assert _titles(transport) == ["Beat 49"]
    assert transport.closed is True


def test_concurrent_producers_never_lose_the_newest_update():
    transport = FakeTransport()
    svc = PresenceService(
        "123", min_interval=0.0, dry_run=False,
        transport_factory=lambda _id: transport, clock=FakeClock(),
    )
    svc.start(threading.Event(), threading.Event())
    thread = svc._thread

    def produce(name: str) -> None:
        for n in range(300):
            if n % 7 == 0:
                svc.clear()
            svc.update(_payload(f"{name} {n}"), force=True)

    workers = [threading.Thread(target=produce, args=(name,)) for name in ("A", "B")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    svc.update(_payload("Final"), force=True)
    svc.close()
    assert not thread.is_alive()
    assert _titles(transport)[-1] == "Final"
