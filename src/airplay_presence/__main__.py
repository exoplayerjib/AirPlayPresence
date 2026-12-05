from __future__ import annotations
import collections
import logging
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from watchdog.observers import Observer

from .ringlog import RingBufferHandler
from .artwork import ArtWorker, ArtworkResolver, DeezerLookup, LocalArtSource
from .cli import parse_args
from .config import IdlePresenceConfig, PresenceConfig
from .constants import IDLE_CONFIG_FILENAME, TUNNEL_GATE_REASON
from .mpris import MPRIS_AVAILABLE, MprisServer
from .presence import PresenceBridge
from .state import AppState, ProgressState
from .tunnel import CloudflareTunnel
from .uxplay import read_uxplay_output, spawn_uxplay
from .webui import WebUIManager, make_art_server
from .worker import Debouncer, MetaFileHandler, run_worker

log = logging.getLogger("airplay-presence")


def _setup_logging(args, stdout_is_tty: bool) -> "RingBufferHandler | None":
    level = logging.DEBUG if args.verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)  # handlers enforce their own levels
    root.handlers.clear()
    ring = None
    if not args.no_tui and stdout_is_tty:
        try:
            import textual  # noqa: F401  (availability probe only)
        except ImportError:
            stdout_is_tty = False
    if not args.verbose:
        # watchdog logs every inotify event at DEBUG: a firehose in the file
        # log, and an endless feedback loop if the --log file happens to live
        # in the watched directory. Keep it at INFO unless --verbose.
        logging.getLogger("watchdog").setLevel(logging.INFO)
    if not args.no_tui and stdout_is_tty:
        from .ringlog import RingBufferHandler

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
    """--log FILE: append everything (DEBUG) to a file — no details spared.

    Goes beyond the console: full DEBUG fidelity (every uxplay line, every
    Discord payload with timers, reconnects, art pipeline internals) plus
    uncaught exceptions from any thread via excepthooks.
    """
    if not args.log:
        return
    path = Path(args.log).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Owner-only permissions: this log persists the public tunnel URL and
    # the full listening history. os.open creates atomically at 0600 (the
    # umask can only narrow that), and the chmod also tightens a file that
    # already existed with looser permissions.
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
    meta_path = Path(args.meta_file)
    image_path = Path(args.image_file)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    if args.log:
        try:
            if Path(args.log).expanduser().resolve().parent == meta_path.parent.resolve():
                log.warning(
                    "the --log file lives in the watched metadata directory (%s); "
                    "put it elsewhere to keep the log readable",
                    meta_path.parent,
                )
        except OSError:
            pass
    config_path = Path(args.config).expanduser() if args.config else Path.home() / ".config" / "airplay-presence" / "config.json"
    if not args.config and not config_path.exists():
        legacy = Path.home() / ".config" / "uxplay-presence" / "config.json"
        if legacy.exists():
            config_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy), str(config_path))
            log.info("migrated config from %s", legacy)
            try:
                legacy.parent.rmdir()
            except OSError:
                pass

    progress = ProgressState()
    state = AppState(progress)
    config = PresenceConfig(config_path)
    idle_config_path = (
        Path(args.idle_config).expanduser()
        if args.idle_config
        else config_path.parent / IDLE_CONFIG_FILENAME
    )
    idle_config = IdlePresenceConfig(idle_config_path)
    jobs: "queue.Queue[str | tuple]" = queue.Queue()
    stop_event = threading.Event()
    failed = threading.Event()
    crashed = threading.Event()
    debouncer = Debouncer(args.debounce, jobs.put)

    # Presence gate: with the TUI in charge, Discord stays untouched until
    # the cover-art tunnel is ready or the user approves starting without
    # it. Plain-log/headless runs (and --dry-run) keep the old behaviour —
    # there is nobody to ask, and a systemd unit must not sit idle forever.
    tui_planned = ring is not None
    tunnel_enabled = not args.no_tunnel
    gate_discord = (
        tunnel_enabled and tui_planned and not args.dry_run and not args.allow_no_tunnel
    )
    bridge = PresenceBridge(
        args.client_id or "",
        args.min_interval,
        args.dry_run,
        require_activation=gate_discord,
    )
    if idle_config.get().get("enabled"):
        # the custom presence is Discord's first activity: connect now even
        # though real tracks stay staged until the tunnel is ready/approved
        bridge.allow_ipc("custom presence enabled")

    def activate_discord(reason: str) -> bool:
        newly = bridge.activate(reason)
        if newly:
            # republish whatever is playing right now with fresh timestamps
            # ("activate", not "refresh": the worker skips it while idle/paused)
            jobs.put("activate")
        return newly

    art_server = None
    tunnel = CloudflareTunnel(
        args.tunnel_port,
        enabled=tunnel_enabled,
        on_ready=lambda: activate_discord(TUNNEL_GATE_REASON),
    )
    if tunnel_enabled:
        art_server = make_art_server(args.tunnel_port, image_path, idle_config)
        if art_server is not None:
            tunnel.start()
        else:
            # no origin to serve: without this the status would say "starting"
            # forever and the presence gate would wait for a tunnel that can
            # never come up
            tunnel.mark_unavailable("art server failed")
    artwork = ArtworkResolver(
        LocalArtSource(tunnel, image_path),
        itunes=args.itunes_art,
        deezer=DeezerLookup() if args.deezer_art else None,
    )
    art_worker = ArtWorker(artwork, image_path, jobs.put, stop_event)

    webui = WebUIManager(
        args.ui_port,
        state,
        image_path,
        config,
        lambda: jobs.put("refresh"),
        enabled=not args.no_ui,
        no_browser=args.no_browser,
        idle_config=idle_config,
        on_idle_change=lambda: jobs.put("idle-refresh"),
        on_buttons_change=lambda: jobs.put("buttons-refresh"),
        tunnel=tunnel,
    )

    mpris = None
    if not args.no_mpris:
        if not MPRIS_AVAILABLE:
            log.warning("MPRIS disabled (dbus-next is not installed)")
        else:
            mpris = MprisServer(webui.url_if_running, image_path, progress)
            mpris.start()

    proc: subprocess.Popen | None = None
    tail: collections.deque = collections.deque(maxlen=15)
    uxplay_dead = threading.Event()
    if not args.no_uxplay:
        proc = spawn_uxplay(args, meta_path, image_path)
        reader = threading.Thread(
            target=read_uxplay_output, args=(proc, progress, tail, uxplay_dead), daemon=True
        )
        reader.start()
        time.sleep(1.0)
        if proc.poll() is not None:
            recent = "\n".join(tail) or "(none)"
            message = f"uxplay exited immediately; recent output:\n{recent}"
            if ring is not None:
                try:
                    print(message, file=sys.stderr)
                except BrokenPipeError:
                    pass
            else:
                log.error(message)
            tunnel.shutdown()
            if art_server is not None:
                art_server.shutdown()
                art_server.server_close()
            webui.stop()
            return 1
        log.info("uxplay running (pid %d)", proc.pid)

    # The web UI is off by default: --web-ui opts into starting it at boot.
    if args.web_ui and not args.no_ui:
        if webui.start() and not args.no_browser:
            webui.open_browser()
    elif args.web_ui and args.no_ui:
        log.warning("--web-ui ignored: the web UI is disabled (--no-ui)")

    bridge.start(failed, stop_event)
    art_worker.start()
    worker = threading.Thread(
        target=run_worker,
        args=(
            meta_path, bridge, artwork, config, idle_config, tunnel, jobs,
            stop_event, state, progress, mpris, debouncer, art_worker,
        ),
        daemon=True,
    )
    worker.start()

    observer = Observer()
    observer.schedule(MetaFileHandler(meta_path.name, debouncer), str(meta_path.parent), recursive=False)
    observer.start()
    log.info("watching %s", meta_path)
    jobs.put("update")

    def shutdown(signum, frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    def check_uxplay_alive() -> None:
        if uxplay_dead.is_set() and proc is not None and proc.poll() is not None:
            log.error("uxplay terminated unexpectedly; recent output:\n%s", "\n".join(tail) or "(none)")
            crashed.set()
            stop_event.set()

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
        """Mirror the tail of the ring to stderr once the terminal is restored."""
        if ring is None:
            return
        lines = ring.snapshot()[-count:]
        for line in lines:
            try:
                print(line.formatted, file=sys.stderr)
            except (BrokenPipeError, ValueError):
                return

    ui_error: list[BaseException] = []
    try:
        if tui_planned:
            try:
                from . import tui

                ctx = tui.UiContext(
                    state=state,
                    ring=ring,
                    bridge=bridge,
                    tunnel=tunnel,
                    artwork=artwork,
                    webui=webui,
                    mpris=mpris,
                    uxplay=(proc, uxplay_dead) if proc is not None else None,
                    config_path=config_path,
                    cover_path=image_path,
                    config=config,
                    idle_config=idle_config,
                    on_idle_change=lambda: jobs.put("idle-refresh"),
                    on_buttons_change=lambda: jobs.put("buttons-refresh"),
                    stop_event=stop_event,
                    activate_discord=activate_discord,
                    on_tick=check_uxplay_alive,
                    dry_run=args.dry_run,
                    verbose=args.verbose,
                )
                app = tui.AirPlayPresenceApp(ctx)
                app.run()
                if app.fatal_error is not None:
                    # an event handler/timer blew up: Textual exited the app
                    raise app.fatal_error
            except Exception as exc:  # boot failure or mid-run crash
                ui_error.append(exc)
        if tui_planned and ui_error:
            # Terminal UI never came up (or died): keep the process alive with
            # the plain supervision loop, exactly like --no-tui.
            fallback_logging()
            log.error("terminal UI failed: %s", ui_error[-1], exc_info=ui_error[-1])
        if not tui_planned or ui_error:
            if gate_discord and not bridge.activated:
                log.warning(
                    "no terminal UI available to approve the tunnel wait; "
                    "starting Discord presence without it"
                )
                activate_discord("no approval UI")
            while not stop_event.is_set():
                time.sleep(0.5)
                check_uxplay_alive()
        elif failed.is_set() or crashed.is_set():
            # The TUI exited because something went wrong: leave the
            # diagnosis on the terminal it just restored.
            fallback_logging()
            dump_recent_log()
    finally:
        debouncer.cancel()
        observer.stop()
        observer.join(timeout=5)
        stop_event.set()
        worker.join(timeout=5)
        art_worker.join(timeout=5)
        # public route first, origin second: tearing down the tunnel before
        # the art server avoids serving 502s through a still-live endpoint
        tunnel.shutdown()
        if art_server is not None:
            art_server.shutdown()
            art_server.server_close()
        webui.stop()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    return 1 if (failed.is_set() or crashed.is_set() or ui_error) else 0


if __name__ == "__main__":
    raise SystemExit(main())
