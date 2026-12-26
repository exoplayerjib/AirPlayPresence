from __future__ import annotations

import argparse
import math
import os
import sys

from .constants import AUDIO_DELAY_MAX_MS
from .ipc.protocol import DEFAULT_CONTROL_SOCKET


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in ("attach", "wait"):
        sub = raw[0]
        if sub == "attach":
            parser = argparse.ArgumentParser(
                prog="python -m airplay_presence attach",
                description="Attach the terminal UI to a running AirPlayPresence daemon.",
            )
            parser.add_argument(
                "--socket",
                default=DEFAULT_CONTROL_SOCKET,
                metavar="PATH",
                help=f"path to daemon control Unix socket (default: {DEFAULT_CONTROL_SOCKET})",
            )
            parser.add_argument(
                "--wait",
                type=float,
                default=0.0,
                metavar="SECONDS",
                help="wait up to SECONDS for the daemon control socket to become ready",
            )
            args = parser.parse_args(raw[1:])
            args.command = "attach"
            return args
        parser = argparse.ArgumentParser(
            prog="python -m airplay_presence wait",
            description="Wait for a running AirPlayPresence daemon control socket to become ready.",
        )
        parser.add_argument(
            "--socket",
            default=DEFAULT_CONTROL_SOCKET,
            metavar="PATH",
            help=f"path to daemon control Unix socket (default: {DEFAULT_CONTROL_SOCKET})",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=15.0,
            metavar="SECONDS",
            help="seconds to wait for the daemon to respond (default: 15)",
        )
        args = parser.parse_args(raw[1:])
        args.command = "wait"
        return args

    parser = argparse.ArgumentParser(
        description="Run the embedded AirPlay receiver and mirror Now-Playing metadata to Discord Rich Presence, with MPRIS, TUI, and a local web UI."
    )
    parser.add_argument(
        "--client-id",
        default=os.environ.get("DISCORD_CLIENT_ID"),
        help="Discord application ID (defaults to $DISCORD_CLIENT_ID)",
    )
    parser.add_argument("--meta-file", default="/tmp/uxplay/meta.txt")
    parser.add_argument("--image-file", default="/tmp/uxplay/image.jpeg")
    parser.add_argument("--no-tunnel", action="store_true", help="disable the Cloudflare tunnel that serves local cover art to Discord (search sources still apply)")
    parser.add_argument("--tunnel-port", type=int, default=8081, help="localhost port for the art-only server the Cloudflare tunnel exposes (default 8081)")
    parser.add_argument("--itunes-art", action="store_true", help="look up cover art on iTunes when no local cover is available")
    parser.add_argument(
        "--deezer-art",
        action="store_true",
        help="also look up cover art on Deezer (keyless, no account) when the local file/iTunes have no art",
    )
    parser.add_argument("--port", type=int, default=None, help="AirPlay TCP port for uxplay (default: uxplay's legacy port set)")
    parser.add_argument("--name", default="AirPlayPresence", help="AirPlay server name shown on clients (default: AirPlayPresence)")
    parser.add_argument(
        "--audio-sync",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="sync AirPlay audio playback to client timestamps so audio matches iOS lyrics/video (default: on; --no-audio-sync disables for lower pause/skip latency)",
    )
    parser.add_argument(
        "--audio-delay",
        type=float,
        default=None,
        metavar="MS",
        help="fine-tune audio sync delay in milliseconds (-1000 to 1000; positive delays audio, negative advances it)",
    )
    parser.add_argument("--ui-port", type=int, default=8080, help="port for the local web UI (default 8080)")
    parser.add_argument("--no-ui", action="store_true", help="disable the local web UI entirely (no on-demand start either)")
    parser.add_argument(
        "--web-ui",
        action="store_true",
        help="start the local web UI at launch (default: it stays off until launched from the TUI or the button is used)",
    )
    parser.add_argument("--no-mpris", action="store_true", help="do not expose an MPRIS media player on D-Bus")
    parser.add_argument("--no-browser", action="store_true", help="do not open the web UI in a browser when it is started")
    parser.add_argument(
        "--allow-no-tunnel",
        action="store_true",
        help="publish Discord presence immediately even if the cover-art tunnel is not ready yet (skips the startup approval prompt)",
    )
    parser.add_argument("--config", default=None, help="path for the presence-lines config (default ~/.config/airplay-presence/config.json)")
    parser.add_argument(
        "--idle-config",
        default=None,
        help="path for the custom presence file shown when idle/paused/pre-tunnel (default: idle-presence.conf next to config.json)",
    )
    parser.add_argument("--no-uxplay", action="store_true", help="do not spawn uxplay; watch files written by an externally started uxplay")
    parser.add_argument("--debounce", type=float, default=1.5, help="seconds to wait after the last metadata file event; rapid track changes within this window collapse into one update")
    parser.add_argument("--min-interval", type=float, default=5.0, help="minimum seconds between Discord updates; the presence is also re-sent at this cadence even when unchanged")
    parser.add_argument("--dry-run", action="store_true", help="log payloads instead of talking to Discord")
    parser.add_argument("--no-tui", action="store_true", help="plain log output instead of the terminal UI (automatic when stdout is not a terminal)")
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="run headless in background mode with an in-memory log ring and Unix control socket for attach/detach",
    )
    parser.add_argument(
        "--control-socket",
        default=DEFAULT_CONTROL_SOCKET,
        metavar="PATH",
        help=f"Unix socket path for --daemon control RPC (default: {DEFAULT_CONTROL_SOCKET})",
    )
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--log",
        nargs="?",
        const=".run/airplay-presence.log",
        default=None,
        metavar="FILE",
        help="also write the full DEBUG-level log (exceptions, every Discord payload, timers, all uxplay output) to this file (default when the flag is bare: .run/airplay-presence.log)",
    )
    args = parser.parse_args(raw)
    args.command = "run"
    if args.audio_delay is not None:
        if not math.isfinite(args.audio_delay) or abs(args.audio_delay) > AUDIO_DELAY_MAX_MS:
            parser.error("--audio-delay must be between -1000 and 1000 milliseconds")
        if not args.audio_sync:
            parser.error("--audio-delay requires audio sync (cannot be combined with --no-audio-sync)")
        args.audio_delay = float(args.audio_delay)
    else:
        args.audio_delay = 0.0
    if not args.client_id and not args.dry_run:
        parser.error("--client-id (or DISCORD_CLIENT_ID) is required")
    if args.tunnel_port == args.ui_port and not args.no_tunnel and not args.no_ui:
        parser.error(
            "--tunnel-port must differ from --ui-port: the tunnel would expose the web UI (/config writes) to the internet"
        )
    return args
