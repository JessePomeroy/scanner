from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.phone_positions import PhonePositionsError
from app.photo_pairs import (
    MAXIMUM_ANGLE_DEGREES, MAXIMUM_CANDIDATES, likely_pairs, loosely_matched_photos, match_photos,
)
from test_phone_positions import orbit_frames

EVERY_PAIR = ["colmap", "exhaustive_matcher", "--database_path", "database.db", "--FeatureMatching.num_threads", "4"]


def name(index: int) -> str:
    return f"frame_{index:06d}.jpg"


class PhotoPairTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "metadata").mkdir()
        (self.root / "object_logs").mkdir()
        self.phases: list[str] = []

    def capture(self, frames: list[dict]) -> list[str]:
        (self.root / "metadata/frames.json").write_text(json.dumps(frames))
        names = [frame["image"].removeprefix("images/") for frame in frames]
        with closing(sqlite3.connect(self.root / "database.db")) as database, database:
            database.execute("CREATE TABLE images (image_id INTEGER PRIMARY KEY, name TEXT)")
            database.execute("CREATE TABLE two_view_geometries (pair_id INTEGER PRIMARY KEY, rows INTEGER)")
            # COLMAP numbers photos in the order it read them, which need not be capture order.
            database.executemany("INSERT INTO images (name) VALUES (?)", [(item,) for item in reversed(names)])
        return names

    def matcher(self, matches=lambda first, second: True, fail: str | None = None):
        """Stand in for COLMAP: every listed pair is recorded, and ``matches`` says which share points."""
        def execute(phase, command):
            self.phases.append(phase)
            if phase == fail:
                raise RuntimeError(f"Object {phase} failed")
            if command[1] != "matches_importer":
                return self.assertEqual(command, EVERY_PAIR)
            self.assertEqual([command[0], *command[2:6]], [EVERY_PAIR[0], *EVERY_PAIR[2:]])
            pairs = [line.split() for line in Path(command[-1]).read_text().splitlines()]
            with closing(sqlite3.connect(self.root / "database.db")) as database, database:
                ids = dict(database.execute("SELECT name, image_id FROM images"))
                for pair in pairs:
                    first, second = sorted(ids[item] for item in pair)
                    database.execute("INSERT OR IGNORE INTO two_view_geometries VALUES (?, ?)",
                                     (first * 2147483647 + second, 100 if matches(*pair) else 0))
        return execute

    def test_orbit_pairs_close_the_loop_and_skip_opposite_sides(self):
        names = self.capture(orbit_frames(120))
        pairs = set(likely_pairs(self.root, names))
        self.assertIn((name(0), name(119)), pairs)
        self.assertNotIn((name(0), name(60)), pairs)
        # 3 degrees per photo: only partners up to 75 degrees away on either side remain.
        steps = {min(b - a, 120 - b + a) for a, b in ((int(x[6:12]), int(y[6:12])) for x, y in pairs)}
        self.assertEqual(steps, set(range(1, int(MAXIMUM_ANGLE_DEGREES / 3) + 1)))

    def test_large_captures_grow_with_the_photo_count_not_its_square(self):
        names = self.capture(orbit_frames(600))
        self.assertLessEqual(len(likely_pairs(self.root, names)), 600 * (MAXIMUM_CANDIDATES + 1))
        self.assertLessEqual(len(likely_pairs(self.root, names, 20)), 600 * 21)

    def test_photos_without_a_position_are_paired_with_every_photo(self):
        frames = orbit_frames(80)
        del frames[7]["camera_transform"]
        frames[50]["tracking_state"] = "limited"
        pairs = likely_pairs(self.root, self.capture(frames))
        for index in (7, 50):
            self.assertEqual(sum(name(index) in pair for pair in pairs), 79)

    def test_moderate_position_noise_keeps_neighbors_and_the_closed_loop(self):
        frames, random = orbit_frames(120), np.random.default_rng(0)
        for frame in frames:
            transform = np.array(frame["camera_transform"])
            angles = np.radians(random.normal(0, 5, 2))
            for (first, second), angle in zip(((0, 1), (1, 2)), angles):
                turn = np.eye(3)
                turn[[first, second], [first, second]] = np.cos(angle)
                turn[first, second], turn[second, first] = -np.sin(angle), np.sin(angle)
                transform[:3, :3] = turn @ transform[:3, :3]
            transform[:3, 3] += random.normal(0, 0.05, 3)
            frame["camera_transform"] = transform.tolist()
        pairs = set(likely_pairs(self.root, self.capture(frames)))
        for index in range(120):
            for step in range(1, 11):
                self.assertIn(tuple(sorted((name(index), name((index + step) % 120)))), pairs)

    def test_every_pair_is_matched_when_positions_cannot_be_relied_on(self):
        def restart(frames):
            # Tracking starts over halfway in a frame turned half a circle.
            for frame in frames[40:]:
                transform = np.array(frame["camera_transform"])
                frame["camera_transform"] = (np.diag([-1.0, 1, -1, 1]) @ transform).tolist()

        def lost_track(frames):
            for frame in frames[40:]:
                frame["tracking_state"] = "limited"

        def one_spot(frames):
            for frame in frames:
                for row in frame["camera_transform"][:3]:
                    row[3] = 0

        def turning_object(frames):
            for frame, shift in zip(frames, np.random.default_rng(0).normal(0, 0.06, (len(frames), 3))):
                frame["camera_transform"] = np.array(frames[0]["camera_transform"])
                frame["camera_transform"][:3, 3] = shift
            for frame in frames:
                frame["camera_transform"] = frame["camera_transform"].tolist()

        def missing(frames):
            for frame in frames:
                del frame["camera_transform"]

        def spaces(frames):
            frames[3]["image"] = "images/frame 3.jpg"

        for damage, count, reason in ((restart, 80, "turned 1[0-9]+ degrees"),
                                      (lost_track, 80, "only 40 of 80"), (one_spot, 80, "0.000 m apart"),
                                      (turning_object, 80, "moved only"), (missing, 80, "0 of 80"), (spaces, 80, "photo name"),
                                      (lambda frames: None, 40, "few enough")):
            with self.subTest(reason=reason):
                frames = orbit_frames(count)
                damage(frames)
                (self.root / "database.db").unlink(missing_ok=True)
                self.phases.clear()
                self.capture(frames)
                result = match_photos(self.root, EVERY_PAIR, self.matcher())
                self.assertEqual((self.phases, result["matched"]), (["matching"], "every_pair"))
                self.assertRegex(result["reason"], reason)

    def test_likely_pairs_alone_are_matched_and_recorded(self):
        pairs = likely_pairs(self.root, self.capture(orbit_frames(120)))
        result = match_photos(self.root, EVERY_PAIR, self.matcher())
        self.assertEqual(self.phases, ["matching-nearby"])
        self.assertEqual(result, {"matched": "likely_pairs", "photo_count": 120, "pair_count": len(pairs),
                                  "every_pair_count": 7140, "loose_photos": []})

    def test_a_photo_that_matches_none_of_its_neighbors_is_tried_with_every_photo(self):
        pairs = likely_pairs(self.root, self.capture(orbit_frames(120)))
        result = match_photos(self.root, EVERY_PAIR, self.matcher(lambda *pair: name(9) not in pair))
        self.assertEqual(self.phases, ["matching-nearby", "matching-loose"])
        self.assertEqual(result["loose_photos"], [name(9)])
        self.assertEqual(result["pair_count"], len(pairs) + 119 - sum(name(9) in pair for pair in pairs))
        extra = (self.root / "object_logs/matching-loose-pairs.txt").read_text().splitlines()
        self.assertEqual(len(extra), 119)

    def test_groups_that_do_not_match_each_other_fall_back_to_every_pair(self):
        self.capture(orbit_frames(120))
        result = match_photos(self.root, EVERY_PAIR,
                              self.matcher(lambda first, second: (first < name(80)) == (second < name(80))))
        self.assertEqual(self.phases, ["matching-nearby", "matching"])
        self.assertIn("40 of 120 photos", result["reason"])

    def test_a_failed_round_falls_back_to_every_pair(self):
        for failing in ("matching-nearby", "matching-loose"):
            with self.subTest(failing=failing):
                (self.root / "database.db").unlink(missing_ok=True)
                self.phases.clear()
                self.capture(orbit_frames(120))
                match_photos(self.root, EVERY_PAIR, self.matcher(lambda *pair: name(9) not in pair, fail=failing))
                self.assertEqual(self.phases[-2:], [failing, "matching"])

    def test_the_time_limit_is_not_mistaken_for_a_failed_round(self):
        self.capture(orbit_frames(120))

        def out_of_time(phase, command):
            self.phases.append(phase)
            raise TimeoutError("Object reconstruction exceeded its time limit")

        with self.assertRaises(TimeoutError):
            match_photos(self.root, EVERY_PAIR, out_of_time)
        self.assertEqual(self.phases, ["matching-nearby"])

    def test_loose_photos_have_few_partners_or_sit_outside_the_largest_group(self):
        names = self.capture(orbit_frames(60))
        few = {name(0)}
        # Photo 0 matches five others; 45 to 59 only match each other.
        self.matcher(lambda first, second: (int(second[6:12]) <= 5 or not few & {first, second})
                     and (first < name(45)) == (second < name(45)))(
            "matching-nearby", ["colmap", "matches_importer", *EVERY_PAIR[2:], str(self.every_pair_list(names))])
        self.assertEqual(loosely_matched_photos(self.root / "database.db"), few | set(names[45:]))

    def every_pair_list(self, names: list[str]) -> Path:
        path = self.root / "pairs.txt"
        path.write_text("".join(f"{a} {b}\n" for i, a in enumerate(names) for b in names[i + 1:]))
        return path


if __name__ == "__main__":
    unittest.main()
