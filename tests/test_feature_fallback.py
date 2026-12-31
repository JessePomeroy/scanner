"""Small photo copies only save time: when they fail to give cameras, the photos themselves are used."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import object_pipeline
from app.colmap_runner import SMALL_COPIES_PREFIX, prepare_colmap_sparse_execution
from app.job_recovery import reconcile_interrupted_jobs
from app.jobs import JobStore
from app.mask_generator import generate_mask_proposals
from app.sam2_generator import Sam2Runtime
from app.scan_metadata import load_scan_metadata
from app.scan_package import validate_and_report_scan
from heavy_work_fixture import isolated_heavy_work
from test_sam2_generator import fake_worker, single_box_scan


class CamerasFound(Exception):
    """The photos are aligned; later steps are covered elsewhere."""


class FeatureFallbackTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        single_box_scan(self.root)
        with patch.object(Sam2Runtime, "validate"), patch("app.sam2_generator.subprocess.run", side_effect=fake_worker):
            generation = generate_mask_proposals(self.root, load_scan_metadata(self.root / "metadata").frames)
        self.replace("generate_mask_proposals", return_value=generation)
        self.replace("restore_colmap_photo_pixels")
        self.replace("record_colmap_intake", return_value={"registered_image_count": 99})
        self.replace("build_colmap_dense_commands", side_effect=CamerasFound)
        self.extractions = []  # (which photos, whether a database was already there)

    def replace(self, name, **options):
        return self.enterContext(patch.object(object_pipeline, name, **options))

    def find_cameras(self, small_result=0, full_result=0, later=lambda step: 0):
        """Run up to the cameras. Each result is COLMAP's exit code, or an exception it raises."""
        def native(command, **kwargs):
            if command[1] != "feature_extractor":
                return SimpleNamespace(returncode=later(command[1]))
            database = self.root / "database.db"
            small = bool(self.small_copies())
            kind = "small" if small else "full"
            # One command runs per photo size; note only the first of each round.
            if not self.extractions or self.extractions[-1][0] != kind:
                self.extractions.append((kind, database.exists()))
            database.write_text("partial")
            result = small_result if small else full_result
            if isinstance(result, Exception):
                raise result
            return SimpleNamespace(returncode=result)

        with patch.object(object_pipeline.subprocess, "run", side_effect=native):
            object_pipeline.reconstruct_object(validate_and_report_scan(self.root), "preview")

    def intake(self, from_small_copies):
        """Count the aligned photos: this many, or this error, from small copies and enough from full-size photos."""
        def count(*args, **options):
            aligned = from_small_copies if self.extractions[-1][0] == "small" else 99
            if isinstance(aligned, Exception):
                raise aligned
            return {"registered_image_count": aligned}
        return count

    def small_copies(self):
        return list(self.root.glob(f"{SMALL_COPIES_PREFIX}*"))

    def recorded(self):
        return json.loads((self.root / "metadata/processing.json").read_text())["steps"]["photo_preparation"]

    def assert_started_over(self, reason):
        # The second extraction starts without the first one's database or copies.
        self.assertEqual(self.extractions[-1], ("full", False))
        self.assertEqual(self.small_copies(), [])
        self.assertEqual(self.recorded()["features_from"], "full_size_photos")
        self.assertRegex(self.recorded()["small_copies_error"], reason)

    def test_working_small_copies_are_used_and_recorded(self):
        with self.assertRaises(CamerasFound):
            self.find_cameras()
        self.assertEqual(self.extractions, [("small", False)])
        self.assertEqual(self.small_copies(), [])
        self.assertEqual(self.recorded()["features_from"], "small_copies")

    def test_failed_extraction_starts_over_with_the_photos(self):
        for result in (1, -signal.SIGKILL):
            with self.subTest(result=result):
                with self.assertRaises(CamerasFound):
                    self.find_cameras(small_result=result)
                self.assertEqual(self.extractions, [("small", False), ("full", False)])
                self.assert_started_over("features-1 failed")
            self.reset()

    def test_failure_around_extraction_starts_over_with_the_photos(self):
        def prepare(*args, reduced_photos=None, **options):
            if reduced_photos is not None:
                raise MemoryError
            return prepare_colmap_sparse_execution(*args, **options)

        for name, effect, reason in (
            ("prepare_colmap_sparse_execution", prepare, "MemoryError"),
            ("restore_colmap_photo_pixels", ValueError("Unexpected COLMAP camera model"), "camera model"),
            ("record_colmap_intake", self.intake(ValueError("image intake mismatch")), "intake mismatch"),
        ):
            with self.subTest(name):
                with patch.object(object_pipeline, name, side_effect=effect), self.assertRaises(CamerasFound):
                    self.find_cameras()
                self.assert_started_over(reason)
            self.reset()

    def test_photos_that_do_not_align_from_small_copies_start_over(self):
        def fail_first(step):
            return lambda command: int(command == step and self.extractions[-1][0] == "small")

        for step, reason in (("exhaustive_matcher", "matching failed"), ("mapper", "mapping failed")):
            with self.subTest(step):
                with self.assertRaises(CamerasFound):
                    self.find_cameras(later=fail_first(step))
                self.assert_started_over(reason)
            self.reset()
        with patch.object(object_pipeline, "record_colmap_intake", side_effect=self.intake(2)), \
                self.assertRaises(CamerasFound):
            self.find_cameras()
        self.assert_started_over("Too few photos aligned")

    def test_photos_that_never_align_are_tried_twice_and_named(self):
        with patch.object(object_pipeline, "record_colmap_intake", return_value={"registered_image_count": 2}), \
                self.assertRaisesRegex(RuntimeError, "Too few photos aligned"):
            self.find_cameras()
        self.assertEqual(self.extractions, [("small", False), ("full", False)])

    def reset(self):
        """Give the next case the fresh workspace the pipeline insists on."""
        self.doCleanups()
        self.setUp()

    def test_stop_signal_is_not_answered_by_starting_over(self):
        with self.assertRaisesRegex(RuntimeError, "features-1 failed"):
            self.find_cameras(small_result=-signal.SIGTERM)
        self.assertEqual(self.extractions, [("small", False)])
        self.assertEqual(self.small_copies(), [])

    def test_job_out_of_time_is_not_started_over(self):
        preset = object_pipeline.ObjectPreset(1600, 960, 1, 1, 0)
        with patch.dict(object_pipeline.OBJECT_PRESETS, preview=preset), \
                self.assertRaisesRegex(TimeoutError, "exceeded the reconstruction time limit"):
            self.find_cameras()
        self.assertEqual((self.extractions, self.small_copies()), ([], []))

    def test_full_disk_is_named_instead_of_tried_again(self):
        with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=1_000_000)), \
                self.assertRaisesRegex(RuntimeError, "The disk is full"):
            self.find_cameras(small_result=1)
        self.assertEqual(self.extractions, [("small", False)])
        self.assertFalse((self.root / "database.db").exists())

    def test_damaged_photo_is_still_rejected_by_name(self):
        photo = sorted((self.root / "images").iterdir())[1]

        def damage(*args, **kwargs):
            photo.write_bytes(photo.read_bytes()[:200])
            return prepare_colmap_sparse_execution(*args, **kwargs)

        with patch.object(object_pipeline, "prepare_colmap_sparse_execution", side_effect=damage), \
                self.assertRaisesRegex(ValueError, f"Unable to decode.*{photo.name}"):
            self.find_cameras()
        self.assertEqual(self.extractions, [])

    def test_failure_of_both_reports_the_photos_failure(self):
        with self.assertRaisesRegex(RuntimeError, "features-full-size-1 failed"):
            self.find_cameras(small_result=1, full_result=1)
        self.assertEqual(len(self.extractions), 2)


class KilledServiceTests(unittest.TestCase):
    def test_restart_removes_small_copies_and_keeps_everything_else(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            capture = root / "processing/killed/capture"
            copies = capture / f"{SMALL_COPIES_PREFIX}abc"
            for path in (copies / "frame_1.jpg", capture / "images/frame_1.jpg", capture / "database.db"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"data")
            jobs = JobStore(root / "jobs")
            jobs.create("killed")
            for stage in ("validating", "reconstructing"):
                jobs.update("killed", status="processing", stage=stage, message="fixture")
            recovered, = reconcile_interrupted_jobs(
                jobs, processing_dir=root / "processing", completed_dir=root / "completed", failed_dir=root / "failed")
            preserved = Path(recovered.outputs["package_dir"]) / "capture"
            self.assertEqual(recovered.status, "failed")
            self.assertEqual({path.name for path in preserved.iterdir()}, {"images", "database.db"})


if __name__ == "__main__":
    unittest.main()
