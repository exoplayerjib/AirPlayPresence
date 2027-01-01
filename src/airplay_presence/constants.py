from __future__ import annotations

import re

from pypresence import ActivityType, StatusDisplayType

FIELD_LIMIT = 128
# Discord's documented cap for an activity image (asset key or URL, nonce included)
DISCORD_IMAGE_LIMIT = 256
# A local image path never reaches Discord, so only PATH_MAX bounds it
IMAGE_PATH_LIMIT = 4096
ART_TTL = 60 * 60
ART_NONCE_REFRESH = 60.0
TUNNEL_URL_SCRAPE_TIMEOUT = 30.0
TUNNEL_PROBE_INTERVAL = 2.0
TUNNEL_PROBE_TIMEOUT = 8.0
TUNNEL_RESTART_BACKOFF = 5.0
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
DEEZER_SEARCH_URL = "https://api.deezer.com/search/track"
PAUSE_TIMEOUT = 5.0
RESUME_THROTTLE = 2.0
PROGRESS_WAIT = 1.0
SEEK_FORWARD_JUMP = 4.0
SEEK_BACKWARD_JUMP = 2.0
SEEK_BASE_MAX_AGE = 8.0
HEARTBEAT_QUIET = 5.0
AUDIO_DELAY_MAX_MS = 1000.0
MIN_ART_BYTES = 2000
ART_SETTLE_TIMEOUT = 5.0
ART_SERVER_MAX_CONCURRENT = 8
MPRIS_NAME = "org.mpris.MediaPlayer2.airplaypresence"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PROGRESS_RE = re.compile(
    r"audio progress \(min:sec\):\s*(\d+):(\d+);"
    r" remaining:\s*(\d+):(\d+);"
    r" track length (\d+):(\d+)"
)
IDENTITY_KEYS = (
    "name", "details", "state", "large_image", "large_text",
    "status_display_type", "activity_type", "buttons",
)
SLOTS = ("name", "details", "state", "large_text")
SOURCE_FIELDS = ("title", "artist", "album", "album artist", "genre")
APPLE_MUSIC = "apple music"
APPLE_MUSIC_TEXT = "Apple Music"
CUSTOM_PREFIX = "custom:"
STATUS_DISPLAY_OPTIONS = ("name", "details", "state")
STATUS_DISPLAY_MAP = {
    "name": StatusDisplayType.NAME,
    "details": StatusDisplayType.DETAILS,
    "state": StatusDisplayType.STATE,
}
DEFAULT_BUTTON = {"enabled": False, "label": "", "url": ""}
DEFAULT_CONFIG = {
    "name": APPLE_MUSIC,
    "details": "title",
    "state": "artist",
    "large_text": "album",
    "status_display": "state",
    "status_rotation": False,
    "status_rotation_order": ["name", "details", "state"],
    "status_rotation_interval": 30,
    "buttons_enabled": False,
    "buttons_on_music": True,
    "buttons_on_idle": True,
    "buttons": [dict(DEFAULT_BUTTON), dict(DEFAULT_BUTTON)],
}
# Discord Rich Presence allows at most two buttons; each label is 1-32 chars
# and each URL must be http(s) and at most 512 chars.
BUTTON_MAX_COUNT = 2
BUTTON_LABEL_LIMIT = 32
BUTTON_URL_LIMIT = 512
# tokens expanded inside button labels/URLs, mapped to metadata keys
BUTTON_TOKEN_KEYS = {
    "title": "title",
    "artist": "artist",
    "album": "album",
    "album_artist": "album artist",
    "genre": "genre",
}
BUTTON_TOKEN_RE = re.compile(r"\{([a-z_ ]+)\}", re.IGNORECASE)
ROTATION_MIN_INTERVAL = 10
ROTATION_MAX_INTERVAL = 600
IDLE_CONFIG_FILENAME = "idle-presence.conf"
IDLE_ART_ROUTE = "/idle-art"
IDLE_IMAGE_MAX_BYTES = 10 * 1024 * 1024
ACTIVITY_TYPE_OPTIONS = ("listening", "playing", "watching", "competing")
ACTIVITY_TYPE_MAP = {
    "listening": ActivityType.LISTENING,
    "playing": ActivityType.PLAYING,
    "watching": ActivityType.WATCHING,
    "competing": ActivityType.COMPETING,
}
DEFAULT_IDLE_CONFIG = {
    "enabled": False,
    "activity_type": "listening",
    "name": "Apple Music",
    "details": "Idle",
    "state": "Waiting for AirPlay",
    "large_text": "AirPlayPresence",
    "image": "",
    "status_display": "name",
    "show_timer": False,
}
RING_CAPACITY = 2000
TUI_TICK = 0.25
TUI_COMPACT_WIDTH = 100
SPECTRUM_FPS = 120  # drawn frames; the smoother fills in between two readings
SPECTRUM_FEED_FPS = 60  # readings fetched from the daemon by an attached TUI
SPECTRUM_MAX_BANDS = 256
LOG_LEVEL_OPTIONS = ("all", "info", "warning", "error", "debug")
TUNNEL_GATE_REASON = "cover-art tunnel is ready"
