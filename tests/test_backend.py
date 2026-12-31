from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

BLENDER_SCRIPT = ROOT / "scripts" / "blender" / "prepare_scan_asset.py"
RECONSTRUCT_GPU_SCRIPT = ROOT / "scripts" / "reconstruct_gpu.py"

from app.artifacts import (  # noqa: E402
    ArtifactUnavailableError,
    UnsafeArtifactPathError,
    list_downloadable_artifacts,
    open_downloadable_artifact,
    rebase_output_paths,
)
from app.colmap_runner import (  # noqa: E402
    build_colmap_commands,
    build_colmap_dense_commands,
    build_colmap_sparse_commands,
    prepare_colmap_output_directories,
)
from app.density_budget import PointCloudBudgetError, inspect_ply_point_budget  # noqa: E402
from app.job_recovery import reconcile_interrupted_jobs  # noqa: E402
from app import jobs as job_store_module  # noqa: E402
from app.jobs import JobStore, JobTransitionError  # noqa: E402
from app.mask_processor import (  # noqa: E402
    MaskValidationError,
    map_photos,
    stage_colmap_fusion_masks,
    stage_openmvs_texture_masks,
    validate_openmvs_masks,
)
from app import mask_undistorter  # noqa: E402
from app.mask_undistorter import (  # noqa: E402
    ColmapCamera,
    MaskCameraAssociation,
    MaskUndistortionError,
    parse_colmap_cameras,
    parse_colmap_image_cameras,
    associate_mask_cameras,
    convert_capture_mask_set,
    undistort_mask_array,
    undistort_mask_file,
)
from app.openmvs_runner import (  # noqa: E402
    OpenMVSConfig,
    build_openmvs_commands,
    run_openmvs_pipeline,
)
from app.report_writer import write_scan_report  # noqa: E402
from app.scan_package import (  # noqa: E402
    prepare_scan_source,
    scan_id_from_path,
    validate_and_report_scan,
)
from app.scan_validator import (  # noqa: E402
    ScanValidationError,
    find_scan_root,
    validate_scan_package,
)
from app.storage import UnsafeArchiveError, safe_extract_zip, store_upload_atomically  # noqa: E402
from app.upload_lifecycle import store_job_upload  # noqa: E402
from scan_fixtures import ScanFixtureMixin  # noqa: E402


def setUpModule():
    from heavy_work_fixture import isolated_heavy_work
    unittest.enterModuleContext(isolated_heavy_work())


def _png_header(width: int, height: int, *, color_type: int) -> bytes:
    """Return the bytes needed by header-only PNG dimension tests."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\x0dIHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + bytes((8, color_type, 0, 0, 0))
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _grayscale_png(width: int, height: int, *, value: int = 255) -> bytes:
    output = BytesIO()
    Image.new("L", (width, height), color=value).save(output, format="PNG")
    return output.getvalue()


class RecordingAsyncReader:
    def __init__(
        self,
        payload: bytes,
        *,
        fail_on_call: int | None = None,
        failure: BaseException | None = None,
    ) -> None:
        self.payload = payload
        self.offset = 0
        self.fail_on_call = fail_on_call
        self.failure = failure
        self.read_sizes: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        if self.fail_on_call == len(self.read_sizes):
            raise self.failure or OSError("simulated upload read failure")
        if self.offset >= len(self.payload):
            return b""

        end = len(self.payload) if size < 0 else self.offset + size
        chunk = self.payload[self.offset:end]
        self.offset += len(chunk)
        return chunk


class PausingAsyncReader:
    def __init__(
        self,
        payload: bytes,
        *,
        started: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        self.payload = payload
        self.started = started
        self.release = release
        self.did_read = False

    async def read(self, size: int = -1) -> bytes:
        if self.did_read:
            return b""
        self.did_read = True
        self.started.set()
        await self.release.wait()
        return self.payload if size < 0 else self.payload[:size]


class RecordingUploadJobStore:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.updates: list[tuple[str, str, str]] = []

    def update(self, scan_id: str, *, status: str, message: str) -> object:
        self.updates.append((scan_id, status, message))
        if self.failure is not None:
            raise self.failure
        return object()


def load_blender_script_module():
    spec = importlib.util.spec_from_file_location("prepare_scan_asset", BLENDER_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load prepare_scan_asset.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_reconstruct_gpu_module():
    spec = importlib.util.spec_from_file_location("reconstruct_gpu", RECONSTRUCT_GPU_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class BackendTests(ScanFixtureMixin, unittest.TestCase):
    def test_list_downloadable_artifacts_exposes_only_owned_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completed = root / "completed"
            failed = root / "failed"
            package = completed / "job-1"
            report = package / "metadata" / "scan_report.json"
            mesh = package / "dense" / "scene.obj"
            report.parent.mkdir(parents=True)
            mesh.parent.mkdir()
            failed.mkdir()
            report.write_text("{}")
            mesh.write_bytes(b"mesh")
            external = root / "outside.ply"
            external.write_bytes(b"outside")
            (package / "metadata" / "report-link.json").symlink_to(report)
            hardlink = package / "dense" / "hardlinked.ply"
            os.link(external, hardlink)

            artifacts = list_downloadable_artifacts(
                {
                    "package_dir": str(package),
                    "scan_report": str(report),
                    "textured_mesh": "dense/scene.obj",
                    "duplicate_mesh": str(mesh),
                    "output_directory": str(mesh.parent),
                    "external": str(external),
                    "missing": str(package / "missing.ply"),
                    "symlink": str(package / "metadata" / "report-link.json"),
                    "hardlink": str(hardlink),
                },
                allowed_package_roots=(completed, failed),
            )

        self.assertEqual(
            [(item.name, item.relative_path) for item in artifacts],
            [
                ("duplicate_mesh", "dense/scene.obj"),
                ("scan_report", "metadata/scan_report.json"),
            ],
        )
        self.assertEqual(artifacts[0].byte_count, 4)
        self.assertEqual(artifacts[0].filename, "scene.obj")
        self.assertTrue(artifacts[0].media_type)

    def test_resolve_downloadable_artifact_rejects_unsafe_or_missing_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completed = root / "completed"
            failed = root / "failed"
            package = completed / "job-1"
            report = package / "metadata" / "scan_report.json"
            report.parent.mkdir(parents=True)
            failed.mkdir()
            report.write_text("{}")
            undeclared = package / "images" / "frame.jpg"
            undeclared.parent.mkdir()
            undeclared.write_bytes(b"image")
            (package / "metadata" / "report-link.json").symlink_to(report)
            outputs = {
                "package_dir": str(package),
                "scan_report": str(report),
            }

            opened = open_downloadable_artifact(
                outputs,
                "metadata/scan_report.json",
                allowed_package_roots=(completed, failed),
            )
            try:
                self.assertEqual(opened.file.read(), b"{}")
                self.assertEqual(opened.descriptor.relative_path, "metadata/scan_report.json")
            finally:
                opened.file.close()

            for unsafe_path in [
                "",
                "/etc/passwd",
                "..\\outside.ply",
                "../outside.ply",
                "metadata/../metadata/scan_report.json",
                "metadata/report-link.json",
            ]:
                with self.subTest(path=unsafe_path), self.assertRaises(
                    UnsafeArtifactPathError
                ):
                    open_downloadable_artifact(
                        outputs,
                        unsafe_path,
                        allowed_package_roots=(completed, failed),
                    )

            with self.assertRaises(ArtifactUnavailableError):
                open_downloadable_artifact(
                    outputs,
                    "metadata/missing.json",
                    allowed_package_roots=(completed, failed),
                )
            with self.assertRaises(ArtifactUnavailableError):
                open_downloadable_artifact(
                    outputs,
                    "images/frame.jpg",
                    allowed_package_roots=(completed, failed),
                )

    def test_open_downloadable_artifact_holds_authorized_inode_across_path_swap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completed = root / "completed"
            failed = root / "failed"
            package = completed / "job-1"
            artifact_path = package / "dense" / "mesh.ply"
            artifact_path.parent.mkdir(parents=True)
            failed.mkdir()
            artifact_path.write_bytes(b"authorized mesh")
            external = root / "secret.txt"
            external.write_bytes(b"external secret")
            outputs = {
                "package_dir": str(package),
                "colmap_output": str(artifact_path),
            }

            opened = open_downloadable_artifact(
                outputs,
                "dense/mesh.ply",
                allowed_package_roots=(completed, failed),
            )
            artifact_path.unlink()
            artifact_path.symlink_to(external)
            try:
                self.assertEqual(opened.file.read(), b"authorized mesh")
            finally:
                opened.file.close()

    def test_hardlinked_output_is_not_published_or_downloadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completed = root / "completed"
            failed = root / "failed"
            package = completed / "job-1"
            artifact_path = package / "dense" / "mesh.ply"
            artifact_path.parent.mkdir(parents=True)
            failed.mkdir()
            external = root / "external.ply"
            external.write_bytes(b"external")
            os.link(external, artifact_path)
            outputs = {
                "package_dir": str(package),
                "colmap_output": str(artifact_path),
            }

            self.assertEqual(
                list_downloadable_artifacts(
                    outputs,
                    allowed_package_roots=(completed, failed),
                ),
                [],
            )
            with self.assertRaises(ArtifactUnavailableError):
                open_downloadable_artifact(
                    outputs,
                    "dense/mesh.ply",
                    allowed_package_roots=(completed, failed),
                )

    def test_artifact_package_directory_must_belong_to_scanner_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            completed = root / "completed"
            failed = root / "failed"
            completed.mkdir()
            failed.mkdir()
            external = root / "external"
            external.mkdir()

            with self.assertRaises(UnsafeArtifactPathError):
                list_downloadable_artifacts(
                    {"package_dir": str(external)},
                    allowed_package_roots=(completed, failed),
                )
            with self.assertRaises(ArtifactUnavailableError):
                list_downloadable_artifacts(
                    {},
                    allowed_package_roots=(completed, failed),
                )

    def test_rebase_output_paths_preserves_owned_relative_locations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            processing = root / "processing" / "job-1"
            completed = root / "completed" / "job-1"
            output = processing / "dense" / "scene.obj"
            output.parent.mkdir(parents=True)
            output.write_bytes(b"mesh")

            rebased = rebase_output_paths(
                {
                    "textured_mesh": str(output),
                    "relative_mesh": "dense/scene.obj",
                },
                old_root=processing,
                new_root=completed,
            )
            self.assertEqual(
                rebased,
                {
                    "textured_mesh": str(completed / "dense" / "scene.obj"),
                    "relative_mesh": str(completed / "dense" / "scene.obj"),
                },
            )

            previous_directory = Path.cwd()
            os.chdir(root)
            try:
                relative_rebased = rebase_output_paths(
                    {"relative_mesh": "dense/scene.obj"},
                    old_root=Path("processing/job-1"),
                    new_root=Path("completed/job-1"),
                )
            finally:
                os.chdir(previous_directory)
            self.assertEqual(
                relative_rebased,
                {"relative_mesh": "completed/job-1/dense/scene.obj"},
            )

            with self.assertRaises(UnsafeArtifactPathError):
                rebase_output_paths(
                    {"outside": str(root / "outside.ply")},
                    old_root=processing,
                    new_root=completed,
                )

    def test_validate_scan_package_accepts_valid_minimal_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            report = validate_scan_package(scan_dir)

        self.assertEqual(report.image_count, 1)
        self.assertIsNone(report.high_resolution_frame_capture_enabled)
        self.assertIsNone(report.configured_video_resolution)
        self.assertIsNone(report.high_resolution_image_count)
        self.assertIsNone(report.fallback_image_count)
        self.assertEqual(report.frame_count, 1)
        self.assertEqual(report.video_count, 0)
        self.assertEqual(report.scan_id, "scan_test")
        self.assertEqual(report.scan_mode, "scene_scan")

    def test_validate_scan_package_preserves_typed_reconstruction_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            scope = {
                "schema_version": "1.0",
                "mode": "image_masks",
                "mask_space": "capture_image",
                "mask_convention": "white_keep_black_exclude",
                "mask_count": 1,
            }
            (scan_dir / "metadata" / "manifest.json").write_text(
                json.dumps({"reconstruction_scope": scope})
            )
            capture_masks = scan_dir / "masks" / "capture"
            capture_masks.mkdir(parents=True)
            (capture_masks / "frame_000001.jpg.png").write_bytes(
                _grayscale_png(1920, 1080)
            )

            package = validate_and_report_scan(scan_dir)
            generated_manifest = json.loads(package.manifest_path.read_text())

        self.assertEqual(package.validation.reconstruction_scope, scope)
        self.assertEqual(generated_manifest["reconstruction_scope"], scope)
        self.assertEqual(generated_manifest["file_counts"]["capture_masks"], 1)

    def test_validate_scan_package_preserves_post_capture_mask_authoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            authoring = {
                "schema_version": "1.0",
                "authoring_mode": "representative_frames",
                "coordinate_space": "normalized_capture_image",
                "mask_convention": "white_keep_black_exclude",
                "revision": 1,
                "representative_frames": [{
                    "frame_id": 1,
                    "image": "images/frame_000001.jpg",
                    "regions": [{
                        "operation": "keep",
                        "points": [
                            {"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1},
                            {"x": 0.9, "y": 0.9},
                        ],
                    }],
                }],
            }
            (scan_dir / "metadata" / "mask_authoring.json").write_text(json.dumps(authoring))

            package = validate_and_report_scan(scan_dir)
            generated_manifest = json.loads(package.manifest_path.read_text())

        self.assertEqual(package.validation.mask_authoring, authoring)
        self.assertEqual(generated_manifest["mask_authoring"], authoring)

    def test_validate_scan_package_accepts_complete_inactive_mask_proposals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            authoring = {
                "schema_version": "1.0",
                "authoring_mode": "representative_frames",
                "coordinate_space": "normalized_capture_image",
                "mask_convention": "white_keep_black_exclude",
                "revision": 1,
                "representative_frames": [{
                    "frame_id": 1,
                    "image": "images/frame_000001.jpg",
                    "regions": [{
                        "operation": "keep",
                        "points": [
                            {"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1},
                            {"x": 0.9, "y": 0.9},
                        ],
                    }],
                }],
            }
            (scan_dir / "metadata" / "mask_authoring.json").write_text(json.dumps(authoring))
            proposed = scan_dir / "masks" / "proposed"
            proposed.mkdir(parents=True)
            (proposed / "frame_000001.jpg.png").write_bytes(_grayscale_png(1920, 1080))

            report = validate_scan_package(scan_dir)

        self.assertEqual(report.capture_mask_count, 0)
        self.assertIsNone(report.reconstruction_scope)

    def test_validate_scan_package_rejects_proposals_without_authoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            proposed = scan_dir / "masks" / "proposed"
            proposed.mkdir(parents=True)
            (proposed / "frame_000001.jpg.png").write_bytes(_grayscale_png(1920, 1080))

            with self.assertRaisesRegex(
                ScanValidationError,
                "masks directory requires reconstruction_scope metadata",
            ):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_inactive_capture_masks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            authoring = {
                "schema_version": "1.0",
                "authoring_mode": "representative_frames",
                "coordinate_space": "normalized_capture_image",
                "mask_convention": "white_keep_black_exclude",
                "revision": 1,
                "representative_frames": [{
                    "frame_id": 1,
                    "image": "images/frame_000001.jpg",
                    "regions": [{
                        "operation": "keep",
                        "points": [
                            {"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1},
                            {"x": 0.9, "y": 0.9},
                        ],
                    }],
                }],
            }
            (scan_dir / "metadata" / "mask_authoring.json").write_text(json.dumps(authoring))
            capture = scan_dir / "masks" / "capture"
            capture.mkdir(parents=True)
            (capture / "frame_000001.jpg.png").write_bytes(_grayscale_png(1920, 1080))

            with self.assertRaisesRegex(
                ScanValidationError,
                "masks contains an unsupported directory or file",
            ):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_corrupt_capture_mask_pixel_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            scope = {
                "schema_version": "1.0",
                "mode": "image_masks",
                "mask_space": "capture_image",
                "mask_convention": "white_keep_black_exclude",
                "mask_count": 1,
            }
            (scan_dir / "metadata" / "manifest.json").write_text(
                json.dumps({"reconstruction_scope": scope})
            )
            capture_masks = scan_dir / "masks" / "capture"
            capture_masks.mkdir(parents=True)
            (capture_masks / "frame_000001.jpg.png").write_bytes(
                _png_header(1920, 1080, color_type=0)
            )

            with self.assertRaisesRegex(ScanValidationError, "Unable to decode PNG mask"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_png_decompression_bomb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            scope = {
                "schema_version": "1.0",
                "mode": "image_masks",
                "mask_space": "capture_image",
                "mask_convention": "white_keep_black_exclude",
                "mask_count": 1,
            }
            (scan_dir / "metadata" / "manifest.json").write_text(
                json.dumps({"reconstruction_scope": scope})
            )
            capture_masks = scan_dir / "masks" / "capture"
            capture_masks.mkdir(parents=True)
            (capture_masks / "frame_000001.jpg.png").write_bytes(
                _grayscale_png(1920, 1080)
            )

            with (
                patch(
                    "app.mask_processor.Image.open",
                    side_effect=Image.DecompressionBombError("unsafe dimensions"),
                ),
                self.assertRaisesRegex(ScanValidationError, "Unable to decode PNG mask"),
            ):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_invalid_reconstruction_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "metadata" / "manifest.json").write_text(
                json.dumps(
                    {
                        "reconstruction_scope": {
                            "schema_version": "1.0",
                            "mode": "unbounded",
                            "mask_space": "capture_image",
                            "mask_convention": "white_keep_black_exclude",
                            "mask_count": 1,
                        }
                    }
                )
            )

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_masks_without_scope_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            capture_masks = scan_dir / "masks" / "capture"
            capture_masks.mkdir(parents=True)
            (capture_masks / "frame_000001.jpg.png").write_bytes(
                _png_header(1920, 1080, color_type=0)
            )

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_capture_mask_count_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "metadata" / "manifest.json").write_text(
                json.dumps(
                    {
                        "reconstruction_scope": {
                            "schema_version": "1.0",
                            "mode": "image_masks",
                            "mask_space": "capture_image",
                            "mask_convention": "white_keep_black_exclude",
                            "mask_count": 1,
                        }
                    }
                )
            )
            (scan_dir / "masks" / "capture").mkdir(parents=True)

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_missing_image_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "images" / "frame_000001.jpg").unlink()

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_find_scan_root_skips_child_directory_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            external_scan = self._write_scan(root / "external")
            extracted_dir = root / "extracted"
            extracted_dir.mkdir()
            (extracted_dir / "scan_link").symlink_to(external_scan, target_is_directory=True)

            scan_root = find_scan_root(extracted_dir)

            self.assertEqual(scan_root, extracted_dir.resolve())
            with self.assertRaises(ScanValidationError):
                validate_and_report_scan(scan_root)
            self.assertFalse((external_scan / "metadata" / "manifest.json").exists())
            self.assertFalse((external_scan / "metadata" / "scan_report.json").exists())

    def test_validate_scan_package_accepts_optional_video_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            video_dir = scan_dir / "video"
            video_dir.mkdir()
            (video_dir / "scan.mov").write_bytes(b"fake mov")
            (scan_dir / "metadata" / "video.json").write_text(
                json.dumps([self._video_metadata()])
            )
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update({"image_count": 1, "video_count": 1})
            session_path.write_text(json.dumps(session))

            report = validate_scan_package(scan_dir)

        self.assertEqual(report.video_count, 1)
        self.assertEqual(report.video_metadata_count, 1)
        self.assertEqual(report.session_image_count, 1)
        self.assertEqual(report.session_video_count, 1)
        self.assertEqual(report.integrity_warnings, ())

    def test_validate_scan_package_rejects_missing_video_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "metadata" / "video.json").write_text(
                json.dumps([self._video_metadata(path="video/missing.mov")])
            )

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_non_video_metadata_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            video_dir = scan_dir / "video"
            video_dir.mkdir()
            (video_dir / "notes.txt").write_text("not a video")
            (scan_dir / "metadata" / "video.json").write_text(
                json.dumps([self._video_metadata(path="video/notes.txt")])
            )

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_video_reference_outside_video_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            preview_dir = scan_dir / "preview"
            preview_dir.mkdir()
            (preview_dir / "scan.mp4").write_bytes(b"fake mp4")
            (scan_dir / "metadata" / "video.json").write_text(
                json.dumps([self._video_metadata(path="preview/scan.mp4")])
            )

            with self.assertRaises(ScanValidationError):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_frame_reference_outside_images_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["image"] = "metadata/session.json"
            frame_path.write_text(json.dumps(frames))

            with self.assertRaisesRegex(ScanValidationError, "inside the images directory"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_symlinked_owned_directories(self) -> None:
        for directory_name in ("images", "metadata", "video"):
            with self.subTest(directory=directory_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scan_dir = self._write_scan(root)
                owned_path = scan_dir / directory_name
                external_path = root / f"external_{directory_name}"

                if directory_name == "video":
                    external_path.mkdir()
                    (external_path / "legacy.mov").write_bytes(b"fake mov")
                else:
                    owned_path.rename(external_path)

                owned_path.symlink_to(external_path, target_is_directory=True)

                with self.assertRaisesRegex(ScanValidationError, "must not be a symbolic link"):
                    if directory_name == "metadata":
                        validate_and_report_scan(scan_dir)
                    else:
                        validate_scan_package(scan_dir)

                if directory_name == "metadata":
                    self.assertFalse((external_path / "manifest.json").exists())
                    self.assertFalse((external_path / "scan_report.json").exists())

    def test_validate_scan_package_rejects_symlinked_metadata_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan_dir = self._write_scan(root)
            frames_path = scan_dir / "metadata" / "frames.json"
            external_frames = root / "external_frames.json"
            frames_path.rename(external_frames)
            frames_path.symlink_to(external_frames)

            with self.assertRaisesRegex(ScanValidationError, "symbolic links: frames.json"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_symlinked_metadata_read_write_targets(self) -> None:
        for name in (
            "manifest.json",
            "processing.json",
            "imu.json",
            "scan_report.json",
            "colmap_openmvs_plan.json",
            "mast3r_slam_neural_plan.json",
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scan_dir = self._write_scan(root)
                external_target = root / f"external_{name}"
                external_target.write_text("external sentinel")
                (scan_dir / "metadata" / name).symlink_to(external_target)

                with self.assertRaisesRegex(ScanValidationError, f"symbolic links: {name}"):
                    validate_and_report_scan(scan_dir)

                self.assertEqual(external_target.read_text(), "external sentinel")

    def test_validate_scan_package_rejects_symlinked_optional_capture_files(self) -> None:
        for directory_name in ("depth", "arkit", "preview"):
            with self.subTest(directory=directory_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scan_dir = self._write_scan(root)
                capture_dir = scan_dir / directory_name
                capture_dir.mkdir()
                external_file = root / f"external_{directory_name}.bin"
                external_file.write_bytes(b"external sentinel")
                (capture_dir / "frame.bin").symlink_to(external_file)

                with self.assertRaisesRegex(ScanValidationError, "symbolic links: frame.bin"):
                    validate_and_report_scan(scan_dir)

                self.assertEqual(external_file.read_bytes(), b"external sentinel")

    def test_validate_scan_package_rejects_nested_image_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            nested_dir = scan_dir / "images" / "nested"
            nested_dir.mkdir()
            image_path = scan_dir / "images" / "frame_000001.jpg"
            image_path.rename(nested_dir / image_path.name)
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["image"] = "images/nested/frame_000001.jpg"
            frame_path.write_text(json.dumps(frames))

            with self.assertRaisesRegex(ScanValidationError, "must not contain nested directories"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_duplicate_frame_ids_and_image_references(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            image_path = scan_dir / "images" / "frame_000002.jpg"
            image_path.write_bytes(b"not a real jpeg")
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            duplicate = dict(frames[0])
            duplicate["image"] = "images/frame_000002.jpg"
            frames.append(duplicate)
            frame_path.write_text(json.dumps(frames))

            with self.assertRaisesRegex(ScanValidationError, "Duplicate frame id"):
                validate_scan_package(scan_dir)

            frames[1]["id"] = 2
            frames[1]["image"] = frames[0]["image"]
            frame_path.write_text(json.dumps(frames))

            with self.assertRaisesRegex(ScanValidationError, "Duplicate image reference"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_invalid_frame_scalar_contract(self) -> None:
        invalid_values = {
            "id": True,
            "timestamp": float("inf"),
            "resolution": [1920, 0],
            "blur_score": float("nan"),
        }
        for key, value in invalid_values.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                scan_dir = self._write_scan(Path(tmp))
                frame_path = scan_dir / "metadata" / "frames.json"
                frames = json.loads(frame_path.read_text())
                frames[0][key] = value
                frame_path.write_text(json.dumps(frames))

                with self.assertRaises(ScanValidationError):
                    validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_non_increasing_frame_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "images" / "frame_000002.jpg").write_bytes(b"not a real jpeg")
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            second = dict(frames[0])
            second.update({"id": 2, "image": "images/frame_000002.jpg"})
            frames.append(second)
            frame_path.write_text(json.dumps(frames))

            with self.assertRaisesRegex(ScanValidationError, "timestamps must increase"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_session_file_count_mismatch(self) -> None:
        count_fields = {"image_count": 2, "video_count": 1}
        for key, value in count_fields.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                scan_dir = self._write_scan(Path(tmp))
                session_path = scan_dir / "metadata" / "session.json"
                session = json.loads(session_path.read_text())
                session[key] = value
                session_path.write_text(json.dumps(session))

                with self.assertRaisesRegex(ScanValidationError, f"{key} .* does not match"):
                    validate_scan_package(scan_dir)

    def test_validate_scan_package_accepts_high_resolution_capture_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["image_source"] = "arkit_high_resolution"
            frame_path.write_text(json.dumps(frames))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update(
                {
                    "high_resolution_frame_capture_enabled": True,
                    "configured_video_resolution": [1920, 1440],
                    "high_resolution_image_count": 1,
                    "fallback_image_count": 0,
                }
            )
            session_path.write_text(json.dumps(session))

            report = validate_scan_package(scan_dir)

        self.assertEqual(report.image_count, 1)
        self.assertTrue(report.high_resolution_frame_capture_enabled)
        self.assertEqual(report.configured_video_resolution, (1920, 1440))
        self.assertEqual(report.high_resolution_image_count, 1)
        self.assertEqual(report.fallback_image_count, 0)

    def test_validate_scan_package_rejects_high_resolution_count_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["image_source"] = "arkit_high_resolution"
            frame_path.write_text(json.dumps(frames))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update(
                {
                    "high_resolution_frame_capture_enabled": True,
                    "configured_video_resolution": [1920, 1440],
                    "high_resolution_image_count": 0,
                    "fallback_image_count": 1,
                }
            )
            session_path.write_text(json.dumps(session))

            with self.assertRaisesRegex(
                ScanValidationError,
                "Per-frame image_source counts do not match",
            ):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_fallback_without_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["image_source"] = "arkit_video_frame_fallback"
            frame_path.write_text(json.dumps(frames))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update(
                {
                    "high_resolution_frame_capture_enabled": True,
                    "configured_video_resolution": [1920, 1440],
                    "high_resolution_image_count": 0,
                    "fallback_image_count": 1,
                }
            )
            session_path.write_text(json.dumps(session))

            with self.assertRaisesRegex(
                ScanValidationError,
                "fallback image must declare a reason",
            ):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_partial_capture_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session["high_resolution_frame_capture_enabled"] = True
            session_path.write_text(json.dumps(session))

            with self.assertRaisesRegex(
                ScanValidationError,
                "High-resolution capture session evidence is incomplete",
            ):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_invalid_video_scalar_contract(self) -> None:
        invalid_values = {
            "captured_at": "2026-07-07T00:00:00",
            "duration_seconds": 0,
            "frame_rate": float("nan"),
            "resolution": [1920, -1],
            "codec": "",
            "includes_audio": 0,
        }
        for key, value in invalid_values.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                scan_dir = self._write_scan(Path(tmp))
                video_dir = scan_dir / "video"
                video_dir.mkdir()
                (video_dir / "scan.mov").write_bytes(b"fake mov")
                metadata = self._video_metadata()
                metadata[key] = value
                (scan_dir / "metadata" / "video.json").write_text(json.dumps([metadata]))

                with self.assertRaises(ScanValidationError):
                    validate_scan_package(scan_dir)

    def test_validate_scan_package_rejects_duplicate_or_unreferenced_video_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            video_dir = scan_dir / "video"
            video_dir.mkdir()
            (video_dir / "scan.mov").write_bytes(b"fake mov")
            video_path = scan_dir / "metadata" / "video.json"
            video_path.write_text(json.dumps([self._video_metadata(), self._video_metadata()]))

            with self.assertRaisesRegex(ScanValidationError, "Duplicate video reference"):
                validate_scan_package(scan_dir)

            video_path.write_text("[]")
            with self.assertRaisesRegex(ScanValidationError, "without metadata references"):
                validate_scan_package(scan_dir)

    def test_validate_scan_package_reports_legacy_video_without_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            video_dir = scan_dir / "video"
            video_dir.mkdir()
            (video_dir / "legacy.mov").write_bytes(b"fake mov")

            validation = validate_scan_package(scan_dir)
            report_path = write_scan_report(scan_dir, validation)
            payload = json.loads(report_path.read_text())

        self.assertEqual(validation.video_count, 1)
        self.assertEqual(validation.video_metadata_count, 0)
        self.assertEqual(validation.integrity_warnings, ("video_metadata_missing",))
        self.assertEqual(
            payload["package_integrity"]["validated_image_references"],
            1,
        )
        self.assertEqual(payload["package_integrity"]["warnings"], ["video_metadata_missing"])
        self.assertIn("video_metadata_missing", payload["warnings"])

    def test_colmap_command_sequence_contains_expected_stages(self) -> None:
        commands = build_colmap_commands(Path("/tmp/scan"))
        stages = [command[1] for command in commands]

        self.assertEqual(
            stages,
            [
                "feature_extractor",
                "sequential_matcher",
                "mapper",
                "image_undistorter",
                "patch_match_stereo",
                "stereo_fusion",
            ],
        )

    def test_colmap_gpu_flags_match_colmap_4_option_names(self) -> None:
        commands = build_colmap_commands(Path("/tmp/scan"))

        self.assertIn("--FeatureExtraction.use_gpu", commands[0])
        self.assertIn("--FeatureMatching.use_gpu", commands[1])

    def test_colmap_can_share_intrinsics_per_image_folder(self) -> None:
        from app.colmap_runner import ColmapConfig

        commands = build_colmap_commands(
            Path("/tmp/scan"),
            ColmapConfig(single_camera=False, single_camera_per_folder=True),
        )
        feature_extractor = commands[0]

        self.assertEqual(
            feature_extractor[feature_extractor.index("--ImageReader.single_camera") + 1],
            "0",
        )
        self.assertEqual(
            feature_extractor[
                feature_extractor.index("--ImageReader.single_camera_per_folder") + 1
            ],
            "1",
        )

    def test_colmap_rejects_conflicting_camera_sharing_modes(self) -> None:
        from app.colmap_runner import ColmapConfig

        with self.assertRaisesRegex(ValueError, "both single and per-folder"):
            build_colmap_commands(
                Path("/tmp/scan"),
                ColmapConfig(single_camera=True, single_camera_per_folder=True),
            )

    def test_gpu_runner_groups_mixed_resolutions_for_per_folder_intrinsics(self) -> None:
        module = load_reconstruct_gpu_module()
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = Path(tmp) / "scan"
            images_dir = scan_dir / "images"
            metadata_dir = scan_dir / "metadata"
            images_dir.mkdir(parents=True)
            metadata_dir.mkdir()
            Image.new("RGB", (4, 3), "red").save(images_dir / "high.jpg")
            Image.new("RGB", (2, 2), "blue").save(images_dir / "fallback.jpg")
            (metadata_dir / "frames.json").write_text(json.dumps([
                {
                    "id": 1,
                    "image": "images/high.jpg",
                    "timestamp": 1.0,
                    "resolution": [4, 3],
                },
                {
                    "id": 2,
                    "image": "images/fallback.jpg",
                    "timestamp": 2.0,
                    "resolution": [2, 2],
                },
            ]))
            (metadata_dir / "session.json").write_text("{}")

            groups = module.group_images_by_resolution(scan_dir)

            self.assertEqual(groups, {"2x2": 1, "4x3": 1})
            self.assertTrue((images_dir / "4x3" / "high.jpg").is_file())
            self.assertTrue((images_dir / "2x2" / "fallback.jpg").is_file())
            self.assertFalse((images_dir / "high.jpg").exists())
            self.assertFalse((images_dir / "fallback.jpg").exists())

    def test_gpu_runner_rejects_capture_masks_before_grouping_images(self) -> None:
        module = load_reconstruct_gpu_module()
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = Path(tmp)
            metadata_dir = scan_dir / "metadata"
            metadata_dir.mkdir()
            (metadata_dir / "frames.json").write_text("[]")
            (metadata_dir / "session.json").write_text("{}")
            (metadata_dir / "manifest.json").write_text(json.dumps({"reconstruction_scope": {
                "schema_version": "1.0", "mode": "image_masks", "mask_space": "capture_image",
                "mask_convention": "white_keep_black_exclude", "mask_count": 1,
            }}))
            with self.assertRaisesRegex(ValueError, "does not yet support capture masks"):
                module.group_images_by_resolution(scan_dir)
            self.assertFalse((scan_dir / "images").exists())

    def test_gpu_runner_rejects_explicit_masks_before_preparing_workspace(self) -> None:
        module = load_reconstruct_gpu_module()
        with patch.object(sys, "argv", ["reconstruct_gpu.py", "unused.zip", "--camera-sharing",
                                        "per-folder", "--use-masks"]), \
             patch.object(module, "prepare_scan_source") as prepare, \
             self.assertRaises(SystemExit) as error:
            module.main()
        self.assertEqual(error.exception.code, 2)
        prepare.assert_not_called()

    def test_colmap_masks_are_forwarded_only_to_configured_stages(self) -> None:
        from app.colmap_runner import ColmapConfig

        feature_masks = Path("/tmp/capture masks")
        fusion_masks = Path("/tmp/dense masks")
        commands = build_colmap_commands(
            Path("/tmp/scan"),
            ColmapConfig(
                feature_mask_path=feature_masks,
                stereo_fusion_mask_path=fusion_masks,
            ),
        )

        feature_extractor = commands[0]
        fusion = commands[-1]
        self.assertEqual(
            feature_extractor[feature_extractor.index("--ImageReader.mask_path") + 1],
            str(feature_masks.resolve()),
        )
        self.assertEqual(
            fusion[fusion.index("--StereoFusion.mask_path") + 1],
            str(fusion_masks.resolve()),
        )

    def test_colmap_commands_can_be_split_by_sparse_and_dense_stages(self) -> None:
        sparse_commands = build_colmap_sparse_commands(Path("/tmp/scan"))
        dense_commands = build_colmap_dense_commands(Path("/tmp/scan"))

        self.assertEqual([command[1] for command in sparse_commands], [
            "feature_extractor",
            "sequential_matcher",
            "mapper",
        ])
        self.assertEqual([command[1] for command in dense_commands], [
            "image_undistorter",
            "patch_match_stereo",
            "stereo_fusion",
        ])

    def test_blender_asset_parser_accepts_supported_options(self) -> None:
        module = load_blender_script_module()
        options = module.parse_blender_args(
            [
                "scan.obj",
                "scan.blend",
                "--scale",
                "0.5",
                "--decimate-ratio",
                "0.25",
                "--texture-dir",
                "textures",
                "--export-glb",
                "scan.glb",
                "--obj-forward-axis",
                "NEGATIVE_Y",
                "--obj-up-axis",
                "Z",
                "--origin",
                "none",
            ]
        )

        self.assertEqual(options.input_path, Path("scan.obj"))
        self.assertEqual(options.output_path, Path("scan.blend"))
        self.assertEqual(options.scale, 0.5)
        self.assertEqual(options.decimate_ratio, 0.25)
        self.assertEqual(options.texture_dir, Path("textures"))
        self.assertEqual(options.export_glb, Path("scan.glb"))
        self.assertEqual(options.obj_forward_axis, "NEGATIVE_Y")
        self.assertEqual(options.obj_up_axis, "Z")
        self.assertEqual(options.origin, "none")

    def test_blender_asset_parser_rejects_bad_decimate_ratio(self) -> None:
        module = load_blender_script_module()

        with self.assertRaises(SystemExit):
            module.parse_blender_args(["scan.obj", "scan.blend", "--decimate-ratio", "2"])

    def test_blender_asset_parser_rejects_collinear_obj_axes(self) -> None:
        module = load_blender_script_module()

        with self.assertRaises(SystemExit):
            module.parse_blender_args(
                [
                    "scan.obj",
                    "scan.blend",
                    "--obj-forward-axis",
                    "NEGATIVE_Z",
                    "--obj-up-axis",
                    "Z",
                ]
            )

    def test_blender_asset_parser_requires_cleanup_recipe_and_report_together(self) -> None:
        module = load_blender_script_module()

        with self.assertRaises(SystemExit):
            module.parse_blender_args(
                ["scan.obj", "scan.blend", "--cleanup-recipe", "cleanup.json"]
            )

    def test_blender_cleanup_recipe_parses_box_and_component_rules(self) -> None:
        module = load_blender_script_module()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cleanup.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "revision": 3,
                        "crop": {
                            "shape": "box",
                            "center": [1, 2, 3],
                            "size": [4, 6, 8],
                            "keep": "inside",
                        },
                        "loose_components": {
                            "keep_largest": 2,
                            "minimum_vertices": 100,
                        },
                    }
                )
            )

            recipe = module.load_cleanup_recipe(path)

        self.assertEqual(recipe.crop.shape, "box")
        self.assertEqual(recipe.revision, 3)
        self.assertEqual(recipe.crop.center, (1.0, 2.0, 3.0))
        self.assertEqual(recipe.crop.size, (4.0, 6.0, 8.0))
        self.assertEqual(recipe.loose_components.keep_largest, 2)
        self.assertEqual(recipe.loose_components.minimum_vertices, 100)
        normalized = module.cleanup_recipe_payload(recipe)
        self.assertEqual(normalized["revision"], 3)
        self.assertEqual(module.mesh_crop_payload(recipe.crop)["shape"], "box")
        self.assertTrue(module.point_is_retained((3, 5, 7), recipe.crop))
        self.assertFalse(module.point_is_retained((3.01, 5, 7), recipe.crop))

    def test_blender_cleanup_recipe_supports_inverted_z_axis_cylinder(self) -> None:
        module = load_blender_script_module()
        crop = module.MeshCrop(
            shape="cylinder",
            center=(0, 0, 0),
            keep="outside",
            radius=2,
            height=4,
        )

        self.assertFalse(module.point_is_retained((1, 1, 1), crop))
        self.assertTrue(module.point_is_retained((2.1, 0, 0), crop))
        self.assertTrue(module.point_is_retained((0, 0, 2.1), crop))

    def test_blender_cleanup_recipe_rejects_unknown_or_nonfinite_fields(self) -> None:
        module = load_blender_script_module()
        with tempfile.TemporaryDirectory() as tmp:
            unknown = Path(tmp) / "unknown.json"
            unknown.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "revision": 1,
                        "crop": {
                            "shape": "box",
                            "center": [0, 0, 0],
                            "size": [1, 1, 1],
                            "keep": "inside",
                            "rotation": [0, 0, 0],
                        },
                    }
                )
            )
            nonfinite = Path(tmp) / "nonfinite.json"
            nonfinite.write_text(
                '{"schema_version":"1.0","revision":1,"crop":{"shape":"box",'
                '"center":[0,0,0],"size":[1,1,NaN],"keep":"inside"}}'
            )

            with self.assertRaises(SystemExit):
                module.load_cleanup_recipe(unknown)
            with self.assertRaises(SystemExit):
                module.load_cleanup_recipe(nonfinite)

    def test_blender_prepare_cleanup_exports_retained_selection_and_report(self) -> None:
        module = load_blender_script_module()
        calls: list[tuple[str, object]] = []
        source = SimpleNamespace(name="source")
        retained = SimpleNamespace(name="retained")
        recipe = module.MeshCleanupRecipe(
            "1.0",
            crop=module.MeshCrop(
                shape="box",
                center=(0, 0, 0),
                keep="inside",
                size=(2, 2, 2),
            ),
        )
        evidence = {
            "schema_version": "1.0",
            "source_vertex_count": 10,
            "retained_vertex_count": 6,
            "objects": [],
        }
        fake_bpy = SimpleNamespace(
            data=SimpleNamespace(images=[]),
            ops=SimpleNamespace(
                wm=SimpleNamespace(
                    save_as_mainfile=lambda filepath: calls.append(("save", filepath))
                ),
                export_scene=SimpleNamespace(
                    gltf=lambda **kwargs: calls.append(("export", kwargs))
                ),
            )
        )

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            sys.modules, {"bpy": fake_bpy}
        ), patch.object(module, "load_cleanup_recipe", return_value=recipe), patch.object(
            module, "clear_scene"
        ), patch.object(
            module, "import_asset", return_value=[source]
        ), patch.object(
            module, "normalize_scene_names"
        ), patch.object(
            module, "configure_units"
        ), patch.object(
            module, "apply_scale"
        ), patch.object(
            module, "set_origins"
        ), patch.object(
            module, "apply_reversible_cleanup", return_value=([retained], evidence)
        ), patch.object(
            module,
            "finalize_cleanup_evidence",
            side_effect=lambda _objects, _recipe, current_evidence, **_kwargs: {
                **current_evidence,
                "final_verification_passed": True,
            },
        ), patch.object(
            module, "select_only"
        ) as select_only:
            root = Path(tmp)
            report = root / "mesh_cleanup_report.json"
            module.prepare_asset(
                module.BlenderAssetOptions(
                    input_path=Path("scan.obj"),
                    output_path=root / "scan.blend",
                    export_glb=root / "scan.glb",
                    cleanup_recipe=root / "cleanup.json",
                    cleanup_report=report,
                    obj_forward_axis="NEGATIVE_Y",
                    obj_up_axis="Z",
                )
            )
            report_payload = json.loads(report.read_text())

        select_only.assert_called_once_with(fake_bpy, [retained])
        export = next(value for name, value in calls if name == "export")
        self.assertTrue(export["use_selection"])
        self.assertEqual(export["export_format"], "GLB")
        self.assertTrue(report_payload["final_verification_passed"])
        self.assertTrue(report_payload["blend_saved"])
        self.assertTrue(report_payload["glb_exported"])
        self.assertTrue(report_payload["glb_export_selection_only"])
        self.assertEqual(
            report_payload["import_settings"],
            {
                "format": "obj",
                "obj_forward_axis": "NEGATIVE_Y",
                "obj_up_axis": "Z",
            },
        )

    def test_blender_crop_only_finalization_skips_component_graph_and_preserves_counts(self) -> None:
        module = load_blender_script_module()
        retained = SimpleNamespace(
            name="retained",
            type="MESH",
            data=SimpleNamespace(
                vertices=[
                    SimpleNamespace(index=index, co=(0.0, 0.0, 0.0))
                    for index in range(4)
                ],
                edges=[],
            ),
        )
        recipe = module.MeshCleanupRecipe(
            "1.0",
            crop=module.MeshCrop(
                shape="box",
                center=(0, 0, 0),
                keep="inside",
                size=(2, 2, 2),
            ),
        )
        evidence = {
            "schema_version": "1.0",
            "source_vertex_count": 10,
            "pre_decimation_vertex_count": 6,
            "retained_vertex_count": 6,
            "objects": [
                {
                    "object": "retained",
                    "source_vertex_count": 10,
                    "pre_decimation_vertex_count": 6,
                    "retained_vertex_count": 6,
                }
            ],
        }

        with patch.object(
            module, "_world_point", return_value=(0.0, 0.0, 0.0)
        ), patch.object(module, "_mesh_component_sizes") as component_sizes:
            result = module.finalize_cleanup_evidence(
                [retained],
                recipe,
                evidence,
                decimate_ratio=0.5,
            )

        component_sizes.assert_not_called()
        self.assertEqual(result["pre_decimation_vertex_count"], 6)
        self.assertEqual(result["final_vertex_count"], 4)
        self.assertEqual(result["retained_vertex_count"], 4)
        self.assertEqual(result["decimate_ratio"], 0.5)
        self.assertFalse(result["component_count_measured"])
        self.assertIsNone(result["objects"][0]["retained_component_count"])

    def test_blender_component_finalization_measures_requested_graph(self) -> None:
        module = load_blender_script_module()
        retained = SimpleNamespace(
            name="retained",
            type="MESH",
            data=SimpleNamespace(
                vertices=[SimpleNamespace(index=index) for index in range(4)],
                edges=[],
            ),
        )
        recipe = module.MeshCleanupRecipe(
            "1.0",
            loose_components=module.LooseComponentRule(
                keep_largest=1,
                minimum_vertices=2,
            ),
        )
        evidence = {
            "schema_version": "1.0",
            "source_vertex_count": 4,
            "pre_decimation_vertex_count": 4,
            "retained_vertex_count": 4,
            "objects": [
                {
                    "object": "retained",
                    "source_vertex_count": 4,
                    "pre_decimation_vertex_count": 4,
                    "retained_vertex_count": 4,
                }
            ],
        }

        with patch.object(
            module, "_mesh_component_sizes", return_value=[4]
        ) as component_sizes:
            result = module.finalize_cleanup_evidence([retained], recipe, evidence)

        component_sizes.assert_called_once_with(retained.data)
        self.assertTrue(result["component_count_measured"])
        self.assertEqual(result["objects"][0]["retained_component_count"], 1)

    def test_blender_cleanup_counts_loose_components(self) -> None:
        module = load_blender_script_module()
        mesh = SimpleNamespace(
            vertices=[SimpleNamespace(index=index) for index in range(6)],
            edges=[
                SimpleNamespace(vertices=(0, 1)),
                SimpleNamespace(vertices=(1, 2)),
                SimpleNamespace(vertices=(3, 4)),
            ],
        )

        self.assertEqual(module._mesh_component_sizes(mesh), [3, 2, 1])

    def test_blender_script_args_use_separator_payload(self) -> None:
        module = load_blender_script_module()

        args = module.blender_script_args(["blender", "--background", "--", "input.ply", "out.blend"])

        self.assertEqual(args, ["input.ply", "out.blend"])

    def test_blender_asset_parser_normalizes_units(self) -> None:
        module = load_blender_script_module()

        options = module.parse_blender_args(["scan.glb", "scan.blend", "--set-units", "imperial"])

        self.assertEqual(options.set_units, "IMPERIAL")

    def test_blender_import_asset_uses_legacy_obj_fallback(self) -> None:
        module = load_blender_script_module()
        calls: list[tuple[str, dict[str, str]]] = []
        scene = SimpleNamespace(objects=[])

        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=scene),
            ops=SimpleNamespace(
                wm=SimpleNamespace(),
                import_scene=SimpleNamespace(
                    obj=lambda **kwargs: calls.append(("legacy_obj", kwargs))
                ),
                import_mesh=SimpleNamespace(),
            ),
        )

        module.import_asset(
            bpy,
            Path("scan.obj"),
            obj_forward_axis="NEGATIVE_Z",
            obj_up_axis="Y",
        )

        self.assertEqual(
            calls,
            [
                (
                    "legacy_obj",
                    {
                        "filepath": "scan.obj",
                        "axis_forward": "-Z",
                        "axis_up": "Y",
                    },
                )
            ],
        )

    def test_blender_import_asset_forwards_native_obj_axes(self) -> None:
        module = load_blender_script_module()
        calls: list[dict[str, str]] = []
        scene = SimpleNamespace(objects=[])
        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=scene),
            ops=SimpleNamespace(
                wm=SimpleNamespace(obj_import=lambda **kwargs: calls.append(kwargs)),
                import_scene=SimpleNamespace(),
                import_mesh=SimpleNamespace(),
            ),
        )

        module.import_asset(
            bpy,
            Path("scan.obj"),
            obj_forward_axis="NEGATIVE_Y",
            obj_up_axis="Z",
        )

        self.assertEqual(
            calls,
            [
                {
                    "filepath": "scan.obj",
                    "forward_axis": "NEGATIVE_Y",
                    "up_axis": "Z",
                }
            ],
        )

    def test_blender_import_asset_uses_legacy_ply_fallback(self) -> None:
        module = load_blender_script_module()
        calls: list[tuple[str, str]] = []
        scene = SimpleNamespace(objects=[])

        bpy = SimpleNamespace(
            context=SimpleNamespace(scene=scene),
            ops=SimpleNamespace(
                wm=SimpleNamespace(),
                import_scene=SimpleNamespace(),
                import_mesh=SimpleNamespace(
                    ply=lambda filepath: calls.append(("legacy_ply", filepath))
                ),
            ),
        )

        module.import_asset(bpy, Path("scan.ply"))

        self.assertEqual(calls, [("legacy_ply", "scan.ply")])

    def test_blender_relink_textures_updates_matching_images(self) -> None:
        module = load_blender_script_module()

        class FakeImage:
            def __init__(self) -> None:
                self.filepath = "missing/texture_0.jpg"

            def filepath_from_user(self) -> str:
                return self.filepath

        with tempfile.TemporaryDirectory() as tmp:
            texture_dir = Path(tmp)
            replacement = texture_dir / "texture_0.jpg"
            replacement.write_bytes(b"fake texture")
            image = FakeImage()
            bpy = SimpleNamespace(data=SimpleNamespace(images=[image]))

            module.relink_textures(bpy, texture_dir)

        self.assertEqual(image.filepath, str(replacement))

    def test_blender_prepare_asset_runs_core_operations_with_fake_bpy(self) -> None:
        module = load_blender_script_module()
        calls: list[tuple[str, object]] = []

        class FakeModifier:
            name = "scanner_decimate"

            def __init__(self) -> None:
                self.ratio = None

        class FakeModifiers:
            def new(self, name: str, type: str) -> FakeModifier:
                calls.append(("modifier_new", (name, type)))
                return FakeModifier()

        class FakeObject:
            type = "MESH"

            def __init__(self) -> None:
                self.name = "Imported"
                self.scale = (1.0, 1.0, 1.0)
                self.modifiers = FakeModifiers()

            def select_set(self, selected: bool) -> None:
                calls.append(("select_set", selected))

        fake_object = FakeObject()
        objects: list[FakeObject] = []

        class FakeWM:
            def obj_import(self, **kwargs: str) -> None:
                calls.append(("obj_import", kwargs))
                objects.append(fake_object)

            def save_as_mainfile(self, filepath: str) -> None:
                calls.append(("save", filepath))

        bpy = SimpleNamespace(
            context=SimpleNamespace(
                scene=SimpleNamespace(objects=objects, unit_settings=SimpleNamespace(system="NONE")),
                view_layer=SimpleNamespace(objects=SimpleNamespace(active=None)),
            ),
            data=SimpleNamespace(images=[]),
            ops=SimpleNamespace(
                object=SimpleNamespace(
                    select_all=lambda action: calls.append(("select_all", action)),
                    delete=lambda: calls.append(("delete", None)),
                    transform_apply=lambda location, rotation, scale: calls.append(
                        ("transform_apply", (location, rotation, scale))
                    ),
                    origin_set=lambda type, center=None: calls.append(("origin_set", (type, center))),
                    modifier_apply=lambda modifier: calls.append(("modifier_apply", modifier)),
                ),
                wm=FakeWM(),
                import_scene=SimpleNamespace(gltf=lambda filepath: calls.append(("gltf_import", filepath))),
                export_scene=SimpleNamespace(
                    gltf=lambda filepath, export_format: calls.append(("gltf_export", (filepath, export_format)))
                ),
            ),
        )

        options = module.BlenderAssetOptions(
            input_path=Path("scan.obj"),
            output_path=Path("/tmp/scan.blend"),
            scale=2.0,
            decimate_ratio=0.5,
            export_glb=Path("/tmp/scan.glb"),
        )

        module.clear_scene(bpy)
        imported = module.import_asset(bpy, options.input_path)
        module.configure_units(bpy, options.set_units)
        module.apply_scale(bpy, imported, options.scale)
        module.set_origins(bpy, imported, options.origin)
        module.apply_decimation(bpy, imported, options.decimate_ratio)
        bpy.ops.wm.save_as_mainfile(filepath=str(options.output_path))
        bpy.ops.export_scene.gltf(filepath=str(options.export_glb), export_format="GLB")

        self.assertIn(
            (
                "obj_import",
                {
                    "filepath": "scan.obj",
                    "forward_axis": "NEGATIVE_Z",
                    "up_axis": "Y",
                },
            ),
            calls,
        )
        self.assertIn(("transform_apply", (False, False, True)), calls)
        self.assertIn(("origin_set", ("ORIGIN_GEOMETRY", "BOUNDS")), calls)
        self.assertIn(("modifier_apply", "scanner_decimate"), calls)
        self.assertIn(("save", "/tmp/scan.blend"), calls)
        self.assertIn(("gltf_export", ("/tmp/scan.glb", "GLB")), calls)
        self.assertEqual(bpy.context.scene.unit_settings.system, "METRIC")

    def test_gpu_runner_dry_run_reports_colmap_fused_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan_dir = self._write_scan(root)
            Image.new("RGB", (1920, 1080), color=(120, 100, 80)).save(
                scan_dir / "images" / "frame_000001.jpg"
            )
            output_root = root / "outputs"
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "reconstruct_gpu.py"),
                    str(scan_dir),
                    "--output-root",
                    str(output_root),
                    "--openmvs-point-cloud-source",
                    "colmap_fused",
                    "--scope-mode",
                    "unbounded",
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((output_root / "scan_test" / "report.json").read_text())
            processing = json.loads(
                (
                    output_root
                    / "scan_test"
                    / "source"
                    / "scan_test"
                    / "metadata"
                    / "processing.json"
                ).read_text()
            )
            processing_step = processing["steps"]["gpu_reconstruction"]
            prepared_scan = output_root / "scan_test" / "source" / "scan_test"
            self.assertTrue((prepared_scan / "sparse").is_dir())
            self.assertTrue((prepared_scan / "dense").is_dir())

        self.assertEqual(
            report["openmvs_settings"]["point_cloud_source"],
            "colmap_fused",
        )
        self.assertNotIn("DensifyPointCloud", [command[0] for command in report["commands"]])
        self.assertIn("patch_match_stereo", [command[1] for command in report["commands"]])
        self.assertTrue(report["outputs"]["dense_point_cloud"].endswith("fused.ply"))
        self.assertEqual(
            processing_step["state"],
            "planned",
        )
        self.assertEqual(
            processing_step["openmvs_settings"]["point_cloud_source"],
            "colmap_fused",
        )

    def test_colmap_workspace_preparation_creates_requested_output_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = Path(tmp) / "scan"
            prepare_colmap_output_directories(scan_dir, include_dense=False)
            self.assertTrue((scan_dir / "sparse").is_dir())
            self.assertFalse((scan_dir / "dense").exists())

            prepare_colmap_output_directories(scan_dir)
            self.assertTrue((scan_dir / "dense").is_dir())

    def test_openmvs_pipeline_runs_commands_from_dense_workspace(self) -> None:
        scan_dir = Path("/tmp/scanner-openmvs-workspace").resolve()

        with (
            patch("app.openmvs_runner.run_command") as run_command_mock,
            patch("app.openmvs_runner.inspect_ply_point_budget") as depth_check,
            patch("app.openmvs_runner.inspect_openmvs_dense_cloud") as inspect_mock,
            patch("app.openmvs_runner.write_texture_report") as texture_check,
        ):
            depth_check.return_value.point_count = 20_000
            result = run_openmvs_pipeline(scan_dir)

        self.assertEqual(result, scan_dir / "dense" / "scene_textured.obj")
        self.assertEqual(run_command_mock.call_count, 4)
        for call in run_command_mock.call_args_list:
            self.assertEqual(call.kwargs["cwd"], scan_dir / "dense")
        inspect_mock.assert_called_once()
        texture_check.assert_called_once_with(scan_dir / 'dense/scene_textured.obj', scan_dir / 'dense/texture_quality.json')

    def test_openmvs_fused_cloud_pipeline_checks_budget_before_meshing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = Path(tmp).resolve()
            events: list[str] = []

            def record_command(command: list[str], cwd: Path | None = None) -> None:
                self.assertEqual(cwd, scan_dir / "dense")
                events.append(command[0])

            def record_inspection(*_: object) -> None:
                events.append("inspect_mesh_input")

            config = OpenMVSConfig(
                point_cloud_source="colmap_fused",
                scope_mode="unbounded",
            )
            with (
                patch("app.openmvs_runner.run_command", side_effect=record_command),
                patch("app.openmvs_runner.write_texture_report", side_effect=lambda *_: events.append('inspect_texture')),
                patch(
                    "app.openmvs_runner.inspect_openmvs_dense_cloud",
                    side_effect=record_inspection,
                ),
            ):
                run_openmvs_pipeline(scan_dir, config)

        self.assertEqual(
            events,
            [
                "InterfaceCOLMAP",
                "inspect_mesh_input",
                "ReconstructMesh",
                "TextureMesh",
                "inspect_texture",
            ],
        )

    def test_openmvs_fused_cloud_budget_failure_stops_before_meshing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = Path(tmp).resolve()
            dense_dir = scan_dir / "dense"
            dense_dir.mkdir()
            commands_run: list[str] = []

            def record_command(command: list[str], cwd: Path | None = None) -> None:
                commands_run.append(command[0])
                if command[0] == "InterfaceCOLMAP":
                    (dense_dir / "scene.ply").write_bytes(
                        b"ply\nformat ascii 1.0\nelement vertex 11\nend_header\n"
                    )

            config = OpenMVSConfig(
                point_cloud_source="colmap_fused",
                scope_mode="unbounded",
                point_warning_limit=5,
                point_hard_limit=10,
            )
            with (
                patch("app.openmvs_runner.run_command", side_effect=record_command),
                self.assertRaises(PointCloudBudgetError),
            ):
                run_openmvs_pipeline(scan_dir, config)

        self.assertEqual(commands_run, ["InterfaceCOLMAP"])

    def test_openmvs_fused_cloud_commands_keep_interface_scene_for_texturing(self) -> None:
        scan_dir = Path("/tmp/scanner-openmvs-fused")
        commands = build_openmvs_commands(
            scan_dir,
            OpenMVSConfig(
                point_cloud_source="colmap_fused",
                scope_mode="unbounded",
            ),
        )

        self.assertEqual(
            [command[0] for command in commands],
            ["InterfaceCOLMAP", "ReconstructMesh", "TextureMesh"],
        )
        reconstruct = commands[1]
        self.assertEqual(reconstruct[1], str(scan_dir / "dense" / "scene.mvs"))
        self.assertEqual(
            reconstruct[reconstruct.index("--pointcloud-file") + 1],
            str(scan_dir / "dense" / "scene.ply"),
        )
        self.assertEqual(
            reconstruct[reconstruct.index("--crop-to-roi") + 1],
            "0",
        )
        texture = commands[2]
        self.assertEqual(texture[1], str(scan_dir / "dense" / "scene.mvs"))
        self.assertEqual(
            texture[texture.index("-m") + 1],
            str(scan_dir / "dense" / "scene_mesh.ply"),
        )
        for command in commands:
            self.assertEqual(
                command[command.index("--working-folder") + 1],
                str(scan_dir / "dense"),
            )

    def test_openmvs_fused_cloud_refine_uses_explicit_mesh_files(self) -> None:
        scan_dir = Path("/tmp/scanner-openmvs-fused-refine")
        commands = build_openmvs_commands(
            scan_dir,
            OpenMVSConfig(
                point_cloud_source="colmap_fused",
                scope_mode="unbounded",
                include_refine=True,
            ),
        )

        self.assertEqual(
            [command[0] for command in commands],
            ["InterfaceCOLMAP", "ReconstructMesh", "RefineMesh", "TextureMesh"],
        )
        refine = commands[2]
        self.assertEqual(refine[1], str(scan_dir / "dense" / "scene.mvs"))
        self.assertEqual(
            refine[refine.index("--mesh-file") + 1],
            str(scan_dir / "dense" / "scene_mesh.ply"),
        )
        texture = commands[3]
        self.assertEqual(texture[1], str(scan_dir / "dense" / "scene.mvs"))
        self.assertEqual(
            texture[texture.index("-m") + 1],
            str(scan_dir / "dense" / "scene_mesh_refined.ply"),
        )

    def test_openmvs_commands_densify_with_explicit_scope_controls(self) -> None:
        scan_dir = Path("/tmp/scanner-openmvs-scope")
        commands = build_openmvs_commands(scan_dir)

        self.assertEqual([command[0] for command in commands], [
            "InterfaceCOLMAP",
            "DensifyPointCloud",
            "ReconstructMesh",
            "TextureMesh",
        ])
        densify = commands[1]
        self.assertIn(str(scan_dir / "dense" / "scene_dense.mvs"), densify)
        self.assertEqual(densify[densify.index("--number-views-fuse") + 1], "3")
        self.assertEqual(densify[densify.index("--filter-point-cloud") + 1], "1")
        self.assertEqual(densify[densify.index("--estimate-roi") + 1], "1.1")
        self.assertEqual(densify[densify.index("--crop-to-roi") + 1], "1")
        self.assertEqual(densify[densify.index("--roi-border") + 1], "10.0")
        self.assertNotIn("-p", commands[2])
        for command in commands:
            self.assertEqual(
                command[command.index("--working-folder") + 1],
                str(scan_dir / "dense"),
            )

    def test_openmvs_unbounded_mode_disables_roi_crop(self) -> None:
        commands = build_openmvs_commands(
            Path("/tmp/scanner-openmvs-unbounded"),
            OpenMVSConfig(scope_mode="unbounded"),
        )
        densify = commands[1]

        self.assertEqual(densify[densify.index("--estimate-roi") + 1], "0")
        self.assertEqual(densify[densify.index("--crop-to-roi") + 1], "0")
        self.assertEqual(densify[densify.index("--roi-border") + 1], "0")

    def test_openmvs_reviewed_region_preserves_unscoped_cloud_and_crops_before_mesh(self) -> None:
        scan_dir = Path("/tmp/scanner-openmvs-reviewed")
        roi = scan_dir / "metadata" / "openmvs_region.roi"
        commands = build_openmvs_commands(scan_dir, OpenMVSConfig(region_path=roi))

        self.assertEqual([command[0] for command in commands], [
            "InterfaceCOLMAP", "DensifyPointCloud", "DensifyPointCloud",
            "ReconstructMesh", "TextureMesh",
        ])
        self.assertIn(str(scan_dir / "dense" / "scene_dense_unscoped.mvs"), commands[1])
        self.assertEqual(commands[1][commands[1].index("--crop-to-roi") + 1], "0")
        self.assertEqual(commands[2][commands[2].index("--crop-roi-file") + 1], str(roi.resolve()))
        self.assertEqual(commands[3][commands[3].index("--integrate-only-roi") + 1], "1")
        self.assertEqual(commands[3][commands[3].index("--crop-to-roi") + 1], "1")

    def test_openmvs_mask_path_and_black_ignore_label_are_forwarded_to_densification(self) -> None:
        mask_path = Path("/tmp/scanner masks")
        commands = build_openmvs_commands(
            Path("/tmp/scanner-openmvs-masks"),
            OpenMVSConfig(mask_path=mask_path),
        )

        densify = commands[1]
        self.assertEqual(densify[densify.index("--mask-path") + 1], str(mask_path.resolve()))
        self.assertEqual(densify[densify.index("--ignore-mask-label") + 1], "0")

    def test_openmvs_texture_mask_usage_is_explicit(self) -> None:
        commands = build_openmvs_commands(
            Path("/tmp/scanner-openmvs-texture-masks"),
            OpenMVSConfig(
                mask_path=Path("/tmp/dense masks"),
                texture_use_masks=True,
            ),
        )

        texture = commands[-1]
        self.assertEqual(
            texture[texture.index("--ignore-mask-label") + 1],
            "0",
        )

    def test_mask_staging_uses_each_tools_expected_filename_convention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image_dir = root / "images"
            mask_dir = root / "masks"
            colmap_dir = root / "colmap_masks"
            image_dir.mkdir()
            mask_dir.mkdir()
            Image.new("RGB", (8, 6)).save(image_dir / "frame.jpg")
            Image.new("L", (8, 6), color=255).save(mask_dir / "frame.mask.png")

            colmap_result = stage_colmap_fusion_masks(
                mask_dir, image_dir, colmap_dir
            )
            texture_result = stage_openmvs_texture_masks(mask_dir, image_dir)

            self.assertTrue((colmap_dir / "frame.jpg.png").is_file())
            self.assertTrue((image_dir / "frame.mask.png").is_file())
            self.assertEqual(colmap_result.mask_count, 1)
            self.assertEqual(texture_result.mask_count, 1)

    def test_openmvs_config_rejects_invalid_scope_values(self) -> None:
        with self.assertRaises(ValueError):
            OpenMVSConfig(number_views_fuse=0)
        with self.assertRaises(ValueError):
            OpenMVSConfig(mask_ignore_label=256)

    def test_openmvs_fused_cloud_rejects_unsupported_scope_and_masks(self) -> None:
        with self.assertRaisesRegex(ValueError, "point-cloud source"):
            OpenMVSConfig(point_cloud_source="invalid")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "scope_mode='unbounded'"):
            OpenMVSConfig(point_cloud_source="colmap_fused")
        with self.assertRaisesRegex(ValueError, "supports masks only when"):
            OpenMVSConfig(
                point_cloud_source="colmap_fused",
                scope_mode="unbounded",
                mask_path=Path("/tmp/masks"),
            )
        with self.assertRaisesRegex(ValueError, "supports masks only when"):
            OpenMVSConfig(
                point_cloud_source="colmap_fused",
                scope_mode="unbounded",
                texture_use_masks=True,
            )

    def test_openmvs_config_reports_effective_scope_settings(self) -> None:
        settings = OpenMVSConfig(scope_mode="unbounded", roi_border=25).report_settings()

        self.assertEqual(settings["estimate_roi"], 0)
        self.assertFalse(settings["crop_to_roi"])
        self.assertEqual(settings["roi_border"], 0)
        self.assertIsNone(settings["mask_path"])
        self.assertIsNone(settings["mask_ignore_label"])

    def test_openmvs_fused_cloud_reports_only_effective_settings(self) -> None:
        settings = OpenMVSConfig(
            point_cloud_source="colmap_fused",
            scope_mode="unbounded",
        ).report_settings()

        self.assertEqual(settings["point_cloud_source"], "colmap_fused")
        self.assertFalse(settings["densification_enabled"])
        self.assertEqual(settings["mesh_input_point_cloud"], "scene.ply")
        self.assertIsNone(settings["resolution_level"])
        self.assertIsNone(settings["number_views_fuse"])
        self.assertEqual(settings["estimate_roi"], 0)
        self.assertFalse(settings["crop_to_roi"])

    def test_openmvs_config_accepts_api_scope_modes(self) -> None:
        self.assertEqual(OpenMVSConfig(scope_mode="auto_roi").scope_mode, "auto_roi")
        self.assertEqual(OpenMVSConfig(scope_mode="unbounded").scope_mode, "unbounded")

        positional = OpenMVSConfig(
            "InterfaceCOLMAP",
            "DensifyPointCloud",
            "ReconstructMesh",
            "RefineMesh",
            "TextureMesh",
            "unbounded",
        )
        self.assertEqual(positional.scope_mode, "unbounded")
        self.assertEqual(positional.point_cloud_source, "openmvs_densify")

        with self.assertRaises(ValueError):
            OpenMVSConfig(scope_mode="invalid")  # type: ignore[arg-type]

    def test_ply_density_budget_reads_header_without_point_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dense.ply"
            path.write_bytes(
                b"ply\nformat binary_little_endian 1.0\nelement vertex 2500001\n"
                b"property float x\nend_header\nnot-a-complete-point-payload"
            )
            result = inspect_ply_point_budget(path)

        self.assertEqual(result.point_count, 2_500_001)
        self.assertTrue(result.warning)

    def test_ply_density_budget_rejects_hard_limit_before_payload_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dense.ply"
            path.write_bytes(b"ply\nformat ascii 1.0\nelement vertex 10000001\nend_header\n")

            with self.assertRaises(PointCloudBudgetError):
                inspect_ply_point_budget(path)

    def test_ply_density_budget_rejects_invalid_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dense.ply"
            path.write_bytes(b"not-ply\n")

            with self.assertRaises(PointCloudBudgetError):
                inspect_ply_point_budget(path)

    def test_ply_density_budget_bounds_a_single_header_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dense.ply"
            path.write_bytes(b"ply\ncomment " + b"x" * (64 * 1024) + b"\nend_header\n")

            with self.assertRaises(PointCloudBudgetError):
                inspect_ply_point_budget(path)

    def test_openmvs_masks_require_complete_dimension_matched_grayscale_pngs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            masks = root / "masks"
            images.mkdir()
            masks.mkdir()
            (images / "frame.png").write_bytes(_png_header(640, 480, color_type=2))
            (masks / "frame.mask.png").write_bytes(_grayscale_png(640, 480))

            result = validate_openmvs_masks(masks, images)

        self.assertEqual(result.image_count, 1)
        self.assertEqual(result.mask_count, 1)

    def test_openmvs_masks_reject_missing_or_mismatched_masks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            masks = root / "masks"
            images.mkdir()
            masks.mkdir()
            (images / "frame.png").write_bytes(_png_header(640, 480, color_type=2))
            with self.assertRaises(MaskValidationError):
                validate_openmvs_masks(masks, images)

            (masks / "frame.mask.png").write_bytes(_png_header(320, 240, color_type=0))
            with self.assertRaises(MaskValidationError):
                validate_openmvs_masks(masks, images)

    def test_openmvs_masks_reject_truncated_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / "images"
            masks = root / "masks"
            images.mkdir()
            masks.mkdir()
            (images / "frame.png").write_bytes(_png_header(640, 480, color_type=2))
            (masks / "frame.mask.png").write_bytes(_png_header(640, 480, color_type=0)[:29])

            with self.assertRaises(MaskValidationError):
                validate_openmvs_masks(masks, images)

    def test_parse_colmap_cameras_reads_simple_radial_and_pinhole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cameras.txt"
            path.write_text(
                "# cameras\n1 SIMPLE_RADIAL 1440 1920 1460.28 720 960 0.01359\n"
                "2 PINHOLE 1426 1901 1460.28 1460.28 713 950.5\n"
            )
            cameras = parse_colmap_cameras(path)

        self.assertEqual(cameras[1].model, "SIMPLE_RADIAL")
        self.assertEqual(cameras[2].width, 1426)

    def test_parse_colmap_cameras_rejects_non_finite_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cameras.txt"
            path.write_text("1 SIMPLE_RADIAL 10 10 nan 5 5 0\n")
            with self.assertRaises(MaskUndistortionError):
                parse_colmap_cameras(path)

    def test_parse_colmap_images_and_associate_original_dense_cameras(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "images.txt"
            path.write_text(
                "# images\n1 1 0 0 0 0 0 0 7 frame_000001.jpg\n\n"
                "2 1 0 0 0 0 0 0 7 frame_000002.jpg\n10 20 -1\n"
            )
            images = parse_colmap_image_cameras(path)
        source = {7: ColmapCamera(7, "SIMPLE_RADIAL", 5, 5, (2, 2, 2, 0))}
        target = {9: ColmapCamera(9, "PINHOLE", 3, 3, (2, 2, 1, 1))}
        associations = associate_mask_cameras(source, images, target, {name: 9 for name in images})

        self.assertEqual(images["frame_000001.jpg"], 7)
        self.assertIsInstance(associations["frame_000002.jpg"], MaskCameraAssociation)
        self.assertEqual(associations["frame_000002.jpg"].target.camera_id, 9)

    def test_associate_mask_cameras_rejects_name_or_camera_mismatch(self) -> None:
        camera = ColmapCamera(1, "SIMPLE_RADIAL", 5, 5, (2, 2, 2, 0))
        with self.assertRaises(MaskUndistortionError):
            associate_mask_cameras({1: camera}, {"a.jpg": 1}, {1: camera}, {"b.jpg": 1})
        with self.assertRaises(MaskUndistortionError):
            associate_mask_cameras({1: camera}, {"a.jpg": 2}, {1: camera}, {"a.jpg": 1})

    def test_parse_colmap_images_rejects_missing_points_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "images.txt"
            path.write_text(
                "1 1 0 0 0 0 0 0 7 first.jpg\n"
                "2 1 0 0 0 0 0 0 7 second.jpg\n\n"
            )
            with self.assertRaises(MaskUndistortionError):
                parse_colmap_image_cameras(path)

    def test_undistort_mask_array_uses_nearest_binary_sampling(self) -> None:
        source = ColmapCamera(1, "SIMPLE_RADIAL", 5, 5, (2.0, 2.0, 2.0, 0.0))
        target = ColmapCamera(1, "PINHOLE", 3, 3, (2.0, 2.0, 1.0, 1.0))
        mask = np.zeros((5, 5), dtype=np.uint8)
        mask[1:4, 1:4] = 200

        output = undistort_mask_array(mask, source, target)

        self.assertEqual(output.dtype, np.uint8)
        self.assertTrue(np.array_equal(output, np.full((3, 3), 255, dtype=np.uint8)))

    def test_undistort_mask_array_rejects_wrong_shape_or_model(self) -> None:
        source = ColmapCamera(1, "OPENCV", 5, 5, (2.0, 2.0, 2.0, 2.0))
        target = ColmapCamera(1, "PINHOLE", 3, 3, (2.0, 2.0, 1.0, 1.0))
        with self.assertRaises(MaskUndistortionError):
            undistort_mask_array(np.zeros((5, 5), dtype=np.uint8), source, target)

    def test_undistort_mask_file_writes_lossless_binary_png_without_overwrite(self) -> None:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed in this test environment")
        source = ColmapCamera(1, "SIMPLE_RADIAL", 5, 5, (2.0, 2.0, 2.0, 0.0))
        target = ColmapCamera(1, "PINHOLE", 3, 3, (2.0, 2.0, 1.0, 1.0))
        with tempfile.TemporaryDirectory() as tmp:
            input_path = Path(tmp) / "capture.png"
            output_path = Path(tmp) / "dense" / "capture.mask.png"
            Image.fromarray(np.full((5, 5), 255, dtype=np.uint8)).save(input_path)

            result = undistort_mask_file(input_path, output_path, source, target)
            with Image.open(result) as written:
                values = np.asarray(written)
            with self.assertRaises(MaskUndistortionError):
                undistort_mask_file(input_path, output_path, source, target)

        self.assertTrue(np.array_equal(values, np.full((3, 3), 255, dtype=np.uint8)))

    def test_convert_capture_mask_set_stages_validates_and_publishes(self) -> None:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed in this test environment")
        with tempfile.TemporaryDirectory() as tmp:
            scan = Path(tmp).resolve() / "scan"
            (scan / "sparse" / "0").mkdir(parents=True)
            (scan / "dense" / "sparse").mkdir(parents=True)
            (scan / "dense" / "images").mkdir()
            (scan / "masks" / "capture").mkdir(parents=True)
            Image.fromarray(np.full((5, 5), 255, dtype=np.uint8)).save(
                scan / "masks" / "capture" / "frame.jpg.png"
            )
            (scan / "dense" / "images" / "frame.jpg").write_bytes(_png_header(3, 3, color_type=2))

            def export_model(source: Path, output: Path) -> None:
                if source == scan / "sparse" / "0":
                    camera = "1 SIMPLE_RADIAL 5 5 2 2 2 0\n"
                else:
                    camera = "1 PINHOLE 3 3 2 2 1 1\n"
                (output / "cameras.txt").write_text(camera)
                (output / "images.txt").write_text("1 1 0 0 0 0 0 0 1 frame.jpg\n\n")

            result = convert_capture_mask_set(scan, model_exporter=export_model)
            with Image.open(scan / "dense" / "masks" / "frame.mask.png") as image:
                output = np.asarray(image)

        self.assertEqual(result.mask_count, 1)
        self.assertTrue(np.array_equal(output, np.full((3, 3), 255, dtype=np.uint8)))

    def test_convert_capture_mask_set_builds_one_pixel_map_per_camera_pair(self) -> None:
        from PIL import Image

        names = [f"frame_{index}.jpg" for index in range(6)]
        cameras = {1: ("5 5 2 2 2 0.1", "3 3 2 2 1 1"), 2: ("6 4 2 3 2 0", "8 7 2 2 4 3")}
        with tempfile.TemporaryDirectory() as tmp:
            scan = Path(tmp).resolve() / "scan"
            for folder in ("sparse/0", "dense/sparse", "dense/images", "masks/capture"):
                (scan / folder).mkdir(parents=True)
            generator = np.random.default_rng(1)
            masks = {}
            for index, name in enumerate(names):
                shape = (5, 5) if index % 2 == 0 else (4, 6)
                masks[name] = generator.integers(0, 256, shape, dtype=np.uint8)
                Image.fromarray(masks[name]).save(scan / "masks/capture" / f"{name}.png")
                size = (3, 3) if index % 2 == 0 else (8, 7)
                (scan / "dense/images" / name).write_bytes(_png_header(*size, color_type=2))

            def export_model(source: Path, output: Path) -> None:
                side = 0 if source == scan / "sparse" / "0" else 1
                model = ("SIMPLE_RADIAL", "PINHOLE")[side]
                (output / "cameras.txt").write_text(
                    "".join(f"{key} {model} {value[side]}\n" for key, value in cameras.items())
                )
                (output / "images.txt").write_text("".join(
                    f"{index + 1} 1 0 0 0 0 0 0 {index % 2 + 1} {name}\n\n" for index, name in enumerate(names)
                ))

            with patch.object(
                mask_undistorter, "build_pixel_map", wraps=mask_undistorter.build_pixel_map
            ) as build:
                convert_capture_mask_set(scan, model_exporter=export_model)
            self.assertEqual(build.call_count, 2)

            for index, name in enumerate(names):
                source, target = (
                    ColmapCamera(index % 2 + 1, model, int(width), int(height), tuple(map(float, params)))
                    for model, (width, height, *params) in zip(
                        ("SIMPLE_RADIAL", "PINHOLE"), (value.split() for value in cameras[index % 2 + 1])
                    )
                )
                # Straight per-pixel projection, independent of the shared map.
                focal, cx, cy, radial = source.params
                fx, fy, tx, ty = target.params
                expected = np.zeros((target.height, target.width), dtype=np.uint8)
                for row, column in np.ndindex(expected.shape):
                    x, y = (column - tx) / fx, (row - ty) / fy
                    distortion = 1 + radial * (x * x + y * y)
                    source_x = int(np.floor(focal * x * distortion + cx + 0.5))
                    source_y = int(np.floor(focal * y * distortion + cy + 0.5))
                    if 0 <= source_x < source.width and 0 <= source_y < source.height:
                        expected[row, column] = 255 if masks[name][source_y, source_x] > 127 else 0
                with Image.open(scan / "dense/masks" / f"frame_{index}.mask.png") as image:
                    self.assertTrue(np.array_equal(np.asarray(image), expected), name)

            shutil.rmtree(scan / "dense/masks")
            for index in (2, 4):
                (scan / "masks/capture" / f"{names[index]}.png").write_bytes(b"broken")
            with self.assertRaisesRegex(MaskUndistortionError, "frame_2.jpg"):
                convert_capture_mask_set(scan, model_exporter=export_model)
            self.assertFalse((scan / "dense/masks").exists())
            self.assertEqual(list((scan / "dense").glob(".masks.stage.*")), [])

    def test_map_photos_reports_earliest_failure_and_cancels_the_rest(self) -> None:
        started: list[int] = []

        def work(index: int) -> int:
            started.append(index)
            if index == 1:
                time.sleep(0.05)
            if index in (1, 2):
                raise ValueError(f"photo {index}")
            time.sleep(0.01)
            return index

        with patch("app.mask_processor.photo_worker_count", return_value=3):
            self.assertEqual(map_photos(lambda index: index * 2, range(20)), list(range(0, 40, 2)))
            with self.assertRaisesRegex(ValueError, "photo 1"):
                map_photos(work, range(2000))
        self.assertLess(len(started), 1000)

    def test_safe_extract_zip_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "bad.zip"
            with zipfile.ZipFile(archive, "w") as zip_file:
                zip_file.writestr("../escape.txt", "bad")

            with self.assertRaises(UnsafeArchiveError):
                safe_extract_zip(archive, tmp_path / "out")

    def test_store_upload_atomically_uses_bounded_reads_and_replaces_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destination = tmp_path / "scan.zip"
            source = RecordingAsyncReader(b"0123456789")

            byte_count = asyncio.run(
                store_upload_atomically(source, destination, chunk_size=3)
            )

            self.assertEqual(byte_count, 10)
            self.assertEqual(destination.read_bytes(), b"0123456789")
            self.assertEqual(source.read_sizes, [3, 3, 3, 3, 3])
            self.assertEqual(list(tmp_path.glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_removes_partial_file_on_read_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destination = tmp_path / "scan.zip"
            source = RecordingAsyncReader(b"replacement", fail_on_call=2)

            with self.assertRaisesRegex(OSError, "simulated upload read failure"):
                asyncio.run(store_upload_atomically(source, destination, chunk_size=4))

            self.assertFalse(destination.exists())
            self.assertEqual(list(tmp_path.glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_cleans_up_after_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destination = tmp_path / "scan.zip"
            source = RecordingAsyncReader(
                b"interrupted upload",
                fail_on_call=2,
                failure=asyncio.CancelledError(),
            )

            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(store_upload_atomically(source, destination, chunk_size=4))

            self.assertFalse(destination.exists())
            self.assertEqual(list(tmp_path.glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_rejects_existing_destination_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            external = tmp_path / "external.zip"
            external.write_bytes(b"external sentinel")
            destination = tmp_path / "scan.zip"
            destination.symlink_to(external)
            source = RecordingAsyncReader(b"new upload")

            with self.assertRaises(FileExistsError):
                asyncio.run(store_upload_atomically(source, destination, chunk_size=4))

            self.assertTrue(destination.is_symlink())
            self.assertEqual(external.read_bytes(), b"external sentinel")

    def test_store_upload_atomically_does_not_clobber_late_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "scan.zip"

            async def exercise() -> None:
                started = asyncio.Event()
                release = asyncio.Event()
                source = PausingAsyncReader(
                    b"upload",
                    started=started,
                    release=release,
                )
                task = asyncio.create_task(store_upload_atomically(source, destination))
                await started.wait()
                destination.write_bytes(b"late sentinel")
                release.set()
                with self.assertRaises(FileExistsError):
                    await task

            asyncio.run(exercise())

            self.assertEqual(destination.read_bytes(), b"late sentinel")
            self.assertEqual(list(Path(tmp).glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_allows_only_one_concurrent_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "scan.zip"

            async def exercise() -> list[object]:
                release = asyncio.Event()
                first_started = asyncio.Event()
                second_started = asyncio.Event()
                first = PausingAsyncReader(
                    b"first",
                    started=first_started,
                    release=release,
                )
                second = PausingAsyncReader(
                    b"second",
                    started=second_started,
                    release=release,
                )
                tasks = [
                    asyncio.create_task(store_upload_atomically(first, destination)),
                    asyncio.create_task(store_upload_atomically(second, destination)),
                ]
                await first_started.wait()
                await second_started.wait()
                release.set()
                return await asyncio.gather(*tasks, return_exceptions=True)

            results = asyncio.run(exercise())

            successes = [result for result in results if isinstance(result, int)]
            collisions = [result for result in results if isinstance(result, FileExistsError)]
            published = destination.read_bytes()
            self.assertEqual(successes, [len(published)])
            self.assertEqual(len(collisions), 1)
            self.assertIn(published, {b"first", b"second"})
            self.assertEqual(list(Path(tmp).glob(".scan.zip.*.part")), [])

    def test_store_upload_cancellation_does_not_delete_foreign_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destination = tmp_path / "scan.zip"
            source = RecordingAsyncReader(b"upload")
            directory_sync_started = threading.Event()
            release_directory_sync = threading.Event()
            sync_calls = 0

            def block_first_directory_sync(_: Path) -> None:
                nonlocal sync_calls
                sync_calls += 1
                if sync_calls == 1:
                    directory_sync_started.set()
                    release_directory_sync.wait(timeout=2)

            async def exercise() -> None:
                with patch(
                    "app.storage._sync_directory",
                    side_effect=block_first_directory_sync,
                ):
                    task = asyncio.create_task(store_upload_atomically(source, destination))
                    while not directory_sync_started.is_set():
                        await asyncio.sleep(0.001)
                    replacement = tmp_path / "foreign.zip"
                    replacement.write_bytes(b"foreign replacement")
                    os.replace(replacement, destination)
                    task.cancel()
                    release_directory_sync.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

            asyncio.run(exercise())

            self.assertEqual(destination.read_bytes(), b"foreign replacement")
            self.assertEqual(list(tmp_path.glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_keeps_event_loop_responsive_during_slow_fsync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "scan.zip"
            source = RecordingAsyncReader(b"upload")
            fsync_started = threading.Event()
            original_fsync = os.fsync

            def slow_fsync(descriptor: int) -> None:
                fsync_started.set()
                time.sleep(0.25)
                original_fsync(descriptor)

            async def exercise() -> float:
                with patch("app.storage.os.fsync", side_effect=slow_fsync):
                    task = asyncio.create_task(store_upload_atomically(source, destination))
                    while not fsync_started.is_set():
                        await asyncio.sleep(0.001)
                    started_at = time.perf_counter()
                    await asyncio.sleep(0.02)
                    responsiveness = time.perf_counter() - started_at
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    return responsiveness

            responsiveness = asyncio.run(exercise())

            self.assertLess(responsiveness, 0.1)
            self.assertFalse(destination.exists())
            self.assertEqual(list(Path(tmp).glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_orders_sync_link_publication_and_temp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "scan.zip"
            source = RecordingAsyncReader(b"upload")
            events: list[str] = []
            original_link = os.link

            def sync_and_close(file) -> None:
                events.append("file_sync")
                file.flush()
                file.close()

            def link(source_path: Path, destination_path: Path) -> None:
                events.append("link")
                original_link(source_path, destination_path)

            def sync_directory(_: Path) -> None:
                events.append("directory_sync")

            def remove_temporary(temporary_path: Path) -> None:
                events.append("remove_temporary")
                temporary_path.unlink()
                sync_directory(temporary_path.parent)

            with (
                patch("app.storage._sync_and_close", side_effect=sync_and_close),
                patch("app.storage.os.link", side_effect=link),
                patch("app.storage._sync_directory", side_effect=sync_directory),
                patch("app.storage._remove_temporary_name", side_effect=remove_temporary),
            ):
                asyncio.run(store_upload_atomically(source, destination))

            self.assertEqual(
                events,
                [
                    "file_sync",
                    "link",
                    "directory_sync",
                    "remove_temporary",
                    "directory_sync",
                ],
            )
            self.assertEqual(destination.read_bytes(), b"upload")

    def test_store_upload_atomically_rolls_back_cancellation_during_directory_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destination = tmp_path / "scan.zip"
            source = RecordingAsyncReader(b"upload")
            directory_sync_started = threading.Event()
            sync_calls = 0

            def slow_first_directory_sync(_: Path) -> None:
                nonlocal sync_calls
                sync_calls += 1
                if sync_calls == 1:
                    directory_sync_started.set()
                    time.sleep(0.2)

            async def exercise() -> None:
                with patch(
                    "app.storage._sync_directory",
                    side_effect=slow_first_directory_sync,
                ):
                    task = asyncio.create_task(store_upload_atomically(source, destination))
                    while not directory_sync_started.is_set():
                        await asyncio.sleep(0.001)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

            asyncio.run(exercise())

            self.assertGreaterEqual(sync_calls, 2)
            self.assertFalse(destination.exists())
            self.assertEqual(list(tmp_path.glob(".scan.zip.*.part")), [])

    def test_store_upload_atomically_removes_published_file_after_directory_sync_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            destination = tmp_path / "scan.zip"
            source = RecordingAsyncReader(b"upload")

            with (
                patch("app.storage._sync_directory", side_effect=OSError("directory sync failed")),
                self.assertRaisesRegex(OSError, "directory sync failed"),
            ):
                asyncio.run(store_upload_atomically(source, destination))

            self.assertFalse(destination.exists())
            self.assertEqual(list(tmp_path.glob(".scan.zip.*.part")), [])

    def test_store_job_upload_preserves_primary_errors_when_job_failure_recording_fails(self) -> None:
        scenarios = (
            (
                OSError("upload read failure"),
                OSError,
                "upload read failure",
            ),
            (
                asyncio.CancelledError(),
                asyncio.CancelledError,
                None,
            ),
        )
        for primary_error, expected_type, message in scenarios:
            with self.subTest(error=expected_type.__name__), tempfile.TemporaryDirectory() as tmp:
                source = RecordingAsyncReader(
                    b"upload",
                    fail_on_call=1,
                    failure=primary_error,
                )
                jobs = RecordingUploadJobStore(failure=OSError("job write failure"))

                with self.assertRaises(expected_type) as raised:
                    asyncio.run(
                        store_job_upload(
                            source,
                            Path(tmp) / "scan.zip",
                            scan_id="scan-1",
                            jobs=jobs,
                        )
                    )

                if message is not None:
                    self.assertIn(message, str(raised.exception))
                self.assertEqual(len(jobs.updates), 1)

    def test_store_upload_atomically_rejects_invalid_chunk_size(self) -> None:
        for chunk_size in (0, -1, True):
            with self.subTest(chunk_size=chunk_size), tempfile.TemporaryDirectory() as tmp:
                destination = Path(tmp) / "scan.zip"
                source = RecordingAsyncReader(b"upload")

                with self.assertRaisesRegex(ValueError, "positive integer"):
                    asyncio.run(
                        store_upload_atomically(
                            source,
                            destination,
                            chunk_size=chunk_size,
                        )
                    )

                self.assertFalse(destination.exists())

    def test_job_store_lists_recent_jobs_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            timestamps = iter(
                [
                    datetime(2026, 7, 9, 12, 0, tzinfo=timezone.utc),
                    datetime(2026, 7, 9, 12, 1, tzinfo=timezone.utc),
                    datetime(2026, 7, 9, 12, 2, tzinfo=timezone.utc),
                    datetime(2026, 7, 9, 12, 3, tzinfo=timezone.utc),
                ]
            )
            store = JobStore(Path(tmp), clock=lambda: next(timestamps))
            store.create("old")
            store.create("new")
            store.update("old", status="processing", stage="validating", message="older")
            store.update("new", status="processing", stage="validating", message="newer")

            jobs = store.list()

        self.assertEqual([job.scan_id for job in jobs], ["new", "old"])

    def test_job_store_list_respects_limit_and_skips_invalid_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("valid")
            valid_path = Path(tmp) / "valid.json"
            broken_path = Path(tmp) / "broken.json"
            broken_path.write_text("{")
            os.utime(valid_path, (1000, 1000))
            os.utime(broken_path, (2000, 2000))

            jobs = store.list(limit=1)

        self.assertEqual([job.scan_id for job in jobs], ["valid"])

    def test_job_store_list_parses_only_changed_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            for name in ("one", "two", "three"):
                store.create(name)

            with patch("app.jobs._SETTLED_AFTER_NS", -1), patch(
                "app.jobs._parse_record", wraps=job_store_module._parse_record
            ) as parse:
                store.list()
                self.assertEqual(parse.call_count, 3)
                store.list()
                self.assertEqual(parse.call_count, 3)
                store.update("two", status="processing", stage="validating")
                parse.reset_mock()
                listed = {job.scan_id: job.status for job in store.list()}

        self.assertEqual([call.args[0].stem for call in parse.call_args_list], ["two"])
        self.assertEqual(listed, {"one": "received", "two": "processing", "three": "received"})

    def test_job_store_list_sees_changes_made_outside_the_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("app.jobs._SETTLED_AFTER_NS", -1):
            store = JobStore(Path(tmp))
            path = Path(tmp) / "scan-1.json"
            store.create("scan-1")
            store.update("scan-1", status="failed", message="first")
            self.assertEqual(store.list()[0].message, "first")
            good = path.read_text()
            before = path.stat()

            # Same inode, size and restored mtime: only ctime tells them apart.
            time.sleep(0.02)
            path.write_text(good.replace("first", "again"))
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(store.list()[0].message, "again")

            replacement = Path(tmp) / "replacement.tmp"
            replacement.write_text(good.replace("first", "third"))
            os.replace(replacement, path)
            self.assertEqual(store.list()[0].message, "third")

            path.write_text(good[: len(good) // 2])
            self.assertEqual(store.list(), [])
            path.write_text(good)
            self.assertEqual(store.list()[0].message, "first")

            path.unlink()
            self.assertEqual(store.list(), [])

    def test_job_store_list_rereads_records_changed_moments_ago(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")
            store.list()
            self.assertEqual(store._listed, {})

    def test_job_store_list_returns_records_callers_may_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("app.jobs._SETTLED_AFTER_NS", -1):
            store = JobStore(Path(tmp))
            store.create("scan-1")
            store.update("scan-1", status="failed", outputs={"mesh": "a.obj"})
            for _ in range(2):
                job = store.list()[0]
                self.assertEqual((job.status, job.outputs), ("failed", {"mesh": "a.obj"}))
                job.status = "complete"
                job.outputs["mesh"] = "changed"

    def test_job_store_reads_and_updates_do_not_wait_for_a_listing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")
            with ThreadPoolExecutor(max_workers=1) as executor, store._list_lock:
                executor.submit(store.read, "scan-1").result(timeout=5)
                executor.submit(store.update, "scan-1", status="failed").result(timeout=5)

    def test_job_store_records_lifecycle_timestamps_and_stages(self) -> None:
        start = datetime(2026, 7, 9, 12, 0, tzinfo=timezone.utc)
        timestamps = iter(
            [
                start,
                start + timedelta(seconds=2),
                start + timedelta(seconds=4),
                start + timedelta(seconds=6),
                start + timedelta(seconds=8),
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp), clock=lambda: next(timestamps))
            received = store.create("scan-1")
            processing = store.update(
                "scan-1",
                status="processing",
                stage="validating",
                message="Validating scan package.",
            )
            store.update("scan-1", status="processing", stage="reconstructing")
            store.update("scan-1", status="processing", stage="exporting")
            finished = store.update(
                "scan-1",
                status="complete",
                message="Reconstruction completed.",
            )

        self.assertEqual(received.stage, "received")
        self.assertEqual(received.created_at, "2026-07-09T12:00:00+00:00")
        self.assertEqual(received.updated_at, received.created_at)
        self.assertIsNone(received.started_at)
        self.assertIsNone(received.finished_at)
        self.assertEqual(processing.stage, "validating")
        self.assertEqual(processing.started_at, "2026-07-09T12:00:02+00:00")
        self.assertEqual(finished.stage, "finished")
        self.assertEqual(finished.started_at, processing.started_at)
        self.assertEqual(finished.finished_at, "2026-07-09T12:00:08+00:00")

    def test_job_store_rejects_restart_after_terminal_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")
            store.update("scan-1", status="processing", stage="validating")
            store.update("scan-1", status="validated")

            with self.assertRaises(JobTransitionError):
                store.update("scan-1", status="processing", stage="validating")

    def test_job_store_rejects_backward_stage_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")

            with self.assertRaises(JobTransitionError):
                store.update("scan-1", status="processing", stage="reconstructing")

            store.update("scan-1", status="processing", stage="validating")
            store.update("scan-1", status="processing", stage="reconstructing")
            store.update("scan-1", status="processing", stage="exporting")

            with self.assertRaises(JobTransitionError):
                store.update("scan-1", status="processing", stage="queued")

    def test_job_store_requires_terminal_status_to_follow_matching_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")
            store.update("scan-1", status="processing", stage="validating")

            with self.assertRaises(JobTransitionError):
                store.update("scan-1", status="complete")

    def test_job_store_terminal_updates_are_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("validated")
            store.update("validated", status="processing", stage="validating")
            store.update("validated", status="validated")

            store.create("complete")
            store.update("complete", status="processing", stage="validating")
            store.update("complete", status="processing", stage="reconstructing")
            store.update("complete", status="processing", stage="exporting")
            store.update("complete", status="complete")

            store.create("failed")
            store.update("failed", status="failed")

            validated = store.update("validated", status="validated", message="still valid")
            complete = store.update("complete", status="complete", message="still complete")
            failed = store.update("failed", status="failed", message="still failed")

        self.assertEqual(validated.stage, "finished")
        self.assertEqual(complete.stage, "finished")
        self.assertEqual(failed.stage, "finished")

    def test_job_store_failed_write_preserves_last_valid_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            original = store.create("scan-1")

            with patch("app.jobs.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    store.update(
                        "scan-1",
                        status="processing",
                        stage="validating",
                        message="working",
                    )

            persisted = store.read("scan-1")
            temporary_files = list(Path(tmp).glob("*.tmp"))

        self.assertEqual(persisted.status, original.status)
        self.assertEqual(persisted.updated_at, original.updated_at)
        self.assertEqual(temporary_files, [])

    def test_job_store_requires_stage_when_processing_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")

            with self.assertRaises(ValueError):
                store.update("scan-1", status="processing")

    def test_job_store_serializes_concurrent_terminal_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            store.create("scan-1")
            store.update("scan-1", status="processing", stage="validating")
            store.update("scan-1", status="processing", stage="reconstructing")
            store.update("scan-1", status="processing", stage="exporting")

            stale_write_started = threading.Event()
            release_stale_write = threading.Event()
            terminal_started = threading.Event()
            terminal_finished = threading.Event()
            errors: list[Exception] = []
            original_write = store._write

            def blocking_write(record) -> None:
                if threading.current_thread().name == "stale-update":
                    stale_write_started.set()
                    if not release_stale_write.wait(timeout=2):
                        raise TimeoutError("Timed out waiting to release stale update")
                original_write(record)

            store._write = blocking_write

            def update_processing() -> None:
                try:
                    store.update("scan-1", status="processing", stage="exporting")
                except Exception as error:
                    errors.append(error)

            def update_terminal() -> None:
                terminal_started.set()
                try:
                    store.update("scan-1", status="complete")
                except Exception as error:
                    errors.append(error)
                finally:
                    terminal_finished.set()

            stale_thread = threading.Thread(target=update_processing, name="stale-update")
            terminal_thread = threading.Thread(target=update_terminal, name="terminal-update")
            stale_thread.start()
            self.assertTrue(stale_write_started.wait(timeout=2))
            terminal_thread.start()
            self.assertTrue(terminal_started.wait(timeout=2))
            self.assertFalse(terminal_finished.wait(timeout=0.2))
            release_stale_write.set()
            stale_thread.join(timeout=2)
            terminal_thread.join(timeout=2)

            final_record = store.read("scan-1")

        self.assertEqual(errors, [])
        self.assertEqual(final_record.status, "complete")
        self.assertEqual(final_record.stage, "finished")

    def test_job_recovery_preserves_partial_and_recovers_completed_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_dir = root / "jobs"
            processing_dir = root / "processing"
            completed_dir = root / "completed"
            failed_dir = root / "failed"
            for directory in [jobs_dir, processing_dir, completed_dir, failed_dir]:
                directory.mkdir(parents=True)

            store = JobStore(jobs_dir)
            store.create("partial")
            store.update("partial", status="processing", stage="validating")
            partial_path = processing_dir / "partial"
            partial_path.mkdir()
            (partial_path / "partial-output.txt").write_text("keep me")
            existing_failed_path = failed_dir / "partial"
            existing_failed_path.mkdir()
            (existing_failed_path / "earlier-failure.txt").write_text("keep this too")

            store.create("validated")
            store.update("validated", status="processing", stage="validating")
            self._write_scan(completed_dir / "validated")

            store.create("complete")
            store.update("complete", status="processing", stage="validating")
            store.update("complete", status="processing", stage="reconstructing")
            store.update(
                "complete",
                status="processing",
                stage="exporting",
                outputs={
                    "colmap_output": str(
                        processing_dir
                        / "complete"
                        / "scan_test"
                        / "dense"
                        / "fused.ply"
                    ),
                    "textured_mesh": str(
                        processing_dir
                        / "complete"
                        / "scan_test"
                        / "dense"
                        / "scene_textured.obj"
                    ),
                },
            )
            complete_scan = self._write_scan(completed_dir / "complete")
            complete_dense = complete_scan / "dense"
            complete_dense.mkdir()
            (complete_dense / "fused.ply").write_bytes(b"dense cloud")
            (complete_dense / "scene_textured.obj").write_bytes(b"textured mesh")
            (complete_scan / "metadata" / "scan_report.json").write_text("{}")

            for scan_id in ["missing-output", "directory-output"]:
                store.create(scan_id)
                store.update(scan_id, status="processing", stage="validating")
                store.update(scan_id, status="processing", stage="reconstructing")
                store.update(
                    scan_id,
                    status="processing",
                    stage="exporting",
                    outputs={
                        "colmap_output": str(
                            processing_dir
                            / scan_id
                            / "scan_test"
                            / "dense"
                            / "fused.ply"
                        )
                    },
                )
                incomplete_scan = self._write_scan(completed_dir / scan_id)
                (incomplete_scan / "metadata" / "scan_report.json").write_text("{}")
                if scan_id == "directory-output":
                    (incomplete_scan / "dense" / "fused.ply").mkdir(parents=True)

            reconciled = reconcile_interrupted_jobs(
                store,
                processing_dir=processing_dir,
                completed_dir=completed_dir,
                failed_dir=failed_dir,
            )

            partial = store.read("partial")
            validated = store.read("validated")
            complete = store.read("complete")
            missing_output = store.read("missing-output")
            directory_output = store.read("directory-output")

            self.assertEqual(
                {record.scan_id for record in reconciled},
                {
                    "partial",
                    "validated",
                    "complete",
                    "missing-output",
                    "directory-output",
                },
            )
            self.assertEqual(partial.status, "failed")
            self.assertTrue((existing_failed_path / "earlier-failure.txt").is_file())
            moved_partial_path = failed_dir / "partial-interrupted-1"
            self.assertTrue((moved_partial_path / "partial-output.txt").is_file())
            self.assertEqual(partial.outputs["package_dir"], str(moved_partial_path))
            self.assertEqual(validated.status, "validated")
            self.assertEqual(
                validated.outputs["package_dir"],
                str(completed_dir / "validated"),
            )
            self.assertEqual(complete.status, "complete")
            self.assertEqual(complete.image_count, 1)
            self.assertEqual(
                complete.outputs["package_dir"],
                str(completed_dir / "complete"),
            )
            self.assertEqual(
                complete.outputs["colmap_output"],
                str((complete_scan / "dense" / "fused.ply").resolve()),
            )
            self.assertEqual(
                complete.outputs["textured_mesh"],
                str((complete_scan / "dense" / "scene_textured.obj").resolve()),
            )
            self.assertEqual(
                complete.outputs["scan_report"],
                str((complete_scan / "metadata" / "scan_report.json").resolve()),
            )
            for recovered in [missing_output, directory_output]:
                self.assertEqual(recovered.status, "failed")
                self.assertIn("no safe dense or sparse reconstruction result", recovered.message)
                self.assertNotIn("colmap_output", recovered.outputs)
                self.assertTrue(Path(recovered.outputs["package_dir"]).is_dir())

    def test_job_recovery_retries_collision_after_terminal_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_dir = root / "jobs"
            processing_dir = root / "processing"
            completed_dir = root / "completed"
            failed_dir = root / "failed"
            for directory in [jobs_dir, processing_dir, completed_dir, failed_dir]:
                directory.mkdir(parents=True)

            store = JobStore(jobs_dir)
            store.create("scan-1")
            store.update("scan-1", status="processing", stage="validating")
            processing_path = processing_dir / "scan-1"
            processing_path.mkdir()
            (processing_path / "current-partial.txt").write_text("current")
            earlier_failed_path = failed_dir / "scan-1"
            earlier_failed_path.mkdir()
            (earlier_failed_path / "earlier-partial.txt").write_text("earlier")

            original_update = store.update
            terminal_write_failed = False

            def fail_first_terminal_update(scan_id: str, **values):
                nonlocal terminal_write_failed
                if values["status"] == "failed" and not terminal_write_failed:
                    terminal_write_failed = True
                    raise KeyboardInterrupt  # The backend is stopped right here.
                return original_update(scan_id, **values)

            store.update = fail_first_terminal_update
            with self.assertRaises(KeyboardInterrupt):
                reconcile_interrupted_jobs(
                    store,
                    processing_dir=processing_dir,
                    completed_dir=completed_dir,
                    failed_dir=failed_dir,
                )

            interrupted = store.read("scan-1")
            interrupted_path = failed_dir / "scan-1-interrupted-1"
            self.assertEqual(interrupted.status, "processing")
            self.assertEqual(
                interrupted.outputs["interrupted_workspace"],
                str(interrupted_path),
            )
            self.assertTrue((interrupted_path / "current-partial.txt").is_file())
            self.assertTrue((earlier_failed_path / "earlier-partial.txt").is_file())

            store.update = original_update
            reconcile_interrupted_jobs(
                store,
                processing_dir=processing_dir,
                completed_dir=completed_dir,
                failed_dir=failed_dir,
            )
            recovered = store.read("scan-1")

            self.assertEqual(recovered.status, "failed")
            self.assertEqual(recovered.outputs["package_dir"], str(interrupted_path))
            self.assertNotIn("interrupted_workspace", recovered.outputs)
            self.assertTrue((interrupted_path / "current-partial.txt").is_file())

    def test_job_store_rejects_unsafe_scan_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))

            with self.assertRaises(ValueError):
                store.create("../outside")

    def test_job_store_reads_legacy_record_without_lifecycle_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp)
            (jobs_dir / "legacy.json").write_text(
                json.dumps({"scan_id": "legacy", "status": "validated"})
            )
            store = JobStore(jobs_dir)

            record = store.read("legacy")

        self.assertEqual(record.status, "validated")
        self.assertIsNone(record.stage)
        self.assertIsNone(record.created_at)
        self.assertIsNone(record.finished_at)

    def test_get_scan_status_rejects_malformed_scan_id(self) -> None:
        if importlib.util.find_spec("fastapi") is None:
            self.skipTest("FastAPI is not installed in the lightweight test environment")

        from app import main as backend_main
        from fastapi import HTTPException

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(backend_main, "jobs", JobStore(Path(tmp))):
                with self.assertRaises(HTTPException) as raised:
                    backend_main.get_scan_status("bad!")

        self.assertEqual(raised.exception.status_code, 400)

    def test_validate_scan_package_accepts_object_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "metadata" / "session.json").write_text(
                json.dumps(
                    {
                        "scan_id": "scan_test",
                        "scan_mode": "object_scan",
                        "object_center_world": [1.0, 2.0, 3.0],
                        "object_radius_meters": 1.5,
                    }
                )
            )

            report = validate_scan_package(scan_dir)

        self.assertEqual(report.scan_mode, "object_scan")
        self.assertEqual(report.object_center_world, [1.0, 2.0, 3.0])
        self.assertEqual(report.object_radius_meters, 1.5)

    def test_write_scan_report_summarizes_capture_quality(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            report = validate_scan_package(scan_dir)

            report_path = write_scan_report(scan_dir, report)
            payload = json.loads(report_path.read_text())

        self.assertEqual(payload["capture"]["image_count"], 1)
        self.assertEqual(payload["capture"]["video_count"], 0)
        self.assertEqual(payload["capture"]["blur"]["mean"], 0.42)
        self.assertEqual(payload["capture"]["movement_delta_meters"]["max"], 0.12)
        self.assertIn("low_frame_count", payload["warnings"])

    def test_write_scan_report_preserves_scene_coverage_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session["scene_coverage"] = {
                "schema_version": "1.0",
                "accepted_pose_count": 18,
                "unique_position_cell_count": 4,
                "heading_bin_count": 3,
                "elevation_bin_count": 1,
                "path_length_meters": 1.4,
                "disconnected_jump_count": 1,
                "surface_hit_count": 12,
                "unique_surface_cell_count": 3,
                "multi_angle_surface_cell_count": 0,
                "minimum_surface_distance_meters": 0.8,
                "maximum_surface_distance_meters": 5.2,
                "surface_score": 0.32,
                "score": 0.48,
            }
            session_path.write_text(json.dumps(session))
            report = validate_scan_package(scan_dir)

            report_path = write_scan_report(scan_dir, report)
            payload = json.loads(report_path.read_text())

        self.assertEqual(payload["capture"]["scene_coverage"]["score"], 0.48)
        self.assertIn("low_scene_coverage", payload["warnings"])
        self.assertIn("disconnected_scene_passes", payload["warnings"])
        self.assertIn("weak_surface_view_coverage", payload["warnings"])
        self.assertIn("inconsistent_scene_distance", payload["warnings"])

    def test_write_scan_report_preserves_high_resolution_capture_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["image_source"] = "arkit_high_resolution"
            for frame_id in range(2, 5):
                image_name = f"frame_{frame_id:06d}.jpg"
                (scan_dir / "images" / image_name).write_bytes(b"not a real jpeg")
                fallback = dict(frames[0])
                fallback.update(
                    {
                        "id": frame_id,
                        "image": f"images/{image_name}",
                        "timestamp": float(frame_id - 1),
                        "image_source": "arkit_video_frame_fallback",
                        "high_resolution_capture_failure": "high_resolution_capture_timeout",
                    }
                )
                frames.append(fallback)
            frame_path.write_text(json.dumps(frames))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update(
                {
                    "high_resolution_frame_capture_enabled": True,
                    "configured_video_resolution": [1920, 1440],
                    "high_resolution_image_count": 1,
                    "fallback_image_count": 3,
                }
            )
            session_path.write_text(json.dumps(session))

            validation = validate_scan_package(scan_dir)
            report_path = write_scan_report(scan_dir, validation)
            payload = json.loads(report_path.read_text())

        self.assertEqual(payload["capture"]["high_resolution_image_count"], 1)
        self.assertEqual(payload["capture"]["fallback_image_count"], 3)
        self.assertEqual(payload["capture"]["configured_video_resolution"], [1920, 1440])
        self.assertIn("many_high_resolution_capture_fallbacks", payload["warnings"])

    def test_inspect_scan_cli_prints_integrity_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "inspect_scan.py"), str(scan_dir)],
                check=True,
                capture_output=True,
                text=True,
            )

        self.assertIn("images=1", result.stdout)
        self.assertIn("video_metadata_entries=0", result.stdout)
        self.assertIn("image_sources=legacy:1", result.stdout)
        self.assertIn("integrity_warnings=none", result.stdout)

    def test_inspect_scan_cli_verifies_high_resolution_image_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            Image.new("RGB", (8, 6), (12, 34, 56)).save(
                scan_dir / "images" / "frame_000001.jpg"
            )
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0].update(
                {
                    "image_source": "arkit_high_resolution",
                    "resolution": [8, 6],
                }
            )
            frame_path.write_text(json.dumps(frames))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update(
                {
                    "high_resolution_frame_capture_enabled": True,
                    "configured_video_resolution": [4, 3],
                    "high_resolution_image_count": 1,
                    "fallback_image_count": 0,
                }
            )
            session_path.write_text(json.dumps(session))

            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "inspect_scan.py"),
                    str(scan_dir),
                    "--verify-images",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

        self.assertIn("image_sources=arkit_high_resolution:1", result.stdout)
        self.assertIn(
            "metadata_resolutions_by_source=arkit_high_resolution@8x6:1",
            result.stdout,
        )
        self.assertIn(
            "decoded_resolutions_by_source=arkit_high_resolution@8x6:1",
            result.stdout,
        )
        self.assertIn("image_decode_and_dimension_check=passed", result.stdout)

    def test_inspect_scan_cli_rejects_image_dimension_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            Image.new("RGB", (8, 6), (12, 34, 56)).save(
                scan_dir / "images" / "frame_000001.jpg"
            )
            frame_path = scan_dir / "metadata" / "frames.json"
            frames = json.loads(frame_path.read_text())
            frames[0]["resolution"] = [9, 6]
            frame_path.write_text(json.dumps(frames))

            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "inspect_scan.py"),
                    str(scan_dir),
                    "--verify-images",
                ],
                check=False,
                capture_output=True,
                text=True,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "metadata=9x6 actual=8x6",
            result.stderr,
        )

    def test_write_scan_report_marks_object_crop_alignment_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            (scan_dir / "metadata" / "session.json").write_text(
                json.dumps(
                    {
                        "scan_id": "scan_test",
                        "scan_mode": "object_scan",
                        "object_center_world": [1.0, 2.0, 3.0],
                        "object_radius_meters": 1.5,
                    }
                )
            )
            report = validate_scan_package(scan_dir)

            report_path = write_scan_report(scan_dir, report)
            payload = json.loads(report_path.read_text())

        self.assertTrue(payload["object_scan"]["ready_for_manual_radius_crop"])
        self.assertEqual(
            payload["object_scan"]["automatic_crop_status"],
            "needs_arkit_to_colmap_alignment",
        )

    def test_scan_package_interface_prepares_validates_and_reports_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scan_dir = self._write_scan(tmp_path)
            archive = tmp_path / "scan_test.zip"
            with zipfile.ZipFile(archive, "w") as zip_file:
                for path in scan_dir.rglob("*"):
                    if path.is_file():
                        zip_file.write(path, path.relative_to(tmp_path))

            scan_root = prepare_scan_source(archive, tmp_path / "prepared")
            package = validate_and_report_scan(scan_root)

            self.assertEqual(package.scan_id, "scan_test")
            self.assertEqual(package.validation.image_count, 1)
            self.assertEqual(package.report_path.name, "scan_report.json")
            self.assertTrue(package.manifest_path.exists())
            manifest = json.loads(package.manifest_path.read_text())
            self.assertEqual(manifest["schema_version"], "0.3.0")
            self.assertEqual(manifest["file_counts"]["videos"], 0)
            self.assertEqual(manifest["file_counts"]["video_metadata_entries"], 0)
            self.assertFalse(manifest["sensors"]["video"])

    def test_scan_package_records_processing_metadata_in_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            package = validate_and_report_scan(scan_dir)
            package.record_processing_step(
                "colmap",
                {
                    "matcher": "sequential_matcher",
                    "elapsed_seconds": 12.5,
                },
            )
            package = validate_and_report_scan(scan_dir)
            payload = json.loads(package.report_path.read_text())

        self.assertEqual(
            payload["processing"]["steps"]["colmap"]["matcher"],
            "sequential_matcher",
        )
        self.assertEqual(payload["processing"]["steps"]["colmap"]["elapsed_seconds"], 12.5)

    def test_scan_report_does_not_warn_for_normal_keyframe_throttling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scan_dir = self._write_scan(Path(tmp))
            session_path = scan_dir / "metadata" / "session.json"
            session = json.loads(session_path.read_text())
            session.update(
                {
                    "rejected_frame_count": 1000,
                    "rejected_motion_count": 1000,
                    "rejected_tracking_count": 0,
                    "rejected_blur_count": 0,
                }
            )
            session_path.write_text(json.dumps(session))
            report = validate_scan_package(scan_dir)
            report_path = write_scan_report(scan_dir, report)
            payload = json.loads(report_path.read_text())

        self.assertNotIn("high_rejected_frame_count", payload["warnings"])
        self.assertNotIn("tracking_loss_during_capture", payload["warnings"])
        self.assertNotIn("many_blurry_rejected_frames", payload["warnings"])

    def test_scan_id_from_path_handles_zip_and_spaces(self) -> None:
        self.assertEqual(scan_id_from_path(Path("scan 001.zip")), "scan_001")
        self.assertEqual(scan_id_from_path(Path("scan_002")), "scan_002")


if __name__ == "__main__":
    unittest.main()
