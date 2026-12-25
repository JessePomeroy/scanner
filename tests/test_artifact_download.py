"""HTTP behaviour of result downloads: resuming, conditions and changed files."""

from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.artifacts import select_byte_range  # noqa: E402
from app.jobs import JobStore  # noqa: E402

DATA = bytes(range(256)) * 10_000  # 2.56 MB: spans several stream chunks


class SelectByteRangeTests(unittest.TestCase):
    def test_single_ranges(self):
        for header, expected in {
            "bytes=0-0": (0, 1),
            "bytes=10-19": (10, 10),
            "bytes=10-": (10, 90),
            "bytes=99-": (99, 1),
            "bytes=90-5000": (90, 10),
            "bytes=-1": (99, 1),
            "bytes=-5000": (0, 100),
            "BYTES=0-9": (0, 10),
        }.items():
            with self.subTest(header=header):
                self.assertEqual(select_byte_range(header, 100), expected)

    def test_malformed_and_multiple_ranges_mean_the_whole_file(self):
        for header in ("", "bytes", "bytes=", "bytes=-", "bytes=a-b", "bytes=5-2", "bytes=--5",
                       "bytes=+1-5", "bytes=1_0-20", "bytes=\u0661-", "bytes=1.5-", "items=0-5",
                       "0-5", "bytes=0-5,10-15", "bytes=0-5,", "bytes=" + "9" * 5000 + "-"):
            with self.subTest(header=header[:30]):
                self.assertIsNone(select_byte_range(header, 100))
        self.assertIsNone(select_byte_range("bytes=0-", 0))

    def test_ranges_outside_the_file_are_rejected(self):
        for header in ("bytes=100-", "bytes=100-200", "bytes=-0"):
            with self.subTest(header=header), self.assertRaises(ValueError):
                select_byte_range(header, 100)


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "FastAPI runtime not installed")
class ArtifactDownloadTests(unittest.TestCase):
    def setUp(self):
        from app import main
        self.main = main
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for setting in ("PROCESSING_DIR", "COMPLETED_DIR", "FAILED_DIR"):
            directory = root / setting.lower()
            directory.mkdir()
            self.enterContext(patch.object(main, setting, directory))
        jobs = JobStore(root / "jobs")
        self.enterContext(patch.object(main, "jobs", jobs))
        package = main.COMPLETED_DIR / "job"
        package.mkdir()
        self.model = package / "model.glb"
        self.model.write_bytes(DATA)
        jobs.create("job")
        for stage in ("validating", "reconstructing", "exporting"):
            jobs.update("job", status="processing", stage=stage)
        jobs.update("job", status="complete", message="Done.",
                    outputs={"package_dir": str(package), "model_glb": str(self.model)})
        self.opened = []
        real_open = main.open_downloadable_artifact

        def recording_open(*args, **kwargs):
            self.opened.append(real_open(*args, **kwargs))
            return self.opened[-1]

        self.enterContext(patch.object(main, "open_downloadable_artifact", recording_open))

    def get(self, *headers, on_start=None):
        """Send one request through the real app; return status, headers and body."""
        messages = []

        async def receive():
            if not messages:
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()

        async def send(message):
            if message["type"] == "http.response.start" and on_start:
                on_start()
            messages.append(message)

        path = "/scans/job/files/model.glb"
        asyncio.run(self.main.app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http", "path": path,
            "raw_path": path.encode(), "root_path": "", "query_string": b"",
            "headers": [(name.encode(), value.encode()) for name, value in headers],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8000),
        }, receive, send))
        self.assertTrue(self.opened[-1].file.closed)
        return (messages[0]["status"],
                {name.decode(): value.decode() for name, value in messages[0]["headers"]},
                b"".join(message.get("body", b"") for message in messages[1:]))

    def test_full_download_describes_itself(self):
        status, headers, body = self.get()
        self.assertEqual((status, body), (200, DATA))
        self.assertEqual(headers["content-length"], str(len(DATA)))
        self.assertEqual(headers["accept-ranges"], "bytes")
        self.assertRegex(headers["etag"], r'^"[0-9a-f-]+"$')
        self.assertEqual(headers["content-disposition"], "attachment; filename*=UTF-8''model.glb")
        self.assertNotIn("content-range", headers)
        self.assertEqual(self.get()[1]["etag"], headers["etag"])

    def test_resume_completes_the_file(self):
        etag = self.get()[1]["etag"]
        cut = len(DATA) // 2 + 7
        status, headers, body = self.get(("range", f"bytes={cut}-"), ("if-range", etag))
        self.assertEqual((status, body), (206, DATA[cut:]))
        self.assertEqual(headers["content-range"], f"bytes {cut}-{len(DATA) - 1}/{len(DATA)}")
        self.assertEqual(headers["content-length"], str(len(DATA) - cut))
        self.assertEqual(headers["etag"], etag)

    def test_range_past_the_end_reports_the_size(self):
        status, headers, _ = self.get(("range", f"bytes={len(DATA)}-"))
        self.assertEqual((status, headers["content-range"]), (416, f"bytes */{len(DATA)}"))

    def test_unusable_ranges_send_the_whole_file(self):
        for headers in ([("range", "bytes=0-5,10-15")], [("range", "bytes=0-5"), ("range", "bytes=9-")],
                        [("range", "nonsense")]):
            with self.subTest(headers=headers):
                self.assertEqual(self.get(*headers)[::2], (200, DATA))

    def test_changed_file_is_never_resumed(self):
        etag = self.get()[1]["etag"]
        changed = bytes(reversed(DATA))

        def replace():
            staged = self.model.with_suffix(".new")
            staged.write_bytes(changed)
            os.replace(staged, self.model)

        def rewrite_keeping_mtime():
            before = self.model.stat()
            self.model.write_bytes(changed)
            os.utime(self.model, ns=(before.st_atime_ns, before.st_mtime_ns))

        for change in (rewrite_keeping_mtime, replace):
            with self.subTest(change=change.__name__):
                change()
                status, headers, body = self.get(("range", "bytes=100-"), ("if-range", etag))
                self.assertEqual((status, body), (200, changed))
                self.assertNotEqual(headers["etag"], etag)
                self.assertEqual(self.get(("range", "bytes=100-"), ("if-match", etag))[0], 412)
                etag = headers["etag"]

    def test_only_the_exact_strong_validator_allows_a_range(self):
        etag = self.get()[1]["etag"]
        for value in ("W/" + etag, etag.strip('"'), "Wed, 21 Oct 2037 07:28:00 GMT"):
            with self.subTest(value=value):
                self.assertEqual(self.get(("range", "bytes=1-"), ("if-range", value))[0], 200)
        for value in (etag, "*", f'"other", {etag}'):
            with self.subTest(value=value):
                self.assertEqual(self.get(("range", "bytes=1-"), ("if-match", value))[0], 206)

    def test_response_keeps_the_opened_file_when_the_path_is_replaced(self):
        def swap():
            self.model.unlink()
            self.model.write_bytes(b"x" * len(DATA))

        status, _, body = self.get(("range", "bytes=5-"), on_start=swap)
        self.assertEqual((status, body), (206, DATA[5:]))

    def test_growing_file_never_exceeds_the_announced_length(self):
        def grow():
            with self.model.open("ab") as file:
                file.write(b"extra")

        self.assertEqual(self.get(on_start=grow)[2], DATA)


if __name__ == "__main__":
    unittest.main()
