"""Run in background Blender with --python-exit-code 1."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/blender_mcp"))
import plus_ops
from plus_shared import backup_file, finish_images, job_paths


def state():
    scene = bpy.context.scene
    r = scene.render
    return (scene.name, scene.camera.name, r.filepath, r.engine, r.resolution_x, r.resolution_y,
            r.resolution_percentage, r.threads_mode, scene.cycles.samples, r.image_settings.file_format,
            sorted(bpy.data.cameras.keys()), sorted(bpy.data.objects.keys()), sorted(bpy.data.scenes.keys()))


class RenderViews(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.req = dict(op="render", default_scene=True, output_dir="pics", prefix="a_",
                        views=["front", "camera:Camera", {"name": "angle", "direction": [1, 1, 1]},
                               {"name": "lens", "eye": [2, 4, 5], "target": [0, 0, 0], "lens": 35}],
                        engine="CYCLES", samples=1, threads=2, size=[48, 32], front_axis="+X")

    def test_render(self):
        before = state()
        result = plus_ops.run(self.root, dict(self.req, save_as="after.blend"))
        self.assertEqual(before, state())
        self.assertEqual(result["engine"], "CYCLES")
        self.assertEqual([v["view"] for v in result["views"]], ["front", "Camera", "angle", "lens"])
        _, writes = job_paths(self.root, self.req)
        self.assertEqual(writes, {self.root / v["path"] for v in result["views"]})
        pixels = set()
        for v in result["views"]:
            self.assertEqual(v["path"], f"pics/a_{v['view']}.png")
            path = self.root / v["path"]
            self.assertEqual(v["bytes"], path.stat().st_size)
            image = bpy.data.images.load(str(path))
            self.assertEqual(tuple(image.size), (48, 32))
            channel = tuple(image.pixels[:][::4])
            self.assertGreater(max(channel) - min(channel), .05)
            pixels.add(channel)
            bpy.data.images.remove(image)
        self.assertEqual(len(pixels), len(result["views"]))
        bpy.ops.wm.open_mainfile(filepath=str(self.root / "after.blend"))
        self.assertEqual(before, state())

    def test_camera_markers_and_border(self):
        scene = bpy.context.scene
        scene.timeline_markers.new("cut", frame=1).camera = scene.camera
        scene.render.use_border = scene.render.use_crop_to_border = True
        scene.render.border_max_x = .5
        bpy.ops.wm.save_as_mainfile(filepath=str(self.root / "camera.blend"))
        request = dict(self.req, blend="camera.blend", views=["front", "camera:Camera"])
        views = plus_ops.run(self.root, request)["views"]
        pixels = []
        for view in views:
            image = bpy.data.images.load(str(self.root / view["path"]))
            self.assertEqual(tuple(image.size), (48, 32))
            pixels.append(tuple(image.pixels[:]))
            bpy.data.images.remove(image)
        self.assertNotEqual(pixels[0], pixels[1])
        self.assertTrue(bpy.context.scene.render.use_crop_to_border)
        self.assertEqual(bpy.context.scene.timeline_markers["cut"].camera, bpy.context.scene.camera)

    def test_preflight(self):
        directory = self.root / "pics"
        directory.mkdir()
        last = directory / "a_lens.png"
        last.write_bytes(b"old")
        for change in [{}, {"views": ["front", "bad"]}, {"views": ["front", "camera:front"]},
                       {"output_dir": "file.blend", "overwrite": True}, {"prefix": "../"}]:
            with self.assertRaises((ValueError, plus_ops.StepFailure)):
                plus_ops.run(self.root, {**self.req, **change})
            self.assertFalse((directory / "a_front.png").exists())
            self.assertEqual(last.read_bytes(), b"old")

    def test_rollback(self):
        before = state()
        path = self.root / "pics/a_front.png"
        path.parent.mkdir()
        path.write_bytes(b"old")
        verify = plus_ops._verified
        def fail_second(root, output):
            if output.name == "a_Camera.png":
                raise RuntimeError("interrupted")
            return verify(root, output)
        with patch.object(plus_ops, "_verified", fail_second), self.assertRaisesRegex(plus_ops.StepFailure, "interrupted"):
            plus_ops.run(self.root, dict(self.req, overwrite=True), job_id="rollback")
        self.assertEqual(before, state())
        self.assertEqual(backup_file(path, "rollback").read_bytes(), b"old")
        finish_images([path], "rollback", False)
        self.assertEqual(path.read_bytes(), b"old")
        answer = plus_ops.run(self.root, dict(self.req, overwrite=True, views=["front"]), job_id="ok")
        self.assertEqual(answer["replaced"], ["pics/a_front.png"])
        finish_images([path], "ok", True)
        self.assertFalse(backup_file(path, "ok").exists())

    def test_defaults_and_legacy(self):
        req = dict(self.req, include_bottom=False, size=[16, 16])
        del req["views"], req["prefix"]
        result = plus_ops.run(self.root, req)
        self.assertEqual(len(result["views"]), 13)
        self.assertEqual(result["views"][0]["path"], "pics/render_front.png")
        del req["output_dir"]
        result = plus_ops.run(self.root, dict(req, output="single.png", camera="Camera"))
        self.assertEqual(result["path"], "single.png")


if __name__ == "__main__":
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use a disposable factory-startup background instance")
    if not unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(RenderViews)).wasSuccessful():
        raise RuntimeError("Render view tests failed")
