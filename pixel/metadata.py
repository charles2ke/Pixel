"""When and where a photo or video was taken, read from the file's own metadata.

Only the few bytes involved are parsed, in pure Python: the EXIF block of JPEG,
PNG, WebP, HEIC/HEIF and AVIF photos and the movie header of MP4, QuickTime,
M4V and 3GP videos. Malformed or missing metadata yields ``None``: the date is
a nicety, never a reason to refuse an upload.

:func:`location_free_patches` does the opposite for videos shown to people
outside the repository: it says which bytes to blank so no location is sent.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta

#: EXIF tags in the TIFF structure: IFD0 and the EXIF sub-IFD.
_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_MODEL = 0x0110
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
        if mime in _MOVIES:
            return _movie_date(data)
        return _exif_date(_exif(data, mime))
    except (struct.error, ValueError, IndexError, OverflowError):
        return None


def camera(data: bytes, mime: str | None) -> str | None:
    """Return the camera model a photo names, or ``None``."""
    try:
        header = _tiff(_exif(data, mime))
    except (struct.error, ValueError, IndexError, OverflowError):
        return None
    model = header[2].get(_MODEL) if header else None
    if not isinstance(model, str):
        return None
    return "".join(ch for ch in model if ch.isprintable()).strip() or None


def location(data: bytes, mime: str | None) -> tuple[float, float] | None:
    """Return the ``(latitude, longitude)`` in a photo's EXIF, or ``None``."""
    try:
        header = _tiff(_exif(data, mime))
        if header is None:
            return None
        tiff, endian, main = header
        pointer = main.get(_GPS_IFD)
        if not isinstance(pointer, int):
            return None
        refs = _ifd(tiff, endian, pointer)
        latitude = _degrees(tiff, endian, pointer, 2)
        longitude = _degrees(tiff, endian, pointer, 4)
    except (struct.error, ValueError, IndexError, OverflowError):
        return None
    if (
        latitude is None
        or longitude is None
        or refs.get(1) not in ("N", "S")
        or refs.get(3) not in ("E", "W")
    ):
        return None
    # Receivers without a fix write zeros.
    if latitude > 90 or longitude > 180 or (latitude == 0 and longitude == 0):
        return None
    return (
        round(-latitude if refs[1] == "S" else latitude, 6),
        round(-longitude if refs[3] == "W" else longitude, 6),
    )


Patch = tuple[int, bytes | int]
_MAX_PATCHES = 4096


def _add_patch(patches: list[Patch], offset: int, replacement: bytes | int) -> bool:
    """Add a bounded patch entry without retaining a payload-sized copy."""
    if len(patches) >= _MAX_PATCHES:
        return False
    patches.append((offset, replacement))
    return True


def location_free_patches(data: bytes, mime: str | None) -> list[Patch] | None:
    """Return patches that drop a video's metadata, sizes unchanged.

    Small replacements are bytes; large erased regions are ``(offset, length)``
    integer ranges so patch lists do not duplicate each region's contents.

    Only the boxes playback needs are kept; user data, metadata and vendor boxes
    become blank ``free`` boxes. ``None`` means the file cannot be cleaned: it is
    damaged, of another format, or carries a telemetry track (GoPro, DJI, ...).
    """
    if mime == "video/webm":
        # WebM metadata is not described by a fixed, safely blankable box layout.
        return None
    if mime not in _MOVIES:
        return None
    patches: list[Patch] = []
    try:
        if not _blank_boxes(data, 0, len(data), _PLAYABLE, patches):
            return None
    except (struct.error, ValueError, IndexError, OverflowError):
        return None
    return patches


def patched(chunks: Iterable[bytes], start: int, patches: list[Patch]) -> Iterator[bytes]:
    """Apply ``patches`` (see :func:`location_free_patches`) to a stream beginning at ``start``."""
    position = start
    for chunk in chunks:
        end = position + len(chunk)
        changed = None
        for offset, replacement in patches:
            length = replacement if isinstance(replacement, int) else len(replacement)
            first, last = max(offset, position), min(offset + length, end)
            if first < last:
                if changed is None:
                    changed = bytearray(chunk)
                if isinstance(replacement, bytes):
                    value = replacement[first - offset : last - offset]
                else:
                    value = bytes(last - first)
                changed[first - position : last - position] = value
        yield bytes(changed) if changed is not None else chunk
        position = end


#: Boxes playback needs, by the box holding them (``None``: kept without looking inside).
_PLAYABLE: dict[bytes, dict | None] = {
    b"ftyp": None,
    b"styp": None,
    b"mdat": None,
    b"moof": {
        b"mfhd": None,
        b"traf": {
            b"tfhd": None,
            b"trun": None,
            b"tfdt": None,
            b"sdtp": None,
            b"sbgp": None,
            b"sgpd": None,
            b"senc": None,
            b"saiz": None,
            b"saio": None,
        },
    },
    b"sidx": None,
    b"mfra": None,
    b"moov": {
        b"mvhd": None,
        b"mvex": None,
        b"iods": None,
        b"trak": {
            b"tkhd": None,
            b"edts": None,
            b"tref": None,
            b"tapt": None,
            b"mdia": {
                b"mdhd": None,
                b"hdlr": None,
                b"minf": {
                    b"vmhd": None,
                    b"smhd": None,
                    b"hmhd": None,
                    b"nmhd": None,
                    b"dinf": {b"dref": None},
                    b"stbl": {
                        b"stsd": None,
                        b"stts": None,
                        b"ctts": None,
                        b"stsc": None,
                        b"stsz": None,
                        b"stz2": None,
                        b"stco": None,
                        b"co64": None,
                        b"stss": None,
                        b"sdtp": None,
                        b"sbgp": None,
                        b"sgpd": None,
                        b"subs": None,
                        b"senc": None,
                        b"saiz": None,
                        b"saio": None,
                    },
                },
            },
        },
    },
}

_VISUAL_SAMPLE_ENTRIES = {
    b"avc1",
    b"avc2",
    b"avc3",
    b"avc4",
    b"hvc1",
    b"hev1",
    b"hev2",
    b"mp4v",
    b"vp08",
    b"vp09",
    b"dvav",
    b"dva1",
    b"apcn",
    b"apch",
    b"apcs",
    b"apco",
    b"ap4h",
    b"ap4x",
    b"jpeg",
}
_AUDIO_SAMPLE_ENTRIES = {
    b"mp4a",
    b"ac-3",
    b"ec-3",
    b"Opus",
    b"alac",
    b"fLaC",
    b"enca",
    b"ac-4",
    b"mlpa",
    b"dtsc",
    b"dtse",
    b"dtsh",
    b"dtsl",
    b"twos",
    b"sowt",
    b"lpcm",
    b"raw ",
    b"samr",
    b"sawb",
    b"ulaw",
    b"alaw",
}
_SAMPLE_ENTRY_BOXES: dict[bytes, dict | None] = {
    kind: None
    for kind in (
        b"avcC",
        b"hvcC",
        b"vvcC",
        b"av1C",
        b"vpcC",
        b"esds",
        b"btrt",
        b"pasp",
        b"colr",
        b"clap",
        b"fiel",
        b"gama",
        b"mdcv",
        b"clli",
        b"ccst",
        b"dac3",
        b"dec3",
        b"dOps",
        b"dfLa",
        b"alac",
        b"chan",
        b"enda",
        b"frma",
        b"schm",
        b"tenc",
    )
}
_SAMPLE_ENTRY_BOXES.update(
    {
        b"sinf": {b"frma": None, b"schm": None, b"schi": {b"tenc": None}},
        b"wave": {b"esds": None, b"frma": None, b"enda": None},
    }
)


def _blank_boxes(
    data: bytes, start: int, end: int, keep: dict[bytes, dict | None], patches: list[Patch]
) -> bool:
    position = start
    for kind, payload, payload_end in _boxes(data, start, end):
        if kind not in keep:
            if not _add_patch(patches, position + 4, b"free"):
                return False
            if not _add_patch(patches, payload, payload_end - payload):
                return False
        elif kind == b"hdlr":
            if (
                payload + 24 > payload_end
                or data[payload : payload + 8] != bytes(8)
                or data[payload + 12 : payload + 24] != bytes(12)
            ):
                return False
            if payload + 24 < payload_end and not _add_patch(
                patches, payload + 24, payload_end - payload - 24
            ):
                return False
        elif kind in (
            b"mvex",
            b"mfra",
            b"edts",
            b"tref",
            b"tapt",
            b"sbgp",
            b"sgpd",
            b"esds",
            b"hvcC",
            b"vvcC",
            b"av1C",
            b"iods",
            b"schm",
            b"dfLa",
        ):
            # These containers and group descriptions have no validated
            # playback-only layout here. Descriptors, codec configurations, scheme and FLAC boxes
            # can include private metadata; do not expose their opaque payloads.
            return False
        elif kind == b"frma" and data[payload:payload_end] in (b"av01", b"dav1", b"vvc1", b"vvi1"):
            return False
        elif kind == b"stsd":
            if not _blank_sample_descriptions(data, payload, payload_end, patches):
                return False
        elif kind == b"dref":
            if not _safe_data_references(data, payload, payload_end):
                return False
        elif kind == b"mvhd":
            version = data[payload] if payload < payload_end else -1
            size = {0: 100, 1: 112}.get(version)
            if size is None or payload_end - payload != size or data[payload + 1 : payload + 4] != bytes(3):
                return False
            shift = 12 if version == 1 else 0
            if data[payload + 26 + shift : payload + 36 + shift] != bytes(10) or data[
                payload + 72 + shift : payload + 96 + shift
            ] != bytes(24):
                return False
        elif kind == b"tkhd":
            version = data[payload] if payload < payload_end else -1
            size = {0: 84, 1: 96}.get(version)
            if size is None or payload_end - payload != size:
                return False
            flags = _uint(data, payload + 1, 3)
            if flags & ~0xF:
                return False
            id_shift = 8 if version == 1 else 0
            duration_shift = 12 if version == 1 else 0
            if (
                data[payload + 16 + id_shift : payload + 20 + id_shift] != bytes(4)
                or data[payload + 24 + duration_shift : payload + 32 + duration_shift] != bytes(8)
                or data[payload + 38 + duration_shift : payload + 40 + duration_shift] != bytes(2)
            ):
                return False
        elif kind == b"mdhd":
            version = data[payload] if payload < payload_end else -1
            size = {0: 24, 1: 36}.get(version)
            if size is None or payload_end - payload != size or data[payload + 1 : payload + 4] != bytes(3):
                return False
            shift = 12 if version == 1 else 0
            if data[payload + 20 + shift] & 0x80 or data[
                payload + 22 + shift : payload + 24 + shift
            ] != bytes(2):
                return False
        elif kind == b"colr" and keep is _SAMPLE_ENTRY_BOXES:
            if data[payload : payload + 4] in (b"prof", b"rICC"):
                if not _add_patch(patches, position + 4, b"free"):
                    return False
                if not _add_patch(patches, payload, payload_end - payload):
                    return False
            elif (data[payload : payload + 4], payload_end - payload) not in ((b"nclx", 11), (b"nclc", 10)):
                return False
        else:
            inner = keep[kind]
            if kind == b"trak" and not _plain_track(data, payload, payload_end):
                return False
            if inner is not None and not _blank_boxes(data, payload, payload_end, inner, patches):
                return False
        position = payload_end
    return position == end


def _blank_sample_descriptions(data: bytes, start: int, end: int, patches: list[Patch]) -> bool:
    """Keep known codec entries and blank unknown child boxes inside sample descriptions."""
    if start + 8 > end:
        return False
    count = _uint(data, start + 4, 4)
    if count > _MAX_ENTRIES:
        return False
    entries = list(_boxes(data, start + 8, end))
    if len(entries) != count or (entries and entries[-1][2] != end) or (not entries and start + 8 != end):
        return False
    for kind, payload, payload_end in entries:
        if kind in _VISUAL_SAMPLE_ENTRIES:
            prefix = 78
        elif kind in _AUDIO_SAMPLE_ENTRIES:
            if payload + 10 > payload_end:
                return False
            version = _uint(data, payload + 8, 2)
            prefix = {0: 28, 1: 44, 2: 64}.get(version, -1)
            if prefix < 0:
                return False
        else:
            return False
        if payload + prefix > payload_end:
            return False
        if kind in _VISUAL_SAMPLE_ENTRIES:
            if not _add_patch(patches, payload + 42, 32):
                return False
        if not _blank_boxes(data, payload + prefix, payload_end, _SAMPLE_ENTRY_BOXES, patches):
            return False
    return True


def _safe_data_references(data: bytes, start: int, end: int) -> bool:
    """Accept only self-contained URL references, never an opaque external path."""
    if start + 8 > end:
        return False
    count = _uint(data, start + 4, 4)
    entries = list(_boxes(data, start + 8, end))
    if count != len(entries) or (entries and entries[-1][2] != end) or (not entries and start + 8 != end):
        return False
    return all(
        kind == b"url " and data[payload : payload + 4] == b"\x00\x00\x00\x01" and payload + 4 == payload_end
        for kind, payload, payload_end in entries
    )


def _plain_track(data: bytes, start: int, end: int) -> bool:
    """Whether a track holds pictures, sound or a time code."""
    media = _box(data, start, end, b"mdia")
    handler = _box(data, *media, b"hdlr") if media else None
    if media is None or handler is None:
        return False
    kind = data[handler[0] + 8 : handler[0] + 12]
    return kind in (b"vide", b"soun", b"tmcd")


# ------------------------------------------------------------- containers
def _exif(data: bytes, mime: str | None) -> bytes | None:
    if mime == "image/jpeg":
        return _jpeg_exif(data)
    if mime == "image/png":
        return _png_exif(data)
    if mime == "image/webp":
        return _webp_exif(data)
    if mime in _HEIF:
        return _heif_exif(data)
    return None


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
        if size < header or position + size > end:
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
def _tiff(tiff: bytes | None) -> tuple[bytes, str, dict[int, int | str]] | None:
    """Return an EXIF block with its byte order and the entries of its first IFD."""
    if not tiff or len(tiff) < 8:
        return None
    endian = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if endian is None or struct.unpack_from(endian + "H", tiff, 2)[0] != 42:
        return None
    return tiff, endian, _ifd(tiff, endian, struct.unpack_from(endian + "I", tiff, 4)[0])


def _degrees(tiff: bytes, endian: str, offset: int, wanted: int) -> float | None:
    """Read the degrees, minutes and seconds (three rationals) of a GPS tag."""
    if not 8 <= offset <= len(tiff) - 2:
        return None
    (count,) = struct.unpack_from(endian + "H", tiff, offset)
    for index in range(min(count, _MAX_ENTRIES)):
        tag, kind, number, where = struct.unpack_from(endian + "HHII", tiff, offset + 2 + index * 12)
        if tag != wanted or kind != 5 or number != 3:
            continue
        parts = struct.unpack_from(endian + "6I", tiff, where)
        if 0 in parts[1::2]:
            return None
        return parts[0] / parts[1] + parts[2] / parts[3] / 60 + parts[4] / parts[5] / 3600
    return None


def _exif_date(block: bytes | None) -> str | None:
    header = _tiff(block)
    if header is None:
        return None
    tiff, endian, main = header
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
