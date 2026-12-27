from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from airplay_presence import __main__ as entry
from airplay_presence.ui.ringlog import RingBufferHandler

ROOT = Path(__file__).resolve().parent.parent
REASON = "failed to start AirPlay receiver: port 7000 is already in use"

needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="root ignores directory permissions"
)


@pytest.fixture(autouse=True)
def _restore_process_state():
    """main() rewires logging, signals and excepthooks; undo all of it."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    watchdog_level = logging.getLogger("watchdog").level
    signals = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    hooks = sys.excepthook, threading.excepthook
    yield
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("watchdog").setLevel(watchdog_level)
    for sig, handler in signals.items():
        signal.signal(sig, handler)
    sys.excepthook, threading.excepthook = hooks


class _FakeContainer:
    """Just enough of AppContainer for main() to start (or fail to) and leave."""

    def __init__(self, starts: bool) -> None:
        self._starts = starts
        self.stop_event = threading.Event()
        self.failed = threading.Event()
        self.crashed = threading.Event()
        self.gate_discord = False
        self.bridge = SimpleNamespace(activated=True)
        self.shutdowns = 0

    def start(self) -> bool:
        log = logging.getLogger("airplay-presence")
        if not self._starts:
            log.error(REASON)
            return False
        log.info("receiver started")
        self.stop_event.set()  # leave the supervision loop right away
        return True

    def check_airplay_alive(self) -> None:
        pass

    def shutdown(self) -> None:
        self.shutdowns += 1
        logging.getLogger("airplay-presence").debug("container shut down")


def _run_main(monkeypatch, *argv: str, tty: bool, starts: bool) -> int:
    container = _FakeContainer(starts)
    monkeypatch.setattr(
        entry, "AppContainer", SimpleNamespace(from_args=lambda args, tui_planned: container)
    )
    monkeypatch.setattr(sys, "argv", ["airplay-presence", "--dry-run", *argv])
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty, raising=False)
    return entry.main()


def _file_handlers() -> list[logging.FileHandler]:
    return [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]


# ------------------------------------------------------------- failed start
@pytest.mark.parametrize(
    ("argv", "tty"),
    [
        ((), True),  # terminal UI: only the in-memory ring is attached
        (("--no-tui",), True),
        ((), False),
        (("--daemon",), False),
    ],
    ids=["tui", "no-tui", "piped", "daemon"],
)
def test_failed_start_prints_its_reason_once(monkeypatch, capsys, argv, tty):
    assert _run_main(monkeypatch, *argv, tty=tty, starts=False) == 1
    assert capsys.readouterr().err.count(REASON) == 1


# ----------------------------------------------------------------- log file
def test_log_file_is_owner_only(monkeypatch, tmp_path):
    path = tmp_path / "logs" / "airplay.log"
    previous = os.umask(0)
    try:
        assert _run_main(monkeypatch, "--no-tui", "--log", str(path), tty=False, starts=True) == 0
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "receiver started" in path.read_text()


def test_log_file_keeps_recording_after_the_terminal_ui_crashed(monkeypatch, capsys, tmp_path):
    def explode(**_kwargs):
        raise RuntimeError("the UI exploded")

    monkeypatch.setattr("airplay_presence.ui.tui.UiContext", explode)
    monkeypatch.setattr(_FakeContainer, "__getattr__", lambda self, name: None, raising=False)
    path = tmp_path / "airplay.log"
    assert _run_main(monkeypatch, "--no-uxplay", "--log", str(path), tty=True, starts=True) == 1
    recorded = path.read_text()
    assert "receiver started" in recorded
    assert "terminal UI failed: the UI exploded" in recorded
    assert "Traceback (most recent call last)" in recorded
    # still at DEBUG, while the terminal stays at INFO
    assert "container shut down" in recorded
    err = capsys.readouterr().err
    assert err.count("terminal UI failed: the UI exploded") == 1
    assert "container shut down" not in err


@needs_permissions
def test_unwritable_log_directory_does_not_stop_startup(monkeypatch, capsys, tmp_path):
    folder = tmp_path / "root-owned"
    folder.mkdir(mode=0o500)
    path = folder / "airplay.log"
    assert _run_main(monkeypatch, "--no-tui", "--log", str(path), tty=False, starts=True) == 0
    err = capsys.readouterr().err
    assert "WARNING" in err and str(path) in err and "Permission denied" in err
    assert "receiver started" in err
    assert not path.exists()


def test_unusable_log_folder_warns_in_the_ring_for_the_tui(tmp_path):
    (tmp_path / "file").write_text("")
    path = tmp_path / "file" / "airplay.log"  # its parent is not a directory
    args = SimpleNamespace(verbose=False, no_tui=False, daemon=False, dry_run=True, log=str(path))
    ring = entry._setup_logging(args, stdout_is_tty=True)
    assert isinstance(ring, RingBufferHandler)
    warnings = [line.message for line in ring.snapshot() if line.levelno == logging.WARNING]
    assert len(warnings) == 1 and str(path) in warnings[0]
    assert _file_handlers() == []


def test_log_file_that_cannot_be_made_private_is_not_used(monkeypatch, capsys, tmp_path):
    path = tmp_path / "airplay.log"
    path.write_text("")
    path.chmod(0o644)

    def refuse(target, mode, **kwargs):
        raise PermissionError(1, "Operation not permitted", str(target))

    monkeypatch.setattr(entry.os, "chmod", refuse)
    assert _run_main(monkeypatch, "--no-tui", "--log", str(path), tty=False, starts=True) == 0
    assert "Operation not permitted" in capsys.readouterr().err
    assert path.read_text() == ""


@pytest.mark.parametrize("tty", [True, False], ids=["tui", "headless"])
def test_uncaught_exceptions_reach_the_terminal_without_a_log_file(capsys, tmp_path, tty):
    (tmp_path / "file").write_text("")
    args = SimpleNamespace(
        verbose=False, no_tui=False, daemon=False, dry_run=True, log=str(tmp_path / "file" / "x.log")
    )
    ring = entry._setup_logging(args, stdout_is_tty=tty)
    capsys.readouterr()

    # worker threads: recorded, but never drawn over a running terminal UI
    thread = threading.Thread(target=lambda: 1 / 0, name="worker")
    thread.start()
    thread.join()
    if ring is not None:
        assert capsys.readouterr().err == ""
        assert "ZeroDivisionError" in ring.snapshot()[-1].formatted
    else:
        assert capsys.readouterr().err.count("ZeroDivisionError") == 1

    # the main thread is about to exit, so nobody would ever read the ring
    try:
        raise RuntimeError("boom at startup")
    except RuntimeError:
        sys.excepthook(*sys.exc_info())
    assert capsys.readouterr().err.count("RuntimeError: boom at startup") == 1


# ---------------------------------------------------- Compose quick starts
def _documented_commands(name: str, runtime: str) -> str:
    """The quick start a reader would paste, taken from the file itself."""
    text = (ROOT / name).read_text(encoding="utf-8")
    if name == "compose.yaml":
        # commands are the comment paragraphs indented by three spaces
        header = text.split("\nservices:", 1)[0]
        blocks = [
            "\n".join(line[4:] for line in block.splitlines() if line.startswith("#   "))
            for block in re.split(r"\n#?\n", header)
        ]
    else:
        fenced = re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
        prose = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        blocks = fenced + re.findall(r"`([^`\n]+)`", prose)
    found = [block for block in blocks if f"{runtime} compose up" in block]
    assert len(found) == 1, f"{name}: expected one {runtime} quick start, found {found}"
    return found[0]


def _stub_bin(folder: Path, record: Path) -> Path:
    """A PATH holding only stubs and the two tools the quick starts need.

    The real docker and podman are not on it, so they cannot be reached.
    """
    folder.mkdir()
    for tool in ("env", "mkdir"):
        os.symlink(shutil.which(tool), folder / tool)
    recorder = folder / "recorder.py"
    recorder.write_text(
        "import json, os, sys\n"
        "config = os.environ.get('XDG_CONFIG_HOME') or os.environ['HOME'] + '/.config'\n"
        "json.dump({'argv': sys.argv[1:], 'env': dict(os.environ),\n"
        "           'run': os.path.isdir('.run'),\n"
        "           'config': os.path.isdir(config + '/airplay-presence')},\n"
        f"          open({str(record)!r}, 'w'))\n"
    )
    stubs = {
        "docker": f'exec {shlex.quote(sys.executable)} -I {shlex.quote(str(recorder))} docker "$@"',
        "podman": f'exec {shlex.quote(sys.executable)} -I {shlex.quote(str(recorder))} podman "$@"',
        # not this machine's ids: 1000 is also what Compose falls back to
        "id": 'case "$1" in -u) echo 4242;; -g) echo 4343;; esac',
    }
    for name, body in stubs.items():
        stub = folder / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    return folder


@pytest.mark.parametrize("xdg", [True, False], ids=["xdg-config-home", "home-config"])
@pytest.mark.parametrize(
    ("name", "runtime"),
    [("compose.yaml", "docker"), ("compose.yaml", "podman"), ("README.md", "docker")],
)
def test_documented_compose_command_works_in_bash(tmp_path, name, runtime, xdg):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    commands = _documented_commands(name, runtime)
    record = tmp_path / "record.json"
    home, checkout = tmp_path / "home", tmp_path / "checkout"
    home.mkdir()
    checkout.mkdir()
    env = {"HOME": str(home), "PATH": str(_stub_bin(tmp_path / "bin", record))}
    if xdg:
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg config")

    done = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", commands],
        cwd=checkout, env=env, capture_output=True, text=True, timeout=30,
    )
    assert done.stderr == ""
    assert done.returncode == 0
    call = json.loads(record.read_text())
    assert call["argv"] == [runtime, "compose", "up", "-d", "--build"]
    assert (call["env"].get("UID"), call["env"].get("GID")) == ("4242", "4343")
    assert call["env"]["DISCORD_CLIENT_ID"] == "YOUR_APP_ID"
    # both mounts must exist before the runtime can create them as root
    assert call["run"] and call["config"]
    if runtime == "podman":
        assert call["env"]["XDG_RUNTIME_DIR"] == "/run/user/4242"
