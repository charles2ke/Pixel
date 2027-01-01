"""Pixel: a personal photo and video album stored in a GitDb repository.

Run with ``PIXEL_REPO=owner/name uvicorn pixel.app:app``. See README.md.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
import threading
import time
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from gitdb import (
    AuthError,
    ConflictError,
    GitDb,
    GitDbError,
    GitHubClient,
    NotFoundError,
    RateLimitError,
)
from gitdb import ValidationError as GitDbValidationError
from starlette.concurrency import run_in_threadpool

from . import archive, images, library, metadata, store
from .audit import AuditLog
from .config import Settings
from .github import Access, current_user, open_raw, repository_access
from .sessions import COOKIE, LoginThrottle, Session, SessionStore
from .shares import SharedAlbum, SharedAlbums, create_share, list_shares, public_share, revoke_share

STATIC = Path(__file__).with_name("static")
CSRF_HEADER = "x-pixel"
#: How long a prepared download of selected items stays valid.
SELECTION_TTL = 600
MAX_SELECTIONS = 256
SHARE_COOKIE = "pixel_share"
#: Seconds between two looks for trash that is due for permanent deletion.
PURGE_INTERVAL = 60 * 60
MAX_PAGE = 500
#: Videos whose metadata-free form is remembered for share links.
MAX_CLEANED = 256
#: Largest UTC offset, in minutes, a viewer's clock can have (UTC+14:00).
MAX_UTC_OFFSET = 14 * 60

CSP = "; ".join(
    [
        "default-src 'self'",
        "img-src 'self' blob: data:",
        "media-src 'self' blob:",
        "script-src 'self'",
        "style-src 'self'",
        "connect-src 'self'",
        "worker-src 'self'",
        "manifest-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)

PERMISSIONS_POLICY = ", ".join(
    f"{feature}=()"
    for feature in (
        "accelerometer",
        "browsing-topics",
        "camera",
        "display-capture",
        "geolocation",
        "gyroscope",
        "interest-cohort",
        "magnetometer",
        "microphone",
        "payment",
        "usb",
    )
)
#: Keep personal albums out of search engines, whatever the repository's visibility.
ROBOTS = "User-agent: *\nDisallow: /\n"
HSTS = "max-age=31536000"

log = logging.getLogger("pixel")


def anonymize_ip(address: str | None) -> str | None:
    """Keep only the network of an IP address (IPv4 /24, IPv6 /48)."""
    if not address:
        return address
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    prefix = 24 if ip.version == 4 else 48
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False).network_address)


def strip_referrer(referrer: str | None) -> str | None:
    """Keep only the origin and path of a referrer; queries and fragments can hold private data."""
    if not referrer:
        return None
    try:
        parts = urlsplit(referrer)
    except ValueError:
        return None
    host = parts.netloc.rpartition("@")[2]  # drop any user:password
    if parts.scheme not in ("http", "https") or not host:
        return None
    return f"{parts.scheme}://{host}{parts.path}"


@dataclass
class Viewer:
    session: Session | None
    access: Access
    db: GitDb

    @property
    def login(self) -> str | None:
        return self.session.login if self.session else None

    @property
    def token(self) -> str | None:
        return self.session.token if self.session else None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    sessions = SessionStore(settings.session_idle_seconds, settings.session_max_seconds)
    login_throttle = LoginThrottle()
    share_throttle = LoginThrottle(limit=30)
    shared_albums = SharedAlbums(settings)
    #: (immutable commit, path) -> patches removing video metadata (``None``: unsafe).
    cleaned: dict[tuple[str, str], list[metadata.Patch] | None] = {}
    cleaned_lock = threading.Lock()
    #: Bound concurrent full-video scans separately from shared-photo rendering.
    video_scan_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pixel-video-scan")
    shared_photo_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pixel-shared-photo")
    share_snapshot_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pixel-share-snapshot")
    preview_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pixel-preview")
    upload_render_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pixel-upload-render")
    upload_pool = ThreadPoolExecutor(max_workers=40, thread_name_prefix="pixel-upload")
    upload_render_slots = asyncio.Semaphore(2)
    upload_slots = asyncio.Semaphore(40)
    executors = (
        video_scan_pool,
        shared_photo_pool,
        share_snapshot_pool,
        preview_pool,
        upload_render_pool,
        upload_pool,
    )
    last_purge = [float("-inf")]
    audit_log = AuditLog(settings)
    anonymous_db = store.open_db(settings, None)
    anonymous_client = GitHubClient(None, api_url=settings.api_url)
    anonymous_state: dict[str, Any] = {"access": None, "checked": 0.0}
    anonymous_lock = threading.Lock()
    #: Prepared downloads: token -> (expires, session id, album id, media ids).
    selections: dict[str, tuple[float, str | None, str, list[str]]] = {}
    selections_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        audit_log.start()
        try:
            yield
        finally:
            # Running work may still record events: drop what is queued and wait
            # for the rest before the audit log makes its last flush.
            for executor in executors:
                executor.shutdown(wait=False, cancel_futures=True)
            for executor in executors:
                executor.shutdown()
            audit_log.stop()

    app = FastAPI(title="Pixel", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.audit = audit_log
    app.state.sessions = sessions

    # ------------------------------------------------------------- helpers
    def client_ip(request: Request) -> str | None:
        if settings.trust_proxy:
            forwarded = request.headers.get("x-forwarded-for")
            if forwarded:
                # The trusted proxy appends the address it saw; earlier entries
                # come from the visitor and could be forged.
                return forwarded.split(",")[-1].strip() or None
        return request.client.host if request.client else None

    def is_https(request: Request) -> bool:
        forwarded_proto = (
            request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            if settings.trust_proxy
            else ""
        )
        return forwarded_proto == "https" or (not forwarded_proto and request.url.scheme == "https")

    def record(request: Request, viewer: Viewer | None, event: str, **fields: Any) -> None:
        audit_log.record(
            event,
            at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            login=viewer.login if viewer else None,
            ip=anonymize_ip(client_ip(request)) if settings.audit_anonymize_ip else client_ip(request),
            user_agent=request.headers.get("user-agent"),
            path=request.url.path,
            **fields,
        )

    def anonymous_access() -> Access:
        with anonymous_lock:
            cached = anonymous_state["access"]
            # Anonymous GitHub API requests are limited to 60 per hour, but this
            # cache must not outlast the configured permission re-check interval.
            if (
                cached is not None
                and time.monotonic() - anonymous_state["checked"] < settings.permission_ttl_seconds
            ):
                return cached
        try:
            access = repository_access(anonymous_client, settings.repo)
        except RateLimitError:
            if cached is None:
                raise
            access = cached  # keep the last known answer until the limit resets
        except GitDbError:
            access = Access.none()
        with anonymous_lock:
            anonymous_state["access"] = access
            anonymous_state["checked"] = time.monotonic()
        return access

    def viewer(request: Request) -> Viewer:
        sid = request.cookies.get(COOKIE)
        session = sessions.get(sid)
        if session is not None:
            if time.monotonic() - session.access_checked > settings.permission_ttl_seconds:
                try:
                    session.access = repository_access(session.db.client, settings.repo)
                    session.access_checked = time.monotonic()
                except AuthError:
                    # The token was revoked or expired on GitHub.
                    sessions.drop(sid)
                    session = None
                except GitDbError as exc:
                    log.warning(
                        "Repository permission refresh failed (%s); denying request", type(exc).__name__
                    )
                    # Fail closed for this request while retaining the session for a later retry.
                    return Viewer(session, Access.none(), session.db)
        if session is not None:
            return Viewer(session, session.access, session.db)
        return Viewer(None, anonymous_access(), anonymous_db)

    def require_view(request: Request, who: Viewer) -> Viewer:
        if who.access.can_view:
            return who
        record(request, who, "access_denied", need="view")
        if who.session is None:
            raise HTTPException(401, "This album is private. Sign in with GitHub to continue.")
        raise HTTPException(403, f"@{who.login} has no access to {settings.repo}.")

    def require_write(request: Request, who: Viewer) -> Viewer:
        if who.access.can_write and who.session is not None:
            return who
        record(request, who, "access_denied", need="write")
        if who.session is None:
            raise HTTPException(401, "Sign in with GitHub to make changes.")
        raise HTTPException(403, f"@{who.login} cannot write to {settings.repo}.")

    def require_admin(request: Request, who: Viewer, message: str) -> Viewer:
        if who.session is not None and who.access.is_admin:
            return who
        record(request, who, "access_denied", need="admin")
        raise HTTPException(403, message)

    def csrf(request: Request) -> None:
        if request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(403, "missing request header")

    def mutation(call: Any, albums: Any) -> Any:
        """Run a store mutation, invalidating share snapshots on success or ambiguous GitHub failure.

        ``albums`` maps the result to the albums it changed; an ambiguous failure forgets all.
        """
        try:
            result = call()
        except GitDbError:
            shared_albums.clear()
            raise
        shared_albums.forget(*albums(result))
        return result

    def read_limited(upload: UploadFile, limit: int) -> bytes | None:
        data = upload.file.read(limit + 1)
        return None if len(data) > limit else data

    def disposition(kind: str, filename: str) -> str:
        fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in filename)
        return f"{kind}; filename=\"{fallback or 'download'}\"; filename*=UTF-8''{quote(filename)}"

    def stream(request: Request, who: Viewer, item: dict[str, Any], mode: str) -> Response:
        field = "thumb" if mode == "thumb" else "path"
        path = store.safe_media_path(settings, item.get(field))
        if path is None:
            raise HTTPException(404, "not available")
        range_header = None if mode == "thumb" else request.headers.get("range")
        raw = open_raw(
            settings.raw_url,
            settings.repo,
            settings.branch,
            path,
            who.token,
            range_header=range_header,
        )
        if mode == "thumb":
            mime = item.get("thumb_mime") if item.get("thumb_mime") in store.THUMB_TYPES else "image/jpeg"
        else:
            mime = item.get("mime") if item.get("mime") in store.MEDIA_TYPES else "application/octet-stream"
        headers = dict(raw.headers)
        headers["Cache-Control"] = "no-store"
        filename = str(item.get("filename") or "download")
        headers["Content-Disposition"] = disposition(
            "attachment" if mode == "download" else "inline", filename
        )
        return StreamingResponse(raw.iter_bytes(), status_code=raw.status, media_type=mime, headers=headers)

    def remember_selection(who: Viewer, album_id: str, ids: list[str]) -> str:
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        with selections_lock:
            for key in [key for key, value in selections.items() if value[0] <= now]:
                del selections[key]
            while len(selections) >= MAX_SELECTIONS:
                del selections[next(iter(selections))]
            owner = who.session.sid if who.session else None
            selections[token] = (now + SELECTION_TTL, owner, album_id, ids)
        return token

    def recall_selection(token: str, who: Viewer, album_id: str) -> list[str] | None:
        with selections_lock:
            found = selections.get(token)
        if found is None:
            return None
        expires, owner, album, ids = found
        if expires <= time.monotonic() or album != album_id:
            return None
        if owner != (who.session.sid if who.session else None):
            return None
        return ids

    def zip_response(who: Viewer, album: dict[str, Any], items: list[dict[str, Any]]) -> Response:
        def opener(path: str | None) -> Any:
            def fetch() -> Iterator[bytes]:
                if path is None:
                    raise NotFoundError("not a valid media path")
                raw = open_raw(settings.raw_url, settings.repo, settings.branch, path, who.token)
                return raw.iter_bytes()

            return fetch

        names = archive.unique_names(
            archive.safe_name(str(item.get("filename") or ""), str(item["_id"])) for item in items
        )
        entries = [
            archive.Entry(
                name=name,
                size=item.get("size") if isinstance(item.get("size"), int) else None,
                modified=item.get("_created_at"),
                fetch=opener(store.safe_media_path(settings, item.get("path"))),
            )
            for item, name in zip(items, names, strict=True)
        ]
        filename = archive.safe_name(str(album.get("title") or ""), str(album["_id"])) + ".zip"
        headers = {"Content-Disposition": disposition("attachment", filename), "Cache-Control": "no-store"}
        return StreamingResponse(archive.stream_zip(entries), media_type="application/zip", headers=headers)

    def read_file(path: str | None, token: str | None, ref: str | None = None) -> bytes:
        if path is None:
            raise HTTPException(404, "not available")
        raw = open_raw(settings.raw_url, settings.repo, ref or settings.branch, path, token)
        return b"".join(raw.iter_bytes())

    async def rendered(
        path: str | None,
        token: str | None,
        size: int,
        *,
        pool: ThreadPoolExecutor,
        ref: str | None = None,
    ) -> Response:
        """Send a photo as a JPEG without metadata that every browser can show."""
        data = await asyncio.get_running_loop().run_in_executor(
            pool, lambda: images.render(read_file(path, token, ref), size)
        )
        if data is None:
            raise HTTPException(415, "This photo cannot be converted for display.")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def clean_video(request: Request, shared: SharedAlbum, item: dict[str, Any]) -> Response:
        """Stream a video through a share link with its metadata (such as places) blanked out."""
        path = store.safe_media_path(settings, item.get("path"))
        if path is None:
            raise HTTPException(404, "not available")
        if shared_albums.db is None:
            raise HTTPException(404, "not available")
        # The album snapshot and every stream for it stay on the same immutable
        # commit, even if the branch moves while the guest is browsing.
        ref = shared.revision
        cache_key = (ref, path)
        with cleaned_lock:
            cached = cache_key in cleaned
            patches = cleaned.get(cache_key)
        if not cached:

            def scan() -> list[metadata.Patch] | None:
                with cleaned_lock:
                    if cache_key in cleaned:
                        return cleaned[cache_key]
                data = read_file(path, settings.share_token, ref)
                found_patches = metadata.location_free_patches(data, item.get("mime"))
                with cleaned_lock:
                    while len(cleaned) >= MAX_CLEANED:
                        del cleaned[next(iter(cleaned))]
                    cleaned[cache_key] = found_patches
                return found_patches

            patches = await asyncio.get_running_loop().run_in_executor(video_scan_pool, scan)
        if patches is None:
            raise HTTPException(415, "This video may contain location data and cannot be shared by link.")
        raw = await run_in_threadpool(
            open_raw,
            settings.raw_url,
            settings.repo,
            ref,
            path,
            settings.share_token,
            range_header=request.headers.get("range"),
        )
        start = 0
        if raw.status == 206:
            try:
                start = int(raw.headers["Content-Range"].split()[1].split("-")[0])
            except (KeyError, IndexError, ValueError) as exc:
                raw.response.close()
                raise HTTPException(502, "GitHub sent an unexpected range.") from exc
        return StreamingResponse(
            metadata.patched(raw.iter_bytes(), start, patches),
            status_code=raw.status,
            media_type=item["mime"],
            headers={**raw.headers, "Cache-Control": "no-store"},
        )

    def purge_trash(request: Request, who: Viewer) -> None:
        try:
            purged = store.purge_expired(settings, who.db)
        except GitDbError as exc:
            shared_albums.clear()
            log.warning("could not empty the trash: %s", exc)
            return
        except store.StoreError as exc:
            log.warning("could not empty the trash: %s", exc)
            return
        if purged:
            record(request, who, "purge_expired", count=purged)

    def viewer_clock(offset: int, name: str | None) -> ZoneInfo | None:
        if not -MAX_UTC_OFFSET <= offset <= MAX_UTC_OFFSET:
            raise HTTPException(422, "offset must be the viewer's UTC offset in minutes")
        try:
            return ZoneInfo(name) if name is not None else None
        except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
            raise HTTPException(422, "timezone must be a valid IANA time zone") from exc

    def parse_day(value: str | None) -> Date | None:
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError as exc:
            raise HTTPException(422, "date must look like YYYY-MM-DD") from exc

    # --------------------------------------------------------- middleware
    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
        if is_https(request):
            response.headers.setdefault("Strict-Transport-Security", HSTS)
        if request.url.path.startswith("/api/") and "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(store.StoreError)
    async def store_error(_: Request, exc: store.StoreError) -> JSONResponse:
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    @app.exception_handler(GitDbError)
    async def gitdb_error(_: Request, exc: GitDbError) -> JSONResponse:
        if isinstance(exc, RateLimitError):
            status, detail = 429, "GitHub rate limit reached, try again shortly."
        elif isinstance(exc, AuthError):
            status, detail = 403, "GitHub refused this request for your account."
        elif isinstance(exc, NotFoundError):
            status, detail = 404, "not found"
        elif isinstance(exc, ConflictError):
            status, detail = 409, "someone else changed this at the same time, try again"
        elif isinstance(exc, GitDbValidationError):
            status, detail = 422, str(exc)
        elif exc.status == 416:
            status, detail = 416, "range not satisfiable"
        else:
            log.warning("GitHub error: %s", exc)
            status, detail = 502, "GitHub is unavailable right now."
        return JSONResponse({"detail": detail}, status_code=status)

    # ------------------------------------------------------------ session
    @app.get("/api/session")
    def get_session(request: Request, visit: bool = False) -> dict[str, Any]:
        who = viewer(request)
        if visit:
            record(request, who, "visit", referrer=strip_referrer(request.headers.get("referer")))
        return {
            "repo": settings.repo,
            "signed_in": who.session is not None,
            "user": {"login": who.session.login, "avatar_url": who.session.avatar_url}
            if who.session
            else None,
            "access": who.access.as_dict(),
            "audit_enabled": audit_log.enabled,
            "max_upload_bytes": settings.max_upload_bytes,
            "map_enabled": settings.map_enabled,
            "sharing_enabled": settings.sharing_enabled,
            "trash_days": settings.trash_days,
        }

    @app.post("/api/login", dependencies=[Depends(csrf)])
    def login(request: Request, response: Response, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        token = payload.get("token")
        if (
            not isinstance(token, str)
            or not token.strip()
            or len(token) > 512
            or any(ch.isspace() for ch in token.strip())
        ):
            raise HTTPException(422, "paste a GitHub token")
        token = token.strip()
        address = client_ip(request)
        wait = login_throttle.reserve(address)
        if wait:
            record(request, None, "sign_in_throttled")
            raise HTTPException(
                429, "Too many failed sign-ins. Try again later.", headers={"Retry-After": str(wait)}
            )
        failed = False
        try:
            db = store.open_db(settings, token)
            try:
                user = current_user(db.client)
            except AuthError as exc:
                failed = True
                db.close()
                record(request, None, "sign_in_failed")
                raise HTTPException(401, "GitHub did not accept this token.") from exc
            try:
                access = repository_access(db.client, settings.repo)
            except AuthError:
                failed = True
                db.close()
                record(request, None, "sign_in_denied", attempted_login=user["login"])
                raise
            if not access.can_view:
                failed = True
                db.close()
                record(request, None, "sign_in_denied", attempted_login=user["login"])
                raise HTTPException(403, f"@{user['login']} has no access to {settings.repo}.")
            # A new session id on every sign-in; the previous session ends.
            sessions.drop(request.cookies.get(COOKIE))
            session = sessions.create(token, user["login"], user.get("avatar_url"), db, access)
            response.set_cookie(
                COOKIE,
                session.sid,
                httponly=True,
                samesite="strict",
                secure=settings.cookie_secure if settings.cookie_secure is not None else is_https(request),
                max_age=settings.session_max_seconds,
                path="/",
            )
            record(request, Viewer(session, access, db), "sign_in")
            return {
                "user": {"login": session.login, "avatar_url": session.avatar_url},
                "access": access.as_dict(),
            }
        finally:
            login_throttle.finish(address, failed=failed)

    @app.post("/api/logout", dependencies=[Depends(csrf)])
    def logout(request: Request, response: Response) -> dict[str, bool]:
        who = viewer(request)
        if who.session is not None:
            record(request, who, "sign_out")
            sessions.drop(who.session.sid)
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    # ------------------------------------------------------------- albums
    @app.get("/api/albums")
    def albums(request: Request, background: BackgroundTasks) -> dict[str, Any]:
        who = require_view(request, viewer(request))
        if who.session is not None and who.access.can_write:
            # Nobody but a visitor with write access can delete, so they empty the trash.
            now = time.monotonic()
            if now - last_purge[0] > PURGE_INTERVAL:
                last_purge[0] = now
                background.add_task(purge_trash, request, who)
        return {"albums": store.list_albums(who.db)}

    @app.post("/api/albums", dependencies=[Depends(csrf)], status_code=201)
    def create_album(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        album = mutation(
            lambda: store.create_album(
                who.db, payload.get("title"), payload.get("description"), who.login or ""
            ),
            lambda _: (),  # a new album has no links yet
        )
        record(request, who, "create_album", album=album.get("_id"))
        return store.public_album(album)

    @app.get("/api/albums/{album_id}")
    def album(request: Request, album_id: str) -> dict[str, Any]:
        who = require_view(request, viewer(request))
        found = store.get_album(who.db, album_id)
        items = store.album_media(who.db, found["_id"])
        record(request, who, "view_album", album=found["_id"])
        return {**store.public_album(found), "items": [store.public_media(item) for item in items]}

    @app.patch("/api/albums/{album_id}", dependencies=[Depends(csrf)])
    def edit_album(request: Request, album_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        changes = {key: payload[key] for key in ("title", "description", "cover") if key in payload}
        if not changes:
            raise HTTPException(422, "nothing to change")
        found = mutation(lambda: store.update_album(who.db, album_id, changes), lambda found: (found["_id"],))
        record(request, who, "update_album", album=found["_id"], fields=",".join(sorted(changes)))
        return store.public_album(found)

    @app.delete("/api/albums/{album_id}", dependencies=[Depends(csrf)])
    def remove_album(request: Request, album_id: str, with_media: bool = False) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        deleted = mutation(
            lambda: store.delete_album(
                settings, who.db, album_id, with_media=with_media, actor=who.login or ""
            ),
            lambda _: (store.check_id(album_id, "album"),),
        )
        record(request, who, "trash_album" if deleted else "delete_album", album=album_id, count=deleted)
        return {"ok": True, "deleted": deleted}

    @app.get("/api/albums/{album_id}/download")
    def download_album(request: Request, album_id: str, selection: str | None = None) -> Response:
        who = require_view(request, viewer(request))
        found = store.get_album(who.db, album_id)
        items = store.album_media(who.db, found["_id"])
        if selection is not None:
            ids = recall_selection(selection, who, found["_id"])
            if ids is None:
                raise HTTPException(404, "This download has expired. Select the items again.")
            by_id = {item["_id"]: item for item in items}
            items = [by_id[media_id] for media_id in ids if media_id in by_id]
        if not items:
            raise HTTPException(404, "There is nothing to download.")
        record(request, who, "download_album", album=found["_id"], count=len(items))
        return zip_response(who, found, items)

    @app.post("/api/albums/{album_id}/download", dependencies=[Depends(csrf)])
    def prepare_download(
        request: Request, album_id: str, payload: dict[str, Any] = Body(...)
    ) -> dict[str, str]:
        """Remember a selection so the browser can download it with a short GET URL."""
        who = require_view(request, viewer(request))
        found = store.get_album(who.db, album_id)
        token = remember_selection(who, found["_id"], store.clean_ids(payload.get("ids")))
        return {"url": f"/api/albums/{quote(found['_id'])}/download?selection={token}"}

    # -------------------------------------------------------------- media
    @app.post("/api/albums/{album_id}/media", dependencies=[Depends(csrf)], status_code=201)
    async def upload(
        request: Request,
        response: Response,
        album_id: str,
        file: UploadFile = File(...),
        thumb: UploadFile | None = File(None),
    ) -> dict[str, Any]:
        """Add a photo or video: 201 when stored, 200 when the album already holds its bytes."""
        who = await run_in_threadpool(lambda: require_write(request, viewer(request)))

        def prefix(upload: UploadFile, limit: int | None = None) -> bytes | None:
            upload.file.seek(0, 2)
            size = upload.file.tell()
            upload.file.seek(0)
            if limit is not None and size > limit:
                return None
            head = upload.file.read(32)
            upload.file.seek(0)
            return head

        head = await run_in_threadpool(prefix, file)
        thumb_head = await run_in_threadpool(prefix, thumb, store.MAX_THUMB_BYTES) if thumb else None
        fallback = store.needs_fallback_thumbnail(head or b"", thumb_head)
        render_acquired = False
        upload_acquired = False
        try:
            if fallback:
                await upload_render_slots.acquire()
                render_acquired = True
            await upload_slots.acquire()
            upload_acquired = True
            data = await run_in_threadpool(read_limited, file, settings.max_upload_bytes)
            if data is None:
                raise HTTPException(413, "the file is too large")
            thumb_data = (
                await run_in_threadpool(read_limited, thumb, store.MAX_THUMB_BYTES)
                if thumb is not None
                else None
            )

            def add() -> tuple[dict[str, Any], bool]:
                try:
                    item, created = store.add_media(
                        who.db,
                        settings,
                        album_id,
                        filename=file.filename,
                        data=data,
                        thumb=thumb_data,
                        actor=who.login or "",
                    )
                except GitDbError:
                    shared_albums.clear()
                    raise
                if created:
                    shared_albums.forget(item["album"])
                    record(request, who, "upload", album=item["album"], media=item["_id"], size=item["size"])
                return item, created

            loop = asyncio.get_running_loop()
            future = (upload_render_pool if fallback else upload_pool).submit(add)
            upload_acquired = False
            render_acquired = False

            def release(_: Any) -> None:
                loop.call_soon_threadsafe(upload_slots.release)
                if fallback:
                    loop.call_soon_threadsafe(upload_render_slots.release)

            future.add_done_callback(release)
            item, created = await asyncio.wrap_future(future)
        finally:
            if upload_acquired:
                upload_slots.release()
            if render_acquired:
                upload_render_slots.release()
        if not created:
            response.status_code = 200
        return {**store.public_media(item), "duplicate": not created}

    @app.delete("/api/media/{media_id}", dependencies=[Depends(csrf)])
    def remove_media(request: Request, media_id: str) -> dict[str, bool]:
        who = require_write(request, viewer(request))
        item = mutation(
            lambda: store.delete_media(settings, who.db, media_id, who.login or ""),
            lambda item: (str(item.get("album")),),
        )
        record(request, who, "trash_media", album=item.get("album"), media=media_id)
        return {"ok": True}

    @app.patch("/api/media/{media_id}", dependencies=[Depends(csrf)])
    def edit_media(request: Request, media_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        changes = {key: payload[key] for key in ("title", "description") if key in payload}
        if not changes:
            raise HTTPException(422, "nothing to change")
        item = mutation(
            lambda: store.update_media(who.db, media_id, changes), lambda item: (str(item.get("album")),)
        )
        record(
            request,
            who,
            "update_media",
            album=item.get("album"),
            media=item["_id"],
            fields=",".join(sorted(changes)),
        )
        return store.public_media(item)

    @app.post("/api/albums/{album_id}/media/move", dependencies=[Depends(csrf)])
    def move_media(request: Request, album_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, int]:
        who = require_write(request, viewer(request))
        target = payload.get("album")
        try:
            items = store.move_media(settings, who.db, album_id, payload.get("ids"), target)
        except GitDbError:
            shared_albums.clear()
            raise
        if items:
            sources = (str(item.get("album")) for item in items)
            shared_albums.forget(*sources, store.check_id(target, "album"))
        record(request, who, "move_media", album=album_id, target=target, count=len(items))
        return {"moved": len(items)}

    @app.post("/api/albums/{album_id}/media/delete", dependencies=[Depends(csrf)])
    def remove_many(request: Request, album_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, int]:
        who = require_write(request, viewer(request))
        try:
            items = store.delete_media_many(settings, who.db, album_id, payload.get("ids"), who.login or "")
        except GitDbError:
            shared_albums.clear()
            raise
        if items:
            shared_albums.forget(*(str(item.get("album")) for item in items))
        record(request, who, "trash_media", album=album_id, count=len(items))
        return {"deleted": len(items)}

    @app.get("/api/media/{media_id}/thumb")
    def thumb(request: Request, media_id: str) -> Response:
        who = require_view(request, viewer(request))
        return stream(request, who, store.get_media(who.db, media_id), "thumb")

    @app.get("/api/media/{media_id}/original")
    def original(request: Request, media_id: str) -> Response:
        who = require_view(request, viewer(request))
        item = store.get_media(who.db, media_id)
        range_header = request.headers.get("range")
        if not range_header or range_header.replace(" ", "") == "bytes=0-":
            # Video players fetch many ranges (Safari probes bytes=0-1 first);
            # only the request for the whole file counts as a "view".
            record(request, who, "view_media", album=item.get("album"), media=item["_id"])
        return stream(request, who, item, "original")

    @app.get("/api/media/{media_id}/preview")
    async def preview(request: Request, media_id: str) -> Response:
        """A JPEG of a photo that not every browser can show (HEIC, HEIF)."""
        who = await run_in_threadpool(lambda: require_view(request, viewer(request)))
        item = await run_in_threadpool(store.get_media, who.db, media_id)
        if item.get("mime") not in store.PREVIEW_TYPES:
            raise HTTPException(404, "not available")
        record(request, who, "view_media", album=item.get("album"), media=item["_id"])
        return await rendered(
            store.safe_media_path(settings, item.get("path")),
            who.token,
            images.PREVIEW_SIZE,
            pool=preview_pool,
        )

    @app.get("/api/media/{media_id}/download")
    def download(request: Request, media_id: str) -> Response:
        who = require_view(request, viewer(request))
        item = store.get_media(who.db, media_id)
        if not request.headers.get("range"):
            record(request, who, "download", album=item.get("album"), media=item["_id"])
        return stream(request, who, item, "download")

    # ----------------------------------------------------------- memories
    @app.get("/api/memories")
    def memories(
        request: Request, date: str | None = None, offset: int = 0, timezone: str | None = None
    ) -> dict[str, Any]:
        """Photos and videos from this month in earlier years, in the viewer's time zone."""
        who = require_view(request, viewer(request))
        viewer_zone = viewer_clock(offset, timezone)
        today = parse_day(date)
        if today is None:
            now = datetime.now(UTC)
            today = (now.astimezone(viewer_zone) if viewer_zone else now + timedelta(minutes=offset)).date()
        items = store.memories(who.db, today, offset, viewer_zone)
        record(request, who, "view_memories", count=len(items))
        return {"date": today.isoformat(), "items": items}

    # ------------------------------------------------------------ library
    @app.get("/api/timeline")
    def timeline(request: Request, start: int = 0, limit: int = 200) -> dict[str, Any]:
        """Everything in every album, newest first, a page at a time."""
        who = require_view(request, viewer(request))
        first = max(0, start)
        items = library.timeline(who.db)
        end = first + max(1, min(limit, MAX_PAGE))
        if first == 0:
            record(request, who, "view_timeline", count=len(items))
        return {"items": items[first:end], "total": len(items), "next": end if end < len(items) else None}

    @app.get("/api/search")
    def search(
        request: Request,
        q: str = Query("", max_length=library.MAX_QUERY),
        first: str | None = Query(None, alias="from"),
        last: str | None = Query(None, alias="to"),
        offset: int = 0,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """Find photos and videos by their texts and the days they were taken."""
        who = require_view(request, viewer(request))
        zone = viewer_clock(offset, timezone)
        start, end = parse_day(first), parse_day(last)
        if not q.strip() and start is None and end is None:
            raise HTTPException(422, "enter something to search for")
        items = library.search(who.db, q, start, end, offset, zone)
        record(request, who, "search", count=len(items))
        return {"items": items[:MAX_PAGE], "total": len(items)}

    @app.get("/api/map")
    def photo_map(request: Request) -> dict[str, Any]:
        who = require_view(request, viewer(request))
        if not settings.map_enabled:
            raise HTTPException(404, "The map is switched off.")
        items = library.places(who.db)
        record(request, who, "view_map", count=len(items))
        return {"items": items}

    @app.get("/api/favourites")
    def favourites(request: Request) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        return {"items": library.favourites(who.db, who.login or "")}

    @app.get("/api/favourites/ids")
    def favourite_ids(request: Request) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        return {"ids": library.favourite_ids(who.db, who.login or "")}

    @app.put("/api/media/{media_id}/favourite", dependencies=[Depends(csrf)])
    def favourite(request: Request, media_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, bool]:
        who = require_write(request, viewer(request))
        marked = payload.get("favourite")
        if not isinstance(marked, bool):
            raise HTTPException(422, "favourite must be true or false")
        library.set_favourite(who.db, who.login or "", media_id, marked)
        return {"favourite": marked}

    @app.post("/api/media/dates", dependencies=[Depends(csrf)])
    def correct_dates(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Correct when photos and videos were taken; the files stay as they are."""
        who = require_write(request, viewer(request))
        try:
            changed, skipped = library.correct_dates(who.db, payload.get("ids"), payload)
        except GitDbError:
            shared_albums.clear()
            raise
        if changed:
            shared_albums.forget(*(str(item.get("album")) for item in changed))
            only = changed[0] if len(changed) == 1 else {}
            record(
                request,
                who,
                "correct_dates",
                album=only.get("album"),
                media=only.get("_id"),
                count=len(changed),
            )
        return {"items": [store.public_media(item) for item in changed], "skipped": skipped}

    @app.get("/api/capacity")
    def capacity(request: Request) -> dict[str, Any]:
        who = require_admin(request, viewer(request), "Only repository admins can see the storage.")
        return library.capacity(settings, who.db)

    # -------------------------------------------------------------- trash
    @app.get("/api/trash")
    def trash(request: Request) -> dict[str, Any]:
        who = require_write(request, viewer(request))
        return {"items": store.list_trash(settings, who.db), "days": settings.trash_days}

    @app.get("/api/trash/{media_id}/thumb")
    def trash_thumb(request: Request, media_id: str) -> Response:
        who = require_write(request, viewer(request))
        item = who.db.collection(store.TRASH).get(store.check_id(media_id, "media"))
        if item is None:
            raise HTTPException(404, "not in the trash")
        return stream(request, who, item, "thumb")

    @app.post("/api/trash/restore", dependencies=[Depends(csrf)])
    def restore(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, int]:
        who = require_write(request, viewer(request))
        try:
            items = store.restore_media(settings, who.db, payload.get("ids"))
        except GitDbError:
            shared_albums.clear()
            raise
        if items:
            shared_albums.forget(*(str(item.get("album")) for item in items), restored=True)
        record(
            request,
            who,
            "restore_media",
            media=items[0]["_id"] if len(items) == 1 else None,
            count=len(items),
        )
        return {"restored": len(items)}

    @app.post("/api/trash/delete", dependencies=[Depends(csrf)])
    def purge(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, int]:
        who = require_write(request, viewer(request))
        try:
            items = store.purge_media(settings, who.db, payload.get("ids"))
        except GitDbError:
            shared_albums.clear()
            raise
        record(
            request, who, "purge_media", media=items[0]["_id"] if len(items) == 1 else None, count=len(items)
        )
        return {"deleted": len(items)}

    # -------------------------------------------------------- share links
    def require_sharing(request: Request) -> Viewer:
        who = require_admin(request, viewer(request), "Only repository admins can manage share links.")
        if not settings.sharing_enabled:
            raise HTTPException(404, "Share links are switched off.")
        return who

    @app.get("/api/shares")
    def shares(request: Request) -> dict[str, Any]:
        return {"shares": list_shares(require_sharing(request).db)}

    @app.post("/api/albums/{album_id}/shares", dependencies=[Depends(csrf)], status_code=201)
    def share_album(request: Request, album_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Create an expiring link; its secret is only ever part of this response."""
        who = require_sharing(request)
        try:
            share, secret = create_share(who.db, album_id, payload.get("days"), who.login or "")
        except GitDbError:
            shared_albums.clear()
            raise
        shared_albums.forget_index()
        record(request, who, "create_share", album=share["album"], share=share["_id"])
        return {**public_share(share, {}), "link": f"#/shared/{share['_id']}/{secret}"}

    @app.delete("/api/shares/{share_id}", dependencies=[Depends(csrf)])
    def remove_share(request: Request, share_id: str) -> dict[str, bool]:
        who = require_sharing(request)
        try:
            share = revoke_share(who.db, share_id)
        except GitDbError:
            shared_albums.clear()
            raise
        shared_albums.forget(share_id=share["_id"])
        record(request, who, "revoke_share", album=share.get("album"), share=share["_id"])
        return {"ok": True}

    def admit(request: Request, response: Response, share_id: str, shared: SharedAlbum) -> dict[str, Any]:
        response.set_cookie(
            SHARE_COOKIE,
            shared_albums.grant(share_id),
            httponly=True,
            samesite="strict",
            secure=settings.cookie_secure if settings.cookie_secure is not None else is_https(request),
            path=f"/api/shared/{share_id}",
        )
        record(request, None, "open_share", album=shared.album["_id"], share=share_id)
        return shared.public()

    def open_share(
        request: Request, response: Response, share_id: str, secret: str, address: str | None
    ) -> dict[str, Any]:
        """Show a shared album to anyone holding its link."""
        failed = False
        try:
            shared = shared_albums.open(share_id, secret)
        except store.StoreError as exc:
            failed = exc.status == 404
            record(request, None, "share_denied", share=share_id)
            raise
        finally:
            share_throttle.finish(address, failed=failed)
        return admit(request, response, share_id, shared)

    @app.post("/api/shared/{share_id}/open", dependencies=[Depends(csrf)])
    async def open_shared_album(
        request: Request, response: Response, share_id: str, payload: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        secret = payload.get("secret")
        if not isinstance(secret, str) or not secret or len(secret) > 128:
            raise HTTPException(422, "the share link is incomplete")
        address = client_ip(request)
        wait = share_throttle.reserve(address)
        if wait:
            raise HTTPException(
                429, "Too many attempts. Try again later.", headers={"Retry-After": str(wait)}
            )
        # A warm link needs no repository read, so it must not queue behind one.
        try:
            cached = shared_albums.open_cached(share_id, secret)
        except store.StoreError:
            share_throttle.finish(address, failed=True)
            record(request, None, "share_denied", share=share_id)
            raise
        except BaseException:
            share_throttle.finish(address, failed=False)
            raise
        if cached is not None:
            share_throttle.finish(address, failed=False)
            return admit(request, response, share_id, cached)
        try:
            task = share_snapshot_pool.submit(open_share, request, response, share_id, secret, address)
        except BaseException:
            share_throttle.finish(address, failed=False)
            raise

        def finish_cancelled(future: Any) -> None:
            if future.cancelled():
                share_throttle.finish(address, failed=False)

        task.add_done_callback(finish_cancelled)
        return await asyncio.wrap_future(task)

    def shared_item(request: Request, share_id: str, media_id: str) -> tuple[SharedAlbum, dict[str, Any]]:
        shared = shared_albums.granted(share_id, request.cookies.get(SHARE_COOKIE))
        return shared, shared.item(media_id)

    def shared_item_cached(
        request: Request, share_id: str, media_id: str
    ) -> tuple[SharedAlbum, dict[str, Any]] | None:
        shared = shared_albums.granted_cached(share_id, request.cookies.get(SHARE_COOKIE))
        return (shared, shared.item(media_id)) if shared is not None else None

    async def lookup_shared_item(
        request: Request, share_id: str, media_id: str
    ) -> tuple[SharedAlbum, dict[str, Any]]:
        cached = shared_item_cached(request, share_id, media_id)
        if cached is not None:
            return cached
        return await asyncio.get_running_loop().run_in_executor(
            share_snapshot_pool, shared_item, request, share_id, media_id
        )

    @app.get("/api/shared/{share_id}/media/{media_id}/thumb")
    async def shared_thumb(request: Request, share_id: str, media_id: str) -> Response:
        shared, item = await lookup_shared_item(request, share_id, media_id)
        path = store.safe_media_path(settings, item.get("thumb"))
        return await rendered(
            path,
            settings.share_token,
            images.THUMB_SIZE,
            pool=shared_photo_pool,
            ref=shared.revision,
        )

    @app.get("/api/shared/{share_id}/media/{media_id}/view")
    async def shared_view(request: Request, share_id: str, media_id: str) -> Response:
        shared, item = await lookup_shared_item(request, share_id, media_id)
        range_header = request.headers.get("range")
        if not range_header or range_header.replace(" ", "") == "bytes=0-":
            record(
                request, None, "view_shared_media", album=shared.album["_id"], media=media_id, share=share_id
            )
        if item.get("kind") == "video":
            return await clean_video(request, shared, item)
        path = store.safe_media_path(settings, item.get("path"))
        return await rendered(
            path,
            settings.share_token,
            images.PREVIEW_SIZE,
            pool=shared_photo_pool,
            ref=shared.revision,
        )

    # -------------------------------------------------------------- audit
    @app.get("/api/audit")
    def audit(
        request: Request,
        limit: int = 200,
        before: str | None = None,
        event: str | None = None,
        who: str | None = None,
    ) -> dict[str, Any]:
        require_admin(request, viewer(request), "Only repository admins can read the visitor log.")
        events, cursor = audit_log.recent(
            max(1, min(limit, 500)), before=before or None, event=event or None, who=who or None
        )
        return {"enabled": audit_log.enabled, "events": events, "next": cursor}

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # ------------------------------------------------------------- static
    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest() -> FileResponse:
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker() -> FileResponse:
        return FileResponse(
            STATIC / "sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    def apple_touch_icon() -> FileResponse:
        return FileResponse(STATIC / "icons" / "apple-touch-icon.png")

    @app.get("/robots.txt", include_in_schema=False)
    def robots() -> Response:
        return Response(ROBOTS, media_type="text/plain")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(STATIC / "icons" / "icon-192.png", media_type="image/png")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def __getattr__(name: str) -> Any:
    # ``uvicorn pixel.app:app`` builds the app from the environment on first use,
    # so importing this module (e.g. in tests) needs no configuration.
    if name == "app":
        application = create_app()
        globals()["app"] = application
        return application
    raise AttributeError(name)
