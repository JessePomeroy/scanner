"""Do the steps that need no box while a scan still waits for its box.

Finding details, matching, camera positions and straightening use every photo and
give the same result whatever is drawn. They run in a hidden folder of the scan's
workspace, one scan at a time and only while no job wants the computer. A job whose
early work is finished or still running moves those files in; in every other case it
does all the steps itself, exactly as if this had never run.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Condition, Event, Lock, Thread
from time import perf_counter

from app.heavy_work import HeavyWorkBusy, Reservation, reserve_heavy_work
from app.object_pipeline import (
    OBJECT_PRESETS, ObjectPresetName, ended_by_stop_signal, make_steps, prepare_photos,
)
from app.scan_package import ScanWorkspace


FOLDER = ".early"
# Many times what the steps write, so early work is never what fills the disk.
MINIMUM_FREE_BYTES = 20 * 1024**3
# What the steps read from the scan, by its place in the scan's folder.
_SOURCES = ("images", "metadata/frames.json")


class EarlyWork:
    """The box-independent steps of one scan, and what became of them."""

    def __init__(self, scan_id: str, scan_root: Path, preset: ObjectPresetName, image_count: int) -> None:
        self.scan_id, self.scan_root = scan_id, scan_root
        self.preset, self.image_count = preset, image_count
        self.commands: list[dict[str, object]] = []
        self.problem: str | None = "It did not finish."
        self.stopped = False
        # Set once a job joins this while it runs; from then on it is part of that job.
        self.claimed = False
        self.ended = Event()
        self._gpu_free = Event()
        self._lock = Lock()
        self._process: subprocess.Popen | None = None
        self._message: str | None = None
        self._listener: Callable[[str], None] | None = None
        self._started = perf_counter()
        self._seconds: float | None = None

    @property
    def folder(self) -> Path:
        return self.scan_root / FOLDER

    @property
    def seconds(self) -> float:
        """Time worked so far. Time spent waiting for a person does not count."""
        return self._seconds if self._seconds is not None else perf_counter() - self._started

    def run(self) -> None:
        """Do the steps, remembering instead of raising whatever goes wrong."""
        try:
            self._run()
            self.problem = None
        except Exception as error:
            self.problem = str(error) or type(error).__name__
        if self.stopped:
            self.problem = "Stopped to make way for other work."
        if self.problem is not None:
            discard(self.scan_root)
        self._seconds = perf_counter() - self._started

    def _run(self) -> None:
        discard(self.scan_root)
        for name in ("metadata", "object_logs"):
            (self.folder / name).mkdir(parents=True)
        with self._lock:
            if self.stopped:
                return
            for name in _SOURCES:
                source = self.folder / name
                source.symlink_to(os.path.relpath(self.scan_root / name, source.parent))
        workspace, preset = ScanWorkspace(self.folder), OBJECT_PRESETS[self.preset]
        steps = make_steps(
            workspace, self.preset, self.commands, self._notify, self._started + preset.time_limit_seconds,
            run=self._run_native, told_to_stop=lambda: self.stopped)
        # Finding the cameras may go back to the GPU, so the masks wait until that is over.
        prepare_photos(workspace, preset, self.image_count, steps, gpu_free=self._gpu_free.set)

    def _run_native(self, command: list[str], *, timeout: float, **options) -> subprocess.CompletedProcess:
        """``subprocess.run`` for a step that ``stop`` can end at any moment."""
        with self._lock:
            if self.stopped:
                raise RuntimeError("Stopped before this step.")
            process = self._process = subprocess.Popen(command, **options)
        try:
            returncode = process.wait(timeout)
        except BaseException:
            process.kill()
            process.wait()
            raise
        finally:
            with self._lock:
                self._process = None
        return subprocess.CompletedProcess(command, returncode)

    def stop(self) -> None:
        with self._lock:
            self.stopped = True
            # Without photos to read, shrinking them, which is no tool to kill, ends too.
            (self.folder / "images").unlink(missing_ok=True)
            if self._process is not None:
                self._process.kill()

    def _notify(self, message: str) -> None:
        with self._lock:
            self._message = message
            if self._listener is not None:
                self._listener(message)

    def follow(self, listener: Callable[[str], None]) -> bool:
        """Report the running step and later ones to the job; False if none is running."""
        with self._lock:
            if self.ended.is_set():
                return False
            self._listener = listener
            if self._message is not None:
                listener(self._message)
        return True

    def wait_for_gpu(self) -> None:
        self._gpu_free.wait()
        self._end_job_if_backend_stops()

    def end(self) -> None:
        with self._lock:
            self.ended.set()
        self._gpu_free.set()

    def _end_job_if_backend_stops(self) -> None:
        """A stop signal reaches the tools too. Starting over would only hold up the stop."""
        if self.claimed and ended_by_stop_signal(self.commands):
            raise RuntimeError("Object reconstruction was stopped")

    def adopt(self, package: ScanWorkspace, preset: ObjectPresetName) -> bool:
        """Wait for the end, then move the files to where the job would have made them.

        False leaves the workspace as if early work had never run.
        """
        self.ended.wait()
        self._end_job_if_backend_stops()
        if self.problem is None and preset != self.preset:
            self.problem = f"Prepared for {self.preset}, not {preset}."
        if self.problem is None:
            try:
                self._move_into(package)
            except (OSError, ValueError, KeyError) as error:
                self.problem = f"The prepared files could not be used: {error}"
        discard(self.scan_root)
        package.record_processing_step("early_start", {
            "state": "used" if self.problem is None else "not_used",
            "elapsed_seconds": self.seconds,
            **({} if self.problem is None else {"reason": self.problem}),
        })
        return self.problem is None

    def _move_into(self, package: ScanWorkspace) -> None:
        steps = json.loads((self.folder / "metadata/processing.json").read_text())["steps"]
        moved: list[Path] = []
        try:
            # COLMAP may leave companion files beside its database.
            for source in [
                *(self.folder / name for name in ("database.db", "sparse", "dense", "object_logs")),
                *self.folder.glob("database.db-*"),
            ]:
                os.rename(source, self.scan_root / source.name)
                moved.append(self.scan_root / source.name)
            for source in (self.folder / "metadata").iterdir():
                if source.name != "processing.json" and not source.is_symlink():
                    os.replace(source, self.scan_root / "metadata" / source.name)
            for name, values in steps.items():
                package.record_processing_step(name, values)
        except OSError:
            for path in moved:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            raise


def discard(scan_root: Path) -> None:
    folder = scan_root / FOLDER
    if folder.is_symlink():
        folder.unlink()
    else:
        shutil.rmtree(folder, ignore_errors=True)


class EarlyStart:
    """Runs early work for one scan at a time and keeps what it made until a job takes it.

    Results are remembered only in memory: after a restart a scan is prepared again
    rather than trusting files that a crash or an uploaded package may have left.
    """

    def __init__(self) -> None:
        self._changed = Condition()
        self._running: EarlyWork | None = None
        self._admission: Reservation | None = None
        self._known: dict[str, EarlyWork] = {}
        self._held_off = 0

    def offer(self, next_work: Callable[[], EarlyWork | None]) -> None:
        """Start the work ``next_work`` picks, unless something is using the computer."""
        with self._changed:
            if self._running is not None or self._held_off:
                return
            # Asked while holding the lock, so a scan cannot be taken or deleted in between.
            work = next_work()
            if work is None or shutil.disk_usage(work.scan_root).free < MINIMUM_FREE_BYTES:
                return
            try:
                # Named like the job it will become: others in line show this to people.
                self._admission = reserve_heavy_work(f"API object reconstruction {work.scan_id}")
            except HeavyWorkBusy:
                return
            self._running = self._known[work.scan_id] = work
            Thread(target=self._run, args=(work, self._admission.share(), next_work),
                   name=f"early-start-{work.scan_id}", daemon=True).start()

    def _run(self, work: EarlyWork, admission: Reservation, next_work: Callable[[], EarlyWork | None]) -> None:
        try:
            admission.run(work.run)
        finally:
            with self._changed:
                self._admission.close()
                self._running = self._admission = None
                work.end()
                self._changed.notify_all()
        self.offer(next_work)

    def needs(self, scan_id: str) -> bool:
        """True unless this scan's early work is running, finished or failed."""
        with self._changed:
            work = self._known.get(scan_id)
            return work is None or (work.stopped and work.ended.is_set())

    def make_way(self, scan_id: str | None = None, preset: ObjectPresetName | None = None) -> Reservation | None:
        """Call before a job asks for admission. Early work that is no use to it is stopped.

        If the job's own early work is still running, it carries on and the job gets
        a share of its admission.
        """
        with self._changed:
            while (work := self._running) is not None:
                if work.claimed:
                    return None
                if (work.scan_id, work.preset) == (scan_id, preset) and not work.stopped:
                    work.claimed = True
                    return self._admission.share()
                work.stop()
                self._changed.wait()
        return None

    @contextmanager
    def held_off(self) -> Iterator[None]:
        """Keep early work away from a job that asks for admission once and does not wait."""
        with self._changed:
            self._held_off += 1
        try:
            self.make_way()
            yield
        finally:
            with self._changed:
                self._held_off -= 1

    def work_for(self, scan_id: str, scan_root: Path) -> EarlyWork | None:
        """This scan's early work, running or ended, for its job to build on."""
        with self._changed:
            work = self._known.get(scan_id)
        if work is None:
            discard(scan_root)
        return work

    def forget(self, scan_id: str) -> None:
        """Stop and drop a scan's early work. Call before its workspace is moved or deleted."""
        with self._changed:
            while (work := self._running) is not None and work.scan_id == scan_id:
                work.stop()
                self._changed.wait()
            work = self._known.pop(scan_id, None)
        if work is not None:
            discard(work.scan_root)
