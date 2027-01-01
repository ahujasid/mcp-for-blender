"""Run in a disposable factory-startup background Blender with --python-exit-code 1."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/blender_mcp"))
from plus_ops import run
from plus_shared import StepFailure


class Smoke(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_devices(self):
        bpy.ops.wm.read_factory_settings()
        scene = bpy.context.scene
        scene.render.engine = "CYCLES"
        scene.cycles.device = "GPU"
        bpy.data.scenes.new("Second").cycles.device = "GPU"
        bpy.ops.wm.save_as_mainfile(filepath=str(self.root / "g.blend"))
        (self.root / "set.py").write_text(
            "import bpy\n"
            "assert all(s.cycles.device == 'CPU' for s in bpy.data.scenes)\n"
            "bpy.data.scenes['Second'].cycles.device = 'CPU'\n"
            "scene = bpy.context.scene\n"
            "scene.name = 'Renamed'\n"
            "scene.cycles.device = 'GPU'\n"
            "scene.cycles.samples = 1\n"
            "scene.render.filepath = str(root / 'script.png')\n"
            "scene.render.resolution_x = scene.render.resolution_y = 8\n"
            "seen = []\n"
            "def check(scene, *_): seen.append(scene.cycles.device)\n"
            "bpy.app.handlers.render_pre.append(check)\n"
            "try: bpy.ops.render.render()\n"
            "finally: bpy.app.handlers.render_pre.remove(check)\n"
            "assert seen == ['CPU'], seen\n"
            "bpy.data.scenes.new('Added').cycles.device = 'GPU'\n"
        )
        for op, step, expected in [
            ("summary", {}, {"Scene": "GPU", "Second": "GPU"}),
            ("script", {"script": "set.py"}, {"Renamed": "GPU", "Second": "CPU", "Added": "GPU"}),
            ("render", {"size": [8, 8], "samples": 1, "output": "test.png"}, {"Scene": "GPU", "Second": "GPU"}),
        ]:
            with self.subTest(op=op):
                target = op + ".blend"
                handlers = list(bpy.app.handlers.render_init)
                result = run(self.root, dict(step, op=op, blend="g.blend", save_as=target))
                self.assertEqual(list(bpy.app.handlers.render_init), handlers)
                bpy.ops.wm.open_mainfile(filepath=str(self.root / target), load_ui=False)
                self.assertEqual({s.name: s.cycles.device for s in bpy.data.scenes}, expected)
                self.assertTrue(any("CPU" in w for w in result.get("warnings", [])), result)

    def test_errors(self):
        for ending, cause in [("", True), (" from err", True), (" from None", False)]:
            with self.subTest(ending=ending):
                self.check_failure("try:\n    {}['door']\nexcept KeyError as err:\n"
                                   "    raise ValueError('缺少零件 door')" + ending,
                                   "ValueError", "缺少零件 door", 5, cause=cause)
        for code in ["訊息", 3]:
            with self.subTest(code=code):
                self.check_failure(f"import sys\nsys.exit({code!r})", "SystemExit", str(code), 3)
        self.check_failure("import sys\nsys.exit('零件')", "SystemExit", "零件", 3, rebuild=True)

    def check_failure(self, body, kind, message, line, *, cause=False, rebuild=False):
        path = self.root / "fail.py"
        path.write_text("print('LAST')\n" + body, encoding="utf-8")
        request = (dict(op="rebuild", parts={"door": {"script": path.name}}) if rebuild
                   else dict(op="script", script=path.name))
        with self.assertRaises(StepFailure) as caught:
            run(self.root, request)
        detail = caught.exception.detail
        self.assertIn(f"{kind}: {message}", str(caught.exception).splitlines()[0])
        self.assertEqual((detail["type"], detail["message"], detail["file"], detail["line"]),
                         (kind, message, path.name, line))
        self.assertIn("LAST", detail["last_output"])
        self.assertIn(f'File "fail.py", line {line}', detail["traceback"][-1])
        if cause:
            reason = detail["cause"]
            self.assertEqual((reason["type"], reason["message"], reason["file"], reason["line"]),
                             ("KeyError", "'door'", path.name, 3))
        else:
            self.assertNotIn("cause", detail)


if __name__ == "__main__":
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use a disposable factory-startup background instance")
    if not unittest.main(argv=[__file__], exit=False).result.wasSuccessful():
        raise AssertionError("Device or exception smoke failed")
