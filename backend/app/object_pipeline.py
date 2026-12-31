"""Automatic one-box object reconstruction with measured, bounded native presets."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import partial
import math
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from time import perf_counter
from typing import TYPE_CHECKING, Callable, Literal

from app.camera_alignment import align_cameras
from app.colmap_runner import (
    ColmapConfig, FEATURE_IMAGE_MAX_SIZE, SMALL_COPIES_PREFIX, build_colmap_dense_commands,
    prepare_colmap_output_directories, prepare_colmap_sparse_execution,
    record_colmap_intake, restore_colmap_photo_pixels,
)
from app.heavy_work import guarded, native_kwargs
from app.mask_authoring import load_mask_authoring_plan, single_box_selection
from app.mask_generator import MaskGenerationError, generate_mask_proposals
from app.mask_processor import stage_openmvs_texture_masks
from app.mask_review import accept_automatic_masks
from app.model_delivery import export_blender_model, export_camera_view
from app.mask_undistorter import convert_capture_mask_set
from app.openmvs_runner import (
    OpenMVSConfig, build_openmvs_commands, inspect_openmvs_dense_cloud, validate_openmvs_config_masks,
)
from app.photo_pairs import match_photos
from app.photo_undistorter import CANNOT_SAVE, missing_photos, write_photo_lists
from app.scan_metadata import load_scan_metadata
from app.scan_package import PreparedScanPackage, ScanWorkspace, validate_and_report_scan
from app.texture_quality import write_texture_report
from app.retro_export import export_retro_asset
from app.retro_style import RetroStyle

if TYPE_CHECKING:
    from app.early_start import EarlyWork


ObjectPresetName = Literal["preview", "detail"]


@dataclass(frozen=True)
class ObjectPreset:
    prepared_image_max_size: int
    dense_max_resolution: int
    point_warning_limit: int
    point_hard_limit: int
    time_limit_seconds: int


OBJECT_PRESETS: dict[ObjectPresetName, ObjectPreset] = {
    "preview": ObjectPreset(1600, 960, 200_000, 1_000_000, 1800),
    "detail": ObjectPreset(3200, 1920, 1_000_000, 3_000_000, 2700),
}


# The most a photo's features can take up in COLMAP's database, with a little to spare.
FEATURE_BYTES_PER_PHOTO = 1_500_000

# The mapper splits its own work over four threads. Left alone, the math libraries
# under it also start one thread per CPU core for thousands of tiny matrices, which
# is slower than one thread and gives the same camera positions.
MAPPING_ENVIRONMENT = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
# Refine all cameras together each time the model doubles, not after every 10% of
# growth (COLMAP's default of 1.1). They are always refined once more at the end.
MAPPING_REFINE_GROWTH = 2.0
# Building the surface mostly weighs millions of independent sight lines, so more
# threads finish it sooner. The mesh came out byte-identical with 4, 8 and 12.
SURFACE_THREADS = 8
# If fewer photos than this align after matching only the likely pairs, match every pair and try again.
LIKELY_PAIRS_MINIMUM_ALIGNED = 0.95

# Plain-language progress shown to the person waiting. Native phases map onto
# these steps so the count stays fixed whatever the capture's photo sizes are.
OBJECT_STEPS = (
    "Finding the object in every photo",
    "Finding details in the photos",
    "Matching photos",
    "Working out camera positions",
    "Preparing photos",
    "Building 3D points",
    "Building the surface",
    "Adding color",
    "Making Blender files",
)
_PHASE_STEPS = {
    "features": 2, "matching": 3, "mapping": 4, "mapping-retry": 4, "mapping-phone-points": 4,
    "mapping-phone-cameras": 4, "mapping-phone-new-points": 4, "mapping-phone-refine": 4,
    "undistortion": 5, "mask-camera-export": 5,
    "undistortion-cameras": 5, "undistortion-colmap": 5,
    "InterfaceCOLMAP": 5, "DensifyPointCloud": 6, "ReconstructMesh": 7, "RefineMesh": 7,
    "TextureMesh": 8,
    # The last one happens while working out camera positions, and the count never moves backwards.
    "matching-nearby": 3, "matching-loose": 3, "matching-rest": 4,
}


def step_message(number: int) -> str:
    return f"Step {number} of {len(OBJECT_STEPS)}: {OBJECT_STEPS[number - 1]}."


def ended_by_stop_signal(commands: list[dict[str, object]]) -> bool:
    return bool(commands) and commands[-1].get("returncode") in (-signal.SIGTERM, -signal.SIGINT)


@dataclass(frozen=True)
class Steps:
    """Runs and records the native steps of one reconstruction, one at a time."""

    execute: Callable[..., None]
    stopped: Callable[[], bool]
    commands: list[dict[str, object]]
    settings: dict[str, object]
    notify: Callable[[str], None]
    deadline: float


def make_steps(
    package: ScanWorkspace, preset_name: ObjectPresetName, commands: list[dict[str, object]],
    notify: Callable[[str], None], deadline: float, *,
    run: Callable[..., subprocess.CompletedProcess] | None = None,
    told_to_stop: Callable[[], bool] = lambda: False,
) -> Steps:
    """``run`` replaces ``subprocess.run`` for a caller that can itself stop a step, which
    ``told_to_stop`` then reports.
    """
    preset, root = OBJECT_PRESETS[preset_name], package.scan_root
    logs = root / "object_logs"
    settings = {
        "preset":preset_name, **asdict(preset), "cpu_threads":4,
        "feature_max_image_size":FEATURE_IMAGE_MAX_SIZE, "feature_max_count":4096,
        "number_views":4, "number_views_fuse":2, "maximum_texture_size":4096,
        "photo_selection":"all_capture_photos", "mask_policy":"single_box_automatic_v1",
        "camera_alignment":"scene_geometry", "memory_limit":"configured by service, not this Python function",
    }

    def stopped() -> bool:
        return told_to_stop() or ended_by_stop_signal(commands)

    def execute(phase: str, command: list[str], cwd: Path = root,
                environment: dict[str, str] | None = None, limit_seconds: float | None = None) -> None:
        remaining = deadline-perf_counter()
        if remaining <= 0:
            raise TimeoutError("Object reconstruction exceeded its time limit")
        # A stop signal reaches the native tools too. Trying another way would hold up the stop.
        if stopped():
            raise RuntimeError("Object reconstruction was stopped")
        if limit_seconds is not None:
            remaining = min(remaining, limit_seconds)
        step = _PHASE_STEPS.get("features" if phase.startswith("features-") else Path(phase).name)
        notify(step_message(step) if step is not None else f"Object reconstruction: {phase}.")
        record: dict[str, object] = {"phase":phase, "argv":command, "state":"running"}
        if environment:
            record["environment"] = environment
        commands.append(record)
        package.record_processing_step("automatic_object", {"settings":settings, "commands":commands})
        phase_started = perf_counter()
        with (logs / f"{len(commands):02d}-{phase}.log").open("x") as log:
            try:
                result = (run or subprocess.run)(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                        timeout=remaining, **native_kwargs(),
                                        env={**os.environ, **environment} if environment else None)
            except subprocess.TimeoutExpired as error:
                record.update(state="timed_out", elapsed_seconds=perf_counter()-phase_started)
                package.record_processing_step("automatic_object", {"settings":settings, "commands":commands})
                raise TimeoutError(f"Object {phase} exceeded the reconstruction time limit") from error
        record.update(state="succeeded" if result.returncode == 0 else "failed",
                      returncode=result.returncode, elapsed_seconds=perf_counter()-phase_started)
        package.record_processing_step("automatic_object", {"settings":settings, "commands":commands})
        if result.returncode:
            raise RuntimeError(f"Object {phase} failed; diagnostics preserved in object_logs")

    return Steps(execute, stopped, commands, settings, notify, deadline)


def prepare_photos(
    package: ScanWorkspace, preset: ObjectPreset, image_count: int, steps: Steps,
    gpu_free: Callable[[], None] = lambda: None,
) -> None:
    """Every step that uses all the photos and gives the same result whatever box is drawn.

    Calls ``gpu_free`` when neither the steps still to come nor their fallbacks use the GPU.
    """
    root = package.scan_root
    execute, stopped, commands = steps.execute, steps.stopped, steps.commands
    notify, deadline = steps.notify, steps.deadline
    logs = root / "object_logs"
    colmap = ColmapConfig(matcher="exhaustive_matcher", use_gpu=True)
    prepare_colmap_output_directories(root)

    def find_features(small_copies: Path | None = None) -> tuple[list[list[str]], dict[str, list[str]]]:
        """Check the photos and store their features and cameras in original pixels."""
        notify(step_message(2))
        phase, options = "features-full-size", {}
        if small_copies is not None:
            phase = "features"
            options = {"reduced_photos":small_copies, "threads":4, "timeout_seconds":deadline-perf_counter()}
        photos_started = perf_counter()
        sparse, groups = prepare_colmap_sparse_execution(root, colmap, **options)
        photo_preparation["elapsed_seconds"] = perf_counter()-photos_started
        package.record_processing_step("photo_preparation", photo_preparation)
        for index, command in enumerate(sparse[:-2]):
            execute(f"{phase}-{index+1}", command + ["--FeatureExtraction.num_threads","4",
                    "--FeatureExtraction.max_image_size",str(FEATURE_IMAGE_MAX_SIZE),
                    "--SiftExtraction.max_num_features","4096"])
        if small_copies is not None:
            restore_colmap_photo_pixels(root, groups)
        record_colmap_intake(root, groups, colmap)
        return sparse, groups

    def find_cameras(use_small_copies: bool) -> int:
        """Align the photos and return how many have a camera."""
        if use_small_copies:
            with tempfile.TemporaryDirectory(dir=root, prefix=SMALL_COPIES_PREFIX) as small_copies:
                sparse, groups = find_features(Path(small_copies))
        else:
            sparse, groups = find_features()
        every_pair = sparse[-2] + ["--FeatureMatching.num_threads","4"]
        matching = match_photos(root, every_pair, execute)
        package.record_processing_step("photo_matching", matching)
        minimum_photos = max(3, math.ceil(image_count*.8))

        def aligned_photos() -> int:
            return record_colmap_intake(root, groups, colmap, include_registration=True)["registered_image_count"]

        def align() -> int:
            align_cameras(
                root, sparse[-1] + ["--Mapper.num_threads","4", "--Mapper.multiple_models","0"],
                ["--Mapper.ba_global_frames_ratio",str(MAPPING_REFINE_GROWTH),
                 "--Mapper.ba_global_points_ratio",str(MAPPING_REFINE_GROWTH)],
                partial(execute, environment=MAPPING_ENVIRONMENT),
                minimum_photos=minimum_photos, aligned_photos=aligned_photos,
                record=partial(package.record_processing_step, "camera_alignment"))
            return aligned_photos()

        try:
            aligned = align()
        except (RuntimeError, ValueError):
            if stopped() or matching["matched"] == "every_pair":
                raise
            aligned = 0
        if matching["matched"] != "every_pair" and aligned < image_count*LIKELY_PAIRS_MINIMUM_ALIGNED:
            # Match the pairs that were left out, then work out the camera positions again.
            package.record_processing_step("photo_matching", {**matching, "matched":"every_pair",
                "reason":f"only {aligned} of {image_count} photos aligned from the likely pairs"})
            execute("matching-rest", every_pair)
            shutil.rmtree(root/"sparse")
            prepare_colmap_output_directories(root)
            aligned = align()
        if aligned < minimum_photos:
            raise RuntimeError("Too few photos aligned for automatic object reconstruction; original capture is preserved")
        return aligned

    photo_preparation: dict[str, object] = {"features_from":"small_copies"}
    try:
        aligned_count = find_cameras(use_small_copies=True)
    except Exception as error:
        if perf_counter() >= deadline:
            raise TimeoutError("Object alignment exceeded the reconstruction time limit") from error
        if stopped():
            raise
        for name in ("database.db", "database.db-wal", "database.db-shm"):
            (root/name).unlink(missing_ok=True)
        shutil.rmtree(root/"sparse")
        if shutil.disk_usage(root).free < image_count*FEATURE_BYTES_PER_PHOTO:
            raise RuntimeError("The disk is full; free some space and submit the scan again") from error
        # Small copies only save time, so start over from the photos themselves. When few
        # photos overlap, either kind of features can align a capture the other cannot.
        photo_preparation.update(features_from="full_size_photos", small_copies_error=str(error) or repr(error))
        package.record_processing_step("photo_preparation", photo_preparation)
        prepare_colmap_output_directories(root)
        aligned_count = find_cameras(use_small_copies=False)
    # Looking for cameras can go back to details and matching, so only now is this sure.
    gpu_free()
    undistort = build_colmap_dense_commands(root,colmap)[0] + [
        "--max_image_size",str(preset.prepared_image_max_size), "--num_threads","4"]
    dense = root/"dense"
    try:
        # Given an empty photo folder, COLMAP logs every photo as unreadable but still
        # writes the same cameras; the much faster photo step then fills in the images.
        with tempfile.TemporaryDirectory(dir=root, prefix=".no-photos.") as no_photos:
            cameras = list(undistort)
            cameras[cameras.index("--image_path")+1] = no_photos
            execute("undistortion-cameras", cameras)
        try:
            execute("undistortion", [sys.executable,"-m","app.photo_undistorter",str(root/"images"),
                    str(root/"sparse/0"),str(dense),"4"], cwd=Path(__file__).resolve().parents[1])
        except RuntimeError:
            if commands[-1].get("returncode") == CANNOT_SAVE:
                raise OSError("Prepared photos could not be saved; check the free disk space") from None
            # Photos it did finish are complete, so only the others are redone below.
        remaining = missing_photos(dense)
        if remaining:
            photo_list = logs/"undistortion-colmap-photos.txt"
            photo_list.write_text("".join(f"{name}\n" for name in remaining))
            execute("undistortion-colmap", undistort + ["--image_list_path",str(photo_list)])
        write_photo_lists(dense)
        package.record_processing_step("photo_straightening", {
            "photo_count":aligned_count, "colmap_photo_count":len(remaining)})
    except (RuntimeError, ValueError, FileNotFoundError, struct.error) as error:
        # The cameras or their format are not what the photo step expects: use COLMAP alone.
        shutil.rmtree(dense)
        prepare_colmap_output_directories(root)
        execute("undistortion-colmap", undistort)
        package.record_processing_step("photo_straightening", {
            "photo_count":aligned_count, "colmap_photo_count":aligned_count, "reason":str(error)})


@guarded("Automatic single-box object reconstruction")
def reconstruct_object(
    package: PreparedScanPackage,
    preset_name: ObjectPresetName,
    *,
    progress: Callable[[str], None] | None = None,
    retro_style: RetroStyle | None = None,
    early: EarlyWork | None = None,
) -> dict[str, str]:
    """Generate/validate masks, align the scene, then reconstruct only the selected object.

    No human approval or hand-drawn 3D region is implied. All original photos are
    retained, including unregistered views. GPU worker memory is released before
    native reconstruction; service-level memory caps are configured separately.
    ``early`` is what was already done, or is still being done, without the box.
    """
    preset = OBJECT_PRESETS[preset_name]
    root = package.scan_root
    report = package.validation
    if report.scan_mode != "object_scan":
        raise ValueError("Automatic object presets require an Object scan")
    if report.reconstruction_scope is not None:
        raise ValueError("Single-box processing requires a new mask draft without active capture masks; existing masks are not overwritten")
    if report.image_count < 3:
        raise ValueError("Object reconstruction requires at least three photos")
    metadata = load_scan_metadata(root / "metadata")
    plan = load_mask_authoring_plan(root / "metadata", metadata.frames)
    if plan is None:
        raise ValueError("Automatic object processing requires a single_box selection")
    seed_frame, _ = single_box_selection(plan)
    for path in (root / "database.db", root / "sparse", root / "dense", root / "object_logs"):
        if path.exists() or path.is_symlink():
            raise ValueError("Automatic object processing requires a fresh reconstruction workspace")
    started = perf_counter()
    head_start = early.seconds if early is not None else 0.0
    notify = progress or (lambda message: None)
    if early is not None and early.follow(notify):
        early.wait_for_gpu()
    else:
        notify(step_message(1))
    masks_started = perf_counter()
    generation = generate_mask_proposals(root, metadata.frames)
    if generation is None:
        raise MaskGenerationError("SAM2 did not generate a mask set")
    decision = accept_automatic_masks(root)
    package = validate_and_report_scan(root)
    package.record_processing_step("mask_generation", {
        "state":decision["state"], "generator":generation.generator,
        "human_reviewed":False, "source_authoring_revision":generation.source_revision,
        "frame_count":len(generation.frames), "elapsed_seconds":perf_counter()-masks_started,
    })
    outputs = {"mask_generation_report":str(generation.report_path)}
    for index, path in enumerate(generation.review_masks):
        outputs[f"mask_review_{index}"] = str(root / path)
    prepared = early is not None and early.adopt(package, preset_name)
    commands: list[dict[str, object]] = early.commands if prepared else []
    # The limit covers all the work on a scan, whenever it was done.
    deadline = started + preset.time_limit_seconds - (head_start if prepared else 0.0)
    steps = make_steps(package, preset_name, commands, notify, deadline)
    execute, settings = steps.execute, steps.settings
    if not prepared:
        (root / "object_logs").mkdir()
        prepare_photos(package, preset, report.image_count, steps)
    colmap = ColmapConfig()

    def export_cameras(source: Path, destination: Path) -> None:
        execute("mask-camera-export", [colmap.executable,"model_converter","--input_path",str(source),
                "--output_path",str(destination),"--output_type","TXT"])

    conversion = convert_capture_mask_set(root, colmap_executable=colmap.executable, model_exporter=export_cameras)
    package.record_processing_step("mask_conversion", conversion.as_dict())
    config = OpenMVSConfig(scope_mode="auto_roi", resolution_level=0,
        max_resolution=preset.dense_max_resolution, number_views=4, number_views_fuse=2,
        mask_path=root/"dense/masks", texture_use_masks=True,
        patch_packing=3,  # An Object has too few pieces to gain from the faster choice.
        point_warning_limit=preset.point_warning_limit, point_hard_limit=preset.point_hard_limit)
    validate_openmvs_config_masks(root, config)
    for command in build_openmvs_commands(root, config):
        phase = command[0]
        if phase == config.reconstruct_mesh:
            budget = inspect_openmvs_dense_cloud(root, config)
            package.record_processing_step("density_budget", budget.as_dict())
            try:
                execute(phase, command + ["--max-threads",str(SURFACE_THREADS)], cwd=root/"dense")
                continue
            except RuntimeError:
                pass  # Try once more with four threads, like the other steps.
        if phase == config.texture_mesh:
            stage_openmvs_texture_masks(root/"dense/masks", root/"dense/images")
            command += ["--max-texture-size","4096"]
        execute(phase, command + ["--max-threads","4"], cwd=root/"dense")
    mesh = root / "dense/scene_textured.obj"
    quality = write_texture_report(mesh, root/"dense/texture_quality.json")
    package.record_processing_step("automatic_object", {
        "state":"succeeded", "settings":settings, "commands":commands,
        "elapsed_seconds":perf_counter()-started, "openmvs":config.report_settings(),
        "texture_quality":quality,
    })
    outputs.update(textured_mesh=str(mesh), openmvs_dense_point_cloud=str(root/"dense/scene_dense.ply"),
                   colmap_intake=str(root/"metadata/colmap_intake.json"),
                   processing_report=str(root/"metadata/processing.json"))
    # Step 9 covers every Blender export, so the count never moves backwards.
    notify(step_message(9))
    # The textured OBJ is already a usable result, so a problem with either
    # export below is recorded and reported without discarding it.
    if retro_style is not None:
        try:
            outputs.update(export_retro_asset(
                mesh, root / "exports/retro", retro_style,
                timeout_seconds=min(600, max(1, deadline - perf_counter())),
            ))
            package.record_processing_step("retro_export", {
                "state": "succeeded", "settings": asdict(retro_style),
                "report": "exports/retro/export.json", "original_reconstruction_preserved": True,
            })
        except Exception as error:
            package.record_processing_step("retro_export", {
                "state": "failed", "settings": asdict(retro_style), "error": str(error),
            })
    delivery_started = perf_counter()
    try:
        view = export_camera_view(
            colmap.executable, root / "sparse/0", root / "exports/preview-cameras",
            Path(seed_frame.image).name,
            timeout_seconds=min(120, max(1, deadline - perf_counter())),
        )
        outputs.update(export_blender_model(
            mesh, root / "exports/model", view=view,
            timeout_seconds=min(600, max(1, deadline - perf_counter())),
        ))
        package.record_processing_step("model_delivery", {
            "state": "succeeded", "report": "exports/model/export.json",
            "preview_view": "capture_photo" if view is not None else "default",
            "elapsed_seconds": perf_counter() - delivery_started,
            "original_reconstruction_preserved": True,
        })
    except Exception as error:
        package.record_processing_step("model_delivery", {
            "state": "failed", "error": str(error),
            "elapsed_seconds": perf_counter() - delivery_started,
        })
    return outputs
