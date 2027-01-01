"""Run in background Blender with --python-exit-code 1."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/blender_mcp"))
import plus_image_diff
from plus_visual import _load_rgba_topdown, _save_rgba_topdown


class ImageDiff(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.request = dict(op="image_diff", before="before.png", after="after.png",
                            output="heat.png", crop_output="crop.png")
        self.before = np.zeros((8, 10, 4), dtype=np.float32)
        self.before[:, :, 3] = 1
        self.after = self.before.copy()
        self.after[2:5, 4:6, 0] = 1
        _save_rgba_topdown(self.before, self.root / "before.png")
        _save_rgba_topdown(self.after, self.root / "after.png")

    def test_changed_pixels_box_heatmap_and_after_crop(self):
        result = plus_image_diff.run(self.root, self.request)
        self.assertEqual(result["size"], [10, 8])
        self.assertEqual(result["changed_pixels"], 6)
        self.assertEqual(result["changed_percent"], 7.5)
        self.assertEqual(result["bbox_xyxy"], [4, 2, 6, 5])
        self.assertLess(result["ssim"], 1)
        self.assertEqual(result["crop_size"], [2, 3])
        heat = _load_rgba_topdown(self.root / result["path"])
        crop = _load_rgba_topdown(self.root / result["crop_path"])
        np.testing.assert_array_equal(crop, self.after[2:5, 4:6])
        self.assertEqual(heat[2, 4, 0], 1)
        self.assertEqual(heat[1, 4, 2], 1)
        self.assertEqual(heat[0, 0, 0], 0)

    def test_identical_and_thresholded_pixels(self):
        result = plus_image_diff.run(self.root, dict(self.request, before="after.png"))
        self.assertEqual(result["changed_pixels"], 0)
        self.assertIsNone(result["bbox_xyxy"])
        self.assertEqual(result["ssim"], 1)
        self.assertEqual(result["crop_size"], [10, 8])
        np.testing.assert_array_equal(_load_rgba_topdown(self.root / "crop.png"), self.after)
        heat = _load_rgba_topdown(self.root / "heat.png")
        self.assertFalse(np.any(heat[:, :, :3]))
        result = plus_image_diff.run(self.root, dict(self.request, threshold=1, output="all.png",
                                                     crop_output=None))
        self.assertEqual(result["changed_pixels"], 0)
        self.assertIsNone(result["bbox_xyxy"])
        self.assertLess(result["ssim"], 1)

    def test_single_alpha_pixel_at_boundary(self):
        self.before[0, 0, 3] = 0
        _save_rgba_topdown(self.before, self.root / "after.png")
        result = plus_image_diff.run(self.root, self.request)
        self.assertEqual(result["bbox_xyxy"], [0, 0, 1, 1])
        self.assertEqual(result["changed_pixels"], 1)
        self.assertEqual(result["crop_size"], [1, 1])
        crop = _load_rgba_topdown(self.root / result["crop_path"])
        self.assertEqual(crop[0, 0, 3], 0)

    def test_mismatch_writes_nothing(self):
        _save_rgba_topdown(self.before[:4], self.root / "after.png")
        with self.assertRaisesRegex(ValueError, "same dimensions"):
            plus_image_diff.run(self.root, self.request)
        self.assertFalse((self.root / "heat.png").exists())
        self.assertFalse((self.root / "crop.png").exists())

    def test_ssim_constants_and_tile_boundaries(self):
        before = np.zeros((300, 8, 4), dtype=np.float32)
        before[:, :, 3] = 1
        after = np.ones_like(before)
        self.assertAlmostEqual(plus_image_diff._ssim(before, after), 0.0001 / 1.0001)
        after[:256, :, :3] = 0
        windows = plus_image_diff._ssim_windows(before, after, 7, 7)
        self.assertAlmostEqual(plus_image_diff._ssim(before, after), windows.mean())

    def test_cycles_render_change(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        scene = bpy.context.scene
        render = scene.render
        render.engine = "CYCLES"
        scene.cycles.device = "CPU"
        scene.cycles.samples = 1
        render.resolution_x, render.resolution_y, render.resolution_percentage = 32, 24, 100
        render.threads_mode, render.threads = "FIXED", 2
        for path in ("before.png", "after.png"):
            render.filepath = str(self.root / path)
            self.assertIn("FINISHED", bpy.ops.render.render(write_still=True))
            bpy.data.objects["Cube"].hide_render = True
        result = plus_image_diff.run(self.root, self.request)
        self.assertGreater(result["changed_pixels"], 0)
        self.assertLess(result["changed_pixels"], 32 * 24)
        self.assertLess(result["ssim"], 1)
        self.assertIsNotNone(result["bbox_xyxy"])


if __name__ == "__main__":
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use a disposable factory-startup background instance")
    if not unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(ImageDiff)).wasSuccessful():
        raise RuntimeError("Image difference tests failed")
