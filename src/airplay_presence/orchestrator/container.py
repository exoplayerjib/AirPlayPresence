from __future__ import annotations

import logging
import threading
from pathlib import Path

from ..airplay import AirPlayComponent, FileReplayBackend, NativeAirPlayBackend
from ..artwork import ArtWorker, ArtworkService, DeezerArtSource, InMemoryLocalArtSource
from ..config import IdlePresenceConfig, PresenceConfig
from ..config.presence_config import resolve_default_config_path
from ..constants import IDLE_CONFIG_FILENAME, TUNNEL_GATE_REASON
from ..core.bus import EventBus
from ..core.events import ArtworkResolved, ConfigUpdated, DiscordActivated
from ..mpris import MPRIS_AVAILABLE, MprisService
from ..playback import ProgressTracker, SessionStore
from ..presence import PresenceService
from ..tunnel import ArtOriginServer, TunnelService
from ..ui.webui import WebUIManager
from .coordinator import CoordinatorRunner, PresenceCoordinator

log = logging.getLogger("airplay-presence")


class AppContainer:
    """Dependency-injection container owning component wiring and lifecycle order."""

    def __init__(
        self,
        *,
        args,
        bus: EventBus,
        progress: ProgressTracker,
        state: SessionStore,
        config_path: Path,
        image_path: Path,
        meta_path: Path,
        config: PresenceConfig,
        idle_config: IdlePresenceConfig,
        bridge: PresenceService,
        tunnel: TunnelService,
        art_origin: ArtOriginServer | None,
        local_art: InMemoryLocalArtSource,
        artwork: ArtworkService,
        art_worker: ArtWorker,
        webui: WebUIManager,
        mpris: MprisService | None,
        airplay: AirPlayComponent,
        coordinator: PresenceCoordinator,
        runner: CoordinatorRunner,
        stop_event: threading.Event,
        failed: threading.Event,
        crashed: threading.Event,
        gate_discord: bool,
    ) -> None:
        self.args = args
        self.bus = bus
        self.progress = progress
        self.state = state
        self.config_path = config_path
        self.image_path = image_path
        self.meta_path = meta_path
        self.config = config
        self.idle_config = idle_config
        self.bridge = bridge
        self.tunnel = tunnel
        self.art_origin = art_origin
        self.local_art = local_art
        self.artwork = artwork
        self.art_worker = art_worker
        self.webui = webui
        self.mpris = mpris
        self.airplay = airplay
        self.coordinator = coordinator
        self.runner = runner
        self.stop_event = stop_event
        self.failed = failed
        self.crashed = crashed
        self.gate_discord = gate_discord

    def activate_discord(self, reason: str) -> bool:
        newly = self.bridge.activate(reason)
        if newly:
            self.bus.publish(DiscordActivated(reason=reason))
        return newly

    @classmethod
    def from_args(cls, args, *, tui_planned: bool) -> AppContainer:
        meta_path = Path(args.meta_file)
        image_path = Path(args.image_file)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        config_path = resolve_default_config_path(args.config)

        bus = EventBus()
        progress = ProgressTracker()
        state = SessionStore(progress)
        config = PresenceConfig(config_path)
        idle_config_path = (
            Path(args.idle_config).expanduser()
            if args.idle_config
            else config_path.parent / IDLE_CONFIG_FILENAME
        )
        idle_config = IdlePresenceConfig(idle_config_path)

        stop_event = threading.Event()
        failed = threading.Event()
        crashed = threading.Event()

        tunnel_enabled = not args.no_tunnel
        gate_discord = (
            tunnel_enabled and tui_planned and not args.dry_run and not args.allow_no_tunnel
        )
        bridge = PresenceService(
            args.client_id or "",
            args.min_interval,
            args.dry_run,
            require_activation=gate_discord,
        )
        if idle_config.get().get("enabled"):
            bridge.allow_ipc("custom presence enabled")

        tunnel = TunnelService(
            args.tunnel_port,
            enabled=tunnel_enabled,
            bus=bus,
        )
        local_art = InMemoryLocalArtSource(
            tunnel,
            image_path=image_path if args.no_uxplay else None,
        )
        art_origin = (
            ArtOriginServer(args.tunnel_port, local_art, idle_config)
            if tunnel_enabled
            else None
        )
        artwork = ArtworkService(
            local_art,
            itunes=args.itunes_art,
            deezer=DeezerArtSource() if args.deezer_art else None,
        )
        art_worker = ArtWorker(
            artwork,
            lambda key, url: bus.publish(ArtworkResolved(key=key, url=url)),
            stop_event,
        )

        webui = WebUIManager(
            args.ui_port,
            state,
            image_path,
            config,
            lambda: bus.publish(ConfigUpdated(kind="presence")),
            enabled=not args.no_ui,
            no_browser=args.no_browser,
            idle_config=idle_config,
            on_idle_change=lambda: bus.publish(ConfigUpdated(kind="idle")),
            on_buttons_change=lambda: bus.publish(ConfigUpdated(kind="buttons")),
            tunnel=tunnel,
            local_art=local_art,
        )

        mpris = None
        if not args.no_mpris:
            if not MPRIS_AVAILABLE:
                log.warning("MPRIS disabled (dbus-next is not installed)")
            else:
                mpris = MprisService(webui.url_if_running, image_path, progress)

        if args.no_uxplay:
            backend = FileReplayBackend(meta_path, image_path)
        else:
            backend = NativeAirPlayBackend(
                name=args.name,
                port=args.port,
                audio_sync=bool(getattr(args, "audio_sync", True)),
                audio_delay_ms=float(getattr(args, "audio_delay", 0.0)),
            )
        airplay = AirPlayComponent(backend, bus)

        coordinator = PresenceCoordinator(
            bridge=bridge,
            artwork=artwork,
            local_art=local_art,
            config=config,
            idle_config=idle_config,
            tunnel=tunnel,
            state=state,
            progress=progress,
            mpris=mpris,
            art_worker=art_worker,
            debounce_delay=args.debounce,
        )
        runner = CoordinatorRunner(coordinator, bus, stop_event)

        container = cls(
            args=args,
            bus=bus,
            progress=progress,
            state=state,
            config_path=config_path,
            image_path=image_path,
            meta_path=meta_path,
            config=config,
            idle_config=idle_config,
            bridge=bridge,
            tunnel=tunnel,
            art_origin=art_origin,
            local_art=local_art,
            artwork=artwork,
            art_worker=art_worker,
            webui=webui,
            mpris=mpris,
            airplay=airplay,
            coordinator=coordinator,
            runner=runner,
            stop_event=stop_event,
            failed=failed,
            crashed=crashed,
            gate_discord=gate_discord,
        )
        tunnel.set_on_ready(lambda: container.activate_discord(TUNNEL_GATE_REASON))
        return container

    def start(self) -> bool:
        if self.art_origin is not None:
            if self.art_origin.start():
                self.tunnel.start()
            else:
                self.tunnel.mark_unavailable("art server failed")

        if self.mpris is not None:
            self.mpris.start()

        try:
            self.airplay.start()
            if self.airplay.mode == "native":
                if getattr(self.args, "audio_sync", True):
                    log.info(
                        "embedded AirPlay receiver running (port %s, audio sync enabled, delay %+g ms)",
                        self.airplay.port,
                        float(getattr(self.args, "audio_delay", 0.0)),
                    )
                else:
                    log.info("embedded AirPlay receiver running (port %s)", self.airplay.port)
            else:
                log.info("watching metadata files (%s)", self.meta_path)
        except Exception as exc:
            log.error("failed to start AirPlay receiver: %s", exc)
            self.shutdown()
            return False

        if self.args.web_ui and not self.args.no_ui:
            if self.webui.start() and not self.args.no_browser:
                self.webui.open_browser()
        elif self.args.web_ui and self.args.no_ui:
            log.warning("--web-ui ignored: the web UI is disabled (--no-ui)")

        self.bridge.start(self.failed, self.stop_event)
        self.art_worker.start()
        self.runner.start()
        return True

    def check_airplay_alive(self) -> None:
        if self.airplay.mode == "native" and not self.airplay.is_running:
            log.error("embedded AirPlay receiver stopped unexpectedly")
            self.crashed.set()
            self.stop_event.set()

    def shutdown(self) -> None:
        self.stop_event.set()
        self.runner.join(timeout=5)
        self.art_worker.join(timeout=5)
        # Public route first, origin second to avoid serving 502s during teardown
        self.tunnel.shutdown()
        if self.art_origin is not None:
            self.art_origin.shutdown()
            self.art_origin.server_close()
        self.webui.stop()
        self.airplay.stop()
