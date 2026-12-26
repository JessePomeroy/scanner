from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import unittest

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.colmap_text import write_text_model  # noqa: E402
from app.mask_undistorter import (  # noqa: E402
    ColmapCamera, convert_capture_mask_set, parse_colmap_cameras, parse_colmap_image_cameras,
)
from app.sparse_review import publish_sparse_review_checkpoint  # noqa: E402


HALF = math.sqrt(0.5)
PHOTOS = [(7, (HALF, 0.0, 0.0, HALF), (1 / 3, -2.5, 1e-17), 2, "frame_000002.jpg"),
          (3, (1.0, 0.0, 0.0, 0.0), (0.1, 0.2, 0.3), 1, "nested/frame_000001.jpg")]


def cameras_bin(second_model: int = 2) -> bytes:
    return (struct.pack("<Q", 2) + struct.pack("<IiQQ4d", 1, 1, 640, 480, 500.1, 500.2, 320, 240)
            + struct.pack("<IiQQ4d", 2, second_model, 4032, 3024, 2900.7, 2016, 1512, 0.01))


def images_bin(photos=PHOTOS, x: float = 10.5) -> bytes:
    return struct.pack("<Q", len(photos)) + b"".join(
        struct.pack("<I7dI", image_id, *rotation, *translation, camera_id) + name.encode() + b"\0"
        + struct.pack("<Q", 2) + struct.pack("<ddQddQ", x, 20, 5, 30, 40, 2**64 - 1)
        for image_id, rotation, translation, camera_id, name in photos)


class ColmapTextTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.scan = Path(folder.name).resolve()
        self.model = self.scan / "sparse/0"
        self.model.mkdir(parents=True)
        self.output = self.scan / "text"
        self.output.mkdir()

    def write(self, cameras: bytes, images: bytes) -> bool:
        (self.model / "cameras.bin").write_bytes(cameras)
        (self.model / "images.bin").write_bytes(images)
        return write_text_model(self.model, self.output)

    def test_text_reads_back_as_the_exact_binary_values(self) -> None:
        self.assertTrue(self.write(cameras_bin(), images_bin()))

        self.assertEqual(parse_colmap_cameras(self.output / "cameras.txt"), {
            1: ColmapCamera(1, "PINHOLE", 640, 480, (500.1, 500.2, 320.0, 240.0)),
            2: ColmapCamera(2, "SIMPLE_RADIAL", 4032, 3024, (2900.7, 2016.0, 1512.0, 0.01)),
        })
        self.assertEqual(parse_colmap_image_cameras(self.output / "images.txt"),
                         {"frame_000002.jpg": 2, "nested/frame_000001.jpg": 1})

    def test_leaves_damaged_and_unusual_models_to_colmap(self) -> None:
        good_cameras, good_images = cameras_bin(), images_bin()
        first, second = PHOTOS
        cases = {
            "camera model": (cameras_bin(second_model=4), good_images),
            "cut cameras": (good_cameras[:-1], good_images),
            "extra camera data": (good_cameras + b"\0", good_images),
            "cut photos": (good_cameras, good_images[:-1]),
            "extra photo data": (good_cameras, good_images + b"\0"),
            "empty photos": (good_cameras, b""),
            "huge photo count": (good_cameras, b"\xff" * 8 + good_images[8:]),
            "huge point count": (good_cameras, good_images[:-56] + b"\xff" * 8 + good_images[-48:]),
            "point not finite": (good_cameras, images_bin(x=math.nan)),
            "unknown camera": (good_cameras, images_bin([first, (*second[:3], 9, second[4])])),
            "repeated photo id": (good_cameras, images_bin([first, (first[0], *second[1:])])),
            "name with a space": (good_cameras, images_bin([first, (*second[:4], "a b.jpg")])),
            "name not text": (good_cameras, good_images.replace(b"nested", b"\xff\xfested")),
        }
        for name, (cameras, images) in cases.items():
            with self.subTest(name):
                self.assertFalse(self.write(cameras, images))
                self.assertEqual(list(self.output.iterdir()), [])
        (self.model / "cameras.bin").unlink()
        self.assertFalse(write_text_model(self.model, self.output))

    def test_review_uses_colmap_only_when_the_model_is_unusual(self) -> None:
        (self.scan / "sparse/sparse_points.ply").write_bytes(b"ply")
        exported: list[Path] = []

        def export(source: Path, output: Path) -> None:
            exported.append(source)
            (output / "images.txt").write_text("1 1 0 0 0 0 0 0 1 from-colmap.jpg\n\n")

        def names() -> list[str]:
            outputs = publish_sparse_review_checkpoint(
                self.scan, run_dense=True, run_openmvs=True, scope_mode="auto_roi", use_masks=True,
                model_exporter=export)
            cameras = json.loads(outputs["sparse_camera_preview"].read_text())["cameras"]
            return [camera["image_name"] for camera in cameras]

        self.write(cameras_bin(), images_bin())
        self.assertEqual(names(), ["nested/frame_000001.jpg", "frame_000002.jpg"])
        self.assertEqual(exported, [])

        (self.model / "images.bin").write_bytes(images_bin()[:-1])
        self.assertEqual(names(), ["from-colmap.jpg"])
        self.assertEqual(exported, [self.model])

    def test_masks_are_straightened_without_running_colmap(self) -> None:
        (self.scan / "dense/sparse").mkdir(parents=True)
        (self.scan / "dense/images").mkdir()
        (self.scan / "masks/capture").mkdir(parents=True)
        for folder, camera in ((self.model, struct.pack("<IiQQ4d", 1, 2, 5, 5, 2, 2, 2, 0)),
                               (self.scan / "dense/sparse", struct.pack("<IiQQ4d", 1, 1, 3, 3, 2, 2, 1, 1))):
            (folder / "cameras.bin").write_bytes(struct.pack("<Q", 1) + camera)
            (folder / "images.bin").write_bytes(images_bin([(1, (1, 0, 0, 0), (0, 0, 0), 1, "frame.jpg")]))
        Image.new("L", (5, 5), 255).save(self.scan / "masks/capture/frame.jpg.png")
        Image.new("RGB", (3, 3)).save(self.scan / "dense/images/frame.jpg")

        def export(source: Path, output: Path) -> None:
            self.fail("COLMAP is not needed for a healthy model")

        result = convert_capture_mask_set(self.scan, model_exporter=export)
        with Image.open(self.scan / "dense/masks/frame.mask.png") as mask:
            self.assertEqual((mask.size, mask.getextrema()), ((3, 3), (255, 255)))
        self.assertEqual(result.mask_count, 1)


if __name__ == "__main__":
    unittest.main()
