"""Write a COLMAP model's cameras and photo poses as text without running COLMAP.

COLMAP's own text export also lists every feature point of every photo. That is
nearly all of the file, takes seconds to write and read back, and nobody here uses it.
"""

from __future__ import annotations

from pathlib import Path
import struct

import numpy as np


# COLMAP camera model ids, and how many parameters each stores.
_MODELS = {1: ("PINHOLE", 4), 2: ("SIMPLE_RADIAL", 4)}
_CAMERA = struct.Struct("<IiQQ")
# Image id, rotation, translation, camera id.
_IMAGE = struct.Struct("<I7dI")


def write_text_model(source: Path, output: Path) -> bool:
    """Write cameras.txt and images.txt with empty point lines, or nothing.

    Returns False for a missing, damaged, or unusual model, so the caller can
    ask COLMAP and report exactly what COLMAP makes of it.
    """
    try:
        cameras = _camera_lines((source / "cameras.bin").read_bytes())
        images = _image_lines((source / "images.bin").read_bytes(), cameras)
    except (OSError, ValueError, KeyError, struct.error):
        return False
    (output / "cameras.txt").write_text("".join(cameras.values()), encoding="utf-8")
    (output / "images.txt").write_text("".join(images.values()), encoding="utf-8")
    return True


def _camera_lines(data: bytes) -> dict[int, str]:
    (count,), offset = struct.unpack_from("<Q", data), 8
    lines = {}
    for _ in range(count):
        camera_id, model_id, width, height = _CAMERA.unpack_from(data, offset)
        model, size = _MODELS[model_id]
        params = struct.unpack_from(f"<{size}d", data, offset + _CAMERA.size)
        offset += _CAMERA.size + 8 * size
        # repr() of a float reads back as exactly the same float.
        lines[camera_id] = " ".join([str(camera_id), model, str(width), str(height), *map(repr, params)]) + "\n"
    if offset != len(data) or len(lines) != count:
        raise ValueError("Unexpected camera records")
    return lines


def _image_lines(data: bytes, cameras: dict[int, str]) -> dict[int, str]:
    (count,), offset = struct.unpack_from("<Q", data), 8
    lines = {}
    for _ in range(count):
        image_id, *pose, camera_id = _IMAGE.unpack_from(data, offset)
        end = data.index(b"\0", offset + _IMAGE.size)
        name = data[offset + _IMAGE.size:end].decode()
        if name.split() != [name] or camera_id not in cameras:
            raise ValueError("Unusual photo name, or a camera that does not exist")
        (points,) = struct.unpack_from("<Q", data, end + 1)
        # Each point is x, y and a 3D point id, eight bytes each.
        if end + 9 + 24 * points > len(data):
            raise ValueError("The feature points are cut short")
        coordinates = np.frombuffer(data, "<f8", 3 * points, end + 9).reshape(-1, 3)[:, :2]
        if not np.isfinite(coordinates).all():
            raise ValueError("Feature points must be finite")
        offset = end + 9 + 24 * points
        lines[image_id] = " ".join([str(image_id), *map(repr, pose), str(camera_id), name]) + "\n\n"
    if offset != len(data) or len(lines) != count:
        raise ValueError("Unexpected photo records")
    return lines
