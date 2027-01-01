"""Browser-safe JPEG renderings of photos, free of the original's metadata.

Used for photos some browsers cannot show (HEIC/HEIF) and for everything seen
through a share link: re-encoding the pixels leaves EXIF, and with it the
location, behind.
"""

from __future__ import annotations

import io
import threading

from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

register_heif_opener()

PREVIEW_SIZE = 2560
THUMB_SIZE = 640
#: Refuse to decode anything larger, whatever its compressed size.
MAX_PIXELS = 120_000_000
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "HEIF", "AVIF")
#: Decoding takes a lot of memory, so only a few photos are rendered at a time.
RENDER_SLOTS = threading.BoundedSemaphore(2)
_SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
_SRGB_BYTES = _SRGB.tobytes()


def render(data: bytes, size: int = PREVIEW_SIZE) -> bytes | None:
    """Return ``data`` as an upright JPEG of at most ``size`` pixels a side, or ``None``."""
    with RENDER_SLOTS:
        try:
            with Image.open(io.BytesIO(data), formats=_FORMATS) as image:
                if image.width * image.height > MAX_PIXELS:
                    return None
                image.draft("RGB", (size, size))  # JPEG only: decode at a reduced scale
                profile = image.info.get("icc_profile")
                upright = ImageOps.exif_transpose(image)
                upright.thumbnail((size, size))
                if profile:
                    alpha = None
                    if upright.mode == "LA":
                        alpha = upright.getchannel("A")
                        upright = upright.getchannel("L")
                    elif upright.mode not in ("RGB", "RGBA", "CMYK", "L"):
                        upright = upright.convert(
                            "RGBA" if upright.mode == "PA" or "transparency" in upright.info else "RGB"
                        )
                    elif upright.mode == "RGB" and "transparency" in upright.info:
                        upright = upright.convert("RGBA")
                    upright = ImageCms.profileToProfile(
                        upright,
                        ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                        _SRGB,
                        outputMode="RGBA" if upright.mode == "RGBA" else "RGB",
                    )
                    if alpha is not None:
                        upright.putalpha(alpha)
                if upright.mode in ("RGBA", "LA", "PA") or "transparency" in upright.info:
                    upright = upright.convert("RGBA")
                    canvas = Image.new("RGB", upright.size, "white")
                    canvas.paste(upright, mask=upright.getchannel("A"))
                    upright = canvas
                output = io.BytesIO()
                clean = Image.new("RGB", upright.size)
                clean.paste(upright.convert("RGB"))
                clean.save(output, "JPEG", quality=88, icc_profile=_SRGB_BYTES)
                return output.getvalue()
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            OSError,
            ValueError,
            SyntaxError,
            EOFError,
            RuntimeError,
            ImageCms.PyCMSError,
        ):
            return None
