"""FastAPI entry point for the reconstruction backend."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
from pathlib import Path
import os
import shutil
import signal
import sys
from threading import Thread, current_thread, main_thread
from typing import Annotated, BinaryIO, Iterator, Literal
from urllib.parse import quote
import uuid
from time import monotonic, perf_counter

from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.artifacts import (
    ArtifactUnavailableError,
    UnsafeArtifactPathError,
    bundle_textured_mesh,
    open_downloadable_artifact,
    rebase_output_paths,
    select_byte_range,
)
from app.colmap_runner import (
    ColmapConfig,
    run_colmap_dense_pipeline,
    run_colmap_pipeline,
    run_colmap_stereo_fusion,
)
from app.density_budget import PointCloudLimitError, inspect_ply_point_budget
from app.early_start import EarlyStart, EarlyWork, discard
from app.job_recovery import rebuild_damaged_records, reconcile_interrupted_jobs
from app.heavy_work import (
    HeavyWorkBusy,
    HeavyWorkUnavailable,
    Reservation,
    end_abandoned_tools,
    end_running_tools,
    freed_count,
    heavy_work,
    reserve_heavy_work,
    wait_for_admission,
)
from app.job_line import JobLine
from app.jobs import InvalidScanIDError, JobClaimError, JobStore
from app.mask_undistorter import convert_capture_mask_set
from app.mask_generator import MaskGenerationError, generate_mask_proposals
from app.mask_alignment import (
    MaskAlignmentCheckpointError,
    load_mask_alignment_checkpoint,
    publish_mask_alignment_checkpoint,
)
from app.mask_processor import stage_colmap_fusion_masks, validate_openmvs_masks
from app.mask_profiles import MaskProfileName, mask_stage_profile
from app.mask_review import (
    MaskReviewBlockedError,
    MaskReviewError,
    approve_mask_review,
    load_mask_review,
    reject_mask_review,
)
from app.openmvs_runner import (
    OpenMVSConfig,
    OpenMVSDepthError,
    OpenMVSScopeMode,
    inspect_openmvs_dense_cloud,
    openmvs_mesh_input_cloud_path,
    openmvs_unscoped_cloud_path,
    run_openmvs_pipeline,
    validate_openmvs_config_masks,
)
from app.point_cloud_preview import (
    OPENMVS_CLOUDS,
    ensure_preview,
    list_artifacts_with_previews,
    outputs_with_previews,
)
from app.reconstruction_region import (
    ReconstructionRegion,
    ReconstructionRegionError,
    ReconstructionRegionNotFoundError,
    ReconstructionRegionRevisionError,
    load_reconstruction_region,
    save_reconstruction_region,
)
from app.reconstruction_region_application import (
    record_region_application,
    verify_point_cloud_in_region,
    write_openmvs_roi_file,
)
from app.resumable_upload import ResumableUploadError, ResumableUploads
from app.scan_package import validate_and_report_scan
from app.scan_metadata import load_scan_metadata
from app.scan_validator import (
    ScanValidationError,
    find_scan_root,
)
from app.schemas import JobRecord, ScanArtifact
from app.sparse_review import load_sparse_review_checkpoint, publish_sparse_review_checkpoint
from app.storage import safe_extract_zip
from app.upload_lifecycle import store_job_upload
from app.object_box import (
    ObjectBoxError,
    ObjectBoxOptions,
    apply_object_box,
    check_object_box_workspace,
    clear_object_box_checkpoint,
    frame_for_box,
    load_object_box_checkpoint,
    needs_object_box,
    object_box_checkpoint_time,
    parse_object_box_request,
    publish_object_box_checkpoint,
)
from app.model_library import publish_to_library
from app.object_pipeline import ObjectPresetName, reconstruct_object
from app.mask_authoring import load_mask_authoring_plan, single_box_selection
from app.scan_package import PreparedScanPackage
from app.retro_style import RetroStyle, TRIANGLE_BUDGETS


@asynccontextmanager
async def lifespan(_: FastAPI):
    jobs.claim_folder()
    job_line.open()
    close_job_line_on_stop_signal()
    end_abandoned_tools(str(BASE_DIR.resolve()))
    rebuild_damaged_records(jobs, processing_dir=PROCESSING_DIR, completed_dir=COMPLETED_DIR)
    recover_uploads()
    queued = queued_object_jobs()
    reconcile_interrupted_jobs(
        jobs,
        processing_dir=PROCESSING_DIR,
        completed_dir=COMPLETED_DIR,
        failed_dir=FAILED_DIR,
        queued=set(queued),
    )
    # Everyone joins the line before anyone starts, so the order survives a restart.
    job_line.join(*queued)
    for scan_id, options in queued.items():
        start_object_job(scan_id, options)
    discard_early_leftovers()
    offer_early_start()
    cleaning = asyncio.create_task(uploads.keep_clean())
    yield
    cleaning.cancel()
    job_line.close()
    await run_in_threadpool(early_start.make_way)
    await run_in_threadpool(end_running_tools)
    # Give the running job a moment to record how it ended or finish publishing.
    if await run_in_threadpool(job_line.running.acquire, timeout=STOP_GRACE_SECONDS):
        job_line.running.release()
    jobs.release_folder()


app = FastAPI(title="3D Scan Reconstruction Backend", lifespan=lifespan)
logger = logging.getLogger("uvicorn.error")

BASE_DIR = Path(os.environ.get("SCANNER_SCANS_DIR", "scans"))
INCOMING_DIR = BASE_DIR / "incoming"
PROCESSING_DIR = BASE_DIR / "processing"
COMPLETED_DIR = BASE_DIR / "completed"
FAILED_DIR = BASE_DIR / "failed"
JOBS_DIR = BASE_DIR / "jobs"

for directory in [INCOMING_DIR, PROCESSING_DIR, COMPLETED_DIR, FAILED_DIR, JOBS_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

jobs = JobStore(JOBS_DIR)
job_line = JobLine(lambda order: jobs.save_line(order))
early_start = EarlyStart()
# Inside incoming, so a finished upload is moved there without copying.
uploads = ResumableUploads(INCOMING_DIR / "resumable")

# "one_box" sends every Object upload through the one-box flow, including
# uploads from phone builds that still request the older review steps.
OBJECT_UPLOAD_POLICY = os.environ.get("SCANNER_OBJECT_UPLOADS", "").strip().lower()
if OBJECT_UPLOAD_POLICY not in ("", "one_box"):
    raise RuntimeError("SCANNER_OBJECT_UPLOADS must be unset or 'one_box'")
# "on" also keeps COLMAP's own dense cloud, which adds hours to a Scene scan.
COLMAP_DENSE_CLOUD = os.environ.get("SCANNER_COLMAP_DENSE_CLOUD", "").strip().lower()
if COLMAP_DENSE_CLOUD not in ("", "on"):
    raise RuntimeError("SCANNER_COLMAP_DENSE_CLOUD must be unset or 'on'")
# "on" does the steps that need no box while a scan waits for its box.
EARLY_START = os.environ.get("SCANNER_EARLY_START", "").strip().lower()
if EARLY_START not in ("", "on"):
    raise RuntimeError("SCANNER_EARLY_START must be unset or 'on'")
# A scan whose box never came is not prepared again at every start of the backend.
EARLY_START_MAX_AGE = timedelta(days=1)
# Finished models are also copied here, one folder per scan. Unset: no copy.
LIBRARY_DIR = (
    Path(os.environ["SCANNER_LIBRARY_DIR"]).expanduser().absolute()
    if os.environ.get("SCANNER_LIBRARY_DIR") else None
)
ADMISSION_POLL_SECONDS = 5.0
ADMISSION_WAIT_SECONDS = 12 * 60 * 60
# Shorter than TimeoutStopSec in the service file, which ends in a forced kill.
STOP_GRACE_SECONDS = 25.0
PACKAGE_GONE = "The computer no longer has this scan's photos. Upload the scan again."


WEB_DIR = Path(__file__).resolve().parent / "web"


@app.get("/", include_in_schema=False)
def web_app() -> FileResponse:
    """The one page a person needs: upload, draw the box, watch, download."""
    return FileResponse(WEB_DIR / "index.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health_check() -> dict[str, str]:
    """Return a lightweight health response for local development."""
    return {"status": "ok"}


@app.get("/scans", response_model=list[JobRecord])
def list_scan_jobs(limit: int = Query(50, ge=1, le=200)) -> list[JobRecord]:
    """Return recent scan jobs, newest first."""
    return jobs.list(limit=limit)


# Only what the web page's list draws. Leaving out `updated_at` and `message`
# keeps the answer identical while a job merely reports progress.
SUMMARY_FIELDS = ("scan_id", "status", "stage", "image_count", "created_at")


# Declared before /scans/{scan_id}, which would otherwise take this path.
@app.get("/scans/summary")
def list_scan_summaries(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """Return the slim list the web page polls, or 304 when it has not changed.

    The tag is a hash of the answer itself, built from the job records on every
    request, so it cannot outlive a change and survives a backend restart.
    """
    body = json.dumps(
        [{name: getattr(job, name) for name in SUMMARY_FIELDS} for job in jobs.list(limit=limit)],
        separators=(",", ":"),
    ).encode()
    tag = f'"{sha256(body).hexdigest()[:32]}"'
    headers = {"ETag": tag, "Cache-Control": "private, no-cache"}
    # The header may list several tags or carry a W/ prefix added by a proxy.
    if tag in (if_none_match or ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


@dataclass(frozen=True)
class ScanOptions:
    """Checked processing choices for one uploaded scan."""

    run_reconstruction: bool
    run_dense: bool
    run_openmvs: bool
    scope_mode: OpenMVSScopeMode
    use_masks: bool
    mask_profile: MaskProfileName
    review_scope: bool
    object_preset: ObjectPresetName | None
    export_style: Literal["standard", "retro"]
    retro_triangles: int


def scan_options(
    run_reconstruction: bool = Query(False),
    run_dense: bool = Query(False),
    run_openmvs: bool = Query(False),
    scope_mode: OpenMVSScopeMode = Query("auto_roi"),
    use_masks: bool = Query(False),
    mask_profile: MaskProfileName = Query("scene_geometry"),
    review_scope: bool = Query(False),
    object_preset: Annotated[ObjectPresetName | None, Query()] = None,
    export_style: Annotated[Literal["standard", "retro"], Query()] = "standard",
    retro_triangles: Annotated[int, Query(ge=500, le=2000)] = 500,
) -> ScanOptions:
    """Read and check the options every way of uploading a scan accepts."""
    if type(retro_triangles) is not int or retro_triangles not in TRIANGLE_BUDGETS:
        raise HTTPException(status_code=400, detail="Retro triangle budget must be 500, 1000 or 2000.")
    if export_style == "retro" and object_preset is None:
        raise HTTPException(status_code=400, detail="Retro upload export requires an automatic object preset.")
    if export_style != "retro" and retro_triangles != 500:
        raise HTTPException(status_code=400, detail="A Retro triangle budget requires export_style=retro.")
    if object_preset is not None:
        if not run_reconstruction:
            raise HTTPException(status_code=400, detail="An object preset requires explicit reconstruction.")
        if review_scope or use_masks or mask_profile != "scene_geometry" or scope_mode != "auto_roi":
            raise HTTPException(status_code=400, detail="Automatic object presets cannot be combined with manual scope or mask options.")
        run_dense = run_openmvs = True
    if review_scope and not run_reconstruction:
        raise HTTPException(status_code=400, detail="Scope review requires reconstruction.")
    if review_scope and (not run_dense or not run_openmvs):
        raise HTTPException(
            status_code=400,
            detail="Scope review requires dense and OpenMVS reconstruction.",
        )
    return ScanOptions(
        run_reconstruction, run_dense, run_openmvs, scope_mode, use_masks, mask_profile,
        review_scope, object_preset, export_style, retro_triangles,
    )


@app.post("/scans", response_model=JobRecord)
async def upload_scan(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    options: ScanOptions = Depends(scan_options),
) -> JobRecord:
    """Upload a scan package and optionally run reconstruction in the background."""
    return await accept_scan(str(uuid.uuid4()), file, options, background_tasks)


async def accept_scan(
    scan_id: str,
    source: UploadFile | Path,
    options: ScanOptions,
    background_tasks: BackgroundTasks,
) -> JobRecord:
    """Create the job for one received package, store its ZIP and start the work."""
    jobs.create(scan_id)
    incoming_zip = INCOMING_DIR / f"{scan_id}.zip"

    try:
        await store_job_upload(
            source,
            incoming_zip,
            scan_id=scan_id,
            jobs=jobs,
        )
    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail="Unable to store uploaded scan package",
        ) from error

    if options.run_reconstruction:
        background_tasks.add_task(
            process_scan,
            scan_id,
            incoming_zip,
            options.run_dense,
            options.run_openmvs,
            options.scope_mode,
            options.use_masks,
            options.review_scope,
            options.mask_profile,
            options.object_preset,
            export_style=options.export_style,
            retro_triangles=options.retro_triangles,
        )
        return jobs.update(
            scan_id,
            status="processing",
            stage="queued",
            message="Scan queued for processing.",
        )

    return await run_in_threadpool(validate_uploaded_scan, scan_id, incoming_zip)


@app.exception_handler(ResumableUploadError)
async def resumable_upload_refused(_: Request, error: ResumableUploadError) -> JSONResponse:
    # Browsers silently repeat a request whose reused connection dropped. Closing
    # stops them sending the rest of a body that has already been refused.
    return JSONResponse({"detail": str(error)}, status_code=error.status_code,
                        headers={"Connection": "close"})


@app.post("/uploads")
async def begin_upload(
    size: int = Query(ge=1),
    options: ScanOptions = Depends(scan_options),
) -> dict[str, object]:
    """Open a resumable upload of one scan package with the options of POST /scans."""
    return {"upload_id": uploads.begin(size, asdict(options)), "offset": 0}


@app.post("/uploads/{upload_id}/resume")
async def resume_upload(upload_id: uuid.UUID) -> dict[str, int]:
    """Take over from a lost connection and return the byte to continue from."""
    return {"offset": await uploads.resume(str(upload_id))}


@app.patch("/uploads/{upload_id}")
async def append_to_upload(
    upload_id: uuid.UUID, request: Request, offset: int = Query(ge=0)
) -> dict[str, int]:
    """Append the raw request body at ``offset``, straight to disk."""
    declared = request.headers.get("content-length")
    return {"offset": await uploads.append(
        str(upload_id), offset, request.stream(),
        content_length=int(declared) if declared is not None else None,
    )}


@app.post("/uploads/{upload_id}/finish", response_model=JobRecord)
async def finish_upload(upload_id: uuid.UUID, background_tasks: BackgroundTasks) -> JobRecord:
    """Turn a complete upload into a scan job; repeating the request is harmless."""
    scan_id = str(upload_id)
    try:
        # The scan keeps the upload's id, so a client that missed the first
        # answer gets the same job instead of a second one.
        return jobs.read(scan_id)
    except KeyError:
        upload = uploads.completed(scan_id)
    record = await accept_scan(scan_id, upload.path, ScanOptions(**upload.options), background_tasks)
    uploads.discard(scan_id)
    return record


@app.delete("/uploads/{upload_id}")
async def cancel_upload(upload_id: uuid.UUID) -> dict[str, str]:
    """Forget an unfinished upload and free its disk space."""
    try:
        jobs.read(str(upload_id))
    except KeyError:
        await uploads.cancel(str(upload_id))
        return {"deleted": str(upload_id)}
    raise HTTPException(status_code=409, detail="This upload is already a scan.")


def recover_uploads() -> None:
    """Drop upload leftovers at startup, before interrupted jobs are reconciled."""
    for upload_id in uploads.remove_abandoned():
        try:
            record = jobs.read(upload_id)
        except (KeyError, ValueError):
            continue
        if record.status == "received":
            # Stopped before the ZIP was moved: undo, so the client can finish again.
            (INCOMING_DIR / f"{upload_id}.zip").unlink(missing_ok=True)
            jobs.delete(upload_id)
        else:
            uploads.discard(upload_id)


def validate_uploaded_scan(scan_id: str, incoming_zip: Path) -> JobRecord:
    """Own the blocking validation lifecycle independently of the HTTP event loop."""
    processing_dir: Path | None = None
    try:
        jobs.update(
            scan_id,
            status="processing",
            stage="validating",
            message="Validating scan package.",
        )
        processing_dir = prepare_processing_dir(scan_id, incoming_zip)
        scan_root = find_scan_root(processing_dir)
        package = validate_and_report_scan(scan_root)
        report = package.validation
        completed_dir = move_to_completed(scan_id, processing_dir)
        completed_scan_root = find_scan_root(completed_dir)
        outputs = {
            "package_dir": str(completed_dir),
            "scan_report": str(completed_scan_root / "metadata" / "scan_report.json"),
        }

        return jobs.update(
            scan_id,
            status="validated",
            message="Scan package validated. Reconstruction was not requested.",
            image_count=report.image_count,
            frame_count=report.frame_count,
            outputs=outputs,
        )
    except Exception as error:
        return record_processing_failure(scan_id, processing_dir, error)


@app.get("/scans/{scan_id}", response_model=JobRecord)
def get_scan_status(scan_id: str) -> JobRecord:
    try:
        return jobs.read(scan_id)
    except InvalidScanIDError as error:
        raise HTTPException(status_code=400, detail="Invalid scan id") from error
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Unknown scan id") from error


@app.get("/scans/{scan_id}/scope")
def get_scan_scope(scan_id: str) -> dict[str, object]:
    record = get_scan_status(scan_id)
    scan_root = _stored_scan_root(scan_id, record)
    try:
        region = load_reconstruction_region(scan_root)
    except ReconstructionRegionNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ReconstructionRegionError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"scan_id": scan_id, "region": region.as_dict()}


@app.put("/scans/{scan_id}/scope")
def put_scan_scope(
    scan_id: str,
    payload: dict[str, object] = Body(...),
) -> dict[str, object]:
    record = get_scan_status(scan_id)
    if record.status != "processing" or record.stage != "awaiting_scope":
        raise HTTPException(
            status_code=409,
            detail="The scan is not awaiting reconstruction-scope review.",
        )
    scan_root = _active_scan_root(scan_id)
    try:
        region = ReconstructionRegion.from_dict(payload)
        region_path = save_reconstruction_region(scan_root, region)
    except ReconstructionRegionRevisionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ReconstructionRegionError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    outputs = dict(record.outputs)
    outputs["reconstruction_region"] = str(region_path)
    jobs.update(
        scan_id,
        status="processing",
        stage="awaiting_scope",
        message=f"Reconstruction scope revision {region.revision} is ready.",
        outputs=outputs,
    )
    return {"scan_id": scan_id, "region": region.as_dict()}


@app.get("/scans/{scan_id}/mask-review")
def get_scan_mask_review(scan_id: str) -> dict[str, object]:
    record = get_scan_status(scan_id)
    scan_root = _stored_scan_root(scan_id, record)
    try:
        return load_mask_review(scan_root)
    except MaskReviewError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/scans/{scan_id}/mask-review/approve", response_model=JobRecord)
def approve_scan_mask_review(
    scan_id: str,
    background_tasks: BackgroundTasks,
) -> JobRecord:
    record = get_scan_status(scan_id)
    if record.status != "processing" or record.stage not in {
        "awaiting_masks", "awaiting_scope"
    }:
        raise HTTPException(status_code=409, detail="The scan is not awaiting review.")
    reservation = None
    if record.stage == "awaiting_masks":
        try:
            with early_start.held_off():
                reservation = reserve_heavy_work(f"API foreground alignment {scan_id}")
        except HeavyWorkBusy as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    try:
        return _approve_scan_mask_review(scan_id, record, background_tasks, reservation)
    except BaseException:
        if reservation is not None:
            reservation.close()
        raise


def _approve_scan_mask_review(
    scan_id: str, record: JobRecord, background_tasks: BackgroundTasks,
    reservation: Reservation | None,
) -> JobRecord:
    scan_root = _active_scan_root(scan_id)
    try:
        approve_mask_review(scan_root)
        validate_and_report_scan(scan_root)
    except MaskReviewBlockedError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (MaskReviewError, ScanValidationError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    outputs = dict(record.outputs)
    report_path = outputs.pop("mask_generation_report", None)
    if report_path is not None:
        outputs["mask_review_report"] = report_path
    reviewed = jobs.update(
        scan_id,
        status="processing",
        stage=record.stage,
        message=(
            "Masks approved. Starting foreground-only camera alignment."
            if record.stage == "awaiting_masks"
            else "Mask review approved. Set or confirm the 3D region, then continue."
        ),
        outputs=outputs,
    )
    if record.stage == "awaiting_masks":
        try:
            claimed = jobs.claim(
                scan_id,
                expected_status="processing",
                expected_stage="awaiting_masks",
                status="processing",
                stage="reconstructing",
                message="Masks approved. Running foreground-only COLMAP alignment.",
            )
        except JobClaimError as error:
            raise HTTPException(status_code=409, detail="This scan has already resumed.") from error
        assert reservation is not None
        background_tasks.add_task(reservation.run, resume_masked_alignment, scan_id)
        return claimed
    return reviewed


@app.post("/scans/{scan_id}/mask-review/reject", response_model=JobRecord)
def reject_scan_mask_review(scan_id: str) -> JobRecord:
    record = get_scan_status(scan_id)
    if record.status != "processing" or record.stage not in {
        "awaiting_masks", "awaiting_scope"
    }:
        raise HTTPException(status_code=409, detail="The scan is not awaiting review.")
    scan_root = _active_scan_root(scan_id)
    try:
        reject_mask_review(scan_root)
    except MaskReviewError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return jobs.update(
        scan_id,
        status="processing",
        stage=record.stage,
        message="Mask proposals rejected. Correct the saved scan masks and upload a new job.",
    )


@app.post("/scans/{scan_id}/resume", response_model=JobRecord)
def resume_scan_job(scan_id: str, background_tasks: BackgroundTasks) -> JobRecord:
    """Continue an awaiting job from its saved sparse model and reviewed region."""
    record = get_scan_status(scan_id)
    if record.status != "processing" or record.stage != "awaiting_scope":
        raise HTTPException(status_code=409, detail="The scan is not awaiting scope review.")
    scan_root = _active_scan_root(scan_id)
    try:
        load_reconstruction_region(scan_root)
        checkpoint = load_sparse_review_checkpoint(scan_root)
    except (ReconstructionRegionError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if not checkpoint.run_dense or not checkpoint.run_openmvs:
        raise HTTPException(
            status_code=409,
            detail="This checkpoint cannot produce a region-scoped textured mesh.",
        )
    if record.outputs.get("mask_generation_report"):
        raise HTTPException(
            status_code=409,
            detail="Generated mask proposals are awaiting sampled review before reconstruction can resume.",
        )
    try:
        claimed = jobs.claim(
            scan_id,
            expected_status="processing",
            expected_stage="awaiting_scope",
            status="processing",
            stage="reconstructing",
            message="Reviewed region saved. Continuing dense reconstruction.",
        )
    except JobClaimError as error:
        raise HTTPException(status_code=409, detail="This scan has already resumed.") from error
    background_tasks.add_task(resume_scoped_scan, scan_id)
    return claimed


@app.post("/scans/{scan_id}/object-box", response_model=JobRecord)
def start_object_from_box(
    scan_id: str,
    background_tasks: BackgroundTasks,
    payload: dict[str, object] = Body(...),
) -> JobRecord:
    """Accept one box on one photo and start the paused Object job."""
    record = get_scan_status(scan_id)
    if record.status != "processing" or record.stage != "awaiting_box":
        raise HTTPException(status_code=409, detail="The scan is not waiting for an object box.")
    scan_root = _active_scan_root(scan_id)
    try:
        defaults = load_object_box_checkpoint(scan_root)
        check_object_box_workspace(scan_root)
    except ObjectBoxError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    try:
        request = parse_object_box_request(payload, defaults)
        frame_for_box(scan_root, request.frame_id)
    except ObjectBoxError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        claimed = jobs.claim(
            scan_id,
            expected_status="processing",
            expected_stage="awaiting_box",
            status="processing",
            stage="reconstructing",
            message="Box saved. Starting.",
        )
    except JobClaimError as error:
        raise HTTPException(status_code=409, detail="This scan has already started.") from error
    try:
        applied = apply_object_box(scan_root, request.frame_id, request.box)
    except ObjectBoxError as error:
        # Nothing in the workspace changed, so the same job can take a box again.
        jobs.update(scan_id, status="processing", stage="awaiting_box",
                    message="The box could not be saved. Draw it again to retry.")
        raise HTTPException(status_code=500, detail=str(error)) from error
    except Exception as error:
        record_processing_failure(scan_id, PROCESSING_DIR / scan_id, error)
        raise HTTPException(
            status_code=500, detail="The box could not be applied to this scan."
        ) from error
    try:
        publish_object_box_checkpoint(scan_root, request.options, "queued")
        validate_and_report_scan(scan_root).record_processing_step("object_box", applied)
    except Exception as error:
        record_processing_failure(scan_id, PROCESSING_DIR / scan_id, error)
        raise HTTPException(
            status_code=500, detail="The box could not be applied to this scan."
        ) from error
    background_tasks.add_task(start_object_job, scan_id, request.options)
    return claimed


@app.get("/scans/{scan_id}/photos")
def list_scan_photos(scan_id: str) -> dict[str, object]:
    """List the photos a client can offer for drawing the object box."""
    scan_root = _stored_scan_root(scan_id, get_scan_status(scan_id))
    try:
        frames = load_scan_metadata(scan_root / "metadata").frames
    except Exception as error:
        raise HTTPException(status_code=409, detail="The scan photos are unavailable.") from error
    return {
        "photos": [
            {"frame_id": frame.id, "width": frame.resolution[0], "height": frame.resolution[1]}
            for frame in frames
        ]
    }


@app.get("/scans/{scan_id}/photos/{frame_id}")
def get_scan_photo(
    scan_id: str,
    frame_id: int,
    max_size: int = Query(1280, ge=64, le=2048),
) -> Response:
    """Serve a reduced copy of one saved photo; box coordinates stay normalized."""
    from PIL import Image

    scan_root = _stored_scan_root(scan_id, get_scan_status(scan_id))
    try:
        frame = frame_for_box(scan_root, frame_id)
    except ObjectBoxError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=409, detail="The scan photos are unavailable.") from error
    images_dir = scan_root / "images"
    path = scan_root / frame.image
    if (
        path.parent != images_dir or images_dir.is_symlink()
        or path.is_symlink() or not path.is_file()
    ):
        raise HTTPException(status_code=404, detail="That photo is unavailable.")
    try:
        with Image.open(path) as image:
            image.draft("RGB", (max_size, max_size))
            reduced = image.convert("RGB")
            reduced.thumbnail((max_size, max_size))
            buffer = BytesIO()
            reduced.save(buffer, "JPEG", quality=85)
    except Exception as error:
        raise HTTPException(status_code=409, detail="That photo could not be read.") from error
    return Response(
        buffer.getvalue(),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/scans/{scan_id}/thumbnail")
def get_scan_thumbnail(
    scan_id: str,
    max_size: int = Query(256, ge=64, le=1024),
    accept: Annotated[str | None, Header()] = None,
) -> Response:
    """A small picture of the scan: the finished model, else its first photo."""
    from PIL import Image

    scan_root = _stored_scan_root(scan_id, get_scan_status(scan_id))
    # The model's picture is transparent, which WebP keeps in far fewer bytes than PNG.
    formats = ("WEBP", "PNG") if "image/webp" in (accept or "") else ("PNG",)
    candidates = [(scan_root / "exports/model", "preview.png", image_format) for image_format in formats]
    try:
        frames = load_scan_metadata(scan_root / "metadata").frames
    except Exception:
        frames = ()
    if frames:
        first = Path(frames[0].image)
        if len(first.parts) == 2 and first.parts[0] == "images":
            candidates.append((scan_root / "images", first.name, "JPEG"))
    for directory, name, image_format in candidates:
        path = directory / name
        if directory.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        try:
            with Image.open(path) as image:
                image.draft("RGB", (max_size, max_size))
                reduced = image.convert("RGB" if image_format == "JPEG" else "RGBA")
                reduced.thumbnail((max_size, max_size))
                buffer = BytesIO()
                reduced.save(buffer, image_format, **{"JPEG": {"quality": 80}, "WEBP": {"quality": 90}}.get(image_format, {}))
        except Exception:
            continue
        return Response(
            buffer.getvalue(),
            media_type=f"image/{image_format.lower()}",
            headers={"Cache-Control": "private, max-age=60", "Vary": "Accept"},
        )
    raise HTTPException(status_code=404, detail="No picture is available for this scan.")


@app.post("/scans/{scan_id}/again", response_model=JobRecord)
def scan_again(scan_id: str, background_tasks: BackgroundTasks) -> JobRecord:
    """Make a new scan from the package of an ended one, without another upload."""
    record = get_scan_status(scan_id)
    if record.status not in ("validated", "complete", "failed"):
        raise HTTPException(status_code=409, detail="This scan is still being processed.")
    package = INCOMING_DIR / f"{scan_id}.zip"
    if package.is_symlink() or not package.is_file():
        raise HTTPException(status_code=404, detail=PACKAGE_GONE)
    scene = _is_scene_scan(scan_id, record)
    new_id = str(uuid.uuid4())
    incoming_zip = INCOMING_DIR / f"{new_id}.zip"
    jobs.create(new_id)
    try:
        # A second name for the same file takes no time or space, and deleting
        # either scan leaves the other one its package.
        os.link(package, incoming_zip, follow_symlinks=False)
        queued = jobs.update(new_id, status="processing", stage="queued",
                             message="Scan queued for processing.")
    except OSError as error:
        incoming_zip.unlink(missing_ok=True)
        jobs.delete(new_id)
        if isinstance(error, FileNotFoundError):
            raise HTTPException(status_code=404, detail=PACKAGE_GONE) from error
        raise HTTPException(status_code=500, detail=f"The scan could not be started again: {error}") from error
    # The same choices as a new upload: the page's for an Object scan, the phone's for a Scene.
    background_tasks.add_task(process_scan, new_id, incoming_zip, True, True,
                              review_scope=scene, object_preset=None if scene else "preview")
    return queued


def _is_scene_scan(scan_id: str, record: JobRecord) -> bool:
    try:
        metadata = load_scan_metadata(_stored_scan_root(scan_id, record) / "metadata")
    except (HTTPException, OSError, ValueError):
        # Nothing readable was unpacked, so its new run will say what is wrong.
        return False
    return metadata.session.scan_mode == "scene_scan"


@app.delete("/scans/{scan_id}")
def delete_scan(scan_id: str) -> dict[str, str]:
    """Remove a finished or not-yet-started scan: its upload, working files and record.

    A copy in the model library is kept. Jobs doing work cannot be deleted.
    """
    record = get_scan_status(scan_id)
    waiting = record.status == "processing" and record.stage == "awaiting_box"
    if record.status not in ("validated", "complete", "failed") and not waiting:
        raise HTTPException(status_code=409, detail="A scan that is being processed cannot be deleted.")
    if waiting:
        # Leaving the pause first means a box sent at the same moment cannot start
        # it. The record stays non-terminal so nothing announces a failure.
        try:
            jobs.claim(scan_id, expected_status="processing", expected_stage="awaiting_box",
                       status="processing", stage="reconstructing", message="Deleting.")
        except JobClaimError as error:
            raise HTTPException(status_code=409, detail="This scan has already started.") from error
        early_start.forget(scan_id)
    workspaces = {PROCESSING_DIR / scan_id, COMPLETED_DIR / scan_id, FAILED_DIR / scan_id}
    for name in ("package_dir", "interrupted_workspace"):
        declared = record.outputs.get(name)
        if declared is None:
            continue
        # Restart recovery can preserve a workspace under a suffixed name.
        path = Path(declared)
        if path.parent.absolute() == FAILED_DIR.absolute() and (
            path.name == scan_id or path.name.startswith(f"{scan_id}-interrupted-")
        ):
            workspaces.add(FAILED_DIR / path.name)
    try:
        for workspace in workspaces:
            if workspace.is_symlink():
                workspace.unlink()
            elif workspace.is_dir():
                shutil.rmtree(workspace)
        (INCOMING_DIR / f"{scan_id}.zip").unlink(missing_ok=True)
        jobs.delete(scan_id)
    except OSError as error:
        if waiting:
            # A terminal record keeps the scan deletable on the next attempt.
            jobs.update(scan_id, status="failed",
                        message=f"The scan could not be fully deleted: {error}")
        raise HTTPException(status_code=500, detail=f"The scan could not be fully deleted: {error}") from error
    return {"deleted": scan_id}


@app.get("/scans/{scan_id}/artifacts", response_model=list[ScanArtifact])
def list_scan_artifacts(scan_id: str) -> list[ScanArtifact]:
    record = get_scan_status(scan_id)
    try:
        artifacts = list_artifacts_with_previews(
            record.outputs,
            allowed_package_roots=(PROCESSING_DIR, COMPLETED_DIR, FAILED_DIR),
            # Scans finished before previews existed get theirs on first listing.
            create=record.status == "complete",
        )
    except ArtifactUnavailableError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UnsafeArtifactPathError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return [
        ScanArtifact(
            name=artifact.name,
            relative_path=artifact.relative_path,
            filename=artifact.filename,
            byte_count=artifact.byte_count,
            media_type=artifact.media_type,
        )
        for artifact in artifacts
    ]


@app.get("/scans/{scan_id}/files/{relative_path:path}")
def download_scan_file(scan_id: str, relative_path: str, request: Request) -> StreamingResponse:
    record = get_scan_status(scan_id)
    try:
        opened = open_downloadable_artifact(
            outputs_with_previews(record.outputs),
            relative_path,
            allowed_package_roots=(PROCESSING_DIR, COMPLETED_DIR, FAILED_DIR),
        )
    except ArtifactUnavailableError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except UnsafeArtifactPathError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    encoded_filename = quote(opened.descriptor.filename, safe="")
    size = opened.descriptor.byte_count
    headers = {
        "Content-Disposition": "attachment; filename*=UTF-8''" + encoded_filename,
        "Accept-Ranges": "bytes",
        "ETag": opened.etag,
    }

    def condition(name: str) -> str:
        return ",".join(request.headers.getlist(name))

    try:
        # Both conditions keep a client from joining parts of two versions:
        # If-Match refuses the request, If-Range restarts it from byte zero.
        if_match = [tag.strip() for tag in condition("if-match").split(",")]
        if if_match != [""] and "*" not in if_match and opened.etag not in if_match:
            raise HTTPException(status_code=412, detail="This file has changed.",
                                headers={"ETag": opened.etag})
        selected = None
        if condition("if-range") in ("", opened.etag):
            try:
                selected = select_byte_range(condition("range"), size)
            except ValueError as error:
                raise HTTPException(
                    status_code=416, detail=str(error),
                    headers={"ETag": opened.etag, "Content-Range": f"bytes */{size}"},
                ) from error
        start, length = selected or (0, size)
        if selected:
            headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{size}"
        headers["Content-Length"] = str(length)
        opened.file.seek(start)
        return StreamingResponse(
            _stream_artifact(opened.file, length),
            status_code=206 if selected else 200,
            media_type=opened.descriptor.media_type,
            headers=headers,
            background=BackgroundTask(opened.file.close),
        )
    except BaseException:
        opened.file.close()
        raise


def _stream_artifact(
    file: BinaryIO, remaining: int, chunk_size: int = 1024 * 1024
) -> Iterator[bytes]:
    try:
        while remaining and (chunk := file.read(min(chunk_size, remaining))):
            remaining -= len(chunk)
            yield chunk
    finally:
        file.close()


def process_scan(
    scan_id: str,
    incoming_zip: Path,
    run_dense: bool,
    run_openmvs: bool,
    scope_mode: OpenMVSScopeMode = "auto_roi",
    use_masks: bool = False,
    review_scope: bool = False,
    mask_profile: MaskProfileName = "scene_geometry",
    object_preset: ObjectPresetName | None = None,
    *,
    export_style: Literal["standard", "retro"] = "standard",
    retro_triangles: int = 500,
) -> None:
    prepared: PreparedUpload | None = None
    if object_preset is not None or OBJECT_UPLOAD_POLICY == "one_box":
        # Unpacking and checking a package is light work. Doing it before
        # admission lets a new upload wait for its box while another job runs.
        prepared = _prepare_upload(scan_id, incoming_zip)
        if prepared is None:
            return
        if object_preset is None and prepared.package.validation.scan_mode == "object_scan":
            object_preset = "preview"
        if object_preset is not None:
            _stage_object_job(
                scan_id, prepared, ObjectBoxOptions(object_preset, export_style, retro_triangles)
            )
            return
    try:
        with early_start.held_off(), heavy_work(f"API reconstruction {scan_id}"):
            _process_scan(scan_id, incoming_zip, run_dense, run_openmvs,
                          scope_mode, use_masks, review_scope, mask_profile, prepared=prepared)
    except HeavyWorkBusy as error:
        record_processing_failure(
            scan_id, prepared.processing_dir if prepared is not None else None, error
        )


@dataclass(frozen=True)
class PreparedUpload:
    processing_dir: Path
    scan_root: Path
    package: PreparedScanPackage


def _prepare_upload(scan_id: str, incoming_zip: Path) -> PreparedUpload | None:
    """Unpack and validate an upload; a failure is recorded and returns None."""
    processing_dir: Path | None = None
    try:
        jobs.update(
            scan_id,
            status="processing",
            stage="validating",
            message="Validating scan package.",
        )
        processing_dir = prepare_processing_dir(scan_id, incoming_zip)
        scan_root = find_scan_root(processing_dir)
        # Only this backend may declare a job paused or queued.
        clear_object_box_checkpoint(scan_root)
        return PreparedUpload(processing_dir, scan_root, validate_and_report_scan(scan_root))
    except Exception as error:
        record_processing_failure(scan_id, processing_dir, error)
        return None


def _stage_object_job(scan_id: str, prepared: PreparedUpload, options: ObjectBoxOptions) -> None:
    """Start at once when the package carries its box; otherwise pause for one."""
    report = prepared.package.validation
    try:
        if report.scan_mode != "object_scan":
            raise ValueError(
                "The one-box flow needs an Object scan; this capture was saved in Scene mode."
            )
        if needs_object_box(prepared.scan_root):
            check_object_box_workspace(prepared.scan_root)
            publish_object_box_checkpoint(prepared.scan_root, options)
            jobs.update(
                scan_id,
                status="processing",
                stage="awaiting_box",
                message="Draw one box around the object to start.",
                image_count=report.image_count,
                frame_count=report.frame_count,
                outputs={
                    "package_dir": str(prepared.processing_dir),
                    "scan_report": str(prepared.package.report_path),
                },
            )
            offer_early_start()
            return
        if report.reconstruction_scope is not None:
            # The package chose its box but still carries a capture-time
            # outline. Re-applying the same box sets that outline aside.
            metadata_dir = prepared.scan_root / "metadata"
            plan = load_mask_authoring_plan(metadata_dir, load_scan_metadata(metadata_dir).frames)
            selected, box = single_box_selection(plan)
            applied = apply_object_box(prepared.scan_root, selected.frame_id, box)
            validate_and_report_scan(prepared.scan_root).record_processing_step("object_box", applied)
        publish_object_box_checkpoint(prepared.scan_root, options, "queued")
    except Exception as error:
        record_processing_failure(scan_id, prepared.processing_dir, error)
        return
    start_object_job(scan_id, options)


def offer_early_start() -> None:
    """Let an idle computer begin on a scan that still waits for its box."""
    if EARLY_START != "on":
        return
    try:
        early_start.offer(next_early_work)
    except Exception:
        # A head start is optional: it must never fail a scan or stop the backend.
        logger.exception("Early work could not start")


def discard_early_leftovers() -> None:
    """Free what an earlier run of the backend prepared: nothing vouches for it now."""
    for record in jobs.list_active():
        if record.stage == "awaiting_box":
            with suppress(HTTPException, OSError):
                discard(_active_scan_root(record.scan_id))


def next_early_work() -> EarlyWork | None:
    """Pick the newest scan waiting for its box, or none while a job wants the computer."""
    if job_line.closed or not job_line.is_empty():
        return None
    oldest = datetime.now(timezone.utc) - EARLY_START_MAX_AGE
    for record in jobs.list_active():
        if record.stage != "awaiting_box" or not record.image_count or not early_start.needs(record.scan_id):
            continue
        if record.created_at is None or datetime.fromisoformat(record.created_at) < oldest:
            continue
        try:
            scan_root = _active_scan_root(record.scan_id)
            options = load_object_box_checkpoint(scan_root)
            return EarlyWork(record.scan_id, scan_root, options.preset, record.image_count)
        except (HTTPException, ObjectBoxError):
            continue
    return None


def queued_object_jobs() -> dict[str, ObjectBoxOptions]:
    """Find jobs that had their box and were only waiting for the computer, in line order."""
    queued: dict[str, ObjectBoxOptions] = {}
    submitted: dict[str, int] = {}
    for record in jobs.list_active():
        if record.status != "processing" or record.stage not in ("validating", "reconstructing"):
            continue
        workspace = PROCESSING_DIR / record.scan_id
        if workspace.is_symlink() or not workspace.is_dir():
            continue
        try:
            scan_root = find_scan_root(workspace)
            queued[record.scan_id] = load_object_box_checkpoint(scan_root, "queued")
            submitted[record.scan_id] = object_box_checkpoint_time(scan_root)
        except (OSError, ObjectBoxError, ScanValidationError):
            continue
    # File times only place jobs the saved order does not know; the clock may have moved.
    place = {scan_id: index for index, scan_id in enumerate(jobs.load_line())}
    return dict(sorted(queued.items(), key=lambda job: (
        place.get(job[0], len(place)), submitted.get(job[0], 0), job[0])))


def close_job_line_on_stop_signal() -> None:
    """Stop the next job from starting as soon as the backend is told to stop.

    The same signal ends the running job's native tools. The server only reaches
    its own shutdown later, and by then the next job would have started and been lost.
    """
    if current_thread() is not main_thread():
        return
    for number in (signal.SIGINT, signal.SIGTERM):
        server_handler = signal.getsignal(number)
        if not callable(server_handler):
            continue

        def handler(number, frame, server_handler=server_handler):
            job_line.close()
            server_handler(number, frame)

        signal.signal(number, handler)


def start_object_job(scan_id: str, options: ObjectBoxOptions) -> Thread:
    """Run the job on its own thread: a job in line must not use up a request thread."""
    job_line.join(scan_id)
    thread = Thread(target=run_object_job, args=(scan_id, options),
                    name=f"object-job-{scan_id}", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        job_line.leave(scan_id)  # Out of threads: queued for the next start, not in the way.
        raise
    return thread


def run_object_job(scan_id: str, options: ObjectBoxOptions) -> None:
    """Wait in line for the shared admission, then reconstruct. One heavy job runs at a time."""
    job_line.join(scan_id)
    try:
        reservation = _wait_for_turn(scan_id, options.preset)
        job_line.admitted()
        with job_line.running:
            if job_line.closed:
                reservation.close()
                return
            reservation.run(_run_object_job, scan_id, options)
    except HeavyWorkBusy as error:
        if not job_line.closed:
            record_processing_failure(scan_id, PROCESSING_DIR / scan_id, error)
    finally:
        # Finished, failed or crashed: never hold up the jobs behind.
        job_line.leave(scan_id)
    offer_early_start()


def _wait_for_turn(scan_id: str, preset: ObjectPresetName) -> Reservation:
    """Return the admission, or raise HeavyWorkBusy when waiting is over or pointless."""
    deadline = monotonic() + ADMISSION_WAIT_SECONDS
    announced = False
    waiting = HeavyWorkBusy("Scanner is busy: another model is ahead of this one.")
    while True:
        if job_line.closed:
            raise waiting  # Not recorded: the job stays queued for the next start.
        freed = freed_count()
        if job_line.may_ask(scan_id):
            try:
                return (early_start.make_way(scan_id, preset)
                        or reserve_heavy_work(f"API object reconstruction {scan_id}"))
            except HeavyWorkUnavailable:
                raise
            except HeavyWorkBusy as error:
                waiting = error
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise waiting
        if not announced:
            reason = str(waiting).replace(" Wait for it to finish, then retry manually.", "")
            try:
                jobs.update(
                    scan_id,
                    status="processing",
                    stage="reconstructing",
                    message=f"Waiting to start automatically. {reason}",
                )
                announced = True
            except OSError:
                pass  # A full disk must not cost the job its place; say it next time.
        if job_line.is_first(scan_id):
            wait_for_admission(freed, min(ADMISSION_POLL_SECONDS, remaining))
        else:
            job_line.wait_until_first(scan_id, deadline)


def _run_object_job(scan_id: str, options: ObjectBoxOptions) -> None:
    processing_dir = PROCESSING_DIR / scan_id
    try:
        scan_root = find_scan_root(processing_dir)
        # Removing the queued checkpoint is this run's claim. From here native
        # work may exist, so a restart must not start the job again.
        if not clear_object_box_checkpoint(scan_root):
            return
        package = validate_and_report_scan(scan_root)
        report = package.validation
        jobs.update(scan_id, status="processing", stage="reconstructing",
                    message="Starting automatic object reconstruction.")
        outputs = reconstruct_object(
            package, options.preset,
            retro_style=(
                RetroStyle(options.retro_triangles) if options.export_style == "retro" else None
            ),
            progress=lambda message: jobs.update(
                scan_id, status="processing", stage="reconstructing", message=message,
            ),
            early=early_start.work_for(scan_id, scan_root),
        )
        early_start.forget(scan_id)
        _complete_reconstruction(scan_id, processing_dir, scan_root, outputs,
                                 report.image_count, report.frame_count, object_job=True,
                                 retro_requested=options.export_style == "retro")
    except Exception as error:
        record_processing_failure(scan_id, processing_dir, error)


def _process_scan(
    scan_id: str,
    incoming_zip: Path,
    run_dense: bool,
    run_openmvs: bool,
    scope_mode: OpenMVSScopeMode = "auto_roi",
    use_masks: bool = False,
    review_scope: bool = False,
    mask_profile: MaskProfileName = "scene_geometry",
    *,
    prepared: PreparedUpload | None = None,
) -> None:
    processing_dir: Path | None = prepared.processing_dir if prepared is not None else None
    try:
        if prepared is None:
            jobs.update(
                scan_id,
                status="processing",
                stage="validating",
                message="Validating scan package.",
            )
            processing_dir = prepare_processing_dir(scan_id, incoming_zip)
            scan_root = find_scan_root(processing_dir)
            package = validate_and_report_scan(scan_root)
        else:
            scan_root, package = prepared.scan_root, prepared.package
        report = package.validation
        profile = mask_stage_profile(mask_profile)
        proposal_outputs: dict[str, str] = {}
        mask_generation = None
        if getattr(report, "mask_authoring", None) is not None:
            metadata = load_scan_metadata(scan_root / "metadata")
            mask_generation = generate_mask_proposals(scan_root, metadata.frames)
        if mask_generation is not None:
            if not review_scope:
                raise MaskGenerationError(
                    "Post-capture mask proposals require scope review before reconstruction."
                )
            package.record_processing_step(
                "mask_generation",
                {
                    "state": mask_generation.state,
                    "generator": mask_generation.generator,
                    "source_authoring_revision": mask_generation.source_revision,
                    "frame_count": len(mask_generation.frames),
                    "report": str(mask_generation.report_path),
                },
            )
            proposal_outputs["mask_generation_report"] = str(mask_generation.report_path)
            for review_number, review_path in enumerate(mask_generation.review_masks):
                proposal_outputs[f"mask_review_{review_number}"] = str(scan_root / review_path)

        capture_masks_available = report.reconstruction_scope is not None
        if profile.colmap_features and not capture_masks_available:
            if mask_generation is None:
                raise MaskGenerationError(
                    "object_foreground requires a complete reviewed capture-mask set "
                    "or post-capture mask authoring."
                )
            alignment_checkpoint = publish_mask_alignment_checkpoint(
                scan_root,
                run_dense=run_dense,
                run_openmvs=run_openmvs,
                scope_mode=scope_mode,
                use_masks=use_masks,
                review_scope=review_scope,
                mask_profile=profile.name,
            )
            proposal_outputs["mask_alignment_checkpoint"] = str(alignment_checkpoint)
            proposal_outputs["scan_report"] = str(package.report_path)
            proposal_outputs["package_dir"] = str(processing_dir)
            package.record_processing_step(
                "mask_alignment_checkpoint",
                {
                    "state": "awaiting_masks",
                    "mask_profile": profile.name,
                    "checkpoint": str(alignment_checkpoint),
                },
            )
            jobs.update(
                scan_id,
                status="processing",
                stage="awaiting_masks",
                message=(
                    "Mask proposals need correction before foreground alignment."
                    if mask_generation.state == "needs_correction"
                    else "Review masks before foreground-only camera alignment."
                ),
                image_count=report.image_count,
                frame_count=report.frame_count,
                outputs=proposal_outputs,
            )
            return

        jobs.update(
            scan_id,
            status="processing",
            stage="reconstructing",
            message="Running COLMAP reconstruction.",
        )
        started_at = perf_counter()
        capture_masks_available = report.reconstruction_scope is not None
        masks_available = capture_masks_available or use_masks
        capture_mask_path = (
            scan_root / "masks" / "capture"
            if report.reconstruction_scope is not None
            else None
        )
        dense_mask_path = scan_root / "dense" / "masks" if masks_available else None
        colmap_fusion_mask_path = (
            scan_root / "dense" / "colmap_masks" if masks_available else None
        )
        # Without OpenMVS, the fused cloud is the result.
        dense_stereo = COLMAP_DENSE_CLOUD == "on" or not run_openmvs
        mask_conversion = None

        def prepare_dense_masks() -> None:
            nonlocal mask_conversion
            assert dense_mask_path is not None
            conversion_started_at = perf_counter()
            if report.reconstruction_scope is not None:
                if dense_mask_path.is_dir():
                    mask_conversion = validate_openmvs_masks(
                        dense_mask_path, scan_root / "dense" / "images"
                    )
                else:
                    mask_conversion = convert_capture_mask_set(scan_root)
            else:
                mask_conversion = validate_openmvs_masks(
                    dense_mask_path, scan_root / "dense" / "images"
                )
            package.record_processing_step(
                "mask_conversion",
                {
                    "elapsed_seconds": perf_counter() - conversion_started_at,
                    "result": mask_conversion.as_dict(),
                },
            )
            if profile.colmap_stereo_fusion and dense_stereo:
                assert colmap_fusion_mask_path is not None
                stage_colmap_fusion_masks(
                    dense_mask_path,
                    scan_root / "dense" / "images",
                    colmap_fusion_mask_path,
                )

        package.record_processing_step(
            "mask_profile",
            profile.as_dict(
                capture_masks_available=capture_masks_available,
                dense_masks_available=masks_available,
            ),
        )
        colmap_config = ColmapConfig(
            use_gpu=True,
            dense_stereo=dense_stereo,
            feature_mask_path=(
                capture_mask_path
                if masks_available and profile.colmap_features
                else None
            ),
            stereo_fusion_mask_path=(
                colmap_fusion_mask_path
                if masks_available and profile.colmap_stereo_fusion and dense_stereo
                else None
            ),
        )
        colmap_output = run_colmap_pipeline(
            scan_root,
            colmap_config,
            include_dense=run_dense and not review_scope,
            after_undistort=(
                prepare_dense_masks
                if run_dense and not review_scope and dense_mask_path is not None
                else None
            ),
            record=package.record_processing_step,
        )
        package.record_processing_step(
            "colmap",
            {
                "matcher": colmap_config.matcher,
                "use_gpu": colmap_config.use_gpu,
                "include_dense": run_dense and not review_scope,
                "review_scope": review_scope,
                "elapsed_seconds": perf_counter() - started_at,
                "output": str(colmap_output),
                "mask_profile": profile.name,
                "feature_masks": colmap_config.feature_mask_path is not None,
                "dense_stereo": colmap_config.dense_stereo,
                "stereo_fusion_masks": colmap_config.stereo_fusion_mask_path is not None,
            },
        )
        outputs = {
            "colmap_output": str(colmap_output),
            "scan_report": str(package.report_path),
            **proposal_outputs,
        }
        intake_path = scan_root / "metadata" / "colmap_intake.json"
        if intake_path.is_file() and not intake_path.is_symlink():
            outputs["colmap_intake"] = str(intake_path)

        if review_scope:
            checkpoint_outputs = publish_sparse_review_checkpoint(
                scan_root,
                run_dense=run_dense,
                run_openmvs=run_openmvs,
                scope_mode=scope_mode,
                use_masks=use_masks,
                mask_profile=profile.name,
                colmap_executable=colmap_config.executable,
            )
            # Publish the explicit sparse-preview name rather than two output
            # labels pointing at the same PLY artifact.
            outputs.pop("colmap_output", None)
            outputs.update({name: str(path) for name, path in checkpoint_outputs.items()})
            outputs["package_dir"] = str(processing_dir)
            package.record_processing_step(
                "scope_review_checkpoint",
                {
                    "state": "awaiting_scope",
                    "artifacts": {
                        name: str(path) for name, path in checkpoint_outputs.items()
                    },
                },
            )
            jobs.update(
                scan_id,
                status="processing",
                stage="awaiting_scope",
                message=(
                    "Mask proposals need correction before reconstruction can continue."
                    if mask_generation is not None and mask_generation.state == "needs_correction"
                    else "Sparse reconstruction is ready for mask and 3D scope review."
                ),
                image_count=report.image_count,
                frame_count=report.frame_count,
                outputs=outputs,
            )
            return

        if run_openmvs:
            jobs.update(
                scan_id,
                status="processing",
                stage="meshing",
                message="Running OpenMVS mesh reconstruction.",
            )
            auto_masks = report.reconstruction_scope is not None
            mask_path = (
                dense_mask_path
                if masks_available and profile.openmvs_densification
                else None
            )
            started_at = perf_counter()
            openmvs_config = OpenMVSConfig(
                scope_mode=scope_mode,
                mask_path=mask_path,
                texture_use_masks=(
                    masks_available and profile.openmvs_texturing
                ),
            )
            textured_mesh, openmvs_config = _build_textured_mesh(
                scan_id, scan_root, package, colmap_config, openmvs_config
            )
            density_budget = inspect_openmvs_dense_cloud(scan_root, openmvs_config)
            mask_validation = validate_openmvs_config_masks(scan_root, openmvs_config)
            package.record_processing_step(
                "openmvs",
                {
                    "elapsed_seconds": perf_counter() - started_at,
                    "output": str(textured_mesh),
                    "settings": openmvs_config.report_settings(),
                    "density_budget": density_budget.as_dict(),
                    "mask_validation": (
                        mask_validation.as_dict() if mask_validation is not None else None
                    ),
                    "automatic_mask_conversion": auto_masks,
                },
            )
            outputs["colmap_output"] = str(_scene_point_cloud(scan_root, openmvs_config))
            outputs["openmvs_dense_point_cloud"] = str(
                openmvs_mesh_input_cloud_path(scan_root, openmvs_config)
            )
            outputs["textured_mesh"] = str(textured_mesh)

        _complete_reconstruction(scan_id, processing_dir, scan_root, outputs,
                                 report.image_count, report.frame_count)
    except Exception as error:
        record_processing_failure(scan_id, processing_dir, error)


def _build_textured_mesh(
    scan_id: str, scan_root: Path, package: PreparedScanPackage,
    colmap_config: ColmapConfig, openmvs_config: OpenMVSConfig,
) -> tuple[Path, OpenMVSConfig]:
    """Run OpenMVS, falling back to COLMAP's much slower depth if its own fails."""
    try:
        try:
            return run_openmvs_pipeline(scan_root, openmvs_config), openmvs_config
        except PointCloudLimitError:
            # Many large photos. Half their working size leaves about half of the points.
            # A further step changes nothing: OpenMVS keeps photos at 640 pixels or more.
            openmvs_config = replace(
                openmvs_config, resolution_level=openmvs_config.resolution_level + 1
            )
            return run_openmvs_pipeline(scan_root, openmvs_config), openmvs_config
    except OpenMVSDepthError as error:
        fallback = {"reason": str(error), "point_cloud_source": "colmap_fused"}
    package.record_processing_step("depth_fallback", {**fallback, "state": "running"})
    started_at = perf_counter()
    if not colmap_config.dense_stereo:
        jobs.update(
            scan_id,
            status="processing",
            stage="meshing",
            message="The fast depth step failed. Using the slow one instead, which can take hours.",
        )
        if openmvs_config.mask_path is not None:
            masks = scan_root / "dense" / "colmap_masks"
            stage_colmap_fusion_masks(
                openmvs_config.mask_path, scan_root / "dense" / "images", masks
            )
            colmap_config = replace(colmap_config, stereo_fusion_mask_path=masks)
        run_colmap_stereo_fusion(scan_root, colmap_config)
    # Finding the region automatically belongs to the step that failed.
    config = replace(
        openmvs_config, point_cloud_source="colmap_fused", scope_mode="unbounded",
        fused_with_masks=colmap_config.stereo_fusion_mask_path is not None,
    )
    textured_mesh = run_openmvs_pipeline(scan_root, config)
    package.record_processing_step("depth_fallback", {
        **fallback, "state": "complete", "elapsed_seconds": perf_counter() - started_at,
    })
    return textured_mesh, config


def _scene_point_cloud(scan_root: Path, openmvs_config: OpenMVSConfig) -> Path:
    """Return COLMAP's dense cloud, or OpenMVS's when COLMAP's was not made."""
    fused = scan_root / "dense" / "fused.ply"
    return fused if fused.is_file() else openmvs_mesh_input_cloud_path(scan_root, openmvs_config)


def _complete_reconstruction(
    scan_id: str, processing_dir: Path, scan_root: Path, outputs: dict[str, str],
    image_count: int, frame_count: int, *, object_job: bool = False,
    retro_requested: bool = False,
) -> None:
    jobs.update(scan_id, status="processing", stage="exporting", message="Packaging reconstruction outputs for download.")
    publish_delivery_outputs(scan_root, outputs)
    validate_and_report_scan(scan_root)
    rebased = rebase_output_paths(outputs, old_root=processing_dir, new_root=COMPLETED_DIR/scan_id)
    completed = move_to_completed(scan_id, processing_dir)
    completed_root = find_scan_root(completed)
    rebased.update(package_dir=str(completed), scan_report=str(completed_root/"metadata/scan_report.json"))
    message = "Reconstruction completed."
    if object_job:
        message = (
            "Model ready." if "model_blend" in rebased else
            "Reconstruction completed, but the Blender files could not be made. "
            "The OBJ bundle is available."
        )
        if retro_requested and "retro_glb" not in rebased:
            message += " The retro copy could not be made."
        if LIBRARY_DIR is not None:
            try:
                folder = publish_to_library(LIBRARY_DIR, completed_root.name, rebased)
                rebased["library_dir"] = str(folder)
                message += f" Saved to {folder}."
            except Exception as error:
                message += f" It could not be copied to the model library: {error}"
    jobs.update(scan_id, status="complete", message=message,
                image_count=image_count, frame_count=frame_count, outputs=rebased)


def resume_masked_alignment(scan_id: str) -> None:
    try:
        with early_start.held_off(), heavy_work(f"API foreground alignment {scan_id}"):
            _resume_masked_alignment(scan_id)
    except HeavyWorkBusy as error:
        jobs.update(scan_id, status="processing", stage="awaiting_masks", message=str(error))


def _resume_masked_alignment(scan_id: str) -> None:
    """Start object alignment after reviewed masks become authoritative."""
    processing_dir = PROCESSING_DIR / scan_id
    try:
        scan_root = find_scan_root(processing_dir)
        checkpoint = load_mask_alignment_checkpoint(scan_root)
        package = validate_and_report_scan(scan_root)
        report = package.validation
        if report.reconstruction_scope is None:
            raise MaskAlignmentCheckpointError(
                "Approved capture masks are required before foreground alignment"
            )
        if not checkpoint.review_scope:
            raise MaskAlignmentCheckpointError(
                "Foreground mask alignment requires sparse scope review"
            )
        profile = mask_stage_profile(checkpoint.mask_profile)
        capture_mask_path = scan_root / "masks" / "capture"
        colmap_config = ColmapConfig(
            use_gpu=True,
            feature_mask_path=capture_mask_path,
        )
        started_at = perf_counter()
        colmap_output = run_colmap_pipeline(
            scan_root,
            colmap_config,
            include_dense=False,
            record=package.record_processing_step,
        )
        package.record_processing_step(
            "colmap",
            {
                "matcher": colmap_config.matcher,
                "use_gpu": colmap_config.use_gpu,
                "include_dense": False,
                "review_scope": checkpoint.review_scope,
                "elapsed_seconds": perf_counter() - started_at,
                "output": str(colmap_output),
                "mask_profile": profile.name,
                "feature_masks": True,
                "stereo_fusion_masks": False,
                "resumed_after_mask_review": True,
            },
        )
        checkpoint_outputs = publish_sparse_review_checkpoint(
            scan_root,
            run_dense=checkpoint.run_dense,
            run_openmvs=checkpoint.run_openmvs,
            scope_mode=checkpoint.scope_mode,
            use_masks=checkpoint.use_masks,
            mask_profile=profile.name,
            colmap_executable=colmap_config.executable,
        )
        current = jobs.read(scan_id)
        outputs = dict(current.outputs)
        outputs.update({name: str(path) for name, path in checkpoint_outputs.items()})
        outputs["package_dir"] = str(processing_dir)
        outputs["scan_report"] = str(package.report_path)
        intake_path = scan_root / "metadata" / "colmap_intake.json"
        if intake_path.is_file() and not intake_path.is_symlink():
            outputs["colmap_intake"] = str(intake_path)
        package.record_processing_step(
            "scope_review_checkpoint",
            {
                "state": "awaiting_scope",
                "artifacts": {
                    name: str(path) for name, path in checkpoint_outputs.items()
                },
                "masked_alignment": True,
            },
        )
        jobs.update(
            scan_id,
            status="processing",
            stage="awaiting_scope",
            message="Foreground alignment is ready. Set or confirm the 3D region.",
            image_count=report.image_count,
            frame_count=report.frame_count,
            outputs=outputs,
        )
    except Exception as error:
        record_processing_failure(scan_id, processing_dir, error)


def resume_scoped_scan(scan_id: str) -> None:
    try:
        with early_start.held_off(), heavy_work(f"API reviewed reconstruction {scan_id}"):
            _resume_scoped_scan(scan_id)
    except HeavyWorkBusy as error:
        jobs.update(scan_id, status="processing", stage="awaiting_scope", message=str(error))


def _resume_scoped_scan(scan_id: str) -> None:
    """Resume dense work without repeating sparse feature matching or mapping."""
    processing_dir = PROCESSING_DIR / scan_id
    try:
        scan_root = find_scan_root(processing_dir)
        checkpoint = load_sparse_review_checkpoint(scan_root)
        region = load_reconstruction_region(scan_root)
        package = validate_and_report_scan(scan_root)
        report = package.validation

        profile = mask_stage_profile(checkpoint.mask_profile)
        capture_masks_available = report.reconstruction_scope is not None
        masks_available = capture_masks_available or checkpoint.use_masks
        dense_mask_path = scan_root / "dense" / "masks" if masks_available else None
        colmap_fusion_mask_path = (
            scan_root / "dense" / "colmap_masks" if masks_available else None
        )
        dense_stereo = COLMAP_DENSE_CLOUD == "on"
        mask_conversion = None

        def prepare_dense_masks() -> None:
            nonlocal mask_conversion
            assert dense_mask_path is not None
            conversion_started_at = perf_counter()
            if report.reconstruction_scope is not None and not dense_mask_path.is_dir():
                mask_conversion = convert_capture_mask_set(scan_root)
            else:
                mask_conversion = validate_openmvs_masks(
                    dense_mask_path, scan_root / "dense" / "images"
                )
            package.record_processing_step(
                "mask_conversion",
                {
                    "elapsed_seconds": perf_counter() - conversion_started_at,
                    "result": mask_conversion.as_dict(),
                },
            )
            if profile.colmap_stereo_fusion and dense_stereo:
                assert colmap_fusion_mask_path is not None
                stage_colmap_fusion_masks(
                    dense_mask_path,
                    scan_root / "dense" / "images",
                    colmap_fusion_mask_path,
                )

        package.record_processing_step(
            "mask_profile",
            profile.as_dict(
                capture_masks_available=capture_masks_available,
                dense_masks_available=masks_available,
            ),
        )

        colmap_config = ColmapConfig(
            use_gpu=True,
            dense_stereo=dense_stereo,
            stereo_fusion_mask_path=(
                colmap_fusion_mask_path
                if masks_available and profile.colmap_stereo_fusion and dense_stereo
                else None
            ),
        )
        started_at = perf_counter()
        colmap_output = run_colmap_dense_pipeline(
            scan_root,
            colmap_config,
            after_undistort=(prepare_dense_masks if dense_mask_path is not None else None),
        )
        package.record_processing_step(
            "colmap_resume",
            {
                "reused_sparse_model": True,
                "elapsed_seconds": perf_counter() - started_at,
                "output": str(colmap_output),
                "mask_profile": profile.name,
                "dense_stereo": colmap_config.dense_stereo,
                "stereo_fusion_masks": colmap_config.stereo_fusion_mask_path is not None,
            },
        )

        jobs.update(
            scan_id,
            status="processing",
            stage="meshing",
            message="Applying the reviewed region and reconstructing the textured mesh.",
        )
        auto_masks = report.reconstruction_scope is not None
        mask_path = (
            dense_mask_path
            if masks_available and profile.openmvs_densification
            else None
        )

        roi_path = write_openmvs_roi_file(scan_root, region)
        openmvs_config = OpenMVSConfig(
            scope_mode=checkpoint.scope_mode,
            mask_path=mask_path,
            texture_use_masks=(masks_available and profile.openmvs_texturing),
            region_path=roi_path,
        )
        started_at = perf_counter()
        textured_mesh, openmvs_config = _build_textured_mesh(
            scan_id, scan_root, package, colmap_config, openmvs_config
        )
        dense_dir = scan_root / "dense"
        unscoped_cloud = openmvs_unscoped_cloud_path(scan_root, openmvs_config)
        # Only the part inside the region had to stay below the limit.
        unscoped_budget = replace(
            inspect_ply_point_budget(
                unscoped_cloud,
                warning_limit=openmvs_config.point_warning_limit,
                hard_limit=sys.maxsize,
            ),
            hard_limit=openmvs_config.point_hard_limit,
        )
        scoped_verification = verify_point_cloud_in_region(
            dense_dir / "scene_dense.ply",
            region,
            point_hard_limit=openmvs_config.point_hard_limit,
        )
        mesh_verification = verify_point_cloud_in_region(
            dense_dir / "scene_mesh.ply",
            region,
            point_hard_limit=openmvs_config.point_hard_limit,
        )
        application_path = record_region_application(
            scan_root,
            region,
            roi_path=roi_path,
            unscoped_point_count=unscoped_budget.point_count,
            scoped_verification=scoped_verification,
            mesh_verification=mesh_verification,
        )
        package.record_processing_step(
            "openmvs",
            {
                "elapsed_seconds": perf_counter() - started_at,
                "output": str(textured_mesh),
                "settings": openmvs_config.report_settings(),
                "unscoped_density_budget": unscoped_budget.as_dict(),
                "scoped_dense_verification": scoped_verification.as_dict(),
                "mesh_verification": mesh_verification.as_dict(),
                "automatic_mask_conversion": auto_masks,
            },
        )
        outputs = {
            "colmap_output": str(_scene_point_cloud(scan_root, openmvs_config)),
            "openmvs_unscoped_dense_point_cloud": str(unscoped_cloud),
            "openmvs_dense_point_cloud": str(
                openmvs_mesh_input_cloud_path(scan_root, openmvs_config)
            ),
            "textured_mesh": str(textured_mesh),
            "reconstruction_region": str(scan_root / "metadata" / "reconstruction_region.json"),
            "reconstruction_region_application": str(application_path),
            "scan_report": str(package.report_path),
        }

        jobs.update(
            scan_id,
            status="processing",
            stage="exporting",
            message="Packaging reconstruction outputs for download.",
        )
        publish_delivery_outputs(scan_root, outputs)
        validate_and_report_scan(scan_root)
        completed_target = COMPLETED_DIR / scan_id
        rebased_outputs = rebase_output_paths(
            outputs,
            old_root=processing_dir,
            new_root=completed_target,
        )
        completed_dir = move_to_completed(scan_id, processing_dir)
        completed_scan_root = find_scan_root(completed_dir)
        rebased_outputs["package_dir"] = str(completed_dir)
        rebased_outputs["scan_report"] = str(
            completed_scan_root / "metadata" / "scan_report.json"
        )
        jobs.update(
            scan_id,
            status="complete",
            message="Reviewed-region reconstruction completed.",
            image_count=report.image_count,
            frame_count=report.frame_count,
            outputs=rebased_outputs,
        )
    except Exception as error:
        record_processing_failure(scan_id, processing_dir, error)


def publish_delivery_outputs(scan_root: Path, outputs: dict[str, str]) -> None:
    """Publish a portable OBJ bundle, not an implied Blender conversion."""
    textured_mesh = outputs.get("textured_mesh")
    if textured_mesh is not None:
        quality_report = Path(textured_mesh).parent / "texture_quality.json"
        bundle = bundle_textured_mesh(
            Path(textured_mesh), scan_root / "dense" / "textured_mesh.zip",
            evidence_files=(Path("texture_quality.json"),) if quality_report.exists() else (),
        )
        outputs["textured_bundle"] = str(bundle)
    for name, relative in (
        ("texture_quality", "dense/texture_quality.json"),
        ("colmap_intake", "metadata/colmap_intake.json"),
    ):
        path = scan_root / relative
        if path.is_file() and not path.is_symlink():
            outputs[name] = str(path)
    for name in OPENMVS_CLOUDS:
        if name in outputs:
            ensure_preview(Path(outputs[name]))


def _active_scan_root(scan_id: str) -> Path:
    workspace = PROCESSING_DIR / scan_id
    if workspace.is_symlink() or not workspace.is_dir():
        raise HTTPException(status_code=409, detail="The scope-review workspace is unavailable.")
    try:
        return find_scan_root(workspace)
    except ScanValidationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


def _stored_scan_root(scan_id: str, record: JobRecord) -> Path:
    known_candidates = (
        PROCESSING_DIR / scan_id,
        COMPLETED_DIR / scan_id,
        FAILED_DIR / scan_id,
    )
    raw_package = record.outputs.get("package_dir")
    if raw_package is not None:
        declared = Path(raw_package)
        for candidate in known_candidates:
            if declared.absolute() == candidate.absolute():
                candidates = (candidate,)
                break
        else:
            raise HTTPException(status_code=409, detail="The stored scan workspace is invalid.")
    else:
        candidates = known_candidates
    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            return find_scan_root(candidate)
        except ScanValidationError:
            continue
    raise HTTPException(status_code=404, detail="The stored scan workspace is unavailable.")


class ProcessingPreparationError(RuntimeError):
    """Extraction failed after this job exclusively created its workspace."""

    def __init__(self, workspace: Path, cause: Exception):
        super().__init__(str(cause))
        self.workspace = workspace


def prepare_processing_dir(scan_id: str, incoming_zip: Path) -> Path:
    processing_dir = PROCESSING_DIR / scan_id
    processing_dir.mkdir(parents=True)
    try:
        safe_extract_zip(incoming_zip, processing_dir)
    except Exception as error:
        raise ProcessingPreparationError(processing_dir, error) from error
    return processing_dir


def move_to_completed(scan_id: str, processing_dir: Path) -> Path:
    completed_dir = COMPLETED_DIR / scan_id
    if completed_dir.exists() or completed_dir.is_symlink():
        raise FileExistsError(f"Completed workspace already exists: {completed_dir}")
    shutil.move(str(processing_dir), str(completed_dir))
    return completed_dir


def fail_processing(scan_id: str, processing_dir: Path | None) -> None:
    if processing_dir is None or not processing_dir.exists():
        return
    if processing_dir.is_symlink():
        raise ValueError("Failed workspace must not be a symbolic link")

    failed_dir = FAILED_DIR / scan_id
    if failed_dir.exists() or failed_dir.is_symlink():
        raise FileExistsError(f"Failed workspace already exists: {failed_dir}")
    shutil.move(str(processing_dir), str(failed_dir))


def record_processing_failure(
    scan_id: str, processing_dir: Path | None, error: Exception
) -> JobRecord:
    """Preserve partial work without letting a secondary move hide the cause."""
    early_start.forget(scan_id)
    if isinstance(error, ProcessingPreparationError):
        processing_dir = error.workspace
    message = str(error)
    outputs = dict(jobs.read(scan_id).outputs)
    try:
        fail_processing(scan_id, processing_dir)
        preserved = FAILED_DIR / scan_id
        if processing_dir is not None and preserved.is_dir():
            outputs["package_dir"] = str(preserved)
    except Exception as preservation_error:
        message += f"; workspace preservation failed: {preservation_error}"
        if processing_dir is not None and processing_dir.is_dir():
            outputs["package_dir"] = str(processing_dir)
    return jobs.update(scan_id, status="failed", message=message, outputs=outputs)
