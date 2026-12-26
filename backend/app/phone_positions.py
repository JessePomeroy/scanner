"""Where the phone itself says each photo was taken, checked before anything relies on it."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np

# Camera alignment needs 80% of the photos too, so fewer positions cannot help it.
MINIMUM_PHOTO_SHARE = 0.8
# Half of the photos must be further than this from the middle of the camera path.
# Below it the phone stood still or its tracking was stuck.
MINIMUM_SPREAD_METERS = 0.05
# The phone reports the camera in the sensor's landscape axes (x right, y up, z
# backwards) but saves photos turned upright. COLMAP uses x right, y down, z forward.
_PHONE_FROM_PHOTO = np.array([[0.0, 1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, -1.0]])


class PhonePositionsError(ValueError):
    """The phone's positions are missing or not good enough to use; says why."""


@dataclass(frozen=True)
class PhonePosition:
    """One photo's camera in COLMAP's axes. ``rotation[2]`` is the viewing direction."""

    rotation: np.ndarray  # World to camera, 3x3.
    center: np.ndarray  # Camera location in the world, in metres.
    focal_length: float  # In pixels of the saved photo.


def load_phone_positions(scan_dir: Path) -> dict[str, PhonePosition]:
    """Read usable positions, keyed by photo name below ``images`` as in COLMAP.

    Photos without a trustworthy position are left out. Raises ``PhonePositionsError``
    when too many are missing or the camera hardly moved, whatever the file contains.
    """
    try:
        frames = json.loads((scan_dir / "metadata" / "frames.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise PhonePositionsError("the photo details could not be read") from error
    if not isinstance(frames, list) or not frames:
        raise PhonePositionsError("the photo details list no photos")
    positions = {}
    for frame in frames:
        if isinstance(frame, dict) and frame.get("tracking_state") == "normal":
            name, position = _photo_name(frame.get("image")), _read_position(frame)
            if name is not None and position is not None:
                positions[name] = position
    if len(positions) < max(3, math.ceil(len(frames) * MINIMUM_PHOTO_SHARE)):
        raise PhonePositionsError(f"only {len(positions)} of {len(frames)} photos have a usable phone position")
    centers = np.array([position.center for position in positions.values()])
    spread = float(np.median(np.linalg.norm(centers - np.median(centers, axis=0), axis=1)))
    if spread < MINIMUM_SPREAD_METERS:
        raise PhonePositionsError(f"the phone positions are only {spread:.3f} m apart")
    return positions


def _photo_name(image: Any) -> str | None:
    if not isinstance(image, str) or not image.startswith("images/"):
        return None
    return PurePosixPath(image).relative_to("images").as_posix()


def _read_position(frame: dict[str, Any]) -> PhonePosition | None:
    transform = _numbers(frame.get("camera_transform"), (4, 4))
    intrinsics = _numbers(frame.get("intrinsics"), (3, 3))
    if transform is None or intrinsics is None or intrinsics[0, 0] <= 0:
        return None
    axes = transform[:3, :3]
    if (np.abs(transform[3] - (0, 0, 0, 1)).max() > 1e-3
            or np.abs(axes @ axes.T - np.eye(3)).max() > 1e-3 or np.linalg.det(axes) < 0):
        return None
    return PhonePosition((axes @ _PHONE_FROM_PHOTO).T, transform[:3, 3], float(intrinsics[0, 0]))


def _numbers(value: Any, shape: tuple[int, int]) -> np.ndarray | None:
    try:
        array = np.array(value)
    except ValueError:  # Rows of different lengths.
        return None
    # The size limit keeps damaged values from overflowing later arithmetic.
    if array.shape != shape or array.dtype.kind not in "if" or not (np.abs(array) < 1e6).all():
        return None
    return array.astype(float)
