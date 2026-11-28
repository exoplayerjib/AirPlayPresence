from __future__ import annotations

import logging
import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .artwork import valid_art_bytes
from .config import (
    ROTATION_MAX_INTERVAL, ROTATION_MIN_INTERVAL, STATUS_DISPLAY_OPTIONS, SLOTS, valid_source,
    PresenceConfig,
)
from .constants import ART_SERVER_MAX_CONCURRENT
from .state import AppState


log = logging.getLogger("airplay-presence")

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Now Playing</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;background:#0f1115;color:#e8eaf0;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
.card{width:min(380px,92vw);padding:28px;border-radius:18px;background:#171a21;box-shadow:0 10px 40px rgba(0,0,0,.55);text-align:center}
img{width:100%;aspect-ratio:1;object-fit:cover;border-radius:12px;background:#20242e}
h1{font-size:1.3rem;margin:18px 0 4px;overflow-wrap:anywhere}
.artist{margin:0;color:#a3aabb;overflow-wrap:anywhere}
.album{margin:4px 0 0;color:#6b7280;font-size:.85rem;overflow-wrap:anywhere}
.paused-label{display:none;margin:14px 0 0;color:#f0b232;font-size:.85rem;font-weight:600;letter-spacing:.05em;text-transform:uppercase}
.bar{height:6px;border-radius:3px;background:#262b36;margin:22px 0 8px;overflow:hidden}
.bar>div{height:100%;width:0;border-radius:3px;background:#5865f2;transition:width 1s linear}
.times{display:flex;justify-content:space-between;font-size:.8rem;color:#a3aabb;font-variant-numeric:tabular-nums}
#idle p{margin:0;color:#a3aabb}
#idle .sub{color:#6b7280;font-size:.85rem;margin-top:6px}
.settings{width:min(380px,92vw);border-radius:12px;background:#171a21;color:#a3aabb;font-size:.85rem}
.settings summary{cursor:pointer;padding:12px 16px;color:#a3aabb;user-select:none}
.settings .row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:6px 16px}
.settings select{background:#262b36;color:#e8eaf0;border:1px solid #33384a;border-radius:6px;padding:4px 8px;font-size:.85rem}
.settings input{background:#262b36;color:#e8eaf0;border:1px solid #33384a;border-radius:6px;padding:4px 8px;font-size:.85rem;width:118px}
.rotate-box{margin:8px 16px 12px;padding:10px;border:1px solid #33384a;border-radius:8px}
.rotate-head{display:flex;align-items:center;gap:8px;color:#e8eaf0;cursor:pointer;user-select:none}
.rotate-head input{width:auto}
#rot-list{list-style:none;margin:8px 0 0;padding:0;display:flex;flex-direction:column;gap:6px}
#rot-list li{display:flex;align-items:center;gap:8px;padding:6px 8px;background:#262b36;border:1px solid #33384a;border-radius:6px;cursor:grab;user-select:none}
#rot-list li.off{opacity:.45;cursor:default}
#rot-list li.drag{opacity:.5;border-style:dashed}
#rot-list li.over{border-color:#5865f2}
#rot-list .grip{color:#6b7280;cursor:grab}
#rot-list .live{margin-left:auto;color:#23a55a;font-size:.75rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.rotate-box .row{padding:8px 0 0}
</style>
</head>
<body>
<div class="card">
  <div id="idle"><p>Nothing playing</p><p class="sub">Start an AirPlay session to this server.</p></div>
  <div id="now" style="display:none">
    <img id="art" alt="cover art" src="data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==" onerror="artFail(this)">
    <p class="paused-label" id="paused">Paused</p>
    <h1 id="title"></h1>
    <p class="artist" id="artist"></p>
    <p class="album" id="album"></p>
    <div class="bar"><div id="fill"></div></div>
    <div class="times" id="times"><span id="elapsed">0:00</span><span id="total">0:00</span></div>
  </div>
</div>
<details class="settings" id="settings">
  <summary>Discord presence lines</summary>
  <div class="row"><span>First line (Listening to &hellip;)</span><select id="sel-name"></select></div>
  <div class="row"><span>Second line</span><select id="sel-details"></select></div>
  <div class="row"><span>Third line</span><select id="sel-state"></select></div>
  <div class="row"><span>Fourth line (image text)</span><select id="sel-large_text"></select></div>
  <div class="row"><span>Member list shows</span><select id="sel-status_display"></select></div>
  <div class="rotate-box">
    <label class="rotate-head"><input type="checkbox" id="rot-enable"> Rotate member-list line</label>
    <ul id="rot-list"></ul>
    <div class="row"><span>Every</span>
      <select id="rot-interval">
        <option value="15">15 s</option>
        <option value="30">30 s</option>
        <option value="60">1 min</option>
        <option value="120">2 min</option>
        <option value="300">5 min</option>
      </select>
    </div>
  </div>
</details>
<script>
const el = id => document.getElementById(id);
const fmt = t => { t = Math.max(0, Math.floor(t)); return Math.floor(t/60) + ":" + String(t%60).padStart(2,"0"); };
const FIELDS = [["title","Title"],["artist","Artist"],["album","Album"],["album artist","Album artist"],["genre","Genre"],["apple music","Apple Music (fixed)"],["custom","Custom text…"],["none","(nothing)"]];
const SLOTS = [["name","sel-name"],["details","sel-details"],["state","sel-state"],["large_text","sel-large_text"]];
const DISPLAYS = [["name","First line (Apple Music)"],["details","Second line"],["state","Third line"]];
let cfg = null;
async function postConfig(next, fallback) {
  try {
    const r = await fetch("/config", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(next) });
    if (!r.ok) throw new Error("status " + r.status);
    cfg = await r.json();
    return true;
  } catch (e) { return false; }
}
const CUSTOM = "custom";
const inputs = {};
for (const [slot, sel] of SLOTS) {
  const s = el(sel);
  for (const [value, label] of FIELDS) {
    const o = document.createElement("option");
    o.value = value; o.textContent = label;
    s.appendChild(o);
  }
  const inp = document.createElement("input");
  inp.type = "text"; inp.placeholder = "Custom text"; inp.style.display = "none";
  s.parentElement.appendChild(inp);
  inputs[slot] = inp;
  const revert = () => {
    const v = cfg && cfg[slot] ? cfg[slot] : "title";
    if (v.startsWith("custom:")) { s.value = CUSTOM; inp.value = v.slice(7); inp.style.display = ""; }
    else { s.value = v; inp.style.display = "none"; }
  };
  s.addEventListener("change", async () => {
    if (s.value === CUSTOM) { inp.style.display = ""; inp.focus(); return; }
    inp.style.display = "none";
    if (!await postConfig({ ...cfg, [slot]: s.value })) revert();
  });
  inp.addEventListener("change", async () => {
    const text = inp.value.trim();
    if (!text) { revert(); return; }
    if (!await postConfig({ ...cfg, [slot]: "custom:" + text })) revert();
  });
}
const selD = el("sel-status_display");
for (const [value, label] of DISPLAYS) {
  const o = document.createElement("option");
  o.value = value; o.textContent = label;
  selD.appendChild(o);
}
selD.addEventListener("change", async () => {
  if (!await postConfig({ ...cfg, status_display: selD.value })) selD.value = cfg ? cfg.status_display : "state";
});
const rotEnable = el("rot-enable");
const rotList = el("rot-list");
const rotInterval = el("rot-interval");
const rotOrder = () => [...rotList.children].filter(li => !li.classList.contains("off")).map(li => li.dataset.value);
let dragVal = null;
function renderRot() {
  const valid = DISPLAYS.map(d => d[0]);
  const saved = Array.isArray(cfg.status_rotation_order) ? cfg.status_rotation_order.filter(v => valid.includes(v)) : [];
  const enabled = [...new Set(saved)];
  const off = valid.filter(v => !enabled.includes(v));
  rotList.innerHTML = "";
  for (const value of [...enabled, ...off]) {
    const on = enabled.includes(value);
    const label = DISPLAYS.find(d => d[0] === value)[1];
    const li = document.createElement("li");
    li.dataset.value = value;
    li.draggable = on;
    if (!on) li.classList.add("off");
    const grip = document.createElement("span");
    grip.className = "grip"; grip.textContent = "⠿";
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = on; cb.style.width = "auto";
    const lbl = document.createElement("span"); lbl.textContent = label;
    const live = document.createElement("span"); live.className = "live";
    li.append(grip, cb, lbl, live);
    cb.addEventListener("change", () => {
      let order = rotOrder();
      if (cb.checked) { if (!order.includes(value)) order.push(value); }
      else order = order.filter(v => v !== value);
      saveRot({ status_rotation_order: order });
    });
    li.addEventListener("dragstart", e => {
      dragVal = value; li.classList.add("drag");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", value); } catch (err) {}
    });
    li.addEventListener("dragend", () => {
      dragVal = null; li.classList.remove("drag");
      [...rotList.children].forEach(x => x.classList.remove("over"));
    });
    li.addEventListener("dragover", e => {
      if (dragVal && dragVal !== value && on) { e.preventDefault(); li.classList.add("over"); }
    });
    li.addEventListener("dragleave", () => li.classList.remove("over"));
    li.addEventListener("drop", e => {
      e.preventDefault(); li.classList.remove("over");
      if (!dragVal || dragVal === value || !on) return;
      const order = rotOrder();
      order.splice(order.indexOf(dragVal), 1);
      order.splice(order.indexOf(value), 0, dragVal);
      saveRot({ status_rotation_order: order });
    });
    rotList.appendChild(li);
  }
}
function syncRotUi() {
  const on = !!(cfg && cfg.status_rotation);
  selD.disabled = on;
  selD.parentElement.style.opacity = on ? ".45" : "";
  rotEnable.checked = on;
  rotInterval.value = String((cfg && cfg.status_rotation_interval) || 30);
}
async function saveRot(patch) {
  await postConfig({ ...cfg, ...patch });
  syncRotUi();
  renderRot();
}
rotEnable.addEventListener("change", () => saveRot({ status_rotation: rotEnable.checked }));
rotInterval.addEventListener("change", () => saveRot({ status_rotation_interval: parseInt(rotInterval.value, 10) }));
(async () => {
  try { cfg = await (await fetch("/config")).json(); } catch (e) { return; }
  for (const [slot, sel] of SLOTS) {
    const v = cfg[slot] || "title";
    if (v.startsWith("custom:")) { el(sel).value = CUSTOM; inputs[slot].value = v.slice(7); inputs[slot].style.display = ""; }
    else el(sel).value = v;
  }
  selD.value = cfg.status_display || "state";
  syncRotUi();
  renderRot();
})();
function markLive(line) {
  [...rotList.children].forEach(li => {
    li.querySelector(".live").textContent = li.dataset.value === line ? "showing" : "";
  });
}
const BLANK = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==";
let artState = { key: "", at: 0 };
function artFail(img) { if (!img.src.startsWith("data:")) img.src = BLANK; }
async function tick() {
  try {
    const s = await (await fetch("/state")).json();
    const visible = s.playing || s.paused;
    el("idle").style.display = visible ? "none" : "block";
    el("now").style.display = visible ? "block" : "none";
    markLive(visible ? s.status_line : null);
    if (!visible) return;
    el("paused").style.display = s.paused ? "block" : "none";
    // art always comes from uxplay's -ca file via the local /art endpoint:
    // s.image (the upload url) may be dead or blocked while the copy on disk
    // is fine. s.art fingerprints that file (size+mtime_ns), so a rewrite by
    // uxplay reloads it immediately; the 5s fallback re-probes while the file
    // is absent or still the placeholder (stamp stays "" / unchanged then).
    const artKey = [s.title, s.artist, s.art || ""].join("|");
    if (artKey !== artState.key || Date.now() - artState.at > 5000) {
      artState = { key: artKey, at: Date.now() };
      el("art").src = "/art?t=" + artState.at;
    }
    el("title").textContent = s.title || "";
    el("artist").textContent = s.artist || "";
    el("album").textContent = s.album || "";
    if (s.duration) {
      el("fill").style.width = Math.min(100 * s.position / s.duration, 100) + "%";
      el("elapsed").textContent = fmt(s.position);
      el("total").textContent = fmt(s.duration);
      el("times").style.display = "flex";
    } else {
      el("fill").style.width = "0%";
      el("times").style.display = "none";
    }
  } catch (e) {}
}
setInterval(tick, 1000);
tick();
</script>
</body>
</html>
"""

class WebUIManager:
    """Lazily-started local web UI (off until the user asks for it).

    The HTTP server binds `127.0.0.1:<port>` on the first start()/launch()
    and stays up until stop() or process exit. Nothing is exposed before
    that: no port is bound, no browser opens. The tunnel never points here.
    """

    def __init__(
        self,
        port: int,
        state: AppState,
        image_path: Path,
        config: PresenceConfig,
        on_config_change,
        enabled: bool = True,
        no_browser: bool = False,
    ) -> None:
        self.port = port
        self.enabled = enabled
        # --no-browser: the server may still be started, but never a browser tab
        self.no_browser = no_browser
        self._state = state
        self._image_path = image_path
        self._config = config
        self._on_config_change = on_config_change
        self._server: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()
        self._error: str | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def last_error(self) -> str | None:
        return self._error

    def url_if_running(self) -> str | None:
        return self.url if self._server is not None else None

    @property
    def browser_allowed(self) -> bool:
        return not self.no_browser

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "running": self.running,
            "url": self.url,
            "error": self._error,
        }

    def start(self) -> bool:
        """Bind and serve. Idempotent; returns True when the UI is running."""
        if not self.enabled:
            return False
        with self._lock:
            if self._server is not None:
                return True
            errors: list[str] = []
            server = make_ui_server(
                self.port,
                self._state,
                self._image_path,
                self._config,
                self._on_config_change,
                errors=errors,
            )
            if server is None:
                self._error = errors[-1] if errors else f"cannot bind port {self.port}"
                return False
            self._server = server
            self._error = None
            return True

    def open_browser(self, wait: bool = False) -> bool:
        """Start the server if needed, then open it in the default browser.

        Returns True when the UI is being served (even if --no-browser made
        the browser step a no-op).
        """
        if not self.start():
            return False
        if self.no_browser:
            return True
        url = self.url

        def _open() -> None:
            try:
                webbrowser.open(url)
            except Exception as exc:  # pragma: no cover - browser env dependent
                log.warning("could not open a browser for %s: %s", url, exc)

        thread = threading.Thread(target=_open, name="webui-browser", daemon=True)
        thread.start()
        if wait:
            thread.join(timeout=5)
        return True

    def launch(self) -> str | None:
        """TUI entry point: start + open the browser; returns the URL served."""
        return self.url if self.open_browser() else None

    def stop(self) -> None:
        with self._lock:
            server = self._server
            self._server = None
        if server is None:
            return
        try:
            server.shutdown()
            server.server_close()
        except Exception as exc:
            log.debug("web ui shutdown: %s", exc)
        log.info("web ui stopped")

    # context-manager conveniences used by the shutdown path
    def __enter__(self) -> "WebUIManager":  # pragma: no cover - sugar
        return self

    def __exit__(self, *exc_info) -> None:  # pragma: no cover - sugar
        self.stop()


def make_ui_server(
    port: int,
    state: AppState,
    image_path: Path,
    config: PresenceConfig,
    on_config_change,
    errors: "list[str] | None" = None,
) -> ThreadingHTTPServer | None:
    def art_stamp() -> str:
        """Fingerprint of the -ca cover file (size+mtime_ns, "" while absent)
        so the page reloads /art exactly when uxplay rewrites the cover."""
        try:
            st = image_path.stat()
        except OSError:
            return ""
        return f"{st.st_size}-{st.st_mtime_ns}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            log.debug("ui: " + format, *args)

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            # self.path keeps the query string ("/art?t=..."): match on the
            # route alone or every cache-busted /art request falls to 404
            route = self.path.split("?", 1)[0]
            if route in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.encode())
            elif route == "/state":
                snap = state.snapshot()
                snap["art"] = art_stamp()
                body = json.dumps(snap).encode()
                self._send(200, "application/json", body)
            elif route == "/config":
                body = json.dumps(config.get()).encode()
                self._send(200, "application/json", body)
            elif route == "/art":
                try:
                    data = image_path.read_bytes()
                except OSError:
                    data = b""
                if not valid_art_bytes(data):
                    self.send_error(404)
                    return
                self._send(200, "image/jpeg", data)
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            if self.path != "/config":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length)) if length else {}
            except ValueError:
                self._send(400, "application/json", b'{"error": "invalid json"}')
                return
            if not isinstance(data, dict):
                self._send(400, "application/json", b'{"error": "invalid body"}')
                return
            mapping: dict[str, str] = {}
            for slot in SLOTS:
                value = data.get(slot)
                if not valid_source(value):
                    self._send(400, "application/json", b'{"error": "invalid fields"}')
                    return
                mapping[slot] = value
            display = data.get("status_display")
            if display is not None:
                if display not in STATUS_DISPLAY_OPTIONS:
                    self._send(400, "application/json", b'{"error": "invalid fields"}')
                    return
                mapping["status_display"] = display
            mapping.update(
                {k: v for k, v in config.get().items() if k.startswith("status_rotation")}
            )
            rotation = data.get("status_rotation")
            if rotation is not None:
                mapping["status_rotation"] = bool(rotation)
            order = data.get("status_rotation_order")
            if order is not None:
                if (
                    not isinstance(order, list)
                    or any(v not in STATUS_DISPLAY_OPTIONS for v in order)
                    or len(set(order)) != len(order)
                ):
                    self._send(400, "application/json", b'{"error": "invalid fields"}')
                    return
                mapping["status_rotation_order"] = order
            interval = data.get("status_rotation_interval")
            if interval is not None:
                if not isinstance(interval, int) or isinstance(interval, bool):
                    self._send(400, "application/json", b'{"error": "invalid fields"}')
                    return
                mapping["status_rotation_interval"] = max(
                    ROTATION_MIN_INTERVAL, min(ROTATION_MAX_INTERVAL, interval)
                )
            saved = config.set(mapping)
            on_config_change()
            self._send(200, "application/json", json.dumps(saved).encode())

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        log.warning("web ui unavailable: cannot bind port %d (%s)", port, exc)
        if errors is not None:
            errors.append(str(exc))
        return None
    threading.Thread(target=server.serve_forever, daemon=True, name="webui").start()
    log.info("web ui at http://127.0.0.1:%d", port)
    return server


def make_art_server(port: int, image_path: Path) -> ThreadingHTTPServer | None:
    """Tunnel-facing server: GET /art only, bound to localhost.

    cloudflared forwards public requests here, so this must never share the
    web UI's port — /config writes and /state stay unreachable from outside.
    The endpoint is effectively public (Discord's proxied asset URLs embed
    the tunnel URL, so anyone who can see the presence can copy it), hence
    the hard concurrency cap: ThreadingHTTPServer spawns a thread per
    connection, and without the cap one copied URL could exhaust the host
    by flooding /art.
    """

    slots = threading.BoundedSemaphore(ART_SERVER_MAX_CONCURRENT)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            log.debug("art server: " + format, *args)

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != "/art":
                self.send_error(404)
                return
            if not slots.acquire(blocking=False):
                self.send_error(503)
                return
            try:
                try:
                    data = image_path.read_bytes()
                except OSError:
                    data = b""
                if not valid_art_bytes(data):
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            finally:
                slots.release()

        def do_POST(self) -> None:
            self.send_error(404)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        log.warning("tunnel art server disabled: cannot bind port %d (%s)", port, exc)
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("tunnel art server at http://127.0.0.1:%d/art", port)
    return server
