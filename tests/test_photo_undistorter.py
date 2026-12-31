from __future__ import annotations

import errno
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image, JpegImagePlugin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.mask_undistorter import ColmapCamera, MaskUndistortionError
from app.object_pipeline import reconstruct_object
from app.photo_undistorter import (
    CANNOT_SAVE, PhotoSaveError, missing_photos, read_model, straighten, undistort_photos, write_photo_lists,
)
from app.scan_package import validate_and_report_scan
from heavy_work_fixture import isolated_heavy_work
from test_sam2_generator import single_box_scan


def write_model(path: Path, cameras, images) -> None:
    path.mkdir(parents=True)
    (path / "cameras.bin").write_bytes(struct.pack("<Q", len(cameras)) + b"".join(
        struct.pack(f"<iiQQ{len(params)}d", camera_id, model, width, height, *params)
        for camera_id, model, width, height, params in cameras))
    (path / "images.bin").write_bytes(struct.pack("<Q", len(images)) + b"".join(
        struct.pack("<I7dI", index, 1, 0, 0, 0, 0, 0, 0, camera_id) + name.encode() + b"\0"
        + struct.pack("<Q", 2) + bytes(48) for index, (name, camera_id) in enumerate(images)))


# A photo camera and the straightened camera COLMAP might give it, at half the size and
# zoomed in just enough to keep the photo's own edges out of view.
SOURCE = (1, 2, 120, 160, (130, 60, 80, 0.02))
TARGET = (1, 1, 60, 80, (68, 68, 30, 40))


def noise(size: tuple[int, int], mode: str = "RGB") -> Image.Image:
    values = np.random.default_rng(7).integers(0, 255, (size[1] // 8, size[0] // 8, 3), dtype=np.uint8)
    return Image.fromarray(values).resize(size, Image.Resampling.BICUBIC).convert(mode)


class PhotoUndistorterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.photos = self.root / "images"
        self.photos.mkdir()
        (self.root / "dense/stereo").mkdir(parents=True)

    def output(self, name="a.jpg"):
        return self.root / "dense/images" / name

    def undistort(self, source=SOURCE, target=TARGET, names=("a.jpg",), workers=2):
        self.write_models([source], [target], [(name, 1) for name in names])
        return undistort_photos(self.photos, self.root / "sparse", self.root / "dense", workers)

    def write_models(self, sources, targets, images):
        for folder in (self.root / "sparse", self.root / "dense/sparse"):
            shutil.rmtree(folder, ignore_errors=True)
        write_model(self.root / "sparse", sources, images)
        write_model(self.root / "dense/sparse", targets, images)

    def test_shrinks_without_changing_brightness(self):
        Image.new("RGB", (120, 160), (101, 150, 51)).save(self.photos / "a.jpg", quality=100)
        Image.new("L", (120, 160), 77).save(self.photos / "b.jpg", quality=100)
        self.assertEqual(self.undistort(names=("b.jpg", "a.jpg")), {})
        for name, color in (("a.jpg", (101, 150, 51)), ("b.jpg", (77, 77, 77))):
            with Image.open(self.output(name)) as image:
                self.assertEqual((image.size, image.mode), ((60, 80), "RGB"))
                self.assertLessEqual(np.abs(np.asarray(image).astype(int) - color).max(), 1)

    def test_follows_the_lens_model_to_the_edges(self):
        # A linear ramp shows, in its values, which photo column each output pixel came from.
        ramp = np.repeat(np.arange(200, dtype=np.uint8)[None], 200, axis=0)
        Image.fromarray(ramp).save(self.photos / "a.jpg", quality=100)
        self.undistort((1, 2, 200, 200, (200, 100, 100, -0.2)), (1, 1, 200, 200, (200, 200, 100, 100)))
        with Image.open(self.output()) as image:
            row = np.asarray(image.convert("L")).astype(float)[100]
        u = (np.arange(200) + 0.5 - 100) / 200
        np.testing.assert_allclose(row, 200 * u * (1 - 0.2 * u * u) + 100 - 0.5, atol=1.5)

    def test_matches_the_written_out_definition_of_colmaps_warp(self):
        photo = np.asarray(noise((60, 44), "L"))
        source = ColmapCamera(1, "SIMPLE_RADIAL", 60, 44, (55.0, 30.0, 22.0, 0.3))
        target = ColmapCamera(1, "PINHOLE", 60, 44, (55.0, 55.0, 30.0, 22.0))
        expected = np.zeros((44, 60), np.uint8)
        for row in range(44):
            for column in range(60):
                u, v = (column + 0.5 - 30) / 55, (row + 0.5 - 22) / 55
                bend = 1 + 0.3 * (u * u + v * v)
                x, y = 55 * u * bend + 30 - 0.5, 55 * v * bend + 22 - 0.5
                left, top = math.floor(x), math.floor(y)
                if left < 0 or top < 0 or left + 1 >= 60 or top + 1 >= 44:
                    continue  # COLMAP leaves pixels from outside the photo black.
                corner = photo[top:top + 2, left:left + 2].astype(float)
                across = corner[:, 0] * (1 - x + left) + corner[:, 1] * (x - left)
                expected[row, column] = math.floor(across[0] * (1 - y + top) + across[1] * (y - top) + 0.5)
        self.assertTrue((expected == 0).any())
        result = straighten([photo], source, target)
        self.assertEqual(result.shape, (44, 60, 3))
        difference = np.abs(result[..., 0].astype(int) - expected)
        # Only an exact half may round the other way.
        self.assertLessEqual(difference.max(), 1)
        self.assertLess((difference > 0).mean(), 0.005)

    def test_mixed_cameras_folders_and_missing_registrations(self):
        (self.photos / "side").mkdir()
        noise((120, 160)).save(self.photos / "a.jpg")
        noise((80, 40)).save(self.photos / "side/b.jpg")
        noise((120, 160)).save(self.photos / "never-registered.jpg")
        self.write_models([SOURCE, (2, 2, 80, 40, (90, 40, 20, 0.01))],
                          [TARGET, (2, 1, 60, 30, (67.5, 67.5, 30, 15))], [("side/b.jpg", 2), ("a.jpg", 1)])
        self.assertEqual(undistort_photos(self.photos, self.root / "sparse", self.root / "dense", 2), {})
        written = [path for path in (self.root / "dense/images").rglob("*") if path.is_file()]
        self.assertEqual(len(written), 2)
        for name, size in (("a.jpg", (60, 80)), ("side/b.jpg", (60, 30))):
            with Image.open(self.output(name)) as image:
                self.assertEqual(image.size, size)

    def test_keeps_the_tags_and_color_detail_colmap_keeps_and_never_rotates(self):
        exif = Image.Exif()
        exif[0x0112] = 6
        for name, sampling in (("a.jpg", "4:2:0"), ("b.jpg", "4:4:4")):
            noise((120, 160)).save(self.photos / name, exif=exif, subsampling=sampling)
        self.assertEqual(self.undistort(names=("a.jpg", "b.jpg")), {})
        for name, sampling in (("a.jpg", 2), ("b.jpg", 0)):
            with Image.open(self.output(name)) as image:
                self.assertEqual((image.size, image.getexif()[0x0112]), ((60, 80), 6))
                self.assertEqual(JpegImagePlugin.get_sampling(image), sampling)
                self.assertEqual({value for table in image.quantization.values() for value in table}, {1})

    def test_unusual_photos_are_left_out_before_any_work_and_others_still_finish(self):
        photo = noise((120, 160))
        photo.save(self.photos / "good.jpg")
        photo.convert("CMYK").save(self.photos / "cmyk.jpg")
        photo.save(self.photos / "color.png")
        Image.fromarray(np.asarray(photo.convert("L")).astype(np.uint16) * 257).save(self.photos / "deep.png")
        photo.save(self.photos / "renamed.jpg", "PNG")
        photo.resize((160, 120)).save(self.photos / "turned.jpg")
        (self.photos / "text.jpg").write_bytes(b"not a photo")
        names = ("cmyk.jpg", "color.png", "deep.png", "renamed.jpg", "turned.jpg", "text.jpg", "absent.jpg")
        with patch("app.photo_undistorter.straighten", side_effect=straighten) as work:
            left_out = self.undistort(names=(*names, "good.jpg"))
        self.assertEqual(set(left_out), set(names))
        self.assertEqual(work.call_count, 1)
        self.assertIn("CMYK", left_out["cmyk.jpg"])
        self.assertIn("size", left_out["turned.jpg"])
        self.assertEqual([path.name for path in (self.root / "dense/images").iterdir()], ["good.jpg"])
        self.assertEqual(missing_photos(self.root / "dense"), list(names))
        write_photo_lists(self.root / "dense")
        self.assertEqual((self.root / "dense/stereo/fusion.cfg").read_text(), "good.jpg\n")

    def test_a_damaged_photo_costs_only_itself(self):
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            noise((120, 160)).save(self.photos / name)
        damaged = self.photos / "b.jpg"
        damaged.write_bytes(damaged.read_bytes()[:-400])
        left_out = self.undistort(names=("a.jpg", "b.jpg", "c.jpg"))
        self.assertEqual(list(left_out), ["b.jpg"])
        self.assertIn("truncated", left_out["b.jpg"])
        self.assertEqual(missing_photos(self.root / "dense"), ["b.jpg"])

    def test_a_photo_that_does_not_fit_in_memory_is_left_out_alone(self):
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            noise((120, 160)).save(self.photos / name)

        def straighten_with_little_memory(bands, source, target):
            if source.width == 121:
                raise MemoryError
            return straighten(bands, source, target)

        noise((121, 160)).save(self.photos / "b.jpg")
        self.write_models([SOURCE, (2, 2, 121, 160, (130, 60, 80, 0.02))], [TARGET, (2, *TARGET[1:])],
                          [("a.jpg", 1), ("b.jpg", 2), ("c.jpg", 1)])
        with patch("app.photo_undistorter.straighten", side_effect=straighten_with_little_memory):
            left_out = undistort_photos(self.photos, self.root / "sparse", self.root / "dense", 2)
        self.assertEqual(list(left_out), ["b.jpg"])
        self.assertIn("MemoryError", left_out["b.jpg"])
        self.assertEqual(missing_photos(self.root / "dense"), ["b.jpg"])

    def test_cameras_colmap_treats_differently_are_left_to_it(self):
        noise((120, 160)).save(self.photos / "a.jpg")
        for label, target, reason in (("enlarged", (1, 1, 121, 160, (131, 130, 60.5, 80)), "enlarges"),
                                      ("not straightened", SOURCE, "camera models")):
            with self.subTest(label):
                self.assertIn(reason, self.undistort(target=target)["a.jpg"])
                self.assertFalse(self.output().exists())
        with self.assertRaises(MaskUndistortionError):
            self.undistort(source=(1, 3, 120, 160, (130, 60, 80, 0.0, 0.0)))

    def test_lists_name_finished_photos_in_colmap_order_and_ignore_partial_files(self):
        self.write_models([SOURCE], [TARGET], [(name, 1) for name in ("c.jpg", "a.jpg", "b.jpg")])
        images = self.root / "dense/images"
        images.mkdir()
        for name in ("a.jpg", "b.jpg.part", "c.jpg"):
            (images / name).write_bytes(b"x")
        self.assertEqual(missing_photos(self.root / "dense"), ["b.jpg"])
        write_photo_lists(self.root / "dense")
        self.assertEqual((self.root / "dense/stereo/fusion.cfg").read_text(), "c.jpg\na.jpg\n")
        self.assertEqual((self.root / "dense/stereo/patch-match.cfg").read_text(),
                         "c.jpg\n__auto__, 20\na.jpg\n__auto__, 20\n")

    def test_a_full_disk_stops_at_once_and_leaves_no_half_photo(self):
        names = [f"{index}.jpg" for index in range(40)]
        for name in names:
            noise((120, 160)).save(self.photos / name)
        saved = []

        def write(path, data):
            saved.append(path)
            raise OSError(errno.ENOSPC, "No space left on device")

        self.write_models([SOURCE], [TARGET], [(name, 1) for name in names])
        with patch("pathlib.Path.write_bytes", autospec=True, side_effect=write), \
                self.assertRaisesRegex(PhotoSaveError, "No space left"):
            undistort_photos(self.photos, self.root / "sparse", self.root / "dense", 2)
        self.assertLess(len(saved), len(names))
        self.assertEqual(missing_photos(self.root / "dense"), names)

    @unittest.skipIf(os.geteuid() == 0, "root ignores folder permissions")
    def test_a_read_only_folder_is_reported_with_its_own_exit_code(self):
        noise((120, 160)).save(self.photos / "a.jpg")
        self.write_models([SOURCE], [TARGET], [("a.jpg", 1)])
        images = self.root / "dense/images"
        images.mkdir()
        images.chmod(0o500)
        self.addCleanup(images.chmod, 0o700)
        result = subprocess.run(
            [sys.executable, "-m", "app.photo_undistorter", self.photos, self.root / "sparse", self.root / "dense", "2"],
            cwd=ROOT / "backend", capture_output=True, text=True)
        self.assertEqual(result.returncode, CANNOT_SAVE, result.stderr)
        self.assertIn("Could not save prepared photo a.jpg", result.stdout)

    def test_the_command_succeeds_and_logs_what_it_left_out(self):
        noise((120, 160)).save(self.photos / "a.jpg")
        self.write_models([SOURCE], [TARGET], [("a.jpg", 1), ("gone.jpg", 1)])
        result = subprocess.run(
            [sys.executable, "-m", "app.photo_undistorter", self.photos, self.root / "sparse", self.root / "dense", "2"],
            cwd=ROOT / "backend", capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Left for COLMAP: gone.jpg: FileNotFoundError", result.stdout)
        self.assertTrue(self.output().is_file())

    def test_very_large_photos_are_worked_on_fewer_at_a_time(self):
        for size, expected in (((4032, 3024), 8), ((8064, 6048), 3), ((20000, 15000), 1)):
            with self.subTest(size), patch("app.photo_undistorter.ThreadPoolExecutor", side_effect=RuntimeError) as pool:
                with self.assertRaises(RuntimeError):
                    self.undistort((1, 2, *size, (4000, size[0] / 2, size[1] / 2, 0.02)),
                                   (1, 1, 1600, 1200, (1600, 1600, 800, 600)), workers=8)
                self.assertEqual(pool.call_args.args, (expected,))

    def test_refuses_a_model_with_unexpected_records(self):
        write_model(self.root / "model", [(1, 2, 4, 4, (5, 2, 2, 0))], [("a.jpg", 1)])
        self.assertEqual(read_model(self.root / "model")[1], {"a.jpg": 1})
        with (self.root / "model/images.bin").open("ab") as stream:
            stream.write(b"extra")
        with self.assertRaises(MaskUndistortionError):
            read_model(self.root / "model")

    @unittest.skipUnless(os.environ.get("SCANNER_TEST_NATIVE_PHOTOS") == "1" and shutil.which("colmap"),
                         "set SCANNER_TEST_NATIVE_PHOTOS=1 with COLMAP installed")
    def test_native_colmap_writes_the_same_pictures(self):
        noise((1440, 1920)).save(self.photos / "a.jpg", quality=95)
        noise((1440, 1920), "L").save(self.photos / "gray.jpg", quality=95)
        model = self.root / "model"
        model.mkdir()
        (model / "cameras.txt").write_text("1 SIMPLE_RADIAL 1440 1920 1476 720 960 0.02\n")
        (model / "images.txt").write_text("1 1 0 0 0 0 0 0 1 a.jpg\n\n2 1 0 0 0 0 0 0 1 gray.jpg\n\n")
        (model / "points3D.txt").write_text("")
        colmap, dense = self.root / "colmap", self.root / "dense"
        (self.root / "sparse").mkdir()
        environment = {key: value for key, value in os.environ.items() if key != "LD_LIBRARY_PATH"}
        for command in (["model_converter", "--input_path", model, "--output_path", self.root / "sparse",
                         "--output_type", "BIN"],
                        ["image_undistorter", "--image_path", self.photos, "--input_path", self.root / "sparse",
                         "--output_path", colmap, "--output_type", "COLMAP", "--max_image_size", "1600"]):
            subprocess.run(["colmap", *command], check=True, capture_output=True, env=environment)
        shutil.copytree(colmap / "sparse", dense / "sparse")
        self.assertEqual(undistort_photos(self.photos, self.root / "sparse", dense, 2), {})
        write_photo_lists(dense)
        for name in ("a.jpg", "gray.jpg"):
            with Image.open(colmap / "images" / name) as theirs, Image.open(self.output(name)) as ours:
                difference = np.abs(np.asarray(theirs).astype(int) - np.asarray(ours))
            # Only the outermost rows, and values right between two whole numbers, may differ.
            self.assertLessEqual(difference.max(), 10)
            self.assertLessEqual(difference[8:-8, 8:-8].max(), 6)
            self.assertLess((difference > 0).mean(), 0.03)
        for name in ("fusion.cfg", "patch-match.cfg"):
            self.assertEqual((dense / "stereo" / name).read_bytes(), (colmap / "stereo" / name).read_bytes())


class PipelineUndistortionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_heavy_work())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        single_box_scan(self.root)

    def run_until_mask_conversion(self, native):
        """Run the real step order with fake tools, stopping once photos are prepared."""
        class Prepared(Exception):
            pass
        self.commands = []

        def run(command, **kwargs):
            self.commands.append((command, kwargs))
            return SimpleNamespace(returncode=native(command) or 0)

        patches = {
            "generate_mask_proposals": {"return_value": SimpleNamespace(
                generator="fake", source_revision="r", frames=[], report_path="r", review_masks=[])},
            "accept_automatic_masks": {"return_value": {"state": "accepted"}},
            "prepare_colmap_sparse_execution": {"return_value": ([["colmap", "matching"], ["colmap", "mapping"]], {})},
            "record_colmap_intake": {"return_value": {"registered_image_count": 100}},
            "convert_capture_mask_set": {"side_effect": Prepared},
        }
        for name, options in patches.items():
            self.enterContext(patch(f"app.object_pipeline.{name}", **options))
        self.enterContext(patch("app.object_pipeline.subprocess.run", side_effect=run))
        try:
            reconstruct_object(validate_and_report_scan(self.root), "preview")
        except Prepared:
            pass
        finally:
            steps = json.loads((self.root / "metadata/processing.json").read_text())["steps"]
            self.phases = [(item["phase"], item["state"]) for item in steps["automatic_object"]["commands"]][2:]
        return self.commands[2:]

    def model(self, names=("a.jpg", "b.jpg", "c.jpg")):
        shutil.rmtree(self.root / "dense/sparse", ignore_errors=True)
        write_model(self.root / "dense/sparse", [TARGET], [(name, 1) for name in names])
        for folder in ("stereo", "images"):
            (self.root / "dense" / folder).mkdir(exist_ok=True)

    def finish(self, *names):
        for name in names:
            (self.root / "dense/images" / name).write_bytes(b"photo")

    def listed(self, command):
        return Path(command[command.index("--image_list_path") + 1]).read_text().split()

    def recorded(self):
        steps = json.loads((self.root / "metadata/processing.json").read_text())["steps"]
        return steps["photo_straightening"]

    def test_colmap_writes_cameras_only_and_the_photo_step_does_the_rest(self):
        seen = []

        def native(command):
            if "image_undistorter" in command:
                seen.extend(Path(command[command.index("--image_path") + 1]).iterdir())
                self.model()
            elif "app.photo_undistorter" in command:
                self.finish("a.jpg", "b.jpg", "c.jpg")

        (cameras, _), (photos, options) = self.run_until_mask_conversion(native)
        self.assertEqual(seen, [])
        self.assertEqual(cameras[cameras.index("--max_image_size") + 1], "1600")
        self.assertEqual(photos[1:3], ["-m", "app.photo_undistorter"])
        self.assertTrue((options["cwd"] / "app/photo_undistorter.py").is_file())
        self.assertGreater(options["timeout"], 0)
        self.assertEqual(self.phases, [("undistortion-cameras", "succeeded"), ("undistortion", "succeeded")])
        self.assertEqual(list(self.root.glob(".no-photos.*")), [])
        self.assertEqual((self.root / "dense/stereo/fusion.cfg").read_text(), "a.jpg\nb.jpg\nc.jpg\n")
        self.assertEqual(self.recorded()["colmap_photo_count"], 0)

    def test_colmap_redoes_only_photos_that_were_left_out_or_lost_in_a_crash(self):
        for crashed in (False, True):
            with self.subTest(crashed=crashed):
                shutil.rmtree(self.root / "dense", ignore_errors=True)
                for name in ("object_logs", "sparse"):
                    shutil.rmtree(self.root / name, ignore_errors=True)

                def native(command):
                    if "app.photo_undistorter" in command:
                        self.finish("b.jpg")
                        return -9 if crashed else 0
                    if "image_undistorter" in command:
                        self.model()
                        if "--image_list_path" in command:
                            self.finish(*self.listed(command))
                            (self.root / "dense/stereo/fusion.cfg").write_text("a.jpg\nc.jpg\n")

                command = self.run_until_mask_conversion(native)[-1][0]
                self.assertEqual(self.listed(command), ["a.jpg", "c.jpg"])
                self.assertEqual(command[command.index("--image_path") + 1], str(self.root / "images"))
                self.assertEqual(self.phases, [
                    ("undistortion-cameras", "succeeded"), ("undistortion", "failed" if crashed else "succeeded"),
                    ("undistortion-colmap", "succeeded")])
                self.assertEqual((self.root / "dense/stereo/fusion.cfg").read_text(), "a.jpg\nb.jpg\nc.jpg\n")
                self.assertEqual(self.recorded()["colmap_photo_count"], 2)

    def test_missing_or_unreadable_cameras_start_the_step_over_with_colmap_alone(self):
        for label in ("unreadable", "missing", "not written"):
            with self.subTest(label):
                for name in ("dense", "object_logs", "sparse"):
                    shutil.rmtree(self.root / name, ignore_errors=True)

                def native(command):
                    if "app.photo_undistorter" in command:
                        return 1
                    if "image_undistorter" in command:
                        if str(self.root / "images") in command:
                            self.assertEqual(list((self.root / "dense").iterdir()), [])
                        elif label == "not written":
                            return 1
                        self.model()
                        if label == "missing":
                            shutil.rmtree(self.root / "dense/sparse")
                        else:
                            (self.root / "dense/sparse/cameras.bin").write_bytes(b"new format")

                command = self.run_until_mask_conversion(native)[-1][0]
                self.assertNotIn("--image_list_path", command)
                self.assertEqual(self.phases[-1], ("undistortion-colmap", "succeeded"))
                self.assertEqual(self.phases[0][1], "failed" if label == "not written" else "succeeded")
                self.assertEqual(self.recorded()["colmap_photo_count"], self.recorded()["photo_count"])
                self.assertTrue(self.recorded()["reason"])

    def test_an_unknown_lens_model_leaves_every_photo_to_colmap(self):
        def native(command):
            if "app.photo_undistorter" in command:
                return 1
            if "image_undistorter" in command:
                self.model()
                if "--image_list_path" in command:
                    self.finish(*self.listed(command))

        command = self.run_until_mask_conversion(native)[-1][0]
        self.assertEqual(self.listed(command), ["a.jpg", "b.jpg", "c.jpg"])
        self.assertEqual(self.recorded()["colmap_photo_count"], 3)

    def test_a_full_disk_ends_the_job_with_a_clear_reason_instead_of_trying_colmap(self):
        def native(command):
            if "app.photo_undistorter" in command:
                return CANNOT_SAVE
            if "image_undistorter" in command:
                self.model()

        with self.assertRaisesRegex(OSError, "free disk space"):
            self.run_until_mask_conversion(native)
        self.assertEqual(self.phases[-1], ("undistortion", "failed"))

    def test_the_time_limit_stops_the_job_without_a_second_attempt(self):
        for slow in ("app.photo_undistorter", "--image_list_path"):
            with self.subTest(slow):
                for name in ("dense", "object_logs", "sparse"):
                    shutil.rmtree(self.root / name, ignore_errors=True)

                def native(command):
                    if slow in command:
                        raise subprocess.TimeoutExpired(command, 1)
                    if "image_undistorter" in command:
                        self.model()

                with self.assertRaises(TimeoutError):
                    self.run_until_mask_conversion(native)
                self.assertEqual(self.phases[-1][1], "timed_out")
                self.assertEqual(list(self.root.glob(".no-photos.*")), [])


if __name__ == "__main__":
    unittest.main()
