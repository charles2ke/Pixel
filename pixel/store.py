"""Albums and media stored in a GitDb repository.

Layout inside the data repository::

    data/albums/{album_id}.json          GitDb document per album
    data/media/{media_id}.json           GitDb document per photo/video
    data/_index/media/album.json         GitDb index: album id -> media ids
    data/_manifest/{albums,media}.json   GitDb manifests (cheap listing)
    media/{album_id}/{media_id}.{ext}    the original photo or video bytes
    media/{album_id}/{media_id}.thumb.jpg  thumbnail shown in the album grid
    data/trash/{media_id}.json           a deleted photo/video, with pending file cleanup paths
    media/_trash/{media_id}.*            its files
    data/shares/{share_id}.json          an expiring share link (see shares.py)
    data/favourites/{login}.json         what one person marked as favourite (see library.py)
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import threading
from collections.abc import Iterable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from typing import Any

from gitdb import (
    CacheEntry,
    ConflictError,
    GitDb,
    GitDbError,
    NotFoundError,
    ValidationError,
    new_id,
    validate_id,
)

from . import images, metadata
from .config import Settings
from .github import commit_files, create_blob, tree_blobs

ALBUMS = "albums"
MEDIA = "media"
TRASH = "trash"
SHARES = "shares"
#: Folder of deleted files below the media root. Album ids never start with "_".
TRASH_FOLDER = "_trash"
#: Document fields naming a stored file.
FILE_FIELDS = ("path", "thumb")
log = logging.getLogger("pixel.store")

#: Sniffed media type -> (kind, file extension). Anything else is rejected, so
#: nothing that a browser could execute (HTML, SVG, ...) is ever stored.
MEDIA_TYPES: dict[str, tuple[str, str]] = {
    "image/jpeg": ("photo", "jpg"),
    "image/png": ("photo", "png"),
    "image/gif": ("photo", "gif"),
    "image/webp": ("photo", "webp"),
    "image/heic": ("photo", "heic"),
    "image/heif": ("photo", "heif"),
    "image/avif": ("photo", "avif"),
    "video/mp4": ("video", "mp4"),
    "video/quicktime": ("video", "mov"),
    "video/x-m4v": ("video", "m4v"),
    "video/3gpp": ("video", "3gp"),
    "video/webm": ("video", "webm"),
}

#: Photos only some browsers can show; the others get a JPEG made by the server.
PREVIEW_TYPES = {"image/heic", "image/heif"}
THUMB_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_THUMB_BYTES = 2 * 1024 * 1024
MAX_TITLE = 120
MAX_DESCRIPTION = 1000
#: Most photos and videos one bulk request (move, delete, ZIP) may name.
MAX_SELECTION = 500

_HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
_HEIF_BRANDS = {b"mif1", b"msf1"}
_AVIF_BRANDS = {b"avif", b"avis"}

#: GitDb maintains its album index with read-modify-write commits, so writes
#: from this process are serialized to keep index updates from racing.
WRITE_LOCK = threading.Lock()


class _Slot:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


_SLOTS: dict[tuple[str, str], _Slot] = {}
_SLOTS_LOCK = threading.Lock()


@contextlib.contextmanager
def _same_content(folder: str, sha: str) -> Iterator[None]:
    """Serialize uploads of the same bytes to the same folder, and only those."""
    key = (folder, sha)
    with _SLOTS_LOCK:
        slot = _SLOTS.setdefault(key, _Slot())
        slot.users += 1
    try:
        with slot.lock:
            yield
    finally:
        with _SLOTS_LOCK:
            slot.users -= 1
            if not slot.users:
                del _SLOTS[key]


class StoreError(Exception):
    """A request the store refuses, mapped to an HTTP status by the app."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def sniff(data: bytes) -> str | None:
    """Return the media type of ``data`` from its magic bytes, or ``None``."""
    head = data[:32]
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _HEIC_BRANDS:
            return "image/heic"
        if brand in _HEIF_BRANDS:
            return "image/heif"
        if brand in _AVIF_BRANDS:
            return "image/avif"
        if brand == b"qt  ":
            return "video/quicktime"
        if brand == b"M4V ":
            return "video/x-m4v"
        if brand.startswith(b"3g"):
            return "video/3gpp"
        return "video/mp4"
    return None


def clean_text(value: Any, *, limit: int, field: str, required: bool = False, multiline: bool = False) -> str:
    text = value if isinstance(value, str) else ""
    if multiline:
        # Descriptions and captions keep their line breaks (shown with pre-wrap).
        text = re.sub(r"\r\n?", "\n", text).replace("\t", " ")
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    else:
        text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = text.strip()
    if required and not text:
        raise StoreError(f"{field} is required")
    if len(text) > limit:
        raise StoreError(f"{field} must be at most {limit} characters")
    return text


def default_title(filename: str) -> str:
    """The title of a new item, until someone gives it a better one."""
    return filename.rsplit(".", 1)[0][:MAX_TITLE] or filename


def clean_filename(name: str | None) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f\"]", "", base).strip()
    return base[:200] or "upload"


def check_id(value: str, what: str) -> str:
    try:
        return validate_id(value)
    except ValidationError as exc:
        raise StoreError(f"invalid {what} id", 404) from exc


def clean_ids(ids: Any) -> list[str]:
    """Validate a selection of media ids sent by the browser (duplicates dropped)."""
    if not isinstance(ids, list) or not ids:
        raise StoreError("select at least one photo or video")
    if len(ids) > MAX_SELECTION:
        raise StoreError(f"select at most {MAX_SELECTION} photos and videos at a time")
    try:
        return list(dict.fromkeys(validate_id(value) for value in ids))
    except ValidationError as exc:
        raise StoreError("invalid media id") from exc


def open_db(settings: Settings, token: str | None) -> GitDb:
    """Open the data repository with a visitor's token (``None`` = anonymous)."""
    return GitDb(
        settings.repo,
        token=token,
        branch=settings.branch,
        root=settings.data_root,
        api_url=settings.api_url,
        raw_url=settings.raw_url,
        read_only=token is None,
        # Anonymous reads go to raw.githubusercontent.com by branch name, which
        # costs no API quota (GitHub may cache those for a few minutes).
        pin_ref=False,
        concurrency=8,
        indexes={MEDIA: ["album"]},
        manifests=[ALBUMS, MEDIA, TRASH, SHARES],
    )


def safe_media_path(settings: Settings, path: Any) -> str | None:
    """Only serve files below the media root, whatever a document claims."""
    if not isinstance(path, str) or ".." in path.split("/") or "\\" in path:
        return None
    if not path.startswith(settings.media_root + "/"):
        return None
    return path


def media_files(settings: Settings, item: dict[str, Any], action: str = "delete") -> list[str]:
    """Return the stored file paths of ``item``, refusing any outside the media folder."""
    files: list[str] = []
    for field in FILE_FIELDS:
        value = item.get(field)
        if value is None:
            continue
        path = safe_media_path(settings, value)
        if path is None:
            log.warning("Refusing to %s invalid media %s for %s", action, field, item.get("_id"))
            raise StoreError(
                f"stored media {field} is not a valid path inside the media directory; {action} was aborted",
                500,
            )
        files.append(path)
    return files


def _pending_cleanup(settings: Settings, item: dict[str, Any]) -> dict[str, str]:
    """Validate the durable file-cleanup journal attached to a trash record."""
    if "trashed_cleanup" not in item:
        return {}
    pending = item["trashed_cleanup"]
    if not isinstance(pending, dict):
        raise StoreError("stored cleanup metadata is invalid; purge was aborted", 500)
    if any(
        safe_media_path(settings, path) is None
        or not isinstance(sha, str)
        or re.fullmatch(r"[0-9a-f]{40}", sha) is None
        for path, sha in pending.items()
    ):
        raise StoreError("stored cleanup metadata is invalid; purge was aborted", 500)
    return dict(pending)


def refresh(db: GitDb, collection: str) -> None:
    """Let a signed-in session see documents that other sessions changed.

    Every session keeps its own GitDb cache, which reuses a document body for as
    long as its cached blob sha is unchanged. One tree listing refreshes the
    shas of a whole collection: changed documents are then read again while
    unchanged ones still come from the cache. Anonymous visitors read through
    ETag-revalidated requests and need no refresh.
    """
    if db.read_only:
        return
    try:
        listed = tree_blobs(db, db.collection_path(collection))
    except GitDbError as exc:
        log.warning("could not refresh %s: %s", collection, exc)
        return
    for path, sha in listed.items():
        if path.endswith(".json"):
            db.cache.set(path, CacheEntry(sha=sha))


def album_counts(db: GitDb) -> dict[str, int] | None:
    """Return ``{album id: number of items}`` from GitDb's album index.

    GitDb has no public reader for its index files, so this uses the cached,
    revalidated read ``find_by`` performs on the same file. ``None`` means the
    counts are unknown.
    """
    try:
        index, _ = db._read(db.index_path(MEDIA, "album"))
    except (AttributeError, GitDbError) as exc:
        log.warning("could not read the album index: %s", exc)
        return None
    values = index.get("values") if isinstance(index, dict) else None
    if not isinstance(values, dict):
        return {}
    return {str(album_id): len(ids) for album_id, ids in values.items() if isinstance(ids, list)}


def _existing_files(db: GitDb, paths: Iterable[str]) -> dict[str, str]:
    """Return ``{path: blob sha}`` for those of ``paths`` present on the branch."""
    wanted = list(paths)
    found: dict[str, str] = {}
    for folder in sorted({path.rsplit("/", 1)[0] for path in wanted}):
        found.update(tree_blobs(db, folder))
    return {path: found[path] for path in wanted if path in found}


def _describe(items: list[dict[str, Any]]) -> str:
    if len(items) == 1:
        return str(items[0].get("filename") or items[0].get("_id"))
    return f"{len(items)} items"


def _pick(items: list[dict[str, Any]], wanted: list[str]) -> list[dict[str, Any]]:
    """Return the ``wanted`` items of an album, refusing ids that are not in it."""
    by_id = {str(item.get("_id")): item for item in items}
    missing = sum(1 for media_id in wanted if media_id not in by_id)
    if missing:
        noun = "item is" if missing == 1 else "items are"
        raise StoreError(f"{missing} selected {noun} no longer in this album; reload and try again", 409)
    return [by_id[media_id] for media_id in wanted]


def _first_other(items: list[dict[str, Any]], gone: Iterable[str]) -> str | None:
    excluded = set(gone)
    left = [str(item["_id"]) for item in items if str(item.get("_id")) not in excluded]
    return left[0] if left else None


# ----------------------------------------------------------------- albums
def public_album(album: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": album.get("_id"),
        "title": album.get("title", ""),
        "description": album.get("description", ""),
        "cover": album.get("cover"),
        "created_at": album.get("_created_at"),
        "updated_at": album.get("_updated_at"),
    }


def public_media(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("_id"),
        "album": item.get("album"),
        "title": item.get("title", ""),
        "description": item.get("description", ""),
        "filename": item.get("filename", ""),
        "kind": item.get("kind"),
        "mime": item.get("mime"),
        "size": item.get("size"),
        "has_thumb": bool(item.get("thumb")),
        "taken_at": item.get("taken_at"),
        "taken_corrected": "taken_original" in item,
        "camera": item.get("camera"),
        "uploaded_by": item.get("uploaded_by"),
        "created_at": item.get("_created_at"),
    }


def list_albums(db: GitDb) -> list[dict[str, Any]]:
    refresh(db, ALBUMS)
    counts = album_counts(db)
    albums: list[dict[str, Any]] = []
    for album in db.collection(ALBUMS).all():
        public = public_album(album)
        public["count"] = None if counts is None else counts.get(str(public["id"]), 0)
        albums.append(public)
    albums.sort(key=lambda album: album.get("created_at") or "", reverse=True)
    return albums


def get_album(db: GitDb, album_id: str) -> dict[str, Any]:
    album = db.collection(ALBUMS).get(check_id(album_id, "album"))
    if album is None:
        raise StoreError("album not found", 404)
    return album


def album_media(db: GitDb, album_id: str) -> list[dict[str, Any]]:
    refresh(db, MEDIA)
    items = db.collection(MEDIA).find_by("album", album_id)
    items.sort(key=lambda item: str(item.get("_id", "")))
    return items


def memory_date(
    item: dict[str, Any], offset_minutes: int = 0, viewer_zone: tzinfo | None = None
) -> date | None:
    """Return the day a photo or video counts on in memories in the viewer's time zone.

    Camera clock times (with or without the camera's UTC offset) keep the day
    the camera showed. Video times are UTC and the upload time is used for
    items without a date taken; both are moved into the viewer's time zone.
    """
    viewer = viewer_zone or timezone(timedelta(minutes=offset_minutes))
    taken = item.get("taken_at")
    if isinstance(taken, str) and taken:
        try:
            moment = datetime.fromisoformat(taken)
        except ValueError:
            moment = None
        if moment is not None:
            if moment.tzinfo is not None and taken.endswith("Z"):
                moment = moment.astimezone(viewer)
            return moment.date()
    created = item.get("_created_at")
    if isinstance(created, str) and created:
        try:
            moment = datetime.fromisoformat(created)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(viewer).date()
    return None


def memories(
    db: GitDb, today: date, offset_minutes: int = 0, viewer_zone: tzinfo | None = None
) -> list[dict[str, Any]]:
    """Return every photo and video from ``today``'s month in earlier years, oldest first.

    Each item carries ``memory_date``, the day it counts on (see
    :func:`memory_date`), and the title of its album.
    """
    refresh(db, ALBUMS)
    refresh(db, MEDIA)
    titles = {str(album["_id"]): str(album.get("title") or "") for album in db.collection(ALBUMS).all()}
    found: list[tuple[date, str, dict[str, Any]]] = []
    for item in db.collection(MEDIA).all():
        album_id = str(item.get("album"))
        if album_id not in titles:
            continue
        day = memory_date(item, offset_minutes, viewer_zone)
        if day is None or day.month != today.month or day.year >= today.year:
            continue
        public = {**public_media(item), "memory_date": day.isoformat(), "album_title": titles[album_id]}
        found.append((day, str(item.get("_id", "")), public))
    found.sort(key=lambda entry: (entry[0], entry[1]))
    return [public for _, _, public in found]


def create_album(db: GitDb, title: Any, description: Any, actor: str) -> dict[str, Any]:
    document = {
        "title": clean_text(title, limit=MAX_TITLE, field="title", required=True),
        "description": clean_text(description, limit=MAX_DESCRIPTION, field="description", multiline=True),
        "cover": None,
        "created_by": actor,
    }
    with WRITE_LOCK:
        album_id = db.collection(ALBUMS).insert(document, message=f"pixel: create album {document['title']}")
    created = db.collection(ALBUMS).get(album_id)
    return created or {**document, "_id": album_id}


def update_album(db: GitDb, album_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Change any of an album's ``title``, ``description`` and ``cover``."""
    patch: dict[str, Any] = {}
    if "title" in changes:
        patch["title"] = clean_text(changes["title"], limit=MAX_TITLE, field="title", required=True)
    if "description" in changes:
        patch["description"] = clean_text(
            changes["description"], limit=MAX_DESCRIPTION, field="description", multiline=True
        )
    cover = changes.get("cover")
    if cover is not None:
        try:
            cover = validate_id(cover)
        except ValidationError as exc:
            raise StoreError("the cover must be a photo or video in this album") from exc
    with WRITE_LOCK:
        album = get_album(db, album_id)
        if "cover" in changes:
            if cover is not None:
                item = db.collection(MEDIA).get(cover)
                if item is None or item.get("album") != album["_id"]:
                    raise StoreError("the cover must be a photo or video in this album")
            patch["cover"] = cover
        # A missing field and an empty one are the same to visitors.
        patch = {key: value for key, value in patch.items() if (album.get(key) or None) != (value or None)}
        if not patch:
            return album
        title = patch.get("title") or album.get("title") or album["_id"]
        return db.collection(ALBUMS).update(album["_id"], patch, message=f"pixel: edit album {title}")


def delete_album(
    settings: Settings, db: GitDb, album_id: str, *, with_media: bool = False, actor: str = ""
) -> int:
    """Delete an album; ``with_media`` also moves everything in it to the trash.

    Returns how many photos and videos went to the trash along with the album.
    """
    with WRITE_LOCK:
        album = get_album(db, album_id)
        items = album_media(db, album["_id"])
        if items and not with_media:
            raise StoreError("remove the photos and videos first", 409)
        files = [path for item in items for path in media_files(settings, item)]
        title = album.get("title") or album["_id"]
        source_shas: dict[str, str] = {}
        if items:
            trashed, source_shas = _copy_to_trash(settings, db, album, items, actor)
            batch = db.batch(f"pixel: delete album {title} with {_describe(items)}")
            for item, document in zip(items, trashed, strict=True):
                batch.delete(MEDIA, item["_id"])
                batch.put(TRASH, item["_id"], document)
            batch.delete(ALBUMS, album["_id"])
            batch.commit()
        else:
            db.collection(ALBUMS).delete(album["_id"], message=f"pixel: delete album {album_id}")
        # The whole folder goes, including files an interrupted earlier change left behind.
        folder = f"{settings.media_root}/{album['_id']}"
        stale = tree_blobs(db, folder)
        # Item paths are guarded by the hashes copied to the trash. Do not let
        # the broad stale-file cleanup erase a newer replacement at those paths.
        item_files = set(files)
        cleanup = {path: sha for path, sha in stale.items() if path not in item_files}
        cleanup.update(source_shas)
        if cleanup:
            commit_files(
                db,
                {},
                message=f"pixel: delete files of album {title}",
                delete_if_unchanged=cleanup,
            )
    return len(items)


# ------------------------------------------------------------------ media
def get_media(db: GitDb, media_id: str) -> dict[str, Any]:
    item = db.collection(MEDIA).get(check_id(media_id, "media"))
    if item is None:
        raise StoreError("photo or video not found", 404)
    return item


def blob_sha(data: bytes) -> str:
    """Return the sha Git gives a blob holding ``data``, as listed in its trees."""
    digest = hashlib.sha1(b"blob %d\x00" % len(data), usedforsecurity=False)
    digest.update(data)
    return digest.hexdigest()


def _find_copy(db: GitDb, folder: str, album_id: str, sha: str) -> dict[str, Any] | None:
    """Return the album's photo or video whose file is the blob ``sha``, if any."""
    try:
        listed = tree_blobs(db, folder)
    except GitDbError as exc:
        log.warning("could not look for copies in %s: %s", folder, exc)
        return None
    for path in sorted(path for path, found in listed.items() if found == sha):
        try:
            item = db.collection(MEDIA).get(validate_id(path.rsplit("/", 1)[-1].split(".", 1)[0]))
        except (ValidationError, GitDbError):
            continue
        # Thumbnails, and files an interrupted change left behind, are no item's file.
        if item and item.get("album") == album_id and item.get("path") == path:
            return item
    return None


def needs_fallback_thumbnail(data: bytes, thumb: bytes | None) -> bool:
    return sniff(data) in PREVIEW_TYPES and (
        thumb is None or len(thumb) > MAX_THUMB_BYTES or sniff(thumb) not in THUMB_TYPES
    )


def add_media(
    db: GitDb,
    settings: Settings,
    album_id: str,
    *,
    filename: str | None,
    data: bytes,
    thumb: bytes | None,
    actor: str,
) -> tuple[dict[str, Any], bool]:
    """Add a photo or video to an album and return ``(item, created)``.

    Bytes the album already holds are not stored again: the item holding them
    is returned instead, with ``created`` false.
    """
    album = get_album(db, album_id)
    if not data:
        raise StoreError("the file is empty")
    if len(data) > settings.max_upload_bytes:
        raise StoreError("the file is too large", 413)
    mime = sniff(data)
    if mime not in MEDIA_TYPES:
        raise StoreError("only photos and videos can be uploaded", 415)
    kind, extension = MEDIA_TYPES[mime]
    fallback = needs_fallback_thumbnail(data, thumb)
    if thumb is not None:
        if len(thumb) > MAX_THUMB_BYTES or sniff(thumb) not in THUMB_TYPES:
            thumb = None
    if fallback:
        # The uploading browser could not read the photo, so it sent no thumbnail.
        thumb = images.render(data, images.THUMB_SIZE)

    name = clean_filename(filename)
    folder = f"{settings.media_root}/{album['_id']}"
    sha = blob_sha(data)
    # Identical files sent at the same time wait here, so only the first is stored.
    with _same_content(folder, sha):
        existing = _find_copy(db, folder, album["_id"], sha)
        if existing is not None:
            return existing, False

        media_id = new_id()
        path = f"{folder}/{media_id}.{extension}"
        thumb_path = f"{folder}/{media_id}.thumb.jpg" if thumb else None
        files = {path: data}
        if thumb and thumb_path:
            files[thumb_path] = thumb

        document = {
            "album": album["_id"],
            "title": default_title(name),
            "filename": name,
            "kind": kind,
            "mime": mime,
            "size": len(data),
            "path": path,
            "thumb": thumb_path,
            "thumb_mime": sniff(thumb) if thumb else None,
            "taken_at": metadata.taken_at(data, mime),
            "camera": metadata.camera(data, mime),
            "uploaded_by": actor,
        }
        place = metadata.location(data, mime) if settings.map_enabled else None
        if place:
            document["location"] = list(place)
        # Uploading the bytes needs no lock, so parallel uploads overlap here and
        # only the short commit step below is serialized.
        blobs = {target: create_blob(db, content) for target, content in files.items()}
        with WRITE_LOCK:
            album = get_album(db, album_id)  # it may have been deleted during the upload
            refresh(db, MEDIA)
            existing = _find_copy(db, folder, album["_id"], sha)
            if existing is not None:
                return existing, False
            commit_files(
                db, {}, message=f"pixel: upload {name} to {album.get('title', album_id)}", blobs=blobs
            )
            db.collection(MEDIA).insert(document, id=media_id, message=f"pixel: add {kind} {media_id}")
            if not album.get("cover"):
                try:
                    db.collection(ALBUMS).update(album["_id"], {"cover": media_id})
                except (ConflictError, NotFoundError):
                    pass
    return {**document, "_id": media_id}, True


def update_media(db: GitDb, media_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Change a photo or video's ``title`` and/or ``description`` (its caption)."""
    patch: dict[str, Any] = {}
    if "title" in changes:
        patch["title"] = clean_text(changes["title"], limit=MAX_TITLE, field="title", required=True)
    if "description" in changes:
        patch["description"] = clean_text(
            changes["description"], limit=MAX_DESCRIPTION, field="description", multiline=True
        )
    with WRITE_LOCK:
        item = get_media(db, media_id)
        patch = {key: value for key, value in patch.items() if (item.get(key) or "") != value}
        if not patch:
            return item
        return db.collection(MEDIA).update(item["_id"], patch, message=f"pixel: edit {_describe([item])}")


def _copy_to_trash(
    settings: Settings, db: GitDb, album: dict[str, Any] | None, items: list[dict[str, Any]], actor: str
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Copy the files of ``items`` to the trash folder and return their trash documents.

    The copies reuse the existing blobs, so no bytes are uploaded. Files that are
    already missing are skipped: their documents can still be thrown away.
    """
    folder = f"{settings.media_root}/{TRASH_FOLDER}"
    moves = {
        path: f"{folder}/{path.rsplit('/', 1)[1]}" for item in items for path in media_files(settings, item)
    }
    source_shas = _existing_files(db, moves)
    copies = {moves[path]: sha for path, sha in source_shas.items()}
    if copies:
        commit_files(db, {}, message=f"pixel: copy {_describe(items)} to the trash", blobs=copies)
    trashed_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    documents = []
    for item in items:
        document = {**item, "trashed_at": trashed_at, "trashed_by": actor, "trashed_album": album}
        item_paths = media_files(settings, item)
        cleanup = {path: source_shas[path] for path in item_paths if path in source_shas}
        cleanup.update({moves[path]: source_shas[path] for path in item_paths if path in source_shas})
        document["trashed_cleanup"] = cleanup
        for field in FILE_FIELDS:
            if item.get(field) is not None:
                document[field] = moves[item[field]]
        documents.append(document)
    return documents, source_shas


def _remove(
    settings: Settings,
    db: GitDb,
    album: dict[str, Any] | None,
    items: list[dict[str, Any]],
    siblings: list[dict[str, Any]] | None = None,
    actor: str = "",
) -> None:
    """Move ``items`` to the trash: documents (and a stale cover) in one commit, then their files."""
    for item in items:
        media_files(settings, item)
    gone = [str(item["_id"]) for item in items]
    label = _describe(items)
    trashed, source_shas = _copy_to_trash(settings, db, album, items, actor)
    batch = db.batch(f"pixel: remove {label}")
    for item, document in zip(items, trashed, strict=True):
        batch.delete(MEDIA, item["_id"])
        batch.put(TRASH, item["_id"], document)
    if album is not None and album.get("cover") in gone:
        others = siblings if siblings is not None else album_media(db, album["_id"])
        batch.put(ALBUMS, album["_id"], {**album, "cover": _first_other(others, gone)})
    batch.commit()
    if source_shas:
        commit_files(
            db,
            {},
            message=f"pixel: delete files of {label}",
            delete_if_unchanged=source_shas,
        )


def delete_media(settings: Settings, db: GitDb, media_id: str, actor: str = "") -> dict[str, Any]:
    """Move one photo or video to the trash."""
    with WRITE_LOCK:
        item = get_media(db, media_id)
        media_files(settings, item)  # refuse an invalid document before anything is written
        album: dict[str, Any] | None = None
        album_id = item.get("album")
        if isinstance(album_id, str):
            try:
                album = db.collection(ALBUMS).get(validate_id(album_id))
            except ValidationError:
                album = None
        _remove(settings, db, album, [item], actor=actor)
    return item


def delete_media_many(
    settings: Settings, db: GitDb, album_id: str, ids: Any, actor: str = ""
) -> list[dict[str, Any]]:
    """Move a selection of an album's photos and videos to the trash in one go."""
    wanted = clean_ids(ids)
    with WRITE_LOCK:
        album = get_album(db, album_id)
        siblings = album_media(db, album["_id"])
        items = _pick(siblings, wanted)
        _remove(settings, db, album, items, siblings, actor)
    return items


# ------------------------------------------------------------------ trash
def trash_expiry(settings: Settings, item: dict[str, Any]) -> datetime | None:
    """Return when a trashed item is deleted for good (``None`` if it says no valid date)."""
    try:
        trashed_at = datetime.fromisoformat(str(item.get("trashed_at")))
    except ValueError:
        return None
    return trashed_at.replace(tzinfo=trashed_at.tzinfo or UTC) + timedelta(days=settings.trash_days)


def _expired(settings: Settings, item: dict[str, Any], now: datetime) -> bool:
    expiry = trash_expiry(settings, item)
    return expiry is not None and expiry <= now


def trash_items(db: GitDb) -> list[dict[str, Any]]:
    refresh(db, TRASH)
    return list(db.collection(TRASH).all())


def list_trash(settings: Settings, db: GitDb) -> list[dict[str, Any]]:
    """Return what can still be restored, most recently deleted first."""
    now = datetime.now(UTC)
    items = [item for item in trash_items(db) if not _expired(settings, item, now)]
    items.sort(key=lambda item: (str(item.get("trashed_at")), str(item.get("_id"))), reverse=True)
    found = []
    for item in items:
        expiry = trash_expiry(settings, item)
        found.append(
            {
                **public_media(item),
                "album_title": (item.get("trashed_album") or {}).get("title", ""),
                "trashed_at": item.get("trashed_at"),
                "trashed_by": item.get("trashed_by"),
                "deleted_forever_at": expiry.isoformat() if expiry else None,
            }
        )
    return found


def _pick_trash(settings: Settings, db: GitDb, ids: Any) -> list[dict[str, Any]]:
    wanted = clean_ids(ids)
    now = datetime.now(UTC)
    by_id = {str(item["_id"]): item for item in trash_items(db) if not _expired(settings, item, now)}
    if any(media_id not in by_id for media_id in wanted):
        raise StoreError("part of the selection is no longer in the trash; reload and try again", 409)
    return [by_id[media_id] for media_id in wanted]


def restore_media(settings: Settings, db: GitDb, ids: Any) -> list[dict[str, Any]]:
    """Put trashed photos and videos back in their albums, recreating deleted albums."""
    with WRITE_LOCK:
        items = _pick_trash(settings, db, ids)
        refresh(db, ALBUMS)
        moves: dict[str, str] = {}
        by_album: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            album_id = check_id(str(item.get("album")), "album")
            by_album.setdefault(album_id, []).append(item)
            for path in media_files(settings, item, "restore"):
                moves[path] = f"{settings.media_root}/{album_id}/{path.rsplit('/', 1)[1]}"
        existing = _existing_files(db, moves)
        if any(item.get("path") not in existing for item in items):
            raise StoreError("a file of the selection is missing; nothing was restored", 409)
        label = _describe(items)
        copies = {moves[path]: sha for path, sha in existing.items()}
        destination_shas = _existing_files(db, copies)
        overwritten = {path: sha for path, sha in destination_shas.items() if copies[path] != sha}
        if overwritten:
            raise StoreError("a file at the restore destination has changed; nothing was restored", 409)

        prepare = db.batch(f"pixel: prepare restore cleanup {label}")
        for item in items:
            cleanup = _pending_cleanup(settings, item)
            for path in media_files(settings, item, "restore"):
                sha = existing.get(path)
                if sha is not None:
                    cleanup[path] = sha
                    cleanup[moves[path]] = sha
            prepare.put(TRASH, item["_id"], {**item, "trashed_cleanup": cleanup})
        prepare.commit()
        commit_files(
            db,
            {},
            message=f"pixel: copy {label} back from the trash",
            blobs=copies,
            write_if_unchanged={path: destination_shas.get(path) for path in copies},
        )

        batch = db.batch(f"pixel: restore {label}")
        for album_id, members in by_album.items():
            restored = [str(item["_id"]) for item in members]
            album = db.collection(ALBUMS).get(album_id)
            if album is None:
                album = {"title": "Restored", "description": "", **(members[0].get("trashed_album") or {})}
                cover = album.get("cover") if album.get("cover") in restored else min(restored)
                batch.put(ALBUMS, album_id, {**album, "cover": cover})
            elif not album.get("cover"):
                batch.put(ALBUMS, album_id, {**album, "cover": min(restored)})
        for item in items:
            document = {key: value for key, value in item.items() if not key.startswith("trashed_")}
            for field in FILE_FIELDS:
                if item.get(field) is not None:
                    document[field] = moves[item[field]]
            batch.delete(TRASH, item["_id"])
            batch.put(MEDIA, item["_id"], document)
        batch.commit()
        try:
            commit_files(
                db,
                {},
                message=f"pixel: remove restored {label} from the trash",
                delete_if_unchanged=existing,
            )
        except GitDbError as exc:
            # The restore itself is complete; only unreferenced copies stay behind.
            log.warning("restored %s but could not clear the trash copies: %s", label, exc)
    return items


def _purge(settings: Settings, db: GitDb, items: list[dict[str, Any]]) -> None:
    files = [path for item in items for path in media_files(settings, item)]
    label = _describe(items)
    existing = _existing_files(db, files)
    cleanup: dict[str, str] = {}
    for item in items:
        pending = _pending_cleanup(settings, item)
        cleanup.update(pending)
        if "trashed_cleanup" in item:
            if any(path in existing and path not in pending for path in media_files(settings, item)):
                raise StoreError("stored cleanup metadata is incomplete; purge was aborted", 500)
        else:
            for path in media_files(settings, item):
                sha = existing.get(path)
                if sha is None:
                    continue
                cleanup[path] = sha
                album_id = item.get("album")
                if isinstance(album_id, str):
                    try:
                        album_id = validate_id(album_id)
                    except ValidationError:
                        continue
                    source = f"{settings.media_root}/{album_id}/{path.rsplit('/', 1)[1]}"
                    cleanup[source] = sha
    if cleanup:
        commit_files(
            db,
            {},
            message=f"pixel: permanently delete files of {label}",
            delete_if_unchanged=cleanup,
        )
    batch = db.batch(f"pixel: permanently delete {label}")
    for item in items:
        batch.delete(TRASH, item["_id"])
    batch.commit()


def purge_media(settings: Settings, db: GitDb, ids: Any) -> list[dict[str, Any]]:
    """Delete trashed photos and videos for good (Git history keeps their bytes)."""
    with WRITE_LOCK:
        items = _pick_trash(settings, db, ids)
        _purge(settings, db, items)
    return items


def purge_expired(settings: Settings, db: GitDb) -> int:
    """Delete everything for good that has been in the trash for longer than allowed."""
    with WRITE_LOCK:
        now = datetime.now(UTC)
        items = [item for item in trash_items(db) if _expired(settings, item, now)][:MAX_SELECTION]
        if items:
            _purge(settings, db, items)
    return len(items)


def move_media(
    settings: Settings, db: GitDb, album_id: str, ids: Any, target_id: Any
) -> list[dict[str, Any]]:
    """Move a selection of photos and videos, files included, to another album.

    The files are copied to the target folder (existing blobs are reused, so no
    bytes are uploaded again), then every document, the album index and both
    covers change in a single commit, and finally the originals are removed.
    Copies are retained if the metadata commit reports an error because it may
    have succeeded remotely despite a transport failure.
    """
    wanted = clean_ids(ids)
    if not isinstance(target_id, str) or not target_id:
        raise StoreError("choose the album to move to")
    with WRITE_LOCK:
        source = get_album(db, album_id)
        target = get_album(db, target_id)
        if target["_id"] == source["_id"]:
            raise StoreError("choose a different album")
        siblings = album_media(db, source["_id"])
        items = _pick(siblings, wanted)
        folder = f"{settings.media_root}/{target['_id']}"
        moves: dict[str, str] = {}
        for item in items:
            for path in media_files(settings, item, "move"):
                moves[path] = f"{folder}/{path.rsplit('/', 1)[1]}"
        existing = _existing_files(db, moves)
        missing = [path for path in moves if path not in existing]
        if missing:
            log.warning("Refusing to move %d item(s): files missing: %s", len(items), missing)
            raise StoreError(f"{len(missing)} file(s) of the selection are missing; nothing was moved", 409)

        label = _describe(items)
        destination = target.get("title") or target["_id"]
        copies = {moves[path]: sha for path, sha in existing.items()}
        commit_files(db, {}, message=f"pixel: copy {label} to {destination}", blobs=copies)

        moved = [str(item["_id"]) for item in items]
        batch = db.batch(f"pixel: move {label} to {destination}")
        for item in items:
            document = dict(item)
            document["album"] = target["_id"]
            for field in FILE_FIELDS:
                if item.get(field) is not None:
                    document[field] = moves[item[field]]
            batch.put(MEDIA, item["_id"], document)
        if source.get("cover") in moved:
            batch.put(ALBUMS, source["_id"], {**source, "cover": _first_other(siblings, moved)})
        if not target.get("cover"):
            batch.put(ALBUMS, target["_id"], {**target, "cover": min(moved)})
        batch.commit()
        try:
            commit_files(db, {}, sorted(moves), message=f"pixel: remove moved originals of {label}")
        except GitDbError as exc:
            # The move itself is complete; only unreferenced originals stay behind.
            log.warning("moved %s but could not remove the originals: %s", label, exc)
    return items
