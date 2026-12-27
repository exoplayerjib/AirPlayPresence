from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .cli import parse_args
from .core.events import ConfigUpdated
from .orchestrator import AppContainer

log = logging.getLogger("airplay-presence")


def _setup_logging(args, stdout_is_tty: bool):
    level = logging.DEBUG if args.verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)  # handlers enforce their own levels
    root.handlers.clear()
    ring = None
    daemon_mode = bool(getattr(args, "daemon", False))
    if not args.no_tui and stdout_is_tty and not daemon_mode:
        try:
            import textual  # noqa: F401
        except ImportError:
            stdout_is_tty = False
    if not args.verbose:
        logging.getLogger("watchdog").setLevel(logging.INFO)
    if daemon_mode:
        from .ui.ringlog import RingBufferHandler

        ring = RingBufferHandler(level=level)
        root.addHandler(ring)
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(level)
        console.setFormatter(fmt)
        root.addHandler(console)
    elif not args.no_tui and stdout_is_tty:
        from .ui.ringlog import RingBufferHandler

        ring = RingBufferHandler(level=level)
        root.addHandler(ring)
    else:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(level)
        console.setFormatter(fmt)
        root.addHandler(console)
    _attach_log_file(args)
    return ring


def _attach_log_file(args) -> None:
    if not args.log:
        return
    path = Path(args.log).expanduser()
    handler = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Owner-only permissions: persists public tunnel URL and listening history
        fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        os.close(fd)
        os.chmod(str(path), 0o600)
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    except OSError as exc:
        # e.g. a bind mount that Docker created as root; never fatal
        log.warning(
            "cannot use the log file %s (%s); continuing without it", path, exc.strerror or exc
        )
    else:
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
        )
        logging.getLogger().addHandler(handler)

    def _thread_excepthook(exc) -> None:
        log.error(
            "uncaught exception in thread %s",
            exc.thread.name if exc.thread is not None else "?",
            exc_info=(exc.exc_type, exc.exc_value, exc.exc_traceback),
        )

    def _sys_excepthook(kind, value, tb) -> None:
        log.critical("uncaught exception in main thread", exc_info=(kind, value, tb))
        if not _has_console():
            # the process is about to exit, so nobody would read the ring
            sys.__excepthook__(kind, value, tb)

    threading.excepthook = _thread_excepthook
    sys.excepthook = _sys_excepthook
    log.debug(
        "session start: python %s on %s; dry_run=%s; tui=%s; args=%r",
        sys.version.split()[0], sys.platform, args.dry_run, not args.no_tui, vars(args),
    )
    if handler is not None:
        log.info("log file: %s (DEBUG level; exceptions and payloads included)", path)


def _has_console() -> bool:
    # exact type: a FileHandler is a StreamHandler too, but not a visible one
    return any(type(handler) is logging.StreamHandler for handler in logging.getLogger().handlers)


def _fallback_logging(args) -> None:
    """Send the log to stderr once the terminal UI is gone (or never started)."""
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if not isinstance(handler, logging.FileHandler):  # the --log file keeps recording
            root.removeHandler(handler)
            handler.close()
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    root.addHandler(console)


def _dump_recent_log(ring, count: int = 60) -> None:
    """Print what only the in-memory ring has recorded so far."""
    if ring is None:
        return
    for line in ring.snapshot()[-count:]:
        try:
            print(line.formatted, file=sys.stderr)
        except (BrokenPipeError, ValueError):
            return


def _run_wait(args) -> int:
    from .ipc import ControlClient

    client = ControlClient(args.socket)
    try:
        return 0 if client.wait_ready(args.timeout) else 1
    finally:
        client.close()


def _run_attach(args) -> int:
    from .ipc import ControlClient, DaemonUnavailableError, RemoteUiSession

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("error: attach requires an interactive terminal (TTY).", file=sys.stderr)
        return 1

    client = ControlClient(args.socket)
    try:
        if args.wait > 0 and not client.wait_ready(args.wait):
            print(
                f"error: AirPlayPresence daemon did not become ready within {args.wait:g}s.",
                file=sys.stderr,
            )
            return 1
        session = RemoteUiSession(client)
        try:
            session.connect()
        except DaemonUnavailableError:
            print(
                "AirPlayPresence is not running (could not connect to control socket).",
                file=sys.stderr,
            )
            return 1

        root = logging.getLogger()
        root.handlers.clear()
        root.addHandler(logging.NullHandler())

        from .ui import tui

        app = tui.AirPlayPresenceApp(session.build_ui_context())

        def _detach_on_signal(signum, frame) -> None:
            app.detached = True
            try:
                app.action_detach_ui()
            except RuntimeError:
                pass

        for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                signal.signal(sig, _detach_on_signal)

        try:
            app.run()
        finally:
            session.close()
        if app.fatal_error is not None:
            print(f"error: terminal UI failed: {app.fatal_error}", file=sys.stderr)
            return 1
        if app.quit_requested:
            client.wait_closed(timeout=5.0)
            print("AirPlayPresence stopped.")
        elif session.daemon_stopped:
            print("AirPlayPresence stopped.")
        else:
            print(
                "Detached — AirPlayPresence is still running in the background.\n"
                "  Attach: airplaypresence attach\n"
                "  Stop:   airplaypresence stop"
            )
        return 0
    finally:
        client.close()


def main() -> int:
    args = parse_args()
    command = getattr(args, "command", "run")
    if command == "wait":
        return _run_wait(args)
    if command == "attach":
        return _run_attach(args)

    daemon_mode = bool(getattr(args, "daemon", False))
    stdout_is_tty = False
    try:
        stdout_is_tty = sys.stdout.isatty()
    except Exception:
        pass
    ring = _setup_logging(args, stdout_is_tty)
    tui_planned = (not args.no_tui) if daemon_mode else (ring is not None)

    container = AppContainer.from_args(args, tui_planned=tui_planned)

    def shutdown(signum, frame) -> None:
        container.stop_event.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    if not container.start():
        if tui_planned and not daemon_mode:
            # so far only the ring knows why; the other modes already logged it
            _fallback_logging(args)
            _dump_recent_log(ring)
        return 1

    control_server = None
    if daemon_mode:
        from .ipc import ControlServer

        control_server = ControlServer(
            args.control_socket,
            container,
            ring,
            dry_run=args.dry_run,
            verbose=args.verbose,
        )
        try:
            control_server.start()
        except Exception as exc:
            log.error("failed to start control socket: %s", exc)
            container.shutdown()
            return 1

    ui_error: list[BaseException] = []
    try:
        if daemon_mode:
            log.info("daemon ready (control socket: %s)", args.control_socket)
            while not container.stop_event.is_set():
                time.sleep(0.5)
                container.check_airplay_alive()
        elif tui_planned:
            try:
                from .ui import tui

                ctx = tui.UiContext(
                    state=container.state,
                    ring=ring,
                    bridge=container.bridge,
                    tunnel=container.tunnel,
                    artwork=container.artwork,
                    webui=container.webui,
                    mpris=container.mpris,
                    uxplay=None if args.no_uxplay else container.airplay.tui_handle(),
                    spectrum=None if args.no_uxplay else container.airplay.spectrum,
                    local_art=container.local_art,
                    config_path=container.config_path,
                    cover_path=container.image_path,
                    config=container.config,
                    idle_config=container.idle_config,
                    on_config_change=lambda: container.bus.publish(ConfigUpdated(kind="presence")),
                    on_idle_change=lambda: container.bus.publish(ConfigUpdated(kind="idle")),
                    on_buttons_change=lambda: container.bus.publish(ConfigUpdated(kind="buttons")),
                    stop_event=container.stop_event,
                    activate_discord=container.activate_discord,
                    on_tick=container.check_airplay_alive,
                    dry_run=args.dry_run,
                    verbose=args.verbose,
                )
                app = tui.AirPlayPresenceApp(ctx)
                app.run()
                if app.fatal_error is not None:
                    raise app.fatal_error
            except Exception as exc:
                ui_error.append(exc)
        if not daemon_mode and tui_planned and ui_error:
            _fallback_logging(args)
            log.error("terminal UI failed: %s", ui_error[-1], exc_info=ui_error[-1])
        if not daemon_mode and (not tui_planned or ui_error):
            if container.gate_discord and not container.bridge.activated:
                log.warning(
                    "no terminal UI available to approve the tunnel wait; "
                    "starting Discord presence without it"
                )
                container.activate_discord("no approval UI")
            while not container.stop_event.is_set():
                time.sleep(0.5)
                container.check_airplay_alive()
        elif not daemon_mode and (container.failed.is_set() or container.crashed.is_set()):
            _fallback_logging(args)
            _dump_recent_log(ring)
    finally:
        if control_server is not None:
            control_server.shutdown()
        container.shutdown()
    return 1 if (container.failed.is_set() or container.crashed.is_set() or ui_error) else 0


if __name__ == "__main__":
    raise SystemExit(main())
