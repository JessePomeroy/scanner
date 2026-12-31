"""Scene scans find their cameras the quick way, and COLMAP's own way whenever that fails."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import colmap_runner
from app.colmap_runner import SMALL_COPIES_PREFIX, ColmapConfig, run_colmap_sparse_pipeline
from heavy_work_fixture import isolated_heavy_work
from test_camera_alignment import PHOTOS, write_model, write_scan
from test_phone_positions import orbit_frames

DEFAULTS = ["feature_extractor", "sequential_matcher", "mapper"]
PHONE_START = ["point_triangulator", "bundle_adjuster", "point_triangulator", "mapper", "color_extractor"]


class SceneCameraTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_heavy_work())
        self.capture()

    def capture(self, sizes=((1440, 1920),)):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # What COLMAP finds in the full-size photos.
        self.found = folder / "found"
        self.found.mkdir()
        write_scan(self.found, orbit_frames())
        with closing(sqlite3.connect(self.found / "database.db")) as database, database:
            database.execute("ALTER TABLE cameras ADD params")
            database.execute("DELETE FROM cameras")
            for camera, (width, height) in enumerate(sizes, 1):
                database.execute("INSERT INTO cameras VALUES (?, 2, ?, ?, ?)", (
                    camera, width, height, struct.pack("<4d", 1.2 * max(width, height), width / 2, height / 2, 0)))
            database.execute("UPDATE images SET camera_id = 1 + (image_id - 1) % ?", (len(sizes),))
        self.root = folder / "scan"
        (self.root / "images").mkdir(parents=True)
        (self.root / "metadata").mkdir()
        shutil.copy(self.found / "metadata/frames.json", self.root / "metadata")
        for index in range(PHOTOS):
            Image.new("L", sizes[index % len(sizes)], 128).save(self.root / f"images/frame_{index:06d}.jpg")
        self.commands: list[list[str]] = []
        self.timeouts: list[float | None] = []
        self.exit_codes: dict[tuple[bool, str], int] = {}  # By (quick steps?, command); others succeed.
        self.imported = {True: PHOTOS, False: PHOTOS}
        self.aligned = {True: PHOTOS, False: PHOTOS}
        self.records: list[tuple[str, dict]] = []
        self.quick = True

    def colmap(self, command, cwd=None, *, timeout=None, env=None):
        """Stand in for COLMAP. The first full-size feature step begins its own, slower way."""
        name = command[1]
        value = lambda option: Path(command[command.index(option) + 1])
        if name == "feature_extractor":
            small = value("--image_path").name.startswith(SMALL_COPIES_PREFIX)
            if not small and "--SiftExtraction.max_num_features" not in command:
                self.quick = False
        self.commands.append(command)
        self.timeouts.append(timeout)
        if code := self.exit_codes.get((self.quick, name)):
            raise subprocess.CalledProcessError(code, command)
        if name == "feature_extractor":
            self.extract(small)
        elif name == "point_triangulator" and not hasattr(self, "start"):
            self.start = value("--input_path")
        elif name == "mapper" and "--input_path" in command:
            write_model(value("--output_path"), self.start)
        elif name == "mapper" and self.aligned[self.quick]:
            model = value("--output_path") / "0"
            model.mkdir()
            (model / "images.bin").write_bytes(struct.pack("<Q", self.aligned[self.quick]))

    def extract(self, small):
        shutil.copy(self.found / "database.db", self.root / "database.db")
        with closing(sqlite3.connect(self.root / "database.db")) as database, database:
            database.execute("DELETE FROM images WHERE image_id > ?", (self.imported[self.quick],))
            if not small:
                return
            for camera, width, height in database.execute("SELECT camera_id, width, height FROM cameras").fetchall():
                small_width, small_height = colmap_runner._reduced_size(width, height)
                database.execute("UPDATE cameras SET width = ?, height = ?, params = ? WHERE camera_id = ?", (
                    small_width, small_height,
                    struct.pack("<4d", 1.2 * max(small_width, small_height), small_width / 2, small_height / 2, 0), camera))
                for image, data in database.execute(
                        "SELECT image_id, data FROM keypoints JOIN images USING (image_id) WHERE camera_id = ?", (camera,)).fetchall():
                    import numpy as np
                    pixels = np.frombuffer(data, "<f4") * np.float32(small_width / width)
                    database.execute("UPDATE keypoints SET data = ? WHERE image_id = ?", (pixels.tobytes(), image))

    def run_steps(self, config=None):
        if hasattr(self, "start"):
            del self.start
        with patch.object(colmap_runner, "run_command", side_effect=self.colmap):
            return run_colmap_sparse_pipeline(
                self.root, config, record=lambda name, values: self.records.append((name, json.loads(json.dumps(values)))))

    @property
    def steps(self):
        return [command[1] for command in self.commands]

    def assert_defaults_used(self, reason):
        """The last three commands are exactly COLMAP's own, and start from nothing."""
        self.assertEqual(self.commands[-3:], colmap_runner.build_colmap_sparse_commands(self.root))
        self.assertEqual(self.timeouts[-3:], [None] * 3)
        (name, record), = self.records
        self.assertEqual((name, record["method"]), ("camera_steps", "colmap_defaults"))
        self.assertRegex(record["quick_steps_not_used"], reason)
        self.assertEqual(self.photos_in_model(), PHOTOS)
        self.assertEqual(list(self.root.glob(".*")), [])

    def photos_in_model(self):
        return struct.unpack("<Q", (self.root / "sparse/0/images.bin").read_bytes()[:8])[0]

    def test_quick_steps_give_a_full_size_colored_model(self):
        self.assertEqual(self.run_steps(), self.root.resolve() / "sparse/0")
        self.assertEqual(self.steps, ["feature_extractor", "sequential_matcher", *PHONE_START])
        extract = self.commands[0]
        self.assertEqual(extract[extract.index("--FeatureExtraction.max_image_size") + 1], "1600")
        with closing(sqlite3.connect(self.root / "database.db")) as database:
            self.assertEqual(database.execute("SELECT width, height FROM cameras").fetchall(), [(1440, 1920)])
        color = self.commands[-1]
        self.assertEqual(color[color.index("--image_path") + 1], str(self.root.resolve() / "images"))
        self.assertEqual({color[color.index(f"--{side}_path") + 1] for side in ("input", "output")},
                         {str(self.root.resolve() / "sparse/0")})
        (name, record), = self.records
        self.assertEqual((name, record["method"]), ("camera_steps", "quick"))
        self.assertEqual(record["camera_alignment"]["method"], "phone_positions")
        # Ten photos are too few to choose pairs, and the record names what was done instead.
        self.assertEqual(record["photo_matching"]["matched"], "sequential_matcher")
        self.assertEqual(list(self.root.glob(".*")), [])
        self.assertEqual(json.loads((self.root / "metadata/colmap_intake.json").read_text())["registered_image_count"], PHOTOS)

    def test_photos_in_order_are_matched_after_the_likely_pairs(self):
        def likely(root, matcher, execute, *, candidates, pair_lists):
            self.assertEqual(pair_lists, self.root.resolve() / "metadata")
            execute("matching-nearby", [matcher[0], "matches_importer"])
            return {"matched": "likely_pairs"}

        with patch.object(colmap_runner, "match_photos", side_effect=likely):
            self.run_steps()
        self.assertEqual(self.steps[1:3], ["matches_importer", "sequential_matcher"])
        self.assertEqual(self.records[0][1]["photo_matching"], {"matched": "likely_pairs"})

    def test_captures_without_usable_phone_positions_keep_the_small_copies(self):
        for frames in (None, "damaged", [dict(frame, camera_transform=None) for frame in orbit_frames()]):
            with self.subTest(str(frames)[:20]):
                self.capture()
                details = self.root / "metadata/frames.json"
                details.unlink()
                if frames is not None:
                    details.write_text(frames if isinstance(frames, str) else json.dumps(frames))
                self.run_steps()
                # COLMAP's own mapper colors the points as it goes.
                self.assertEqual(self.steps, DEFAULTS)
                record = self.records[0][1]
                self.assertEqual((record["method"], record["camera_alignment"]["method"]), ("quick", "photos_alone"))
                self.assertIn("phone_positions_not_used", record["camera_alignment"])

    def test_photos_skipped_for_lack_of_graphics_memory_start_over(self):
        # COLMAP leaves out the photos it had no memory for and still reports success.
        self.imported[True] = 3
        self.run_steps()
        self.assertEqual(self.steps, ["feature_extractor", *DEFAULTS])
        self.assert_defaults_used(r"intake mismatch.*3/10 imported")

    def test_a_failing_quick_step_starts_over(self):
        for step, reason in (("feature_extractor", "features failed"), ("sequential_matcher", "matching failed"),
                             ("color_extractor", "colors failed")):
            for code in (1, -signal.SIGKILL):
                with self.subTest(step=step, code=code):
                    self.capture()
                    self.exit_codes[True, step] = code
                    self.run_steps()
                    self.assert_defaults_used(f"{reason} with exit code {code}")

    def test_too_few_aligned_photos_start_over(self):
        (self.root / "metadata/frames.json").unlink()
        self.aligned[True] = 7
        self.run_steps()
        self.assertEqual(self.steps, [*DEFAULTS, "mapper", *DEFAULTS])
        self.assert_defaults_used("only 7 of 10 photos aligned")
        self.assertEqual(self.records[0][1]["camera_alignment"]["second_try_photos"], 7)

    def test_defaults_may_align_as_few_photos_as_before(self):
        (self.root / "metadata/frames.json").unlink()
        self.aligned.update({True: 0, False: 4})
        self.run_steps()
        self.assertEqual(self.photos_in_model(), 4)

    def test_failure_of_both_reports_colmaps_own(self):
        self.imported.update({True: 3, False: 4})
        with self.assertRaisesRegex(ValueError, "4/10 imported"):
            self.run_steps()
        self.assertEqual(self.records[0][1]["method"], "colmap_defaults")

    def test_a_stop_signal_ends_the_scan(self):
        for step in ("feature_extractor", "sequential_matcher", *dict.fromkeys(PHONE_START)):
            for code in (-signal.SIGTERM, -signal.SIGINT):
                with self.subTest(step=step, code=code):
                    self.capture()
                    self.exit_codes[True, step] = code
                    with self.assertRaises(subprocess.CalledProcessError) as raised:
                        self.run_steps()
                    self.assertEqual(raised.exception.returncode, code)
                    self.assertEqual(self.steps[-1], step)
                    self.assertEqual((self.records, list(self.root.glob(".*"))), ([], []))

    def test_mixed_photo_sizes_keep_their_own_cameras(self):
        sizes = ((1440, 1920), (960, 1280))
        self.capture(sizes)
        self.run_steps()
        self.assertEqual(self.steps[:3], ["feature_extractor", "feature_extractor", "sequential_matcher"])
        with closing(sqlite3.connect(self.root / "database.db")) as database:
            self.assertEqual(database.execute("SELECT width, height FROM cameras").fetchall(), list(sizes))
        self.assertEqual(self.records[0][1]["method"], "quick")

    def test_feature_masks_and_earlier_results_are_left_to_colmaps_own_steps(self):
        self.run_steps(ColmapConfig(feature_mask_path=self.root / "masks"))
        self.assertEqual(self.steps, DEFAULTS)
        self.assertIn("feature masks", self.records[0][1]["quick_steps_not_used"])
        for existing in ("database.db", "sparse/0/images.bin"):
            with self.subTest(existing):
                self.capture()
                kept = self.root / existing
                kept.parent.mkdir(parents=True, exist_ok=True)
                kept.write_bytes(b"from the package")
                self.exit_codes[True, "feature_extractor"] = 1
                self.exit_codes[False, "feature_extractor"] = 1
                with self.assertRaises(subprocess.CalledProcessError):
                    self.run_steps()
                self.assertEqual(kept.read_bytes(), b"from the package")
                self.assertEqual(self.steps, ["feature_extractor"])
                self.assertIn("already has COLMAP results", self.records[0][1]["quick_steps_not_used"])


if __name__ == "__main__":
    unittest.main()
