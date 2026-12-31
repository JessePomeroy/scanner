"""OpenMVS command runner for textured mesh reconstruction."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from app.heavy_work import guarded, native_kwargs
from typing import Any, Literal

from app.density_budget import PointCloudBudgetError, PointCloudBudgetResult, inspect_ply_point_budget
from app.texture_policy import TextureSettings
from app.texture_quality import write_texture_report
from app.mask_processor import (
    MaskValidationResult,
    stage_openmvs_texture_masks,
    validate_openmvs_masks,
)


OpenMVSScopeMode = Literal["auto_roi", "unbounded"]
OpenMVSPointCloudSource = Literal["openmvs_densify", "colmap_fused"]
# Real scans give hundreds of thousands of points. Below this, depth has failed.
MINIMUM_DENSE_POINTS = 10_000


class OpenMVSDepthError(RuntimeError):
    """OpenMVS could not compute usable depth from the photos."""


@dataclass(frozen=True)
class OpenMVSConfig:
    interface_colmap: str = "InterfaceCOLMAP"
    densify_point_cloud: str = "DensifyPointCloud"
    reconstruct_mesh: str = "ReconstructMesh"
    refine_mesh: str = "RefineMesh"
    texture_mesh: str = "TextureMesh"
    scope_mode: OpenMVSScopeMode = "auto_roi"
    resolution_level: int = 1
    max_resolution: int = 2560
    number_views: int = 8
    number_views_fuse: int = 3
    filter_point_cloud: int = 1
    estimate_roi: float = 1.1
    roi_border: float = 10.0
    mask_path: Path | None = None
    mask_ignore_label: int = 0
    texture_use_masks: bool = False
    region_path: Path | None = None
    include_refine: bool = False
    point_warning_limit: int = 2_000_000
    point_hard_limit: int = 10_000_000
    point_cloud_source: OpenMVSPointCloudSource = "openmvs_densify"
    fused_with_masks: bool = False
    texture: TextureSettings = TextureSettings()
    # How TextureMesh places the pieces of photos on the texture pages. A Scene has 100,000
    # or more. OpenMVS's own choice, 3, needs minutes for them; 100 fills the pages as well.
    patch_packing: int = 100

    def __post_init__(self) -> None:
        if self.point_cloud_source not in {"openmvs_densify", "colmap_fused"}:
            raise ValueError(
                f"Unsupported OpenMVS point-cloud source: {self.point_cloud_source}"
            )
        if self.scope_mode not in {"auto_roi", "unbounded"}:
            raise ValueError(f"Unsupported OpenMVS scope mode: {self.scope_mode}")
        if self.resolution_level < 0:
            raise ValueError("OpenMVS resolution_level must be non-negative")
        if self.max_resolution <= 0:
            raise ValueError("OpenMVS max_resolution must be positive")
        if self.number_views < 0:
            raise ValueError("OpenMVS number_views must be non-negative")
        if self.number_views_fuse < 1:
            raise ValueError("OpenMVS number_views_fuse must be at least 1")
        if self.filter_point_cloud < 0:
            raise ValueError("OpenMVS filter_point_cloud must be non-negative")
        if self.estimate_roi < 0:
            raise ValueError("OpenMVS estimate_roi must be non-negative")
        if self.roi_border < 0:
            raise ValueError("OpenMVS roi_border must be non-negative")
        if not 0 <= self.mask_ignore_label <= 255:
            raise ValueError("OpenMVS mask_ignore_label must be between 0 and 255")
        if self.point_warning_limit < 1:
            raise ValueError("OpenMVS point_warning_limit must be positive")
        if self.point_hard_limit < self.point_warning_limit:
            raise ValueError("OpenMVS point_hard_limit must be at least point_warning_limit")
        if self.point_cloud_source == "colmap_fused":
            if self.scope_mode != "unbounded":
                raise ValueError(
                    "The colmap_fused OpenMVS source requires scope_mode='unbounded'; "
                    "automatic ROI estimation belongs to DensifyPointCloud"
                )
            if (self.mask_path is not None or self.texture_use_masks) and not self.fused_with_masks:
                raise ValueError(
                    "The colmap_fused OpenMVS source supports masks only when "
                    "COLMAP's fusion applied them"
                )

    def report_settings(self) -> dict[str, Any]:
        """Return stable, JSON-safe settings for reconstruction reports."""
        densification_enabled = self.point_cloud_source == "openmvs_densify"
        automatic_roi = (
            densification_enabled
            and self.scope_mode == "auto_roi"
            and self.region_path is None
        )
        return {
            "texture": self.texture.as_dict(),
            "point_cloud_source": self.point_cloud_source,
            "densification_enabled": densification_enabled,
            "mesh_input_point_cloud": (
                "scene_dense.ply" if densification_enabled or self.region_path is not None
                else "scene.ply"
            ),
            "scope_mode": self.scope_mode,
            "resolution_level": self.resolution_level if densification_enabled else None,
            "max_resolution": self.max_resolution if densification_enabled else None,
            "number_views": self.number_views if densification_enabled else None,
            "number_views_fuse": self.number_views_fuse if densification_enabled else None,
            "filter_point_cloud": self.filter_point_cloud if densification_enabled else None,
            "estimate_roi": self.estimate_roi if automatic_roi else 0,
            "crop_to_roi": automatic_roi or self.region_path is not None,
            "roi_border": self.roi_border if automatic_roi else 0,
            "mask_path": str(self.mask_path.resolve()) if self.mask_path is not None else None,
            "mask_ignore_label": self.mask_ignore_label if self.mask_path is not None else None,
            "texture_use_masks": self.texture_use_masks,
            "patch_packing": self.patch_packing,
            "region_path": str(self.region_path.resolve()) if self.region_path is not None else None,
            "region_method": "openmvs_oriented_box" if self.region_path is not None else None,
            "include_refine": self.include_refine,
            "point_warning_limit": self.point_warning_limit,
            "point_hard_limit": self.point_hard_limit,
        }


def run_command(command: list[str], cwd: Path | None = None) -> None:
    subprocess.run(command, cwd=cwd, check=True, **native_kwargs())


def build_openmvs_commands(scan_dir: Path, config: OpenMVSConfig | None = None) -> list[list[str]]:
    """Build an OpenMVS dense, scoped mesh, and texture command sequence."""
    config = config or OpenMVSConfig()
    scan_dir = scan_dir.resolve()
    dense_dir = scan_dir / "dense"
    scene = dense_dir / "scene.mvs"
    interface_cloud = dense_dir / "scene.ply"
    dense_scene = dense_dir / "scene_dense.mvs"
    unscoped_dense_cloud = openmvs_unscoped_cloud_path(scan_dir, config)
    unscoped_dense_scene = unscoped_dense_cloud.with_suffix(".mvs")
    mesh_scene = dense_dir / "scene_mesh.mvs"
    refined_scene = dense_dir / "scene_mesh_refined.mvs"
    mesh_file = dense_dir / "scene_mesh.ply"
    refined_mesh_file = dense_dir / "scene_mesh_refined.ply"
    textured_scene = dense_dir / "scene_textured.mvs"

    commands = [
        [
            config.interface_colmap,
            "-i",
            str(dense_dir),
            "-o",
            str(scene),
        ],
    ]

    if config.point_cloud_source == "openmvs_densify":
        densify_output = (
            unscoped_dense_scene if config.region_path is not None else dense_scene
        )
        densify = [
            config.densify_point_cloud,
            str(scene),
            "-o",
            str(densify_output),
            "--resolution-level",
            str(config.resolution_level),
            "--max-resolution",
            str(config.max_resolution),
            "--number-views",
            str(config.number_views),
            "--number-views-fuse",
            str(config.number_views_fuse),
            "--filter-point-cloud",
            str(config.filter_point_cloud),
            "--estimate-roi",
            str(
                config.estimate_roi
                if config.scope_mode == "auto_roi" and config.region_path is None
                else 0
            ),
            "--crop-to-roi",
            "1"
            if config.scope_mode == "auto_roi" and config.region_path is None
            else "0",
            "--roi-border",
            str(
                config.roi_border
                if config.scope_mode == "auto_roi" and config.region_path is None
                else 0
            ),
        ]
        if config.mask_path is not None:
            densify.extend(
                [
                    "--mask-path",
                    str(config.mask_path.resolve()),
                    "--ignore-mask-label",
                    str(config.mask_ignore_label),
                ]
            )
        commands.append(densify)

    if config.region_path is not None:
        region_path = config.region_path.resolve()
        commands.append(
            [
                config.densify_point_cloud,
                str(unscoped_dense_scene),
                "--pointcloud-file",
                str(unscoped_dense_cloud),
                "--crop-roi-file",
                str(region_path),
                "-o",
                str(dense_scene),
            ]
        )
        commands.append(
            [
                config.reconstruct_mesh,
                str(unscoped_dense_scene),
                "--pointcloud-file",
                str(dense_dir / "scene_dense.ply"),
                "--import-roi-file",
                str(region_path),
                "--integrate-only-roi",
                "1",
                "--crop-to-roi",
                "1",
                "--roi-border",
                "0",
                "-o",
                str(mesh_scene),
            ]
        )
    elif config.point_cloud_source == "openmvs_densify":
        commands.append(
            [
                config.reconstruct_mesh,
                str(dense_scene),
                "-o",
                str(mesh_scene),
            ]
        )
    else:
        commands.append(
            [
                config.reconstruct_mesh,
                str(scene),
                "--pointcloud-file",
                str(interface_cloud),
                "--crop-to-roi",
                "0",
                "--roi-border",
                "0",
                "-o",
                str(mesh_scene),
            ]
        )

    # Interface-format native runs may save only the mesh PLY, not a mesh MVS.
    # Keep the calibrated camera scene and pass geometry explicitly at each stage.
    # Cropping to a region writes no scene of its own.
    crops_or_imports = config.region_path is not None or config.point_cloud_source == "colmap_fused"
    texture_input_scene = unscoped_dense_scene if crops_or_imports else dense_scene
    texture_input_mesh = mesh_file
    if config.include_refine:
        refine = [config.refine_mesh, str(texture_input_scene), "--mesh-file", str(mesh_file)]
        refine.extend(["-o", str(refined_scene)])
        commands.append(refine)
        texture_input_mesh = refined_mesh_file

    texture = [
        config.texture_mesh,
        str(texture_input_scene),
        "-m",
        str(texture_input_mesh),
        "-o",
        str(textured_scene),
        "--export-type",
        "obj",
        *config.texture.arguments(),
        "--patch-packing-heuristic",
        str(config.patch_packing),
    ]
    if config.texture_use_masks:
        texture.extend(["--ignore-mask-label", str(config.mask_ignore_label)])
    commands.append(texture)
    for command in commands:
        command.extend(["--working-folder", str(dense_dir)])
    return commands


@guarded('OpenMVS reconstruction')
def run_openmvs_pipeline(scan_dir: Path, config: OpenMVSConfig | None = None) -> Path:
    """Run the OpenMVS mesh and texturing pipeline."""
    scan_dir = scan_dir.resolve()
    dense_dir = scan_dir / "dense"

    config = config or OpenMVSConfig()
    validate_openmvs_config_masks(scan_dir, config)
    if config.region_path is not None:
        validate_openmvs_region_capabilities(config)
    for command in build_openmvs_commands(scan_dir, config):
        if command[0] == config.reconstruct_mesh:
            inspect_openmvs_dense_cloud(scan_dir, config)
        if command[0] == config.texture_mesh and config.texture_use_masks:
            if config.mask_path is None:
                raise RuntimeError("OpenMVS texture masks require a validated mask path")
            stage_openmvs_texture_masks(config.mask_path, dense_dir / "images")
        # InterfaceCOLMAP stores image paths relative to the COLMAP dense
        # workspace. Every later OpenMVS command must resolve those paths from
        # the same directory rather than from the backend process directory.
        if command[0] == config.densify_point_cloud and "--pointcloud-file" not in command:
            _compute_openmvs_depth(command, dense_dir)
        else:
            run_command(command, cwd=dense_dir)
        if command[0] == config.texture_mesh:
            write_texture_report(dense_dir / 'scene_textured.obj', dense_dir / 'texture_quality.json')

    return dense_dir / "scene_textured.obj"


def _compute_openmvs_depth(command: list[str], dense_dir: Path) -> None:
    def compute() -> None:
        # InterfaceCOLMAP also converts depth maps COLMAP may have left. Those are as large
        # as the photos; OpenMVS works at a smaller size and crashes when it loads them.
        for depth_map in dense_dir.glob("depth*.dmap"):
            depth_map.unlink()
        run_command(command, cwd=dense_dir)

    cloud = Path(command[command.index("-o") + 1]).with_suffix(".ply")
    try:
        try:
            compute()
        except subprocess.CalledProcessError:
            # Memory that is short for a moment can stop this step. Trying again takes
            # minutes; COLMAP's depth takes hours.
            compute()
        points = inspect_ply_point_budget(cloud, hard_limit=sys.maxsize).point_count
        if points < MINIMUM_DENSE_POINTS:
            raise PointCloudBudgetError(f"DensifyPointCloud found only {points} points")
    except subprocess.CalledProcessError as error:
        raise OpenMVSDepthError(f"{command[0]} stopped with code {error.returncode}") from error
    except PointCloudBudgetError as error:
        # Left behind, a nearly empty cloud could be offered as the scan's result.
        cloud.unlink(missing_ok=True)
        raise OpenMVSDepthError(str(error)) from error


def validate_openmvs_region_capabilities(config: OpenMVSConfig) -> None:
    """Fail before dense work when pinned manual-ROI command options are absent."""
    probes = (
        [config.densify_point_cloud, "--help", "--pointcloud-file", "probe.ply", "--crop-roi-file", "probe.roi"],
        [config.reconstruct_mesh, "--help", "--pointcloud-file", "probe.ply", "--import-roi-file", "probe.roi", "--integrate-only-roi", "1"],
    )
    for probe in probes:
        result = subprocess.run(probe, capture_output=True, text=True, check=False)
        diagnostic = f"{result.stdout}\n{result.stderr}".lower()
        if "unrecognized option" in diagnostic or "unrecognised option" in diagnostic or "unknown option" in diagnostic:
            raise RuntimeError(
                f"{probe[0]} does not support the manual reconstruction-region options required by this job"
            )


def validate_openmvs_config_masks(
    scan_dir: Path,
    config: OpenMVSConfig,
) -> MaskValidationResult | None:
    """Validate configured masks against COLMAP's undistorted images."""
    if config.mask_path is None:
        return None
    return validate_openmvs_masks(config.mask_path, scan_dir.resolve() / "dense" / "images")


def inspect_openmvs_dense_cloud(
    scan_dir: Path,
    config: OpenMVSConfig | None = None,
) -> PointCloudBudgetResult:
    """Inspect the configured mesh-input PLY without loading its point payload."""
    config = config or OpenMVSConfig()
    return inspect_ply_point_budget(
        openmvs_mesh_input_cloud_path(scan_dir, config),
        warning_limit=config.point_warning_limit,
        hard_limit=config.point_hard_limit,
    )


def openmvs_mesh_input_cloud_path(
    scan_dir: Path,
    config: OpenMVSConfig | None = None,
) -> Path:
    """Return the view-aware PLY consumed by ReconstructMesh."""
    config = config or OpenMVSConfig()
    filename = (
        "scene.ply"
        if config.point_cloud_source == "colmap_fused" and config.region_path is None
        else "scene_dense.ply"
    )
    return scan_dir.resolve() / "dense" / filename


def openmvs_unscoped_cloud_path(scan_dir: Path, config: OpenMVSConfig) -> Path:
    """Return the whole cloud a reviewed region is cut from."""
    filename = (
        "scene.ply" if config.point_cloud_source == "colmap_fused" else "scene_dense_unscoped.ply"
    )
    return scan_dir.resolve() / "dense" / filename
