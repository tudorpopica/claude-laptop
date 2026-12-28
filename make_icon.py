#!/usr/bin/python3
"""Writes static/icon.png (512 px): a laptop, blue screen, orange base, on the panel's dark grey."""
import struct
import zlib
from pathlib import Path

W = H = 512
BG, SCREEN, FRAME, BASE = (0x19, 0x19, 0x19), (0x33, 0x8C, 0xED), (0xEF, 0xEF, 0xEF), (0xE7, 0x66, 0x24)
px = [[BG] * W for _ in range(H)]


def rect(x0, y0, x1, y1, c):
    for y in range(y0, y1):
        for x in range(x0, x1):
            px[y][x] = c


rect(116, 140, 396, 330, FRAME)
rect(132, 156, 380, 314, SCREEN)
rect(76, 342, 436, 372, BASE)
raw = b"".join(b"\x00" + bytes(v for p in row for v in p) for row in px)


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)) + \
    chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
(Path(__file__).resolve().parent / "static/icon.png").write_bytes(png)
print("icon written")
