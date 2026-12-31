"""Straighten and shrink capture photos the way COLMAP's image_undistorter does.

COLMAP spends most of that step in a slow resize. This does the same arithmetic
(bilinear warp at the photo's own size, then a Lanczos-3 resize) and gives the same
pixel values, bar the odd rounding.
COLMAP still decides every camera: it writes dense/sparse first, and this fills
in dense/images. A photo this cannot reproduce faithfully is left out, before any
work is spent on it where possible, and the caller gives just those to COLMAP.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import struct
import sys

import numpy as np
from PIL import Image, JpegImagePlugin

from app.mask_undistorter import (
    ColmapCamera, MaskCameraAssociation, MaskUndistortionError, associate_mask_cameras,
)


# Exit code for a full or read-only disk, where COLMAP could not save photos either.
CANNOT_SAVE = 74
# COLMAP camera model ids, and how many parameters each stores.
_MODELS = {1: ("PINHOLE", 4), 2: ("SIMPLE_RADIAL", 4)}
# Rows warped at a time.
_STRIP_ROWS = 8
# Most memory each photo pixel needs at once, and what all workers together may use.
_BYTES_PER_PIXEL, _MEMORY_LIMIT = 24, 4 * 1024 ** 3


class PhotoSaveError(RuntimeError):
    """Raised when a prepared photo cannot be written."""


def read_model(path: Path) -> tuple[dict[int, ColmapCamera], dict[str, int]]:
    """Read cameras, and each photo's camera in COLMAP's order, from a binary model."""
    data = (path / "cameras.bin").read_bytes()
    (count,), offset = struct.unpack_from("<Q", data), 8
    cameras: dict[int, ColmapCamera] = {}
    for _ in range(count):
        camera_id, model_id, width, height = struct.unpack_from("<iiQQ", data, offset)
        if model_id not in _MODELS:
            raise MaskUndistortionError(f"Unsupported COLMAP camera model id: {model_id}")
        model, size = _MODELS[model_id]
        params = struct.unpack_from(f"<{size}d", data, offset + 24)
        offset += 24 + 8 * size
        cameras[camera_id] = ColmapCamera(camera_id, model, width, height, params)
    data = (path / "images.bin").read_bytes()
    (count,), offset = struct.unpack_from("<Q", data), 8
    images: dict[str, int] = {}
    for _ in range(count):
        # Image id, rotation and translation (60 bytes), camera id, name, 2D points.
        (camera_id,) = struct.unpack_from("<i", data, offset + 60)
        end = data.index(b"\0", offset + 64)
        images[data[offset + 64:end].decode()] = camera_id
        (points,) = struct.unpack_from("<Q", data, end + 1)
        offset = end + 9 + 24 * points
    if offset != len(data) or not images:
        raise MaskUndistortionError(f"Unexpected COLMAP image records in {path}")
    return cameras, images


def check_cameras(source: ColmapCamera, target: ColmapCamera) -> None:
    """Refuse cameras this cannot reproduce COLMAP's own result for."""
    if source.model != "SIMPLE_RADIAL" or target.model != "PINHOLE":
        raise MaskUndistortionError(f"unsupported camera models: {source.model}, {target.model}")
    if target.width > source.width or target.height > source.height:
        raise MaskUndistortionError("COLMAP enlarges this photo, with a different filter")


def straighten(bands: list[np.ndarray], source: ColmapCamera, target: ColmapCamera) -> np.ndarray:
    """Warp 8-bit bands at the photo's own size, then shrink them, rounding where COLMAP does."""
    width, height = source.width, source.height
    focal, center_x, center_y, radial = source.params
    target_fx, target_fy, target_cx, target_cy = target.params
    scale_x, scale_y = width / target.width, height / target.height
    # Column x and row y of the straightened photo come from this position in the original:
    #   x: focal*u*(1 + radial*(u*u + v*v)) + center_x, and the same for y with u and v swapped.
    # Splitting off the parts that depend on only one of u and v leaves little work per pixel.
    u = (np.arange(width) + 0.5 - target_cx * scale_x) / (target_fx * scale_x)
    v = ((np.arange(height) + 0.5 - target_cy * scale_y) / (target_fy * scale_y))[:, None]
    # Half a pixel less, to count from the center of the first pixel.
    x_column, x_bend = focal * u * (1 + radial * u * u) + (center_x - 0.5), focal * radial * u
    y_row, y_bend = focal * v * (1 + radial * v * v) + (center_y - 0.5), focal * radial * v
    warped = [np.empty((height, width), np.float32) for _ in bands]
    pixels = [band.ravel() for band in bands]
    # Each blend of four neighbors reuses the same small buffers, to stay in the processor's cache.
    shape = _STRIP_ROWS, width
    doubles = [np.empty(shape) for _ in range(4)]
    singles = [np.empty(shape, np.float32) for _ in range(4)]
    corners = [np.empty(shape, np.uint8) for _ in range(4)]
    first = np.empty(shape, np.intp)
    for top in range(0, height, _STRIP_ROWS):
        rows = slice(top, min(top + _STRIP_ROWS, height))
        count = rows.stop - top
        x, y, left, above = (buffer[:count] for buffer in doubles)
        across, down, upper, lower = (buffer[:count] for buffer in singles)
        np.multiply(x_bend, v[rows] ** 2, out=x)
        x += x_column
        np.multiply(y_bend[rows], u * u, out=y)
        y += y_row[rows]
        np.floor(x, out=left)
        np.floor(y, out=above)
        outside = None
        if left.min() < 0 or left.max() > width - 2 or above.min() < 0 or above.max() > height - 2:
            outside = (left < 0) | (left > width - 2) | (above < 0) | (above > height - 2)
            left[outside] = above[outside] = 0
        x -= left
        y -= above
        across[...], down[...] = x, y
        above *= width
        above += left
        first[:count] = above
        for band, result in zip(pixels, warped):
            for corner, step in zip(corners, (0, 1, width, width + 1)):
                band[step:].take(first[:count], out=corner[:count], mode="clip")
            upper_left, upper_right, lower_left, lower_right = (corner[:count] for corner in corners)
            np.subtract(upper_right, upper_left, out=upper, dtype=np.float32)
            upper *= across
            upper += upper_left
            np.subtract(lower_right, lower_left, out=lower, dtype=np.float32)
            lower *= across
            lower += lower_left
            lower -= upper
            lower *= down
            lower += upper
            if outside is not None:
                lower[outside] = 0
            np.rint(lower, out=result[rows])
    shrunk = []
    while warped:
        band = Image.fromarray(warped.pop(0)).resize((target.width, target.height), Image.Resampling.LANCZOS)
        shrunk.append(np.rint(np.asarray(band)).clip(0, 255).astype(np.uint8))
    return np.dstack(shrunk if len(shrunk) == 3 else shrunk * 3)


def undistort_photo(photo: Path, camera: MaskCameraAssociation) -> bytes:
    """Return the straightened JPEG, or raise before decoding a photo COLMAP must handle."""
    source, target = camera.source, camera.target
    check_cameras(source, target)
    with Image.open(photo) as image:
        if image.size != (source.width, source.height):
            raise MaskUndistortionError("photo size does not match its camera")
        # COLMAP names the format after the file, and reads 16-bit, palette and
        # four-color photos differently from Pillow.
        gray = image.mode == "L"
        sampling = 2 if gray else JpegImagePlugin.get_sampling(image)
        if (image.format not in ("JPEG", "MPO") or photo.suffix.lower() not in (".jpg", ".jpeg")
                or not (gray or image.mode == "RGB") or sampling < 0):
            raise MaskUndistortionError(f"unsupported photo format: {image.format} {image.mode}")
        exif = image.info.get("exif", b"")
        bands = [np.asarray(band) for band in image.split()]
    output = BytesIO()
    # Quality 100 and the photo's own color detail match the files COLMAP writes.
    Image.fromarray(straighten(bands, source, target)).save(
        output, format="JPEG", quality=100, subsampling=sampling, exif=exif)
    return output.getvalue()


def undistort_photos(image_dir: Path, sparse_dir: Path, dense_dir: Path, workers: int) -> dict[str, str]:
    """Fill dense/images for the cameras COLMAP wrote; return why any photo was left out."""
    source_cameras, source_images = read_model(sparse_dir)
    target_cameras, target_images = read_model(dense_dir / "sparse")
    cameras = associate_mask_cameras(source_cameras, source_images, target_cameras, target_images)
    largest = max(camera.source.width * camera.source.height for camera in cameras.values())
    workers = max(1, min(workers, _MEMORY_LIMIT // (largest * _BYTES_PER_PIXEL)))

    def prepare(name: str) -> str | None:
        try:
            data = undistort_photo(image_dir / name, cameras[name])
        except Exception as error:  # One bad photo must not cost the others.
            return f"{type(error).__name__}: {error}"
        output = dense_dir / "images" / name
        # A photo is either complete or absent, even if this process is killed.
        partial = output.with_name(output.name + ".part")
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            partial.write_bytes(data)
            partial.replace(output)
        except OSError as error:
            raise PhotoSaveError(f"Could not save prepared photo {name}: {error}") from error
        return None

    with ThreadPoolExecutor(workers) as pool:
        # Failing to save cancels the rest: no other photo could be saved either.
        results = pool.map(prepare, cameras)
        return {name: reason for name, reason in zip(cameras, results) if reason is not None}


def missing_photos(dense_dir: Path) -> list[str]:
    """Photos COLMAP wrote a camera for that are not in dense/images yet."""
    return [name for name in read_model(dense_dir / "sparse")[1] if not (dense_dir / "images" / name).is_file()]


def write_photo_lists(dense_dir: Path) -> None:
    """Write COLMAP's two lists of prepared photos, which it wrote before they existed."""
    names = [name for name in read_model(dense_dir / "sparse")[1] if (dense_dir / "images" / name).is_file()]
    (dense_dir / "stereo/fusion.cfg").write_text("".join(f"{name}\n" for name in names))
    (dense_dir / "stereo/patch-match.cfg").write_text(
        "".join(f"{name}\n__auto__, 20\n" for name in names))


def main() -> int:
    try:
        left_out = undistort_photos(*map(Path, sys.argv[1:4]), int(sys.argv[4]))
    except PhotoSaveError as error:
        print(error)
        return CANNOT_SAVE
    for name, reason in left_out.items():
        print(f"Left for COLMAP: {name}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
