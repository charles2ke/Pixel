"""In-memory sessions: a visitor's GitHub token never leaves server memory."""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field

from gitdb import GitDb

from .github import Access

COOKIE = "pixel_session"
#: Most sessions kept in memory; the oldest are signed out beyond this.
MAX_SESSIONS = 10_000


@dataclass
class Session:
    sid: str
    token: str = field(repr=False)
    login: str
    avatar_url: str | None
    db: GitDb = field(repr=False)
    access: Access
    created: float = field(default_factory=time.monotonic)
    last_seen: float = field(default_factory=time.monotonic)
    access_checked: float = field(default_factory=time.monotonic)


class SessionStore:
    def __init__(self, idle_seconds: int, max_seconds: int) -> None:
        self.idle_seconds = idle_seconds
        self.max_seconds = max_seconds
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, token: str, login: str, avatar_url: str | None, db: GitDb, access: Access) -> Session:
        session = Session(secrets.token_urlsafe(32), token, login, avatar_url, db, access)
        with self._lock:
            self._expire()
            while len(self._sessions) >= MAX_SESSIONS:
                self._drop(next(iter(self._sessions)))
            self._sessions[session.sid] = session
        return session

    def get(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        now = time.monotonic()
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                return None
            if now - session.last_seen > self.idle_seconds or now - session.created > self.max_seconds:
                self._drop(sid)
                return None
            session.last_seen = now
            return session

    def drop(self, sid: str | None) -> None:
        if not sid:
            return
        with self._lock:
            self._drop(sid)

    def _drop(self, sid: str) -> None:
        session = self._sessions.pop(sid, None)
        if session is not None:
            session.db.close()

    def _expire(self) -> None:
        now = time.monotonic()
        for sid, session in list(self._sessions.items()):
            if now - session.last_seen > self.idle_seconds or now - session.created > self.max_seconds:
                self._drop(sid)


class LoginThrottle:
    """Count failed sign-ins per client address and refuse more after ``limit``.

    Each attempt costs GitHub API requests, so this also keeps one visitor from
    exhausting the server's rate limit or guessing tokens.
    """

    def __init__(self, limit: int = 10, window_seconds: int = 15 * 60, max_clients: int = 10_000) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._failures: dict[str, list[float]] = {}
        self._pending: dict[str, int] = {}
        self._lock = threading.Lock()

    def reserve(self, client: str | None) -> int:
        """Reserve an attempt, or return the number of seconds before retrying."""
        with self._lock:
            now = time.monotonic()
            key = client or ""
            recent = self._recent(key, now)
            pending = self._pending.get(key, 0)
            if len(recent) + pending >= self.limit:
                if pending:
                    return 1
                return max(1, int(recent[0] + self.window_seconds - now) + 1)
            if key not in self._failures:
                while len(self._failures) >= self.max_clients:
                    evict = next((k for k in self._failures if k not in self._pending), None)
                    if evict is None:
                        return 1
                    del self._failures[evict]
            self._failures[key] = recent
            self._pending[key] = pending + 1
            return 0

    def finish(self, client: str | None, *, failed: bool) -> None:
        with self._lock:
            key = client or ""
            self._pending[key] -= 1
            if not self._pending[key]:
                del self._pending[key]
            now = time.monotonic()
            recent = self._recent(key, now)
            if failed:
                recent.append(now)
                self._failures.pop(key, None)
            if recent or key in self._pending:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)

    def _recent(self, key: str, now: float) -> list[float]:
        return [at for at in self._failures.get(key, []) if now - at < self.window_seconds]
