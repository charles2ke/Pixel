"""Views across all albums, date corrections, favourites and repository capacity.

Everything here reads the GitDb documents with the visitor's own token, so it
shows exactly what the visitor could also find by opening every album.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gitdb import GitDb

from .config import Settings
from .store import (
    ALBUMS,
    MEDIA,
    WRITE_LOCK,
    StoreError,
    check_id,
    clean_ids,
    get_media,
    memory_date,
    public_media,
    refresh,
    trash_items,
)

FAVOURITES = "favourites"
MAX_QUERY = 200
#: Largest correction, in minutes, one shift may make (about 100 years).
MAX_SHIFT = 100 * 366 * 24 * 60
#: GitHub recommends repositories below 1 GB and strongly recommends below 5 GB.
RECOMMENDED_BYTES = 1024**3
STRONG_LIMIT_BYTES = 5 * 1024**3
#: GitHub rejects single files above 100 MB.
GITHUB_FILE_BYTES = 100 * 1024**2
LARGEST = 10

_UTC_OFFSET = re.compile(r"([+-])(\d{2}):(\d{2})")


def sort_time(item: dict[str, Any]) -> datetime:
    """Return the moment an item is ordered by: when it was taken, else uploaded.

    Clock times without a UTC offset count as UTC, as they do in albums.
    """
    for field in ("taken_at", "_created_at"):
        value = item.get(field)
        if isinstance(value, str) and value:
            try:
                moment = datetime.fromisoformat(value)
                return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
            except (ValueError, OverflowError):
                continue
    return datetime.min.replace(tzinfo=UTC)


def _library(db: GitDb) -> list[tuple[dict[str, Any], str]]:
    """Return ``(item, album title)`` for everything in an album, newest first."""
    refresh(db, ALBUMS)
    refresh(db, MEDIA)
    titles = {str(album["_id"]): str(album.get("title") or "") for album in db.collection(ALBUMS).all()}
    found = [
        (item, titles[str(item.get("album"))])
        for item in db.collection(MEDIA).all()
        if str(item.get("album")) in titles
    ]
    found.sort(key=lambda entry: (sort_time(entry[0]), str(entry[0].get("_id"))), reverse=True)
    return found


def _public(item: dict[str, Any], title: str) -> dict[str, Any]:
    return {**public_media(item), "album_title": title}


def search(
    db: GitDb,
    query: str = "",
    first: date | None = None,
    last: date | None = None,
    offset_minutes: int = 0,
    viewer_zone: tzinfo | None = None,
) -> list[dict[str, Any]]:
    """Return items whose texts contain every word of ``query``, taken between two days."""
    words = query.casefold().split()
    found = []
    for item, title in _library(db):
        fields = (item.get("title"), item.get("description"), item.get("filename"), item.get("camera"), title)
        text = "\n".join(str(field) for field in fields if field).casefold()
        if not all(word in text for word in words):
            continue
        if first or last:
            day = memory_date(item, offset_minutes, viewer_zone)
            if day is None or (first and day < first) or (last and day > last):
                continue
        found.append(_public(item, title))
    return found


def timeline(db: GitDb) -> list[dict[str, Any]]:
    """Return everything in every album, newest first."""
    return [_public(item, title) for item, title in _library(db)]


def places(db: GitDb) -> list[dict[str, Any]]:
    """Return the items whose location is known, with their coordinates."""
    found = []
    for item, title in _library(db):
        place = item.get("location")
        if (
            isinstance(place, list)
            and len(place) == 2
            and all(isinstance(value, int | float) for value in place)
            and abs(place[0]) <= 90
            and abs(place[1]) <= 180
        ):
            found.append({**_public(item, title), "latitude": place[0], "longitude": place[1]})
    return found


# ------------------------------------------------------------------ dates
def _zone(value: Any) -> tzinfo:
    match = _UTC_OFFSET.fullmatch(value) if isinstance(value, str) else None
    if match:
        minutes = int(match[2]) * 60 + int(match[3])
        if minutes <= 14 * 60 and int(match[3]) < 60:
            return timezone(timedelta(minutes=-minutes if match[1] == "-" else minutes))
    elif isinstance(value, str) and value:
        try:
            return ZoneInfo(value)
        except (ValueError, OSError, ZoneInfoNotFoundError):
            pass
    raise StoreError("the time zone must be a UTC offset like +02:00 or a name like Europe/Paris")


def correct_dates(db: GitDb, ids: Any, changes: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Correct when photos and videos were taken; returns ``(changed items, skipped)``.

    ``taken_at`` sets the clock time, ``shift_minutes`` moves it, ``timezone``
    says in which zone the clock was (keeping the time it showed) and ``reset``
    returns to what the file says. Only documents change, never the files. Items
    without a date taken are skipped when there is no time to shift. A request
    repeated with the same ``change_id`` (its answer got lost) is not applied to
    an item twice.
    """
    wanted = clean_ids(ids)
    reset = changes.get("reset") is True
    exact: datetime | None = None
    if changes.get("taken_at") is not None:
        try:
            exact = datetime.fromisoformat(str(changes["taken_at"]))
        except ValueError as exc:
            raise StoreError("the date must look like 2024-07-14T18:30") from exc
        if exact.tzinfo is not None or exact.year < 1800:
            raise StoreError("the date must be a clock time after 1800, without a time zone")
    shift = changes.get("shift_minutes")
    if shift is not None and (
        not isinstance(shift, int) or isinstance(shift, bool) or abs(shift) > MAX_SHIFT
    ):
        raise StoreError("the shift must be a whole number of minutes")
    zone = _zone(changes["timezone"]) if changes.get("timezone") else None
    if not reset and exact is None and not shift and zone is None:
        raise StoreError("nothing to change")
    change_id = changes.get("change_id")
    if change_id is not None and not (isinstance(change_id, str) and re.fullmatch("[0-9a-f]{32}", change_id)):
        raise StoreError("the change id must be 32 hexadecimal digits")

    with WRITE_LOCK:
        refresh(db, MEDIA)
        items = [get_media(db, media_id) for media_id in wanted]
        batch = db.batch(f"pixel: correct the date of {len(items)} item(s)")
        changed: list[dict[str, Any]] = []
        skipped = 0
        pending = False
        for item in items:
            applied = dict(item.get("date_changes", {}))
            previous = item.get("date_change")
            if previous is not None and previous not in applied:
                applied[previous] = "changed"
            if change_id is not None and change_id in applied:
                if applied[change_id] == "changed":
                    changed.append(item)
                elif applied[change_id] == "skipped":
                    skipped += 1
                continue
            document = dict(item)
            if reset:
                if "taken_original" in document:
                    document["taken_at"] = document.pop("taken_original")
            else:
                moment = exact
                if moment is None:
                    try:
                        moment = datetime.fromisoformat(str(item.get("taken_at")))
                    except ValueError:
                        skipped += 1
                        if change_id is not None:
                            document["date_changes"] = {**applied, change_id: "skipped"}
                            document.pop("date_change", None)
                            batch.put(MEDIA, item["_id"], document)
                            pending = True
                        continue
                utc_video = exact is None and zone is None and str(item.get("taken_at")).endswith("Z")
                try:
                    moment += timedelta(minutes=shift or 0)
                    if zone is not None:
                        offset = moment.replace(tzinfo=zone).utcoffset()
                        # Historical offsets can include seconds, which clocks never show.
                        minutes = round((offset or timedelta()).total_seconds() / 60)
                        moment = moment.replace(tzinfo=timezone(timedelta(minutes=minutes)))
                    moment.replace(tzinfo=moment.tzinfo or UTC).astimezone(UTC)
                except OverflowError as exc:
                    raise StoreError("the corrected date is out of range") from exc
                if moment.year < 1800:
                    raise StoreError("the corrected date is out of range")
                document.setdefault("taken_original", item.get("taken_at"))
                text = moment.replace(microsecond=0).isoformat()
                document["taken_at"] = text.replace("+00:00", "Z") if utc_video else text
            modified = document != item
            if modified:
                changed.append(document)
            if change_id is not None:
                document["date_changes"] = {**applied, change_id: "changed" if modified else "unchanged"}
                document.pop("date_change", None)
            if document != item:
                batch.put(MEDIA, item["_id"], document)
                pending = True
        if pending:
            batch.commit()
    return changed, skipped


# ------------------------------------------------------------- favourites
def favourite_ids(db: GitDb, login: str) -> list[str]:
    """Return the IDs marked as favourites by ``login`` without scanning the library."""
    document = db.collection(FAVOURITES).get(check_id(login.lower(), "user"), fresh=True)
    ids = document.get("media") if document else None
    return [str(value) for value in ids] if isinstance(ids, list) else []


def favourites(db: GitDb, login: str) -> list[dict[str, Any]]:
    """Return what ``login`` marked as favourite, newest first."""
    marked = set(favourite_ids(db, login))
    return (
        [_public(item, title) for item, title in _library(db) if item.get("_id") in marked] if marked else []
    )


def set_favourite(db: GitDb, login: str, media_id: str, marked: bool) -> dict[str, Any]:
    """Mark or unmark a photo or video as a favourite of ``login``."""
    with WRITE_LOCK:
        item = get_media(db, media_id)
        ids = favourite_ids(db, login)
        if marked != (item["_id"] in ids):
            ids = [*ids, item["_id"]] if marked else [value for value in ids if value != item["_id"]]
            batch = db.batch(f"pixel: {'mark' if marked else 'unmark'} a favourite of {login}")
            batch.put(FAVOURITES, login.lower(), {"login": login, "media": ids})
            batch.commit()
    return item


# --------------------------------------------------------------- capacity
def capacity(settings: Settings, db: GitDb) -> dict[str, Any]:
    """Describe how full the data repository is and what takes the space."""
    payload = db.client.get_json(f"/repos/{settings.repo}")
    kilobytes = payload.get("size")
    repository = kilobytes * 1024 if isinstance(kilobytes, int) else None

    def size(item: dict[str, Any]) -> int:
        return item["size"] if isinstance(item.get("size"), int) else 0

    entries = _library(db)
    albums: dict[str, dict[str, Any]] = {}
    for item, title in entries:
        entry = albums.setdefault(
            item["album"], {"id": item["album"], "title": title, "count": 0, "bytes": 0}
        )
        entry["count"] += 1
        entry["bytes"] += size(item)
    stored = sum(size(item) for item, _ in entries)
    trash = trash_items(db)
    trashed = sum(size(item) for item in trash)
    # GitHub updates its figure with a delay, so recent uploads may only show in ours.
    used = max(repository or 0, stored + trashed)
    level = "ok" if used < RECOMMENDED_BYTES else "warning" if used < STRONG_LIMIT_BYTES else "critical"
    largest = sorted(entries, key=lambda entry: size(entry[0]), reverse=True)[:LARGEST]
    return {
        "repository_bytes": repository,
        "media_bytes": stored,
        "media_count": len(entries),
        "trash_bytes": trashed,
        "trash_count": len(trash),
        "used_bytes": used,
        "recommended_bytes": RECOMMENDED_BYTES,
        "limit_bytes": STRONG_LIMIT_BYTES,
        "headroom_bytes": max(0, STRONG_LIMIT_BYTES - used),
        "level": level,
        "max_upload_bytes": settings.max_upload_bytes,
        "github_file_bytes": GITHUB_FILE_BYTES,
        "albums": sorted(albums.values(), key=lambda album: album["bytes"], reverse=True)[:LARGEST],
        "files": [_public(item, title) for item, title in largest],
    }
