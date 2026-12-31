"""Deterministic zero-dependency generator for WolfeDen Desktop icon assets.

Uses only the Python standard library (struct, zlib, math, pathlib) to render
a Warm Obsidian (#121316) rounded-square badge with a bold geometric WolfePack
Amber (#f59e0b / #fbbf24) wolf crest emblem.

Outputs:
  - packages/desktop/build/icon.png (256x256 RGBA PNG)
  - packages/desktop/build/icon.ico (multi-size PNG-in-ICO: 16, 32, 48, 256)
"""

from __future__ import annotations

import math
import pathlib
import struct
import zlib

BUILD_DIR = pathlib.Path(__file__).resolve().parent.parent / "build"
OUT_PNG = BUILD_DIR / "icon.png"
OUT_ICO = BUILD_DIR / "icon.ico"

ICO_SIZES = (16, 32, 48, 256)

# Palette (R, G, B)
BG_TOP = (27, 29, 35)          # Warm Obsidian elevated top
BG_BOTTOM = (14, 15, 18)       # Warm Obsidian deep base
RIM_COLOR = (245, 158, 11)     # Subtle WolfePack Amber edge accent
OUTLINE_DARK = (18, 19, 22)    # #121316 Warm Obsidian cutouts

AMBER_MAIN = (245, 158, 11)    # #f59e0b
AMBER_LIGHT = (251, 191, 36)   # #fbbf24
AMBER_DEEP = (217, 119, 6)     # #d97706
AMBER_PEAK = (253, 224, 71)    # #fde047 micro crest highlight

Point = tuple[float, float]
Polygon = tuple[Point, ...]


def _mirror_poly(poly: Polygon) -> Polygon:
    return tuple((1.0 - x, y) for x, y in reversed(poly))


def _mirror_x(half: list[Point]) -> Polygon:
    return tuple(half + [(1.0 - x, y) for x, y in reversed(half[1:-1])])


# Bold geometric wolf crest in normalized [0, 1] x [0, 1] space.
WOLF_SILHOUETTE: Polygon = _mirror_x([
    (0.50, 0.28),   # Top crown dip
    (0.37, 0.30),   # Crown shoulder
    (0.24, 0.13),   # Tall pointed ear tip
    (0.21, 0.40),   # Temple
    (0.14, 0.50),   # Upper cheek flare
    (0.25, 0.59),   # Cheek notch
    (0.29, 0.66),   # Lower cheek tuft
    (0.39, 0.77),   # Snout taper
    (0.50, 0.88),   # Chin / snout tip
])

# Facet shading polygons (layered inside silhouette for crisp depth).
LEFT_CROWN_LIT: Polygon = (
    (0.50, 0.28),
    (0.37, 0.30),
    (0.24, 0.13),
    (0.21, 0.40),
    (0.50, 0.48),
)

RIGHT_CHEEK_SHADE: Polygon = (
    (0.50, 0.48),
    (0.79, 0.40),
    (0.86, 0.50),
    (0.75, 0.59),
    (0.71, 0.66),
    (0.61, 0.77),
    (0.50, 0.88),
)

LEFT_LOWER_JAW: Polygon = (
    (0.50, 0.59),
    (0.14, 0.50),
    (0.25, 0.59),
    (0.29, 0.66),
    (0.39, 0.77),
    (0.50, 0.88),
)

CENTER_CREST_BRIDGE: Polygon = (
    (0.50, 0.29),
    (0.425, 0.45),
    (0.50, 0.62),
    (0.575, 0.45),
)

# Dark obsidian negative-space features (inner ears, slanted eyes, nose).
LEFT_EAR_INNER: Polygon = (
    (0.275, 0.235),
    (0.33, 0.345),
    (0.26, 0.375),
)
RIGHT_EAR_INNER: Polygon = _mirror_poly(LEFT_EAR_INNER)

LEFT_EYE: Polygon = (
    (0.305, 0.47),
    (0.44, 0.53),
    (0.385, 0.562),
    (0.315, 0.525),
)
RIGHT_EYE: Polygon = _mirror_poly(LEFT_EYE)

NOSE_DIAMOND: Polygon = (
    (0.50, 0.69),
    (0.558, 0.735),
    (0.50, 0.80),
    (0.442, 0.735),
)


def _rounded_rect_sdf(x: float, y: float, half: float, radius: float) -> float:
    dx = abs(x - 0.5) - (half - radius)
    dy = abs(y - 0.5) - (half - radius)
    outside = math.hypot(max(dx, 0.0), max(dy, 0.0))
    inside = min(max(dx, dy), 0.0)
    return outside + inside - radius


def _point_in_poly(x: float, y: float, poly: Polygon) -> bool:
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y):
            x_int = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_int:
                inside = not inside
        j = i
    return inside


def _blend(dst: tuple[float, float, float], src: tuple[int, int, int], alpha: float) -> tuple[float, float, float]:
    inv = 1.0 - alpha
    return (
        dst[0] * inv + src[0] * alpha,
        dst[1] * inv + src[1] * alpha,
        dst[2] * inv + src[2] * alpha,
    )


def _sample_pixel(x: float, y: float, detail_level: int) -> tuple[float, float, float, float]:
    """Sample RGBA in 0..255 float space at normalized (x, y).

    detail_level: 0 = compact (16px bold silhouette), 1 = standard (32-48px),
    2 = full faceted crest (256px).
    """
    half = 0.465
    radius = 0.21
    sdf = _rounded_rect_sdf(x, y, half, radius)
    if sdf > 0.0:
        return (0.0, 0.0, 0.0, 0.0)

    # Vertical Warm Obsidian badge gradient.
    t = max(0.0, min(1.0, (y - (0.5 - half)) / (2.0 * half)))
    r = BG_TOP[0] * (1.0 - t) + BG_BOTTOM[0] * t
    g = BG_TOP[1] * (1.0 - t) + BG_BOTTOM[1] * t
    b = BG_TOP[2] * (1.0 - t) + BG_BOTTOM[2] * t
    col = (r, g, b)

    # Crisp subtle amber rim so the dark badge separates from dark taskbars.
    rim_width = 0.036 if detail_level == 0 else 0.018
    if sdf > -rim_width:
        rim_strength = 0.55 if detail_level == 0 else 0.52
        col = _blend(col, RIM_COLOR, rim_strength)
    elif sdf > -rim_width * 2.2:
        # Smoothly fade subtle top sheen instead of a hard horizontal cutoff.
        top_fade = max(0.0, min(1.0, (0.45 - y) / 0.40))
        if top_fade > 0.0:
            col = _blend(col, (255, 232, 170), 0.07 * top_fade)

    # Bold wolf silhouette scaled slightly larger at 16px for instant readability.
    scale = 1.07 if detail_level == 0 else 1.0
    wx = (x - 0.5) / scale + 0.5
    wy = (y - 0.5) / scale + 0.5

    if _point_in_poly(wx, wy, WOLF_SILHOUETTE):
        col = (float(AMBER_MAIN[0]), float(AMBER_MAIN[1]), float(AMBER_MAIN[2]))

        if detail_level >= 1:
            if _point_in_poly(wx, wy, LEFT_CROWN_LIT):
                col = (float(AMBER_LIGHT[0]), float(AMBER_LIGHT[1]), float(AMBER_LIGHT[2]))
            elif _point_in_poly(wx, wy, RIGHT_CHEEK_SHADE):
                col = (float(AMBER_DEEP[0]), float(AMBER_DEEP[1]), float(AMBER_DEEP[2]))
            elif _point_in_poly(wx, wy, LEFT_LOWER_JAW):
                col = (float(AMBER_MAIN[0]), float(AMBER_MAIN[1]), float(AMBER_MAIN[2]))

        if detail_level >= 2 and _point_in_poly(wx, wy, CENTER_CREST_BRIDGE):
            col = _blend(col, AMBER_PEAK, 0.52)

        # High-contrast obsidian cutouts (eyes and nose read clearly at every size >= 16px).
        if _point_in_poly(wx, wy, LEFT_EYE) or _point_in_poly(wx, wy, RIGHT_EYE):
            col = (float(OUTLINE_DARK[0]), float(OUTLINE_DARK[1]), float(OUTLINE_DARK[2]))
        elif _point_in_poly(wx, wy, NOSE_DIAMOND):
            col = (float(OUTLINE_DARK[0]), float(OUTLINE_DARK[1]), float(OUTLINE_DARK[2]))
        elif detail_level >= 1 and (
            _point_in_poly(wx, wy, LEFT_EAR_INNER) or _point_in_poly(wx, wy, RIGHT_EAR_INNER)
        ):
            col = (float(OUTLINE_DARK[0]), float(OUTLINE_DARK[1]), float(OUTLINE_DARK[2]))

    return (col[0], col[1], col[2], 255.0)


def render_rgba(size: int) -> bytes:
    """Render an RGBA8 raw buffer of dimension size x size with supersampling."""
    if size <= 16:
        aa = 6
        detail = 0
    elif size <= 48:
        aa = 4
        detail = 1
    else:
        aa = 2
        detail = 2

    inv_samples = 1.0 / float(aa * aa)
    out = bytearray(size * size * 4)
    idx = 0
    for py in range(size):
        for px in range(size):
            ar = ag = ab = aa_sum = 0.0
            for sy in range(aa):
                ny = (py + (sy + 0.5) / aa) / size
                for sx in range(aa):
                    nx = (px + (sx + 0.5) / aa) / size
                    sr, sg, sb, sa = _sample_pixel(nx, ny, detail)
                    if sa > 0.0:
                        w = sa / 255.0
                        ar += sr * w
                        ag += sg * w
                        ab += sb * w
                        aa_sum += sa
            if aa_sum > 0.0:
                alpha_f = aa_sum * inv_samples
                weight = alpha_f / 255.0
                out[idx] = max(0, min(255, int(round((ar * inv_samples) / weight))))
                out[idx + 1] = max(0, min(255, int(round((ag * inv_samples) / weight))))
                out[idx + 2] = max(0, min(255, int(round((ab * inv_samples) / weight))))
                out[idx + 3] = max(0, min(255, int(round(alpha_f))))
            idx += 4
    return bytes(out)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """Encode an RGBA8 byte buffer as a valid PNG image."""
    stride = width * 4
    raw = bytearray((stride + 1) * height)
    dst = 0
    for y in range(height):
        raw[dst] = 0  # Filter type 0 (None)
        dst += 1
        src = y * stride
        raw[dst : dst + stride] = rgba[src : src + stride]
        dst += stride

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def encode_ico(png_frames: list[tuple[int, bytes]]) -> bytes:
    """Wrap PNG frames into a valid Windows Vista+ PNG-in-ICO container."""
    count = len(png_frames)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = bytearray()
    payloads = bytearray()
    for size, data in png_frames:
        dim = 0 if size >= 256 else size
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
        payloads.extend(data)
        offset += len(data)
    return header + bytes(entries) + bytes(payloads)


def main() -> None:
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    frames: list[tuple[int, bytes]] = []
    for size in ICO_SIZES:
        rgba = render_rgba(size)
        png = encode_png(size, size, rgba)
        frames.append((size, png))
        if size == 256:
            OUT_PNG.write_bytes(png)

    OUT_ICO.write_bytes(encode_ico(frames))
    sizes_label = ", ".join(f"{sz}x{sz}" for sz, _ in frames)
    print(f"Generated {OUT_PNG.name} ({OUT_PNG.stat().st_size} bytes)")
    print(f"Generated {OUT_ICO.name} ({OUT_ICO.stat().st_size} bytes; frames: {sizes_label})")


if __name__ == "__main__":
    main()
