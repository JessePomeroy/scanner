"""Filesystem-backed reconstruction job lifecycle."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from copy import copy
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from threading import Lock, RLock
import time
from typing import BinaryIO

from app.schemas import JobRecord, JobStage, JobStatus


Clock = Callable[[], datetime]

_SCAN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Not *.json, so they are never taken for job records.
_LINE_FILENAME = "waiting-order"
_CLAIM_FILENAME = "in-use"
_TERMINAL_STATUSES: set[JobStatus] = {"validated", "complete", "failed"}
_ALLOWED_TRANSITIONS: dict[JobStatus, set[JobStatus]] = {
    "received": {"received", "processing", "failed"},
    "processing": {"processing", "validated", "complete", "failed"},
    "validated": {"validated"},
    "complete": {"complete"},
    "failed": {"failed"},
}
_ACTIVE_STAGES: set[JobStage] = {
    "queued",
    "validating",
    "reconstructing",
    "awaiting_box",
    "awaiting_masks",
    "awaiting_scope",
    "meshing",
    "exporting",
}
_ALLOWED_STAGE_TRANSITIONS: dict[JobStage, set[JobStage]] = {
    "received": {"queued", "validating"},
    "queued": {"queued", "validating"},
    "validating": {"validating", "reconstructing", "awaiting_masks", "awaiting_box"},
    "reconstructing": {
        "reconstructing", "awaiting_box", "awaiting_masks", "awaiting_scope", "meshing", "exporting"
    },
    "awaiting_box": {"awaiting_box", "reconstructing"},
    "awaiting_masks": {"awaiting_masks", "reconstructing"},
    "awaiting_scope": {"awaiting_scope", "reconstructing", "meshing", "exporting"},
    "meshing": {"meshing", "exporting"},
    "exporting": {"exporting"},
    "finished": set(),
}
# File timestamps move in coarse ticks, so a file rewritten twice in one tick can
# look unchanged. Records touched this recently are read again next time.
_SETTLED_AFTER_NS = 1_000_000_000


class JobTransitionError(ValueError):
    """Raised when a job is moved backward or restarted after completion."""


class InvalidScanIDError(ValueError):
    """Raised when a scan id cannot safely name a job record."""


class JobClaimError(JobTransitionError):
    """Raised when a one-time lifecycle transition was already claimed."""


class JobStore:
    """Own job transitions, timestamps, ordering, and atomic JSON persistence."""

    def __init__(self, jobs_dir: Path, *, clock: Clock | None = None) -> None:
        self.jobs_dir = jobs_dir
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        # Listing has its own lock so it never delays status reads or updates.
        # Take it after _lock, never before.
        self._list_lock = Lock()
        self._listed: dict[str, tuple[tuple[int, ...], float, JobRecord]] = {}
        self._claimed: BinaryIO | None = None
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def claim_folder(self) -> None:
        """Refuse to serve a folder another running backend serves.

        Recovery at start treats every active job as interrupted. A second backend
        started by mistake would do that to the first one's running job, and only
        afterwards find its port taken.
        """
        claimed = (self.jobs_dir / _CLAIM_FILENAME).open("ab")
        try:
            fcntl.flock(claimed, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            claimed.close()
            raise RuntimeError(f"Another Scanner backend is already using {self.jobs_dir}") from error
        except OSError:
            pass  # A file system without locks cannot tell; start as before.
        self._claimed = claimed

    def release_folder(self) -> None:
        if self._claimed is not None:
            self._claimed.close()
            self._claimed = None

    def create(self, scan_id: str) -> JobRecord:
        with self._lock:
            timestamp = self._now()
            record = JobRecord(
                scan_id=scan_id,
                status="received",
                stage="received",
                created_at=timestamp,
                updated_at=timestamp,
            )
            self._write(record)
            return record

    def update(
        self,
        scan_id: str,
        *,
        status: JobStatus,
        stage: JobStage | None = None,
        message: str | None = None,
        image_count: int | None = None,
        frame_count: int | None = None,
        outputs: dict[str, str] | None = None,
    ) -> JobRecord:
        with self._lock:
            current = self.read(scan_id)
            if status not in _ALLOWED_TRANSITIONS[current.status]:
                raise JobTransitionError(
                    f"Cannot move job {scan_id} from {current.status} to {status}"
                )

            next_stage = self._next_stage(current, status=status, stage=stage)
            timestamp = self._now()
            values = _dump_model(current)
            values.update(
                {
                    "status": status,
                    "stage": next_stage,
                    "message": message,
                    "image_count": (
                        image_count if image_count is not None else current.image_count
                    ),
                    "frame_count": (
                        frame_count if frame_count is not None else current.frame_count
                    ),
                    "outputs": outputs if outputs is not None else current.outputs,
                    "created_at": current.created_at or timestamp,
                    "updated_at": timestamp,
                    "started_at": (
                        current.started_at or timestamp
                        if status == "processing"
                        else current.started_at
                    ),
                    "finished_at": (
                        current.finished_at or timestamp
                        if status in _TERMINAL_STATUSES
                        else None
                    ),
                }
            )
            record = JobRecord(**values)
            self._write(record)
            return record

    def claim(
        self,
        scan_id: str,
        *,
        expected_status: JobStatus,
        expected_stage: JobStage,
        status: JobStatus,
        stage: JobStage,
        message: str | None = None,
    ) -> JobRecord:
        """Atomically claim a resumable job transition within this server process."""
        with self._lock:
            current = self.read(scan_id)
            if current.status != expected_status or current.stage != expected_stage:
                raise JobClaimError(
                    f"Job {scan_id} is {current.status}/{current.stage}, not "
                    f"{expected_status}/{expected_stage}"
                )
            return self.update(
                scan_id,
                status=status,
                stage=stage,
                message=message,
            )

    def read(self, scan_id: str) -> JobRecord:
        with self._lock:
            path = self._record_path(scan_id)
            if not path.exists():
                raise KeyError(scan_id)

            return _parse_record(path)

    def delete(self, scan_id: str) -> None:
        """Forget a job record. The caller owns removing the job's files."""
        with self._lock:
            self._record_path(scan_id).unlink(missing_ok=True)

    def list(self, *, limit: int = 50) -> list[JobRecord]:
        return self._list_records(limit=limit)

    def list_active(self) -> list[JobRecord]:
        """Return every non-terminal job for startup reconciliation."""
        with self._lock:
            return [
                record
                for record in self._list_records(limit=None)
                if record.status in {"received", "processing"}
            ]

    def _list_records(self, *, limit: int | None) -> list[JobRecord]:
        with self._list_lock:
            entries = self._refresh_listed()

        entries.sort(key=lambda entry: entry[0], reverse=True)
        return [_copy_record(record) for _, record in entries[:limit]]

    def _refresh_listed(self) -> list[tuple[float, JobRecord]]:
        """Read records whose files changed since the last listing; reuse the rest."""
        listed: dict[str, tuple[tuple[int, ...], float, JobRecord]] = {}
        entries: list[tuple[float, JobRecord]] = []
        settled_before = time.time_ns() - _SETTLED_AFTER_NS
        try:
            with os.scandir(self.jobs_dir) as directory:
                files = [file for file in directory if file.name.endswith(".json")]
        except OSError:
            files = []

        for file in files:
            try:
                # Stat before reading: a replacement in between is then noticed next time.
                info = file.stat()
                identity = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                known = self._listed.get(file.name)
                if known is None or known[0] != identity:
                    record = _parse_record(self._record_path(file.name.removesuffix(".json")))
                    order = _timestamp_order(record.updated_at, fallback=info.st_mtime)
                    known = (identity, order, record)
            except Exception:
                continue
            entries.append(known[1:])
            if info.st_ctime_ns < settled_before:
                listed[file.name] = known

        self._listed = listed
        return entries

    def _write(self, record: JobRecord) -> None:
        if hasattr(record, "model_dump_json"):
            payload = record.model_dump_json(indent=2)
        else:
            payload = record.json(indent=2)
        self._write_atomic(self._record_path(record.scan_id), payload)

    def save_line(self, scan_ids: Iterable[str]) -> None:
        """Remember the order jobs are waiting in, for the next start."""
        self._write_atomic(self.jobs_dir / _LINE_FILENAME, json.dumps(list(scan_ids)))

    def load_line(self) -> list[str]:
        """The saved waiting order; empty if there is none or it is damaged."""
        try:
            order = json.loads((self.jobs_dir / _LINE_FILENAME).read_bytes())
        except (OSError, ValueError):
            return []
        return [item for item in order if isinstance(item, str)] if isinstance(order, list) else []

    def replace_damaged(self, stage_of: Callable[[str], JobStage]) -> list[str]:
        """Rebuild records that are no longer readable JSON; return their scan ids.

        ``stage_of`` tells from a scan's files how far it got. The damaged file is
        kept beside the new one. A readable record this version does not understand
        is not damage: a newer version may have written it.
        """
        replaced: list[str] = []
        with self._lock:
            for path in sorted(self.jobs_dir.glob("*.json")):
                try:
                    if isinstance(json.loads(path.read_bytes()), dict):
                        continue
                except ValueError:
                    pass
                except OSError:
                    continue
                if not _SCAN_ID_PATTERN.fullmatch(path.stem):
                    continue
                shutil.copyfile(path, path.with_name(f"{path.name}.damaged"))
                timestamp = self._now()
                self._write(JobRecord(
                    scan_id=path.stem, status="processing", stage=stage_of(path.stem),
                    message="The job record was damaged and has been rebuilt.",
                    created_at=timestamp, updated_at=timestamp, started_at=timestamp,
                ))
                replaced.append(path.stem)
        return replaced

    def _write_atomic(self, path: Path, payload: str) -> None:
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.jobs_dir,
                prefix=f".{path.stem}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_file.write(payload)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())

            os.replace(temporary_path, path)
        except Exception:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise

    def _record_path(self, scan_id: str) -> Path:
        if not _SCAN_ID_PATTERN.fullmatch(scan_id):
            raise InvalidScanIDError(f"Invalid scan id: {scan_id!r}")
        return self.jobs_dir / f"{scan_id}.json"

    def _next_stage(
        self,
        current: JobRecord,
        *,
        status: JobStatus,
        stage: JobStage | None,
    ) -> JobStage | None:
        if status in _TERMINAL_STATUSES:
            if status == current.status:
                return "finished"
            if status == "validated" and current.stage not in {"validating", None}:
                raise JobTransitionError(
                    f"Cannot validate job {current.scan_id} from stage {current.stage}"
                )
            if status == "complete" and current.stage not in {"exporting", None}:
                raise JobTransitionError(
                    f"Cannot complete job {current.scan_id} from stage {current.stage}"
                )
            return "finished"

        if status != "processing":
            return current.stage

        next_stage = stage
        if next_stage is None and current.status == "processing":
            next_stage = current.stage
        if next_stage not in _ACTIVE_STAGES:
            raise JobTransitionError("Processing jobs require an active lifecycle stage")

        current_stage = current.stage
        if current.status == "processing" and current_stage is None:
            return next_stage
        if current_stage is None or next_stage not in _ALLOWED_STAGE_TRANSITIONS[current_stage]:
            raise JobTransitionError(
                f"Cannot move job {current.scan_id} from stage {current_stage} "
                f"to {next_stage}"
            )
        return next_stage

    def _now(self) -> str:
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("JobStore clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc).isoformat()


def _parse_record(path: Path) -> JobRecord:
    raw = path.read_text(encoding="utf-8")
    if hasattr(JobRecord, "model_validate_json"):
        return JobRecord.model_validate_json(raw)
    return JobRecord.parse_raw(raw)


def _copy_record(record: JobRecord) -> JobRecord:
    """Copy a record so callers cannot change the cached one."""
    duplicate = copy(record)
    duplicate.outputs = dict(record.outputs)
    return duplicate


def _dump_model(record: JobRecord) -> dict:
    if hasattr(record, "model_dump"):
        return record.model_dump()
    return record.dict()


def _timestamp_order(value: str | None, *, fallback: float) -> float:
    if value is None:
        return fallback
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return fallback
