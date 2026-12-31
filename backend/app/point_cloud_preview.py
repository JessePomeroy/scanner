"""Small point clouds the iPhone app can open.

OpenMVS stores two variable-length lists in every vertex, which the app's PLY
loader rejects. The preview beside the full cloud holds only position and
colour for the points the app would have sampled. The full cloud is never
changed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import mmap
import os
from pathlib import Path
import tempfile

from app.artifacts import ArtifactDescriptor, list_downloadable_artifacts


# PLYPointCloudLoader.defaultMaximumPreviewPoints in the app.
MAXIMUM_PREVIEW_POINTS = 120_000
OPENMVS_CLOUDS = ("openmvs_dense_point_cloud", "openmvs_unscoped_dense_point_cloud")
_MAXIMUM_HEADER_BYTES = 64 * 1024
_SCALAR_BYTES = {
    "char": 1, "int8": 1, "uchar": 1, "uint8": 1,
    "short": 2, "int16": 2, "ushort": 2, "uint16": 2,
    "int": 4, "int32": 4, "uint": 4, "uint32": 4,
    "float": 4, "float32": 4, "double": 8, "float64": 8,
}
_FLOAT = ("float", "float32")
_BYTE = ("uchar", "uint8")


def preview_path(cloud: Path) -> Path:
    return cloud.with_name(f"{cloud.stem}_preview.ply")


def ensure_preview(cloud: Path) -> Path | None:
    """Return the cloud's preview, making it if needed, or None if it cannot be made."""
    preview = preview_path(cloud)
    try:
        if preview.is_symlink():
            return None
        if not preview.is_file():
            _write_preview(cloud, preview)
        return preview
    except Exception:
        # A preview is optional: the full cloud is still published without it.
        return None


def list_artifacts_with_previews(
    outputs: Mapping[str, str], *, allowed_package_roots: Sequence[Path], create: bool
) -> list[ArtifactDescriptor]:
    """List artifacts, offering each OpenMVS cloud's preview in place of the cloud."""
    # colmap_output can name the same cloud. It would take the place of the name with a preview.
    clouds = {outputs[name] for name in OPENMVS_CLOUDS if name in outputs}
    outputs = {
        name: path for name, path in outputs.items()
        if name in OPENMVS_CLOUDS or path not in clouds
    }
    artifacts = list_downloadable_artifacts(outputs, allowed_package_roots=allowed_package_roots)
    previews: dict[str, str] = {}
    for artifact in artifacts:
        if artifact.name in OPENMVS_CLOUDS:
            cloud = Path(outputs["package_dir"]) / artifact.relative_path
            preview = ensure_preview(cloud) if create else preview_path(cloud)
            if preview is not None and preview.is_file() and not preview.is_symlink():
                previews[artifact.name] = str(preview)
    if not previews:
        return artifacts
    return list_downloadable_artifacts(
        {**outputs, **previews}, allowed_package_roots=allowed_package_roots
    )


def outputs_with_previews(outputs: Mapping[str, str]) -> dict[str, str]:
    """Add existing previews beside the full clouds, so both can be downloaded."""
    return {
        **{f"{name}_preview": str(preview_path(Path(outputs[name])))
           for name in OPENMVS_CLOUDS if name in outputs},
        **outputs,
    }


def _write_preview(cloud: Path, preview: Path) -> None:
    import numpy as np

    with cloud.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        count, start, columns, lists, tail = _vertex_layout(data)
        width = sum(size for _, _, size in columns)
        samples = min(count, MAXIMUM_PREVIEW_POINTS)
        offsets = np.empty(samples, np.int64)
        position, index = start, 0
        for sample in range(samples):
            # The same evenly spaced points as the app's SamplePlan.
            target = sample * (count - 1) // (samples - 1) if samples > 1 else 0
            for _ in range(target - index):
                for skip, item in lists:
                    position += skip
                    position += 1 + data[position] * item
                position += tail
            index = target
            offsets[sample] = position
        # The last sample is the last vertex; walk it too, to catch truncation.
        for skip, item in lists:
            position += skip
            position += 1 + data[position] * item
        if position + tail > len(data):
            raise ValueError("PLY ended before all declared vertices")

        source = np.frombuffer(data, np.uint8)
        points = np.empty((samples, width), np.uint8)
        written = 0
        for _, offset, size in columns:
            for byte in range(size):
                points[:, written] = source[offsets + offset + byte]
                written += 1
        del source  # The map cannot close while an array still points into it.

    finite = np.isfinite(points[:, :12].copy().view("<f4")).all(axis=1)
    points = points[finite]
    if not len(points):
        raise ValueError("PLY has no usable vertices")
    header = ["ply", "format binary_little_endian 1.0", f"element vertex {len(points)}"]
    header += [f"property {'float' if size == 4 else 'uchar'} {name}" for name, _, size in columns]
    header += ["end_header", ""]
    descriptor, temporary = tempfile.mkstemp(dir=preview.parent, prefix=".preview-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as target_file:
            target_file.write("\n".join(header).encode("ascii"))
            target_file.write(points.tobytes())
        os.replace(temporary, preview)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _vertex_layout(data: mmap.mmap):
    """Return vertex count, payload start, kept columns, list steps and trailing bytes."""
    end = data.find(b"end_header\n", 0, _MAXIMUM_HEADER_BYTES)
    if end < 0:
        raise ValueError("PLY header is incomplete")
    lines = [line.split() for line in data[:end].decode("ascii").splitlines()]
    if lines[:1] != [["ply"]] or ["format", "binary_little_endian", "1.0"] not in lines:
        raise ValueError("Only little-endian binary PLY is supported")
    elements = [index for index, line in enumerate(lines) if line[:1] == ["element"]]
    if not elements or lines[elements[0]][1] != "vertex":
        raise ValueError("PLY vertices must come first")
    count = int(lines[elements[0]][2])
    if count < 1:
        raise ValueError("PLY has no vertices")

    kept: dict[str, tuple[str, int, int]] = {}
    lists: list[tuple[int, int]] = []
    skip = 0
    for line in lines[elements[0] + 1:elements[1] if len(elements) > 1 else None]:
        if line[:1] != ["property"]:
            continue
        if line[1] == "list":
            if line[2] not in _BYTE:
                raise ValueError("Unsupported PLY list count type")
            lists.append((skip, _SCALAR_BYTES[line[3]]))
            skip = 0
            continue
        kind, name = line[1:]
        expected = {"x": _FLOAT, "y": _FLOAT, "z": _FLOAT,
                    "red": _BYTE, "green": _BYTE, "blue": _BYTE}.get(name)
        if expected is not None:
            if lists or kind not in expected or name in kept:
                raise ValueError("Unsupported PLY vertex layout")
            kept[name] = (name, skip, _SCALAR_BYTES[kind])
        skip += _SCALAR_BYTES[kind]
    names = ("x", "y", "z", "red", "green", "blue")
    if not all(name in kept for name in names[:3]):
        raise ValueError("PLY has no positions")
    columns = [kept[name] for name in (names if all(name in kept for name in names) else names[:3])]
    return count, end + len(b"end_header\n"), columns, lists, skip
