from __future__ import annotations

import base64
import struct
import zlib
from typing import Any, Mapping

from .observations import Observation, UnitObservation


# Small, dependency-free renderer. Each tile remains a distinct nearest-neighbour
# sample; only the image dimensions are reduced for very large maps.
_TERRAIN = {
    ".": (105, 121, 91),
    "~": (39, 93, 137),
    "=": (173, 151, 105),
    "L": (177, 73, 42),
    "^": (117, 111, 102),
    "#": (83, 82, 86),
    " ": (18, 22, 28),
}
_RESOURCE = (245, 196, 66)
_OWN = (58, 211, 132)
_ALLY = (69, 184, 222)
_ENEMY = (239, 82, 86)


def _chunk(kind: bytes, payload: bytes) -> bytes:
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    raw = b"".join(b"\x00" + row for row in rows)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")


def _mark(pixels: bytearray, width: int, height: int, x: int, y: int, color: tuple[int, int, int], radius: int = 1) -> None:
    for dy in range(-radius, radius + 1):
        py = y + dy
        if not 0 <= py < height:
            continue
        for dx in range(-radius, radius + 1):
            px = x + dx
            if 0 <= px < width:
                offset = (py * width + px) * 3
                pixels[offset:offset + 3] = bytes(color)


def render_map_image(
    map_data: Mapping[str, Any] | None,
    observation: Observation | None,
    *,
    max_side: int = 768,
) -> tuple[str | None, dict[str, Any] | None]:
    """Return a PNG data URL and safe metadata for the exact current snapshot."""
    if not isinstance(map_data, Mapping) or observation is None:
        return None, None
    if map_data.get("match_id") != observation.match_id:
        return None, None
    if type(max_side) is not int or not 64 <= max_side <= 2048:
        raise ValueError("max_side must be between 64 and 2048")
    width, height, source_rows = map_data.get("width"), map_data.get("height"), map_data.get("rows")
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        return None, None
    if width * height > 1_000_000 or not isinstance(source_rows, list) or len(source_rows) != height:
        return None, None
    if any(not isinstance(row, str) or len(row) != width for row in source_rows):
        return None, None

    scale = min(1.0, max_side / max(width, height))
    out_w = max(1, int(round(width * scale)))
    out_h = max(1, int(round(height * scale)))
    pixels = bytearray(out_w * out_h * 3)
    for oy in range(out_h):
        sy = min(height - 1, int(oy / scale))
        source = source_rows[sy]
        for ox in range(out_w):
            sx = min(width - 1, int(ox / scale))
            color = _TERRAIN.get(source[sx], _TERRAIN[" "])
            offset = (oy * out_w + ox) * 3
            pixels[offset:offset + 3] = bytes(color)

    def to_pixel(unit: UnitObservation) -> tuple[int, int] | None:
        if not (0 <= unit.point.x < width and 0 <= unit.point.y < height):
            return None
        return (
            min(out_w - 1, int((unit.point.x + 0.5) * scale)),
            min(out_h - 1, int((unit.point.y + 0.5) * scale)),
        )

    # Resource points are part of the static map snapshot; invalid points are ignored.
    raw_resources = map_data.get("resources", [])
    if isinstance(raw_resources, (list, tuple)):
        for resource in raw_resources:
            if not isinstance(resource, Mapping):
                continue
            x, y = resource.get("x"), resource.get("y")
            if type(x) is int and type(y) is int and 0 <= x < width and 0 <= y < height:
                _mark(pixels, out_w, out_h, min(out_w - 1, int((x + 0.5) * scale)), min(out_h - 1, int((y + 0.5) * scale)), _RESOURCE, 1)

    # Paint opponents first so owned/allied units remain legible on overlaps.
    for units, color in ((observation.enemies, _ENEMY), (observation.allies, _ALLY), (observation.own, _OWN)):
        for unit in units:
            point = to_pixel(unit)
            if point is not None:
                _mark(pixels, out_w, out_h, point[0], point[1], color, 2 if max(out_w, out_h) < 256 else 1)

    rows = [bytes(pixels[y * out_w * 3:(y + 1) * out_w * 3]) for y in range(out_h)]
    payload = _png(out_w, out_h, rows)
    encoded = base64.b64encode(payload).decode("ascii")
    metadata = {
        "match_id": observation.match_id,
        "seq": observation.seq,
        "game_s": observation.game_s,
        "map_version": observation.map_version,
        "source_width": width,
        "source_height": height,
        "image_width": out_w,
        "image_height": out_h,
        "format": "image/png",
        "bytes": len(payload),
        "own_units": len(observation.own),
        "allied_units": len(observation.allies),
        "visible_enemy_units": len(observation.enemies),
        "legend": {
            "terrain": {".": "земля", "~": "вода", "=": "мост", "L": "лава", "^": "скалы", "#": "крупные скалы", " ": "неизвестно"},
            "markers": {"yellow": "ресурс", "green": "своя сторона", "cyan": "союзники", "red": "обнаруженный противник"},
            "coordinates": "x вправо, y вниз; координаты соответствуют клеткам исходной карты",
        },
    }
    return "data:image/png;base64," + encoded, metadata
