from __future__ import annotations

import logging
import json
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..artwork import (
    idle_image_target, local_idle_image_ok, read_idle_image, valid_art_bytes,
)
from ..config import (
    IdlePresenceConfig, PresenceConfig, valid_source,
)
from ..constants import (
    ART_SERVER_MAX_CONCURRENT, IDLE_ART_ROUTE, ROTATION_MAX_INTERVAL,
    ROTATION_MIN_INTERVAL, SLOTS, STATUS_DISPLAY_OPTIONS,
)
from ..playback import SessionStore as AppState


log = logging.getLogger("airplay-presence")

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_AUTHORITY_RE = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::([0-9]{1,5}))?", re.IGNORECASE)
# How much of a refused request's body is read off, and how long to wait for it
REFUSED_BODY_MAX = 1024 * 1024
REFUSED_BODY_TIMEOUT = 2.0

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
.line-row{display:flex;flex-direction:column;gap:4px;padding:6px 16px}
.line-row input{width:100%}
.settings .actions{display:flex;gap:8px;padding:8px 16px 12px}
.settings .actions button{background:#5865f2;color:#fff;border:none;border-radius:6px;padding:6px 12px;font-size:.85rem;cursor:pointer}
.settings .actions button.secondary{background:#262b36;color:#e8eaf0;border:1px solid #33384a}
#idle-status{color:#6b7280;font-size:.8rem}
.idle-path{color:#6b7280;font-size:.75rem;overflow-wrap:anywhere}
#idle-preview{display:none;width:64px;height:64px;object-fit:cover;border-radius:8px;border:1px solid #33384a;background:#20242e}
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
<details class="settings" id="idle-settings">
  <summary>Custom presence (idle / paused / waiting for tunnel)</summary>
  <div class="row"><span>Show instead of clearing Discord</span><input type="checkbox" id="idle-enabled"></div>
  <div class="row"><span>Activity type</span><select id="idle-type"></select></div>
  <div class="line-row"><span>Line 1 (bold)</span><input type="text" id="idle-name" maxlength="128"></div>
  <div class="line-row"><span>Line 2</span><input type="text" id="idle-details" maxlength="128"></div>
  <div class="line-row"><span>Line 3</span><input type="text" id="idle-state" maxlength="128"></div>
  <div class="line-row"><span>Line 4 (image hover text)</span><input type="text" id="idle-large_text" maxlength="128"></div>
  <div class="line-row"><span>Image (https URL, Discord asset key, or local path)</span><input type="text" id="idle-image" maxlength="4096"></div>
  <div class="row"><img id="idle-preview" alt=""><span id="idle-status"></span></div>
  <div class="row"><span>Member list shows</span><select id="idle-status_display"></select></div>
  <div class="row"><span>Elapsed timer</span><input type="checkbox" id="idle-timer"></div>
  <div class="row"><span id="idle-path" class="idle-path"></span></div>
  <div class="actions">
    <button id="idle-save">Save</button>
    <button id="idle-reload" class="secondary">Reload from file</button>
  </div>
</details>
<details class="settings" id="buttons-settings">
  <summary>Custom buttons (music &amp; custom presence)</summary>
  <div class="row"><span>Show custom buttons</span><input type="checkbox" id="buttons-enabled"></div>
  <div class="row"><span>On the active music presence</span><input type="checkbox" id="buttons-on-music"></div>
  <div class="row"><span>On the custom idle / paused presence</span><input type="checkbox" id="buttons-on-idle"></div>
  <div class="line-row"><span>Placeholders: {title} {artist} {album} {album_artist} {genre} (URL-encoded in links)</span></div>
  <div class="row"><span>Button 1 enabled</span><input type="checkbox" id="buttons-b0-enabled"></div>
  <div class="line-row"><span>Button 1 — label (1–32 characters)</span><input type="text" id="buttons-b0-label" maxlength="32"></div>
  <div class="line-row"><span>Button 1 — URL (http:// or https://)</span><input type="text" id="buttons-b0-url" maxlength="512"></div>
  <div class="row"><span>Button 2 enabled</span><input type="checkbox" id="buttons-b1-enabled"></div>
  <div class="line-row"><span>Button 2 — label (1–32 characters)</span><input type="text" id="buttons-b1-label" maxlength="32"></div>
  <div class="line-row"><span>Button 2 — URL (http:// or https://)</span><input type="text" id="buttons-b1-url" maxlength="512"></div>
  <div class="row"><span id="buttons-status"></span></div>
  <div class="row"><span id="buttons-path" class="idle-path"></span></div>
  <div class="actions">
    <button id="buttons-save">Save</button>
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
  const iv = String((cfg && cfg.status_rotation_interval) || 30);
  if (![...rotInterval.options].some(o => o.value === iv)) {
    const o = document.createElement("option");
    o.value = iv; o.textContent = iv + " s";
    rotInterval.appendChild(o);
  }
  rotInterval.value = iv;
}
async function saveRot(patch) {
  await postConfig({ ...cfg, ...patch });
  syncRotUi();
  renderRot();
  markLive(lastStatusLine);
}
rotEnable.addEventListener("change", () => saveRot({ status_rotation: rotEnable.checked }));
rotInterval.addEventListener("change", () => saveRot({ status_rotation_interval: parseInt(rotInterval.value, 10) }));
let lastStatusLine = null;
let lastConfigRev = null;
let lastIdleRev = null;
let idleDirty = false;
let buttonsDirty = false;
function applyConfig(data) {
  cfg = data;
  for (const [slot, sel] of SLOTS) {
    const inp = inputs[slot];
    if (document.activeElement === inp) continue;
    const v = cfg[slot] || "title";
    if (v.startsWith("custom:")) { el(sel).value = CUSTOM; inp.value = v.slice(7); inp.style.display = ""; }
    else { el(sel).value = v; inp.style.display = "none"; }
  }
  selD.value = cfg.status_display || "state";
  syncRotUi();
  if (!dragVal) renderRot();
  markLive(lastStatusLine);
}
async function loadConfig() {
  try {
    const r = await fetch("/config");
    if (r.ok) applyConfig(await r.json());
  } catch (e) {}
}
loadConfig();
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
    if (s.config_rev !== undefined) {
      if (lastConfigRev !== null && s.config_rev !== lastConfigRev) {
        loadConfig();
        if (!buttonsDirty) buttonsLoad();
      }
      lastConfigRev = s.config_rev;
    }
    if (s.idle_rev !== undefined) {
      if (lastIdleRev !== null && s.idle_rev !== lastIdleRev && !idleDirty) {
        idleLoad();
      }
      lastIdleRev = s.idle_rev;
    }
    const visible = s.playing || s.paused;
    el("idle").style.display = visible ? "none" : "block";
    el("now").style.display = visible ? "block" : "none";
    lastStatusLine = visible ? s.status_line : null;
    markLive(lastStatusLine);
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

// ---- custom presence (idle / paused / pre-tunnel) ----
const IDLE_TYPES = [["listening","Listening"],["playing","Playing"],["watching","Watching"],["competing","Competing"]];
const IDLE_DISPLAYS = [["name","First line"],["details","Second line"],["state","Third line"]];
const IDLE_INPUTS = ["name","details","state","large_text","image"];
let idleData = null;
for (const [value, label] of IDLE_TYPES) {
  const o = document.createElement("option");
  o.value = value; o.textContent = label;
  el("idle-type").appendChild(o);
}
for (const [value, label] of IDLE_DISPLAYS) {
  const o = document.createElement("option");
  o.value = value; o.textContent = label;
  el("idle-status_display").appendChild(o);
}
function idleCfgFromUi() {
  return {
    enabled: el("idle-enabled").checked,
    activity_type: el("idle-type").value,
    name: el("idle-name").value,
    details: el("idle-details").value,
    state: el("idle-state").value,
    large_text: el("idle-large_text").value,
    image: el("idle-image").value,
    status_display: el("idle-status_display").value,
    show_timer: el("idle-timer").checked,
  };
}
function idlePreview(data) {
  const c = (data && data.config) || {};
  const img = el("idle-preview");
  const status = el("idle-status");
  const value = (c.image || "").trim();
  if (!value) { img.style.display = "none"; status.textContent = "no image"; return; }
  if (data.image_kind === "url") {
    img.src = value; img.style.display = "block"; status.textContent = "image URL";
  } else if (data.image_kind === "asset") {
    img.style.display = "none"; status.textContent = "Discord asset key";
  } else if (data.image_kind === "local") {
    if (data.image_valid) {
      img.src = "/idle-art?t=" + Date.now(); img.style.display = "block";
      status.textContent = data.tunnel_ready
        ? "local file, served via the tunnel"
        : "local file — appears once the tunnel is ready";
    } else {
      img.style.display = "none";
      status.textContent = "local file missing or not a png/jpg/gif/webp";
    }
  } else {
    img.style.display = "none"; status.textContent = "";
  }
}
function idleFill(data) {
  idleData = data;
  idleDirty = false;
  const c = (data && data.config) || {};
  el("idle-enabled").checked = !!c.enabled;
  el("idle-type").value = c.activity_type || "listening";
  for (const key of IDLE_INPUTS) el("idle-" + key).value = c[key] || "";
  el("idle-status_display").value = c.status_display || "name";
  el("idle-timer").checked = !!c.show_timer;
  el("idle-path").textContent = data && data.path ? "File: " + data.path : "";
  idlePreview(data);
}
for (const id of ["idle-enabled", "idle-type", "idle-name", "idle-details",
                  "idle-state", "idle-large_text", "idle-image",
                  "idle-status_display", "idle-timer"]) {
  el(id).addEventListener("input", () => { idleDirty = true; });
  el(id).addEventListener("change", () => { idleDirty = true; });
}
async function idleLoad() {
  try {
    const r = await fetch("/idle-config");
    if (r.ok) idleFill(await r.json());
  } catch (e) {}
}
async function idleSave() {
  try {
    const r = await fetch("/idle-config", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(idleCfgFromUi()),
    });
    if (!r.ok) {
      const why = await r.json().catch(() => ({}));
      el("idle-status").textContent = "save failed" + (why.error ? ": " + why.error : "");
      return;
    }
    idleFill(await r.json());
    el("idle-status").textContent = "saved";
    setTimeout(() => idlePreview(idleData), 1500);
  } catch (e) { el("idle-status").textContent = "save failed"; }
}
el("idle-save").addEventListener("click", idleSave);
el("idle-reload").addEventListener("click", idleLoad);
idleLoad();

// ---- custom buttons (music & custom presence) ----
const BUTTON_COUNT = 2;
function buttonsCfgFromUi() {
  const slots = [];
  for (let i = 0; i < BUTTON_COUNT; i++) {
    slots.push({
      enabled: el("buttons-b" + i + "-enabled").checked,
      label: el("buttons-b" + i + "-label").value,
      url: el("buttons-b" + i + "-url").value,
    });
  }
  return {
    buttons_enabled: el("buttons-enabled").checked,
    buttons_on_music: el("buttons-on-music").checked,
    buttons_on_idle: el("buttons-on-idle").checked,
    buttons: slots,
  };
}
function buttonsFill(data) {
  buttonsDirty = false;
  el("buttons-enabled").checked = !!(data && data.enabled);
  el("buttons-on-music").checked = !!(data && data.on_music);
  el("buttons-on-idle").checked = !!(data && data.on_idle);
  const slots = (data && data.buttons) || [];
  for (let i = 0; i < BUTTON_COUNT; i++) {
    const slot = slots[i] || {};
    el("buttons-b" + i + "-enabled").checked = !!slot.enabled;
    el("buttons-b" + i + "-label").value = slot.label || "";
    el("buttons-b" + i + "-url").value = slot.url || "";
  }
  el("buttons-path").textContent = data && data.path ? "File: " + data.path : "";
  buttonsValidate();
}
function buttonsValidate() {
  const status = el("buttons-status");
  const cfg = buttonsCfgFromUi();
  if (!cfg.buttons_enabled) { status.textContent = "disabled"; return; }
  if (!cfg.buttons_on_music && !cfg.buttons_on_idle) {
    status.textContent = "no presence selected — buttons stay hidden";
    return;
  }
  const problems = [];
  cfg.buttons.forEach((b, i) => {
    if (!b.enabled) return;
    const label = b.label.trim();
    const url = b.url.trim();
    if (!label) problems.push("button " + (i + 1) + ": missing label");
    else if (label.length > 32) problems.push("button " + (i + 1) + ": label too long");
    if (!url) problems.push("button " + (i + 1) + ": missing URL");
    else if (!(url.startsWith("http://") || url.startsWith("https://"))) {
      problems.push("button " + (i + 1) + ": URL must be http(s)");
    }
  });
  status.textContent = problems.length ? problems.join(" · ") : "ready";
}
async function buttonsLoad() {
  try {
    const r = await fetch("/buttons");
    if (r.ok) buttonsFill(await r.json());
  } catch (e) {}
}
async function buttonsSave() {
  try {
    const r = await fetch("/buttons", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(buttonsCfgFromUi()),
    });
    if (!r.ok) { el("buttons-status").textContent = "save failed"; return; }
    buttonsFill(await r.json());
    el("buttons-status").textContent = "saved";
  } catch (e) { el("buttons-status").textContent = "save failed"; }
}
for (const id of ["buttons-enabled", "buttons-on-music", "buttons-on-idle",
                  "buttons-b0-enabled", "buttons-b0-label", "buttons-b0-url",
                  "buttons-b1-enabled", "buttons-b1-label", "buttons-b1-url"]) {
  el(id).addEventListener("input", () => { buttonsDirty = true; buttonsValidate(); });
  el(id).addEventListener("change", () => { buttonsDirty = true; buttonsValidate(); });
}
el("buttons-save").addEventListener("click", buttonsSave);
buttonsLoad();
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
        idle_config: "IdlePresenceConfig | None" = None,
        on_idle_change=None,
        on_buttons_change=None,
        tunnel=None,
        local_art=None,
    ) -> None:
        self.port = port
        self.enabled = enabled
        # --no-browser: the server may still be started, but never a browser tab
        self.no_browser = no_browser
        self._state = state
        self._image_path = image_path
        self._config = config
        self._on_config_change = on_config_change
        self._idle_config = idle_config
        self._on_idle_change = on_idle_change
        self._on_buttons_change = on_buttons_change
        self._tunnel = tunnel
        self._local_art = local_art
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
                idle_config=self._idle_config,
                on_idle_change=self._on_idle_change,
                on_buttons_change=self._on_buttons_change,
                tunnel=self._tunnel,
                local_art=self._local_art,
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


def _parse_authority(value: str) -> tuple[str, int] | None:
    """(host, port) of a Host header or an Origin's host part; None if malformed."""
    match = _AUTHORITY_RE.fullmatch(value.strip())
    if match is None:
        return None
    return match[1].lower(), int(match[2] or 80)


def make_ui_server(
    port: int,
    state: AppState,
    image_path: Path,
    config: PresenceConfig,
    on_config_change,
    errors: "list[str] | None" = None,
    idle_config: "IdlePresenceConfig | None" = None,
    on_idle_change=None,
    on_buttons_change=None,
    tunnel=None,
    local_art=None,
) -> ThreadingHTTPServer | None:
    def art_stamp() -> str:
        """Fingerprint of the active cover art (memory or file) so the page
        reloads /art whenever the cover changes."""
        if local_art is not None:
            return local_art.art_stamp()
        try:
            st = image_path.stat()
        except OSError:
            return ""
        return f"{st.st_size}-{st.st_mtime_ns}"

    def idle_snapshot() -> dict:
        if idle_config is None:
            return {
                "config": {},
                "path": "",
                "image_kind": "none",
                "image_valid": False,
                "tunnel_ready": False,
            }
        idle_config.reload_if_changed()
        values = idle_config.get()
        kind, path = idle_image_target(values.get("image"), idle_config.path.parent)
        return {
            "config": values,
            "path": str(idle_config.path),
            "image_kind": kind,
            "image_valid": bool(path is not None and local_idle_image_ok(path)),
            "tunnel_ready": bool(tunnel is not None and tunnel.ready),
        }

    def buttons_snapshot() -> dict:
        values = config.get()
        return {
            "enabled": bool(values.get("buttons_enabled")),
            "on_music": bool(values.get("buttons_on_music")),
            "on_idle": bool(values.get("buttons_on_idle")),
            "buttons": list(values.get("buttons") or []),
            "path": str(config.path),
        }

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

        def _refusal(self) -> tuple[int, str] | None:
            """Why this request did not come from our own page or a local script.

            Any website the user visits can send requests here. A foreign Host
            means DNS rebinding, which would let it read the answers too. The
            port is not checked: it differs behind `ssh -L`.
            """
            hosts = self.headers.get_all("Host") or []
            host = _parse_authority(hosts[0]) if len(hosts) == 1 else None
            if host is None or host[0] not in LOOPBACK_HOSTS:
                return 403, "unexpected Host header"
            if self.command != "POST":
                return None
            for origin in self.headers.get_all("Origin") or []:
                scheme, _, authority = origin.partition("://")
                if scheme.lower() != "http" or _parse_authority(authority) != host:
                    return 403, "cross-origin request"
            # A page may send the other types without asking first (no preflight)
            if self.headers.get_content_type() != "application/json":
                return 415, "Content-Type must be application/json"
            return None

        def _refused(self) -> bool:
            refusal = self._refusal()
            if refusal is None:
                return False
            code, reason = refusal
            log.warning("web ui: refused %s %r (%s)", self.command, self.path, reason)
            self._send(code, "application/json", json.dumps({"error": reason}).encode())
            # Closing with unread bytes resets the connection, and the client may
            # lose the answer with it
            try:
                left = min(int(self.headers.get("Content-Length") or 0), REFUSED_BODY_MAX)
                self.connection.settimeout(REFUSED_BODY_TIMEOUT)
                while left > 0:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
            except (OSError, ValueError):
                pass
            return True

        def do_GET(self) -> None:
            if self._refused():
                return
            # self.path keeps the query string ("/art?t=..."): match on the
            # route alone or every cache-busted /art request falls to 404
            route = self.path.split("?", 1)[0]
            if route in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.encode())
            elif route == "/state":
                if idle_config is not None:
                    idle_config.reload_if_changed()
                snap = state.snapshot()
                snap["art"] = art_stamp()
                snap["config_rev"] = config.revision
                snap["idle_rev"] = (
                    idle_config.revision if idle_config is not None else 0
                )
                body = json.dumps(snap).encode()
                self._send(200, "application/json", body)
            elif route == "/config":
                body = json.dumps(config.get()).encode()
                self._send(200, "application/json", body)
            elif route == "/art":
                if local_art is not None:
                    data = local_art.current_bytes() or b""
                else:
                    try:
                        data = image_path.read_bytes()
                    except OSError:
                        data = b""
                if not valid_art_bytes(data):
                    self.send_error(404)
                    return
                self._send(200, "image/jpeg", data)
            elif route == "/idle-config":
                body = json.dumps(idle_snapshot()).encode()
                self._send(200, "application/json", body)
            elif route == "/buttons":
                body = json.dumps(buttons_snapshot()).encode()
                self._send(200, "application/json", body)
            elif route == "/idle-art":
                image = None
                if idle_config is not None:
                    image = read_idle_image(
                        idle_config.get().get("image"), idle_config.path.parent
                    )
                if image is None:
                    self.send_error(404)
                    return
                self._send(200, image[1], image[0])
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            if self._refused():
                return
            route = self.path.split("?", 1)[0]
            if route not in ("/config", "/idle-config", "/buttons"):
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
            if route == "/idle-config":
                if idle_config is None:
                    self.send_error(404)
                    return
                try:
                    idle_config.set(data)
                except ValueError as exc:
                    self._send(400, "application/json", json.dumps({"error": str(exc)}).encode())
                    return
                if on_idle_change is not None:
                    on_idle_change()
                self._send(
                    200, "application/json", json.dumps(idle_snapshot()).encode()
                )
                return
            if route == "/buttons":
                try:
                    config.set_buttons(data)
                except ValueError:
                    self._send(400, "application/json", b'{"error": "invalid fields"}')
                    return
                if on_buttons_change is not None:
                    on_buttons_change()
                self._send(
                    200, "application/json", json.dumps(buttons_snapshot()).encode()
                )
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


def make_art_server(
    port: int,
    image_path: Path,
    idle_config: "IdlePresenceConfig | None" = None,
) -> ThreadingHTTPServer | None:
    """Tunnel-facing server: GET /art and /idle-art, bound to localhost.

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

        def _serve(self, data: bytes, mime: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            route = self.path.split("?", 1)[0]
            if route not in ("/art", IDLE_ART_ROUTE):
                self.send_error(404)
                return
            if not slots.acquire(blocking=False):
                self.send_error(503)
                return
            try:
                if route == IDLE_ART_ROUTE:
                    image = None
                    if idle_config is not None:
                        image = read_idle_image(
                            idle_config.get().get("image"), idle_config.path.parent
                        )
                    if image is None:
                        self.send_error(404)
                        return
                    self._serve(image[0], image[1])
                    return
                try:
                    data = image_path.read_bytes()
                except OSError:
                    data = b""
                if not valid_art_bytes(data):
                    self.send_error(404)
                    return
                self._serve(data, "image/jpeg")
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
