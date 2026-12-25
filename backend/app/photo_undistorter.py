"""Straighten and shrink capture photos the way COLMAP's image_undistorter does.

COLMAP spends most of that step in a slow resize. This does the same two steps
(bilinear warp at the photo's own size, then a Lanczos-3 resize) with Pillow.
COLMAP still decides every camera: it writes dense/sparse first, and this fills
in dense/images and the two photo lists. Anything unexpected is an error, so the
caller can fall back to COLMAP; no photo is ever skipped.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import struct
import sys

import numpy as np
from PIL import Image

from app.mask_undistorter import (
    ColmapCamera, MaskCameraAssociation, MaskUndistortionError, associate_mask_cameras,
)


# COLMAP camera model ids, and how many parameters each stores.
_MODELS = {1: ("PINHOLE", 4), 2: ("SIMPLE_RADIAL", 4)}
# The warp is exact at the corners of tiles this wide and bilinear inside them.
_TILE = 48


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


def warp_mesh(source: ColmapCamera, target: ColmapCamera) -> list[tuple]:
    """Tiles mapping a straightened canvas, at the photo's own size, onto the photo."""
    if source.model != "SIMPLE_RADIAL" or target.model != "PINHOLE":
        raise MaskUndistortionError(f"Unsupported camera models: {source.model}, {target.model}")
    focal, center_x, center_y, radial = source.params
    scale_x, scale_y = source.width / target.width, source.height / target.height
    target_fx, target_fy, target_cx, target_cy = target.params
    xs = [*range(0, source.width, _TILE), source.width]
    ys = [*range(0, source.height, _TILE), source.height]
    u, v = np.meshgrid((np.array(xs) - target_cx * scale_x) / (target_fx * scale_x),
                       (np.array(ys) - target_cy * scale_y) / (target_fy * scale_y))
    distortion = 1.0 + radial * (u * u + v * v)
    points = np.dstack([focal * u * distortion + center_x, focal * v * distortion + center_y])
    return [
        ((xs[i], ys[j], xs[i + 1], ys[j + 1]),
         (*points[j, i], *points[j + 1, i], *points[j + 1, i + 1], *points[j, i + 1]))
        for j in range(len(ys) - 1) for i in range(len(xs) - 1)
    ]


def undistort_photo(photo: Path, output: Path, camera: MaskCameraAssociation, mesh: list[tuple]) -> None:
    source, target = camera.source, camera.target
    with Image.open(photo) as image:
        if image.size != (source.width, source.height):
            raise MaskUndistortionError(f"Photo size does not match its camera: {photo.name}")
        exif = image.info.get("exif", b"")
        bands = image.convert("RGB").split()
    straightened = []
    for band in bands:
        # Float bands: Pillow's 8-bit warp rounds down, which darkens the photo.
        warped = band.convert("F").transform(
            band.size, Image.Transform.MESH, mesh, Image.Resampling.BILINEAR)
        resized = np.asarray(warped.resize((target.width, target.height), Image.Resampling.LANCZOS))
        straightened.append(np.rint(resized).clip(0, 255).astype(np.uint8))
    output.parent.mkdir(parents=True, exist_ok=True)
    # Quality 100 matches the files COLMAP writes.
    Image.fromarray(np.dstack(straightened)).save(output, format="JPEG", quality=100, exif=exif)


def undistort_photos(image_dir: Path, sparse_dir: Path, dense_dir: Path, workers: int) -> int:
    """Fill dense/images and the stereo photo lists for the cameras COLMAP wrote."""
    source_cameras, source_images = read_model(sparse_dir)
    target_cameras, target_images = read_model(dense_dir / "sparse")
    cameras = associate_mask_cameras(source_cameras, source_images, target_cameras, target_images)
    meshes = {(camera.source, camera.target): warp_mesh(camera.source, camera.target)
              for camera in cameras.values()}
    with ThreadPoolExecutor(workers) as pool:
        jobs = [pool.submit(undistort_photo, image_dir / name, dense_dir / "images" / name, camera,
                            meshes[camera.source, camera.target]) for name, camera in cameras.items()]
        try:
            for job in jobs:
                job.result()
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
    (dense_dir / "stereo/fusion.cfg").write_text("".join(f"{name}\n" for name in target_images))
    (dense_dir / "stereo/patch-match.cfg").write_text(
        "".join(f"{name}\n__auto__, 20\n" for name in target_images))
    return len(cameras)


if __name__ == "__main__":
    total = undistort_photos(*map(Path, sys.argv[1:4]), int(sys.argv[4]))
    print(f"Straightened {total} photos")
