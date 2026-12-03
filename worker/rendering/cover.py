"""Procedural album cover: a pure-stdlib PNG, no fonts, no deps.

A vertical gradient in the theme palette with a soft vignette. Used only
when the album folder in Drive has no cover image of its own.
"""
import hashlib
import struct
import zlib

W = 1920
H = 1080

THEME_PALETTES = {
    "lofi": ((64, 52, 84), (222, 184, 138)),
    "ambient": ((38, 60, 82), (150, 190, 200)),
    "piano": ((40, 44, 52), (200, 200, 195)),
    "neoclassical": ((52, 48, 66), (196, 178, 160)),
    "synthwave": ((24, 18, 56), (255, 92, 148)),
    "jazz": ((44, 30, 34), (206, 146, 78)),
    "baroque": ((48, 38, 28), (206, 178, 110)),
    "chiptune": ((20, 44, 72), (120, 220, 160)),
    "default": ((44, 44, 60), (180, 160, 140)),
}


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _lerp(a, b, t):
    return int(round(a + (b - a) * t))


def write_gradient_png(path: str, theme: str = "default", seed_name: str = "") -> str:
    top, bottom = THEME_PALETTES.get(theme, THEME_PALETTES["default"])
    # deterministic per-album hue jitter from the album name
    h = hashlib.md5((theme + "|" + seed_name).encode("utf-8")).digest()
    jitter = (h[0] - 128) / 255.0 * 18
    top = tuple(max(0, min(255, c + int(jitter))) for c in top)
    bottom = tuple(max(0, min(255, c - int(jitter))) for c in bottom)

    cx, cy = W / 2.0, H / 2.0
    maxd = (cx * cx + cy * cy) ** 0.5

    rows = []
    for y in range(H):
        ty = y / (H - 1)
        r = _lerp(top[0], bottom[0], ty)
        g = _lerp(top[1], bottom[1], ty)
        b = _lerp(top[2], bottom[2], ty)
        row = bytearray(b"\x00")  # filter type 0
        for x in range(W):
            # soft vignette: darken towards the corners
            dx = x - cx
            dy = y - cy
            d = ((dx * dx + dy * dy) ** 0.5) / maxd
            v = 1.0 - 0.28 * (d * d)
            row += bytes(
                (max(0, min(255, int(c * v))) for c in (r, g, b))
            )
        rows.append(bytes(row))

    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 6))
        + _chunk(b"IEND", b"")
    )
    with open(path, "wb") as f:
        f.write(png)
    return path
