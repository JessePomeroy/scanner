"""Owned result-artifact discovery and download path validation."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import ExitStack
import errno
import io
import json
import mimetypes
import os
from pathlib import Path
import re
import shlex
import shutil
import stat as stat_module
import tempfile
from typing import BinaryIO, Mapping, Sequence
import zipfile


class ArtifactUnavailableError(FileNotFoundError):
    """Raised when a job has no usable package directory or artifact file."""


class UnsafeArtifactPathError(ValueError):
    """Raised when a persisted or requested artifact path escapes ownership."""


@dataclass(frozen=True)
class ArtifactDescriptor:
    """A single downloadable file owned by a completed or failed package."""

    name: str
    relative_path: str
    filename: str
    byte_count: int
    media_type: str


@dataclass
class OpenedArtifact:
    """An already-authorized artifact inode held open for response streaming."""

    descriptor: ArtifactDescriptor
    file: BinaryIO
    # Strong HTTP validator for the bytes behind ``file``.
    etag: str


def list_downloadable_artifacts(
    outputs: Mapping[str, str],
    *,
    allowed_package_roots: Sequence[Path],
) -> list[ArtifactDescriptor]:
    """Describe declared output files that still exist inside the package."""
    lexical_package, resolved_package = _package_directory(
        outputs,
        allowed_package_roots=allowed_package_roots,
    )
    artifacts: list[ArtifactDescriptor] = []
    seen_paths: set[str] = set()

    for name, raw_path in sorted(outputs.items()):
        if name == "package_dir":
            continue
        relative_path = _declared_output_relative_path(
            raw_path,
            lexical_package=lexical_package,
            resolved_package=resolved_package,
        )
        if relative_path is None or relative_path in seen_paths:
            continue

        try:
            descriptor, target_stat = _open_owned_regular_file(
                lexical_package,
                resolved_package,
                Path(relative_path),
            )
        except (ArtifactUnavailableError, UnsafeArtifactPathError):
            continue
        os.close(descriptor)

        filename = Path(relative_path).name
        media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        artifacts.append(
            ArtifactDescriptor(
                name=name,
                relative_path=relative_path,
                filename=filename,
                byte_count=target_stat.st_size,
                media_type=media_type,
            )
        )
        seen_paths.add(relative_path)

    return artifacts


def open_downloadable_artifact(
    outputs: Mapping[str, str],
    relative_path: str,
    *,
    allowed_package_roots: Sequence[Path],
) -> OpenedArtifact:
    """Open one published output without following replaceable pathnames."""
    lexical_package, resolved_package = _package_directory(
        outputs,
        allowed_package_roots=allowed_package_roots,
    )
    path_parts = relative_path.split("/")
    if (
        not relative_path
        or relative_path.startswith("/")
        or "\\" in relative_path
        or "\0" in relative_path
        or any(part in {"", ".", ".."} for part in path_parts)
    ):
        raise UnsafeArtifactPathError("Invalid artifact path")

    relative = Path(*path_parts)
    if _contains_symlink(lexical_package, relative):
        raise UnsafeArtifactPathError("Artifact path must not contain symbolic links")

    published = {
        artifact.relative_path: artifact
        for artifact in list_downloadable_artifacts(
            outputs,
            allowed_package_roots=allowed_package_roots,
        )
    }
    artifact = published.get(relative.as_posix())
    if artifact is None:
        raise ArtifactUnavailableError("Artifact file is not a published job output")

    descriptor, target_stat = _open_owned_regular_file(
        lexical_package,
        resolved_package,
        relative,
    )
    try:
        file = os.fdopen(descriptor, "rb", closefd=True)
    except BaseException:
        os.close(descriptor)
        raise
    return OpenedArtifact(
        descriptor=ArtifactDescriptor(
            name=artifact.name,
            relative_path=artifact.relative_path,
            filename=artifact.filename,
            byte_count=target_stat.st_size,
            media_type=artifact.media_type,
        ),
        file=file,
        # Read from the opened inode, so it can never describe a file that
        # replaced it. ctime catches same-size rewrites that restore the mtime.
        etag=(
            f'"{target_stat.st_ino:x}-{target_stat.st_size:x}'
            f'-{target_stat.st_mtime_ns:x}-{target_stat.st_ctime_ns:x}"'
        ),
    )


def select_byte_range(range_header: str, size: int) -> tuple[int, int] | None:
    """Return the (start, length) one ``Range`` header asks for.

    ``None`` means "send the whole file", which HTTP allows for headers that are
    malformed or ask for several ranges. Raises ``ValueError`` when the range is
    valid but holds none of the file's bytes.
    """
    match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", range_header.strip(), re.IGNORECASE)
    if match is None or size == 0:
        return None
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        if last and int(last) < start:
            return None
    elif last:
        start, end = max(size - int(last), 0), size - 1
    else:
        return None
    if start >= size:
        raise ValueError("Requested range is outside the file")
    return start, end - start + 1


def rebase_output_paths(
    outputs: Mapping[str, str],
    *,
    old_root: Path,
    new_root: Path,
) -> dict[str, str]:
    """Move owned output declarations from a processing root to its final root."""
    lexical_old_root = _absolute_lexical(old_root)
    resolved_old_root = lexical_old_root.resolve()
    rebased: dict[str, str] = {}

    for name, raw_path in outputs.items():
        declared = Path(raw_path)
        if ".." in declared.parts:
            raise UnsafeArtifactPathError(f"Output '{name}' contains parent traversal")
        lexical_target = _absolute_lexical(
            declared if declared.is_absolute() else lexical_old_root / declared
        )
        try:
            relative = lexical_target.relative_to(lexical_old_root)
        except ValueError as error:
            raise UnsafeArtifactPathError(
                f"Output '{name}' is outside the processing directory"
            ) from error
        if not relative.parts or _contains_symlink(lexical_old_root, relative):
            raise UnsafeArtifactPathError(f"Output '{name}' is not an owned result path")

        resolved_target = lexical_target.resolve()
        if resolved_old_root not in resolved_target.parents:
            raise UnsafeArtifactPathError(
                f"Output '{name}' resolves outside the processing directory"
            )
        rebased[name] = str(new_root / relative)

    return rebased


def discover_standard_output_paths(scan_root: Path) -> dict[str, str]:
    """Recover known single-file results from a completed reconstruction tree."""
    lexical_root = _absolute_lexical(scan_root)
    resolved_root = lexical_root.resolve()
    candidates: list[tuple[str, Path]] = [
        ("scan_report", Path("metadata/scan_report.json")),
        ("textured_mesh", Path("dense/scene_textured.obj")),
        ("textured_bundle", Path("dense/textured_mesh.zip")),
        ("texture_quality", Path("dense/texture_quality.json")),
        ("colmap_intake", Path("metadata/colmap_intake.json")),
        ("openmvs_dense_point_cloud", Path("dense/scene_dense.ply")),
        ("model_blend", Path("exports/model/model.blend")),
        ("model_glb", Path("exports/model/model.glb")),
        ("model_preview", Path("exports/model/preview.png")),
        ("model_verification", Path("exports/model/verification.json")),
        ("model_export_report", Path("exports/model/export.json")),
        ("retro_blend", Path("exports/retro/retro.blend")),
        ("retro_glb", Path("exports/retro/retro.glb")),
        ("retro_bundle", Path("exports/retro/retro-obj.zip")),
        ("retro_report", Path("exports/retro/retro-report.json")),
        ("retro_verification", Path("exports/retro/verification.json")),
        ("retro_export_report", Path("exports/retro/export.json")),
    ]
    dense_cloud = Path("dense/fused.ply")
    sparse_cloud = Path("sparse/sparse_points.ply")
    for cloud in (dense_cloud, sparse_cloud):
        try:
            descriptor, _ = _open_owned_regular_file(lexical_root, resolved_root, cloud)
        except (ArtifactUnavailableError, UnsafeArtifactPathError):
            continue
        os.close(descriptor)
        # A Scene scan without a fused cloud publishes OpenMVS's cloud under this name.
        openmvs_cloud = Path("dense/scene_dense.ply")
        if cloud == sparse_cloud and (resolved_root / openmvs_cloud).is_file():
            cloud = openmvs_cloud
        candidates.append(("colmap_output", cloud))
        break

    outputs: dict[str, str] = {}
    # Files left by an export that failed its reopening check are not results.
    verified = {
        prefix: _export_succeeded(lexical_root, resolved_root, Path(f"exports/{folder}/export.json"))
        for prefix, folder in (("model_", "model"), ("retro_", "retro"))
    }
    for name, relative in candidates:
        if any(name.startswith(prefix) and not passed for prefix, passed in verified.items()):
            continue
        try:
            descriptor, _ = _open_owned_regular_file(
                lexical_root,
                resolved_root,
                relative,
            )
        except (ArtifactUnavailableError, UnsafeArtifactPathError):
            continue
        os.close(descriptor)
        outputs[name] = str(resolved_root / relative)
    return outputs


def _export_succeeded(lexical_root: Path, resolved_root: Path, relative: Path) -> bool:
    try:
        descriptor, info = _open_owned_regular_file(lexical_root, resolved_root, relative)
    except (ArtifactUnavailableError, UnsafeArtifactPathError):
        return False
    with os.fdopen(descriptor, "rb") as stream:
        if info.st_size > 1024 * 1024:
            return False
        try:
            state = json.loads(stream.read())
        except (UnicodeError, json.JSONDecodeError):
            return False
    return isinstance(state, dict) and state.get("state") == "succeeded"


def bundle_textured_mesh(
    obj: Path, destination: Path, *, evidence_files: Sequence[Path] = ()
) -> Path:
    """Publish exactly the OBJ's material dependencies as a portable no-clobber ZIP.

    OpenMVS emits plain relative map paths. Unsupported MTL map options are
    rejected rather than silently publishing an incomplete or unsafe result.
    Every input inode stays open through packaging using the serving boundary's
    same no-follow checks; no neighboring files are made downloadable.
    """
    obj = _absolute_lexical(obj)
    root = obj.parent
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Textured bundle already exists: {destination}")
    with ExitStack() as stack:
        files: dict[str, BinaryIO] = {}

        def owned_file(relative: Path) -> BinaryIO:
            name = relative.as_posix()
            if name not in files:
                descriptor, _ = _open_owned_regular_file(root, root.resolve(), relative)
                files[name] = stack.enter_context(os.fdopen(descriptor, "rb"))
            return files[name]

        def reference(parent: Path, value: str) -> Path:
            path = Path(value)
            if not value or "\\" in value or "\0" in value or path.is_absolute() or any(part in {".", ".."} for part in value.split("/")):
                raise UnsafeArtifactPathError(f"Unsafe mesh dependency: {value}")
            return parent / path

        def records(file: BinaryIO):
            file.seek(0)
            reader = io.TextIOWrapper(file, encoding="utf-8")
            try:
                for line in reader:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        fields = stripped.split(maxsplit=1)
                        yield fields[0], fields[1] if len(fields) == 2 else ""
            finally:
                reader.detach()

        materials: set[Path] = set()
        used: set[str] = set()
        for kind, value in records(owned_file(Path(obj.name))):
            if kind == "mtllib":
                materials.update(reference(Path(), name) for name in shlex.split(value))
            elif kind == "usemtl":
                used.add(value)
        if not materials or not used:
            raise ValueError("Textured OBJ must reference material definitions")
        textured_materials: set[str] = set()
        for mtl in sorted(materials):
            material = ""
            for kind, value in records(owned_file(mtl)):
                if kind == "newmtl":
                    material = value
                elif kind.startswith("map_") or kind in {"bump", "disp", "decal", "norm"}:
                    names = shlex.split(value)
                    if len(names) != 1 or names[0].startswith("-"):
                        raise ValueError("Material map options are not supported by the portable bundle")
                    owned_file(reference(mtl.parent, names[0]))
                    if kind == "map_Kd":
                        textured_materials.add(material)
        if missing := used - textured_materials:
            raise ValueError(f"OBJ materials lack diffuse texture maps: {sorted(missing)}")
        for evidence in evidence_files:
            owned_file(reference(Path(), evidence.as_posix()))

        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".textured-", suffix=".zip", delete=False) as file:
            temporary = Path(file.name)
        try:
            # Level 3 makes the ZIP a third smaller than level 1 for a fraction of a
            # second; higher levels take longer and save almost nothing more.
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as archive:
                for name, source in files.items():
                    source.seek(0)
                    with archive.open(name, "w", force_zip64=True) as target:
                        shutil.copyfileobj(source, target, length=1024 * 1024)
            # An existing result is never overwritten, even if it appeared while
            # the large archive was being built.
            os.link(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination


def _package_directory(
    outputs: Mapping[str, str],
    *,
    allowed_package_roots: Sequence[Path],
) -> tuple[Path, Path]:
    raw_package = outputs.get("package_dir")
    if raw_package is None:
        raise ArtifactUnavailableError("No package directory available")

    lexical_package = _absolute_lexical(Path(raw_package))
    if lexical_package.is_symlink():
        raise UnsafeArtifactPathError("Package directory must not be a symbolic link")
    resolved_package = lexical_package.resolve()
    if not resolved_package.is_dir():
        raise ArtifactUnavailableError("Package directory not found")

    resolved_roots = [Path(root).resolve() for root in allowed_package_roots]
    if not any(root in resolved_package.parents for root in resolved_roots):
        raise UnsafeArtifactPathError("Package directory is outside scanner storage")
    return lexical_package, resolved_package


def _declared_output_relative_path(
    raw_path: str,
    *,
    lexical_package: Path,
    resolved_package: Path,
) -> str | None:
    declared = Path(raw_path)
    if ".." in declared.parts:
        return None
    candidates = [_absolute_lexical(declared)]
    if not declared.is_absolute():
        candidates.append(_absolute_lexical(lexical_package / declared))

    for lexical_target in candidates:
        try:
            relative = lexical_target.relative_to(lexical_package)
        except ValueError:
            continue
        if not relative.parts or _contains_symlink(lexical_package, relative):
            continue

        resolved_target = lexical_target.resolve()
        if resolved_package not in resolved_target.parents:
            continue
        return relative.as_posix()
    return None


def _absolute_lexical(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _open_owned_regular_file(
    lexical_root: Path,
    resolved_root: Path,
    relative: Path,
) -> tuple[int, os.stat_result]:
    """Open one inode through no-follow directory descriptors."""
    if (
        not relative.parts
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise UnsafeArtifactPathError("Invalid owned file path")
    if (
        not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
        or os.open not in os.supports_dir_fd
    ):
        raise UnsafeArtifactPathError(
            "Secure artifact downloads require POSIX no-follow file descriptors"
        )

    try:
        expected_root_stat = resolved_root.stat(follow_symlinks=False)
    except OSError as error:
        raise ArtifactUnavailableError("Artifact package directory not found") from error

    directory_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    directory_descriptors: list[int] = []
    file_descriptor: int | None = None

    try:
        root_descriptor = os.open(lexical_root, directory_flags)
        directory_descriptors.append(root_descriptor)
        opened_root_stat = os.fstat(root_descriptor)
        if (
            not stat_module.S_ISDIR(opened_root_stat.st_mode)
            or (opened_root_stat.st_dev, opened_root_stat.st_ino)
            != (expected_root_stat.st_dev, expected_root_stat.st_ino)
        ):
            raise UnsafeArtifactPathError("Artifact package changed during authorization")

        for part in relative.parts[:-1]:
            child_descriptor = os.open(
                part,
                directory_flags,
                dir_fd=directory_descriptors[-1],
            )
            directory_descriptors.append(child_descriptor)

        file_descriptor = os.open(
            relative.parts[-1],
            file_flags,
            dir_fd=directory_descriptors[-1],
        )
        target_stat = os.fstat(file_descriptor)
        if not stat_module.S_ISREG(target_stat.st_mode):
            raise ArtifactUnavailableError("Artifact output is not a regular file")
        if target_stat.st_nlink != 1:
            raise UnsafeArtifactPathError("Artifact output must have exactly one hard link")
        return file_descriptor, target_stat
    except (ArtifactUnavailableError, UnsafeArtifactPathError):
        if file_descriptor is not None:
            os.close(file_descriptor)
        raise
    except OSError as error:
        if file_descriptor is not None:
            os.close(file_descriptor)
        if error.errno in {errno.ELOOP, errno.EXDEV}:
            raise UnsafeArtifactPathError(
                "Artifact path must not contain symbolic links"
            ) from error
        raise ArtifactUnavailableError("Artifact file not found") from error
    finally:
        for descriptor in reversed(directory_descriptors):
            os.close(descriptor)


def _contains_symlink(base: Path, relative: Path) -> bool:
    current = base
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return True
    return False
