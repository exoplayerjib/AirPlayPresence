"""Hostile input, device switches, pipeline failures and the playback signal."""

from __future__ import annotations

import contextlib
import itertools
import os
import plistlib
import queue
import socket
import struct
import subprocess
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.native

_names = (f"AirPlayRobust{os.getpid()}x{n}" for n in itertools.count())

# A crash must not leave a core behind, hence PR_SET_DUMPABLE = 0.
CHILD = """
import ctypes, sys
ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
from airplay_presence._airplay import NativeAirPlayServer

seen = set()
def note(kind, text):
    if "\\ufffd" in text and kind not in seen:
        seen.add(kind)
        print("replaced", kind, flush=True)
        raise ValueError("a callback that raises must not matter either")

server = NativeAirPlayServer(name=sys.argv[1], port=int(sys.argv[2]), audio_device="fakesink")
server.set_callbacks(
    on_log=lambda level, message: note("log", message),
    on_connection=lambda connected, client: note("client", client),
)
try:
    server.start()
except RuntimeError as exc:
    print("unavailable", exc, flush=True)
    sys.exit(0)
print("ready", flush=True)
sys.stdin.read()
server.stop()
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return min(probe.getsockname()[1], 65000)


def _skip_if_unavailable(message: str) -> None:
    if any(tok in message.lower() for tok in ("dnssd", "dns-sd", "avahi", "gstreamer")):
        pytest.skip(f"no AirPlay receiver on this machine: {message}")


def _request(line: str, body: bytes = b"", cseq: bytes = b"1", content_type: str = "") -> bytes:
    head = line.encode() + b"\r\nCSeq: " + cseq + b"\r\n"
    if content_type:
        head += f"Content-Type: {content_type}\r\n".encode()
    return head + b"Content-Length: %d\r\n\r\n" % len(body) + body


def _read_reply(sock: socket.socket) -> tuple[bytes, bytes]:
    """(head, body) of one response; empty when the receiver hung up instead."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return data, b""
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for header in head.split(b"\r\n")[1:]:
        key, _, value = header.partition(b":")
        if key.lower() == b"content-length":
            length = int(value)
    while len(body) < length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        body += chunk
    return head, body


class Receiver:
    """A receiver in a child process, so that a crash fails one test only."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.proc = subprocess.Popen(
            [sys.executable, "-c", CHILD, next(_names), str(port)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.put(line.rstrip("\n"))

    def said(self, timeout: float = 5.0) -> str:
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty:
            return ""

    def close(self) -> None:
        with contextlib.suppress(BrokenPipeError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(timeout=5.0)
        self.proc.stdout.close()

    def exchange(self, request: bytes, timeout: float = 5.0) -> bytes:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5.0) as sock:
                sock.sendall(request)
                sock.settimeout(timeout)
                return _read_reply(sock)[0]
        except (TimeoutError, ConnectionError):
            return b""

    def assert_alive(self, after: str) -> None:
        reply = self.exchange(_request("OPTIONS * RTSP/1.0", cseq=b"2"))
        if not reply.startswith(b"RTSP/1.0 200"):
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=5.0)
        assert self.proc.poll() is None, f"{after} killed the receiver (exit {self.proc.returncode})"
        assert reply.startswith(b"RTSP/1.0 200"), f"no answer after {after}: {reply!r}"


@contextlib.contextmanager
def _receiver():
    receiver = Receiver(_free_port())
    try:
        greeting = receiver.said(timeout=20.0)
        _skip_if_unavailable(greeting)
        assert greeting == "ready", greeting
        yield receiver
    finally:
        receiver.close()


def test_text_that_is_not_utf8_does_not_kill_the_receiver():
    with _receiver() as receiver:
        # rejected with a log line that quotes the header; UxPlay sends no reply
        receiver.exchange(_request("OPTIONS * RTSP/1.0", cseq=b"\xff"), timeout=0.5)
        receiver.assert_alive("a CSeq that is not UTF-8")
        assert receiver.said() == "replaced log"

        # the client name is reported again when its connection closes
        setup = plistlib.dumps({"eiv": b"x", "ekey": b"x", "name": "NAME"}, fmt=plistlib.FMT_BINARY)
        receiver.exchange(_request("SETUP rtsp://x/1 RTSP/1.0", setup.replace(b"NAME", b"\xff\xfe\xc3\x28")))
        receiver.assert_alive("a client name that is not UTF-8")
        assert receiver.said() == "replaced client"


# Everything conn_request() in third_party/uxplay/lib/raop.c dispatches.
HTTP_ROUTES = (
    "POST /reverse",
    "POST /play",
    "POST /getProperty?playbackAccessLog",
    "POST /scrub?position=12.5",
    "POST /scrub?position=",
    "POST /rate?value=1.0",
    "POST /rate?value=",
    "POST /stop",
    "POST /action",
    "POST /fp-setup2",
    "GET /server-info",
    "GET /playback-info",
    "PUT /setProperty?actionAtItemEnd",
    "PUT /setProperty?unknown",
    "POST /unknown",
)
RTSP_ROUTES = (
    "POST /feedback",
    "POST /pair-pin-start",
    "POST /pair-setup-pin",
    "POST /pair-setup",
    "POST /pair-verify",
    "POST /fp-setup",
    "POST /audioMode",
    "GET /info",
    "OPTIONS *",
    "SETUP rtsp://127.0.0.1/1",
    "GET_PARAMETER rtsp://127.0.0.1/1",
    "SET_PARAMETER rtsp://127.0.0.1/1",
    "RECORD rtsp://127.0.0.1/1",
    "FLUSH rtsp://127.0.0.1/1",
    "TEARDOWN rtsp://127.0.0.1/1",
    "ANNOUNCE rtsp://127.0.0.1/1",
)
BODIES = (
    (b"", ""),
    (b"\x00\xff%n junk", ""),
    (b"\x00\xff%n junk", "text/parameters"),
    (b"bplist00\xff\xff junk", "application/x-apple-binary-plist"),
)


def test_every_route_survives_empty_and_junk_requests():
    routes = [f"{route} HTTP/1.1" for route in HTTP_ROUTES] + [f"{route} RTSP/1.0" for route in RTSP_ROUTES]
    with _receiver() as receiver:
        for line in routes:
            for body, content_type in BODIES:
                reply = receiver.exchange(_request(line, body, content_type=content_type))
                receiver.assert_alive(f"{line!r} with body {body!r} ({content_type or 'untyped'})")
                assert reply, f"{line!r} with body {body!r} got no reply"
        # answered as "nothing is playing", not from the uninitialised struct UxPlay passes
        assert b"plist" not in receiver.exchange(_request("GET /playback-info HTTP/1.1"))


UPGRADE = _request("POST /reverse HTTP/1.1")
MALFORMED_REVERSE_REPLIES = (
    b"x\r\n\r\n",
    b"\r\n x\r\n\r\n",
    b"HTTP/1.1 200\r\n\r\n",  # one byte longer than the shortest header UxPlay can search
    b"HTTP/1.1 200 OK\r\nContent-Length: 18446744073709551615\r\n\r\n",
    b"HTTP/1.1 200 OK\r\ncontent-length:-1\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Length: 4096\r\n\r\n",
)


def test_malformed_replies_on_the_reverse_channel_do_not_kill_the_receiver():
    with _receiver() as receiver:
        for bad in MALFORMED_REVERSE_REPLIES:
            with socket.create_connection(("127.0.0.1", receiver.port), timeout=5.0) as sock:
                sock.sendall(UPGRADE)
                assert _read_reply(sock)[0].startswith(b"HTTP/1.1 101")
                sock.sendall(bad)
                time.sleep(0.1)
                # more data makes UxPlay look at the same bytes again
                with contextlib.suppress(ConnectionError):
                    sock.sendall(b"more")
                time.sleep(0.1)
            receiver.assert_alive(f"the reverse reply {bad!r}")


def test_well_formed_replies_on_the_reverse_channel_are_still_read():
    """UxPlay logs an event that has a body, which shows that it got through."""
    from airplay_presence._airplay import NativeAirPlayServer

    port, logs = _free_port(), []
    server = NativeAirPlayServer(name=next(_names), port=port, audio_device="fakesink")
    server.set_callbacks(on_log=lambda _level, message: logs.append(message))
    try:
        server.start()
    except RuntimeError as exc:
        _skip_if_unavailable(str(exc))
        raise
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(UPGRADE)
            assert _read_reply(sock)[0].startswith(b"HTTP/1.1 101")
            sock.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            for name, body in ((b"first", b"1234"), (b"second", b"x" * 1000)):
                sock.sendall(b"EVENT/1.0 200 %s\r\nContent-Length: %d\r\n\r\n%s" % (name, len(body), body))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not any("second" in line for line in logs):
                time.sleep(0.01)
    finally:
        server.stop()
    events = [line for line in logs if "event message with Body" in line]
    assert ["first" in events[0], "second" in events[1]] == [True, True]


def _alac_frame() -> bytes:
    """One stereo sample, uncompressed. Payloads under 16 bytes are never encrypted."""
    header = "001" + "0" * 4 + "0" * 12 + "1" + "00" + "1"  # stereo pair, sample count follows, raw
    bits = header + f"{1:032b}" + "0" * 32 + "111"
    return int(bits.ljust(96, "0"), 2).to_bytes(12, "big")


class Sender:
    """As much of an AirPlay sender as it takes to make audio arrive."""

    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.seq = 0
        self.data_port = 0

    def __enter__(self) -> Sender:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self.sock.close()
        self.udp.close()

    def request(self, line: str, payload: dict | None = None) -> bytes:
        body = plistlib.dumps(payload, fmt=plistlib.FMT_BINARY) if payload else b""
        self.sock.sendall(_request(f"{line} RTSP/1.0", body))
        head, reply = _read_reply(self.sock)
        assert head.startswith(b"RTSP/1.0 200"), head
        return reply

    def open_stream(self, **session) -> None:
        self.request("SETUP rtsp://x/1", {"eiv": bytes(16), "ekey": bytes(72), "timingPort": 9, **session})
        stream = {"type": 96, "ct": 2, "spf": 352, "controlPort": 0}
        reply = plistlib.loads(self.request("SETUP rtsp://x/1", {"streams": [stream]}))
        ports = reply["streams"][0]
        self.data_port = ports["dataPort"]
        # audio is held back until the first clock sync: RTP time 0 = one second on the sender's clock
        sync = struct.pack(">BBHIII I", 0x90, 0xD4, 4, 0, 1, 0, 77175)
        self.udp.sendto(sync, ("127.0.0.1", ports["controlPort"]))
        time.sleep(0.05)

    def play(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.packet()
            time.sleep(0.008)

    def packet(self) -> None:
        header = struct.pack(">BBHII", 0x80, 0x60, self.seq & 0xFFFF, self.seq * 352, 0)
        self.udp.sendto(header + _alac_frame(), ("127.0.0.1", self.data_port))
        self.seq += 1

    @contextlib.contextmanager
    def talking(self):
        """Keep packets coming, far closer together than real ones, whatever else happens."""
        stop = threading.Event()

        def keep_sending() -> None:
            while not stop.wait(0.0005):
                self.packet()

        talker = threading.Thread(target=keep_sending)
        talker.start()
        try:
            yield
        finally:
            stop.set()
            talker.join()

    def flush(self) -> None:
        self.request("FLUSH rtsp://x/1")


class Events:
    """Timestamped callbacks of an in-process receiver."""

    def __init__(self) -> None:
        self.states: list[tuple[float, str]] = []
        self.logs: list[tuple[float, int, str]] = []

    def on_state(self, state: str) -> None:
        self.states.append((time.monotonic(), state))

    def on_log(self, level: int, message: str) -> None:
        self.logs.append((time.monotonic(), level, message))

    def names(self) -> list[str]:
        return [state for _at, state in self.states]

    def wait_for(self, state: str, count: int = 1, timeout: float = 4.0) -> float:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            times = [at for at, name in self.states if name == state]
            if len(times) >= count:
                return times[count - 1]
            time.sleep(0.01)
        raise AssertionError(f"no {state!r} within {timeout}s: {self.names()}")


@contextlib.contextmanager
def _server(audio_device: str = "fakesink", **options):
    from airplay_presence._airplay import NativeAirPlayServer

    server = NativeAirPlayServer(name=next(_names), port=_free_port(), audio_device=audio_device, **options)
    events = Events()
    server.set_callbacks(on_playback_state=events.on_state, on_log=events.on_log)
    try:
        try:
            server.start()
        except RuntimeError as exc:
            _skip_if_unavailable(str(exc))
            raise
        yield server, events
    finally:
        server.stop()


def test_playback_state_follows_the_audio_packets():
    with _server() as (server, events):
        with Sender(server.port) as sender:
            sender.open_stream()
            time.sleep(0.1)
            assert events.names() == [], "a stream that was only set up is not playing"
            sender.play(0.3)
            events.wait_for("playing")

            # a seek: the sender flushes and carries straight on
            sender.flush()
            sender.play(2.5)
            assert events.names() == ["playing", "flushed"]

            # a pause: what was still in flight arrives, then nothing
            sender.flush()
            sender.play(0.05)
            silent_since = time.monotonic()
            paused_at = events.wait_for("paused")
            assert 1.8 <= paused_at - silent_since <= 3.3

            sender.play(0.1)
            events.wait_for("playing", count=2)
        # still "playing" when the connection goes: that alone ends it
        events.wait_for("stopped")
        time.sleep(1.2)
    assert events.names() == ["playing", "flushed", "flushed", "paused", "playing", "stopped"]


def test_packets_that_outlive_the_connection_are_not_playback():
    # "stopped" is reported while the audio thread is still being shut down
    with _server() as (server, events):
        for ended in range(1, 4):
            with Sender(server.port) as sender:
                sender.open_stream()
                with sender.talking():
                    events.wait_for("playing", count=ended)
                    sender.sock.close()
                    events.wait_for("stopped", count=ended)
                    time.sleep(0.1)
            assert events.names() == ["playing", "stopped"] * ended


def test_second_device_does_not_inherit_the_clock_offset():
    with _server(nohold=True) as (server, events), Sender(server.port) as first:
        first.open_stream()
        first.play(0.1)
        events.wait_for("playing")
        assert server._remote_clock_offset != 0
        with Sender(server.port) as second:
            second.request("OPTIONS *")
            assert server._remote_clock_offset == 0
            assert "stopped" not in events.names(), "a connection stayed open throughout"


def _clock_offset(server) -> float:
    """Seconds between the receiver's clock and the clock of the audio it is playing."""
    raw = server._remote_clock_offset
    return (raw - (1 << 64) if raw >> 63 else raw) / 1e9


def test_packets_of_the_replaced_device_do_not_leave_an_offset_behind():
    # its audio thread keeps going until libairplay gets round to dropping it
    with _server(nohold=True) as (server, _events):
        for _ in range(3):
            with Sender(server.port) as first:
                first.open_stream()  # without a timing protocol, UxPlay counts from 1900
                with first.talking():
                    time.sleep(0.05)
                    assert _clock_offset(server) < -2e9
                    with Sender(server.port) as second:
                        second.request("OPTIONS *")
                        second.open_stream(timingProtocol="NTP")
                        second.play(0.05)
                        assert abs(_clock_offset(server)) < 10.0


def _run_pipeline(description: str, seconds: float) -> tuple[int, str]:
    from airplay_presence import _airplay

    try:
        return _airplay._run_pipeline(description, seconds)
    except RuntimeError as exc:
        _skip_if_unavailable(str(exc))
        raise


def test_pipeline_messages_do_not_pile_up():
    # "level" is what UxPlay puts in its own pipelines; it posts every 100 ms
    pending, error = _run_pipeline("audiotestsrc is-live=true ! level ! fakesink sync=true", 0.5)
    assert (pending, error) == (0, "")


@pytest.mark.parametrize(
    "description, reason",
    [
        # fails while it is being started, in the calling thread
        ("filesrc location=/nonexistent/airplay ! fakesink", "/nonexistent/airplay"),
        # fails while it is playing, in a streaming thread
        ("audiotestsrc ! identity name=breaks error-after=3 ! fakesink", "breaks: Failed after iterations"),
    ],
)
def test_failing_pipeline_reports_its_error(description: str, reason: str):
    pending, error = _run_pipeline(description, 0.3)
    assert pending == 0
    assert reason in error


def test_failed_pipeline_is_logged_and_restarted_at_most_every_five_seconds():
    # every run of this output breaks after 20 buffers
    with _server("identity error-after=20 ! fakesink", audio_sync=False) as (server, events):
        with Sender(server.port) as sender:
            sender.open_stream()
            sender.play(6.5)
    starts = [at for at, _level, message in events.logs if message.startswith("start audio connection")]
    errors = [level for _at, level, message in events.logs if "Failed after iterations" in message]
    assert len(starts) == 3, "expected the first start, an immediate restart and one more 5 s later"
    assert starts[1] - starts[0] < 2.0
    assert starts[2] - starts[1] >= 5.0
    assert errors[:2] == [3, 3]
    assert events.names()[0] == "playing"
    assert "paused" not in events.names()


def _drive(*steps) -> list[tuple[float, str]]:
    """Feed (kind, start, stop, step) runs to an AudioActivity ticked once a second."""
    from airplay_presence._airplay import _AudioActivity

    timeline = []
    for kind, *when in steps:
        start, stop, step = when if len(when) == 3 else (when[0], when[0], 1.0)
        count = int(round((stop - start) / step)) + 1
        timeline += [(start + i * step, kind) for i in range(count)]
    last = max(at for at, _kind in timeline)
    timeline += [(float(second), "tick") for second in range(int(last) + 1)]
    activity = _AudioActivity()
    seen = []
    for at, kind in sorted(timeline):
        change = activity.stop() if kind == "stop" else getattr(activity, kind)(at)
        if change:
            seen.append((at, change))
    return seen


RATE = 0.008  # one ALAC packet


def test_activity_first_packet_is_playing_once():
    assert _drive(("tick", 3.0)) == []
    assert _drive(("packet", 0.5, 20.0, RATE)) == [(0.5, "playing")]


def test_activity_seek_is_neither_a_pause_nor_a_new_start():
    # packets take 1.2 s to come back after the flush
    seen = _drive(("packet", 0.0, 5.0, RATE), ("flush", 5.0), ("packet", 6.2, 20.0, RATE))
    assert seen == [(0.0, "playing")]


def test_activity_threshold_returns_to_five_seconds_after_a_seek():
    seen = _drive(("packet", 0.0, 5.0, RATE), ("flush", 5.0), ("packet", 5.3, 8.5, RATE), ("tick", 20.0))
    assert seen == [(0.0, "playing"), (14.0, "paused")]


@pytest.mark.parametrize("leftovers_until", [None, 5.04, 5.4])
def test_activity_pause_follows_a_flush_after_two_seconds(leftovers_until):
    steps = [("packet", 0.0, 4.99, RATE), ("flush", 5.0), ("tick", 20.0)]
    if leftovers_until:
        steps.append(("packet", 5.001, leftovers_until, RATE))
    seen = _drive(*steps)
    # the timer looks once a second
    assert seen == [(0.0, "playing"), (8.0 if leftovers_until else 7.0, "paused")]


def test_activity_one_late_packet_does_not_undo_a_flush():
    seen = _drive(("packet", 0.0, 4.99, RATE), ("flush", 5.0), ("packet", 6.1), ("tick", 20.0))
    assert seen == [(0.0, "playing"), (9.0, "paused")]


def test_activity_plain_silence_pauses_after_five_seconds():
    seen = _drive(("packet", 0.0, 3.5, RATE), ("tick", 30.0))
    assert seen == [(0.0, "playing"), (9.0, "paused")]


def test_activity_flush_never_postpones_a_pause():
    # flushes (a scrub on the phone) during silence that is already nearly 5 s old
    seen = _drive(("packet", 0.0, 1.0, RATE), ("flush", 3.5, 9.5, 0.5), ("tick", 20.0))
    assert seen == [(0.0, "playing"), (6.0, "paused")]


def test_activity_flush_without_audio_says_nothing():
    assert _drive(("flush", 1.0), ("tick", 20.0)) == []
    seen = _drive(("packet", 0.0, 1.0, RATE), ("flush", 1.0), ("flush", 6.0), ("tick", 20.0))
    assert seen == [(0.0, "playing"), (3.0, "paused")]


def test_activity_resume_and_stop():
    seen = _drive(
        ("packet", 0.0, 1.0, RATE), ("flush", 1.0),
        ("packet", 10.0, 12.0, RATE), ("stop", 12.5), ("tick", 30.0),
        ("packet", 40.0, 41.0, RATE),
    )
    assert seen == [(0.0, "playing"), (3.0, "paused"), (10.0, "playing"), (40.0, "playing")]
