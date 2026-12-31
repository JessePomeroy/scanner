"""A Scene scan computes depth once, and still finishes when that depth fails."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import colmap_runner, openmvs_runner  # noqa: E402
from app.artifacts import discover_standard_output_paths  # noqa: E402
from app.colmap_runner import ColmapConfig, build_colmap_dense_commands  # noqa: E402
from app.jobs import JobStore  # noqa: E402
from app.openmvs_runner import OpenMVSConfig, OpenMVSDepthError, run_openmvs_pipeline  # noqa: E402
from app.reconstruction_region import ReconstructionRegion, save_reconstruction_region  # noqa: E402
from app.report_writer import reconstruction_summary  # noqa: E402
from app.sparse_review import publish_sparse_review_checkpoint  # noqa: E402
from scan_fixtures import ScanFixtureMixin  # noqa: E402


def setUpModule():
    from heavy_work_fixture import isolated_heavy_work
    unittest.enterModuleContext(isolated_heavy_work())


def write_cloud(path: Path, count: int) -> None:
    header = (
        f"ply\nformat binary_little_endian 1.0\nelement vertex {count}\n"
        "property float x\nproperty float y\nproperty float z\n"
        "property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n"
    )
    path.write_bytes(header.encode() + struct.pack("<3f3B", 0.1, 0.1, 0.1, 1, 2, 3) * count)


class FakeTools:
    """Stands in for COLMAP and OpenMVS, including what they leave for each other."""

    def __init__(self, dense: Path):
        self.dense = dense
        self.ran: list[str] = []
        self.commands: list[list[str]] = []
        self.openmvs_points: int | None = 20_000  # None: the depth step always crashes.
        self.passing_crashes = 0
        self.oversized: dict[str, tuple[str, ...]] = {}  # Resolution levels a cloud is too big at.
        self.failing: str | None = None
        self.level = ""

    def __call__(self, command, cwd=None):
        depth = command[0] == "DensifyPointCloud" and "--pointcloud-file" not in command
        name = command[1] if command[0] == "colmap" else "depth" if depth else command[0]
        self.ran.append(name)
        if "--resolution-level" in command and depth:
            self.level = command[command.index("--resolution-level") + 1]
        self.commands.append(command)
        if name == self.failing:
            raise subprocess.CalledProcessError(1, command)
        if command[0].endswith("Mesh") and not Path(command[1]).is_file():
            raise subprocess.CalledProcessError(1, command)
        if name == "image_undistorter":
            (self.dense / "images").mkdir(exist_ok=True)
            Image.new("RGB", (8, 6)).save(self.dense / "images/frame_000001.jpg")
        elif name == "model_converter":
            write_cloud(Path(command[command.index("--output_path") + 1]), 7)
        elif name == "patch_match_stereo":
            (self.dense / "stereo").mkdir()
        elif name == "stereo_fusion":
            write_cloud(self.dense / "fused.ply", 30_000)
        elif name == "InterfaceCOLMAP":
            (self.dense / "scene.mvs").touch()
            if (self.dense / "fused.ply").is_file():
                write_cloud(self.dense / "scene.ply", 30_000)
            if (self.dense / "stereo").is_dir():
                (self.dense / "depth0000.dmap").write_bytes(b"too large")
        elif depth:
            # The real tool crashes on COLMAP's depth maps.
            if self.openmvs_points is None or list(self.dense.glob("depth*.dmap")):
                raise subprocess.CalledProcessError(1, command)
            if self.passing_crashes:
                self.passing_crashes -= 1
                (self.dense / "depth0000.dmap").write_bytes(b"half written")
                raise subprocess.CalledProcessError(-11, command)
            write_cloud(self.output(command), self.openmvs_points)
            self.output(command).with_suffix(".mvs").touch()
        elif name == "DensifyPointCloud":  # Cropping writes the cloud but no scene.
            write_cloud(self.output(command), 12_000)
        elif name == "ReconstructMesh":
            write_cloud(self.dense / "scene_mesh.ply", 9)
        elif name == "TextureMesh":
            (self.dense / "scene_textured.obj").write_text("mesh")

        for cloud, levels in self.oversized.items():
            if self.level in levels and (self.dense / cloud).is_file():
                header, points = (self.dense / cloud).read_bytes().split(b"\nproperty float x", 1)
                header = header.rsplit(b" ", 1)[0] + b" 10000001"
                (self.dense / cloud).write_bytes(header + b"\nproperty float x" + points)

    @staticmethod
    def output(command) -> Path:
        return Path(command[command.index("-o") + 1]).with_suffix(".ply")


class SparseModelTests(unittest.TestCase):
    def test_later_steps_get_the_model_with_the_most_photos(self):
        for photos in ([4, 254, 12], [254, 4], [7, 7], [9]):
            with self.subTest(photos=photos), tempfile.TemporaryDirectory() as folder:
                sparse = Path(folder) / "sparse"
                for index, count in enumerate(photos):
                    (sparse / str(index)).mkdir(parents=True)
                    (sparse / str(index) / "images.bin").write_bytes(struct.pack("<Q", count))
                    (sparse / str(index) / "was").write_text(str(index))
                colmap_runner.promote_largest_sparse_model(Path(folder))
                best = photos.index(max(photos))
                self.assertEqual((sparse / "0/was").read_text(), str(best))
                self.assertEqual((sparse / str(best) / "was").read_text(), "0")
                self.assertEqual(len(list(sparse.iterdir())), len(photos))

    def test_scan_with_a_failed_first_start_reports_every_photo(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def tools(command, cwd=None):
                if command[1] == "mapper":
                    for name, count in (("0", 2), ("1", 3)):
                        (root / "sparse" / name).mkdir()
                        (root / "sparse" / name / "images.bin").write_bytes(struct.pack("<Q", count))

            commands = [["colmap", name] for name in ("feature_extractor", "matcher", "mapper")]
            with (
                patch.object(colmap_runner, "run_command", tools),
                patch.object(
                    colmap_runner, "prepare_colmap_sparse_execution", return_value=(commands, {})
                ),
                patch.object(
                    colmap_runner, "verify_colmap_image_intake",
                    side_effect=lambda *_: {"input_image_count": 3},
                ),
            ):
                colmap_runner.run_colmap_sparse_pipeline(root, ColmapConfig())
            intake = json.loads((root / "metadata/colmap_intake.json").read_text())
            self.assertEqual(intake["registered_image_count"], 3)
            self.assertEqual(intake["status"], "checks_passed")


class OpenMVSDepthTests(ScanFixtureMixin, unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dense = self.root / "dense"
        self.dense.mkdir()
        self.tools = FakeTools(self.dense)
        self.enterContext(patch.object(openmvs_runner, "run_command", self.tools))
        self.enterContext(patch.object(openmvs_runner, "write_texture_report"))
        self.enterContext(patch.object(openmvs_runner, "validate_openmvs_region_capabilities"))

    def test_undistortion_alone_is_planned_without_colmap_depth(self):
        names = [c[1] for c in build_colmap_dense_commands(self.root, ColmapConfig(dense_stereo=False))]
        self.assertEqual(names, ["image_undistorter"])
        names = [c[1] for c in build_colmap_dense_commands(self.root, ColmapConfig())]
        self.assertEqual(names, ["image_undistorter", "patch_match_stereo", "stereo_fusion"])

    def test_restart_recovers_the_best_cloud_the_scan_has(self):
        (self.root / "sparse").mkdir()
        for path in ("sparse/sparse_points.ply", "dense/scene_dense.ply", "dense/fused.ply"):
            write_cloud(self.root / path, 3)
            found = discover_standard_output_paths(self.root)["colmap_output"]
            self.assertEqual(found, str(self.root / path))

    def test_gpu_runner_plans_colmap_depth_only_when_something_uses_it(self):
        scan = self._write_scan(self.root)
        Image.new("RGB", (8, 6)).save(scan / "images/frame_000001.jpg")
        for index, (options, stereo, cloud) in enumerate((
            ([], False, "scene_dense.ply"),
            (["--skip-openmvs"], True, "fused.ply"),
        )):
            output = self.root / f"out-{index}"
            subprocess.run([
                sys.executable, str(ROOT / "scripts/reconstruct_gpu.py"), str(scan),
                "--output-root", str(output), "--dry-run", *options,
            ], check=True, capture_output=True)
            report = json.loads((output / "scan_test/report.json").read_text())
            planned = [command[1] for command in report["commands"]]
            self.assertEqual("patch_match_stereo" in planned, stereo)
            self.assertEqual(Path(report["outputs"]["dense_point_cloud"]).name, cloud)

    def test_colmap_depth_maps_never_reach_openmvs(self):
        (self.dense / "stereo").mkdir()
        run_openmvs_pipeline(self.root)
        self.assertEqual(self.tools.ran, ["InterfaceCOLMAP", "depth", "ReconstructMesh", "TextureMesh"])

    def test_crash_and_nearly_empty_cloud_both_count_as_failed_depth(self):
        self.tools.openmvs_points = None
        with self.assertRaisesRegex(OpenMVSDepthError, "DensifyPointCloud stopped with code 1"):
            run_openmvs_pipeline(self.root)
        self.tools.openmvs_points = 9_999
        with self.assertRaisesRegex(OpenMVSDepthError, "only 9999 points"):
            run_openmvs_pipeline(self.root)
        self.assertFalse((self.dense / "scene_dense.ply").exists())
        self.assertNotIn("ReconstructMesh", self.tools.ran)

    def test_depth_that_crashes_once_is_tried_again_from_the_start(self):
        self.tools.passing_crashes = 1
        run_openmvs_pipeline(self.root)
        self.assertEqual(
            self.tools.ran, ["InterfaceCOLMAP", "depth", "depth", "ReconstructMesh", "TextureMesh"]
        )
        self.tools.passing_crashes = 2
        with self.assertRaisesRegex(OpenMVSDepthError, "code -11"):
            run_openmvs_pipeline(self.root)

    def test_a_later_failure_is_not_a_depth_failure(self):
        self.tools.failing = "ReconstructMesh"
        with self.assertRaises(subprocess.CalledProcessError):
            run_openmvs_pipeline(self.root)

    def test_fused_cloud_is_cropped_to_a_reviewed_region(self):
        write_cloud(self.dense / "fused.ply", 30_000)
        config = OpenMVSConfig(
            point_cloud_source="colmap_fused", scope_mode="unbounded", region_path=self.root / "box.roi"
        )
        run_openmvs_pipeline(self.root, config)
        self.assertEqual(
            self.tools.ran, ["InterfaceCOLMAP", "DensifyPointCloud", "ReconstructMesh", "TextureMesh"]
        )
        crop, mesh = self.tools.commands[1:3]
        self.assertEqual(crop[crop.index("--pointcloud-file") + 1], str(self.dense / "scene.ply"))
        self.assertEqual(mesh[mesh.index("--pointcloud-file") + 1], str(self.dense / "scene_dense.ply"))
        self.assertEqual(config.report_settings()["mesh_input_point_cloud"], "scene_dense.ply")

    def test_report_counts_the_cloud_the_scan_has(self):
        write_cloud(self.dense / "scene_dense.ply", 12)
        self.assertEqual(reconstruction_summary(self.root)["dense_point_count"], 12)
        write_cloud(self.dense / "fused.ply", 34)
        self.assertEqual(reconstruction_summary(self.root)["dense_point_count"], 34)


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "FastAPI runtime not installed")
class SceneRouteTests(ScanFixtureMixin, unittest.TestCase):
    def setUp(self):
        from app import main

        self.main = main
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for setting in ("PROCESSING_DIR", "COMPLETED_DIR", "FAILED_DIR"):
            (root / setting).mkdir()
            self.enterContext(patch.object(main, setting, root / setting))
        self.jobs = JobStore(root / "jobs")
        self.messages: list[str] = []
        update = self.jobs.update

        def record(*args, **kwargs):
            self.messages.append(kwargs.get("message", ""))
            return update(*args, **kwargs)

        self.enterContext(patch.object(self.jobs, "update", record))
        self.enterContext(patch.object(main, "jobs", self.jobs))
        self.jobs.create("scan-1")
        self.root = self._write_scan(main.PROCESSING_DIR / "scan-1")
        Image.new("RGB", (8, 6)).save(self.root / "images/frame_000001.jpg")
        self.dense = self.root / "dense"
        self.dense.mkdir()
        (self.root / "sparse/0").mkdir(parents=True)
        write_cloud(self.root / "sparse/sparse_points.ply", 7)
        self.tools = FakeTools(self.dense)
        for runner in (colmap_runner, openmvs_runner):
            self.enterContext(patch.object(runner, "run_command", self.tools))
        self.enterContext(patch.object(openmvs_runner, "write_texture_report"))
        self.enterContext(patch.object(openmvs_runner, "validate_openmvs_region_capabilities"))
        self.enterContext(patch.object(
            main, "bundle_textured_mesh", side_effect=lambda mesh, bundle, **_: bundle
        ))

    def add_masks(self):
        (self.dense / "masks").mkdir()
        Image.new("L", (8, 6), 255).save(self.dense / "masks/frame_000001.mask.png")

    def resume(self, *, masks=False):
        if masks:
            self.add_masks()
        publish_sparse_review_checkpoint(
            self.root, run_dense=True, run_openmvs=True, scope_mode="auto_roi", use_masks=masks,
            model_exporter=lambda _, output: (output / "images.txt").write_text(
                "1 1 0 0 0 1 2 3 1 frame_000001.jpg\n\n"
            ),
        )
        save_reconstruction_region(self.root, ReconstructionRegion(
            (0.0, 0.0, 0.0), (1.0, 1.0, 1.0), (0.0, 0.0, 0.0, 1.0), "user_sparse_preview", 1
        ))
        for stage in ("validating", "reconstructing", "awaiting_scope", "reconstructing"):
            self.jobs.update("scan-1", status="processing", stage=stage, message="")
        self.main._resume_scoped_scan("scan-1")
        return self.finished()

    def process(self, *, run_openmvs, masks=False):
        """The route without a region review; the sparse model is already there."""
        if masks:
            self.add_masks()

        def colmap(root, config, *, include_dense, record, after_undistort=None):
            record("camera_steps", {"method": "quick"})
            return colmap_runner.run_colmap_dense_pipeline(root, config, after_undistort=after_undistort)

        self.jobs.update("scan-1", status="processing", stage="queued", message="")
        with (
            patch.object(self.main, "prepare_processing_dir", return_value=self.root.parent),
            patch.object(self.main, "run_colmap_pipeline", side_effect=colmap),
        ):
            self.main.process_scan("scan-1", Path("upload.zip"), True, run_openmvs, "auto_roi", masks, False)
        return self.finished()

    def finished(self):
        record = self.jobs.read("scan-1")
        folder = {"complete": self.main.COMPLETED_DIR}.get(record.status, self.main.FAILED_DIR)
        self.steps = json.loads(
            next(folder.glob("scan-1*/scan_test/metadata/processing.json")).read_text()
        )["steps"]
        return record

    def cloud(self, record, name):
        return Path(record.outputs[name]).name

    def test_reviewed_scan_computes_depth_once_and_publishes_openmvs_cloud(self):
        record = self.resume()
        self.assertEqual(record.status, "complete", record.message)
        self.assertEqual(self.tools.ran, [
            "image_undistorter", "model_converter", "InterfaceCOLMAP", "depth",
            "DensifyPointCloud", "ReconstructMesh", "TextureMesh",
        ])
        self.assertFalse(self.steps["colmap_resume"]["dense_stereo"])
        self.assertNotIn("depth_fallback", self.steps)
        self.assertEqual(self.cloud(record, "colmap_output"), "scene_dense.ply")
        # The phone cannot open OpenMVS's own files, so it must be offered previews only.
        listed = {a.name: a.filename for a in self.main.list_scan_artifacts("scan-1")}
        self.assertEqual(listed["openmvs_dense_point_cloud"], "scene_dense_preview.ply")
        self.assertEqual(
            listed["openmvs_unscoped_dense_point_cloud"], "scene_dense_unscoped_preview.ply"
        )
        self.assertNotIn("colmap_output", listed)

    def test_setting_keeps_colmap_dense_cloud(self):
        with patch.object(self.main, "COLMAP_DENSE_CLOUD", "on"):
            record = self.resume(masks=True)
        self.assertEqual(record.status, "complete", record.message)
        self.assertEqual(
            self.tools.ran[:5],
            ["image_undistorter", "patch_match_stereo", "stereo_fusion", "InterfaceCOLMAP", "depth"],
        )
        self.assertIn("--StereoFusion.mask_path", self.tools.commands[2])
        self.assertEqual(self.cloud(record, "colmap_output"), "fused.ply")
        listed = {a.name: a.filename for a in self.main.list_scan_artifacts("scan-1")}
        self.assertEqual(listed["colmap_output"], "fused.ply")

    def check_fallback(self, *, points, reason, masks):
        self.tools.openmvs_points = points
        record = self.resume(masks=masks)
        self.assertEqual(record.status, "complete", record.message)
        depth = ["depth"] * (2 if points is None else 1)
        self.assertEqual(self.tools.ran[3:], [
            *depth, "patch_match_stereo", "stereo_fusion", "InterfaceCOLMAP",
            "DensifyPointCloud", "ReconstructMesh", "TextureMesh",
        ])
        fusion = self.tools.commands[self.tools.ran.index("stereo_fusion")]
        self.assertEqual("--StereoFusion.mask_path" in fusion, masks)
        self.assertEqual("--ignore-mask-label" in self.tools.commands[-1], masks)
        self.assertEqual(self.steps["depth_fallback"]["state"], "complete")
        self.assertIn(reason, self.steps["depth_fallback"]["reason"])
        self.assertEqual(self.steps["openmvs"]["settings"]["point_cloud_source"], "colmap_fused")
        self.assertTrue(any("can take hours" in message for message in self.messages))
        self.assertEqual(self.cloud(record, "colmap_output"), "fused.ply")
        self.assertEqual(self.cloud(record, "openmvs_dense_point_cloud"), "scene_dense.ply")
        self.assertEqual(self.cloud(record, "openmvs_unscoped_dense_point_cloud"), "scene.ply")

    def test_crashed_depth_falls_back_to_colmap(self):
        self.check_fallback(points=None, reason="stopped with code 1", masks=False)

    def test_too_few_points_fall_back_to_colmap_with_masks(self):
        self.check_fallback(points=50, reason="only 50 points", masks=True)

    def test_too_many_points_are_computed_again_at_half_the_size(self):
        self.tools.oversized = {"scene_dense.ply": ("1",)}
        record = self.resume()
        self.assertEqual(record.status, "complete", record.message)
        self.assertEqual(self.tools.ran.count("depth"), 2)
        self.assertEqual(self.tools.ran.count("ReconstructMesh"), 1)
        self.assertNotIn("patch_match_stereo", self.tools.ran)
        self.assertEqual(self.steps["openmvs"]["settings"]["resolution_level"], 2)

    def test_scan_still_too_big_at_half_the_size_fails_before_meshing(self):
        self.tools.oversized = {"scene_dense.ply": ("1", "2")}
        record = self.resume()
        self.assertEqual(record.status, "failed")
        self.assertIn("exceeding the hard limit", record.message)
        self.assertEqual(self.tools.ran.count("depth"), 2)
        self.assertNotIn("ReconstructMesh", self.tools.ran)

    def test_small_region_of_a_huge_cloud_keeps_full_detail(self):
        self.tools.oversized = {"scene_dense_unscoped.ply": ("1",)}
        record = self.resume()
        self.assertEqual(record.status, "complete", record.message)
        self.assertEqual(self.tools.ran.count("depth"), 1)
        budget = self.steps["openmvs"]["unscoped_density_budget"]
        self.assertEqual((budget["point_count"], budget["hard_limit"]), (10_000_001, 10_000_000))

    def test_fallback_reuses_a_dense_cloud_that_was_already_made(self):
        self.tools.openmvs_points = None
        with patch.object(self.main, "COLMAP_DENSE_CLOUD", "on"):
            record = self.resume(masks=True)
        self.assertEqual(record.status, "complete", record.message)
        self.assertEqual(self.tools.ran.count("patch_match_stereo"), 1)
        self.assertEqual(self.steps["depth_fallback"]["state"], "complete")

    def test_scan_fails_when_the_fallback_fails_too(self):
        self.tools.openmvs_points = None
        self.tools.failing = "patch_match_stereo"
        record = self.resume()
        self.assertEqual(record.status, "failed")
        self.assertIn("patch_match_stereo", record.message)
        self.assertEqual(self.steps["depth_fallback"]["state"], "running")

    def test_scan_without_review_skips_colmap_depth_only_when_openmvs_follows(self):
        record = self.process(run_openmvs=True)
        self.assertEqual(record.status, "complete", record.message)
        self.assertNotIn("patch_match_stereo", self.tools.ran)
        self.assertEqual(self.cloud(record, "colmap_output"), "scene_dense.ply")
        self.assertEqual(self.steps["colmap"]["dense_stereo"], False)
        self.assertEqual(self.steps["camera_steps"]["method"], "quick")

    def test_scan_without_openmvs_still_gets_colmap_dense_cloud(self):
        record = self.process(run_openmvs=False, masks=True)
        self.assertEqual(record.status, "complete", record.message)
        self.assertEqual(self.tools.ran, ["image_undistorter", "patch_match_stereo", "stereo_fusion"])
        self.assertIn("--StereoFusion.mask_path", self.tools.commands[2])
        self.assertEqual(self.cloud(record, "colmap_output"), "fused.ply")

    def test_scan_without_review_falls_back_too(self):
        self.tools.openmvs_points = None
        record = self.process(run_openmvs=True, masks=True)
        self.assertEqual(record.status, "complete", record.message)
        fusion = self.tools.commands[self.tools.ran.index("stereo_fusion")]
        self.assertIn("--StereoFusion.mask_path", fusion)
        self.assertEqual(self.cloud(record, "colmap_output"), "fused.ply")
        self.assertEqual(self.cloud(record, "openmvs_dense_point_cloud"), "scene.ply")


if __name__ == "__main__":
    unittest.main()
