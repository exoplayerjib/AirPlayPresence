from __future__ import annotations

import itertools

from ..core.clock import Clock, SystemClock

_image_nonce = itertools.count(1)


def fresh_image_url(url: str) -> str:
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}v={next(_image_nonce)}"


class ImageUrlNonce:
    """Stable ``?v=`` nonce for a Discord image URL.

    Keeps the same nonced URL while the resolved image is unchanged and
    re-stamps only when it changes (track/art/tunnel) or after ``refresh``
    seconds.
    """

    def __init__(self, refresh: float, clock: Clock | None = None) -> None:
        self.refresh = refresh
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._raw: str | None = None
        self._url: str | None = None
        self._at = 0.0

    def url_for(self, raw: str | None, now: float | None = None) -> str | None:
        if not raw:
            return None
        if now is None:
            now = self._clock.monotonic()
        if raw != self._raw or self._url is None or now - self._at >= self.refresh:
            self._raw = raw
            self._url = fresh_image_url(raw)
            self._at = now
        return self._url
