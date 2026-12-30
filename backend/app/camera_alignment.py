"""Work out where each photo was taken, starting from where the phone says it was.

COLMAP normally adds photos one at a time and keeps correcting all of them. When the
phone's positions fit the matched photo details, COLMAP only has to refine them. Any
doubt, before or after, leads to the normal way, so a poor start costs time, not quality.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
from time import perf_counter
from typing import Callable, Protocol

import numpy as np

from app.phone_positions import PhonePosition, load_phone_positions

# Everything that starts from the phone's positions must finish within this, which
# leaves the normal way most of the shortest time limit (30 minutes).
PHONE_LIMIT_SECONDS = 300
# COLMAP ignores photo pairs with fewer verified matches, and its last step crashes
# on a starting photo that has no other pairs.
_MINIMUM_MATCHES = 15
_MATCHES_PER_PAIR = 32
_PAIR_ID_BASE = 2147483647
_SIMPLE_RADIAL = 2  # COLMAP's default camera model: focal, center x, center y, distortion.

# A pair of photos fits when most of its matches lie this close to where the two
# cameras say they should. The start needs only what the first step can still correct.
# On three real captures the phone's own positions fit 99.9% of pairs, and 60 to 83%
# after a simulated tracking restart.
_START_TOLERANCE_DEGREES = 3.0
_START_PAIRS = 0.95
# Good models fit 99% of pairs and at least 84% of the matches of their worst photo,
# across three real captures and thinned-out versions of them. Two kinds of bad model
# align every photo with a normal reprojection error, so those numbers prove nothing:
# half of the photos out of place, which fits 54% of pairs, and a few photos hanging on
# by weak matches, where the worst photo fits at most 64%.
_RESULT_TOLERANCE_DEGREES = 0.15
_RESULT_PAIRS = 0.98
_RESULT_WORST_PHOTO = 0.75
_RESULT_PHOTOS = 0.95  # Of those with matches.
_RESULT_ERROR_PIXELS = 1.6  # Real captures: 0.8 to 1.3.


class _Execute(Protocol):
    def __call__(self, phase: str, command: list[str], *, limit_seconds: float | None = None) -> None: ...


class _PhoneStartRejected(ValueError):
    """The phone's positions, or the cameras made from them, are not good enough."""


@dataclass(frozen=True)
class _Camera:
    rotation: np.ndarray  # World to camera.
    translation: np.ndarray
    focal_length: float
    center: tuple[float, float]
    distortion: float


@dataclass(frozen=True)
class _Matches:
    """An even sample of the verified matches between photos."""

    photos: list[str]  # Every photo COLMAP can place at all.
    pairs: np.ndarray  # Positions in ``photos`` of each pair's two photos.
    counts: np.ndarray  # Matches sampled from each pair.
    pixels: np.ndarray  # For each match, its x and y in both photos.


def align_cameras(
    scan_dir: Path, mapper: list[str], fewer_corrections: list[str], execute: _Execute, *,
    minimum_photos: int, aligned_photos: Callable[[], int], record: Callable[[dict[str, object]], object],
) -> None:
    """Leave the camera model in ``sparse/0``, and record which way made it and why.

    ``mapper`` is COLMAP's normal command and ``fewer_corrections`` its faster options.
    ``aligned_photos`` counts the photos in ``sparse/0``, or raises ``ValueError`` without
    a model. The caller still has to check that at least ``minimum_photos`` aligned.
    """
    final = scan_dir / "sparse" / "0"
    report: dict[str, object] = {"method": "phone_positions"}
    started = perf_counter()
    try:
        # Made elsewhere, so a rejected model never gets in the way of the normal one.
        with tempfile.TemporaryDirectory(dir=scan_dir, prefix=".phone-start.", ignore_cleanup_errors=True) as work:
            os.replace(_align_from_phone(scan_dir, mapper, execute, minimum_photos, report, Path(work), started), final)
        record({**report, "elapsed_seconds": perf_counter() - started})
        return
    except Exception as error:
        # Whatever went wrong, the normal way does not depend on it. If the whole job
        # is out of time, its first command says so.
        report.update(method="photos_alone", phone_positions_not_used=str(error) or repr(error),
                      phone_positions_seconds=perf_counter() - started)
    record(report)
    failure = None
    try:
        execute("mapping", mapper + fewer_corrections)
        aligned = aligned_photos()
    except (RuntimeError, ValueError) as error:
        aligned, failure = 0, error
    if aligned >= minimum_photos:
        return
    # Correcting the cameras less often can lose photos, so try once at COLMAP's own pace.
    report.update(method="photos_alone_default_refinement", first_try_photos=aligned)
    record(report)
    with tempfile.TemporaryDirectory(dir=scan_dir, prefix=".mapping-retry.", ignore_cleanup_errors=True) as work:
        retry = list(mapper)
        retry[retry.index("--output_path") + 1] = work
        try:
            execute("mapping-retry", retry)
            retried = _registered_photos(Path(work) / "0")
        except RuntimeError:
            retried = 0
        if retried > aligned:
            shutil.rmtree(final, ignore_errors=True)
            os.replace(Path(work) / "0", final)
    record({**report, "second_try_photos": retried})
    if failure is not None and not retried:
        raise failure


def _align_from_phone(
    scan_dir: Path, mapper: list[str], execute: _Execute, minimum_photos: int,
    report: dict[str, object], work: Path, started: float,
) -> Path:
    positions = load_phone_positions(scan_dir)
    database = scan_dir / "database.db"
    matches = _read_matches(database)
    starting = positions.keys() & set(matches.photos)
    if len(starting) < minimum_photos:
        raise _PhoneStartRejected(f"only {len(starting)} photos have both a phone position and matches")
    names = ("start", "points", "cameras", "new-points", "refined", "no-photos")
    start, points, cameras, new_points, refined, no_photos = folders = [work / name for name in names]
    for folder in folders:
        folder.mkdir()
    fitting, _ = _fit(matches, _write_starting_model(database, positions, starting, start), _START_TOLERANCE_DEGREES)
    report["phone_positions_pairs_fitting"] = round(fitting, 4)
    if fitting < _START_PAIRS:
        raise _PhoneStartRejected(f"the phone positions fit only {fitting:.0%} of the matched photo pairs")

    def step(phase: str, command: str, source: Path, output: Path, options: dict[str, object]) -> None:
        # Without photos, COLMAP skips coloring the points, which nothing later uses and
        # point_triangulator would otherwise do by opening every photo at full size.
        inputs = [] if command == "bundle_adjuster" else [
            "--database_path", str(database), "--image_path", str(no_photos),
            "--Mapper.num_threads", "4", "--Mapper.extract_colors", "0"]
        execute(f"mapping-phone-{phase}", [
            mapper[0], command, *inputs, "--input_path", str(source), "--output_path", str(output),
            *(text for name, value in options.items() for text in (f"--{name}", str(value)))],
            limit_seconds=max(1, PHONE_LIMIT_SECONDS - (perf_counter() - started)))

    # Every option below was chosen on three real captures. Points only need to be good
    # enough for the next step here, so these two steps settle for few corrections.
    brief = {"Mapper.ba_global_max_refinements": 1, "Mapper.ba_global_max_num_iterations": 3}
    step("points", "point_triangulator", start, points, {
        **brief, **_angles(_START_TOLERANCE_DEGREES), "Mapper.filter_max_reproj_error": 60,
        "Mapper.tri_merge_max_reproj_error": 60, "Mapper.tri_complete_max_reproj_error": 60})
    step("cameras", "bundle_adjuster", points, cameras, {"BundleAdjustmentCeres.function_tolerance": 1e-3})
    # The loose first points join details that do not belong together, so make them again.
    step("new-points", "point_triangulator", cameras, new_points, {**brief, **_angles(0.07)})
    # The normal mapper: also adds photos the phone had no position for.
    step("refine", "mapper", new_points, refined, {
        "Mapper.multiple_models": 0, "Mapper.ba_global_max_refinements": 2,
        "Mapper.ba_global_function_tolerance": 1e-5})
    _check_result(matches, refined, minimum_photos, report)
    return refined


def _angles(degrees: float) -> dict[str, object]:
    return {"Mapper.tri_create_max_angle_error": degrees, "Mapper.tri_continue_max_angle_error": degrees}


def _check_result(matches: _Matches, model: Path, minimum_photos: int, report: dict[str, object]) -> None:
    cameras = _read_cameras(model)
    points, error = _read_points(model)
    fitting, worst = _fit(matches, cameras, _RESULT_TOLERANCE_DEGREES)
    report.update(photos=len(cameras), points=points, reprojection_error_pixels=round(error, 4),
                  pairs_fitting=round(fitting, 4), worst_photo_fitting=round(worst, 4))
    if len(cameras) < max(minimum_photos, math.ceil(len(matches.photos) * _RESULT_PHOTOS)):
        raise _PhoneStartRejected(f"only {len(cameras)} of {len(matches.photos)} matched photos aligned")
    if not (fitting >= _RESULT_PAIRS and worst >= _RESULT_WORST_PHOTO and error <= _RESULT_ERROR_PIXELS):
        raise _PhoneStartRejected("the resulting cameras do not fit the photos well enough")


def _registered_photos(model: Path) -> int:
    try:
        with (model / "images.bin").open("rb") as file:
            return struct.unpack("<Q", file.read(8))[0]
    except (OSError, struct.error):
        return 0


def _read_matches(database: Path) -> _Matches:
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        names = dict(connection.execute("SELECT image_id, name FROM images"))
        keypoints = {
            image: np.frombuffer(data, "<f4").reshape(rows, columns)[:, :2]
            for image, rows, columns, data in connection.execute(
                "SELECT image_id, rows, cols, data FROM keypoints WHERE rows > 0")}
        pairs, pixels = [], []
        for pair, data in connection.execute(
                "SELECT pair_id, data FROM two_view_geometries WHERE rows >= ?", (_MINIMUM_MATCHES,)):
            indexes = np.frombuffer(data, "<u4").reshape(-1, 2)
            indexes = indexes[::max(1, len(indexes) // _MATCHES_PER_PAIR)]
            first, second = divmod(pair, _PAIR_ID_BASE)
            pairs.append((first, second))
            pixels.append(np.stack([keypoints[first][indexes[:, 0]], keypoints[second][indexes[:, 1]]], axis=1))
    finally:
        connection.close()
    if not pairs:
        raise _PhoneStartRejected("no photos match each other")
    images, positions = np.unique(np.array(pairs), return_inverse=True)
    return _Matches([names[image] for image in images.tolist()], positions.reshape(-1, 2),
                    np.array([len(sample) for sample in pixels]), np.concatenate(pixels).astype(float))


def _write_starting_model(
    database: Path, positions: dict[str, PhonePosition], photos: set[str], folder: Path,
) -> dict[str, _Camera]:
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        images = [row for row in connection.execute("SELECT image_id, name, camera_id FROM images")
                  if row[1] in photos]
        lenses = connection.execute("SELECT camera_id, model, width, height FROM cameras").fetchall()
    finally:
        connection.close()
    used = {camera for _, _, camera in images}
    focal_lengths, sizes = {}, {}
    for camera, model, width, height in lenses:
        if camera not in used:
            continue
        if model != _SIMPLE_RADIAL:
            raise _PhoneStartRejected("the photos use an unexpected camera model")
        focal_lengths[camera] = float(np.median([positions[name].focal_length for _, name, used_camera in images
                                                 if used_camera == camera]))
        sizes[camera] = width, height
    # COLMAP's own models have "up" near -Y because they copy the first photo's axes.
    # The phone's +Y is up; turning it over keeps later steps seeing the usual kind of model.
    world = np.diag([1.0, -1.0, -1.0])
    cameras = {}
    lines = []
    for image, name, camera in images:
        rotation = positions[name].rotation @ world
        translation = -positions[name].rotation @ positions[name].center
        width, height = sizes[camera]
        cameras[name] = _Camera(rotation, translation, focal_lengths[camera], (width / 2, height / 2), 0.0)
        pose = " ".join(repr(float(value)) for value in (*_quaternion(rotation), *translation))
        lines.append(f"{image} {pose} {camera} {name}\n\n")
    (folder / "cameras.txt").write_text("".join(
        f"{camera} SIMPLE_RADIAL {width} {height} {focal_lengths[camera]!r} {width / 2} {height / 2} 0\n"
        for camera, (width, height) in sizes.items()))
    (folder / "images.txt").write_text("".join(lines), encoding="utf-8")
    (folder / "points3D.txt").write_text("")
    return cameras


def _quaternion(rotation: np.ndarray) -> np.ndarray:
    """COLMAP's (w, x, y, z) for a rotation, by Bar-Itzhack's method, safe at any angle."""
    (xx, xy, xz), (yx, yy, yz), (zx, zy, zz) = rotation
    values, vectors = np.linalg.eigh(np.array([
        [xx - yy - zz, xy + yx, xz + zx, zy - yz],
        [xy + yx, yy - xx - zz, yz + zy, xz - zx],
        [xz + zx, yz + zy, zz - xx - yy, yx - xy],
        [zy - yz, xz - zx, yx - xy, xx + yy + zz]]))
    x, y, z, w = vectors[:, np.argmax(values)]
    return np.array([w, x, y, z])


def _read_cameras(model: Path) -> dict[str, _Camera]:
    data = (model / "cameras.bin").read_bytes()
    (count,), offset, lenses = struct.unpack_from("<Q", data), 8, {}
    for _ in range(count):
        camera, kind = struct.unpack_from("<ii", data, offset)
        if kind != _SIMPLE_RADIAL:
            raise _PhoneStartRejected("the photos use an unexpected camera model")
        lenses[camera] = struct.unpack_from("<4d", data, offset + 24)
        offset += 56
    data = (model / "images.bin").read_bytes()
    (count,), offset, cameras = struct.unpack_from("<Q", data), 8, {}
    for _ in range(count):
        w, x, y, z, *translation = struct.unpack_from("<7d", data, offset + 4)
        focal_length, center_x, center_y, distortion = lenses[struct.unpack_from("<i", data, offset + 60)[0]]
        end = data.index(b"\0", offset + 64)
        rotation = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])
        cameras[data[offset + 64:end].decode()] = _Camera(
            rotation, np.array(translation), focal_length, (center_x, center_y), distortion)
        offset = end + 9 + 24 * struct.unpack_from("<Q", data, end + 1)[0]
    return cameras


def _read_points(model: Path) -> tuple[int, float]:
    """Number of 3D points and their mean reprojection error, as COLMAP reports them."""
    data = (model / "points3D.bin").read_bytes()
    (count,), offset, total = struct.unpack_from("<Q", data), 8, 0.0
    for _ in range(count):
        error, track = struct.unpack_from("<dQ", data, offset + 35)
        total += error
        offset += 51 + 8 * track
    return count, total / count if count else math.inf


def _fit(matches: _Matches, cameras: dict[str, _Camera], tolerance_degrees: float) -> tuple[float, float]:
    """How well cameras explain the matches, whatever 3D points COLMAP kept.

    Returns the share of photo pairs with most matches in tolerance, and the average
    share of matches in tolerance for the worst photo. Points alone cannot show that
    half of the photos are out of place: each half still fits its own points.
    """
    known = np.array([name in cameras for name in matches.photos])[matches.pairs].all(axis=1)
    if not known.any():
        return 0.0, 0.0
    somewhere = next(iter(cameras.values()))  # Stands in for unplaced photos; their pairs are left out.
    placed = [cameras.get(name, somewhere) for name in matches.photos]
    rotations = np.array([camera.rotation for camera in placed])
    translations = np.array([camera.translation for camera in placed])
    lenses = np.array([(*camera.center, camera.focal_length, camera.distortion) for camera in placed])
    first, second = matches.pairs.T
    turns = rotations[second] @ rotations[first].transpose(0, 2, 1)
    moves = translations[second] - np.einsum("nij,nj->ni", turns, translations[first])
    pair_of_match = np.repeat(np.arange(len(first)), matches.counts)
    essential = np.cross(moves[:, :, None], turns, axis=1)[pair_of_match]

    def rays(side: int) -> np.ndarray:
        center, focal_length, distortion = np.split(lenses[matches.pairs[pair_of_match, side]], (2, 3), axis=1)
        distorted = plane = (matches.pixels[:, side] - center) / focal_length
        for _ in range(8):
            plane = distorted / (1 + distortion * (plane**2).sum(axis=1, keepdims=True))
        return np.column_stack([plane, np.ones(len(plane))])

    # Distance of each match from the line it must lie on, seen from both photos.
    seen, other = rays(0), rays(1)
    lines = np.einsum("nij,nj->ni", essential, seen)
    back = np.einsum("nji,nj->ni", essential, other)
    size = np.sqrt((lines[:, :2]**2).sum(axis=1) + (back[:, :2]**2).sum(axis=1))
    # Not "<=": two cameras in exactly the same place explain nothing.
    fits = np.abs((other * lines).sum(axis=1)) < math.radians(tolerance_degrees) * size
    shares = np.bincount(pair_of_match, fits, len(first)) / matches.counts
    pairs, ends = shares[known], matches.pairs[known].ravel()
    per_photo = np.bincount(ends, np.repeat(pairs, 2))[np.unique(ends)] / np.unique(ends, return_counts=True)[1]
    return float(np.mean(pairs > 0.5)), float(per_photo.min())
