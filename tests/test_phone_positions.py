from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.phone_positions import PhonePositionsError, load_phone_positions


def orbit_frames(count: int = 10, radius: float = 0.5) -> list[dict]:
    """Synthetic upright phone positions on a circle, looking at its middle."""
    frames = []
    for index in range(count):
        angle = 2 * math.pi * index / count
        backwards = np.array([math.sin(angle), 0.0, math.cos(angle)])
        # Held upright, the sensor's x axis points down.
        x = np.array([0.0, -1.0, 0.0])
        transform = np.eye(4)
        transform[:3, :3] = np.column_stack([x, np.cross(backwards, x), backwards])
        transform[:3, 3] = radius * backwards
        frames.append({
            "id": index, "image": f"images/frame_{index:06d}.jpg", "tracking_state": "normal",
            "camera_transform": transform.tolist(), "resolution": [1440, 1920],
            "intrinsics": [[1440.0, 0, 720.0], [0, 1440.0, 960.0], [0, 0, 1]],
        })
    return frames


class PhonePositionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "metadata").mkdir()

    def load(self, frames):
        text = frames if isinstance(frames, str) else json.dumps(frames)
        (self.root / "metadata/frames.json").write_text(text)
        return load_phone_positions(self.root)

    def assert_unusable(self, frames, reason):
        with self.assertRaisesRegex(PhonePositionsError, reason):
            self.load(frames)

    def test_positions_use_colmap_axes_and_photo_names(self):
        positions = self.load(orbit_frames())
        self.assertEqual(len(positions), 10)
        first = positions["frame_000000.jpg"]
        np.testing.assert_allclose(first.center, [0, 0, 0.5])
        # The photo's right, down and forward directions in the world.
        np.testing.assert_allclose(first.rotation, [[1, 0, 0], [0, -1, 0], [0, 0, -1]], atol=1e-9)
        self.assertEqual(first.focal_length, 1440)

    def test_untrusted_photos_are_left_out_until_too_few_remain(self):
        damage = {
            "limited tracking": lambda frame: frame.update(tracking_state="limited"),
            "older scan": lambda frame: frame.pop("camera_transform"),
            "no lens details": lambda frame: frame.pop("intrinsics"),
            "not finite": lambda frame: frame["camera_transform"][0].__setitem__(3, math.nan),
            "huge": lambda frame: frame["camera_transform"][0].__setitem__(3, 10**400),
            "stretched": lambda frame: frame["camera_transform"][0].__setitem__(0, 2.0),
            "mirrored": lambda frame: [row.__setitem__(0, -row[0]) for row in frame["camera_transform"][:3]],
            "uneven rows": lambda frame: frame["camera_transform"][1].pop(),
            "text": lambda frame: frame.update(camera_transform=[["1"] * 4] * 4),
            "zero focal length": lambda frame: frame["intrinsics"][0].__setitem__(0, 0),
            "outside the photo folder": lambda frame: frame.update(image="frame.jpg"),
        }
        for name, change in damage.items():
            with self.subTest(name):
                frames = orbit_frames()
                for frame in frames[:2]:
                    change(frame)
                self.assertEqual(sorted(self.load(frames)), [f"frame_{i:06d}.jpg" for i in range(2, 10)])
                change(frames[2])
                self.assert_unusable(frames, "only 7 of 10 photos")

    def test_a_phone_that_reports_no_movement_is_unusable(self):
        frames = orbit_frames()
        for frame in frames[:6]:
            frame["camera_transform"] = frames[0]["camera_transform"]
        self.assert_unusable(frames, "0.000 m apart")

    def test_damaged_or_missing_details_are_unusable(self):
        for text in ("", "{", "null", "{}", "[]", '"text"', "[" * 100_000):
            with self.subTest(text[:10]):
                self.assert_unusable(text, "photo details")
        self.assert_unusable([None, 3, "x"], "only 0 of 3")
        (self.root / "metadata/frames.json").write_bytes(b"\xff\xfe\x00")
        with self.assertRaises(PhonePositionsError):
            load_phone_positions(self.root)
        (self.root / "metadata/frames.json").unlink()
        with self.assertRaises(PhonePositionsError):
            load_phone_positions(self.root)


if __name__ == "__main__":
    unittest.main()
