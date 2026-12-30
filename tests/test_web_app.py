from __future__ import annotations

from io import BytesIO
import importlib.util
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.jobs import JobStore
from heavy_work_fixture import isolated_heavy_work
from test_object_box import phone_scan
from test_web_box_photos import BROWSER


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "FastAPI runtime not installed")
class WebAppTests(unittest.TestCase):
    def setUp(self):
        from app import main
        self.main = main
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for setting in ("INCOMING_DIR", "PROCESSING_DIR", "COMPLETED_DIR", "FAILED_DIR"):
            directory = self.root / setting.lower()
            directory.mkdir()
            self.enterContext(patch.object(main, setting, directory))
        self.jobs = JobStore(self.root / "jobs")
        self.enterContext(patch.object(main, "jobs", self.jobs))

    def paused(self, scan_id="job"):
        source = self.root / f"source-{scan_id}/capture"
        source.mkdir(parents=True)
        phone_scan(source)
        archive = self.main.INCOMING_DIR / f"{scan_id}.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    output.write(path, path.relative_to(source.parent))
        self.jobs.create(scan_id)
        self.main.process_scan(scan_id, archive, True, True, object_preset="preview")
        return archive

    def finish(self, scan_id="job", *, preview=True):
        from fastapi import BackgroundTasks
        background = BackgroundTasks()
        self.main.start_object_from_box(scan_id, background, {"frame_id": 1, "box": [0.2, 0.2, 0.8, 0.8]})

        def reconstructed(package, preset, **kwargs):
            if preview:
                model = package.scan_root / "exports/model"
                model.mkdir(parents=True)
                Image.new("RGBA", (300, 300), (200, 80, 40, 255)).save(model / "preview.png")
            return {}

        with patch.object(self.main, "reconstruct_object", side_effect=reconstructed):
            background.tasks[0].func(*background.tasks[0].args).join(20)
        return self.jobs.read(scan_id)

    def test_page_is_served_and_calls_only_routes_the_backend_has(self):
        response = self.main.web_app()
        page = Path(response.path).read_text()
        self.assertEqual(response.media_type, "text/html")
        self.assertIn("<title>Scanner</title>", page)
        routes = {(method, route.path) for route in self.main.app.routes
                  for method in getattr(route, "methods", ())}
        called = {
            ("GET", "/scans/summary"), ("GET", "/scans/{scan_id}"),
            ("POST", "/uploads"), ("PATCH", "/uploads/{upload_id}"), ("DELETE", "/uploads/{upload_id}"),
            ("POST", "/uploads/{upload_id}/resume"), ("POST", "/uploads/{upload_id}/finish"),
            ("DELETE", "/scans/{scan_id}"), ("POST", "/scans/{scan_id}/again"), ("GET", "/scans/{scan_id}/photos"),
            ("GET", "/scans/{scan_id}/photos/{frame_id}"), ("POST", "/scans/{scan_id}/object-box"),
            ("GET", "/scans/{scan_id}/artifacts"), ("GET", "/scans/{scan_id}/thumbnail"),
            ("GET", "/scans/{scan_id}/files/{relative_path:path}"),
        }
        self.assertTrue(called <= routes, called - routes)
        for fragment in ("/photos", "/object-box", "/artifacts", "/thumbnail", "/files/", "/again", "/scans/summary?limit=50",
                         "run_reconstruction=true&object_preset=preview"):
            self.assertIn(fragment, page)
        # No third-party script, style or font: the page must work with no internet.
        self.assertEqual(re.findall(r"""(?:src|href)=["']https?://""", page), [])

    def test_summary_is_slim_and_unchanged_polls_get_an_empty_304(self):
        self.jobs.create("job")
        self.jobs.update("job", status="processing", stage="validating")
        self.jobs.update("job", status="processing", stage="reconstructing", image_count=3,
                         message="Step 1 of 8: Masks.", outputs={"sparse": "/a/long/path"})
        first = self.main.list_scan_summaries()
        self.assertEqual(json.loads(first.body), [{
            "scan_id": "job", "status": "processing", "stage": "reconstructing", "image_count": 3,
            "created_at": self.jobs.read("job").created_at}])
        self.assertEqual(first.headers["cache-control"], "private, no-cache")
        tag = first.headers["etag"]
        # A progress message is not drawn in the list, so it does not cost a download.
        self.jobs.update("job", status="processing", stage="reconstructing", message="Step 2 of 8: Features.")
        # A restarted backend and a tag weakened by a proxy must still match.
        with patch.object(self.main, "jobs", JobStore(self.root / "jobs")):
            for sent in (tag, f"W/{tag}", f'"other", {tag}'):
                again = self.main.list_scan_summaries(if_none_match=sent)
                self.assertEqual((again.status_code, again.body), (304, b""))
                self.assertEqual(again.headers["etag"], tag)
        self.assertEqual(self.main.list_scan_summaries(if_none_match='"other"').status_code, 200)

    def test_summary_never_answers_304_after_a_visible_change(self):
        self.jobs.create("job")
        changes = [
            lambda: self.jobs.update("job", status="processing", stage="validating"),
            lambda: self.jobs.update("job", status="processing", stage="validating", image_count=3),
            lambda: self.jobs.update("job", status="processing", stage="awaiting_box"),
            lambda: self.jobs.update("job", status="processing", stage="reconstructing"),
            lambda: self.jobs.update("job", status="failed", message="No."),
            lambda: self.jobs.create("second"),
            lambda: self.jobs.delete("job"),
        ]
        tag = self.main.list_scan_summaries().headers["etag"]
        for number, change in enumerate(changes):
            with self.subTest(change=number):
                change()
                response = self.main.list_scan_summaries(if_none_match=tag)
                self.assertEqual(response.status_code, 200)
                self.assertNotEqual(response.headers["etag"], tag)
                tag = response.headers["etag"]

    def test_summary_is_not_taken_for_a_scan_id_and_the_phone_list_keeps_every_field(self):
        paths = [route.path for route in self.main.app.routes if "GET" in getattr(route, "methods", ())]
        self.assertLess(paths.index("/scans/summary"), paths.index("/scans/{scan_id}"))
        self.jobs.create("job")
        self.assertEqual(self.main.list_scan_jobs(limit=50), [self.jobs.read("job")])

    def test_thumbnail_is_the_first_photo_until_the_model_preview_exists(self):
        self.paused()
        response = self.main.get_scan_thumbnail("job", max_size=64)
        self.assertEqual(response.media_type, "image/jpeg")
        with Image.open(BytesIO(response.body)) as image:
            self.assertEqual(image.size, (40, 60))
        self.finish()
        response = self.main.get_scan_thumbnail("job", max_size=128)
        self.assertEqual(response.media_type, "image/png")
        with Image.open(BytesIO(response.body)) as image:
            self.assertEqual((image.size, image.mode), ((128, 128), "RGBA"))

    def test_model_picture_is_webp_only_for_a_browser_that_takes_it(self):
        self.paused()
        photo = self.main.get_scan_thumbnail("job", max_size=64, accept="image/webp,*/*")
        self.assertEqual(photo.media_type, "image/jpeg")
        self.finish()
        picture = Image.new("RGBA", (300, 300))
        picture.paste((200, 80, 40, 255), (100, 100, 300, 300))
        picture.save(next(self.main.COMPLETED_DIR.glob("job/*/exports/model/preview.png")))
        for accept, expected in ((None, "png"), ("*/*", "png"), ("image/png,*/*;q=0.8", "png"),
                                 ("image/avif,image/webp,image/apng,*/*;q=0.8", "webp")):
            with self.subTest(accept=accept):
                response = self.main.get_scan_thumbnail("job", max_size=128, accept=accept)
                self.assertEqual((response.media_type, response.headers["vary"]), (f"image/{expected}", "Accept"))
                with Image.open(BytesIO(response.body)) as image:
                    self.assertEqual((image.format, image.size, image.mode), (expected.upper(), (128, 128), "RGBA"))
                    self.assertEqual((image.getpixel((5, 5))[3], image.getpixel((90, 90))[3]), (0, 255))
        with patch.dict(Image.SAVE, {"WEBP": Mock(side_effect=OSError("no WebP in this Pillow"))}):
            response = self.main.get_scan_thumbnail("job", max_size=128, accept="image/webp")
        self.assertEqual(response.media_type, "image/png")

    def test_delete_removes_upload_workspace_and_record_but_keeps_the_library_copy(self):
        from fastapi import HTTPException
        archive = self.paused()
        library = self.root / "library/scan"
        library.mkdir(parents=True)
        (library / "scan.blend").write_text("kept")
        job = self.finish()
        self.assertEqual(job.status, "complete")
        self.assertEqual(self.main.delete_scan("job"), {"deleted": "job"})
        self.assertFalse(archive.exists())
        self.assertFalse((self.main.COMPLETED_DIR / "job").exists())
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual((library / "scan.blend").read_text(), "kept")
        with self.assertRaises(HTTPException) as caught:
            self.main.delete_scan("job")
        self.assertEqual(caught.exception.status_code, 404)

    def test_delete_of_a_paused_scan_blocks_a_box_sent_at_the_same_moment(self):
        from fastapi import BackgroundTasks, HTTPException
        self.paused()
        real_rmtree = self.main.shutil.rmtree
        attempts = []

        def racing(path, *args, **kwargs):
            # A box arriving while files are being removed must be refused.
            with self.assertRaises(HTTPException) as caught:
                self.main.start_object_from_box("job", BackgroundTasks(), {"frame_id": 1, "box": [0.2, 0.2, 0.8, 0.8]})
            attempts.append(caught.exception.status_code)
            # No terminal record may appear, or the notifier would announce a failure.
            self.assertEqual(self.jobs.read("job").status, "processing")
            return real_rmtree(path, *args, **kwargs)

        with patch.object(self.main.shutil, "rmtree", side_effect=racing):
            self.main.delete_scan("job")
        self.assertEqual(attempts, [409])
        self.assertFalse((self.main.PROCESSING_DIR / "job").exists())
        self.assertEqual(self.jobs.list(), [])

    def test_paused_scan_that_cannot_be_removed_is_reported_as_failed_not_lost(self):
        from fastapi import HTTPException
        self.paused()
        with patch.object(self.main.shutil, "rmtree", side_effect=OSError("device busy")), \
                self.assertRaises(HTTPException) as caught:
            self.main.delete_scan("job")
        self.assertEqual(caught.exception.status_code, 500)
        job = self.jobs.read("job")
        self.assertEqual(job.status, "failed")
        self.assertIn("device busy", job.message)
        self.main.delete_scan("job")
        self.assertEqual(self.jobs.list(), [])

    def test_delete_removes_a_workspace_preserved_under_a_recovery_name(self):
        self.paused()
        kept = self.main.FAILED_DIR / "job-interrupted-1"
        (self.main.PROCESSING_DIR / "job").rename(kept)
        other = self.main.FAILED_DIR / "job-of-someone-else"
        other.mkdir()
        self.jobs.update("job", status="failed", message="fixture",
                         outputs={"package_dir": str(other), "interrupted_workspace": str(kept)})
        self.main.delete_scan("job")
        self.assertFalse(kept.exists())
        self.assertTrue(other.is_dir())

    def test_running_scan_cannot_be_deleted(self):
        from fastapi import BackgroundTasks, HTTPException
        archive = self.paused()
        self.main.start_object_from_box("job", BackgroundTasks(), {"frame_id": 1, "box": [0.2, 0.2, 0.8, 0.8]})
        with self.assertRaises(HTTPException) as caught:
            self.main.delete_scan("job")
        self.assertEqual(caught.exception.status_code, 409)
        self.assertTrue(archive.is_file())
        self.assertTrue((self.main.PROCESSING_DIR / "job/capture/images").is_dir())

    def again(self, scan_id="job"):
        """Ask for another run and do its background work, as the server does after answering."""
        from fastapi import BackgroundTasks
        background = BackgroundTasks()
        record = self.main.scan_again(scan_id, background)
        self.assertEqual((record.status, record.stage), ("processing", "queued"))
        task, = background.tasks
        task.func(*task.args, **task.kwargs)
        return self.jobs.read(record.scan_id)

    def test_again_makes_a_second_scan_from_the_stored_package(self):
        archive = self.paused()
        done = self.finish()
        made = self.again()
        self.assertNotEqual(made.scan_id, "job")
        self.assertEqual((made.status, made.stage, made.image_count), ("processing", "awaiting_box", done.image_count))
        copy = self.main.INCOMING_DIR / f"{made.scan_id}.zip"
        self.assertTrue(copy.samefile(archive))
        self.assertEqual(self.jobs.read("job"), done)
        self.assertEqual(self.main.list_scan_photos(made.scan_id), self.main.list_scan_photos("job"))
        # Either scan can go without taking the other's package.
        self.main.delete_scan("job")
        self.assertTrue(zipfile.is_zipfile(copy))
        self.assertEqual(self.finish(made.scan_id).status, "complete")
        self.assertEqual(self.again(made.scan_id).stage, "awaiting_box")

    def test_again_works_after_a_failure_and_after_a_check_but_not_while_a_scan_is_active(self):
        from fastapi import HTTPException
        archive = self.paused()
        with self.assertRaises(HTTPException) as refused:
            self.again()
        self.assertEqual(refused.exception.status_code, 409)
        self.jobs.update("job", status="failed", message="Interrupted.")
        self.assertEqual(self.again().stage, "awaiting_box")
        self.jobs.create("checked")
        (self.main.INCOMING_DIR / "checked.zip").write_bytes(archive.read_bytes())
        self.assertEqual(self.main.validate_uploaded_scan("checked", self.main.INCOMING_DIR / "checked.zip").status,
                         "validated")
        self.assertEqual(self.again("checked").stage, "awaiting_box")

    def test_again_without_a_usable_package_asks_for_an_upload_and_leaves_nothing(self):
        from fastapi import HTTPException
        archive = self.paused()
        self.jobs.update("job", status="failed", message="No.")

        def refused(status):
            with self.assertRaises(HTTPException) as error:
                self.again()
            self.assertEqual(error.exception.status_code, status)
            self.assertEqual([job.scan_id for job in self.jobs.list()], ["job"])
            self.assertLessEqual({path.name for path in self.main.INCOMING_DIR.iterdir()}, {"job.zip"})

        with patch.object(self.main.os, "link", side_effect=PermissionError("no links here")):
            refused(500)
        # Deleted from another tab between the check and the link.
        with patch.object(self.main.os, "link", side_effect=FileNotFoundError("gone")):
            refused(404)
        with patch.object(self.jobs, "update", side_effect=OSError("disk full")):
            refused(500)
        outside = self.root / "outside.zip"
        archive.rename(outside)
        refused(404)
        archive.symlink_to(outside)
        refused(404)

    def test_again_sends_a_scene_scan_through_the_phone_review_not_the_box(self):
        source = self.root / "scene/capture"
        source.mkdir(parents=True)
        phone_scan(source, mode="scene_scan")
        archive = self.main.INCOMING_DIR / "scene.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    output.write(path, path.relative_to(source.parent))
        self.jobs.create("scene")
        # The page sends every upload to the box step, which refuses a Scene scan.
        self.main.process_scan("scene", archive, True, True, object_preset="preview")
        self.assertIn("Scene mode", self.jobs.read("scene").message)
        with patch.object(self.main, "_process_scan") as started:
            made = self.again("scene")
        started.assert_called_once()
        self.assertEqual(started.call_args.args, (
            made.scan_id, self.main.INCOMING_DIR / f"{made.scan_id}.zip", True, True,
            "auto_roi", False, True, "scene_geometry"))

    def test_delete_removes_a_failed_workspace_and_never_follows_a_link(self):
        self.paused()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("not ours")
        self.jobs.update("job", status="failed", message="fixture")
        (self.main.FAILED_DIR / "job").symlink_to(outside, target_is_directory=True)
        self.main.delete_scan("job")
        self.assertEqual((outside / "keep.txt").read_text(), "not ours")
        self.assertFalse((self.main.FAILED_DIR / "job").is_symlink())
        self.assertFalse((self.main.PROCESSING_DIR / "job").exists())


# What the box-photo tests' stand-in browser lacks: the home screen's slots, a real ZIP
# file, and an upload that each test lets through by itself.
UPLOAD_BROWSER = r"""
const fs = require("node:fs");
const PAGE_IDS = {view: viewNode, "home-link": home};
const byId = (id) => PAGE_IDS[id] || find((node) => node.id === id);
globalThis.document.getElementById = byId;
Object.assign(Node.prototype, {
  contains(node) { return node === this || this.children.some((child) => child.nodeType && Node.prototype.contains.call(child, node)); },
  hasChildNodes() { return this.children.length > 0; },
  remove() { this.parent.children = this.parent.children.filter((other) => other !== this); this.parent = null; },
  querySelector(tag) { return find((node) => node.tag === tag, this); },
});
Object.defineProperty(Node.prototype, "textContent", {
  get() { return this.children.map((child) => child.nodeType === 3 ? child.text : child.textContent).join(""); },
  set(text) { this.children = [{nodeType: 3, text}]; },
});
Object.defineProperty(Picture.prototype, "id", {value: undefined, writable: true});
const add = Node.prototype.addEventListener;
Node.prototype.addEventListener = function (type, call, options) {
  add.call(this, type, options?.once ? (event) => { this.on[type] = this.on[type].filter((other) => other !== wrapped); return call(event); } : call);
  const wrapped = this.on[type].at(-1);
};
const local = new Map();   // object URL -> the photo's bytes
URL.createObjectURL = (blob) => { const url = `blob:${local.size}`; local.set(url, blob); return url; };
URL.revokeObjectURL = () => {};
const decoded = [];        // the photos the page asked the browser to shrink
globalThis.createImageBitmap = async (photo, options) => {
  decoded.push([Buffer.from(await photo.arrayBuffer()).toString("latin1"), options.resizeWidth]);
  return {width: 960, height: 720, close() {}};
};
Object.assign(Node.prototype, {getContext: () => ({drawImage() {}}), toBlob(done) { done(new Blob(["small"])); }});
AbortSignal.timeout = () => undefined;
globalThis.history = {pushState: (state, title, hash) => { location.hash = hash; }};
location.hash = "#/";
const ZIP = fs.readFileSync(process.env.SCAN_ZIP);
const file = new File([ZIP], "scan.zip");
let leaving = null;
globalThis.window.addEventListener = (type, call) => { if (type === "beforeunload") leaving = call; };
let stage = "queued", uploads = [], answers = [], polls = 0;
globalThis.XMLHttpRequest = class {
  constructor() { this.upload = {}; uploads.push(this); }
  open() {}
  abort() {}
  send(part) {
    this.finish = () => { this.status = 200; this.responseText = JSON.stringify({offset: file.size}); this.onloadend(); return idle(); };
    this.drop = () => { this.status = 0; this.responseText = ""; this.onloadend(); return idle(); };
  }
};
globalThis.fetch = async (path, options = {}) => {
  const answer = (status, body) => ({ok: status < 400, status, json: async () => body});
  const job = {scan_id: "job", status: "processing", stage};
  if (path.startsWith("/scans/summary")) return answer(200, []);
  if (path === "/scans/job/object-box") {
    sent.push(JSON.parse(options.body));
    const next = answers.shift() || {status: 200};
    if (next.lost) throw new TypeError("Failed to fetch");
    if (next.status === 200) stage = "reconstructing";
    return answer(next.status, next.status === 200 ? job : {detail: next.detail});
  }
  if (path === "/scans/job/photos") return answer(200, {photos: SERVED.map((frame_id) => ({frame_id}))});
  if (path === "/scans/job") { polls++; return answer(200, job); }
  if (path.startsWith("/uploads?")) return answer(200, {upload_id: "job", offset: 0});
  if (path === "/uploads/job/resume") return answer(200, {offset: 0});
  if (path === "/uploads/job/finish") return answer(200, job);
  return answer(404, {detail: path});
};
// File reads finish on their own time, so give them a few turns.
const real = require("node:timers/promises");
const idle = async () => { for (let turn = 0; turn < 12; turn++) await real.setTimeout(2); };
// Run the page's timers that are due within `wait`, once.
const pass = async (wait) => { const due = timers.filter((timer) => timer.wait <= wait); timers = timers.filter((timer) => timer.wait > wait); due.forEach((timer) => timer.call()); await idle(); };
const button = () => find((node) => node.className === "primary wide");
const picture = () => find((node) => node.tag === "img");
const choose = async () => {
  const input = find((node) => node.type === "file");
  input.files = [file];
  input.fire("change");
  await idle();
  const waiting = images.at(-1);
  // The computer has no photos of this scan yet.
  if (waiting && waiting.src) waiting.settle(waiting.src.startsWith("blob:") ? "load" : "error");
  await idle();
};
const draw = async (to = 80) => {
  const photo = find((node) => node.className === "photo");
  await photo.fire("pointerdown", {clientX: 10, clientY: 10});
  await photo.fire("pointermove", {clientX: to, clientY: to});
  await photo.fire("pointerup", {clientX: to, clientY: to});
};
"""


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class BoxDuringUploadTests(unittest.TestCase):
    """The box screen opens from the ZIP on this device while the upload is running."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def scan_zip(self, *, compression=zipfile.ZIP_STORED, folder="capture/", padded=False, change=None, **scan):
        """A phone export; `change` may edit the unpacked scan first."""
        source = Path(tempfile.mkdtemp(dir=self.root)) / "capture"
        source.mkdir()
        phone_scan(source, **scan)
        for path in (source / "images").iterdir():  # The fixture's photos are not JPEGs.
            exif = Image.Exif()
            exif[274] = 6  # "Turn me": the computer ignores it, so the page must too.
            Image.open(path).convert("RGB").save(path, "JPEG", exif=exif)
        if change:
            change(source)
        archive = source.parent / "scan.zip"
        with zipfile.ZipFile(archive, "w", compression) as output:
            for path in sorted(source.rglob("*")):
                info = zipfile.ZipInfo.from_file(path, folder + str(path.relative_to(source)))
                info.extra = b"\x99\x99\x04\x00abcd" if padded else b""
                output.writestr(info, b"" if path.is_dir() else path.read_bytes(), compression)
                info.extra = b""  # Only in front of the data, not in the index.
        return archive

    def run_page(self, archive, scenario):
        with zipfile.ZipFile(self.scan_zip()) as package:
            frames = json.loads(package.read("capture/metadata/frames.json"))
        page = (ROOT / "backend/app/web/index.html").read_text()
        script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
        program = (f"const COUNT = 0, SERVED = {json.dumps([frame['id'] for frame in frames])};\n{BROWSER}\n{UPLOAD_BROWSER}\n"
                   f"(() => {{{script}\nglobalThis.zipPhotos = zipPhotos;}})();\n"
                   # A scenario left waiting for ever would otherwise end quietly as a success.
                   f"process.exitCode = 1;\n(async () => {{ await idle();\n{scenario}\nprocess.exit(0); }})()"
                   ".catch((error) => { console.error(error); process.exit(1); });")
        result = subprocess.run(["node", "-"], input=program, text=True, capture_output=True, timeout=30,
                                env={"PATH": str(Path(shutil.which("node")).parent), "SCAN_ZIP": str(archive)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_photos_ids_and_bytes_are_the_ones_the_computer_would_use(self):
        from app.scan_metadata import load_scan_metadata
        for options in ({}, {"compression": zipfile.ZIP_DEFLATED}, {"folder": ""}, {"capture_outline": True}, {"padded": True}):
            with self.subTest(options=str(options)):
                archive = self.scan_zip(**options)
                unpacked = Path(tempfile.mkdtemp(dir=self.root))
                with zipfile.ZipFile(archive) as package:
                    package.extractall(unpacked)
                scan = unpacked / options.get("folder", "capture/")
                expected = [[frame.id, (scan / frame.image).read_bytes().hex()]
                            for frame in load_scan_metadata(scan / "metadata").frames]
                output = self.run_page(archive, """
                  const {photos, open} = await zipPhotos(file);
                  const read = async (name) => Buffer.from(await (await open(name)).arrayBuffer()).toString("hex");
                  console.log(JSON.stringify(await Promise.all(photos.map(async (photo) => [photo.frame_id, await read(photo.name)]))));
                """)
                self.assertEqual(json.loads(output), expected)

    def test_anything_else_opens_the_box_screen_only_after_the_upload(self):
        def bytes_of(edit):
            archive = self.scan_zip()
            data = bytearray(archive.read_bytes())
            edited = edit(data)
            archive.write_bytes(data if edited is None else edited)
            return archive

        end = lambda data: data.rindex(b"PK\x05\x06")
        index = lambda data: data.index(b"PK\x01\x02")

        def session(**changes):
            def change(source):
                path = source / "metadata/session.json"
                path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))
            return change

        def zip64(data):
            struct.pack_into("<II", data, end(data) + 12, 0xFFFFFFFF, 0xFFFFFFFF)

        def encrypted(data):
            at = index(data)
            while at < end(data):
                data[at + 8] |= 1
                at += 46 + sum(struct.unpack_from("<HHH", data, at + 28))

        def png(source):
            frames = source / "metadata/frames.json"
            frames.write_text(frames.read_text().replace(".jpg", ".png"))
            for path in list((source / "images").iterdir()):
                path.rename(path.with_suffix(".png"))

        def photo_header(data):
            data[data.rindex(b"PK\x03\x04", 0, data.index(b"images/frame"))] = 0

        cases = {
            "scene scan": self.scan_zip(change=session(scan_mode="scene_scan")),
            "own box": self.scan_zip(box=True),
            "older outline draft": self.scan_zip(draft=True),
            "other compression": self.scan_zip(compression=zipfile.ZIP_BZIP2),
            "no session": self.scan_zip(change=lambda source: (source / "metadata/session.json").unlink()),
            "missing photo": self.scan_zip(change=lambda source: max((source / "images").iterdir()).unlink()),
            "photos in another format": self.scan_zip(change=png),
            "encrypted": bytes_of(encrypted),
            "zip64": bytes_of(zip64),
            "cut short": bytes_of(lambda data: data[:-40]),
            "damaged index": bytes_of(lambda data: data.__setitem__(index(data), 0)),
            "damaged photo header": bytes_of(photo_header),
            "not a zip": bytes_of(lambda data: bytes(200_000)),
        }
        for name, archive in cases.items():
            with self.subTest(name):
                self.run_page(archive, """
                  await choose();
                  assert.equal(picture(), undefined);
                  assert.match(byId("home-upload").textContent, /Sending the scan/);
                  await uploads[0].finish();
                  assert.equal(location.hash, "#/scan/job");
                """)

    def test_a_box_pressed_during_the_upload_is_sent_by_itself_once_it_can_be(self):
        self.run_page(self.scan_zip(), """
          await choose();
          assert.equal(await local.get(picture().src).text(), "small");
          assert.deepEqual([decoded[0][0].slice(0, 2), decoded[0][0].includes("Exif"), decoded[0][1]], ["\\xff\\xd8", false, 960]);
          assert.match(byId("home-upload").textContent, /^Sending0%Cancel/);
          await draw();
          button().fire("click");
          assert.equal(button().textContent, "Starts after the upload");
          const card = picture().parent;
          await uploads[0].finish();
          assert.deepEqual([location.hash, picture().parent === card, sent], ["#/scan/job", true, []]);
          assert.match(byId("home-upload").textContent, /^SentDelete scan/);
          stage = "awaiting_box";
          await pass(500);
          assert.deepEqual(sent, [{frame_id: SERVED[0], box: [0.1, 0.1, 0.8, 0.8], preset: "preview", export_style: "standard"}]);
          assert.match(viewNode.textContent, /Working on it/);
        """)

    def test_changing_the_box_takes_the_press_back_but_a_tap_does_not(self):
        self.run_page(self.scan_zip(), """
          await choose();
          await draw();
          button().fire("click");
          await draw(11);                              // a tap
          assert.equal(button().textContent, "Starts after the upload");
          await draw(60);
          assert.deepEqual([button().textContent, button().disabled], ["Make 3D model", false]);
          button().fire("click");
          find((node) => node["aria-label"] === "Next photo").fire("click");
          picture().fire("load");                      // a late event from the photo before
          await draw();
          assert.equal(button().disabled, true);
          await idle();
          picture().settle("load");
          stage = "awaiting_box";
          await uploads[0].finish();
          assert.deepEqual(sent, []);
          await draw(50);
          button().fire("click");
          await idle();
          assert.deepEqual(sent.map((body) => [body.frame_id, body.box[2]]), [[SERVED[1], 0.5]]);
        """)

    def test_a_refused_box_stays_on_the_box_screen_and_a_lost_connection_is_retried(self):
        self.run_page(self.scan_zip(), """
          await choose();
          await draw();
          button().fire("click");
          stage = "awaiting_box";
          answers = [{lost: true}, {status: 500, detail: "The box could not be saved"}];
          await uploads[0].finish();
          assert.equal(sent.length, 1);
          await pass(1000);
          assert.equal(sent.length, 2);
          assert.match(viewNode.textContent, /The box could not be saved/);
          assert.deepEqual([button().textContent, button().disabled], ["Make 3D model", false]);
          button().fire("click");
          await idle();
          assert.deepEqual(sent[2], sent[0]);
        """)

    def test_a_dropped_connection_and_leaving_the_page_keep_the_box(self):
        self.run_page(self.scan_zip(), """
          await choose();
          await draw();
          button().fire("click");
          await uploads[0].drop();
          assert.match(byId("home-upload").textContent, /^Reconnecting/);
          await pass(1000);
          assert.match(byId("home-upload").textContent, /^Sending/);
          location.hash = "#/scan/other";              // another scan is being looked at
          stage = "awaiting_box";
          await uploads[1].finish();
          assert.deepEqual([location.hash, sent.length], ["#/scan/other", 1]);
        """)

    def test_a_photo_that_can_no_longer_be_read_here_comes_from_the_computer(self):
        self.run_page(self.scan_zip(), """
          await choose();
          file.slice = () => { throw new Error("the file is gone"); };
          find((node) => node["aria-label"] === "Next photo").fire("click");
          await idle();
          assert.equal(picture().src, `/scans/job/photos/${SERVED[1]}?max_size=1280`);
        """)

    def test_a_browser_that_cannot_shrink_a_photo_gets_the_box_screen_after_the_upload(self):
        for missing in ("delete globalThis.createImageBitmap;", "Node.prototype.toBlob = (done) => done(null);"):
            with self.subTest(missing):
                self.run_page(self.scan_zip(), missing + """
                  await choose();
                  assert.equal(picture(), undefined);
                  await uploads[0].finish();
                  assert.equal(location.hash, "#/scan/job");
                """)

    def test_leaving_the_page_is_questioned_only_while_the_scan_is_being_sent(self):
        self.run_page(self.scan_zip(), """
          const questioned = () => { let asked = false; leaving({preventDefault() { asked = true; }}); return asked; };
          assert.equal(questioned(), false);
          await choose();
          await draw();
          button().fire("click");
          assert.equal(questioned(), true);
          await uploads[0].drop();
          assert.equal(questioned(), true);
          await pass(5000);
          await uploads[1].finish();
          assert.equal(questioned(), false);
        """)

    def test_cancel_removes_the_box_screen_and_sends_nothing(self):
        self.run_page(self.scan_zip(), """
          await choose();
          await draw();
          button().fire("click");
          find((node) => node.tag === "button" && node.textContent === "Cancel").fire("click");
          await idle();
          assert.equal(picture(), undefined);
          assert.match(byId("home-upload").textContent, /Add a scan/);
          await uploads[0].finish();
          assert.deepEqual(sent, []);
        """)


if __name__ == "__main__":
    unittest.main()
