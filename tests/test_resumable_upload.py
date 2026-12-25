from __future__ import annotations

import asyncio
import errno
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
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

    async def test_cancel_and_expiry_remove_partial_files(self):
        cancelled, abandoned, recent = [await self.begin(5) for _ in range(3)]
        self.assertEqual((await self.request("DELETE", f"/uploads/{cancelled}")).status_code, 200)
        old = self.partials / f"{abandoned}.part"
        os.utime(old, (0, 0))
        newest = await self.begin(5)
        self.assertEqual({name.split(".")[0] for name in self.files()}, {recent, newest})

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


if __name__ == "__main__":
    unittest.main()
