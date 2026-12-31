from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import errno
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import object_pipeline
from app.early_start import FOLDER, EarlyStart, EarlyWork
from app.heavy_work import HeavyWorkBusy, reserve_heavy_work
from app.job_line import JobLine
from app.jobs import JobStore
from heavy_work_fixture import finish_object_jobs, isolated_heavy_work
from test_object_box import phone_scan


# Stands in for COLMAP: real processes and files, no reconstruction. A step waits while
# control/hold-<step> exists, fails for fail-<step>, and dies for kill-<step> (as when memory
# runs out) and stop-<step> (as when the backend is stopped). With control/blurred-photos the
# mapper places only two photos.
FAKE_COLMAP = """#!{python} -IS
import json, os, signal, sqlite3, struct, sys, time
from pathlib import Path
step, options, control = sys.argv[1], dict(zip(sys.argv[2::2], sys.argv[3::2])), Path({control!r})
with open(control / "calls", "a") as calls:
    calls.write(step + "\\n")
while (control / ("hold-" + step)).exists():
    time.sleep(0.005)
if (control / ("fail-" + step)).exists():
    sys.exit(1)
if (control / ("kill-" + step)).exists():
    os.kill(os.getpid(), signal.SIGKILL)
if (control / ("stop-" + step)).exists():
    os.kill(os.getpid(), signal.SIGTERM)

def write_model(path, model, parameters, photos):
    path.mkdir(parents=True)
    sizes = sorted(set(map(tuple, photos.values())))
    (path / "cameras.bin").write_bytes(struct.pack("<Q", len(sizes)) + b"".join(
        struct.pack("<iiQQ4d", number, model, *size, *parameters(*size)) for number, size in enumerate(sizes, 1)))
    (path / "images.bin").write_bytes(struct.pack("<Q", len(photos)) + b"".join(
        struct.pack("<I7dI", number, 1, 0, 0, 0, 0, 0, 0, sizes.index(tuple(size)) + 1) + name.encode()
        + bytes(1) + struct.pack("<Q", 0) for number, (name, size) in enumerate(photos.items(), 1)))

if step == "feature_extractor":
    frames = json.loads(Path(options["--image_path"], "../metadata/frames.json").read_text())
    names = Path(options["--image_list_path"]).read_text().split()
    size = next(frame["resolution"] for frame in frames if frame["image"] == "images/" + names[0])
    with sqlite3.connect(options["--database_path"]) as db:
        db.execute("PRAGMA synchronous = OFF")
        db.execute("CREATE TABLE IF NOT EXISTS cameras (camera_id INTEGER PRIMARY KEY, width INTEGER, height INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS images (name TEXT, camera_id INTEGER)")
        camera = db.execute("INSERT INTO cameras VALUES (NULL, ?, ?)", size).lastrowid
        db.executemany("INSERT INTO images VALUES (?, ?)", [(name, camera) for name in names])
elif step == "mapper":
    with sqlite3.connect(options["--database_path"]) as db:
        photos = {{name: size for name, *size in db.execute("SELECT name, width, height FROM images JOIN cameras USING (camera_id)")}}
    if (control / "blurred-photos").exists():
        photos = dict(list(photos.items())[:2])
    model = Path(options["--output_path"], "0")
    write_model(model, 2, lambda width, height: (50, width / 2, height / 2, 0), photos)
    (model / "photos.json").write_text(json.dumps(photos))
elif step == "image_undistorter":
    photos = json.loads(Path(options["--input_path"], "photos.json").read_text())
    Path(options["--output_path"], "stereo").mkdir()
    write_model(Path(options["--output_path"], "sparse"), 1, lambda width, height: (50, 50, width / 2, height / 2), photos)
"""
# Stands in for the Python that straightens photos, whose imports would take most of the test time.
FAKE_PYTHON = """#!{python} -IS
import shutil, sys
photos, _, dense, _ = sys.argv[3:]
shutil.copytree(photos, dense + "/images")
"""
COLMAP_STEPS = ["feature_extractor", "feature_extractor", "exhaustive_matcher", "mapper", "image_undistorter"]
ALL_PHASES = ["features-1", "features-2", "matching", "mapping", "undistortion-cameras", "undistortion"]


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "FastAPI runtime not installed")
class EarlyStartTests(unittest.TestCase):
    def setUp(self):
        from app import main
        self.main = main
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # A busy disk can hold up one flush for many seconds, and no test here is about that.
        self.enterContext(patch.object(os, "fsync", lambda descriptor: None))
        for setting in ("INCOMING_DIR", "PROCESSING_DIR", "COMPLETED_DIR", "FAILED_DIR"):
            directory = self.root / setting.lower()
            directory.mkdir()
            self.enterContext(patch.object(main, setting, directory))
        self.jobs = JobStore(self.root / "jobs")
        # A poll of a minute shows that nothing here depends on polling.
        self.enterContext(patch.multiple(main, jobs=self.jobs, job_line=JobLine(), early_start=EarlyStart(),
                                         EARLY_START="on", ADMISSION_POLL_SECONDS=60,
                                         publish_delivery_outputs=lambda scan_root, outputs: None))
        self.control = self.root / "control"
        tools = self.root / "tools"
        for directory in (self.control, tools):
            directory.mkdir()
        for name, script in (("colmap", FAKE_COLMAP), ("python", FAKE_PYTHON)):
            (tools / name).write_text(script.format(python=sys.executable, control=str(self.control)))
            (tools / name).chmod(0o755)
        self.enterContext(patch.object(sys, "executable", str(tools / "python")))
        self.enterContext(patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"}))
        self.masks_problem = None
        for name, replacement in {
            "generate_mask_proposals": self.masks,
            "accept_automatic_masks": lambda root: {"state": "accepted"},
            "convert_capture_mask_set": lambda root, **options: SimpleNamespace(as_dict=dict),
            "validate_openmvs_config_masks": lambda root, config: None,
            "build_openmvs_commands": lambda root, config: [],
            "write_texture_report": lambda mesh, report: {},
            "export_camera_view": lambda *arguments, **options: None,
            "export_blender_model": lambda *arguments, **options: {},
        }.items():
            self.enterContext(patch.object(object_pipeline, name, replacement))
        self.messages = []
        update = self.jobs.update

        def record(scan_id, **values):
            self.messages.append((scan_id, values.get("message")))
            return update(scan_id, **values)

        self.enterContext(patch.object(self.jobs, "update", side_effect=record))
        self.addCleanup(self.finish)

    def finish(self):
        self.main.EARLY_START = ""
        for hold in self.control.glob("hold-*"):
            hold.unlink()
        self.idle()
        finish_object_jobs()

    def masks(self, root, frames):
        with (self.control / "calls").open("a") as calls:
            calls.write("masks\n")
        if self.masks_problem is not None:
            raise self.masks_problem
        return SimpleNamespace(generator="fake", source_revision=1, frames=frames, report_path="r", review_masks=[])

    def calls(self):
        path = self.control / "calls"
        return path.read_text().split() if path.exists() else []

    def hold(self, step):
        path = self.control / f"hold-{step}"
        path.touch()
        return path

    def wait_for(self, condition):
        deadline = monotonic() + 20
        while not condition():
            self.assertLess(monotonic(), deadline)
            sleep(0.005)

    def idle(self):
        self.wait_for(lambda: self.main.early_start._running is None)

    def upload(self, scan_id="scan", *, mode="object_scan", capture_outline=False, box=False, **options):
        source = self.root / f"source-{scan_id}/capture"
        source.mkdir(parents=True)
        phone_scan(source, mode=mode, capture_outline=capture_outline, box=box)
        archive = self.main.INCOMING_DIR / f"{scan_id}.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    output.write(path, path.relative_to(source.parent))
        self.jobs.create(scan_id)
        self.main.process_scan(scan_id, archive, True, True, **{"object_preset": "preview", **options})
        return self.main.PROCESSING_DIR / scan_id / "capture"

    def box(self, scan_id="scan", **payload):
        from fastapi import BackgroundTasks
        background = BackgroundTasks()
        self.main.start_object_from_box(
            scan_id, background, {"frame_id": 1, "box": [0.2, 0.2, 0.8, 0.8], **payload})
        task, = background.tasks
        return task.func(*task.args)

    def done(self, thread, scan_id="scan", phases=ALL_PHASES):
        """Wait for a started job; return its finished workspace and its recorded steps."""
        thread.join(20)
        self.assertFalse(thread.is_alive())
        job = self.jobs.read(scan_id)
        self.assertEqual(job.status, "complete", job.message)
        scan = self.main.COMPLETED_DIR / scan_id / "capture"
        self.assertFalse((scan / FOLDER).exists())
        self.assertEqual(len(list((scan / "dense/images").iterdir())), 5)
        self.assertTrue((scan / "database.db").is_file() and (scan / "sparse/0/images.bin").is_file())
        self.assertTrue((scan / "metadata/colmap_intake.json").is_file())
        steps = json.loads((scan / "metadata/processing.json").read_text())["steps"]
        self.assertEqual([command["phase"] for command in steps["automatic_object"]["commands"]], phases)
        self.assertEqual(sorted(log.name[3:-4] for log in (scan / "object_logs").iterdir()), sorted(phases))
        self.assertIn("photo_preparation", steps)
        self.assertFalse((scan / "metadata/frames.json").is_symlink())
        # The phone's positions were looked at, wherever the steps ran; these photos have none.
        self.assertIn("usable phone position", steps["camera_alignment"]["phone_positions_not_used"])
        return scan, steps

    def assert_waiting(self, scan_id="scan"):
        """The person sees exactly what they saw before early work existed."""
        job = self.jobs.read(scan_id)
        self.assertEqual((job.status, job.stage, job.message),
                         ("processing", "awaiting_box", "Draw one box around the object to start."))

    def test_work_done_before_the_box_is_used_and_nothing_runs_twice(self):
        scan = self.upload()
        self.idle()
        self.assert_waiting()
        self.assertEqual(self.calls(), COLMAP_STEPS)
        for name in ("database.db", "sparse", "dense", "object_logs"):
            self.assertFalse((scan / name).exists(), name)
        _, steps = self.done(self.box())
        self.assertEqual(self.calls(), [*COLMAP_STEPS, "masks"])
        self.assertEqual(steps["early_start"]["state"], "used")

    def test_box_during_any_step_joins_it(self):
        for number, step in enumerate(dict.fromkeys(COLMAP_STEPS)):
            with self.subTest(step):
                (self.control / "calls").unlink(missing_ok=True)
                self.messages.clear()
                hold, scan_id = self.hold(step), f"scan-{number}"
                self.upload(scan_id)
                self.wait_for(lambda: step in self.calls())
                thread = self.box(scan_id)
                self.wait_for(lambda: any("Step" in (message or "") for _, message in self.messages))
                # Until the cameras are found, a fallback can still need the GPU.
                needs_gpu = step != "image_undistorter"
                if needs_gpu:
                    sleep(0.1)
                else:
                    self.wait_for(lambda: "masks" in self.calls())
                self.assertEqual("masks" in self.calls(), not needs_gpu)
                hold.unlink()
                _, steps = self.done(thread, scan_id)
                self.assertEqual(steps["early_start"]["state"], "used")
                self.assertEqual([call for call in self.calls() if call != "masks"], COLMAP_STEPS)
                numbers = [int(message.split()[1]) for _, message in self.messages if (message or "").startswith("Step")]
                self.assertEqual(numbers, sorted(numbers))

    def test_masks_wait_while_finding_the_cameras_goes_back_to_the_gpu(self):
        def likely_pairs(scan_dir, every_pair, execute):
            execute("matching-nearby", every_pair)
            return {"matched": "likely_pairs"}

        first_try = ["features-1", "features-2", "matching", "mapping", "mapping-retry"]
        for scan_id, step, times, phases, matching in (
            ("full-size", "feature_extractor", 3, [
                *first_try, "features-full-size-1", "features-full-size-2", *ALL_PHASES[2:]],
             object_pipeline.match_photos),
            ("every-pair", "exhaustive_matcher", 2, [
                "features-1", "features-2", "matching-nearby", "mapping", "mapping-retry", "matching-rest",
                *ALL_PHASES[3:]],
             likely_pairs),
        ):
            with self.subTest(scan_id), patch.object(object_pipeline, "match_photos", matching):
                (self.control / "calls").unlink(missing_ok=True)
                blurred = self.control / "blurred-photos"
                blurred.touch()
                mapping = self.hold("mapper")
                self.upload(scan_id)
                self.wait_for(lambda: "mapper" in self.calls())
                thread = self.box(scan_id)
                again = self.hold(step)
                mapping.unlink()
                self.wait_for(lambda: self.calls().count(step) == times)
                sleep(0.1)
                self.assertNotIn("masks", self.calls())
                blurred.unlink()
                again.unlink()
                _, steps = self.done(thread, scan_id, phases)
                self.assertEqual(steps["early_start"]["state"], "used")
                calls = self.calls()
                self.assertGreater(calls.index("masks"), len(calls) - 1 - calls[::-1].index("mapper"))

    def test_stopping_during_any_step_starts_no_other_way_of_doing_it(self):
        from app import camera_alignment

        def from_phone(scan_dir, mapper, execute, *arguments):
            execute("mapping-phone-points", [mapper[0], "point_triangulator"])
            raise ValueError("not good enough")

        def deleted(scan_id, step, hold):
            self.main.delete_scan(scan_id)

        def stop_signal(scan_id, step, hold):
            (self.control / f"stop-{step}").touch()
            hold.unlink()
            self.idle()
            self.assertIsNotNone(self.main.early_start._known[scan_id].problem)
            (self.control / f"stop-{step}").unlink()

        for step in ("feature_extractor", "exhaustive_matcher", "point_triangulator", "mapper", "image_undistorter"):
            for how in (deleted, stop_signal):
                with self.subTest(step, how=how.__name__), \
                        patch.object(camera_alignment, "_align_from_phone", from_phone):
                    (self.control / "calls").unlink(missing_ok=True)
                    hold, scan_id = self.hold(step), f"{step}-{how.__name__}"
                    self.upload(scan_id)
                    self.wait_for(lambda: step in self.calls())
                    before, tried = self.calls(), self.main.early_start._running.commands
                    count = len(tried)
                    how(scan_id, step, hold)
                    self.assertIsNone(self.main.early_start._running)
                    self.assertEqual((self.calls(), len(tried)), (before, count))
                    self.assertFalse(list(self.main.PROCESSING_DIR.glob(f"{scan_id}/*/{FOLDER}")))
                    hold.unlink(missing_ok=True)

    def test_box_for_another_scan_stops_early_work_at_once(self):
        self.upload("first")
        self.idle()
        hold = self.hold("mapper")
        self.upload("second")
        self.wait_for(lambda: self.calls().count("mapper") == 2)
        started = monotonic()
        self.done(self.box("first"), "first")
        self.assertLess(monotonic() - started, 5)
        self.assertTrue(hold.exists())
        self.assert_waiting("second")
        # The computer is free again, so the second scan gets a new start.
        self.wait_for(lambda: self.calls().count("mapper") == 3)
        hold.unlink()
        self.idle()
        _, steps = self.done(self.box("second"), "second")
        self.assertEqual(steps["early_start"]["state"], "used")

    def test_line_of_three_starts_in_box_order_and_no_early_work_runs_meanwhile(self):
        hold = self.hold("mapper")
        for scan_id in ("one", "two", "three"):
            self.upload(scan_id)
        self.wait_for(lambda: "mapper" in self.calls())
        threads = {}
        for scan_id in ("one", "three", "two"):
            threads[scan_id] = self.box(scan_id)
            self.wait_for(lambda: (self.jobs.read(scan_id).message or "").startswith(
                "Step" if scan_id == "one" else "Waiting to start automatically."))
        self.upload("late")
        self.assertIsNone(self.main.next_early_work())
        hold.unlink()
        for scan_id, thread in threads.items():
            _, steps = self.done(thread, scan_id)
            # Those behind neither stopped the first one's steps nor got a head start.
            self.assertEqual(steps.get("early_start", {}).get("state"), "used" if scan_id == "one" else None)
        finished = sorted(threads, key=lambda scan_id: self.jobs.read(scan_id).finished_at)
        self.assertEqual(finished, ["one", "three", "two"])
        self.idle()
        self.assert_waiting("late")

    def test_two_scans_waiting_while_a_third_is_processed_get_their_head_start_afterwards(self):
        self.main.EARLY_START = ""
        self.upload("third")
        self.main.EARLY_START = "on"
        hold = self.hold("image_undistorter")
        thread = self.box("third")
        self.wait_for(lambda: "image_undistorter" in self.calls())
        for scan_id in ("one", "two"):
            self.upload(scan_id)
            self.assertIsNone(self.main.early_start._running)
            self.assert_waiting(scan_id)
        self.assertEqual(self.calls(), ["masks", *COLMAP_STEPS])
        hold.unlink()
        self.done(thread, "third")
        self.wait_for(lambda: len(self.calls()) == 1 + 3 * len(COLMAP_STEPS))
        self.idle()
        for scan_id in ("one", "two"):
            self.assert_waiting(scan_id)
            _, steps = self.done(self.box(scan_id), scan_id)
            self.assertEqual(steps["early_start"]["state"], "used")

    def test_nothing_else_is_prepared_while_a_joined_job_builds_its_model(self):
        self.main.EARLY_START = ""
        self.upload("other")
        self.main.EARLY_START = "on"
        hold = self.hold("mapper")
        self.upload()
        self.wait_for(lambda: "mapper" in self.calls())
        building, go_on = Event(), Event()

        def build(mesh, report):
            building.set()
            go_on.wait(20)
            return {}

        with patch.object(object_pipeline, "write_texture_report", build):
            thread = self.box()
            hold.unlink()
            self.assertTrue(building.wait(20))
            self.idle()  # its early work has ended, and could have offered the next
            self.main.offer_early_start()
            self.assertIsNone(self.main.early_start._running)
            self.assertEqual(sorted(self.calls()), sorted([*COLMAP_STEPS, "masks"]))
            go_on.set()
            self.done(thread)
        self.wait_for(lambda: len(self.calls()) == 1 + 2 * len(COLMAP_STEPS))
        self.idle()
        self.assert_waiting("other")

    def test_scan_whose_box_never_comes_is_prepared_once_and_not_after_a_day(self):
        scan = self.upload()
        self.idle()
        self.main.offer_early_start()
        self.assertIsNone(self.main.early_start._running)
        self.assertEqual(self.calls(), COLMAP_STEPS)
        self.assertTrue((scan / FOLDER / "dense").is_dir())
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        with patch.multiple(self.main, early_start=EarlyStart(), job_line=JobLine()), \
                patch.object(self.main, "datetime", wraps=datetime, now=lambda zone: tomorrow):
            self.restart(self.idle)
            self.assert_waiting()
            self.assertEqual(self.calls(), COLMAP_STEPS)
            self.assertFalse((scan / FOLDER).exists())  # nor does it keep the disk space
            self.main.job_line.closed = False
            self.done(self.box())

    def test_photos_that_cannot_be_placed_fail_only_after_the_box_as_without_a_head_start(self):
        (self.control / "blurred-photos").touch()
        messages = []
        for setting in ("", "on"):
            self.main.EARLY_START, scan_id = setting, f"scan{setting}"
            self.upload(scan_id)
            self.idle()
            self.assert_waiting(scan_id)
            self.box(scan_id).join(20)
            job = self.jobs.read(scan_id)
            self.assertEqual(job.status, "failed")
            self.assertFalse(list((self.main.FAILED_DIR / scan_id).glob(f"*/{FOLDER}")))
            messages.append(job.message)
        self.assertIn("Too few photos", messages[0])
        self.assertEqual(messages[0], messages[1])

    def test_upload_from_an_older_phone_app_gets_a_head_start_too(self):
        with patch.object(self.main, "OBJECT_UPLOAD_POLICY", "one_box"):
            self.upload(object_preset=None, capture_outline=True, scope_mode="auto_roi",
                        review_scope=True, mask_profile="object_foreground")
        self.idle()
        self.assert_waiting()
        self.assertEqual(self.calls(), COLMAP_STEPS)
        _, steps = self.done(self.box())
        self.assertEqual(steps["early_start"]["state"], "used")
        self.assertEqual(self.calls(), [*COLMAP_STEPS, "masks"])

    def test_upload_that_brings_its_own_box_starts_as_a_job_not_as_early_work(self):
        self.upload(box=True)
        self.wait_for(lambda: self.jobs.read("scan").status == "complete")
        self.assertEqual(self.calls(), ["masks", *COLMAP_STEPS])

    def test_any_failure_leaves_the_scan_waiting_and_the_job_does_every_step_itself(self):
        for number, problem in enumerate((
            "fail-feature_extractor", "fail-exhaustive_matcher", "kill-mapper", "fail-image_undistorter",
        )):
            with self.subTest(problem):
                trigger, scan_id = self.control / problem, f"scan-{number}"
                trigger.touch()
                scan = self.upload(scan_id)
                self.idle()
                self.assert_waiting(scan_id)
                self.assertFalse((scan / FOLDER).exists())
                self.assertFalse(self.main.early_start.needs(scan_id))  # not tried again and again
                trigger.unlink()
                (self.control / "calls").unlink()
                _, steps = self.done(self.box(scan_id), scan_id)
                self.assertEqual(self.calls(), ["masks", *COLMAP_STEPS])
                self.assertEqual(steps["early_start"]["state"], "not_used")
                self.assertIn("failed", steps["early_start"]["reason"])

    def test_disk_that_fills_up_meanwhile_is_only_a_lost_head_start(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.object(EarlyWork, "_run_native", side_effect=full):
            scan = self.upload()
            self.idle()
        self.assert_waiting()
        self.assertFalse((scan / FOLDER).exists())
        _, steps = self.done(self.box())
        self.assertEqual(self.calls(), ["masks", *COLMAP_STEPS])
        self.assertIn("No space left", steps["early_start"]["reason"])

    def test_failure_after_the_box_joined_falls_back_to_the_normal_steps(self):
        for step in ("mapper", "image_undistorter"):
            with self.subTest(step):
                hold, trigger = self.hold(step), self.control / f"kill-{step}"
                self.upload(step)
                self.wait_for(lambda: step in self.calls())
                thread = self.box(step)
                self.wait_for(lambda: self.jobs.read(step).message.startswith("Step"))
                trigger.touch()
                with patch.object(object_pipeline, "prepare_photos", wraps=object_pipeline.prepare_photos) as normal:
                    normal.side_effect = lambda *arguments: trigger.unlink() or unittest.mock.DEFAULT
                    hold.unlink()
                    _, steps = self.done(thread, step)
                normal.assert_called_once()
                self.assertEqual(steps["early_start"]["state"], "not_used")
                (self.control / "calls").unlink()

    def test_stopping_the_backend_ends_a_joined_job_instead_of_starting_over(self):
        for step, calls in (("mapper", COLMAP_STEPS[:-1]), ("image_undistorter", [*COLMAP_STEPS, "masks"])):
            with self.subTest(step):
                hold = self.hold(step)
                self.upload(step)
                self.wait_for(lambda: step in self.calls())
                thread = self.box(step)
                self.wait_for(lambda: self.jobs.read(step).message.startswith("Step"))
                self.wait_for(lambda: self.calls() == calls)
                (self.control / f"stop-{step}").touch()
                hold.unlink()
                thread.join(20)
                self.assertEqual(self.jobs.read(step).status, "failed")
                self.assertEqual(self.calls(), calls)
                self.assertFalse((self.main.FAILED_DIR / step / "capture" / FOLDER).exists())
                (self.control / "calls").unlink()
                (self.control / f"stop-{step}").unlink()

    def test_other_quality_starts_from_a_clean_workspace(self):
        self.upload("ended")
        self.idle()
        _, steps = self.done(self.box("ended", preset="detail"), "ended")
        self.assertEqual(steps["early_start"]["reason"], "Prepared for preview, not detail.")
        hold = self.hold("mapper")
        self.upload("running")
        self.wait_for(lambda: self.calls().count("mapper") == 3)
        thread = self.box("running", preset="detail")
        self.wait_for(lambda: self.calls().count("mapper") == 4)
        hold.unlink()
        _, steps = self.done(thread, "running")
        self.assertEqual(steps["early_start"]["state"], "not_used")
        cameras, = (command["argv"] for command in steps["automatic_object"]["commands"]
                    if command["phase"] == "undistortion-cameras")
        self.assertEqual(cameras[cameras.index("--max_image_size") + 1], "3200")

    def test_files_that_cannot_be_moved_leave_a_clean_workspace(self):
        self.upload()
        self.idle()
        rename = os.rename

        def failing(source, destination):
            if Path(destination).name == "dense":
                raise OSError("no")
            rename(source, destination)

        with patch("app.early_start.os.rename", side_effect=failing):
            _, steps = self.done(self.box())
        self.assertEqual(steps["early_start"]["state"], "not_used")
        self.assertEqual(self.calls(), [*COLMAP_STEPS, "masks", *COLMAP_STEPS])

    def test_job_that_fails_stops_its_early_work_before_moving_the_workspace(self):
        self.hold("image_undistorter")
        self.upload()
        self.wait_for(lambda: "image_undistorter" in self.calls())
        self.masks_problem = RuntimeError("no masks")
        self.box().join(20)
        job = self.jobs.read("scan")
        self.assertEqual((job.status, job.message), ("failed", "no masks"))
        self.assertIsNone(self.main.early_start._running)
        failed = self.main.FAILED_DIR / "scan/capture"
        self.assertTrue((failed / "images").is_dir())
        self.assertFalse((failed / FOLDER).exists())
        reserve_heavy_work("next job").close()

    def test_deleting_a_scan_stops_its_early_work_and_frees_the_computer(self):
        hold = self.hold("mapper")
        self.upload("deleted")
        self.wait_for(lambda: "mapper" in self.calls())
        self.upload("kept")
        self.assertEqual(self.main.delete_scan("deleted"), {"deleted": "deleted"})
        self.assertFalse((self.main.PROCESSING_DIR / "deleted").exists())
        self.assertFalse(list((self.root / "jobs").glob("deleted*")))
        self.wait_for(lambda: self.calls().count("mapper") == 2)  # the other scan's turn
        hold.unlink()
        self.idle()
        # Early work that has ended goes with its scan too.
        self.assertTrue((self.main.PROCESSING_DIR / "kept/capture" / FOLDER / "dense").is_dir())
        self.main.delete_scan("kept")
        self.assertFalse((self.main.PROCESSING_DIR / "kept").exists())
        self.assertTrue(self.main.early_start.needs("kept"))

    def test_shrinking_photos_can_be_stopped_too(self):
        from app import colmap_runner
        looks = []

        def slow(images, destination, name):
            for _ in range(2000):
                (images / name).stat()
                looks.append(name)
                sleep(0.01)

        with patch.object(colmap_runner, "_reduce_photo", side_effect=slow):
            self.upload()
            self.wait_for(lambda: looks)
            self.main.delete_scan("scan")
        self.assertLess(len(looks), 2000)
        self.assertIsNone(self.main.early_start._running)

    def restart(self, while_running=lambda: None):
        async def serve():
            async with self.main.lifespan(self.main.app):
                await asyncio.to_thread(while_running)
        asyncio.run(serve())

    def test_restart_keeps_the_scan_waiting_and_starts_over(self):
        hold = self.hold("mapper")
        scan = self.upload()
        self.wait_for(lambda: "mapper" in self.calls())
        self.restart()
        self.assertIsNone(self.main.early_start._running)  # stopping does not leave tools behind
        self.assert_waiting()
        # A crash instead leaves a half-made folder, which the next start must not trust.
        (scan / FOLDER / "dense").mkdir(parents=True)
        (scan / FOLDER / "dense/half").touch()
        hold.unlink()
        (self.control / "calls").unlink()
        with patch.multiple(self.main, early_start=EarlyStart(), job_line=JobLine()):
            self.restart(self.idle)
            self.assert_waiting()
            self.assertEqual(self.calls(), COLMAP_STEPS)
            self.main.job_line.closed = False
            done, steps = self.done(self.box())
        self.assertEqual(steps["early_start"]["state"], "used")
        self.assertFalse((done / "dense/half").exists())

    def test_folder_nobody_vouches_for_is_removed_and_ignored(self):
        self.main.EARLY_START = ""
        scan = self.upload()
        (scan / FOLDER / "dense").mkdir(parents=True)
        _, steps = self.done(self.box())
        self.assertNotIn("early_start", steps)
        self.assertEqual(self.calls(), ["masks", *COLMAP_STEPS])

    def test_nothing_starts_when_switched_off_short_of_space_or_busy(self):
        self.main.EARLY_START = ""
        self.upload("off")
        self.main.EARLY_START = "on"
        with patch("app.early_start.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            self.upload("full")
        with patch("app.early_start.shutil.disk_usage", side_effect=OSError("gone")), \
                self.assertLogs("uvicorn.error", "ERROR"):
            self.upload("odd")
        held = reserve_heavy_work("another program")
        self.upload("busy")
        held.close()
        for scan_id in ("off", "full", "odd", "busy"):
            self.assert_waiting(scan_id)
        self.assertEqual(self.calls(), [])

    def test_older_flow_that_does_not_wait_finds_the_computer_free(self):
        self.hold("mapper")
        self.upload("waiting")
        self.wait_for(lambda: "mapper" in self.calls())
        seen = []

        def legacy(*arguments, **options):
            seen.append(self.main.early_start._running)
            self.main.offer_early_start()  # nothing may slip in while it runs
            seen.append(self.main.early_start._running)

        with patch.object(self.main, "OBJECT_UPLOAD_POLICY", "one_box"), \
                patch.object(self.main, "_process_scan", side_effect=legacy):
            self.upload("scene", mode="scene_scan", object_preset=None)
        self.assertEqual(seen, [None, None])
        self.assertNotEqual(self.jobs.read("scene").status, "failed")
        self.assert_waiting("waiting")

    def test_time_limit_counts_work_but_not_waiting(self):
        self.upload()
        self.idle()
        work = self.main.early_start.work_for("scan", self.main.PROCESSING_DIR / "scan/capture")
        worked = work.seconds
        sleep(0.05)
        self.assertEqual(work.seconds, worked)
        work._seconds = 1000.0
        limits = []

        def convert(root, *, model_exporter, **options):
            model_exporter(root / "sparse/0", root)
            return SimpleNamespace(as_dict=dict)

        def run(command, *, timeout, **options):
            limits.append(timeout)
            return SimpleNamespace(returncode=0)

        with patch.object(object_pipeline, "convert_capture_mask_set", convert), \
                patch("app.object_pipeline.subprocess.run", side_effect=run):
            self.box().join(20)
        limit, = limits
        self.assertTrue(700 < limit <= 800, limit)

    def test_early_work_has_the_same_time_limit(self):
        self.hold("mapper")
        presets = {"preview": object_pipeline.ObjectPreset(1600, 960, 200_000, 1_000_000, 1)}
        with patch.dict(object_pipeline.OBJECT_PRESETS, presets):
            self.upload()
            self.idle()
        self.assert_waiting()
        self.assertIn("time limit", self.main.early_start._known["scan"].problem)
        reserve_heavy_work("next job").close()

    def test_shared_admission_is_given_up_only_by_the_last_holder(self):
        first = reserve_heavy_work("job")
        second = first.share()
        first.close()
        with self.assertRaises(HeavyWorkBusy):
            reserve_heavy_work("next job")
        second.close()
        reserve_heavy_work("next job").close()


if __name__ == "__main__":
    unittest.main()
