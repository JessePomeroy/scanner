from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.mask_undistorter import MaskUndistortionError
from app.object_pipeline import reconstruct_object
from app.photo_undistorter import read_model, undistort_photos
from app.scan_package import validate_and_report_scan
from heavy_work_fixture import isolated_heavy_work
from test_sam2_generator import single_box_scan


def write_model(path: Path, cameras, images) -> None:
    path.mkdir(parents=True)
    (path / "cameras.bin").write_bytes(struct.pack("<Q", len(cameras)) + b"".join(
        struct.pack(f"<iiQQ{len(params)}d", camera_id, model, width, height, *params)
        for camera_id, model, width, height, params in cameras))
    (path / "images.bin").write_bytes(struct.pack("<Q", len(images)) + b"".join(
        struct.pack("<I7dI", index, 1, 0, 0, 0, 0, 0, 0, camera_id) + name.encode() + b"\0"
        + struct.pack("<Q", 2) + bytes(48) for index, (name, camera_id) in enumerate(images)))


class PhotoUndistorterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.photos = self.root / "images"
        self.photos.mkdir()
        (self.root / "dense/stereo").mkdir(parents=True)

    def undistort(self, source, target, names=("a.jpg",)):
        images = [(name, 1) for name in names]
        write_model(self.root / "sparse", [source], images)
        write_model(self.root / "dense/sparse", [target], images)
        return undistort_photos(self.photos, self.root / "sparse", self.root / "dense", 2)

    def test_shrinks_without_darkening_and_lists_photos_in_colmap_order(self):
        Image.new("RGB", (120, 160), (101, 150, 51)).save(self.photos / "a.jpg", quality=100)
        Image.new("L", (120, 160), 77).save(self.photos / "b.jpg", quality=100)
        self.assertEqual(self.undistort((1, 2, 120, 160, (130, 60, 80, 0.0)),
                                        (1, 1, 60, 80, (65, 65, 30, 40)), ("b.jpg", "a.jpg")), 2)
        for name, color in (("a.jpg", (101, 150, 51)), ("b.jpg", (77, 77, 77))):
            with Image.open(self.root / "dense/images" / name) as image:
                self.assertEqual((image.size, image.mode), ((60, 80), "RGB"))
                self.assertLessEqual(np.abs(np.asarray(image).astype(int) - color).max(), 1)
        self.assertEqual((self.root / "dense/stereo/fusion.cfg").read_text(), "b.jpg\na.jpg\n")
        self.assertEqual((self.root / "dense/stereo/patch-match.cfg").read_text(),
                         "b.jpg\n__auto__, 20\na.jpg\n__auto__, 20\n")

    def test_follows_the_lens_model(self):
        # A linear ramp shows, in its values, which photo column each output pixel came from.
        ramp = np.repeat(np.arange(200, dtype=np.uint8)[None], 200, axis=0)
        Image.fromarray(ramp).save(self.photos / "a.jpg", quality=100)
        self.undistort((1, 2, 200, 200, (200, 100, 100, -0.2)), (1, 1, 200, 200, (200, 200, 100, 100)))
        with Image.open(self.root / "dense/images/a.jpg") as image:
            row = np.asarray(image.convert("L")).astype(float)[100]
        u = (np.arange(200) + 0.5 - 100) / 200
        np.testing.assert_allclose(row, 200 * u * (1 - 0.2 * u * u) + 100 - 0.5, atol=1.5)

    def test_problems_are_errors_and_never_skipped_photos(self):
        good = (1, 2, 40, 40, (50, 20, 20, 0.01)), (1, 1, 20, 20, (25, 25, 10, 10))
        photo = self.photos / "a.jpg"
        Image.effect_noise((40, 40), 90).save(photo)
        intact = photo.read_bytes()
        cases = {"missing": None, "damaged": intact[:len(intact) // 2], "not a photo": b"no"}
        for label, data in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory)
                photo.unlink(missing_ok=True)
                if data is not None:
                    photo.write_bytes(data)
                with self.assertRaises(OSError):
                    self.undistort(*good)
                self.assertFalse((self.root / "dense/stereo/fusion.cfg").exists())
        photo.write_bytes(intact)
        for label, source in (("wrong size", (1, 2, 41, 40, (50, 20, 20, 0.01))),
                              ("other lens model", (1, 3, 40, 40, (50, 20, 20, 0.01, 0.0)))):
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory)
                with self.assertRaises(MaskUndistortionError):
                    self.undistort(source, good[1])

    def test_refuses_a_model_with_unexpected_records(self):
        write_model(self.root / "model", [(1, 2, 4, 4, (5, 2, 2, 0))], [("a.jpg", 1)])
        self.assertEqual(read_model(self.root / "model")[1], {"a.jpg": 1})
        with (self.root / "model/images.bin").open("ab") as stream:
            stream.write(b"extra")
        with self.assertRaises(MaskUndistortionError):
            read_model(self.root / "model")


class PipelineUndistortionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        single_box_scan(self.root)

    def run_until_mask_conversion(self, native):
        """Run the real step order with fake tools, stopping once photos are prepared."""
        class Prepared(Exception):
            pass
        self.commands = []

        def run(command, **kwargs):
            self.commands.append((command, kwargs))
            return SimpleNamespace(returncode=native(command) or 0)

        patches = {
            "generate_mask_proposals": {"return_value": SimpleNamespace(
                generator="fake", source_revision="r", frames=[], report_path="r", review_masks=[])},
            "accept_automatic_masks": {"return_value": {"state": "accepted"}},
            "prepare_colmap_sparse_execution": {"return_value": ([["colmap", "matching"], ["colmap", "mapping"]], {})},
            "record_colmap_intake": {"return_value": {"registered_image_count": 100}},
            "convert_capture_mask_set": {"side_effect": Prepared},
        }
        for name, options in patches.items():
            self.enterContext(patch(f"app.object_pipeline.{name}", **options))
        self.enterContext(patch("app.object_pipeline.subprocess.run", side_effect=run))
        try:
            reconstruct_object(validate_and_report_scan(self.root), "preview")
        except Prepared:
            pass
        finally:
            steps = json.loads((self.root / "metadata/processing.json").read_text())["steps"]
            self.phases = [(item["phase"], item["state"]) for item in steps["automatic_object"]["commands"]][2:]
        return self.commands[2:]

    def test_colmap_writes_cameras_only_and_the_photo_step_does_the_rest(self):
        seen = []

        def native(command):
            if "image_undistorter" in command:
                seen.extend(Path(command[command.index("--image_path") + 1]).iterdir())

        (cameras, _), (photos, options) = self.run_until_mask_conversion(native)
        self.assertEqual(seen, [])
        self.assertEqual(cameras[cameras.index("--max_image_size") + 1], "1600")
        self.assertEqual(photos[1:3], ["-m", "app.photo_undistorter"])
        self.assertTrue((options["cwd"] / "app/photo_undistorter.py").is_file())
        self.assertGreater(options["timeout"], 0)
        self.assertEqual(self.phases, [("undistortion-cameras", "succeeded"), ("undistortion", "succeeded")])
        self.assertEqual(list(self.root.glob(".no-photos.*")), [])

    def test_a_failed_photo_step_starts_over_with_colmap(self):
        def native(command):
            if "app.photo_undistorter" in command:
                (self.root / "dense/images").mkdir()
                (self.root / "dense/images/partial.jpg").write_bytes(b"half")
                return 1
            if str(self.root / "images") in command:
                self.assertEqual(list((self.root / "dense").iterdir()), [])

        commands = self.run_until_mask_conversion(native)
        command = commands[-1][0]
        self.assertEqual(command[command.index("--image_path") + 1], str(self.root / "images"))
        self.assertEqual(self.phases, [("undistortion-cameras", "succeeded"), ("undistortion", "failed"),
                                       ("undistortion-colmap", "succeeded")])

    def test_the_time_limit_stops_the_job_without_a_second_attempt(self):
        def native(command):
            if "app.photo_undistorter" in command:
                raise subprocess.TimeoutExpired(command, 1)

        with self.assertRaises(TimeoutError):
            self.run_until_mask_conversion(native)
        self.assertEqual(self.phases[-1], ("undistortion", "timed_out"))


if __name__ == "__main__":
    unittest.main()
