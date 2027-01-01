"""Expiring share links: one album, read-only, for people without a GitHub account.

A link is ``/#/shared/{share id}/{secret}``. The secret is in the fragment, so
browsers never send it in a URL; only its SHA-256 is stored in the data
repository. Shared albums are read with the server's own read-only token, and
every request checks that the link has neither expired nor been revoked.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from gitdb import GitDb

from .config import Settings
from .github import tree_blobs
from .store import (
    ALBUMS,
    SHARES,
    WRITE_LOCK,
    StoreError,
    album_media,
    check_id,
    default_title,
    get_album,
    open_db,
    refresh,
)

MAX_DAYS = 365
#: How long a share lookup is served from memory. Changes made through Pixel
#: drop it at once, so this only delays changes made directly on GitHub.
CACHE_SECONDS = 30
MAX_CACHED = 64
MAX_UNCACHED_LOOKUPS = 30


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _active(share: dict[str, Any]) -> bool:
    if share.get("revoked_at"):
        return False
    try:
        expires = datetime.fromisoformat(str(share.get("expires_at")))
    except ValueError:
        return False
    return expires.tzinfo is not None and expires > datetime.now(UTC)


def public_share(share: dict[str, Any], titles: dict[str, str]) -> dict[str, Any]:
    return {
        "id": share.get("_id"),
        "album": share.get("album"),
        "album_title": titles.get(str(share.get("album"))),
        "expires_at": share.get("expires_at"),
        "revoked_at": share.get("revoked_at"),
        "active": _active(share),
        "created_by": share.get("created_by"),
        "created_at": share.get("_created_at"),
    }


def create_share(db: GitDb, album_id: str, days: Any, actor: str) -> tuple[dict[str, Any], str]:
    """Create a link to an album and return ``(share, secret)``. The secret is not stored."""
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_DAYS:
        raise StoreError(f"a share link lasts between 1 and {MAX_DAYS} days")
    secret = secrets.token_urlsafe(32)
    expires = datetime.now(UTC) + timedelta(days=days)
    with WRITE_LOCK:
        album = get_album(db, album_id)
        document = {
            "album": album["_id"],
            "secret_sha256": _digest(secret),
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "revoked_at": None,
            "created_by": actor,
        }
        share_id = db.collection(SHARES).insert(document, message=f"pixel: share album {album['_id']}")
    return {**document, "_id": share_id}, secret


def list_shares(db: GitDb) -> list[dict[str, Any]]:
    refresh(db, ALBUMS)
    refresh(db, SHARES)
    titles = {str(album["_id"]): str(album.get("title") or "") for album in db.collection(ALBUMS).all()}
    shares = [public_share(share, titles) for share in db.collection(SHARES).all()]
    shares.sort(key=lambda share: (share["active"], str(share["id"])), reverse=True)
    return shares


def revoke_share(db: GitDb, share_id: str) -> dict[str, Any]:
    with WRITE_LOCK:
        share = db.collection(SHARES).get(check_id(share_id, "share"), fresh=True)
        if share is None:
            raise StoreError("share link not found", 404)
        if share.get("revoked_at"):
            return share
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return db.collection(SHARES).update(
            share["_id"], {"revoked_at": now}, message=f"pixel: revoke share {share['_id']}"
        )


@dataclass
class SharedAlbum:
    share: dict[str, Any]
    album: dict[str, Any]
    items: list[dict[str, Any]]
    revision: str

    def item(self, media_id: str) -> dict[str, Any]:
        for item in self.items:
            if item.get("_id") == media_id:
                return item
        raise StoreError("photo or video not found", 404)

    def public(self) -> dict[str, Any]:
        """Describe the album without anything that is only for repository members."""
        fields = ("description", "kind", "mime", "taken_at")
        return {
            "id": self.share["_id"],
            "title": self.album.get("title", ""),
            "description": self.album.get("description", ""),
            "expires_at": self.share.get("expires_at"),
            "items": [
                {
                    "id": item.get("_id"),
                    "title": self._title(item),
                    **{field: item.get(field) for field in fields},
                    "has_thumb": bool(item.get("thumb")),
                    "created_at": item.get("_created_at"),
                }
                for item in self.items
            ],
        }

    @staticmethod
    def _title(item: dict[str, Any]) -> str:
        """The item's title, unless it is still the one taken from its file name."""
        title = str(item.get("title") or "")
        if title and title != default_title(str(item.get("filename") or "")):
            return title
        return "Video" if item.get("kind") == "video" else "Photo"


class SharedAlbums:
    """Opens share links with the server's own token."""

    def __init__(self, settings: Settings) -> None:
        self.db = open_db(settings, settings.share_token) if settings.share_token else None
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, SharedAlbum | None]] = {}
        # Counts changes, so that a read overlapping a relevant one is not cached.
        self._generation = 0
        self._cleared = 0
        self._restored = 0
        self._changed: dict[str, int] = {}  # album or share ID -> its last change
        self._index_generation = 0
        self._index: tuple[float, frozenset[str]] | None = None
        self._index_retry_at = 0.0
        self._lookups: deque[float] = deque()
        #: Lets one request read an album while the others (its thumbnails) wait for it.
        self._reading = threading.Lock()

    def clear(self) -> None:
        """Forget everything, after a change of unknown extent."""
        with self._lock:
            self._generation += 1
            self._cleared = self._generation
            self._cache.clear()
        self.forget_index()

    def forget_index(self) -> None:
        """Read the share IDs again, so that a new link works immediately."""
        with self._lock:
            self._index_generation += 1
            self._index = None
            self._index_retry_at = 0.0

    def forget(self, *albums: str, share_id: str | None = None, restored: bool = False) -> None:
        """Drop only what a change affects, so that it shows immediately.

        Other links stay warm: reading them again would use up the shared lookup
        budget. ``restored`` also forgets unavailable links, whose album may be back.
        """
        changed = set(albums)
        if share_id is not None:
            changed.add(share_id)
        with self._lock:
            self._generation += 1
            if restored:
                self._restored = self._generation
            for key in changed:
                self._changed[key] = self._generation
            for key, (_, shared) in list(self._cache.items()):
                if key in changed or (restored if shared is None else shared.album["_id"] in changed):
                    del self._cache[key]

    def grant(self, share_id: str) -> str:
        """Return the cookie value proving that a visitor presented the link's secret."""
        return hmac.new(self._key, share_id.encode(), hashlib.sha256).hexdigest()

    def open(self, share_id: str, secret: str) -> SharedAlbum:
        """Check a link's secret and return what it shares."""
        shared = self._load(share_id)
        if not hmac.compare_digest(str(shared.share.get("secret_sha256")), _digest(secret)):
            raise _unavailable()
        return shared

    def open_cached(self, share_id: str, secret: str) -> SharedAlbum | None:
        """Like :meth:`open` for a warm snapshot; ``None`` if it needs a repository read."""
        found, shared = self._cached(share_id)
        if not found:
            return None
        if shared is None or not hmac.compare_digest(str(shared.share.get("secret_sha256")), _digest(secret)):
            raise _unavailable()
        return shared

    def granted(self, share_id: str, grant: str | None) -> SharedAlbum:
        """Return what a link shares to a visitor who opened it before."""
        if not grant or not hmac.compare_digest(grant.encode(), self.grant(share_id).encode()):
            raise _unavailable()
        return self._load(share_id)

    def granted_cached(self, share_id: str, grant: str | None) -> SharedAlbum | None:
        """Return a warm, grant-validated snapshot without starting a repository read."""
        if not grant or not hmac.compare_digest(grant.encode(), self.grant(share_id).encode()):
            raise _unavailable()
        found, shared = self._cached(share_id)
        if found and shared is None:
            raise _unavailable()
        if shared is not None and _active(shared.share):
            return shared
        return None

    def _load(self, share_id: str) -> SharedAlbum:
        if self.db is None:
            raise _unavailable()
        try:
            share_id = check_id(share_id, "share")
        except StoreError as exc:
            raise _unavailable() from exc
        found, shared = self._cached(share_id)
        if found and shared is None:
            raise _unavailable()
        if not found:
            with self._reading:
                found, shared = self._cached(share_id)
                if found and shared is None:
                    raise _unavailable()
                if not found:
                    if share_id not in self._share_ids(self.db):
                        raise _unavailable()
                    self._reserve_lookup()
                    shared = self._read_and_cache(self.db, share_id)
        assert shared is not None
        if not _active(shared.share):
            with self._lock:
                cached = self._cache.get(share_id)
                if cached and cached[1] is shared:
                    self._cache.pop(share_id, None)
            raise _unavailable()
        return shared

    def _reserve_lookup(self) -> None:
        """Bound repository work across all IDs and client addresses, including failures."""
        with self._lock:
            now = time.monotonic()
            while self._lookups and self._lookups[0] <= now - CACHE_SECONDS:
                self._lookups.popleft()
            if len(self._lookups) >= MAX_UNCACHED_LOOKUPS:
                raise StoreError("Too many share lookups. Try again later.", 429)
            self._lookups.append(now)

    def _share_ids(self, db: GitDb) -> frozenset[str]:
        """Read one shared ID index, not a document for every guessed ID."""
        with self._lock:
            now = time.monotonic()
            if self._index is not None and self._index[0] > now:
                return self._index[1]
            if self._index_retry_at > now:
                raise StoreError("Share lookup is temporarily unavailable. Try again later.", 503)
        self._reserve_lookup()
        with self._lock:
            generation = self._index_generation
            self._index_retry_at = time.monotonic() + CACHE_SECONDS
        snapshot = db.at(db.resolve_ref(refresh=True))
        paths = tree_blobs(snapshot, snapshot.collection_path(SHARES))
        ids = frozenset(share_id for path in paths if (share_id := GitDb.id_from_path(path)) is not None)
        with self._lock:
            if generation == self._index_generation:
                self._index = (time.monotonic() + CACHE_SECONDS, ids)
        return ids

    def _cached(self, share_id: str) -> tuple[bool, SharedAlbum | None]:
        with self._lock:
            cached = self._cache.get(share_id)
            if cached is None:
                return False, None
            if cached[0] <= time.monotonic() or (cached[1] is not None and not _active(cached[1].share)):
                self._cache.pop(share_id, None)
                return False, None
            return True, cached[1]

    def _read_and_cache(self, db: GitDb, share_id: str) -> SharedAlbum:
        with self._lock:
            generation = self._generation
        try:
            shared = self._read(db, share_id)
        except StoreError as exc:
            if exc.status != 404:
                raise
            try:
                check_id(share_id, "share")
            except StoreError:
                pass
            else:
                with self._lock:
                    if generation >= max(self._cleared, self._restored, self._changed.get(share_id, 0)):
                        self._cache.pop(share_id, None)
                        while len(self._cache) >= MAX_CACHED:
                            del self._cache[next(iter(self._cache))]
                        self._cache[share_id] = (time.monotonic() + CACHE_SECONDS, None)
            raise
        with self._lock:
            changed = (self._changed.get(key, 0) for key in (share_id, shared.album["_id"]))
            if generation >= max(self._cleared, *changed):  # nothing relevant changed while reading
                self._cache.pop(share_id, None)
                while len(self._cache) >= MAX_CACHED:
                    del self._cache[next(iter(self._cache))]
                self._cache[share_id] = (time.monotonic() + CACHE_SECONDS, shared)
        return shared

    @staticmethod
    def _read(db: GitDb, share_id: str) -> SharedAlbum:
        try:
            share_id = check_id(share_id, "share")
        except StoreError as exc:
            raise _unavailable() from exc
        revision = db.resolve_ref(refresh=True)
        snapshot = db.at(revision)
        share = snapshot.collection(SHARES).get(share_id, fresh=True)
        if share is None or not _active(share):
            raise _unavailable()
        refresh(snapshot, ALBUMS)
        try:
            album = get_album(snapshot, str(share.get("album")))
        except StoreError as exc:
            raise _unavailable() from exc
        return SharedAlbum(share, album, album_media(snapshot, album["_id"]), revision)


def _unavailable() -> StoreError:
    # The same answer for wrong, expired and revoked links.
    return StoreError("This share link is not valid any more.", 404)
