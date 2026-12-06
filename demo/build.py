"""Build the demo of Pixel that GitHub Pages publishes.

GitHub Pages only serves files, so the demo is Pixel's own front end
(``pixel/static``) with ``demo/demo.js`` standing in for the server: it answers
the front end's ``/api`` requests inside the browser, starting from sample
albums whose photos are drawn here. Nothing leaves the browser, and changes
last until the page is reloaded.

    pip install pillow
    python demo/build.py [OUT]      # writes the site to OUT (default: _site)
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import re
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
STATIC = HERE.parent / "pixel" / "static"
REPO = "pixel-demo/photos"
LANDSCAPE = (1440, 960)
PORTRAIT = (960, 1440)
THUMB = 480  # the longest side of a thumbnail, as the browser makes them on upload
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32, as in GitDb's ids

Color = tuple[int, int, int]
Size = tuple[int, int]
Points = list[tuple[float, float]]
Painter = Callable[[random.Random, Size, dict[str, Any]], Image.Image]


# ----------------------------------------------------------------- painting
def mix(a: Color, b: Color, t: float) -> Color:
    return (round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t), round(a[2] + (b[2] - a[2]) * t))


def gradient(size: Size, stops: list[tuple[float, Color]]) -> Image.Image:
    """A vertical gradient through ``stops``: (0 at the top to 1 at the bottom, color)."""
    column = Image.new("RGB", (1, size[1]))
    for y in range(size[1]):
        t = y / (size[1] - 1)
        color = stops[-1][1]
        for (start, low), (end, high) in zip(stops, stops[1:], strict=False):
            if t <= end:
                color = mix(low, high, (t - start) / (end - start) if end > start else 1)
                break
        column.putpixel((0, y), color)
    return column.resize(size, Image.Resampling.NEAREST)


def fade(size: Size, start: int, end: int) -> Image.Image:
    """A mask going from ``start`` at the top to ``end`` at the bottom."""
    column = Image.new("L", (1, size[1]))
    for y in range(size[1]):
        column.putpixel((0, y), round(start + (end - start) * y / max(1, size[1] - 1)))
    return column.resize(size, Image.Resampling.NEAREST)


def shape(size: Size, draw: Callable[[ImageDraw.ImageDraw, int], None], scale: int = 3) -> Image.Image:
    """An anti-aliased mask: drawn ``scale`` times larger, then reduced."""
    big = Image.new("L", (size[0] * scale, size[1] * scale), 0)
    draw(ImageDraw.Draw(big), scale)
    return big.reduce(scale)


def polygon(size: Size, points: Points) -> Image.Image:
    return shape(size, lambda d, s: d.polygon([(x * s, y * s) for x, y in points], fill=255))


def fill(image: Image.Image, color: Color, mask: Image.Image) -> None:
    image.paste(color, (0, 0, *image.size), mask)


def glow(image: Image.Image, center: tuple[float, float], radius: int, color: Color, strength: float) -> None:
    """Light up a soft halo around ``center``."""
    halo = Image.radial_gradient("L").resize((radius * 2, radius * 2), Image.Resampling.BILINEAR)
    # radial_gradient reaches 181 at the middle of each side (and 255 in the corners)
    halo = halo.point(lambda v: round(255 * strength * max(0.0, 1 - v / 180) ** 2.2))
    mask = Image.new("L", image.size, 0)
    mask.paste(halo, (round(center[0]) - radius, round(center[1]) - radius))
    light = Image.composite(Image.new("RGB", image.size, color), Image.new("RGB", image.size), mask)
    image.paste(ImageChops.screen(image, light))


def disc(image: Image.Image, center: tuple[float, float], radius: float, color: Color) -> None:
    x, y = center
    box = [x - radius, y - radius, x + radius, y + radius]
    fill(image, color, shape(image.size, lambda d, s: d.ellipse([v * s for v in box], fill=255)))


def stars(image: Image.Image, rng: random.Random, count: int, bottom: float, band: bool = False) -> None:
    """Scatter stars above ``bottom``; ``band`` gathers a milky way across the sky."""
    width = image.width

    def place(index: int) -> tuple[float, float]:
        if band and index % 2:
            t = rng.random()
            return t * width, (0.1 + 0.5 * t) * bottom + rng.gauss(0, bottom * 0.06)
        return rng.random() * width, rng.random() ** 1.4 * bottom

    if band:
        haze = Image.new("L", (width // 8, round(bottom) // 8), 0)
        draw = ImageDraw.Draw(haze)
        for _ in range(1200):
            t = rng.random()
            draw.point(
                (t * haze.width, (0.1 + 0.5 * t) * haze.height + rng.gauss(0, haze.height * 0.07)), fill=110
            )
        haze = haze.filter(ImageFilter.GaussianBlur(5)).resize(
            (width, round(bottom)), Image.Resampling.BICUBIC
        )
        mask = Image.new("L", image.size, 0)
        mask.paste(haze, (0, 0))
        fill(image, (170, 180, 220), mask)
    draw = ImageDraw.Draw(image)
    for index in range(count):
        x, y = place(index)
        if not (0 <= x < width and 0 <= y < bottom):
            continue
        level = rng.random() ** 3
        color = mix(image.getpixel((int(x), int(y))), (255, 250, 240), 0.3 + 0.7 * level)
        if level > 0.75:
            draw.ellipse([x - 1.3, y - 1.3, x + 1.3, y + 1.3], fill=color)
        else:
            draw.point((x, y), fill=color)


def puffs(
    image: Image.Image, rng: random.Random, color: Color, area: tuple[float, ...], count: int, alpha: int
) -> None:
    """Soft cloud or mist: blurred ellipses inside ``area`` (left, top, right, bottom)."""
    left, top, right, bottom = area
    small = Image.new("L", (image.width // 4, image.height // 4), 0)
    draw = ImageDraw.Draw(small)
    for _ in range(count):
        x, y = rng.uniform(left, right) / 4, rng.uniform(top, bottom) / 4
        rx, ry = rng.uniform(30, 80), rng.uniform(8, 20)
        draw.ellipse([x - rx, y - ry, x + rx, y + ry], fill=alpha)
    fill(image, color, small.filter(ImageFilter.GaussianBlur(6)).resize(image.size, Image.Resampling.BICUBIC))


def ridge_line(
    rng: random.Random,
    width: int,
    low: float,
    high: float,
    rough: float,
    peak: tuple[float, float] | None = None,
) -> Points:
    """A ridge by midpoint displacement, between ``low`` (valleys) and ``high`` (peaks).

    ``peak`` raises one summit: where it is (0 to 1 across) and how much it stands out.
    """
    count = 256
    heights = [0.0] * (count + 1)
    heights[0], heights[count] = rng.uniform(-1, 1), rng.uniform(-1, 1)
    step, spread = count, 1.0
    while step > 1:
        half = step // 2
        for i in range(half, count, step):
            heights[i] = (heights[i - half] + heights[i + half]) / 2 + rng.uniform(-spread, spread)
        step, spread = half, spread * rough
    if peak is not None:
        where, weight = peak
        heights = [h + weight * max(0.0, 1 - abs(i / count - where) * 2.5) for i, h in enumerate(heights)]
    bottom, top = min(heights), max(heights)
    return [
        (width * i / count, low + (high - low) * (h - bottom) / (top - bottom)) for i, h in enumerate(heights)
    ]


def height_at(points: Points, x: float) -> float:
    step = points[1][0] - points[0][0]
    i = max(0, min(len(points) - 2, int(x / step)))
    (x0, y0), (x1, y1) = points[i], points[i + 1]
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def ridge(
    image: Image.Image,
    rng: random.Random,
    low: float,
    high: float,
    colors: tuple[Color, Color],
    rough: float = 0.45,
    snow: tuple[float, Color, Color] | None = None,
    peak: tuple[float, float] | None = None,
) -> Points:
    """Hills or mountains from a ridge down to the bottom of the picture.

    ``snow`` covers what rises above a snow line: (snow line, color on top, color lower down).
    """
    width, height = image.size
    points = ridge_line(rng, width, low, high, rough, peak)
    mask = polygon(image.size, [*points, (width, height), (0, height)])
    image.paste(
        gradient(image.size, [(0, colors[0]), (high / height, colors[0]), (1, colors[1])]), (0, 0), mask
    )
    if snow is not None:
        line, top, lower = snow
        # snow reaches down from the ridge, unevenly: deeper below the high peaks, in streaks
        reach = ridge_line(rng, width, 0.35, 1.5, 0.6)
        edge = [(x, y + max(0.0, line - y) * k) for (x, y), (_, k) in zip(points, reach, strict=True)]
        cover = polygon(image.size, [*points, *reversed(edge)])
        image.paste(
            gradient(image.size, [(0, top), (high / height, top), (line / height, lower), (1, lower)]),
            (0, 0),
            cover,
        )
    return points


def spruces(
    image: Image.Image,
    rng: random.Random,
    ground: Callable[[float], float],
    color: Color,
    count: int,
    tall: tuple[float, float],
) -> None:
    """Spruce silhouettes standing on ``ground(x)``."""
    outlines = []
    for _ in range(count):
        x = rng.random() * image.width
        base, size = ground(x), rng.uniform(*tall)
        right, left = [], []
        for tier in range(1, 8):
            y = base - size + size * 0.92 * tier / 7
            reach = size * 0.2 * (tier / 7) ** 0.85 * rng.uniform(0.8, 1.15)
            right += [(x + reach, y), (x + reach * 0.3, y - size * 0.035)]
            left += [(x - reach, y), (x - reach * 0.3, y - size * 0.035)]
        trunk = size * 0.03
        outlines.append(
            [(x, base - size), *right[:-1], (x + trunk, base), (x - trunk, base), *reversed(left[:-1])]
        )

    def draw(canvas: ImageDraw.ImageDraw, scale: int) -> None:
        for outline in outlines:
            canvas.polygon([(x * scale, y * scale) for x, y in outline], fill=255)

    fill(image, color, shape(image.size, draw))


def water(
    image: Image.Image,
    rng: random.Random,
    horizon: int,
    tint: Color,
    glitter: tuple[float, Color] | None = None,
) -> None:
    """Everything above ``horizon`` mirrored in rippling water below it."""
    width, height = image.size
    depth = height - horizon
    above = image.crop((0, max(0, horizon - depth), width, horizon)).transpose(
        Image.Transpose.FLIP_TOP_BOTTOM
    )
    mirror = above.resize((width // 12, depth), Image.Resampling.BILINEAR).resize(
        (width, depth), Image.Resampling.BICUBIC
    )
    mirror = Image.composite(Image.new("RGB", mirror.size, tint), mirror, fade(mirror.size, 60, 170))
    ripples = Image.new("RGBA", mirror.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(ripples)
    for _ in range(depth * 2):
        y = depth * rng.random() ** 1.5
        length = rng.uniform(30, 240) * (0.3 + y / depth)
        x = rng.uniform(-length, width)
        shade = (255, 255, 255, 24) if rng.random() < 0.5 else (0, 0, 0, 32)
        draw.line([(x, y), (x + length, y)], fill=shade, width=1 if y < depth * 0.3 else 2)
    if glitter is not None:
        centre, color = glitter
        for _ in range(depth * 3):
            y = depth * rng.random() ** 1.2
            x = centre * width + rng.gauss(0, 10 + y * 0.3)
            length = rng.uniform(4, 14) * (0.5 + 2 * y / depth)
            draw.line(
                [(x - length / 2, y), (x + length / 2, y)],
                fill=(*color, rng.randint(80, 220)),
                width=1 if y < depth * 0.3 else 2,
            )
    image.paste(Image.alpha_composite(mirror.convert("RGBA"), ripples).convert("RGB"), (0, horizon))


def dock(image: Image.Image, color: Color) -> None:
    """A wooden jetty running out from the bottom of the picture."""
    width, height = image.size
    far = height * 0.8
    boards = Image.new("RGB", image.size, color)
    draw = ImageDraw.Draw(boards)
    y, gap = far + 3.0, 3.0
    while y < height:
        draw.line([(0, y), (width, y)], fill=mix(color, (0, 0, 0), 0.6), width=1 if gap < 14 else 2)
        y, gap = y + gap, gap * 1.2
    corners = [(width * 0.34, height), (width * 0.455, far), (width * 0.545, far), (width * 0.66, height)]
    image.paste(boards, (0, 0), polygon(image.size, corners))
    posts = ImageDraw.Draw(image)
    for left in (0.456, 0.538):
        posts.rectangle(
            [width * left, far - height * 0.014, width * (left + 0.006), far + height * 0.02], fill=color
        )


def skyline(
    image: Image.Image,
    rng: random.Random,
    base: float,
    tall: tuple[float, float],
    color: Color,
    lit: float,
    lights: Image.Image,
) -> None:
    """A row of buildings standing on ``base``; their lit windows are drawn on ``lights``."""
    width = image.width
    draw, bright = ImageDraw.Draw(image), ImageDraw.Draw(lights)
    warm = [(255, 214, 140), (255, 196, 120), (255, 236, 190), (210, 228, 255), (255, 180, 100)]
    x = -rng.uniform(0, 40)
    while x < width:
        wide, top = rng.uniform(44, 130), base - rng.uniform(*tall)
        body = mix(color, (0, 0, 0), rng.uniform(0, 0.3))
        roof = rng.random()
        for canvas, paint in ((draw, body), (bright, (0, 0, 0))):  # the building hides the lights behind it
            canvas.rectangle([x, top, x + wide, base], fill=paint)
            if roof < 0.2:
                canvas.rectangle(
                    [x + wide * 0.25, top - (base - top) * 0.1, x + wide * 0.75, top], fill=paint
                )
            elif roof < 0.3:
                canvas.polygon([(x, top), (x + wide / 2, top - wide * 0.35), (x + wide, top)], fill=paint)
        if 0.3 <= roof < 0.45:
            mast = top - rng.uniform(20, 70)
            draw.line([(x + wide / 2, top), (x + wide / 2, mast)], fill=body, width=3)
            bright.ellipse([x + wide / 2 - 2, mast - 2, x + wide / 2 + 2, mast + 2], fill=(255, 70, 60))
        (cell_w, cell_h), gap = rng.choice([(7, 11), (9, 13), (6, 9)]), rng.choice([5, 6, 7])
        wy = top + 10
        while wy + cell_h < base - 6:
            wx = x + 7
            while wx + cell_w < x + wide - 6:
                window = [wx, wy, wx + cell_w, wy + cell_h]
                if rng.random() < lit:
                    bright.rectangle(window, fill=mix(rng.choice(warm), (0, 0, 0), rng.uniform(0, 0.45)))
                else:
                    draw.rectangle(window, fill=mix(body, (120, 140, 170), 0.12))
                wx += cell_w + gap
            wy += cell_h + gap
        x += wide + rng.uniform(-8, 10)


def vignette(image: Image.Image, strength: float = 0.3) -> None:
    shade = Image.radial_gradient("L").resize(image.size, Image.Resampling.BILINEAR)
    shade = shade.point(lambda v: round(255 * (1 - strength * min(1.0, v / 255) ** 2)))
    image.paste(ImageChops.multiply(image, Image.merge("RGB", (shade, shade, shade))))


# ------------------------------------------------------------------- scenes
def lake(rng: random.Random, size: Size, scene: dict[str, Any]) -> Image.Image:
    width, height = size
    horizon = round(height * scene["horizon"])
    image = gradient(size, scene["sky"])
    if scene.get("stars"):
        stars(image, rng, scene["stars"], horizon)
    sun = scene.get("sun")
    if sun:
        x, y, radius, color = sun
        glow(image, (x * width, y * height), round(width * 0.45), color, 0.75)
        disc(image, (x * width, y * height), radius, mix(color, (255, 255, 255), 0.6))
    if scene.get("clouds"):
        puffs(image, rng, scene["clouds"], (0, height * 0.05, width, horizon - height * 0.22), 18, 170)
    for rise, color in scene["hills"]:
        ridge(image, rng, horizon, horizon - rise * height, (color, color), rough=0.4)
    spruces(image, rng, lambda x: horizon + 2, scene["trees"], 70, (height * 0.025, height * 0.08))
    water(image, rng, horizon, scene["water"], (sun[0], mix(sun[3], (255, 255, 255), 0.4)) if sun else None)
    if scene.get("dock"):
        dock(image, scene["dock"])
    return image


def mountains(rng: random.Random, size: Size, scene: dict[str, Any]) -> Image.Image:
    width, height = size
    image = gradient(size, scene["sky"])
    if scene.get("stars"):
        stars(image, rng, scene["stars"], height * 0.75, band=True)
    if scene.get("sun"):
        x, y, color = scene["sun"]
        glow(image, (x * width, y * height), round(width * 0.5), color, 0.6)
    ground: Points = []
    for index, (low, high, top, bottom, snow, peak) in enumerate(scene["ridges"]):
        cover = None if snow is None else (snow * height, *scene.get("snow", SNOW))
        ground = ridge(image, rng, low * height, high * height, (top, bottom), 0.55, cover, peak)
        if scene.get("mist") and index < len(scene["ridges"]) - 1:
            puffs(
                image,
                rng,
                scene["mist"],
                (-width * 0.1, (low - 0.03) * height, width * 1.1, (low + 0.05) * height),
                45,
                235,
            )
    if scene.get("trees"):
        spruces(
            image,
            rng,
            lambda x: height_at(ground, x) + height * 0.03,
            scene["trees"],
            40,
            (height * 0.06, height * 0.13),
        )
    if scene.get("hut"):
        x = scene["hut"] * width
        y = height_at(ground, x) + height * 0.025
        glow(image, (x, y), round(width * 0.05), (255, 190, 110), 0.9)
        disc(image, (x, y), 3, (255, 226, 170))
    return image


def city(rng: random.Random, size: Size, scene: dict[str, Any]) -> Image.Image:
    width, height = size
    base = round(height * scene["base"])
    image = gradient(size, scene["sky"])
    if scene.get("stars"):
        stars(image, rng, scene["stars"], base)
    if scene.get("moon"):
        x, y = scene["moon"]
        glow(image, (x * width, y * height), round(width * 0.14), (190, 200, 230), 0.5)
        disc(image, (x * width, y * height), width * 0.026, (244, 240, 226))
    lights = Image.new("RGB", size)
    for low, high, color, lit in scene["rows"]:
        skyline(image, rng, base, (low * height, high * height), color, lit, lights)
    image.paste(ImageChops.screen(image, lights.filter(ImageFilter.GaussianBlur(5))))
    image.paste(ImageChops.screen(image, lights))
    if scene.get("water"):
        water(image, rng, base, scene["water"])
    return image


def bokeh(rng: random.Random, size: Size, scene: dict[str, Any]) -> Image.Image:
    """Lights far out of focus."""
    width, height = size
    image = gradient(size, scene["sky"])
    for blur, (small, large), count in ((14, (70, 150), 26), (5, (24, 60), 70), (2, (8, 20), 60)):
        layer = Image.new("RGB", size)
        draw = ImageDraw.Draw(layer)
        for _ in range(count):
            radius = rng.uniform(small, large)
            x, y = rng.uniform(-0.05, 1.05) * width, height * (0.15 + 0.75 * rng.random() ** 0.8)
            color = mix((0, 0, 0), rng.choice(scene["lights"]), rng.uniform(0.3, 0.75))
            draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=color)
        image.paste(ImageChops.screen(image, layer.filter(ImageFilter.GaussianBlur(blur))))
    return image


# ------------------------------------------------------------------- albums
LAKE, HIKE, TOWN = "Summer at the lake", "Mountain weekend", "City lights"

ALBUMS: list[dict[str, Any]] = [
    {
        "title": LAKE,
        "description": "A long weekend at the cabin: early swims, slow breakfasts and the dock at sunset.",
        "created_at": "2026-07-14T19:05:12Z",
        "uploaded_by": "demo-owner",
    },
    {
        "title": HIKE,
        "description": "Two days on the ridge trail, and a night at the hut.",
        "created_at": "2026-09-21T18:22:40Z",
        "uploaded_by": "demo-family",
    },
    {"title": TOWN, "description": "", "created_at": "2026-11-08T21:14:55Z", "uploaded_by": "demo-owner"},
]

# fmt: off
SUNRISE = [(0, (34, 48, 98)), (0.34, (118, 102, 160)), (0.54, (244, 164, 128)), (0.62, (255, 220, 168))]
MORNING = [(0, (90, 146, 214)), (0.5, (168, 204, 236)), (0.7, (226, 236, 244))]
DAY = [(0, (52, 112, 196)), (0.45, (120, 176, 226)), (0.56, (206, 228, 242))]
GOLDEN = [(0, (64, 52, 112)), (0.3, (196, 98, 104)), (0.5, (250, 156, 84)), (0.6, (255, 206, 120))]
DUSK = [(0, (12, 18, 44)), (0.38, (40, 46, 98)), (0.55, (150, 92, 128)), (0.63, (236, 140, 96))]
HIGH = [(0, (22, 70, 160)), (0.5, (70, 132, 214)), (1, (160, 200, 240))]
ALPENGLOW = [(0, (44, 50, 110)), (0.35, (126, 92, 156)), (0.6, (238, 150, 150)), (1, (250, 196, 160))]
NIGHT = [(0, (4, 8, 22)), (0.6, (16, 26, 58)), (1, (34, 44, 82))]
BLUE_HOUR = [(0, (18, 30, 78)), (0.45, (54, 76, 150)), (0.6, (150, 120, 170)), (0.68, (230, 150, 120))]
MIDNIGHT = [(0, (4, 6, 18)), (0.7, (18, 24, 52)), (1, (30, 34, 66))]
SNOW = ((250, 251, 255), (198, 210, 234))  # snow on top, and lower down

# album, file name, title, when it was taken (by the camera's clock), caption,
# then how it is painted: painter, size and scene. Mountain ridges are
# (valleys, peaks, top color, bottom color, snow line, (summit position, height)).
PHOTOS: list[tuple[str, str, str, str, str, Painter, Size, dict[str, Any]]] = [
    (LAKE, "IMG_2041.jpg", "Sunrise from the dock", "2026-07-12T05:48:31",
     "First light. The lake was perfectly still.", lake, LANDSCAPE, {
        "sky": SUNRISE, "horizon": 0.62, "sun": (0.6, 0.6, 24, (255, 214, 160)),
        "hills": [(0.06, (150, 118, 156)), (0.035, (96, 74, 112))],
        "trees": (52, 40, 70), "water": (52, 52, 96), "dock": (40, 28, 30),
    }),
    (LAKE, "IMG_2046.jpg", "Morning haze", "2026-07-12T07:12:05", "", lake, LANDSCAPE, {
        "sky": MORNING, "horizon": 0.6, "clouds": (250, 250, 255),
        "hills": [(0.09, (150, 176, 200)), (0.055, (104, 136, 156))],
        "trees": (46, 72, 76), "water": (70, 104, 130),
    }),
    (LAKE, "IMG_2058.jpg", "Afternoon swim", "2026-07-12T14:26:47",
     "Warm enough to stay in for hours.", lake, PORTRAIT, {
        "sky": DAY, "horizon": 0.55, "clouds": (255, 255, 255),
        "hills": [(0.07, (96, 140, 160)), (0.04, (54, 102, 82))],
        "trees": (24, 58, 44), "water": (22, 72, 112),
    }),
    (LAKE, "IMG_2077.jpg", "Golden hour", "2026-07-13T20:02:18", "", lake, LANDSCAPE, {
        "sky": GOLDEN, "horizon": 0.6, "sun": (0.3, 0.55, 28, (255, 190, 110)),
        "hills": [(0.08, (150, 86, 106)), (0.045, (84, 46, 72))],
        "trees": (42, 24, 40), "water": (86, 44, 66),
    }),
    (LAKE, "IMG_2090.jpg", "Last light", "2026-07-13T21:31:40",
     "Stars came out before we packed up.", lake, LANDSCAPE, {
        "sky": DUSK, "horizon": 0.63, "stars": 260,
        "hills": [(0.07, (70, 56, 96)), (0.04, (30, 26, 50))],
        "trees": (16, 14, 28), "water": (24, 26, 58), "dock": (14, 12, 22),
    }),
    (HIKE, "IMG_3112.jpg", "Trailhead", "2026-09-19T07:55:02", "", mountains, LANDSCAPE, {
        "sky": MORNING, "sun": (0.82, 0.2, (255, 244, 220)), "trees": (22, 44, 38), "ridges": [
            (0.5, 0.2, (150, 170, 204), (176, 194, 222), 0.34, (0.3, 1.5)),
            (0.66, 0.42, (96, 120, 156), (126, 148, 178), None, None),
            (0.84, 0.6, (52, 82, 84), (40, 62, 60), None, None),
        ],
    }),
    (HIKE, "IMG_3120.jpg", "Above the clouds", "2026-09-19T11:40:19",
     "The valley disappeared under a sea of clouds.", mountains, LANDSCAPE, {
        "sky": HIGH, "mist": (244, 246, 252), "ridges": [
            (0.46, 0.2, (138, 156, 196), (150, 168, 206), 0.3, None),
            (0.62, 0.38, (98, 112, 152), (110, 124, 160), 0.43, (0.7, 1.5)),
            (0.82, 0.62, (70, 76, 92), (56, 60, 74), None, None),
        ],
    }),
    (HIKE, "IMG_3131.jpg", "Summit", "2026-09-19T13:05:44",
     "Made it! 2,914 m and a lot of wind.", mountains, PORTRAIT, {
        "sky": HIGH, "ridges": [
            (0.62, 0.16, (120, 140, 182), (140, 156, 190), 0.36, (0.5, 3.0)),
            (0.9, 0.66, (78, 82, 96), (60, 62, 74), None, None),
        ],
    }),
    (HIKE, "IMG_3147.jpg", "Alpenglow", "2026-09-19T19:18:27",
     "Ten minutes of pink on the peaks.", mountains, LANDSCAPE, {
        "sky": ALPENGLOW, "sun": (0.2, 0.75, (255, 170, 140)), "trees": (30, 22, 42),
        "snow": ((255, 226, 230), (232, 168, 186)), "ridges": [
            (0.52, 0.18, (226, 160, 178), (196, 140, 168), 0.3, (0.62, 2.0)),
            (0.68, 0.44, (112, 84, 128), (92, 70, 112), None, None),
            (0.86, 0.64, (52, 40, 70), (40, 30, 56), None, None),
        ],
    }),
    (HIKE, "IMG_3158.jpg", "Night at the hut", "2026-09-19T22:47:09", "", mountains, LANDSCAPE, {
        "sky": NIGHT, "stars": 900, "hut": 0.64, "snow": ((168, 178, 214), (110, 120, 160)), "ridges": [
            (0.7, 0.46, (30, 38, 66), (28, 34, 60), 0.56, (0.3, 1.5)),
            (0.9, 0.7, (10, 12, 24), (8, 10, 18), None, None),
        ],
    }),
    (TOWN, "IMG_4203.jpg", "Blue hour", "2026-11-07T17:21:36",
     "The whole skyline lights up right after sunset.", city, LANDSCAPE, {
        "sky": BLUE_HOUR, "base": 0.66, "water": (18, 22, 52),
        "rows": [(0.18, 0.4, (64, 70, 118), 0.25), (0.08, 0.26, (30, 32, 62), 0.45)],
    }),
    (TOWN, "IMG_4210.jpg", "Downtown", "2026-11-07T18:02:11", "", city, PORTRAIT, {
        "sky": BLUE_HOUR, "base": 1.0,
        "rows": [(0.4, 0.75, (52, 58, 104), 0.3), (0.2, 0.55, (24, 26, 52), 0.5)],
    }),
    (TOWN, "IMG_4225.jpg", "Market lights", "2026-11-07T18:40:58", "", bokeh, LANDSCAPE, {
        "sky": [(0, (10, 10, 24)), (1, (34, 22, 40))],
        "lights": [(255, 190, 90), (255, 140, 70), (255, 230, 170), (120, 200, 220), (240, 110, 130)],
    }),
    (TOWN, "IMG_4231.jpg", "Midnight", "2026-11-07T23:58:20", "", city, LANDSCAPE, {
        "sky": MIDNIGHT, "base": 0.68, "stars": 140, "moon": (0.78, 0.2), "water": (8, 10, 26),
        "rows": [(0.16, 0.36, (30, 34, 60), 0.12), (0.06, 0.24, (12, 14, 30), 0.22)],
    }),
]
# fmt: on

BROWSERS = {
    "iphone": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1",
    "windows": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:145.0) Gecko/20100101 Firefox/145.0",
    "mac": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "android": "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Mobile Safari/537.36",
}

# Earlier visits, so the visitor log has something to show: when, event, login,
# address (from the ranges kept for documentation), browser, album, its nth photo, more.
# fmt: off
VISITS: list[tuple[str, str, str | None, str, str, str | None, int | None, dict[str, Any]]] = [
    ("2026-07-15T08:12:44Z", "visit", None, "203.0.113.24", "iphone", None, None, {}),
    ("2026-07-15T08:12:51Z", "view_album", None, "203.0.113.24", "iphone", LAKE, None, {}),
    ("2026-07-15T08:13:20Z", "view_media", None, "203.0.113.24", "iphone", LAKE, 0, {}),
    ("2026-07-15T21:40:03Z", "sign_in_failed", None, "198.51.100.7", "windows", None, None, {}),
    ("2026-07-15T21:41:30Z", "sign_in", "demo-friend", "198.51.100.7", "windows", None, None, {}),
    ("2026-07-15T21:42:12Z", "download_album", "demo-friend", "198.51.100.7", "windows", LAKE, None,
     {"count": 5}),
    ("2026-07-16T10:05:58Z", "access_denied", "demo-friend", "198.51.100.7", "windows", None, None,
     {"need": "write"}),
    ("2026-09-22T07:30:15Z", "visit", "demo-owner", "192.0.2.10", "mac", None, None, {}),
    ("2026-09-22T07:31:02Z", "update_album", "demo-owner", "192.0.2.10", "mac", HIKE, None,
     {"fields": "cover"}),
    ("2026-09-23T19:02:47Z", "visit", None, "203.0.113.81", "android", None, None, {}),
    ("2026-09-23T19:03:05Z", "download", None, "203.0.113.81", "android", HIKE, 3, {}),
    ("2026-11-09T09:15:31Z", "update_media", "demo-owner", "192.0.2.10", "mac", TOWN, 0,
     {"fields": "description,title"}),
]
# fmt: on


# --------------------------------------------------------------------- build
def make_id(moment: str, salt: str) -> str:
    """A GitDb-style id: 10 characters of milliseconds, then 16 random-looking ones (the same every build)."""
    value = int(datetime.fromisoformat(moment).timestamp() * 1000) << 80
    value |= int.from_bytes(hashlib.sha256(salt.encode()).digest()[:10], "big")
    chars = []
    for _ in range(26):
        value, rest = divmod(value, 32)
        chars.append(ALPHABET[rest])
    return "".join(reversed(chars))


def jpeg(image: Image.Image, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality, optimize=True, progressive=True)
    return buffer.getvalue()


def demo_index(html: str) -> str:
    """Pixel's page, loading the demo first, with paths that work under /<repo>/ on Pages."""
    app = '    <script src="static/app.js" defer></script>\n'
    changes = [
        ('    <link rel="manifest" href="/manifest.webmanifest" />\n', ""),
        ("<title>Pixel</title>", "<title>Pixel demo</title>"),
        ('"/static/', '"static/'),
        (app, '    <script src="demo/demo.js" defer></script>\n' + app),
    ]
    for old, new in changes:
        if old not in html:
            raise ValueError(f"pixel/static/index.html has changed: {old.strip()!r} is missing")
        html = html.replace(old, new)
    if re.search(r'\b(?:src|href)="/', html):
        raise ValueError("pixel/static/index.html refers to a path outside the demo site")
    return html


def event(at: str, name: str, salt: str, **fields: Any) -> dict[str, Any]:
    """A visitor log entry as the server stores it (fields without a value are left out)."""
    entry = {"_id": make_id(at, f"{name} {salt}"), "_created_at": at, "event": name, "at": at}
    return entry | {key: value for key, value in fields.items() if value is not None}


def build(out: Path) -> dict[str, Any]:
    """Write the demo site to ``out`` and return its sample data."""
    media_dir = out / "demo" / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    skip = shutil.ignore_patterns("index.html", "sw.js", "manifest.webmanifest")
    shutil.copytree(STATIC, out / "static", dirs_exist_ok=True, ignore=skip)
    index = demo_index((STATIC / "index.html").read_text(encoding="utf-8"))
    (out / "index.html").write_text(index, encoding="utf-8")
    shutil.copyfile(HERE / "demo.js", out / "demo" / "demo.js")

    albums: list[dict[str, Any]] = []
    media: list[dict[str, Any]] = []
    audit: list[dict[str, Any]] = []
    owner = {"ip": "192.0.2.10", "user_agent": BROWSERS["mac"]}
    for spec in ALBUMS:
        album_id = make_id(spec["created_at"], spec["title"])
        audit.append(
            event(
                spec["created_at"],
                "create_album",
                album_id,
                login=spec["uploaded_by"],
                **owner,
                album=album_id,
            )
        )
        items = []
        for number, (_, filename, title, taken, caption, paint, size, scene) in enumerate(
            photo for photo in PHOTOS if photo[0] == spec["title"]
        ):
            uploaded = datetime.fromisoformat(spec["created_at"]) + timedelta(seconds=40 + 9 * number)
            created = uploaded.strftime("%Y-%m-%dT%H:%M:%SZ")
            item_id = make_id(created, filename)
            image = paint(random.Random(filename), size, scene)
            vignette(image)
            original = jpeg(image, 86)
            image.thumbnail((THUMB, THUMB), Image.Resampling.LANCZOS)
            (media_dir / f"{item_id}.jpg").write_bytes(original)
            (media_dir / f"{item_id}.thumb.jpg").write_bytes(jpeg(image, 82))
            items.append(
                {
                    "id": item_id,
                    "album": album_id,
                    "title": title,
                    "description": caption,
                    "filename": filename,
                    "kind": "photo",
                    "mime": "image/jpeg",
                    "size": len(original),
                    "sha256": hashlib.sha256(original).hexdigest(),
                    "has_thumb": True,
                    "taken_at": taken,
                    "uploaded_by": spec["uploaded_by"],
                    "created_at": created,
                    "src": f"media/{item_id}.jpg",
                    "thumb_src": f"media/{item_id}.thumb.jpg",
                }
            )
            audit.append(
                event(
                    created,
                    "upload",
                    item_id,
                    login=spec["uploaded_by"],
                    **owner,
                    album=album_id,
                    media=item_id,
                    size=len(original),
                )
            )
        media += items
        albums.append(
            {
                "id": album_id,
                "title": spec["title"],
                "description": spec["description"],
                "cover": items[0]["id"] if items else None,
                "created_at": spec["created_at"],
                "updated_at": items[-1]["created_at"] if items else spec["created_at"],
            }
        )

    album_ids = {album["title"]: album["id"] for album in albums}
    for at, name, login, ip, browser, title, nth, extra in VISITS:
        album = album_ids[title] if title else None
        item = [entry["id"] for entry in media if entry["album"] == album][nth] if nth is not None else None
        audit.append(
            event(
                at,
                name,
                ip,
                login=login,
                ip=ip,
                user_agent=BROWSERS[browser],
                album=album,
                media=item,
                **extra,
            )
        )
    audit.sort(key=lambda entry: entry["_id"])

    data = {"repo": REPO, "albums": albums, "media": media, "audit": audit}
    (out / "demo" / "data.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the browser-only demo of Pixel for GitHub Pages.")
    parser.add_argument(
        "out", nargs="?", default="_site", type=Path, help="where to write the site (default: _site)"
    )
    out = parser.parse_args().out
    data = build(out)
    print(f"Built the demo in {out}: {len(data['albums'])} albums, {len(data['media'])} photos.")


if __name__ == "__main__":
    main()
