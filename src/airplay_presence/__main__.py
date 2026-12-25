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
    if not args.no_tui and stdout_is_tty:
        try:
            import textual  # noqa: F401
        except ImportError:
            stdout_is_tty = False
    if not args.verbose:
        logging.getLogger("watchdog").setLevel(logging.INFO)
    if not args.no_tui and stdout_is_tty:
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
    path.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only permissions: persists public tunnel URL and listening history
    fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.close(fd)
    os.chmod(str(path), 0o600)
    handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    logging.getLogger().addHandler(handler)

    def _thread_excepthook(exc) -> None:
        log.error(
            "uncaught exception in thread %s",
            exc.thread.name if exc.thread is not None else "?",
            exc_info=(exc.exc_type, exc.exc_value, exc.exc_traceback),
        )

    def _sys_excepthook(kind, value, tb) -> None:
        log.critical("uncaught exception in main thread", exc_info=(kind, value, tb))

    threading.excepthook = _thread_excepthook
    sys.excepthook = _sys_excepthook
    log.debug(
        "session start: python %s on %s; dry_run=%s; tui=%s; args=%r",
        sys.version.split()[0], sys.platform, args.dry_run, not args.no_tui, vars(args),
    )
    log.info("log file: %s (DEBUG level; exceptions and payloads included)", path)


def main() -> int:
    args = parse_args()
    stdout_is_tty = False
    try:
        stdout_is_tty = sys.stdout.isatty()
    except Exception:
        pass
    ring = _setup_logging(args, stdout_is_tty)
    tui_planned = ring is not None

    container = AppContainer.from_args(args, tui_planned=tui_planned)

    def shutdown(signum, frame) -> None:
        container.stop_event.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    if not container.start():
        return 1

    def fallback_logging() -> None:
        level = logging.DEBUG if args.verbose else logging.INFO
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)-7s %(message)s",
            datefmt="%H:%M:%S",
            stream=sys.stderr,
            force=True,
        )

    def dump_recent_log(count: int = 60) -> None:
        if ring is None:
            return
        for line in ring.snapshot()[-count:]:
            try:
                print(line.formatted, file=sys.stderr)
            except (BrokenPipeError, ValueError):
                return

    ui_error: list[BaseException] = []
    try:
        if tui_planned:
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
        if tui_planned and ui_error:
            fallback_logging()
            log.error("terminal UI failed: %s", ui_error[-1], exc_info=ui_error[-1])
        if not tui_planned or ui_error:
            if container.gate_discord and not container.bridge.activated:
                log.warning(
                    "no terminal UI available to approve the tunnel wait; "
                    "starting Discord presence without it"
                )
                container.activate_discord("no approval UI")
            while not container.stop_event.is_set():
                time.sleep(0.5)
                container.check_airplay_alive()
        elif container.failed.is_set() or container.crashed.is_set():
            fallback_logging()
            dump_recent_log()
    finally:
        container.shutdown()
    return 1 if (container.failed.is_set() or container.crashed.is_set() or ui_error) else 0


if __name__ == "__main__":
    raise SystemExit(main())
