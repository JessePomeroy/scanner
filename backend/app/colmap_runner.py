"""COLMAP command runner for local reconstruction jobs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import struct
import subprocess
import tempfile
from time import perf_counter
from typing import Callable, NotRequired, TypedDict

from PIL import Image

from app.camera_alignment import align_cameras
from app.photo_pairs import match_photos
from app.scan_validator import SUPPORTED_IMAGE_SUFFIXES
from app.heavy_work import guarded, native_kwargs

FEATURE_IMAGE_MAX_SIZE = 1600
SMALL_COPIES_PREFIX = ".feature-photos."
_EXIF_IFD, _FOCAL_PLANE_X_RESOLUTION = 0x8769, 0xA20E
_MAX_EXIF_BYTES = 65533  # One JPEG segment, the most Pillow can write back.
_SIMPLE_RADIAL = 2  # COLMAP's default camera model: focal, center x, center y, distortion.

# The mapper splits its own work over four threads. Left alone, the math libraries
# under it also start one thread per CPU core for thousands of tiny matrices, which
# is slower than one thread and gives the same camera positions.
MAPPING_ENVIRONMENT = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
# Refine all cameras together each time the model doubles, not after every 10% of
# growth (COLMAP's default of 1.1). They are always refined once more at the end.
MAPPING_REFINE_GROWTH = 2.0
# An Object scan's 4,096 details per photo leave a Scene with a quarter fewer 3D points
# than before, so keep COLMAP's own limit. Matching so many is slow, but 20 likely
# partners per photo already place the cameras as well as comparing every pair.
_SCENE_FEATURES_PER_PHOTO = 8192
_SCENE_MATCHING_CANDIDATES = 20

RecordStep = Callable[[str, dict[str, object]], object]


@dataclass(frozen=True)
class ColmapConfig:
    executable: str = "colmap"
    matcher: str = "sequential_matcher"
    single_camera: bool = True
    single_camera_per_folder: bool = False
    use_gpu: bool = True
    geometric_consistency: bool = True
    # COLMAP's own depth and dense/fused.ply. OpenMVS computes its own depth, so only
    # a caller that uses the fused cloud needs these two very slow steps.
    dense_stereo: bool = True
    feature_mask_path: Path | None = None
    stereo_fusion_mask_path: Path | None = None


class ColmapIntakeReport(TypedDict):
    schema_version: str
    status: str
    input_image_count: int
    imported_image_count: int
    camera_count: int
    resolution_groups: dict[str, int]
    camera_sharing: NotRequired[str]
    registered_image_count: NotRequired[int]
    unregistered_image_count: NotRequired[int]


def run_command(command: list[str], cwd: Path | None = None, **options: object) -> None:
    """Run a reconstruction command and fail on non-zero exit."""
    subprocess.run(command, cwd=cwd, check=True, **options, **native_kwargs())


def build_colmap_commands(scan_dir: Path, config: ColmapConfig | None = None) -> list[list[str]]:
    """Build the COLMAP command sequence for a scan directory."""
    return build_colmap_sparse_commands(scan_dir, config) + build_colmap_dense_commands(scan_dir, config)


def build_colmap_sparse_commands(scan_dir: Path, config: ColmapConfig | None = None) -> list[list[str]]:
    """Build the COLMAP sparse reconstruction command sequence."""
    config = config or ColmapConfig()
    if config.single_camera and config.single_camera_per_folder:
        raise ValueError("COLMAP camera sharing cannot be both single and per-folder")
    image_path = scan_dir / "images"
    database_path = scan_dir / "database.db"
    sparse_path = scan_dir / "sparse"

    feature_extractor = [
        config.executable,
        "feature_extractor",
        "--database_path",
        str(database_path),
        "--image_path",
        str(image_path),
        "--ImageReader.single_camera",
        "1" if config.single_camera else "0",
        "--ImageReader.single_camera_per_folder",
        "1" if config.single_camera_per_folder else "0",
        "--FeatureExtraction.use_gpu",
        "1" if config.use_gpu else "0",
    ]
    if config.feature_mask_path is not None:
        feature_extractor.extend(
            ["--ImageReader.mask_path", str(config.feature_mask_path.resolve())]
        )

    matcher = [
        config.executable,
        config.matcher,
        "--database_path",
        str(database_path),
        "--FeatureMatching.use_gpu",
        "1" if config.use_gpu else "0",
    ]

    mapper = [
        config.executable,
        "mapper",
        "--database_path",
        str(database_path),
        "--image_path",
        str(image_path),
        "--output_path",
        str(sparse_path),
    ]

    return [
        feature_extractor,
        matcher,
        mapper,
    ]


def build_colmap_dense_commands(scan_dir: Path, config: ColmapConfig | None = None) -> list[list[str]]:
    """Build the COLMAP dense reconstruction command sequence."""
    config = config or ColmapConfig()
    image_path = scan_dir / "images"
    sparse_path = scan_dir / "sparse"
    dense_path = scan_dir / "dense"

    image_undistorter = [
        config.executable,
        "image_undistorter",
        "--image_path",
        str(image_path),
        "--input_path",
        str(sparse_path / "0"),
        "--output_path",
        str(dense_path),
        "--output_type",
        "COLMAP",
    ]
    if not config.dense_stereo:
        return [image_undistorter]

    patch_match_stereo = [
        config.executable,
        "patch_match_stereo",
        "--workspace_path",
        str(dense_path),
        "--workspace_format",
        "COLMAP",
        "--PatchMatchStereo.geom_consistency",
        "true" if config.geometric_consistency else "false",
    ]

    stereo_fusion = [
        config.executable,
        "stereo_fusion",
        "--workspace_path",
        str(dense_path),
        "--workspace_format",
        "COLMAP",
        "--input_type",
        "geometric" if config.geometric_consistency else "photometric",
        "--output_path",
        str(dense_path / "fused.ply"),
    ]
    if config.stereo_fusion_mask_path is not None:
        stereo_fusion.extend(
            ["--StereoFusion.mask_path", str(config.stereo_fusion_mask_path.resolve())]
        )

    return [
        image_undistorter,
        patch_match_stereo,
        stereo_fusion,
    ]


def prepare_colmap_output_directories(
    scan_dir: Path,
    *,
    include_dense: bool = True,
) -> None:
    """Create the output directories required by generated COLMAP commands."""
    scan_dir = scan_dir.resolve()
    (scan_dir / "sparse").mkdir(parents=True, exist_ok=True)
    if include_dense:
        (scan_dir / "dense").mkdir(parents=True, exist_ok=True)


@guarded('COLMAP sparse reconstruction')
def run_colmap_sparse_pipeline(
    scan_dir: Path, config: ColmapConfig | None = None, *, record: RecordStep = lambda name, values: None,
) -> Path:
    """Run feature extraction, matching, and sparse mapping.

    The quick steps come first. If they fail, COLMAP's own run as if nothing had happened.
    """
    scan_dir = scan_dir.resolve()
    config = config or ColmapConfig()
    prepare_colmap_output_directories(scan_dir, include_dense=False)
    if _run_quick_sparse_steps(scan_dir, config, record):
        return scan_dir / "sparse" / "0"

    commands, groups = prepare_colmap_sparse_execution(scan_dir, config)
    for command in commands[:-2]:
        run_command(command)
    record_colmap_intake(scan_dir, groups, config)
    for command in commands[-2:]:
        run_command(command)
    promote_largest_sparse_model(scan_dir)
    record_colmap_intake(scan_dir, groups, config, include_registration=True)
    return scan_dir / "sparse" / "0"


def _run_quick_sparse_steps(scan_dir: Path, config: ColmapConfig, record: RecordStep) -> bool:
    """Try to make ``sparse/0`` the way Object scans do; False leaves a workspace to start over in."""
    started = perf_counter()
    report: dict[str, object] = {"method": "quick"}
    stop: subprocess.CalledProcessError | None = None

    def execute(phase: str, command: list[str], *,
                environment: dict[str, str] | None = None, limit_seconds: float | None = None) -> None:
        nonlocal stop
        # A stop signal reaches COLMAP too. Trying another way would hold up the stop.
        if stop is not None:
            raise RuntimeError("COLMAP was stopped")
        try:
            run_command(command, timeout=limit_seconds, env={**os.environ, **environment} if environment else None)
        except subprocess.CalledProcessError as error:
            if error.returncode in (-signal.SIGTERM, -signal.SIGINT):
                stop = error
            raise RuntimeError(f"{phase} failed with exit code {error.returncode}") from error

    sparse = scan_dir / "sparse"
    if config.feature_mask_path is not None:
        reason = "small photo copies do not support feature masks"
    elif (scan_dir / "database.db").exists() or any(sparse.iterdir()):
        reason = "the scan already has COLMAP results"
    else:
        try:
            _find_cameras_quickly(scan_dir, config, execute, report)
            record("camera_steps", {**report, "elapsed_seconds": perf_counter() - started})
            return True
        except Exception as error:
            if stop is not None:
                raise stop
            reason = str(error) or repr(error)
        for suffix in ("", "-wal", "-shm"):
            (scan_dir / f"database.db{suffix}").unlink(missing_ok=True)
        shutil.rmtree(sparse)
        prepare_colmap_output_directories(scan_dir, include_dense=False)
    record("camera_steps", {**report, "method": "colmap_defaults", "quick_steps_not_used": reason,
                            "quick_steps_seconds": perf_counter() - started})
    return False


def _find_cameras_quickly(
    scan_dir: Path, config: ColmapConfig, execute: Callable[..., None], report: dict[str, object],
) -> None:
    # COLMAP's own size of 3200 pixels takes about 6 GB of graphics memory, more than
    # a desktop in use may leave free. It then skips photos, which ends the scan.
    with tempfile.TemporaryDirectory(dir=scan_dir, prefix=SMALL_COPIES_PREFIX) as small_copies:
        (*features, matcher, mapper), groups = prepare_colmap_sparse_execution(
            scan_dir, config, reduced_photos=Path(small_copies), threads=4)
        for command in features:
            execute("features", command + [
                "--FeatureExtraction.num_threads", "4", "--FeatureExtraction.max_image_size", str(FEATURE_IMAGE_MAX_SIZE),
                "--SiftExtraction.max_num_features", str(_SCENE_FEATURES_PER_PHOTO)])
    restore_colmap_photo_pixels(scan_dir, groups)
    photo_count = record_colmap_intake(scan_dir, groups, config)["input_image_count"]

    report["photo_matching"] = matching = match_photos(
        scan_dir, matcher, execute, candidates=_SCENE_MATCHING_CANDIDATES, pair_lists=scan_dir / "metadata")
    if matching["matched"] == "likely_pairs":
        # Also match photos taken one after another, in case the phone was wrong about its place.
        execute("matching", matcher)
    else:
        matching["matched"] = config.matcher

    def execute_mapping(phase: str, command: list[str], **options: object) -> None:
        execute(phase, command, environment=MAPPING_ENVIRONMENT, **options)

    def aligned_photos() -> int:
        return record_colmap_intake(scan_dir, groups, config, include_registration=True)["registered_image_count"]

    report["camera_alignment"] = alignment = {}
    minimum_photos = max(3, math.ceil(photo_count * .8))
    align_cameras(
        scan_dir, mapper + ["--Mapper.num_threads", "4", "--Mapper.multiple_models", "0"],
        ["--Mapper.ba_global_frames_ratio", str(MAPPING_REFINE_GROWTH),
         "--Mapper.ba_global_points_ratio", str(MAPPING_REFINE_GROWTH)],
        execute_mapping, minimum_photos=minimum_photos, aligned_photos=aligned_photos, record=alignment.update)
    aligned = aligned_photos()
    if aligned < minimum_photos:
        raise RuntimeError(f"only {aligned} of {photo_count} photos aligned")
    if alignment["method"] == "phone_positions":
        # That way leaves every point black, and the region editor shows the points.
        model = str(scan_dir / "sparse" / "0")
        execute("colors", [config.executable, "color_extractor", "--image_path", str(scan_dir / "images"),
                           "--input_path", model, "--output_path", model])


def prepare_colmap_sparse_execution(
    scan_dir: Path, config: ColmapConfig,
    *, reduced_photos: Path | None = None, threads: int = 1, timeout_seconds: float | None = None,
) -> tuple[list[list[str]], dict[str, list[str]]]:
    """Prepare replayable feature batches shared by API and GPU execution plans.

    With ``reduced_photos``, large photos are shrunk into that empty folder while
    they are checked, and their features are read from there. The caller must then
    run ``restore_colmap_photo_pixels`` after feature extraction.
    """
    feature, matcher, mapper = build_colmap_sparse_commands(scan_dir, config)
    if reduced_photos is None:
        groups = inspect_colmap_images(scan_dir)
    elif config.feature_mask_path is not None:
        raise ValueError("Reduced COLMAP photos do not support feature masks")
    else:
        groups = reduce_colmap_images(scan_dir, reduced_photos, threads=threads, timeout_seconds=timeout_seconds)

    def for_group(names: list[str]) -> list[str]:
        # One camera covers the whole group, so its photos must all be one size.
        if reduced_photos is None or not all((reduced_photos / name).is_file() for name in names):
            return feature
        command = list(feature)
        command[command.index("--image_path") + 1] = str(reduced_photos)
        return command

    # Separate reader instances give each resolution its own shared camera.
    # Image names remain unchanged, preserving masks and sequential matching's
    # filename order; folder regrouping would disrupt both contracts.
    features = []
    if config.single_camera and len(groups) > 1:
        list_directory = scan_dir / "metadata"
        if list_directory.is_symlink():
            raise ValueError("COLMAP image-list directory must not be a symbolic link")
        list_directory.mkdir(parents=True, exist_ok=True)
        for resolution, names in groups.items():
            image_list = list_directory / f"colmap_images_{resolution}.txt"
            content = "\n".join(names) + "\n"
            try:
                with image_list.open("x", encoding="utf-8") as file:
                    file.write(content)
            except FileExistsError:
                if image_list.is_symlink() or image_list.read_text(encoding="utf-8") != content:
                    raise ValueError(f"Conflicting COLMAP image list: {image_list}")
            features.append(for_group(names) + ["--image_list_path", str(image_list)])
    else:
        features.append(for_group([name for names in groups.values() for name in names]))
    return [*features, matcher, mapper], groups


def promote_largest_sparse_model(scan_dir: Path) -> None:
    """Make the model with the most photos ``sparse/0``, the one every later step reads.

    COLMAP always keeps its first model, even when a poor starting pair ended it after
    a few photos. It then starts again and writes the real model as ``sparse/1``.
    """
    sparse = scan_dir.resolve() / "sparse"
    first = sparse / "0"
    models = [
        path for path in sparse.iterdir()
        if path.name.isdecimal() and (path / "images.bin").is_file()
    ]
    largest = max(
        models, key=lambda path: (_registered_image_count(path), -int(path.name)), default=first
    )
    if largest != first:
        spare = sparse / "smaller"
        first.rename(spare)
        largest.rename(first)
        spare.rename(largest)


def _registered_image_count(model: Path) -> int:
    try:
        with (model / "images.bin").open("rb") as file:
            return struct.unpack("<Q", file.read(8))[0]
    except (OSError, struct.error) as error:
        raise ValueError("COLMAP did not produce a readable registered-image model") from error


def record_colmap_intake(
    scan_dir: Path, groups: dict[str, list[str]], config: ColmapConfig,
    *, include_registration: bool = False,
) -> ColmapIntakeReport:
    """Check native acceptance at the same stage boundary in every runner."""
    intake = verify_colmap_image_intake(scan_dir, groups)
    intake["camera_sharing"] = (
        "per_resolution" if config.single_camera and len(groups) > 1
        else "single" if config.single_camera
        else "per_folder" if config.single_camera_per_folder
        else "native_default"
    )
    if include_registration:
        registered = _registered_image_count(scan_dir / "sparse" / "0")
        if registered < 2 or registered > intake["input_image_count"]:
            raise ValueError(f"Invalid COLMAP registered-image count: {registered}")
        intake["registered_image_count"] = registered
        intake["unregistered_image_count"] = intake["input_image_count"] - registered
        intake["status"] = "checks_passed" if registered == intake["input_image_count"] else "needs_review"
    _write_intake_report(scan_dir, intake)
    return intake


def _colmap_input_names(images: Path) -> list[str]:
    """List supported inputs by their name below the images folder, refusing unsafe ones."""
    names = []
    for path in sorted(images.rglob("*")):
        if path.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES or not path.is_file():
            continue
        relative = path.relative_to(images)
        if any((images / Path(*relative.parts[:i])).is_symlink() for i in range(1, len(relative.parts) + 1)):
            raise ValueError(f"COLMAP input must not be a symbolic link: {relative}")
        name = relative.as_posix()
        if "\n" in name or "\r" in name:
            raise ValueError("COLMAP image names cannot contain line breaks")
        names.append(name)
    return names


def _group_by_resolution(names: list[str], sizes: list[tuple[int, int]]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for name, (width, height) in zip(names, sizes, strict=True):
        groups.setdefault(f"{width}x{height}", []).append(name)
    if not groups:
        raise ValueError("No decodable COLMAP input images")
    return groups


def inspect_colmap_images(scan_dir: Path) -> dict[str, list[str]]:
    """Decode supported inputs and group equal pixel dimensions without moving files."""
    images = scan_dir / "images"
    names = _colmap_input_names(images)
    sizes = []
    for name in names:
        try:
            with Image.open(images / name) as image:
                image.load()
                sizes.append(image.size)
        except OSError as error:
            raise ValueError(f"Unable to decode COLMAP input: {name}") from error
    return _group_by_resolution(names, sizes)


def reduce_colmap_images(
    scan_dir: Path, destination: Path, *, threads: int, timeout_seconds: float | None = None,
) -> dict[str, list[str]]:
    """Check inputs like ``inspect_colmap_images``, also saving small copies of large photos."""
    images = scan_dir / "images"
    names = _colmap_input_names(images)
    with ThreadPoolExecutor(threads) as pool:
        # On failure or timeout, map cancels every photo that has not started.
        sizes = list(pool.map(
            lambda name: _reduce_photo(images, destination, name), names,
            timeout=None if timeout_seconds is None else max(0, timeout_seconds),
        ))
    return _group_by_resolution(names, sizes)


def _reduced_size(width: int, height: int) -> tuple[int, int]:
    """The size COLMAP itself shrinks a photo to before looking for features."""
    longest = max(width, height)
    if longest <= FEATURE_IMAGE_MAX_SIZE:
        return width, height
    scale = FEATURE_IMAGE_MAX_SIZE / longest
    return int(width * scale), int(height * scale)


def _reduce_photo(images: Path, destination: Path, name: str) -> tuple[int, int]:
    """Decode one photo in full, save a small gray copy if that is safe, return its size."""
    try:
        with Image.open(images / name) as image:
            size = image.size
            target = _reduced_size(*size)
            exif = image.info.get("exif", b"")
            if target == size or not _can_reduce(image, exif):
                image.load()
                return size
            # Shrinks during JPEG decoding; still reads all the photo's data.
            image.draft("L", target)
            gray = image.convert("L")
    except OSError as error:
        raise ValueError(f"Unable to decode COLMAP input: {name}") from error
    if gray.size != target:
        gray = gray.resize(target, Image.Resampling.LANCZOS)
    path = destination / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # COLMAP reads focal length, location and orientation from the photo's EXIF.
    gray.save(path, "JPEG", quality=97, exif=exif)
    return size


def _can_reduce(image: Image.Image, exif: bytes) -> bool:
    if image.format not in ("JPEG", "MPO") or image.mode not in ("L", "RGB") or len(exif) > _MAX_EXIF_BYTES:
        return False
    try:
        # This tag gives a focal length in original pixels, wrong for a small copy.
        return _FOCAL_PLANE_X_RESOLUTION not in image.getexif().get_ifd(_EXIF_IFD)
    except Exception:
        return False


def restore_colmap_photo_pixels(scan_dir: Path, groups: dict[str, list[str]]) -> None:
    """Put cameras and keypoints read from reduced photos back in original pixels.

    Only the exact reduced size is converted. Any other mismatch is left for
    ``verify_colmap_image_intake`` to reject.
    """
    originals = {
        name: tuple(int(dimension) for dimension in resolution.split("x"))
        for resolution, names in groups.items() for name in names
    }
    if all(_reduced_size(*size) == size for size in originals.values()):
        return
    import numpy as np

    database = scan_dir / "database.db"
    if database.is_symlink():
        raise ValueError("COLMAP database must not be a symbolic link")
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)
        try:
            with connection:
                cameras = {}
                for image_id, name, camera_id, *size in connection.execute(
                    "SELECT images.image_id, images.name, cameras.camera_id, cameras.width, cameras.height "
                    "FROM images JOIN cameras ON images.camera_id = cameras.camera_id"
                ).fetchall():
                    original, reduced = originals.get(name), tuple(size)
                    if original is None or reduced == original or reduced != _reduced_size(*original):
                        continue
                    cameras[camera_id] = original, reduced
                    row = connection.execute(
                        "SELECT cols, data FROM keypoints WHERE image_id = ?", (image_id,)
                    ).fetchone()
                    if row is None or not row[1]:
                        continue
                    if row[0] != 6:
                        raise ValueError(f"Unexpected COLMAP keypoint format: {name}")
                    # Columns are x, y and a 2x2 shape whose columns scale the same way.
                    scale = np.tile(np.divide(original, reduced, dtype="<f4"), 3)
                    keypoints = np.frombuffer(row[1], dtype="<f4").reshape(-1, 6) * scale
                    connection.execute(
                        "UPDATE keypoints SET data = ? WHERE image_id = ?", (keypoints.tobytes(), image_id)
                    )
                for camera_id, (original, reduced) in cameras.items():
                    model, params = connection.execute(
                        "SELECT model, params FROM cameras WHERE camera_id = ?", (camera_id,)
                    ).fetchone()
                    if model != _SIMPLE_RADIAL or len(params) != 32:
                        raise ValueError("Unexpected COLMAP camera model")
                    focal, _, _, distortion = struct.unpack("<4d", params)
                    width, height = original
                    connection.execute(
                        "UPDATE cameras SET width = ?, height = ?, params = ? WHERE camera_id = ?",
                        (width, height, struct.pack(
                            "<4d", focal * max(original) / max(reduced), width / 2, height / 2, distortion,
                        ), camera_id),
                    )
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise ValueError("Unable to restore COLMAP photo pixels") from error


def verify_colmap_image_intake(
    scan_dir: Path, groups: dict[str, list[str]]
) -> ColmapIntakeReport:
    """Reject native exit-zero skips before matching or expensive reconstruction."""
    expected = {name for names in groups.values() for name in names}
    database = scan_dir / "database.db"
    if database.is_symlink():
        raise ValueError("COLMAP database must not be a symbolic link")
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            rows = connection.execute("SELECT name, camera_id FROM images").fetchall()
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise ValueError("Unable to verify COLMAP image intake") from error
    imported = {name for name, _ in rows}
    missing, unexpected = sorted(expected - imported), sorted(imported - expected)
    if missing or unexpected or len(rows) != len(expected):
        raise ValueError(
            f"COLMAP image intake mismatch: missing {missing[:8]}, unexpected {unexpected[:8]} "
            f"({len(imported)}/{len(expected)} imported)"
        )
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            camera_rows = connection.execute(
                "SELECT images.name, cameras.width, cameras.height FROM images "
                "JOIN cameras ON images.camera_id = cameras.camera_id"
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise ValueError("Unable to verify COLMAP input camera dimensions") from error
    expected_dimensions = {
        name: tuple(int(dimension) for dimension in resolution.split("x"))
        for resolution, names in groups.items() for name in names
    }
    if len(camera_rows) != len(expected) or any(
        expected_dimensions[name] != (width, height) for name, width, height in camera_rows
    ):
        raise ValueError("COLMAP camera dimensions do not match the decoded inputs")
    return {
        "schema_version": "1.0",
        "status": "imported",
        "input_image_count": len(expected),
        "imported_image_count": len(rows),
        "camera_count": len({camera for _, camera in rows}),
        "resolution_groups": {key: len(names) for key, names in groups.items()},
    }


def _write_intake_report(scan_dir: Path, report: ColmapIntakeReport) -> None:
    destination = scan_dir / "metadata" / "colmap_intake.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(report, file, indent=2, sort_keys=True)
            file.write("\n")
            file.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


@guarded('COLMAP dense reconstruction')
def run_colmap_dense_pipeline(
    scan_dir: Path,
    config: ColmapConfig | None = None,
    *,
    after_undistort: Callable[[], None] | None = None,
) -> Path:
    """Straighten the photos, then unless turned off compute and fuse COLMAP's depth."""
    config = config or ColmapConfig()
    scan_dir = scan_dir.resolve()
    prepare_colmap_output_directories(scan_dir)

    for index, command in enumerate(build_colmap_dense_commands(scan_dir, config)):
        run_command(command)
        if index == 0 and after_undistort is not None:
            after_undistort()

    if not config.dense_stereo:
        return export_sparse_point_cloud(scan_dir, config)
    return scan_dir / "dense" / "fused.ply"


@guarded('COLMAP depth and fusion')
def run_colmap_stereo_fusion(scan_dir: Path, config: ColmapConfig) -> Path:
    """Compute and fuse COLMAP's depth for photos that are already straightened."""
    scan_dir = scan_dir.resolve()
    for command in build_colmap_dense_commands(scan_dir, replace(config, dense_stereo=True))[1:]:
        run_command(command)
    return scan_dir / "dense" / "fused.ply"


@guarded('COLMAP sparse export')
def export_sparse_point_cloud(scan_dir: Path, config: ColmapConfig | None = None) -> Path:
    """Export the sparse COLMAP model to a PLY point cloud."""
    config = config or ColmapConfig()
    scan_dir = scan_dir.resolve()
    sparse_model = scan_dir / "sparse" / "0"
    output_path = scan_dir / "sparse" / "sparse_points.ply"

    run_command(
        [
            config.executable,
            "model_converter",
            "--input_path",
            str(sparse_model),
            "--output_path",
            str(output_path),
            "--output_type",
            "PLY",
        ]
    )

    return output_path


@guarded('COLMAP reconstruction')
def run_colmap_pipeline(
    scan_dir: Path,
    config: ColmapConfig | None = None,
    *,
    include_dense: bool = True,
    after_undistort: Callable[[], None] | None = None,
    record: RecordStep = lambda name, values: None,
) -> Path:
    """Run COLMAP and return the most complete output path produced."""
    run_colmap_sparse_pipeline(scan_dir, config, record=record)

    if include_dense:
        return run_colmap_dense_pipeline(
            scan_dir,
            config,
            after_undistort=after_undistort,
        )

    return export_sparse_point_cloud(scan_dir, config)
