"""When a photo or video was taken, read from the file's own metadata.

Only the few bytes involved are parsed, in pure Python: the EXIF block of JPEG,
PNG, WebP, HEIC/HEIF and AVIF photos and the movie header of MP4, QuickTime,
M4V and 3GP videos. Malformed or missing metadata yields ``None``: the date is
a nicety, never a reason to refuse an upload.
"""

from __future__ import annotations

import re
import struct
from datetime import UTC, datetime, timedelta

#: EXIF tags in the TIFF structure: IFD0 and the EXIF sub-IFD.
_EXIF_IFD = 0x8769
_DATE_TIME = 0x0132
_DATE_TIME_ORIGINAL = 0x9003
_DATE_TIME_DIGITIZED = 0x9004
_OFFSET_TIME = 0x9010
_OFFSET_TIME_ORIGINAL = 0x9011
_OFFSET_TIME_DIGITIZED = 0x9012

_EXIF_DATE = re.compile(r"(\d{4})[:-](\d{2})[:-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})")
_UTC_OFFSET = re.compile(r"[+-](\d{2}):(\d{2})")
_MOVIE_EPOCH = datetime(1904, 1, 1, tzinfo=UTC)
_EXIF_HEADER = b"Exif\x00\x00"

#: Bounds on the work done for one file, whatever it contains.
_MAX_STEPS = 100_000
_MAX_ENTRIES = 512
_MAX_ITEMS = 8192
_MAX_EXIF_BYTES = 1024 * 1024

_MOVIES = {"video/mp4", "video/quicktime", "video/x-m4v", "video/3gpp"}
_HEIF = {"image/heic", "image/heif", "image/avif"}


def taken_at(data: bytes, mime: str | None) -> str | None:
    """Return when ``data`` was taken as an ISO 8601 string, or ``None``.

    Photos give the camera's clock time, with its UTC offset when the camera
    recorded one (``2024-07-14T18:32:05+02:00``) and without one otherwise
    (``2024-07-14T18:32:05``). Videos give UTC (``2024-07-14T16:32:05Z``).
    """
    try:
        if mime == "image/jpeg":
            return _exif_date(_jpeg_exif(data))
        if mime == "image/png":
            return _exif_date(_png_exif(data))
        if mime == "image/webp":
            return _exif_date(_webp_exif(data))
        if mime in _HEIF:
            return _exif_date(_heif_exif(data))
        if mime in _MOVIES:
            return _movie_date(data)
    except (struct.error, ValueError, IndexError, OverflowError):
        return None
    return None


# ------------------------------------------------------------- containers
def _without_header(exif: bytes) -> bytes:
    return exif[len(_EXIF_HEADER) :] if exif.startswith(_EXIF_HEADER) else exif


def _jpeg_exif(data: bytes) -> bytes | None:
    position = 2
    for _ in range(_MAX_STEPS):
        if position + 4 > len(data) or data[position] != 0xFF:
            return None
        marker = data[position + 1]
        if marker == 0xFF:  # fill byte
            position += 1
            continue
        if marker in (0xD9, 0xDA):  # end of image, start of scan: no metadata follows
            return None
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # markers without a length
            position += 2
            continue
        (length,) = struct.unpack_from(">H", data, position + 2)
        if length < 2:
            return None
        if marker == 0xE1 and data.startswith(_EXIF_HEADER, position + 4):
            return data[position + 4 + len(_EXIF_HEADER) : position + 2 + length]
        position += 2 + length
    return None


def _png_exif(data: bytes) -> bytes | None:
    position = 8
    for _ in range(_MAX_STEPS):
        if position + 8 > len(data):
            return None
        length, kind = struct.unpack_from(">I4s", data, position)
        if kind == b"eXIf":
            return _without_header(data[position + 8 : position + 8 + min(length, _MAX_EXIF_BYTES)])
        if kind == b"IEND":
            return None
        position += 12 + length
    return None


def _webp_exif(data: bytes) -> bytes | None:
    position = 12
    for _ in range(_MAX_STEPS):
        if position + 8 > len(data):
            return None
        kind, length = struct.unpack_from("<4sI", data, position)
        if kind == b"EXIF":
            return _without_header(data[position + 8 : position + 8 + min(length, _MAX_EXIF_BYTES)])
        position += 8 + length + (length & 1)
    return None


def _boxes(data: bytes, start: int, end: int):
    """Yield ``(type, payload start, payload end)`` for the ISO BMFF boxes in a range."""
    position = start
    for _ in range(_MAX_STEPS):
        if position + 8 > end:
            return
        size, kind = struct.unpack_from(">I4s", data, position)
        header = 8
        if size == 1:
            (size,) = struct.unpack_from(">Q", data, position + 8)
            header = 16
        elif size == 0:
            size = end - position
        if size < header:
            return
        yield kind, position + header, min(position + size, end)
        position += size


def _box(data: bytes, start: int, end: int, wanted: bytes) -> tuple[int, int] | None:
    for kind, payload, payload_end in _boxes(data, start, end):
        if kind == wanted:
            return payload, payload_end
    return None


def _uint(data: bytes, position: int, size: int) -> int:
    if position + size > len(data):
        raise IndexError("truncated box")
    return int.from_bytes(data[position : position + size], "big")


def _heif_exif(data: bytes) -> bytes | None:
    """Read the ``Exif`` item of a HEIF file (HEIC, AVIF): ``meta`` > ``iinf`` + ``iloc``."""
    meta = _box(data, 0, len(data), b"meta")
    if meta is None:
        return None
    start, end = meta[0] + 4, meta[1]  # meta is a full box: skip version and flags
    info = _box(data, start, end, b"iinf")
    locations = _box(data, start, end, b"iloc")
    if info is None or locations is None:
        return None
    item = _exif_item(data, *info)
    if item is None:
        return None
    found = _item_extents(data, *locations, item)
    if found is None:
        return None
    method, extents = found
    if method == 0:  # offsets into the file
        base, limit = 0, len(data)
    elif method == 1:  # offsets into the meta box's idat
        idat = _box(data, start, end, b"idat")
        if idat is None:
            return None
        base, limit = idat
    else:
        return None
    parts: list[bytes] = []
    room = _MAX_EXIF_BYTES
    for offset, length in extents:
        first = base + offset
        last = limit if length == 0 else min(first + length, limit)  # 0: up to the end
        parts.append(data[first : min(last, first + room)])
        room -= len(parts[-1])
        if room <= 0:
            break
    payload = b"".join(parts)
    # The item starts with the offset of the TIFF header (after any "Exif\0\0").
    skip = _uint(payload, 0, 4)
    return payload[4 + skip :]


def _exif_item(data: bytes, start: int, end: int) -> int | None:
    version = data[start]
    position = start + 4 + (2 if version == 0 else 4)
    for kind, payload, _ in _boxes(data, position, end):
        if kind != b"infe" or data[payload] < 2:  # item types arrived in infe version 2
            continue
        size = 2 if data[payload] == 2 else 4
        item = _uint(data, payload + 4, size)
        if data[payload + 4 + size + 2 : payload + 4 + size + 6] == b"Exif":
            return item
    return None


def _item_extents(data: bytes, start: int, end: int, wanted: int) -> tuple[int, list[tuple[int, int]]] | None:
    """Return the construction method and ``(offset, length)`` extents of an ``iloc`` item."""
    version = data[start]
    offset_size, length_size = data[start + 4] >> 4, data[start + 4] & 0x0F
    base_size = data[start + 5] >> 4
    index_size = data[start + 5] & 0x0F if version in (1, 2) else 0
    id_size = 2 if version < 2 else 4
    count = _uint(data, start + 6, id_size)
    position = start + 6 + id_size
    budget = _MAX_ITEMS  # items and extents read in all: sizes of 0 make them free
    for _ in range(count):
        item = _uint(data, position, id_size)
        position += id_size
        method = 0
        if version in (1, 2):
            method = _uint(data, position, 2) & 0x0F
            position += 2
        position += 2  # data reference index
        base = _uint(data, position, base_size)
        position += base_size
        extent_count = _uint(data, position, 2)
        position += 2
        budget -= 1 + extent_count
        if budget < 0:
            return None
        extents = []
        for _ in range(extent_count):
            position += index_size
            offset = _uint(data, position, offset_size)
            length = _uint(data, position + offset_size, length_size)
            position += offset_size + length_size
            extents.append((base + offset, length))
        if item == wanted:
            return method, extents
        if position > end:
            return None
    return None


# ------------------------------------------------------------------ dates
def _exif_date(tiff: bytes | None) -> str | None:
    if not tiff or len(tiff) < 8:
        return None
    endian = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if endian is None or struct.unpack_from(endian + "H", tiff, 2)[0] != 42:
        return None
    main = _ifd(tiff, endian, struct.unpack_from(endian + "I", tiff, 4)[0])
    pointer = main.get(_EXIF_IFD)
    exif = _ifd(tiff, endian, pointer) if isinstance(pointer, int) else {}
    for date, offset in (
        (exif.get(_DATE_TIME_ORIGINAL), exif.get(_OFFSET_TIME_ORIGINAL)),
        (exif.get(_DATE_TIME_DIGITIZED), exif.get(_OFFSET_TIME_DIGITIZED)),
        (main.get(_DATE_TIME), exif.get(_OFFSET_TIME)),
    ):
        moment = _moment(date, offset)
        if moment:
            return moment
    return None


def _ifd(tiff: bytes, endian: str, offset: int) -> dict[int, int | str]:
    """Return the text and single number entries of the IFD at ``offset``."""
    entries: dict[int, int | str] = {}
    if not 8 <= offset <= len(tiff) - 2:
        return entries
    (count,) = struct.unpack_from(endian + "H", tiff, offset)
    for index in range(min(count, _MAX_ENTRIES)):
        entry = offset + 2 + index * 12
        if entry + 12 > len(tiff):
            break
        tag, kind, number = struct.unpack_from(endian + "HHI", tiff, entry)
        if kind == 2:  # ASCII, stored in place when it fits in four bytes
            if number <= 4:
                text = tiff[entry + 8 : entry + 8 + number]
            else:
                (where,) = struct.unpack_from(endian + "I", tiff, entry + 8)
                text = tiff[where : where + min(number, 64)]
            entries[tag] = text.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
        elif kind in (4, 13) and number == 1:  # LONG or IFD (pointers)
            entries[tag] = struct.unpack_from(endian + "I", tiff, entry + 8)[0]
    return entries


def _moment(date: int | str | None, offset: int | str | None) -> str | None:
    if not isinstance(date, str):
        return None
    match = _EXIF_DATE.match(date)
    if not match:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    try:
        moment = datetime(year, month, day, hour, minute, second)
    except ValueError:  # "0000:00:00 00:00:00" and other placeholders
        return None
    if moment.year < 1800:
        return None
    text = moment.isoformat()
    zone = _UTC_OFFSET.fullmatch(offset.strip()) if isinstance(offset, str) else None
    if zone and int(zone[1]) <= 14 and int(zone[2]) < 60:
        text += zone[0]
    return text


def _movie_date(data: bytes) -> str | None:
    """Read the creation time of a movie's header (``moov`` > ``mvhd``), stored in UTC."""
    movie = _box(data, 0, len(data), b"moov")
    header = _box(data, *movie, b"mvhd") if movie else None
    if header is None:
        return None
    start = header[0]
    seconds = _uint(data, start + 4, 8 if data[start] == 1 else 4)
    if not seconds:
        return None
    moment = _MOVIE_EPOCH + timedelta(seconds=seconds)
    # Unset clocks give 1904 or 1970, and Unix times counted from 1904 land before 1970.
    if moment.year < 1971:
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
