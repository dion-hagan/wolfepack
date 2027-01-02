"""Deterministic zero-dependency generator for WolfeDen Desktop icon assets.

Uses only the Python standard library (struct, zlib, math, pathlib) to render
the canonical Option B (Emerald Sky & Obsidian Wolf) badge matching
``packages/wolfeden/assets/wolf-favicon.svg``:
  - Emerald Sky vertical gradient (#34d399 -> #10a372) in rounded square (rx=13/64)
  - Full white moon (#ffffff) at (49, 14.5) r=5.6 in 64x64 viewBox space
  - Obsidian mountain silhouette (#061b14) with right-slope facet (#0d3829)
  - Obsidian howling wolf silhouette (#061b14)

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
VIEWBOX_SIZE = 64.0
CORNER_RADIUS = 13.0

# Canonical Option B Palette (R, G, B)
SKY_TOP = (0x34, 0xD3, 0x99)       # #34d399 Emerald Sky top
SKY_BOTTOM = (0x10, 0xA3, 0x72)    # #10a372 Emerald Sky bottom
MOON_WHITE = (0xFF, 0xFF, 0xFF)    # #ffffff Full moon
OBSIDIAN = (0x06, 0x1B, 0x14)      # #061b14 Mountain & howling wolf silhouette
MOUNTAIN_FACET = (0x0D, 0x38, 0x29)  # #0d3829 Right-slope facet

# Full moon geometry in 64x64 viewBox space.
MOON_CX = 49.0
MOON_CY = 14.5
MOON_R = 5.6

Point = tuple[float, float]
Polygon = tuple[Point, ...]


def _cubic_bezier(p0: Point, p1: Point, p2: Point, p3: Point, steps: int = 12) -> list[Point]:
    pts: list[Point] = []
    for i in range(1, steps + 1):
        t = i / steps
        mt = 1.0 - t
        x = (mt**3) * p0[0] + 3.0 * (mt**2) * t * p1[0] + 3.0 * mt * (t**2) * p2[0] + (t**3) * p3[0]
        y = (mt**3) * p0[1] + 3.0 * (mt**2) * t * p1[1] + 3.0 * mt * (t**2) * p2[1] + (t**3) * p3[1]
        pts.append((x, y))
    return pts


def _build_wolf_polygon() -> Polygon:
    """Flatten the canonical Option B howling wolf path in 64x64 viewBox space."""
    pts: list[Point] = [(18.2, 42.5), (17.6, 35.6)]
    pts.extend(_cubic_bezier(pts[-1], (14.8, 36.8), (12.2, 38.6), (9.8, 39.2)))
    pts.extend(_cubic_bezier(pts[-1], (11.2, 35.2), (14.4, 32.0), (18.4, 31.2)))
    pts.extend(_cubic_bezier(pts[-1], (21.8, 30.2), (24.8, 29.2), (27.2, 27.6)))
    pts.extend(_cubic_bezier(pts[-1], (28.8, 26.2), (29.8, 24.4), (30.4, 22.6)))
    pts.extend([
        (29.2, 18.6),
        (31.7, 20.5),
        (32.6, 17.8),
        (34.0, 20.6),
        (39.6, 17.4),
        (39.4, 18.9),
        (37.2, 20.4),
        (39.0, 20.7),
        (35.8, 23.4),
    ])
    pts.extend(_cubic_bezier(pts[-1], (35.6, 25.8), (36.2, 28.2), (35.0, 30.6)))
    pts.extend(_cubic_bezier(pts[-1], (34.2, 32.2), (33.8, 33.8), (34.4, 36.0)))
    pts.extend([(36.0, 42.5), (32.6, 42.2), (31.4, 35.6)])
    pts.extend(_cubic_bezier(pts[-1], (29.0, 35.3), (25.8, 35.7), (23.4, 35.2)))
    pts.append((21.6, 41.8))
    return tuple(pts)


# Canonical Option B polygons in 64x64 viewBox space.
MOUNTAIN_MAIN: Polygon = (
    (0.0, 54.0),
    (11.0, 47.0),
    (22.0, 40.0),
    (35.0, 41.0),
    (51.0, 54.0),
    (58.0, 50.0),
    (64.0, 55.0),
    (64.0, 64.0),
    (0.0, 64.0),
)

MOUNTAIN_RIGHT_FACET: Polygon = (
    (31.0, 40.7),
    (35.0, 41.0),
    (51.0, 54.0),
    (58.0, 50.0),
    (64.0, 55.0),
    (64.0, 64.0),
    (44.0, 64.0),
)

WOLF_SILHOUETTE: Polygon = _build_wolf_polygon()


def _rounded_rect_sdf(vx: float, vy: float) -> float:
    half = VIEWBOX_SIZE * 0.5
    dx = abs(vx - half) - (half - CORNER_RADIUS)
    dy = abs(vy - half) - (half - CORNER_RADIUS)
    outside = math.hypot(max(dx, 0.0), max(dy, 0.0))
    inside = min(max(dx, dy), 0.0)
    return outside + inside - CORNER_RADIUS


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


def _sample_pixel(vx: float, vy: float) -> tuple[float, float, float, float]:
    """Sample RGBA in 0..255 float space at viewBox coordinates (vx, vy)."""
    if _rounded_rect_sdf(vx, vy) > 0.0:
        return (0.0, 0.0, 0.0, 0.0)

    # Vertical Emerald Sky gradient (#34d399 -> #10a372).
    t = max(0.0, min(1.0, vy / VIEWBOX_SIZE))
    r = SKY_TOP[0] * (1.0 - t) + SKY_BOTTOM[0] * t
    g = SKY_TOP[1] * (1.0 - t) + SKY_BOTTOM[1] * t
    b = SKY_TOP[2] * (1.0 - t) + SKY_BOTTOM[2] * t
    col = (r, g, b)

    # Full white moon.
    if (vx - MOON_CX) ** 2 + (vy - MOON_CY) ** 2 <= MOON_R**2:
        col = (float(MOON_WHITE[0]), float(MOON_WHITE[1]), float(MOON_WHITE[2]))

    # Obsidian mountain base, shaded right-slope facet, and howling wolf silhouette.
    if _point_in_poly(vx, vy, MOUNTAIN_MAIN):
        col = (float(OBSIDIAN[0]), float(OBSIDIAN[1]), float(OBSIDIAN[2]))
    if _point_in_poly(vx, vy, MOUNTAIN_RIGHT_FACET):
        col = (float(MOUNTAIN_FACET[0]), float(MOUNTAIN_FACET[1]), float(MOUNTAIN_FACET[2]))
    if _point_in_poly(vx, vy, WOLF_SILHOUETTE):
        col = (float(OBSIDIAN[0]), float(OBSIDIAN[1]), float(OBSIDIAN[2]))

    return (col[0], col[1], col[2], 255.0)


def render_rgba(size: int) -> bytes:
    """Render an RGBA8 raw buffer of dimension size x size with supersampling."""
    if size <= 16:
        aa = 6
    elif size <= 48:
        aa = 4
    else:
        aa = 2

    inv_samples = 1.0 / float(aa * aa)
    scale = VIEWBOX_SIZE / float(size)
    out = bytearray(size * size * 4)
    idx = 0
    for py in range(size):
        for px in range(size):
            ar = ag = ab = aa_sum = 0.0
            for sy in range(aa):
                vy = (py + (sy + 0.5) / aa) * scale
                for sx in range(aa):
                    vx = (px + (sx + 0.5) / aa) * scale
                    sr, sg, sb, sa = _sample_pixel(vx, vy)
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
