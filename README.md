# AirPlayPresence

**A real Apple Music experience on Linux, with Discord Rich Presence.**

AirPlayPresence turns any Linux machine into an AirPlay audio receiver and pipes everything your iPhone, iPad, or Mac is playing straight into Discord — cover art, song, artist, album, and a live elapsed/remaining countdown — plus a local "Now Playing" web page and desktop media integration (MPRIS).

No more "Listening to Spotify" envy. Stream Apple Music to Linux, and Discord finally knows what you're hearing.

## Features

- **Embedded single-process AirPlay server** — compiles UxPlay's `libairplay` and audio-only GStreamer renderer as an in-process C++ extension (`airplay_presence._airplay`, via the `third_party/uxplay` git submodule); no external `uxplay` binary or temp files needed. Just pick it from the AirPlay menu on your device.
- **Discord Rich Presence** — "Listening to Apple Music" with cover art and a live elapsed / remaining timer.
- **Editable presence lines** — choose what goes on each of the four Discord lines (title / artist / album / album artist / genre / fixed text) and what the member-list badge shows, right from the web UI. Saved across restarts.
- **Custom presence when idle** — your own activity (four text lines, image, activity type, optional timer) shown while nothing is playing, while playback is paused, and while a track waits for the cover-art tunnel. Edit it in `~/.config/airplay-presence/idle-presence.conf`, the TUI (`I`) or the web UI; it is off until you enable it.
- **Custom Discord buttons** — up to two Rich Presence buttons with their own label and link, shown on the live music presence, the custom idle presence, or both. Labels and URLs can embed `{title}`/`{artist}`/`{album}`/`{album_artist}`/`{genre}`; edit them in the TUI (`B`) or the web UI, saved in `config.json`.
- **Cover art pipeline** — your local cover file is served to Discord through a Cloudflare quick tunnel by default, so Discord fetches the actual artwork from your stream without exposing your IP or uploading it to an image host. Only the art endpoint is public; the web UI and its config stay localhost-only. Optional iTunes and Deezer lookups cover tracks with no usable local file.
- **MPRIS media player** — shows up in GNOME/KDE media controls and `playerctl` with title, artist, album, art, and position.
- **Honest pause handling** — pausing or ending the stream clears the presence; resuming restores it automatically.
- **Local web page on demand** — cover art, track info, progress bar and the presence-line settings at `http://127.0.0.1:8080`. Nothing is bound or opened until you ask for it (TUI button, `--web-ui`, or systemd with `--web-ui`).
- **Terminal UI** — a responsive Textual dashboard with a cava-style audio visualizer, now-playing progress, live service pills, and a real log window you can scroll, filter, search and copy from. `--no-tui` restores the plain log.
- **Tunnel-gated start** — Discord presence is not published until the cover-art tunnel is actually reachable, so the first presence always carries a working cover. Start without it any time with `A` in the TUI (or `--allow-no-tunnel`).

## Requirements

- Linux (Avahi/mDNS enabled — standard on most desktops)
- Python **3.10+**
- Build toolchain (`cmake`, C++17 compiler, `pkg-config`) and dev headers for OpenSSL, `libplist`, Avahi `dns_sd`, and GStreamer + plugins (`base`, `good`, `bad`, `libav`)
- [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) for tunnel-served cover art (no Cloudflare account or domain needed)
- The **Discord desktop app** running on the same machine

## Install & Run (Container — Linux)

AirPlayPresence runs in a Podman or Docker container managed by the `airplaypresence` launcher — no host build tools, GStreamer plugins, Python dependencies, or `cloudflared` required:

```bash
git clone https://github.com/exoplayerjib/AirPlayPresence.git
cd AirPlayPresence
./airplaypresence start YOUR_APPLICATION_ID
```

(Optional) Symlink it onto your `PATH` so you can run `airplaypresence` from any directory:

```bash
ln -s "$PWD/airplaypresence" ~/.local/bin/airplaypresence
```

`airplaypresence` auto-detects `podman` or `docker` (override with `--runtime podman|docker`), initializes the UxPlay git submodule if needed, builds `airplay-presence:local` on first run, automatically rebuilds whenever image inputs (`Dockerfile`, `pyproject.toml`, `CMakeLists.txt`, `src/`, `native/`, `third_party/uxplay/`, or build flags) change (pass `--no-build` to skip), stores your Discord Application ID in `.client-id` (mode 600), and handles host setup automatically:

- **Networking & mDNS**: uses `--network=host` and mounts `/run/avahi-daemon/socket` + `/run/dbus/system_bus_socket` when host Avahi is running; if Avahi isn't detected on the host, it automatically builds with UxPlay's built-in `mdnsd` (`--use-avahi` / `--use-mdnsd` to override).
- **Host firewall**: on first run, checks whether `ufw` or `firewalld` is active and prompts (using `sudo` only if needed and approved) to open the AirPlay ports (`--skip-firewall` to bypass, `--check-firewall` to re-run).
- **Audio, Discord IPC & MPRIS**: mounts `$XDG_RUNTIME_DIR` (PulseAudio or `pipewire-pulse`, native/Flatpak/Snap Discord IPC, and session D-Bus; falls back to `/dev/snd` for ALSA).
- **Persistence**: mounts `~/.config/airplay-presence` (`config.json` / `idle-presence.conf`) and `.run/` (DEBUG log).
- **Web UI**: `--no-browser` is passed automatically inside the container; press `W` in the TUI (or pass `-- --web-ui`) and open `http://127.0.0.1:8080` in your host browser.

### Daily workflow

`airplaypresence start` runs the receiver as a background daemon and immediately attaches the terminal UI. Inside the TUI:

- Press **`D`** (or click **`D  Detach`**) to return to your shell while AirPlayPresence keeps running in the background. `Ctrl+C`, `Ctrl+Q`, and closing the terminal window also detach safely.
- Press **`Q`** (or click **`Q  Quit`**) to stop the daemon cleanly.

```bash
airplaypresence start                         # start daemon in background and open TUI
airplaypresence start -d -- --web-ui          # start silently in background (no TUI)
airplaypresence attach                        # re-attach TUI to the running daemon
airplaypresence status                        # check whether the daemon is running
airplaypresence logs -f                       # follow daemon logs
airplaypresence stop                          # stop the running daemon cleanly
airplaypresence build                         # build/rebuild the container image only
airplaypresence start --build -- --itunes-art # force rebuild and pass extra app flags
airplaypresence start -- --dry-run            # test without Discord
```

The image bundles its own FFmpeg decoders and GStreamer plugins, which security scanners do not list and a normal rebuild takes from the cache. Run `airplaypresence build --no-cache` now and then to pick up Debian's security fixes for them.

For Compose-managed background runs, see [compose.yaml](compose.yaml), which also covers Podman:

```bash
mkdir -p .run "${XDG_CONFIG_HOME:-$HOME/.config}/airplay-presence"
env UID="$(id -u)" GID="$(id -g)" DISCORD_CLIENT_ID=YOUR_APP_ID docker compose up -d --build
```

The first line matters: Docker creates missing mount folders owned by root, and the container could then not write to them. Containers started with Compose also run `--daemon` so `./airplaypresence attach` works against them.

### Firewall (important!)

AirPlay needs several ports open, plus mDNS discovery — if the server doesn't show up on your phone, this is almost always the reason.

| Purpose | Protocol | Ports |
|---|---|---|
| mDNS / service discovery | UDP | 5353 |
| AirPlay defaults (bare `-p`) | TCP | 7100, 7000, 7001 |
| AirPlay defaults (bare `-p`) | UDP | 6000, 6001, 7011 |

```bash
# ufw
sudo ufw allow 5353/udp
sudo ufw allow 7100,7000,7001/tcp
sudo ufw allow 6000,6001,7011/udp

# firewalld
sudo firewall-cmd --permanent \
  --add-port=5353/udp \
  --add-port=7100/tcp --add-port=7000/tcp --add-port=7001/tcp \
  --add-port=6000/udp --add-port=6001/udp --add-port=7011/udp
sudo firewall-cmd --reload
```

Using a custom port with `--port N`? Open **TCP and UDP N, N+1, N+2** instead (e.g. `--port 35000` → 35000–35002).

### Create the Discord application (one-time)

1. Open <https://discord.com/developers/applications> → **New Application**.
2. Pick a name (it appears as a fallback when the first presence line is empty).
3. Copy the **Application ID** from *General Information*.

No bot, no OAuth, no token needed.

## Using AirPlayPresence

On your phone:

1. Open **Apple Music** (or any audio app) and start playing.
2. Tap the **AirPlay** icon → select your AirPlayPresence server (default name `AirPlayPresence`, change with `--name`).

Discord updates within a couple of seconds — cover art, track, artist, album, and a live countdown. Pause or disconnect and the presence clears (or your custom idle presence appears, if you enabled it); resume and it comes back with the right timer.

The terminal UI asks one question first: Discord presence stays **on hold** until the cover-art tunnel is reachable, so the first thing your friends see is never a broken cover. If the tunnel cannot come up (no `cloudflared`, blocked network), press **A** to start without it, or launch with `--allow-no-tunnel`. With the custom presence enabled, that activity fills Discord during the wait while real tracks stay staged.

The web page is not opened automatically: press **W** in the terminal UI to start the server, or pass `-- --web-ui` if you want it at launch.

Useful without Discord too: `airplaypresence start -- --dry-run` runs everything except the Discord connection (no client ID required, no tunnel wait).

## Terminal UI

In a terminal the app opens a Textual dashboard instead of the plain log. It works from about 40×12 up to full-screen ultrawide: extra height goes to the visualizer, short wide terminals move the cards beside the player, and small ones show the player alone.

```
◆ AirPlayPresence  ● uxplay embedded  ● tunnel ready  ● discord connected  ● mpris ready  ○ web idle
╭─ ● NOW PLAYING ──────────────────────────────────────────────────────────────────────────────────╮
│                               Bohemian Rhapsody (Remastered 2011)                                │
│                                   Queen · A Night at the Opera                                   │
│                                                                                                  │
│                                        ▂▂ ██ ▅▅ ▇▇ ██ ▁▁                                         │
│                         ▃▃ ▆▆ ▂▂    ▄▄ ██ ██ ██ ██ ██ ██ ▃▃    ▅▅ ▄▄                             │
│                ▁▁ ▅▅ ▂▂ ██ ██ ██ ▆▆ ██ ██ ██ ██ ██ ██ ██ ██ ▇▇ ██ ██ ▃▃ ▄▄ ▁▁                    │
│       ▂▂ ▄▄ ▃▃ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ██ ▅▅ ▂▂ ▃▃           │
│                                                                                                  │
│  1:12  ━━━━━━━━━━━━━━━━━━━━━━━╸━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━  -2:43 / 3:55  │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯
```

- **Visualizer (V)** — a cava-style stereo spectrum of the AirPlay audio itself: bass in the middle, left and right channels to either side. It is timed to what you hear (not to what is buffered), ignores the phone's volume, adjusts its own sensitivity, and needs neither `cava` nor an audio loopback. It stops using CPU when playback pauses, and `V` turns it off.
- **Header pills** — uxplay, tunnel, Discord, MPRIS and web-UI state at a glance; on narrow terminals the healthy ones shrink to a dot first.
- **Banner** — only when something needs you: the tunnel is still starting, `cloudflared` is missing, the tunnel was lost mid-session, or Discord presence is on hold. The hold state has a **Start Discord** button (hotkey `A`).
- **Detail cards (S)** — the exact Discord payload (all four presence lines, cover URL, timer, last send) and session internals (uxplay pid, tunnel URL, MPRIS, web UI, member-list line, cover file, paths). They hide by themselves when there is no room; `S` shows or hides them.
- **Logs (L)** — a real log pane: `↑/↓/PgUp/PgDn` and the mouse wheel scroll, `g`/`G` jump to top/follow the tail, clicking or dragging selects text, `Y` copies the visible log, `y` copies the selection, and the level button cycles `All → Info+ → Warn+ → Errors`. `/` filters by text, `F` toggles split/fullscreen, `Clear` empties the view (the `--log` file is untouched). An unread count appears on the Logs button while trouble lines pile up.
- **Art cache (C)** — a hidden submenu with the local cover file diagnostics, the tunnel state/URL (copyable) and every cached track, its source, age, TTL and whether the entry is still valid.
- **Custom presence (I)** — edit the idle/paused/pre-tunnel activity: enable it, pick the activity type, fill the four lines, set an image (URL, Discord asset key, or local file), choose the member-list line and the optional elapsed timer. `Ctrl+S` saves, `Reload` re-reads the file from disk, and the same settings are in the web UI.
- **Custom buttons (B)** — enable up to two Discord buttons, choose whether they show on the music presence and/or the custom idle presence, and give each a label (1–32 characters) and an `http(s)` link. The form previews the resolved label/link against the current track; `Ctrl+S` saves.
- **Web UI (W / X)** — starts the local page and opens it in your browser; `X` stops the server again.
- **Keys (?)** — every hotkey on one screen; the footer lists only what fits.
- **D** detaches the TUI and leaves the daemon running in the background (`airplaypresence attach` brings it back). **Q** quits and stops the daemon cleanly. Everything in the footer and toolbars is mouse-clickable.

Use `--no-tui` for the classic streaming log (piping output, systemd journaling fell back automatically when stdout is not a terminal).

## Configuration

### Web UI

The page at `http://127.0.0.1:8080` (press **W** in the terminal UI, or launch with `--web-ui`) has a **"Discord presence lines"** panel:

- **First line / Second line / Third line / Fourth line** — what goes on each Discord presence line: Title, Artist, Album, Album artist, Genre, a fixed "Apple Music" text, your own custom text, or nothing.
- **Member list shows** — which line Discord uses next to your username.
- **Rotate member-list line** — cycle that line through the presets while you listen: drag the lines into the rotation order, untick any line to leave it out, pick the interval, and a green "showing" badge marks the line Discord is displaying right now. Turn the rotation off to pin the line with the selector above.

Changes apply live and are saved to `~/.config/airplay-presence/config.json`.

The page only answers requests addressed to `127.0.0.1`, `localhost` or `[::1]` (any port, so `ssh -L` works), and only saves requests from the page itself. Scripts can still `POST` to it, but must send `Content-Type: application/json`.

### Custom buttons

The web UI's **"Custom buttons"** panel (same settings as **B** in the terminal UI) adds up to two Rich Presence buttons to `config.json`:

- `buttons_enabled` — master switch; nothing is sent while it is off.
- `buttons_on_music` / `buttons_on_idle` — show the buttons on the active music presence, on the custom idle/paused presence, or both.
- `buttons` — two `{enabled, label, url}` slots. Discord accepts at most two buttons, a label of 1–32 characters and an `http(s)` link.
- Labels and URLs may embed `{title}`, `{artist}`, `{album}`, `{album_artist}` and `{genre}`; values are URL-encoded inside links. Buttons that need a track stay hidden on the idle presence (there is no track to fill in), while static buttons still show.

### Custom presence (idle / paused / pre-tunnel)

`~/.config/airplay-presence/idle-presence.conf` is a commented `key = value` file, created on first run and reloaded whenever you save it. The same settings are behind **I** in the terminal UI and in the web UI's *Custom presence* panel.

- `enabled` — show this activity instead of clearing Discord while stopped, paused, or waiting for the tunnel. Off by default. While it is on, Discord connects at startup even before the cover-art tunnel is ready (real tracks still wait for the tunnel or **A**).
- `activity_type` — `listening`, `playing`, `watching` or `competing`.
- `name` / `details` / `state` / `large_text` — the four lines (2–128 characters each; blank lines are omitted).
- `image` — a public `https://` URL, a Discord Developer Portal asset key (both work immediately), or a local png/jpg/gif/webp path. Discord takes at most 256 characters for a URL or asset key; a longer one is refused, not shortened. Local files ride the cover-art tunnel's `/idle-art` route and appear once the tunnel is ready.
- `status_display` — `name`, `details` or `state`: which line the member list shows.
- `show_timer` — keep an elapsed timer running while the custom presence is shown.

Use `--idle-config PATH` to keep the file somewhere else.

### Command-line options

| Flag | Default | Description |
|---|---|---|
| `--client-id` / `$DISCORD_CLIENT_ID` | — | Discord application ID |
| `--port N` | legacy port set | AirPlay TCP port (uses N, N+1, N+2) |
| `--name NAME` | `AirPlayPresence` | AirPlay server name shown on devices |
| `--audio-sync` / `--no-audio-sync` | on | Sync AirPlay audio playback to client timestamps so PC audio matches iOS lyrics/video (adds ~2s latency on pause/skip; pass `--no-audio-sync` to disable) |
| `--audio-delay MS` | `0` | Fine-tune audio sync delay in milliseconds (`-1000` to `1000`; positive delays audio, negative advances it) |
| `--ui-port N` | 8080 | Local web UI port |
| `--web-ui` | off | Start the local web UI at launch (it stays off until the TUI's W button otherwise) |
| `--no-ui` / `--no-browser` | — | Disable the web UI entirely / never open a browser tab |
| `--no-mpris` | — | Disable the D-Bus media player |
| `--no-tunnel` | — | Disable the Cloudflare tunnel; only optional search sources supply art |
| `--allow-no-tunnel` | off | Publish Discord presence immediately instead of waiting for the tunnel (skips the startup approval prompt) |
| `--tunnel-port N` | 8081 | Localhost port for the art-only server exposed through the tunnel |
| `--itunes-art` | — | Look up cover art on iTunes when no local cover is available |
| `--deezer-art` | — | Also look up cover art on Deezer (keyless, no account) when the local file/iTunes have no art |
| `--meta-file` / `--image-file` | `/tmp/uxplay/…` | uxplay output file paths |
| `--config PATH` | `~/.config/airplay-presence/config.json` | Presence-lines config |
| `--idle-config PATH` | `idle-presence.conf` next to the config | Custom presence file shown when idle/paused/pre-tunnel |
| `--min-interval S` | 5 | Minimum seconds between Discord updates; the presence is also re-sent at this cadence even when unchanged |
| `--debounce S` | 1.5 | Metadata file event debounce; rapid track changes within this window collapse into one update |
| `--dry-run` | — | Log payloads instead of talking to Discord |
| `--verbose` | — | Debug logging (includes all uxplay output) |
| `--no-tui` | TUI on | Plain log output instead of the terminal UI (automatic when stdout is not a terminal) |
| `--log [FILE]` | `.run/airplay-presence.log` | Also write the full DEBUG-level log to a file: every Discord payload with timers, track updates, cover-art pipeline internals, all uxplay output, and uncaught exceptions (default when the flag is bare) |
| `--daemon` | off | Run headless in background mode with an in-memory log ring and Unix control socket for `attach`/`detach` |
| `--control-socket PATH` | `/tmp/airplay-presence-control.sock` | Unix socket path for `--daemon` control RPC |
| `--no-uxplay` | — | Attach to an already-running uxplay instead of spawning one |

## Run at login (systemd user service)

Create `~/.config/systemd/user/airplaypresence.service`:

```ini
[Unit]
Description=AirPlayPresence (AirPlay to Discord Rich Presence)
After=graphical-session.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=%h/AirPlayPresence/airplaypresence start -d -- --web-ui
ExecStop=%h/AirPlayPresence/airplaypresence stop

[Install]
WantedBy=default.target
```

(Adjust the paths if you cloned elsewhere. Drop `-- --web-ui` if you do not want the local web UI running at boot. You can still attach with `airplaypresence attach` at any time.)

```bash
systemctl --user daemon-reload
systemctl --user enable --now airplaypresence.service
airplaypresence logs -f
```

## Troubleshooting

- **Server doesn't appear on the phone** — check the firewall section above; verify mDNS is running (`systemctl status avahi-daemon`).
- **Connects but no sound** — on PipeWire, check that `pipewire-pulse` is running (`ls $XDG_RUNTIME_DIR/pulse/native`): the app reaches PipeWire through that PulseAudio socket, not directly. Outside the container, also install the GStreamer plugins: `gstreamer1.0-libav`, plus `gstreamer1.0-pulseaudio` (PipeWire/PulseAudio) or `gstreamer1.0-alsa`.
- **Audio is ahead of Apple Music lyrics on the phone** — timestamp-based playback (`sync=true` in GStreamer, matching UxPlay's `-async`) is enabled by default so PC audio stays aligned with iOS lyrics. Use `--audio-delay MS` (`-1000` to `1000`; positive delays audio, negative advances it) to fine-tune for your DAC or Bluetooth speaker. If you prefer immediate pause/skip response instead of the ~2s AirPlay buffer delay, pass `--no-audio-sync`.
- **No countdown timer in Discord** — progress data only exists for **audio-only (ALAC)** streaming, which is how Apple Music streams by default. Screen-mirroring (AAC) provides none — the presence still shows track info, just without times.
- **Cover art missing** — by default the app starts `cloudflared` and serves the local `-ca` file through a random `https://….trycloudflare.com/art` URL. Discord connects only to Cloudflare, so your IP is not exposed; no image-host upload occurs. The tunnel exposes **only** `GET /art` on a separate localhost server (default port 8081), never the web UI or `/config`. Install `cloudflared` if the log says it is missing, or use `--no-tunnel` to rely solely on optional search sources. Placeholder/stale covers are rejected and retried at the next heartbeat; if the tunnel restarts, cached URLs are invalidated and art returns when the new tunnel is ready. `--itunes-art` and `--deezer-art` provide catalog-art fallbacks when no valid local cover exists. If Discord's first fetch fails, the URL is varied on every update so Discord re-fetches instead of pinning a broken placeholder.
- **Presence stops updating** — the Discord desktop app must be running on the same machine; sends are rate-limited to stay within Discord's limits (deferred sends are logged).
- **Presence never starts, banner says the tunnel is on hold** — that is the startup gate: the TUI waits for the cover-art tunnel to be reachable. Install `cloudflared` and let it finish, press **A** (or the banner button) to start without the tunnel, or launch with `--allow-no-tunnel`. Headless/`--no-tui` runs and `--dry-run` are never gated.
- **`cloudflared exited` in the banner** — the binary is installed but the quick tunnel could not be established (blocked egress, QUIC/UDP filtered, or an outbound proxy). Press **A** to publish without local cover art, or use `--itunes-art` / `--deezer-art` as the art source.

## Limitations

- **Playback control is disabled on purpose**: AirPlay receivers cannot command the client — your phone is the only remote. MPRIS advertises this honestly (`CanControl = false`).
- Elapsed/remaining times require audio-only (ALAC) streaming; screen-mirroring audio (AAC) provides no progress data.
- Discord Rich Presence only works with the desktop app on the same machine as the script.
