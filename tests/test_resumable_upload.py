from __future__ import annotations

import asyncio
import errno
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.jobs import JobStore

OBJECT = "run_reconstruction=true&object_preset=preview"


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "FastAPI runtime not installed")
class ResumableUploadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app import main, resumable_upload
        self.main, self.module = main, resumable_upload
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for setting in ("INCOMING_DIR", "PROCESSING_DIR", "COMPLETED_DIR", "FAILED_DIR"):
            directory = self.root / setting.lower()
            directory.mkdir()
            self.enterContext(patch.object(main, setting, directory))
        self.jobs = JobStore(self.root / "jobs")
        self.enterContext(patch.object(main, "jobs", self.jobs))
        self.partials = main.INCOMING_DIR / "resumable"
        self.uploads = resumable_upload.ResumableUploads(self.partials)
        self.enterContext(patch.object(main, "uploads", self.uploads))
        self.started = []
        self.enterContext(patch.object(
            main, "process_scan", side_effect=lambda *args, **options: self.started.append((args, options))))

    async def request(self, method, path, *, body=b"", chunks=None, headers=None):
        import httpx
        transport = httpx.ASGITransport(app=self.main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, content=chunks or body, headers=headers)

    async def begin(self, size, query=OBJECT):
        response = await self.request("POST", f"/uploads?size={size}&{query}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["upload_id"]

    def files(self):
        return sorted(path.name for path in self.partials.iterdir()) if self.partials.exists() else []

    async def refused(self, status, coroutine):
        with self.assertRaises(self.module.ResumableUploadError) as caught:
            await coroutine
        self.assertEqual(caught.exception.status_code, status, caught.exception)

    async def test_upload_in_two_parts_becomes_the_same_job_a_direct_upload_makes(self):
        query = OBJECT + "&export_style=retro&retro_triangles=1000"
        payload = os.urandom(3_000_000)
        upload_id = await self.begin(len(payload), query)
        first = await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=payload[:1_234_567])
        self.assertEqual(first.json(), {"offset": 1_234_567})
        self.assertEqual(self.jobs.list(), [])
        resumed = await self.request("POST", f"/uploads/{upload_id}/resume")
        self.assertEqual(resumed.json(), {"offset": 1_234_567})
        await self.request("PATCH", f"/uploads/{upload_id}?offset=1234567", body=payload[1_234_567:])
        finished = await self.request("POST", f"/uploads/{upload_id}/finish")
        self.assertEqual((finished.json()["scan_id"], finished.json()["stage"]), (upload_id, "queued"))
        stored = self.main.INCOMING_DIR / f"{upload_id}.zip"
        self.assertEqual(stored.read_bytes(), payload)
        self.assertEqual(self.files(), [])

        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.main.app),
                                     base_url="http://test") as client:
            direct = await client.post(f"/scans?{query}", files={"file": ("scan.zip", payload)})
        self.assertEqual(set(direct.json()), set(finished.json()))
        (resumable_args, resumable_options), (direct_args, direct_options) = self.started
        self.assertEqual(resumable_args[2:], direct_args[2:])
        self.assertEqual(resumable_options, direct_options)

        # The answer was lost: asking again gives the same job and starts nothing.
        again = await self.request("POST", f"/uploads/{upload_id}/finish")
        self.assertEqual(again.json()["scan_id"], upload_id)
        self.assertEqual(len(self.started), 2)
        self.assertEqual((await self.request("DELETE", f"/uploads/{upload_id}")).status_code, 409)

    async def test_wrong_offset_early_finish_and_unsafe_ids_are_refused(self):
        upload_id = await self.begin(10)
        await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"12345")
        for offset in (0, 4, 6):
            response = await self.request("PATCH", f"/uploads/{upload_id}?offset={offset}", body=b"x")
            self.assertEqual((response.status_code, response.json()["detail"]),
                             (409, "This upload continues from byte 5."))
            self.assertEqual(response.headers["connection"], "close")
        self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/finish")).status_code, 409)
        self.assertEqual((self.partials / f"{upload_id}.part").read_bytes(), b"12345")
        for name in ("..%2F..%2Fjobs%2Fx", "..", "x.part", "*"):
            for method, suffix in (("PATCH", "?offset=0"), ("POST", "/resume"), ("POST", "/finish"), ("DELETE", "")):
                response = await self.request(method, f"/uploads/{name}{suffix}")
                self.assertIn(response.status_code, (404, 405, 422), (name, method))
        self.assertEqual((await self.request("POST", f"/uploads/{uuid.uuid4()}/resume")).status_code, 404)
        self.assertEqual(self.jobs.list(), [])

    async def test_declared_size_and_options_are_checked_before_any_bytes(self):
        for query, status in ((f"size={self.module.MAX_UPLOAD_BYTES + 1}", 413), ("size=0", 422), ("", 422),
                              ("size=5&object_preset=preview", 400), ("size=5&retro_triangles=501", 400)):
            self.assertEqual((await self.request("POST", f"/uploads?{query}")).status_code, status, query)
        with patch.object(self.module.shutil, "disk_usage", return_value=SimpleNamespace(free=2 * 1024**3)):
            self.assertEqual((await self.request("POST", f"/uploads?size={1024**3 + 1}")).status_code, 507)
        self.assertEqual(self.files(), [])

    async def test_more_bytes_than_declared_never_reach_the_disk(self):
        upload_id = await self.begin(10)
        response = await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"x" * 11)
        self.assertEqual(response.status_code, 413)

        async def undeclared():
            yield b"x" * 8
            yield b"x" * 8
        response = await self.request("PATCH", f"/uploads/{upload_id}?offset=0", chunks=undeclared())
        self.assertEqual(response.status_code, 413)
        self.assertLessEqual((self.partials / f"{upload_id}.part").stat().st_size, 10)

    async def test_bytes_before_a_disconnect_or_silence_are_kept(self):
        from starlette.requests import ClientDisconnect

        async def dropped():
            yield b"abc"
            raise ClientDisconnect()

        async def silent():
            yield b"def"
            await asyncio.Event().wait()

        upload_id = self.uploads.begin(10, {})
        self.assertEqual(await self.uploads.append(upload_id, 0, dropped()), 3)
        with patch.object(self.module, "IDLE_SECONDS", 0.05):
            self.assertEqual(await self.uploads.append(upload_id, 3, silent()), 6)
        self.assertEqual((self.partials / f"{upload_id}.part").read_bytes(), b"abcdef")

    async def test_second_writer_is_refused_until_resume_replaces_the_stalled_one(self):
        reading = asyncio.Event()

        async def stalled():
            yield b"abc"
            reading.set()
            await asyncio.Event().wait()

        async def rest():
            yield b"defg"

        upload_id = self.uploads.begin(7, {})
        first = asyncio.create_task(self.uploads.append(upload_id, 0, stalled()))
        await reading.wait()
        await self.refused(409, self.uploads.append(upload_id, 0, rest()))
        self.assertEqual(await self.uploads.resume(upload_id), 3)
        self.assertEqual(await self.uploads.append(upload_id, 3, rest()), 7)
        await self.refused(409, first)
        self.assertEqual(self.uploads.completed(upload_id).path.read_bytes(), b"abcdefg")

    async def test_full_disk_is_reported_and_the_upload_can_continue(self):
        upload_id = await self.begin(6)
        with patch.object(self.module, "_write_chunk", side_effect=OSError(errno.ENOSPC, "full")):
            response = await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"abcdef")
        self.assertEqual((response.status_code, response.json()["detail"]),
                         (507, "The computer ran out of disk space."))
        with patch.object(self.module.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/resume")).status_code, 507)
        self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/resume")).json(), {"offset": 0})
        response = await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"abcdef")
        self.assertEqual(response.json(), {"offset": 6})

    async def test_nothing_is_written_after_a_failed_write(self):
        real, calls = self.module._write_chunk, []

        def second_fails(file, chunk):
            calls.append(len(chunk))
            if len(calls) == 2:
                raise OSError(errno.ENOSPC, "full")
            real(file, chunk)

        async def chunks():
            for value in range(9):
                yield bytes([value]) * 4
                await asyncio.sleep(0.01)

        upload_id = self.uploads.begin(36, {})
        with patch.object(self.module, "_write_chunk", side_effect=second_fails), \
                patch.object(self.module, "WRITE_BYTES", 4):
            await self.refused(507, self.uploads.append(upload_id, 0, chunks()))
        self.assertEqual(len(calls), 2)
        self.assertEqual((self.partials / f"{upload_id}.part").read_bytes(), bytes(4))

    async def test_failure_to_store_the_finished_zip_is_a_failed_job_with_no_leftovers(self):
        upload_id = await self.begin(3)
        await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"abc")
        with patch("app.storage._publish_without_clobber", side_effect=OSError("device error")):
            self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/finish")).status_code, 500)
        self.assertEqual(self.jobs.read(upload_id).status, "failed")
        self.main.recover_uploads()
        self.assertEqual(self.files(), [])
        self.assertEqual(list(self.main.INCOMING_DIR.glob("*.zip")), [])

    def later(self, seconds):
        """Let time pass for the upload store without waiting for it."""
        return patch.object(self.module, "monotonic", side_effect=lambda: monotonic() + seconds)

    def open_ids(self):
        return {name.split(".")[0] for name in self.files()}

    async def receiving(self, size, first=b"x"):
        """Start an upload that has sent ``first`` and whose connection stays open."""
        more = asyncio.Event()
        started = asyncio.Event()

        async def stream():
            yield first
            started.set()
            await more.wait()
            yield b"y" * (size - len(first))

        upload_id = self.uploads.begin(size, {})
        sending = asyncio.create_task(self.uploads.append(upload_id, 0, stream()))
        await started.wait()
        return upload_id, sending, more

    async def test_cancel_and_expiry_remove_partial_files(self):
        cancelled, abandoned = [await self.begin(5) for _ in range(2)]
        self.assertEqual((await self.request("DELETE", f"/uploads/{cancelled}")).status_code, 200)
        self.assertEqual(self.open_ids(), {abandoned})
        with self.later(self.module.EXPIRY_SECONDS - 60):
            recent = await self.begin(5)
        with self.later(self.module.EXPIRY_SECONDS + 60):
            self.assertEqual(self.uploads.remove_abandoned(), [recent])
        self.assertEqual(self.open_ids(), {recent})

    async def test_abandoned_uploads_are_removed_while_the_server_keeps_running(self):
        abandoned = await self.begin(5)
        receiving, sending, more = await self.receiving(5)
        with patch.object(self.module, "CLEANUP_SECONDS", 0.01), self.later(self.module.EXPIRY_SECONDS + 60):
            async with self.main.lifespan(self.main.app):
                async with asyncio.timeout(5):
                    while abandoned in self.open_ids():
                        await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
        self.assertEqual(self.open_ids(), {receiving})
        more.set()
        self.assertEqual(await sending, 5)
        self.assertEqual(self.uploads.completed(receiving).path.read_bytes(), b"xyyyy")

    async def test_clock_corrections_do_not_remove_or_keep_uploads_wrongly(self):
        upload_id = await self.begin(5)
        week = 7 * self.module.EXPIRY_SECONDS
        for jump in (week, -week):
            with patch.object(self.module, "time", side_effect=lambda: time() + jump):
                self.assertEqual(self.uploads.remove_abandoned(), [upload_id])
        # A file from an earlier run, written while the clock was a week ahead.
        os.utime(self.partials / f"{upload_id}.part", (time() + week, time() + week))
        restarted = self.module.ResumableUploads(self.partials)
        self.assertEqual(restarted.remove_abandoned(), [upload_id])
        with self.later(self.module.EXPIRY_SECONDS + 60):
            self.assertEqual(restarted.remove_abandoned(), [])

    async def test_open_uploads_are_capped_and_only_silent_ones_make_way(self):
        receiving, sending, more = await self.receiving(5)
        with patch.object(self.module, "MAX_OPEN_UPLOADS", 3):
            partial, empty = await self.begin(5), await self.begin(5)
            await self.request("PATCH", f"/uploads/{partial}?offset=0", body=b"ab")
            refused = await self.request("POST", f"/uploads?size=5&{OBJECT}")
            self.assertEqual((refused.status_code, refused.json()["detail"]),
                             (429, "Too many scans are being sent at once. Try again when one has finished."))
            self.assertEqual(self.open_ids(), {receiving, partial, empty})
            with self.later(self.module.REPLACEABLE_EMPTY_SECONDS + 5):
                second = await self.begin(5)
                self.assertEqual(self.open_ids(), {receiving, partial, second})
                self.assertEqual((await self.request("POST", f"/uploads?size=5&{OBJECT}")).status_code, 429)
            with self.later(self.module.REPLACEABLE_SECONDS + 5):
                third = await self.begin(5)
                self.assertEqual(self.open_ids(), {receiving, second, third})
            with self.later(3 * self.module.EXPIRY_SECONDS):
                await self.begin(5)
                self.assertIn(receiving, self.open_ids())
        self.assertEqual((await self.request("POST", f"/uploads/{partial}/resume")).status_code, 404)
        more.set()
        self.assertEqual(await sending, 5)

    async def test_space_promised_to_other_uploads_is_not_given_away_twice(self):
        gib = 1024**3
        first = await self.begin(3 * gib)
        await self.request("PATCH", f"/uploads/{first}?offset=0", body=b"abc")
        with patch.object(self.module.shutil, "disk_usage", return_value=SimpleNamespace(free=6 * gib)):
            self.assertEqual((await self.request("POST", f"/uploads?size={3 * gib}&{OBJECT}")).status_code, 507)
            await self.begin(gib)
            with self.later(self.module.REPLACEABLE_SECONDS + 5):
                # Even without the silent upload this could not fit, so nothing is removed.
                self.assertEqual((await self.request("POST", f"/uploads?size={9 * gib}&{OBJECT}")).status_code, 507)
                self.assertIn(first, self.open_ids())
                await self.begin(5 * gib)
                self.assertNotIn(first, self.open_ids())

    async def test_a_repeated_piece_and_a_wrong_total_never_become_a_scan(self):
        upload_id = await self.begin(10)
        for _ in range(2):  # The answer to the first was lost, so the client repeats it.
            answer = await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"01234")
        self.assertEqual(answer.status_code, 409)
        self.assertEqual((await self.request("PATCH", f"/uploads/{upload_id}?offset=7", body=b"789")).status_code, 409)
        # The client has nothing left to send but declared more.
        self.assertEqual((await self.request("PATCH", f"/uploads/{upload_id}?offset=5")).json(), {"offset": 5})
        self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/finish")).status_code, 409)
        self.assertEqual((await self.request("PATCH", f"/uploads/{upload_id}?offset=5", body=b"567890")).status_code, 413)
        self.assertEqual((await self.request("PATCH", f"/uploads/{upload_id}?offset=5", body=b"56789")).json(), {"offset": 10})
        self.assertEqual((await self.request("PATCH", f"/uploads/{upload_id}?offset=10", body=b"0")).status_code, 413)
        self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/finish")).status_code, 200)
        self.assertEqual((self.main.INCOMING_DIR / f"{upload_id}.zip").read_bytes(), b"0123456789")

    async def test_cancel_while_receiving_stops_the_connection_and_leaves_nothing(self):
        upload_id, sending, _ = await self.receiving(5)
        self.assertEqual((await self.request("DELETE", f"/uploads/{upload_id}")).status_code, 200)
        await self.refused(409, sending)
        self.assertEqual(self.files(), [])
        self.assertEqual((await self.request("POST", f"/uploads/{upload_id}/finish")).status_code, 404)
        self.assertEqual(self.uploads._last_active, {})

    async def test_two_pages_sending_the_same_scan_do_not_mix(self):
        payload = os.urandom(300_000)

        async def pieces():
            for start in range(0, len(payload), 20_000):
                yield payload[start:start + 20_000]
                await asyncio.sleep(0)

        async def page():
            upload_id = await self.begin(len(payload))
            await self.request("PATCH", f"/uploads/{upload_id}?offset=0", chunks=pieces())
            return (await self.request("POST", f"/uploads/{upload_id}/finish")).json()["scan_id"]

        with patch.object(self.module, "WRITE_BYTES", 30_000):
            scans = await asyncio.gather(page(), page())
        self.assertNotEqual(*scans)
        for scan_id in scans:
            self.assertEqual((self.main.INCOMING_DIR / f"{scan_id}.zip").read_bytes(), payload)

    async def test_two_finishes_at_once_start_one_job(self):
        upload_id = await self.begin(3)
        await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"abc")
        answers = await asyncio.gather(*(self.request("POST", f"/uploads/{upload_id}/finish") for _ in range(3)))
        self.assertEqual({(answer.status_code, answer.json()["scan_id"]) for answer in answers}, {(200, upload_id)})
        self.assertEqual(len(self.started), 1)

    async def test_the_phone_apps_single_request_does_not_depend_on_resumable_uploads(self):
        """The request the installed iPhone app sends, byte for byte (ScanUploadClient.swift)."""
        payload = os.urandom(2_500_000)
        boundary = f"ScannerBoundary-{str(uuid.uuid4()).upper()}"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"scan_1.zip\"\r\n"
                "Content-Type: application/zip\r\n\r\n").encode() + payload + f"\r\n--{boundary}--\r\n".encode()
        headers = {"Accept": "application/json", "Content-Type": f"multipart/form-data; boundary={boundary}"}
        # Any use of the resumable store would raise, and its limits must not apply.
        with patch.object(self.main, "uploads", object()), \
                patch.object(self.module.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            response = await self.request(
                "POST", "/scans?run_reconstruction=true&run_dense=true&run_openmvs=true&scope_mode=auto_roi"
                "&mask_profile=scene_geometry&review_scope=true", body=body, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        record = response.json()
        self.assertEqual(set(record), {
            "scan_id", "status", "stage", "message", "image_count", "frame_count", "outputs",
            "created_at", "updated_at", "started_at", "finished_at"})
        self.assertEqual((record["status"], record["stage"]), ("processing", "queued"))
        self.assertEqual((self.main.INCOMING_DIR / f"{record['scan_id']}.zip").read_bytes(), payload)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.started[0][0][2:], (True, True, "auto_roi", False, True, "scene_geometry", None))

    async def test_startup_keeps_resumable_uploads_and_removes_every_orphan(self):
        kept, interrupted, done = [await self.begin(3) for _ in range(3)]
        for upload_id in (kept, interrupted, done):
            await self.request("PATCH", f"/uploads/{upload_id}?offset=0", body=b"abc")
        # Killed between creating the job and moving the ZIP.
        self.jobs.create(interrupted)
        os.link(self.partials / f"{interrupted}.part", self.main.INCOMING_DIR / f"{interrupted}.zip")
        self.jobs.create(done)
        self.jobs.update(done, status="processing", stage="queued")
        (self.partials / f"{uuid.uuid4()}.part").write_bytes(b"no declaration")
        (self.partials / f"{uuid.uuid4()}.json").write_text("{")
        async with self.main.lifespan(self.main.app):
            pass
        self.assertEqual({name.split(".")[0] for name in self.files()}, {kept, interrupted})
        for upload_id in (kept, interrupted):
            finished = await self.request("POST", f"/uploads/{upload_id}/finish")
            self.assertEqual(finished.json()["stage"], "queued")
            self.assertEqual((self.main.INCOMING_DIR / f"{upload_id}.zip").read_bytes(), b"abc")
        self.assertEqual(self.files(), [])


@unittest.skipUnless(importlib.util.find_spec("uvicorn"), "Uvicorn is not installed")
class RealServerTests(unittest.TestCase):
    """A server process that is killed outright, reached over a real connection."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.server = None
        self.addCleanup(self.kill)

    def start(self):
        environment = {**os.environ, "SCANNER_SCANS_DIR": str(self.root / "scans"), "PYTHONDONTWRITEBYTECODE": "1"}
        environment.pop("SCANNER_LIBRARY_DIR", None)
        self.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(self.port), "--log-level", "warning"],
            cwd=ROOT / "backend", env=environment)
        deadline = monotonic() + 60
        while True:
            try:
                return self.ask("GET", "/health")
            except urllib.error.URLError:
                if monotonic() > deadline or self.server.poll() is not None:
                    raise
                sleep(0.05)

    def kill(self):
        if self.server is not None:
            self.server.send_signal(signal.SIGKILL)
            self.server.wait()
            self.server = None

    def ask(self, method, path, body=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, data=body)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def test_killed_in_the_middle_of_a_piece_the_upload_continues_after_a_restart(self):
        payload = os.urandom(12_000_000)
        self.start()
        upload_id = self.ask("POST", f"/uploads?size={len(payload)}")["upload_id"]
        part = self.root / f"scans/incoming/resumable/{upload_id}.part"
        with socket.create_connection(("127.0.0.1", self.port)) as connection:
            connection.sendall(f"PATCH /uploads/{upload_id}?offset=0 HTTP/1.1\r\nHost: test\r\n"
                               f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload[:7_300_001])
            deadline = monotonic() + 30
            while part.stat().st_size < 3_000_000 and monotonic() < deadline:
                sleep(0.01)
            self.kill()
        stored = part.stat().st_size
        self.assertTrue(3_000_000 <= stored <= 7_300_001, stored)
        self.assertEqual(part.read_bytes(), payload[:stored])
        self.start()
        self.assertEqual(self.ask("POST", f"/uploads/{upload_id}/resume"), {"offset": stored})
        self.assertEqual(self.ask("PATCH", f"/uploads/{upload_id}?offset={stored}", payload[stored:]),
                         {"offset": len(payload)})
        self.assertEqual(self.ask("POST", f"/uploads/{upload_id}/finish")["scan_id"], upload_id)
        self.assertEqual((self.root / f"scans/incoming/{upload_id}.zip").read_bytes(), payload)
        self.assertEqual(list(part.parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
