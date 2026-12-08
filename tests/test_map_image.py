import base64
import struct
import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.rts.contracts import GridPoint
from bridge.rts.map_image import render_map_image
from bridge.rts.observations import Observation, UnitObservation


def unit(unit_id, x, y):
    return UnitObservation(unit_id, "tank", "land", GridPoint(x, y), 100, 100)


def decode_png(data_url):
    payload = base64.b64decode(data_url.split(",", 1)[1])
    assert payload.startswith(b"\x89PNG\r\n\x1a\n")
    position = 8
    compressed = bytearray()
    width = height = None
    while position < len(payload):
        length = struct.unpack(">I", payload[position:position + 4])[0]
        kind = payload[position + 4:position + 8]
        data = payload[position + 8:position + 8 + length]
        if kind == b"IHDR":
            width, height = struct.unpack(">II", data[:8])
        elif kind == b"IDAT":
            compressed.extend(data)
        position += 12 + length
    raw = zlib.decompress(bytes(compressed))
    rows = [raw[y * (1 + width * 3) + 1:(y + 1) * (1 + width * 3)] for y in range(height)]
    return width, height, rows


class MapImageTests(unittest.TestCase):
    def test_png_uses_only_units_from_the_current_observation(self):
        current = Observation(
            "match-1", 42, 900, 3,
            own=(unit(1, 0, 0),),
            enemies=(unit(2, 3, 3),),
            allies=(unit(3, 3, 0),),
            team_id=7,
        )
        map_data = {
            "match_id": "match-1", "width": 4, "height": 4,
            "rows": ["....", ".~~.", ".##.", "...."],
            "resources": [{"x": 2, "y": 2}],
        }
        image, metadata = render_map_image(map_data, current)
        self.assertTrue(image.startswith("data:image/png;base64,"))
        self.assertEqual((metadata["match_id"], metadata["seq"], metadata["map_version"]), ("match-1", 42, 3))
        self.assertEqual(metadata["own_units"], 1)
        self.assertEqual(metadata["allied_units"], 1)
        self.assertEqual(metadata["visible_enemy_units"], 1)
        width, height, rows = decode_png(image)
        self.assertEqual((width, height), (4, 4))
        self.assertEqual(tuple(rows[0][0:3]), (58, 211, 132))
        self.assertEqual(tuple(rows[0][9:12]), (69, 184, 222))
        self.assertEqual(tuple(rows[3][9:12]), (239, 82, 86))

    def test_mismatched_match_or_invalid_map_is_not_rendered(self):
        current = Observation("match-a", 1, 1, 1)
        self.assertEqual(render_map_image({"match_id": "match-b"}, current), (None, None))
        self.assertEqual(render_map_image({"match_id": "match-a", "width": 2, "height": 1, "rows": ["."]}, current), (None, None))

    def test_large_maps_are_bounded(self):
        current = Observation("match-a", 1, 1, 1)
        map_data = {"match_id": "match-a", "width": 1001, "height": 1000, "rows": []}
        self.assertEqual(render_map_image(map_data, current), (None, None))


if __name__ == "__main__":
    unittest.main()
