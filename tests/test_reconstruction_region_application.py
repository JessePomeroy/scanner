from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import reconstruction_region_application as application  # noqa: E402
from app.reconstruction_region import ReconstructionRegion  # noqa: E402
from app.reconstruction_region_application import (  # noqa: E402
    ReconstructionRegionApplicationError,
    point_is_in_region,
    verify_point_cloud_in_region,
    write_openmvs_roi_file,
)


def setUpModule():
    from heavy_work_fixture import isolated_heavy_work
    unittest.enterModuleContext(isolated_heavy_work())


class ReconstructionRegionApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.region = ReconstructionRegion(
            center=(1.0, 2.0, 3.0),
            extents=(4.0, 2.0, 2.0),
            orientation_xyzw=(0.0, 0.0, 2 ** -0.5, 2 ** -0.5),
            source="user_sparse_preview",
            revision=1,
        )

    def test_writes_openmvs_world_to_local_obb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_openmvs_roi_file(root, self.region)
            rows = [[float(value) for value in line.split()] for line in path.read_text().splitlines()]

        self.assertEqual(len(rows), 5)
        for actual, expected in zip(rows[0], [0.0, 1.0, 0.0]):
            self.assertAlmostEqual(actual, expected)
        for actual, expected in zip(rows[1], [-1.0, 0.0, 0.0]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(rows[3], [1.0, 2.0, 3.0])
        self.assertEqual(rows[4], [2.0, 1.0, 1.0])

    def test_oriented_point_classification(self) -> None:
        self.assertTrue(point_is_in_region((1.0, 3.9, 3.0), self.region))
        self.assertFalse(point_is_in_region((3.1, 2.0, 3.0), self.region))

    def test_verifies_ascii_ply_with_face_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mesh.ply"
            path.write_text(
                "ply\nformat ascii 1.0\nelement vertex 3\n"
                "property float x\nproperty float y\nproperty float z\n"
                "element face 1\nproperty list uchar int vertex_indices\nend_header\n"
                "1 2 3\n1 3 3\n0 2 3\n3 0 1 2\n"
            )
            result = verify_point_cloud_in_region(path, self.region)

        self.assertEqual(result.point_count, 3)
        self.assertEqual(result.outside_point_count, 0)

    def test_verifies_binary_little_endian_ply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cloud.ply"
            path.write_bytes(
                b"ply\nformat binary_little_endian 1.0\nelement vertex 2\n"
                b"property float x\nproperty float y\nproperty float z\nend_header\n"
                + struct.pack("<ffffff", 1, 2, 3, 1, 3, 3)
            )
            result = verify_point_cloud_in_region(path, self.region)

        self.assertEqual(result.point_count, 2)

    def _cloud(self, points, *, endian: str = "<", views=(3, 1, 4, 1, 5)) -> bytes:
        """An OpenMVS-style cloud: every vertex carries two lists of its own length."""
        order = "little" if endian == "<" else "big"
        header = (
            f"ply\nformat binary_{order}_endian 1.0\nelement vertex {len(points)}\n"
            "property float x\nproperty float y\nproperty float z\nproperty uchar red\n"
            "property list uint8 uint32 view_indices\nproperty list uint8 float32 view_weights\n"
            "end_header\n"
        ).encode()
        for index, point in enumerate(points):
            count = views[index % len(views)]
            header += struct.pack(
                f"{endian}fffBB{count}IB{count}f", *point, 9, count, *range(count), count, *[0.5] * count
            )
        return header

    def _one_at_a_time(self, path: Path):
        with patch.object(application, "_count_binary_vertices", return_value=None):
            return self._verdict(path)

    def _verdict(self, path: Path):
        try:
            return verify_point_cloud_in_region(path, self.region)
        except ReconstructionRegionApplicationError as error:
            return str(error)

    def test_checks_binary_vertices_with_their_own_lists_in_blocks(self) -> None:
        inside = [(1 + step / 100, 2 + step / 60, 3 - step / 50) for step in range(23)]
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(application, "_BLOCK_VERTICES", 5), \
                patch.object(application, "_iter_ply_vertices", side_effect=AssertionError):
            path = Path(tmp) / "cloud.ply"
            for endian in "<>":
                with self.subTest(endian=endian):
                    path.write_bytes(self._cloud(inside, endian=endian))
                    self.assertEqual(self._verdict(path).point_count, 23)
                    path.write_bytes(self._cloud([*inside, (9, 9, 9), *inside, (1, 9, 3)], endian=endian))
                    self.assertIn("2 of 48 vertices are outside", self._verdict(path))

    def test_border_vertices_get_the_exact_verdict(self) -> None:
        edge = 1 + self.region.extents[1] / 2 + 1e-5
        values = [edge]
        for direction in (-math.inf, math.inf):
            value = edge
            for _ in range(6):
                value = math.nextafter(value, direction)
                values.append(value)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cloud.ply"
            path.write_bytes(
                f"ply\nformat binary_little_endian 1.0\nelement vertex {len(values)}\n"
                "property double x\nproperty double y\nproperty double z\nend_header\n".encode()
                + b"".join(struct.pack("<ddd", value, 2, 3) for value in values)
            )
            outcome = self._verdict(path)
            self.assertIn("vertices are outside", outcome)
            self.assertEqual(outcome, self._one_at_a_time(path))

    def test_damaged_binary_files_keep_their_exact_errors(self) -> None:
        inside = [(1, 2, 3)] * 6
        sound = self._cloud(inside)
        start = sound.index(b"end_header\n") + len(b"end_header\n")
        cases = {
            "cut in a list": (sound[:-3], "Truncated PLY payload"),
            "cut in a position": (sound[:start + 5], "Truncated PLY payload"),
            "no vertices left": (sound[:start], "Truncated PLY payload"),
            "not a number": (self._cloud([*inside, (math.nan, 2, 3)]), "Non-finite PLY vertex"),
            "infinite, then cut": (self._cloud([(1, math.inf, 3), *inside])[:-3], "Non-finite PLY vertex"),
            "no height": (sound.replace(b"float z", b"float w"), "coordinates are missing"),
            "negative list": (
                b"ply\nformat binary_little_endian 1.0\nelement vertex 1\nproperty float x\n"
                b"property float y\nproperty float z\nproperty list char uchar l\nend_header\n"
                + struct.pack("<fffb", 1, 2, 3, -1), "Invalid PLY list size",
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cloud.ply"
            for name, (content, message) in cases.items():
                with self.subTest(name):
                    path.write_bytes(content)
                    outcome = self._verdict(path)
                    self.assertIn(message, outcome)
                    self.assertEqual(outcome, self._one_at_a_time(path))

    def test_a_mesh_cut_in_its_faces_is_refused(self) -> None:
        mesh = (
            b"ply\nformat binary_little_endian 1.0\nelement vertex 3\n"
            b"property float x\nproperty float y\nproperty float z\n"
            b"element face 4\nproperty list uchar int vertex_indices\nend_header\n"
            + struct.pack("<fff", 1, 2, 3) * 3
        )
        triangle, quad = struct.pack("<Biii", 3, 0, 1, 2), struct.pack("<Biiii", 4, 0, 1, 2, 0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mesh.ply"
            for faces in (triangle * 4, triangle + quad + triangle * 2):
                path.write_bytes(mesh + faces)
                self.assertEqual(self._verdict(path).point_count, 3)
                path.write_bytes(mesh + faces[:-1])
                self.assertIn("Truncated PLY payload", self._verdict(path))

    def test_rejects_any_vertex_outside_region(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cloud.ply"
            path.write_text(
                "ply\nformat ascii 1.0\nelement vertex 2\n"
                "property float x\nproperty float y\nproperty float z\nend_header\n"
                "1 2 3\n99 99 99\n"
            )
            with self.assertRaisesRegex(ReconstructionRegionApplicationError, "1 of 2"):
                verify_point_cloud_in_region(path, self.region)


if __name__ == "__main__":
    unittest.main()
