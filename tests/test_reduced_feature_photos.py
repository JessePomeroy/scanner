"""Features read from small copies must be stored as if read from the original photos."""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import colmap_runner
from app.colmap_runner import (
    ColmapConfig, inspect_colmap_images, prepare_colmap_sparse_execution,
    record_colmap_intake, restore_colmap_photo_pixels,
)

ORIENTATION, FOCAL_LENGTH_35MM, FOCAL_PLANE_X_RESOLUTION = 0x0112, 0xA405, 0xA20E


def textured(size: tuple[int, int]) -> Image.Image:
    noise = np.random.default_rng(size[0]).integers(0, 255, (size[1] // 16, size[0] // 16, 3), dtype=np.uint8)
    return Image.fromarray(noise).resize(size, Image.Resampling.BICUBIC)


def write_photo(path: Path, size: tuple[int, int], *, image_format: str = "JPEG", exif_ifd=None, orientation=None) -> None:
    exif = Image.Exif()
    if orientation:
        exif[ORIENTATION] = orientation
    if exif_ifd:
        exif.get_ifd(0x8769).update(exif_ifd)
    path.parent.mkdir(parents=True, exist_ok=True)
    textured(size).save(path, image_format, exif=exif)


def image_path(command: list[str]) -> Path:
    return Path(command[command.index("--image_path") + 1])


class ReducedPhotoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.images = self.root / "images"
        self.reduced = self.root / "reduced"
        self.reduced.mkdir()

    def prepare(self, **options):
        return prepare_colmap_sparse_execution(
            self.root, ColmapConfig(), reduced_photos=self.reduced, threads=4, **options)

    def write_database(self, *cameras):
        """Each camera is (width, height, focal, photo names); every photo gets one keypoint."""
        with closing(sqlite3.connect(self.root / "database.db")) as db, db:
            db.execute("CREATE TABLE cameras (camera_id INTEGER PRIMARY KEY, model INTEGER, width INTEGER, height INTEGER, params BLOB)")
            db.execute("CREATE TABLE images (image_id INTEGER PRIMARY KEY, name TEXT, camera_id INTEGER)")
            db.execute("CREATE TABLE keypoints (image_id INTEGER, rows INTEGER, cols INTEGER, data BLOB)")
            for width, height, focal, names in cameras:
                camera = db.execute("INSERT INTO cameras VALUES (NULL, 2, ?, ?, ?)", (
                    width, height, struct.pack("<4d", focal, width / 2, height / 2, 0))).lastrowid
                for name in names:
                    image = db.execute("INSERT INTO images VALUES (NULL, ?, ?)", (name, camera)).lastrowid
                    db.execute("INSERT INTO keypoints VALUES (?, 1, 6, ?)", (
                        image, struct.pack("<6f", 10, 20, 1, 2, 3, 4)))

    def rows(self, query):
        with closing(sqlite3.connect(self.root / "database.db")) as db:
            return db.execute(query).fetchall()

    def test_large_photos_are_read_small_and_other_groups_from_the_originals(self):
        write_photo(self.images / "a.jpg", (3024, 4032), orientation=6)
        write_photo(self.images / "nested/b.jpg", (1200, 1600))
        write_photo(self.images / "c.png", (2000, 1000), image_format="PNG")
        write_photo(self.images / "d.jpg", (2000, 1000))
        commands, groups = self.prepare()
        self.assertEqual(groups, inspect_colmap_images(self.root))
        self.assertEqual(list(groups), ["3024x4032", "2000x1000", "1200x1600"])
        # c.png cannot be shrunk while decoding, so its whole group stays full size.
        self.assertEqual([image_path(command) for command in commands[:-2]],
                         [self.reduced, self.images, self.images])
        self.assertEqual(image_path(commands[-1]), self.images)
        with Image.open(self.reduced / "a.jpg") as small:
            self.assertEqual((small.size, small.mode, small.getexif()[ORIENTATION]), ((1200, 1600), "L", 6))

    def test_photos_already_small_enough_run_the_original_command(self):
        write_photo(self.images / "a.jpg", (1200, 1600))
        commands, _ = self.prepare()
        self.assertEqual(commands, prepare_colmap_sparse_execution(self.root, ColmapConfig())[0])
        self.assertEqual(list(self.reduced.iterdir()), [])

    def test_focal_length_in_original_pixels_keeps_the_original_photo(self):
        write_photo(self.images / "a.jpg", (2000, 1000), exif_ifd={FOCAL_PLANE_X_RESOLUTION: 3000.0})
        commands, _ = self.prepare()
        self.assertEqual(image_path(commands[0]), self.images)

    def test_damaged_photos_and_symbolic_links_are_rejected(self):
        write_photo(self.images / "a.jpg", (2000, 1000))
        data = (self.images / "a.jpg").read_bytes()
        for damaged in (data[:len(data) // 2], b"not a photo", b""):
            (self.images / "b.jpg").write_bytes(damaged)
            with self.subTest(size=len(damaged)), self.assertRaisesRegex(ValueError, "Unable to decode.*b.jpg"):
                self.prepare()
        (self.images / "b.jpg").unlink()
        (self.images / "b.jpg").symlink_to(self.images / "a.jpg")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.prepare()

    def test_time_limit_stops_before_the_remaining_photos(self):
        for index in range(20):
            write_photo(self.images / f"{index:02}.jpg", (32, 32))
        started = []

        def slow(images, destination, name):
            started.append(name)
            time.sleep(.1)
            return 32, 32

        with patch.object(colmap_runner, "_reduce_photo", side_effect=slow), self.assertRaises(TimeoutError):
            self.prepare(timeout_seconds=.05)
        self.assertLess(len(started), 12)

    def test_cameras_and_keypoints_return_to_original_pixels_and_pass_intake(self):
        groups = {"3024x4032": ["a.jpg", "c.jpg"], "1200x1600": ["b.jpg"]}
        self.write_database((1200, 1600, 1920, ["a.jpg", "c.jpg"]), (1200, 1600, 1920, ["b.jpg"]))
        restore_colmap_photo_pixels(self.root, groups)
        restore_colmap_photo_pixels(self.root, groups)  # Already restored: nothing changes.
        cameras = [(w, h, struct.unpack("<4d", p)) for w, h, p in self.rows("SELECT width, height, params FROM cameras")]
        self.assertEqual(cameras, [(3024, 4032, (4838.4, 1512, 2016, 0)), (1200, 1600, (1920, 600, 800, 0))])
        keypoints = [struct.unpack("<6f", data) for data, in self.rows("SELECT data FROM keypoints ORDER BY image_id")]
        np.testing.assert_allclose(keypoints[0], np.array([10, 20, 1, 2, 3, 4]) * 2.52, rtol=1e-6)
        self.assertEqual(keypoints[0], keypoints[1])
        self.assertEqual(keypoints[2], (10, 20, 1, 2, 3, 4))
        self.assertEqual(record_colmap_intake(self.root, groups, ColmapConfig())["camera_count"], 2)

    def test_a_camera_of_any_other_size_is_still_rejected(self):
        self.write_database((1000, 1600, 1920, ["a.jpg"]))
        restore_colmap_photo_pixels(self.root, {"3024x4032": ["a.jpg"]})
        with self.assertRaisesRegex(ValueError, "dimensions do not match"):
            record_colmap_intake(self.root, {"3024x4032": ["a.jpg"]}, ColmapConfig())

    @unittest.skipUnless(os.environ.get("SCANNER_TEST_COLMAP"), "Set SCANNER_TEST_COLMAP for native verification")
    def test_native_cameras_match_reading_the_original_photos(self):
        write_photo(self.images / "a.jpg", (3024, 4032), orientation=6, exif_ifd={FOCAL_LENGTH_35MM: 26})
        write_photo(self.images / "b.jpg", (2001, 1333))
        write_photo(self.images / "c.jpg", (800, 600))
        config = ColmapConfig(executable=os.environ["SCANNER_TEST_COLMAP"], use_gpu=False)
        results = []
        for reduced in (None, self.reduced):
            commands, groups = prepare_colmap_sparse_execution(self.root, config, reduced_photos=reduced)
            for command in commands[:-2]:
                result = subprocess.run([*command, "--FeatureExtraction.max_image_size", "1600"], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            if reduced:
                restore_colmap_photo_pixels(self.root, groups)
            record_colmap_intake(self.root, groups, config)
            cameras = self.rows("SELECT width, height, prior_focal_length, params FROM cameras ORDER BY camera_id")
            priors = self.rows("SELECT gravity, position FROM pose_priors ORDER BY pose_prior_id")
            extents = [np.frombuffer(data, "<f4").reshape(-1, 6)[:, :2].max(axis=0)
                       for data, in self.rows("SELECT data FROM keypoints ORDER BY image_id")]
            results.append((cameras, priors, extents))
            (self.root / "database.db").unlink()
        (before, priors, extents), (after, reduced_priors, reduced_extents) = results
        self.assertEqual([row[:3] for row in before], [row[:3] for row in after])
        for old, new in zip(before, after, strict=True):
            np.testing.assert_allclose(struct.unpack("<4d", new[3]), struct.unpack("<4d", old[3]), rtol=1e-3)
        self.assertEqual(priors, reduced_priors)
        np.testing.assert_allclose(extents, reduced_extents, rtol=.02)


if __name__ == "__main__":
    unittest.main()
