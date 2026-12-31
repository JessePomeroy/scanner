"""Reconcile job records with scan workspaces after an interrupted backend process."""

from __future__ import annotations

from collections.abc import Collection
import logging
from pathlib import Path
import shutil

from app.artifacts import discover_standard_output_paths
from app.colmap_runner import SMALL_COPIES_PREFIX
from app.early_start import discard as discard_early_work
from app.jobs import JobStore
from app.object_box import load_object_box_checkpoint
from app.scan_validator import find_scan_root, validate_scan_package
from app.schemas import JobRecord, JobStage, JobStatus


# The server's own logger, so these reach the service log.
_log = logging.getLogger("uvicorn.error")
_INTERRUPTED_WORKSPACE_OUTPUT = "interrupted_workspace"
_STANDARD_RESULT_OUTPUTS = {"colmap_output", "openmvs_dense_point_cloud", "scan_report", "textured_mesh"}


def reconcile_interrupted_jobs(
    jobs: JobStore,
    *,
    processing_dir: Path,
    completed_dir: Path,
    failed_dir: Path,
    queued: Collection[str] = (),
) -> list[JobRecord]:
    """Resolve every active job without deleting partial or completed scan data.

    ``queued`` names jobs that were waiting to start and have run no native
    work; the caller starts them again, so they are left exactly as they are.
    """
    reconciled: list[JobRecord] = []
    for record in jobs.list_active():
        try:
            reconciled.append(_reconcile(
                jobs, record, processing_dir=processing_dir, completed_dir=completed_dir,
                failed_dir=failed_dir, queued=queued,
            ))
        except Exception as error:
            # One scan that cannot be recovered must not keep the service from starting.
            _log.warning("Scan %s could not be recovered: %s", record.scan_id, error)
            try:
                reconciled.append(_give_up(jobs, record.scan_id, error))
            except Exception as update_error:
                _log.warning("Scan %s could not be marked as failed: %s", record.scan_id, update_error)
    return reconciled


def _give_up(jobs: JobStore, scan_id: str, error: Exception) -> JobRecord:
    """End the job where it is, so it can be seen and deleted; no files are touched."""
    outputs = dict(jobs.read(scan_id).outputs)
    moved = outputs.pop(_INTERRUPTED_WORKSPACE_OUTPUT, None)
    if moved is not None and Path(moved).is_dir():
        outputs["package_dir"] = moved
    return jobs.update(
        scan_id, status="failed", outputs=outputs,
        message=f"Backend restarted before the job finished, and it could not be recovered: {error}",
    )


def rebuild_damaged_records(jobs: JobStore, *, processing_dir: Path, completed_dir: Path) -> list[str]:
    """Give scans whose record is unreadable a new one, so they are not lost from every list.

    Call before anything reads the records. Reconciling then treats them like any
    other interrupted job: queued ones run, paused ones wait, the rest are preserved.
    """
    def stage_of(scan_id: str) -> JobStage:
        if (completed_dir / scan_id).is_dir():
            return "exporting"  # Files move there only once a scan has finished.
        try:
            load_object_box_checkpoint(find_scan_root(processing_dir / scan_id))
            return "awaiting_box"
        except (OSError, ValueError):
            return "reconstructing"

    return jobs.replace_damaged(stage_of)


def _reconcile(
    jobs: JobStore,
    record: JobRecord,
    *,
    processing_dir: Path,
    completed_dir: Path,
    failed_dir: Path,
    queued: Collection[str],
) -> JobRecord:
    processing_path = processing_dir / record.scan_id
    completed_path = completed_dir / record.scan_id

    if completed_path.is_dir():
        if processing_path.exists():
            record, _ = _preserve_processing_workspace(
                jobs,
                record,
                processing_path,
                failed_dir,
            )
        return _recover_completed_job(jobs, record, completed_path)

    if record.scan_id in queued and processing_path.is_dir():
        return record

    if record.stage in {"awaiting_box", "awaiting_masks", "awaiting_scope"} and processing_path.is_dir():
        # These are durable user-review checkpoints, not interrupted
        # background command. Leave its workspace in place for resume.
        return record

    failed_path = _recorded_interrupted_workspace(record, failed_dir)
    if processing_path.exists():
        record, failed_path = _preserve_processing_workspace(
            jobs,
            record,
            processing_path,
            failed_dir,
        )
    elif failed_path is None:
        existing_failed_path = failed_dir / record.scan_id
        if existing_failed_path.is_dir():
            failed_path = existing_failed_path

    outputs = dict(record.outputs)
    outputs.pop(_INTERRUPTED_WORKSPACE_OUTPUT, None)
    if failed_path is not None and failed_path.is_dir():
        outputs["package_dir"] = str(failed_path)
    return jobs.update(
        record.scan_id,
        status="failed",
        message=(
            "Backend restarted before the job finished. "
            "Partial data was preserved; submit the scan again to retry."
        ),
        outputs=outputs,
    )


def _recover_completed_job(
    jobs: JobStore,
    record: JobRecord,
    completed_path: Path,
) -> JobRecord:
    outputs = dict(record.outputs)
    for name in _STANDARD_RESULT_OUTPUTS:
        outputs.pop(name, None)
    outputs["package_dir"] = str(completed_path)

    try:
        scan_root = find_scan_root(completed_path)
        report = validate_scan_package(scan_root)
    except Exception as error:
        return jobs.update(
            record.scan_id,
            status="failed",
            message=f"Completed scan recovery validation failed: {error}",
            outputs=outputs,
        )

    recovered_outputs = discover_standard_output_paths(scan_root)
    terminal_status: JobStatus
    message: str
    if record.stage == "validating":
        terminal_status = "validated"
        message = "Recovered validated scan after backend restart."
    elif record.stage == "exporting" and (
        "colmap_output" in recovered_outputs or "openmvs_dense_point_cloud" in recovered_outputs
    ):
        terminal_status = "complete"
        message = "Recovered completed reconstruction after backend restart."
    elif record.stage == "exporting":
        terminal_status = "failed"
        message = (
            "Completed scan files were preserved, but no safe dense or sparse "
            "reconstruction result was found after backend restart."
        )
    else:
        terminal_status = "failed"
        message = (
            "Completed scan files were preserved, but the saved lifecycle stage "
            f"{record.stage!r} cannot prove processing finished."
        )

    if terminal_status == "complete":
        outputs.update(recovered_outputs)
    elif "scan_report" in recovered_outputs:
        outputs["scan_report"] = recovered_outputs["scan_report"]

    return jobs.update(
        record.scan_id,
        status=terminal_status,
        message=message,
        image_count=report.image_count,
        frame_count=report.frame_count,
        outputs=outputs,
    )


def _preserve_processing_workspace(
    jobs: JobStore,
    record: JobRecord,
    processing_path: Path,
    failed_dir: Path,
) -> tuple[JobRecord, Path]:
    failed_dir.mkdir(parents=True, exist_ok=True)
    destination = _recorded_interrupted_workspace(record, failed_dir)
    if destination is None or destination.exists():
        destination = _available_failed_destination(failed_dir, record.scan_id)

    outputs = dict(record.outputs)
    outputs[_INTERRUPTED_WORKSPACE_OUTPUT] = str(destination)
    record = jobs.update(
        record.scan_id,
        status=record.status,
        message="Backend restart is preserving an interrupted processing workspace.",
        outputs=outputs,
    )
    shutil.move(str(processing_path), str(destination))
    # A forced stop leaves the small photo copies behind; the photos themselves are kept.
    for copies in destination.glob(f"*/{SMALL_COPIES_PREFIX}*"):
        shutil.rmtree(copies, ignore_errors=True)
    for scan_root in destination.iterdir():
        discard_early_work(scan_root)
    return record, destination


def _recorded_interrupted_workspace(
    record: JobRecord,
    failed_dir: Path,
) -> Path | None:
    raw_path = record.outputs.get(_INTERRUPTED_WORKSPACE_OUTPUT)
    if raw_path is None:
        return None

    candidate = Path(raw_path)
    expected_prefix = f"{record.scan_id}-interrupted-"
    if (
        candidate.parent.resolve() != failed_dir.resolve()
        or (
            candidate.name != record.scan_id
            and not candidate.name.startswith(expected_prefix)
        )
    ):
        return None
    return candidate


def _available_failed_destination(failed_dir: Path, scan_id: str) -> Path:
    destination = failed_dir / scan_id
    suffix = 1
    while destination.exists():
        destination = failed_dir / f"{scan_id}-interrupted-{suffix}"
        suffix += 1
    return destination
