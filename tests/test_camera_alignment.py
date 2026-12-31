from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import camera_alignment
from app.camera_alignment import align_cameras
from app.phone_positions import load_phone_positions
from test_phone_positions import orbit_frames

PHOTOS = 10
PHONE_PHASES = ["mapping-phone-points", "mapping-phone-cameras", "mapping-phone-new-points", "mapping-phone-refine"]
FEWER = ["--fewer-corrections", "2"]


def write_scan(root: Path, frames: list[dict], unmatched: set[int] = frozenset(), weak: int | None = None) -> None:
    """A synthetic capture: phone positions plus perfect matches seen from those places.

    The ``weak`` photo fits only 24 of its 40 matches: most, but too few to trust.
    """
    (root / "metadata").mkdir()
    (root / "sparse").mkdir()
    (root / "metadata/frames.json").write_text(json.dumps(frames))
    points = np.random.default_rng(1).uniform(-0.1, 0.1, (40, 3))
    database = sqlite3.connect(root / "database.db")
    database.executescript(
        "CREATE TABLE images (image_id, name, camera_id); CREATE TABLE cameras (camera_id, model, width, height);"
        "CREATE TABLE keypoints (image_id, rows, cols, data);"
        "CREATE TABLE two_view_geometries (pair_id, rows, data)")
    database.execute("INSERT INTO cameras VALUES (1, 2, 1440, 1920)")
    positions = load_phone_positions(root)
    for index in range(PHOTOS):
        name = f"frame_{index:06d}.jpg"
        seen = (points - positions[name].center) @ positions[name].rotation.T
        pixels = np.zeros((40, 6), "<f4")
        pixels[:, :2] = seen[:, :2] / seen[:, 2:] * 1440 + (720, 960)
        if index == weak:
            pixels[24:, :2] += 300
        database.execute("INSERT INTO images VALUES (?, ?, 1)", (index + 1, name))
        database.execute("INSERT INTO keypoints VALUES (?, 40, 6, ?)", (index + 1, pixels.tobytes()))
        for other in range(index):
            count = 5 if {index, other} & unmatched else 40  # Five is too few for COLMAP.
            matches = np.repeat(np.arange(count, dtype="<u4"), 2).tobytes()
            database.execute("INSERT INTO two_view_geometries VALUES (?, ?, ?)",
                             ((other + 1) * 2147483647 + index + 1, count, matches))
    database.commit()
    database.close()


def write_model(folder: Path, start: Path, *, photos: int = PHOTOS, moved: int = 0, error: float = 1.0) -> None:
    """COLMAP's binary form of the starting model, optionally damaged."""
    folder.mkdir(exist_ok=True)
    lines = [line.split() for line in (start / "images.txt").read_text().splitlines() if line][:photos]
    (folder / "cameras.bin").write_bytes(struct.pack("<QiiQQ4d", 1, 1, 2, 1440, 1920, 1440, 720, 960, 0))
    data = struct.pack("<Q", len(lines))
    for index, (image, *pose, camera, name) in enumerate(lines):
        pose = [float(value) for value in pose]
        if index < moved:
            pose[4] += 0.3
        data += struct.pack("<i7di", int(image), *pose, int(camera)) + name.encode() + b"\0" + struct.pack("<Q", 0)
    (folder / "images.bin").write_bytes(data)
    (folder / "points3D.bin").write_bytes(
        struct.pack("<Q", 2) + 2 * struct.pack("<Q3d3BdQ4i", 1, 0, 0, 0, 0, 0, 0, error, 2, 1, 1, 2, 1))


class AlignmentFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mapper = ["colmap", "mapper", "--output_path", str(self.root / "sparse")]
        self.commands, self.records = [], []
        self.phone_result = {}
        self.normal = {"mapping": PHOTOS, "mapping-retry": PHOTOS}
        self.problems = {}

    def execute(self, phase, command, *, limit_seconds=None):
        self.commands.append((phase, command))
        if phase.startswith("mapping-phone"):
            self.assertLessEqual(limit_seconds, camera_alignment.PHONE_LIMIT_SECONDS)
        else:
            self.assertIsNone(limit_seconds)
        if phase in self.problems:
            raise self.problems[phase]
        output = Path(command[command.index("--output_path") + 1])
        if phase == "mapping-phone-points":
            self.start = Path(command[command.index("--input_path") + 1])
        elif phase == "mapping-phone-refine":
            write_model(output, self.start, **self.phone_result)
        elif self.normal.get(phase):
            (output / "0").mkdir()
            (output / "0/images.bin").write_bytes(struct.pack("<Q", self.normal[phase]))

    def aligned_photos(self):
        try:
            return struct.unpack("<Q", (self.root / "sparse/0/images.bin").read_bytes()[:8])[0]
        except OSError as error:
            raise ValueError("no model") from error

    def align(self):
        align_cameras(self.root, self.mapper, FEWER, self.execute, minimum_photos=8,
                      aligned_photos=self.aligned_photos, record=self.records.append)

    @property
    def phases(self):
        return [phase for phase, _ in self.commands]


class PhoneStartTests(AlignmentFixture):
    def assert_normal_way(self, reason, phone_phases=()):
        self.align()
        self.assertEqual(self.phases, [*phone_phases, "mapping"])
        self.assertEqual(self.commands[-1][1], self.mapper + FEWER)
        self.assertEqual(self.records[-1]["method"], "photos_alone")
        self.assertRegex(self.records[-1]["phone_positions_not_used"], reason)
        self.assertEqual(self.aligned_photos(), PHOTOS)
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_good_phone_positions_replace_the_normal_mapping(self):
        write_scan(self.root, orbit_frames())
        self.align()
        self.assertEqual(self.phases, PHONE_PHASES)
        record, = self.records
        self.assertEqual((record["method"], record["photos"], record["pairs_fitting"], record["worst_photo_fitting"]),
                         ("phone_positions", PHOTOS, 1, 1))
        self.assertEqual(self.aligned_photos(), PHOTOS)
        self.assertEqual(list(self.root.glob(".*")), [])
        # Later steps get the same three files, with "up" near -Y like COLMAP's own models.
        cameras = camera_alignment._read_cameras(self.root / "sparse/0")
        for camera in cameras.values():
            np.testing.assert_allclose(-camera.rotation[1], [0, -1, 0], atol=1e-6)

    def test_photos_without_position_or_matches_are_left_for_colmap_to_add(self):
        frames = orbit_frames()
        frames[3]["tracking_state"] = "limited"
        write_scan(self.root, orbit_frames(), unmatched={7})
        (self.root / "metadata/frames.json").write_text(json.dumps(frames))
        original = self.execute

        def execute(phase, command, **options):
            original(phase, command, **options)
            if phase == "mapping-phone-points":
                self.starting = (self.start / "images.txt").read_text()

        self.execute = execute
        # The fake last step cannot add photos, so 8 of the 9 matched ones is short of the bound.
        self.assert_normal_way("only 8 of 9 matched photos", PHONE_PHASES)
        self.assertEqual(len(self.starting.split("\n\n")) - 1, 8)
        self.assertNotIn("frame_000003", self.starting)
        self.assertNotIn("frame_000007", self.starting)

    def test_positions_that_cannot_be_trusted_start_no_extra_command(self):
        def older(frames):
            for frame in frames:
                del frame["camera_transform"]

        def tracking_restarted(frames):
            for frame in frames[PHOTOS // 2:]:
                frame["camera_transform"][0][3] += 0.3

        def stuck(frames):
            for frame in frames:
                frame["camera_transform"] = frames[0]["camera_transform"]

        for change, reason in ((older, "only 0 of 10"), (tracking_restarted, "fit only"), (stuck, "apart")):
            with self.subTest(change.__name__):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                self.mapper = ["colmap", "mapper", "--output_path", str(self.root / "sparse")]
                self.commands = []
                write_scan(self.root, orbit_frames())
                frames = orbit_frames()
                change(frames)
                (self.root / "metadata/frames.json").write_text(json.dumps(frames))
                self.assert_normal_way(reason)

    def test_too_few_matched_photos_use_the_normal_way(self):
        write_scan(self.root, orbit_frames(), unmatched={0, 1, 2, 3, 4})
        self.assert_normal_way("only 5 photos have both")

    def test_a_scan_without_any_matches_uses_the_normal_way(self):
        write_scan(self.root, orbit_frames(), unmatched=set(range(PHOTOS)))
        self.assert_normal_way("no photos match")

    def test_an_unreadable_database_uses_the_normal_way(self):
        write_scan(self.root, orbit_frames())
        (self.root / "database.db").write_bytes(b"damaged")
        self.assert_normal_way("not a database")

    def test_any_failing_or_slow_phone_step_uses_the_normal_way(self):
        write_scan(self.root, orbit_frames())
        for index, phase in enumerate(PHONE_PHASES):
            for problem in (RuntimeError("step failed"), TimeoutError("step too slow"), OSError("cannot start")):
                with self.subTest(phase=phase, problem=problem):
                    self.commands, self.problems = [], {phase: problem}
                    if (self.root / "sparse/0/images.bin").exists():
                        (self.root / "sparse/0/images.bin").unlink()
                        (self.root / "sparse/0").rmdir()
                    self.assert_normal_way(str(problem), PHONE_PHASES[:index + 1])

    def test_a_poor_result_is_thrown_away(self):
        for result, reason in (
            ({"photos": 7}, "only 7 of 10"), ({"photos": 9}, "only 9 of 10"),
            ({"moved": 1}, "do not fit"), ({"moved": 5}, "do not fit"), ({"error": 2.5}, "do not fit"),
        ):
            with self.subTest(result):
                self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                self.mapper = ["colmap", "mapper", "--output_path", str(self.root / "sparse")]
                self.commands, self.phone_result = [], result
                write_scan(self.root, orbit_frames())
                self.assert_normal_way(reason, PHONE_PHASES)
                self.assertIn("pairs_fitting", self.records[-1])

    def test_one_photo_hanging_on_by_weak_matches_is_enough_to_reject_the_result(self):
        write_scan(self.root, orbit_frames(), weak=4)
        self.assert_normal_way("do not fit", PHONE_PHASES)
        # Everything else looks right: only this photo's own share of matches shows it.
        record = self.records[-1]
        self.assertEqual((record["photos"], record["pairs_fitting"], record["worst_photo_fitting"]), (PHOTOS, 1, 0.6))

    def test_an_unreadable_result_is_thrown_away(self):
        write_scan(self.root, orbit_frames())
        original = self.execute

        def execute(phase, command, **options):
            original(phase, command, **options)
            if phase == "mapping-phone-refine":
                model = Path(command[command.index("--output_path") + 1]) / "images.bin"
                model.write_bytes(model.read_bytes()[:-20])

        self.execute = execute
        self.assert_normal_way(".", PHONE_PHASES)

    def test_stopping_the_job_does_not_start_the_normal_way(self):
        write_scan(self.root, orbit_frames())
        self.problems = {"mapping-phone-cameras": KeyboardInterrupt()}
        with self.assertRaises(KeyboardInterrupt):
            self.align()
        self.assertEqual(self.phases, PHONE_PHASES[:2])

    def test_the_jobs_own_time_limit_still_ends_it(self):
        write_scan(self.root, orbit_frames())
        self.problems = dict.fromkeys([*PHONE_PHASES, "mapping"], TimeoutError("exceeded its time limit"))
        with self.assertRaisesRegex(TimeoutError, "exceeded its time limit"):
            self.align()
        self.assertEqual(self.phases, [PHONE_PHASES[0], "mapping"])


class MappingRetryTests(AlignmentFixture):
    def setUp(self):
        super().setUp()
        (self.root / "sparse").mkdir()

    def assert_retried(self, first, second, kept):
        self.align()
        self.assertEqual(self.phases, ["mapping", "mapping-retry"])
        retry = list(self.commands[1][1])
        self.assertNotEqual(retry[-1], self.mapper[-1])
        self.assertEqual(retry[:-1], self.mapper[:-1])
        self.assertEqual((self.records[-1]["method"], self.records[-1]["first_try_photos"],
                          self.records[-1]["second_try_photos"]), ("photos_alone_default_refinement", first, second))
        self.assertEqual(self.aligned_photos(), kept)
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_too_few_photos_are_tried_again_at_colmaps_own_pace(self):
        self.normal["mapping"] = 7
        self.assert_retried(7, PHOTOS, PHOTOS)

    def test_the_better_try_is_kept(self):
        self.normal.update({"mapping": 7, "mapping-retry": 4})
        self.assert_retried(7, 4, 7)

    def test_a_first_try_without_a_model_is_tried_again(self):
        self.normal["mapping"] = 0
        self.assert_retried(0, PHOTOS, PHOTOS)
        self.commands = []
        (self.root / "sparse/0/images.bin").unlink()
        (self.root / "sparse/0").rmdir()
        self.problems = {"mapping": RuntimeError("mapping failed")}
        self.assert_retried(0, PHOTOS, PHOTOS)

    def test_a_failed_second_try_keeps_the_first_result_or_its_error(self):
        self.normal["mapping"] = 7
        self.problems = {"mapping-retry": RuntimeError("retry failed")}
        self.assert_retried(7, 0, 7)
        self.problems["mapping"] = RuntimeError("mapping failed")
        with self.assertRaisesRegex(RuntimeError, "mapping failed"):
            self.align()

    def test_enough_photos_are_not_tried_again(self):
        self.normal["mapping"] = 8
        self.align()
        self.assertEqual(self.phases, ["mapping"])


if __name__ == "__main__":
    unittest.main()
