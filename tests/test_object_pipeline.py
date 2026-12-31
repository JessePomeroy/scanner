from __future__ import annotations

from io import BytesIO
import importlib.util
from itertools import groupby
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"backend"))
from app.jobs import JobStore
from app.mask_generator import generate_mask_proposals
from app.object_pipeline import MAPPING_ENVIRONMENT, OBJECT_PRESETS, reconstruct_object
from app.openmvs_runner import OpenMVSConfig, build_openmvs_commands
from app.sam2_generator import Sam2Runtime
from app.scan_metadata import load_scan_metadata
from app.scan_package import validate_and_report_scan
from heavy_work_fixture import finish_object_jobs, isolated_heavy_work
from test_sam2_generator import fake_worker, single_box_scan


class ObjectPipelineInputTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        single_box_scan(self.root)

    def test_rejects_scene_mode_before_model_or_native_work(self):
        path = self.root/"metadata/session.json"
        session = json.loads(path.read_text()); session["scan_mode"] = "scene_scan"
        path.write_text(json.dumps(session))
        package = validate_and_report_scan(self.root)
        with patch("app.object_pipeline.generate_mask_proposals") as generate, self.assertRaisesRegex(ValueError,"Object scan"):
            reconstruct_object(package,"preview")
        generate.assert_not_called()

    def test_rejects_existing_native_workspace_without_overwriting_it(self):
        (self.root/"dense").mkdir()
        evidence = self.root/"dense/keep.txt"
        evidence.write_text("user-owned result")
        with self.assertRaisesRegex(ValueError,"fresh"):
            reconstruct_object(validate_and_report_scan(self.root),"preview")
        self.assertEqual(evidence.read_text(),"user-owned result")

    def test_legacy_polygon_plan_is_not_silently_reinterpreted_as_a_box(self):
        path = self.root/"metadata/mask_authoring.json"
        plan = json.loads(path.read_text()); plan.update(schema_version="1.0",authoring_mode="representative_frames")
        path.write_text(json.dumps(plan))
        with self.assertRaisesRegex(ValueError,"single_box"):
            reconstruct_object(validate_and_report_scan(self.root),"preview")

    def test_presets_keep_the_measured_resolution_and_point_budgets(self):
        self.assertEqual((OBJECT_PRESETS["preview"].prepared_image_max_size,OBJECT_PRESETS["preview"].dense_max_resolution),(1600,960))
        self.assertEqual((OBJECT_PRESETS["detail"].prepared_image_max_size,OBJECT_PRESETS["detail"].dense_max_resolution),(3200,1920))
        self.assertEqual(OBJECT_PRESETS["preview"].point_hard_limit,1_000_000)
        self.assertEqual(OBJECT_PRESETS["detail"].point_hard_limit,3_000_000)

    def test_native_mesh_and_refine_handoffs_do_not_require_optional_mesh_archives(self):
        for refine in (False,True):
            with self.subTest(refine=refine):
                commands = build_openmvs_commands(self.root,OpenMVSConfig(include_refine=refine))
                texture = commands[-1]
                self.assertEqual(texture[1],str(self.root/"dense/scene_dense.mvs"))
                mesh = "scene_mesh_refined.ply" if refine else "scene_mesh.ply"
                self.assertEqual(texture[texture.index("-m")+1],str(self.root/"dense"/mesh))
                if refine:
                    command = commands[-2]
                    self.assertEqual(command[1],str(self.root/"dense/scene_dense.mvs"))
                    self.assertEqual(command[command.index("--mesh-file")+1],str(self.root/"dense/scene_mesh.ply"))

    def align_with(self, align, native):
        """Run up to camera alignment, which ``align`` stands in for, and return the native steps' states."""
        generation = SimpleNamespace(generator="fake", source_revision="r", frames=[], report_path="r", review_masks=[])
        for name, options in {
            "generate_mask_proposals": {"return_value": generation},
            "accept_automatic_masks": {"return_value": {"state": "accepted"}},
            "prepare_colmap_sparse_execution": {"return_value": ([["colmap", "matching"], ["colmap", "mapping"]], {})},
            "restore_colmap_photo_pixels": {}, "record_colmap_intake": {}, "align_cameras": {"side_effect": align},
            "subprocess.run": {"side_effect": native},
        }.items():
            self.enterContext(patch(f"app.object_pipeline.{name}", **options))
        messages = []
        try:
            reconstruct_object(validate_and_report_scan(self.root), "preview", progress=messages.append)
        finally:
            self.steps = json.loads((self.root/"metadata/processing.json").read_text())["steps"]
            self.states = [(item["phase"], item["state"]) for item in self.steps["automatic_object"]["commands"]]
            self.messages = messages

    def test_a_slow_phone_position_step_is_stopped_early_and_mapping_continues(self):
        class Aligned(BaseException):
            """Ends the job here without looking like a failure to try again after."""

        limits = []

        def native(command, **kwargs):
            limits.append(kwargs["timeout"])
            if command == ["colmap", "point_triangulator"]:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return SimpleNamespace(returncode=0)

        def align(scan_dir, mapper, fewer_corrections, execute, **options):
            with self.assertRaises(TimeoutError):
                execute("mapping-phone-points", ["colmap", "point_triangulator"], limit_seconds=5)
            execute("mapping", mapper + fewer_corrections)
            options["record"]({"method": "photos_alone"})
            raise Aligned

        with self.assertRaises(Aligned):
            self.align_with(align, native)
        self.assertEqual(self.states, [("matching", "succeeded"), ("mapping-phone-points", "timed_out"),
                                       ("mapping", "succeeded")])
        self.assertEqual(limits[1], 5)
        self.assertGreater(limits[2], 1000)
        self.assertEqual(self.messages[-2:], ["Step 4 of 9: Working out camera positions."]*2)
        self.assertEqual(self.steps["camera_alignment"]["method"], "photos_alone")

    def test_a_stop_signal_starts_no_other_way_to_align(self):
        def native(command, **kwargs):
            return SimpleNamespace(returncode=-signal.SIGTERM if "point_triangulator" in command else 0)

        def align(scan_dir, mapper, fewer_corrections, execute, **options):
            with self.assertRaises(RuntimeError):
                execute("mapping-phone-points", ["colmap", "point_triangulator"], limit_seconds=5)
            execute("mapping", mapper + fewer_corrections)

        with self.assertRaisesRegex(RuntimeError, "was stopped"):
            self.align_with(align, native)
        self.assertEqual(self.states, [("matching", "succeeded"), ("mapping-phone-points", "failed")])

    def run_pipeline(self, exit_code=lambda command: 0):
        """Run the whole object pipeline with every native tool replaced by exit_code."""
        frames = load_scan_metadata(self.root/"metadata").frames
        with patch.object(Sam2Runtime, "validate"), patch("app.sam2_generator.subprocess.run", side_effect=fake_worker):
            generation = generate_mask_proposals(self.root, frames)

        environments = {}

        def native_command(command, **kwargs):
            environments[command[1] if command[0] == "colmap" else command[0]] = kwargs["env"]
            if command[0] == "DensifyPointCloud":
                (self.root/"dense/scene_dense.ply").write_text(
                    "ply\nformat ascii 1.0\nelement vertex 300000\nend_header\n"
                )
            return SimpleNamespace(returncode=exit_code(command))

        patches = {
            "generate_mask_proposals": {"return_value":generation},
            "prepare_colmap_sparse_execution": {"return_value":([["colmap","matching"],["colmap","mapping"]],[])},
            "restore_colmap_photo_pixels": {},
            "record_colmap_intake": {"return_value":{"registered_image_count":len(frames)}},
            "convert_capture_mask_set": {"return_value":SimpleNamespace(as_dict=lambda: {"mask_count":len(frames)})},
            "validate_openmvs_config_masks": {},
            "stage_openmvs_texture_masks": {},
            "write_texture_report": {"return_value":{"warnings":[]}},
        }
        for name, options in patches.items():
            self.enterContext(patch(f"app.object_pipeline.{name}", **options))
        with patch("app.object_pipeline.subprocess.run", side_effect=native_command):
            return reconstruct_object(validate_and_report_scan(self.root), "preview"), environments

    def surface_attempts(self):
        report = json.loads((self.root/"metadata/processing.json").read_text())["steps"]["automatic_object"]
        return report.get("state"), [(command["state"], command["argv"][-1])
                                     for command in report["commands"] if command["phase"] == "ReconstructMesh"]

    def test_surface_uses_more_threads_and_the_other_openmvs_steps_keep_four(self):
        self.run_pipeline()
        self.assertEqual(self.surface_attempts(), ("succeeded", [("succeeded", "8")]))
        steps = json.loads((self.root/"metadata/processing.json").read_text())["steps"]
        threads = {command["phase"]: command["argv"][-1] for command in steps["automatic_object"]["commands"]
                   if command["phase"] in ("DensifyPointCloud", "TextureMesh")}
        self.assertEqual(threads, {"DensifyPointCloud": "4", "TextureMesh": "4"})

    def test_surface_failure_is_retried_with_four_threads_and_recorded(self):
        outputs, _ = self.run_pipeline(lambda command: int(command[0] == "ReconstructMesh" and command[-1] != "4"))
        self.assertEqual(self.surface_attempts(), ("succeeded", [("failed", "8"), ("succeeded", "4")]))
        self.assertIn("textured_mesh", outputs)

    def test_surface_failing_both_ways_stops_the_job(self):
        with self.assertRaisesRegex(RuntimeError, "ReconstructMesh failed"):
            self.run_pipeline(lambda command: int(command[0] == "ReconstructMesh"))
        self.assertEqual(self.surface_attempts(), (None, [("failed", "8"), ("failed", "4")]))

    def test_surface_running_out_of_time_is_not_retried(self):
        def out_of_time(command):
            if command[0] == "ReconstructMesh":
                raise subprocess.TimeoutExpired(command, 1)
            return 0

        with self.assertRaisesRegex(TimeoutError, "time limit"):
            self.run_pipeline(out_of_time)
        self.assertEqual(self.surface_attempts(), (None, [("timed_out", "8")]))

    def test_pipeline_serializes_density_evidence_and_reaches_texturing(self):
        outputs, environments = self.run_pipeline()
        steps = json.loads((self.root/"metadata/processing.json").read_text())["steps"]
        self.assertEqual(steps["density_budget"]["path"],str(self.root/"dense/scene_dense.ply"))
        self.assertEqual(steps["density_budget"]["point_count"],300000)
        self.assertTrue(steps["density_budget"]["warning"])
        self.assertEqual(steps["automatic_object"]["state"],"succeeded")
        texturing = steps["automatic_object"]["commands"][-1]
        self.assertEqual(texturing["phase"],"TextureMesh")
        # Only Scene scans use the faster way to fill the texture pages.
        self.assertEqual(texturing["argv"][texturing["argv"].index("--patch-packing-heuristic")+1], "3")
        # Only the mapper is told to keep its math libraries to one thread, and the report says so.
        mapping = environments.pop("mapping")
        self.assertEqual({**os.environ, **MAPPING_ENVIRONMENT}, mapping)
        self.assertTrue(all(environment is None for environment in environments.values()), environments.keys())
        recorded = {command["phase"]: command.get("environment") for command in steps["automatic_object"]["commands"]}
        self.assertEqual(recorded.pop("mapping"), MAPPING_ENVIRONMENT)
        mapper, = (command["argv"] for command in steps["automatic_object"]["commands"] if command["phase"] == "mapping")
        for option in ("frames", "points"):
            self.assertEqual(mapper[mapper.index(f"--Mapper.ba_global_{option}_ratio")+1], "2.0")
        self.assertFalse(any(recorded.values()), recorded)
        self.assertIn("textured_mesh",outputs)

    def align(self, matched, *results):
        """Run up to the camera positions; ``results`` holds the photos that align, or the error, per set of matches."""
        frames = load_scan_metadata(self.root/"metadata").frames
        with patch.object(Sam2Runtime, "validate"), patch("app.sam2_generator.subprocess.run", side_effect=fake_worker):
            generation = generate_mask_proposals(self.root, frames)
        phases = []

        def native_command(command, **kwargs):
            phases.append(command[1])
            if command[1] == "mapping":
                output = Path(command[command.index("--output_path")+1])
                self.assertEqual(list(output.iterdir()), [])
                (output/"0").mkdir()
            return SimpleNamespace(returncode=0)

        def intake(*args, include_registration=False):
            aligned = results[phases.count("matching")] if include_registration else 0
            if isinstance(aligned, Exception):
                raise aligned
            return {"registered_image_count":aligned}

        patches = {
            "generate_mask_proposals": {"return_value":generation},
            "prepare_colmap_sparse_execution": {"return_value":(
                [["colmap","matching"],["colmap","mapping","--output_path",str(self.root/"sparse")]],{})},
            "restore_colmap_photo_pixels": {},
            "match_photos": {"return_value":{"matched":matched}},
            "record_colmap_intake": {"side_effect":intake},
            "build_colmap_dense_commands": {"side_effect":InterruptedError("reached the next step")},
        }
        for name, options in patches.items():
            self.enterContext(patch(f"app.object_pipeline.{name}", **options))
        with patch("app.object_pipeline.subprocess.run", side_effect=native_command):
            try:
                reconstruct_object(validate_and_report_scan(self.root), "preview")
            except InterruptedError:
                phases.append("next step")
            finally:
                self.phases = [phase for phase, _ in groupby(phases)]
                steps = json.loads((self.root/"metadata/processing.json").read_text())["steps"]
                self.matching = steps["photo_matching"]

    def test_likely_pairs_that_align_the_photos_are_enough(self):
        self.align("likely_pairs", 5)
        self.assertEqual(self.phases, ["mapping", "next step"])
        self.assertEqual(self.matching["matched"], "likely_pairs")

    def test_too_few_aligned_photos_match_the_remaining_pairs_and_align_again(self):
        self.align("likely_pairs", 4, 5)
        self.assertEqual(self.phases, ["mapping", "matching", "mapping", "next step"])
        self.assertEqual(self.matching["matched"], "every_pair")
        self.assertIn("only 4 of 5 photos", self.matching["reason"])

    def test_a_failed_alignment_from_likely_pairs_is_retried_with_every_pair(self):
        self.align("likely_pairs", ValueError("no model"), 5)
        self.assertEqual(self.phases, ["mapping", "matching", "mapping", "next step"])

    def test_alignment_from_every_pair_is_not_repeated(self):
        with self.assertRaisesRegex(RuntimeError, "Too few photos aligned"):
            self.align("every_pair", 3)
        self.assertEqual(self.phases, ["mapping"])


@unittest.skipUnless(importlib.util.find_spec("fastapi"),"FastAPI runtime not installed")
class ObjectUploadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app import main
        self.main = main
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for setting in ("INCOMING_DIR","PROCESSING_DIR","COMPLETED_DIR","FAILED_DIR"):
            directory = self.root/setting.lower(); directory.mkdir()
            self.enterContext(patch.object(main,setting,directory))
        self.jobs = JobStore(self.root/"jobs")
        self.enterContext(patch.object(main,"jobs",self.jobs))

    async def upload(self, **options):
        from fastapi import BackgroundTasks, UploadFile
        background = BackgroundTasks()
        arguments = dict(run_reconstruction=True,run_dense=False,run_openmvs=False,
                         scope_mode="auto_roi",use_masks=False,mask_profile="scene_geometry",
                         review_scope=False,object_preset="preview")
        arguments.update(options)
        result = await self.main.upload_scan(background,UploadFile(file=BytesIO(b"upload fixture")),
                                             self.main.scan_options(**arguments))
        return result,background

    async def test_object_preset_queues_complete_pipeline_without_manual_review_flags(self):
        result, background = await self.upload()
        self.assertEqual(result.stage,"queued")
        self.assertEqual(len(background.tasks),1)
        self.assertEqual(background.tasks[0].args[2:4],(True,True))
        self.assertEqual(background.tasks[0].args[-1],"preview")

    async def test_requires_explicit_reconstruction_and_rejects_conflicting_policies(self):
        from fastapi import HTTPException
        for options in ({"run_reconstruction":False},{"review_scope":True},{"use_masks":True},
                        {"mask_profile":"object_foreground"},{"scope_mode":"unbounded"}):
            with self.subTest(options=options), self.assertRaises(HTTPException) as caught:
                await self.upload(**options)
            self.assertEqual(caught.exception.status_code,400)
        self.assertEqual(self.jobs.list(),[])

    async def test_retro_upload_is_explicit_and_carries_its_budget_to_the_worker(self):
        result, background = await self.upload(export_style="retro", retro_triangles=500)
        self.assertEqual(result.stage, "queued")
        self.assertEqual(background.tasks[0].kwargs, {"export_style":"retro", "retro_triangles":500})
        from fastapi import HTTPException
        for options in ({"object_preset":None, "export_style":"retro"},
                        {"export_style":"standard", "retro_triangles":2000},
                        {"export_style":"retro", "retro_triangles":1500}):
            with self.subTest(options=options), self.assertRaises(HTTPException) as caught:
                await self.upload(**options)
            self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(len(self.jobs.list()), 1)

    async def test_retro_upload_defaults_to_500_and_keeps_smoother_options(self):
        for budget in (500, 1000, 2000):
            options = {} if budget == 500 else {"retro_triangles":budget}
            _, background = await self.upload(export_style="retro", **options)
            self.assertEqual(background.tasks[0].kwargs["retro_triangles"], budget)
        parameters = self.main.app.openapi()["paths"]["/scans"]["post"]["parameters"]
        budget = next(item for item in parameters if item["name"] == "retro_triangles")
        self.assertEqual(budget["schema"]["default"], 500)

    async def test_completed_object_recovery_retains_retro_downloads_without_colmap_fused_cloud(self):
        from app.job_recovery import reconcile_interrupted_jobs

        self.input_archive()
        completed = self.main.COMPLETED_DIR / "object-api"
        scan = completed / "capture"
        shutil.copytree(self.root / "capture", scan)
        (scan / "dense").mkdir()
        (scan / "dense/scene_dense.ply").write_text("ply\nformat ascii 1.0\nelement vertex 3\nend_header\n")
        retro = scan / "exports/retro"
        retro.mkdir(parents=True)
        (retro / "retro.glb").write_bytes(b"owned completed artifact")
        (retro / "export.json").write_text(json.dumps({"state":"succeeded"}))
        for stage in ("validating", "reconstructing", "exporting"):
            self.jobs.update("object-api", status="processing", stage=stage, message="fixture")
        recovered, = reconcile_interrupted_jobs(
            self.jobs, processing_dir=self.main.PROCESSING_DIR,
            completed_dir=self.main.COMPLETED_DIR, failed_dir=self.main.FAILED_DIR,
        )
        self.assertEqual(recovered.status, "complete", recovered.message)
        self.assertEqual(recovered.outputs["retro_glb"], str(retro / "retro.glb"))
        self.assertEqual(recovered.outputs["openmvs_dense_point_cloud"], str(scan / "dense/scene_dense.ply"))

    def input_archive(self):
        source = self.root/"capture"; source.mkdir()
        single_box_scan(source)
        archive = self.main.INCOMING_DIR/"object-api.zip"
        with zipfile.ZipFile(archive,"w") as output:
            for path in source.rglob("*"):
                if path.is_file():
                    output.write(path,path.relative_to(self.root))
        self.jobs.create("object-api")
        return archive

    async def test_object_failure_preserves_archive_and_partial_package(self):
        archive = self.input_archive()
        original = archive.read_bytes()
        with patch.object(self.main,"reconstruct_object",side_effect=RuntimeError("SAM2 failed safely")):
            self.main.process_scan("object-api",archive,True,True,object_preset="preview")
            finish_object_jobs()
        job = self.jobs.read("object-api")
        self.assertEqual(job.status,"failed")
        self.assertIn("SAM2 failed safely",job.message)
        self.assertTrue((Path(job.outputs["package_dir"])/"capture/images/frame_000000.jpg").is_file())
        self.assertEqual(archive.read_bytes(),original)

    async def test_object_success_uses_portable_delivery_and_rebases_artifact_paths(self):
        archive = self.input_archive()
        def reconstructed(package,preset,**kwargs):
            dense = package.scan_root/"dense"; dense.mkdir()
            Image.new("RGB",(8,8),(160,120,80)).save(dense/"texture.jpg")
            (dense/"scene_textured.mtl").write_text("newmtl surface\nmap_Kd texture.jpg\n")
            mesh = dense/"scene_textured.obj"
            mesh.write_text("mtllib scene_textured.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nvt 0 0\nvt 1 0\nvt 0 1\nusemtl surface\nf 1/1 2/2 3/3\n")
            return {"textured_mesh":str(mesh)}
        with patch.object(self.main,"reconstruct_object",side_effect=reconstructed):
            self.main.process_scan("object-api",archive,True,True,object_preset="preview")
            finish_object_jobs()
        job = self.jobs.read("object-api")
        self.assertEqual(job.status,"complete",job.message)
        self.assertFalse((self.main.PROCESSING_DIR/"object-api").exists())
        for name,path in job.outputs.items():
            self.assertTrue(Path(path).is_relative_to(self.main.COMPLETED_DIR),name)
        with zipfile.ZipFile(job.outputs["textured_bundle"]) as bundle:
            self.assertTrue(any(name.endswith(".obj") for name in bundle.namelist()))
            self.assertTrue(any(name.endswith(".mtl") for name in bundle.namelist()))
            self.assertTrue(any(name.endswith(".jpg") for name in bundle.namelist()))


if __name__ == "__main__":
    unittest.main()
