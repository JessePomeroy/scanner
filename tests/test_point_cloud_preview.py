from __future__ import annotations

import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app import point_cloud_preview as preview  # noqa: E402

HEADER = (
    "ply\nformat {format} 1.0\nelement vertex {count}\n"
    "property float32 x\nproperty float32 y\nproperty float32 z\n"
    "property uint8 red\nproperty uint8 green\nproperty uint8 blue\n"
    "property float32 nx\nproperty float32 ny\nproperty float32 nz\n"
    "property list {list_count} uint32 view_indices\n"
    "property list uint8 float32 view_weights\nend_header\n"
)


def openmvs_cloud(count, *, format="binary_little_endian", list_count="uint8", bad=()):
    """The layout DensifyPointCloud writes, with a varying number of views per point."""
    payload = bytearray()
    for index in range(count):
        views = 1 + index % 5
        x = float("nan") if index in bad else float(index)
        payload += struct.pack("<3f3B3f", x, -index, 0.5, index % 256, 7, 9, 0, 0, 1)
        payload += struct.pack(f"<B{views}I", views, *range(views))
        payload += struct.pack(f"<B{views}f", views, *([0.5] * views))
    return HEADER.format(format=format, count=count, list_count=list_count).encode() + payload


def read_points(path):
    header, payload = path.read_bytes().split(b"end_header\n", 1)
    assert b"list" not in header
    points = list(struct.iter_unpack("<3f3B", payload))
    assert f"element vertex {len(points)}\n".encode() in header
    return points


class PointCloudPreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cloud = self.root / "scene_dense.ply"

    def test_small_cloud_keeps_every_point_and_the_original(self):
        for count in (1, 2, 11):
            with self.subTest(count=count):
                original = openmvs_cloud(count)
                self.cloud.write_bytes(original)
                path = preview.ensure_preview(self.cloud)
                self.assertEqual(path, self.root / "scene_dense_preview.ply")
                self.assertEqual(read_points(path), [
                    (index, -index, 0.5, index, 7, 9) for index in range(count)
                ])
                self.assertEqual(self.cloud.read_bytes(), original)
                path.unlink()

    def test_large_cloud_keeps_the_points_the_app_samples(self):
        self.cloud.write_bytes(openmvs_cloud(1003))
        with patch.object(preview, "MAXIMUM_PREVIEW_POINTS", 100):
            points = read_points(preview.ensure_preview(self.cloud))
        self.assertEqual([point[0] for point in points], [n * 1002 // 99 for n in range(100)])

    def test_points_without_a_position_are_dropped(self):
        self.cloud.write_bytes(openmvs_cloud(5, bad={2}))
        self.assertEqual([p[0] for p in read_points(preview.ensure_preview(self.cloud))], [0, 1, 3, 4])

    def test_unusable_clouds_give_no_preview_and_leave_nothing_behind(self):
        good = openmvs_cloud(20)
        cases = {
            "empty": b"", "not ply": b"hello", "header only": good[:60],
            "truncated": good[:-1], "half": good[:len(good) // 2],
            "no points": openmvs_cloud(0), "all bad": openmvs_cloud(1, bad={0}),
            "ascii": openmvs_cloud(3, format="ascii"),
            "big endian": openmvs_cloud(3, format="binary_big_endian"),
            "wide list count": openmvs_cloud(3, list_count="uint32"),
            "double position": good.replace(b"float32 x", b"float64 x"),
            "unknown type": good.replace(b"float32 nx", b"half nx"),
            "huge count": good.replace(b"vertex 20", b"vertex 99999999"),
        }
        for name, payload in cases.items():
            with self.subTest(name):
                self.cloud.write_bytes(payload)
                self.assertIsNone(preview.ensure_preview(self.cloud))
                self.assertEqual(list(self.root.iterdir()), [self.cloud])
        self.cloud.unlink()
        self.assertIsNone(preview.ensure_preview(self.cloud))

    def test_failed_write_gives_no_preview_and_leaves_nothing_behind(self):
        self.cloud.write_bytes(openmvs_cloud(3))
        with patch("app.point_cloud_preview.os.replace", side_effect=OSError("disk full")):
            self.assertIsNone(preview.ensure_preview(self.cloud))
        self.assertEqual(list(self.root.iterdir()), [self.cloud])


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "FastAPI runtime not installed")
class PointCloudPreviewServingTests(unittest.TestCase):
    def setUp(self):
        from app import main
        from app.jobs import JobStore

        self.main = main
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for setting in ("PROCESSING_DIR", "COMPLETED_DIR", "FAILED_DIR"):
            (root / setting).mkdir()
            self.enterContext(patch.object(main, setting, root / setting))
        self.jobs = JobStore(root / "jobs")
        self.enterContext(patch.object(main, "jobs", self.jobs))
        self.package = root / "COMPLETED_DIR" / "scan-1"
        self.dense = self.package / "scan" / "dense"
        self.dense.mkdir(parents=True)
        self.cloud = self.dense / "scene_dense.ply"
        self.jobs.create("scan-1")
        for stage in ("validating", "reconstructing", "exporting"):
            self.jobs.update("scan-1", status="processing", stage=stage, message="")

    def finish(self, status="complete"):
        self.jobs.update("scan-1", status=status, message="", outputs={
            "package_dir": str(self.package), "openmvs_dense_point_cloud": str(self.cloud)})

    def listing(self):
        return [(a.name, a.relative_path, a.byte_count) for a in self.main.list_scan_artifacts("scan-1")]

    def download(self, relative_path):
        import asyncio
        path = f"/scans/scan-1/files/{relative_path}"
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "method": "GET", "path": path, "raw_path": path.encode(),
                 "query_string": b"", "headers": [], "scheme": "http", "server": ("test", 80)}
        messages = []

        async def receive():
            if not messages:
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()  # The client stays connected.

        async def send(message):
            messages.append(message)

        asyncio.run(self.main.app(scope, receive, send))
        self.assertEqual(messages[0]["status"], 200)
        return b"".join(message.get("body", b"") for message in messages[1:])

    def test_older_finished_scan_gets_a_preview_and_keeps_the_full_cloud(self):
        original = openmvs_cloud(50)
        self.cloud.write_bytes(original)
        self.finish()
        for _ in range(2):
            (name, path, size), = self.listing()
            self.assertEqual((name, path), ("openmvs_dense_point_cloud", "scan/dense/scene_dense_preview.ply"))
            body = self.download(path)
            self.assertEqual(len(body), size)
            self.assertNotIn(b"property list", body)
        self.assertEqual(self.download("scan/dense/scene_dense.ply"), original)

    def test_unreadable_cloud_is_listed_as_before(self):
        self.cloud.write_bytes(b"odd")
        self.finish()
        self.assertEqual(self.listing(), [("openmvs_dense_point_cloud", "scan/dense/scene_dense.ply", 3)])

    def test_unfinished_scan_is_not_written_to(self):
        self.cloud.write_bytes(openmvs_cloud(5))
        self.finish(status="failed")
        self.assertEqual(self.listing()[0][1], "scan/dense/scene_dense.ply")
        self.assertEqual(list(self.dense.iterdir()), [self.cloud])

    def test_linked_preview_is_never_served(self):
        self.cloud.write_bytes(openmvs_cloud(5))
        outside = self.package.parent / "secret.ply"
        outside.write_bytes(b"secret")
        (self.dense / "scene_dense_preview.ply").symlink_to(outside)
        self.finish()
        self.assertEqual(self.listing()[0][1], "scan/dense/scene_dense.ply")

    def test_finishing_job_makes_previews_and_survives_a_bad_cloud(self):
        self.cloud.write_bytes(openmvs_cloud(5))
        bad = self.dense / "scene_dense_unscoped.ply"
        bad.write_bytes(b"odd")
        outputs = {"openmvs_dense_point_cloud": str(self.cloud),
                   "openmvs_unscoped_dense_point_cloud": str(bad)}
        declared = dict(outputs)
        self.main.publish_delivery_outputs(self.package / "scan", outputs)
        self.assertEqual(outputs, declared)
        self.assertTrue((self.dense / "scene_dense_preview.ply").is_file())
        self.assertFalse((self.dense / "scene_dense_unscoped_preview.ply").exists())


if __name__ == "__main__":
    unittest.main()
