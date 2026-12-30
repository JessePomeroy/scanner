#!/usr/bin/env python3
"""Validate a scan package and optionally run local reconstruction commands."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.colmap_runner import ColmapConfig, run_colmap_pipeline  # noqa: E402
from app.openmvs_runner import run_openmvs_pipeline  # noqa: E402
from app.scan_package import prepare_scan_source, validate_and_report_scan  # noqa: E402
from app.heavy_work import heavy_work  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scan", type=Path, help="Scan zip or extracted scan directory.")
    parser.add_argument(
        "--work-dir", type=Path, default=None,
        help="New persistent workspace (must not exist); required when running reconstruction.",
    )
    parser.add_argument("--run-colmap", action="store_true")
    parser.add_argument(
        "--matcher",
        default="sequential_matcher",
        choices=["sequential_matcher", "exhaustive_matcher"],
        help="COLMAP matcher. sequential_matcher is the default for ordered phone scans.",
    )
    parser.add_argument("--dense", action="store_true", help="Run COLMAP dense stereo after sparse mapping.")
    parser.add_argument("--use-gpu", action="store_true", help="Enable COLMAP GPU feature extraction/matching.")
    parser.add_argument("--run-openmvs", action="store_true")
    args = parser.parse_args()
    if (args.run_colmap or args.run_openmvs) and args.work_dir is None:
        parser.error("--work-dir is required for reconstruction so outputs are retained")

    admission = (heavy_work(f"Local reconstruction {args.scan.name}")
                 if args.run_colmap or args.run_openmvs else nullcontext())
    with admission:
        execute(args)


def execute(args: argparse.Namespace) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        work_dir = args.work_dir or Path(temporary) / "scan"
        scan_root = prepare_scan_source(args.scan, work_dir)
        package = validate_and_report_scan(scan_root)
        report = package.validation
        print(f"Validated {report.image_count} images and {report.frame_count} frames.")
        print(f"Scan report: {package.report_path}")

        if args.run_colmap:
            started_at = perf_counter()
            output = run_colmap_pipeline(
                scan_root,
                ColmapConfig(matcher=args.matcher, use_gpu=args.use_gpu),
                include_dense=args.dense,
                record=package.record_processing_step,
            )
            elapsed_seconds = perf_counter() - started_at
            package.record_processing_step(
                "colmap",
                {
                    "matcher": args.matcher,
                    "use_gpu": args.use_gpu,
                    "include_dense": args.dense,
                    "elapsed_seconds": elapsed_seconds,
                    "output": str(output),
                },
            )
            if args.dense:
                print(f"COLMAP fused point cloud: {output}")
            else:
                print(f"COLMAP sparse point cloud: {output}")
            package = validate_and_report_scan(scan_root)
            print(f"Updated scan report: {package.report_path}")

        if args.run_openmvs:
            started_at = perf_counter()
            textured = run_openmvs_pipeline(scan_root)
            elapsed_seconds = perf_counter() - started_at
            package.record_processing_step(
                "openmvs",
                {
                    "elapsed_seconds": elapsed_seconds,
                    "output": str(textured),
                },
            )
            print(f"OpenMVS textured mesh: {textured}")
            package = validate_and_report_scan(scan_root)
            print(f"Updated scan report: {package.report_path}")

        if args.work_dir is None:
            print("No --work-dir was provided; extracted files were temporary.")
        else:
            print(f"Work directory: {work_dir}")


if __name__ == "__main__":
    main()
