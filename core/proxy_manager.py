"""Apify proxy session management.

Builds Playwright-native proxy configuration dicts for Apify Proxy, giving each
search task a sticky `session-{id}` so every request in that task shares one
exit IP. When a session is blocked it is *burned*: quarantined for a cooldown
window and never reissued, so the next retry gets a fresh IP from Apify.

The Apify proxy `username` is a comma-separated parameter string, e.g.:
    groups-RESIDENTIAL,country-US,session-serp98765
"""

from __future__ import annotations

import random
import string
import time
from dataclasses import dataclass, field

from config import Settings

_ALPHANUM = string.ascii_lowercase + string.digits


@dataclass
class ProxySession:
    """A sticky Apify proxy session bound to one search task / exit IP."""

    session_id: str
    gl: str
    created_at: float = field(default_factory=time.monotonic)


class ProxyManager:
    """Formats Apify proxy configs and tracks burned sessions.

    Session ids are random and effectively collision-free, so "cooldown" here
    means a burned id is kept in a quarantine set (with an expiry) and will not
    be handed out again. Expired entries are pruned lazily.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # session_id -> monotonic time at which the quarantine expires.
        self._burned: dict[str, float] = {}

    # -- session lifecycle ---------------------------------------------------

    def lease(self, gl: str) -> ProxySession:
        """Create a fresh sticky session for a task in country `gl`."""
        return ProxySession(session_id=self._new_session_id(), gl=gl.lower())

    def burn(self, session: ProxySession) -> None:
        """Quarantine a blocked session so it is never reissued."""
        self._prune()
        self._burned[session.session_id] = (
            time.monotonic() + self._settings.proxy_cooldown_seconds
        )

    def is_burned(self, session_id: str) -> bool:
        self._prune()
        return session_id in self._burned

    # -- proxy config --------------------------------------------------------

    def build_username(self, session: ProxySession) -> str:
        """Build the comma-separated Apify proxy username string."""
        return (
            f"groups-{self._settings.apify_proxy_group},"
            f"country-{session.gl.upper()},"
            f"session-{session.session_id}"
        )

    def build_proxy_config(self, session: ProxySession) -> dict[str, str]:
        """Playwright `proxy=` dict for `browser.new_context()`."""
        return {
            "server": self._settings.apify_proxy_server,
            "username": self.build_username(session),
            "password": self._settings.apify_proxy_password,
        }

    # -- internals -----------------------------------------------------------

    def _new_session_id(self) -> str:
        """A fresh, unburned alphanumeric session id (e.g. 'serp' + random)."""
        while True:
            sid = "serp" + "".join(random.choices(_ALPHANUM, k=10))
            if sid not in self._burned:
                return sid

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, exp in self._burned.items() if exp <= now]
        for sid in expired:
            del self._burned[sid]
