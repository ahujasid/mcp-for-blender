"""Run via blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_expose_scene_smoke.py."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/blender_mcp"))
import plus_ops
import plus_visual


class ExposureTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.scene = bpy.context.scene
        bpy.ops.mesh.primitive_cube_add(size=2)
        self.outer = bpy.context.object
        self.outer.name = "shell"
        bpy.ops.mesh.primitive_cube_add(size=1, location=(.8, 0, 0))
        self.inner = bpy.context.object
        self.inner.name = "in"
        self.collection = bpy.data.collections.new("Inside")
        self.scene.collection.children.link(self.collection)
        self.scene.collection.objects.unlink(self.inner)
        self.collection.objects.link(self.inner)
        self.request = dict(op="expose", inner=["in"], outer=["shell"], size=[96, 96], views=["front"])

    def expose(self, **kwargs):
        bpy.context.view_layer.update()
        return plus_visual.expose_scene(self.root, {**self.request, **kwargs})

    def check_visible(self, **kwargs):
        result = self.expose(**kwargs)
        self.assertFalse(result["clean"])
        self.assertEqual([row["object"] for row in result["exposed"]], ["in"])
        self.assertGreater(result["views"][0]["exposed_pixels"], 0)
        image = bpy.data.images.load(str(self.root / result["views"][0]["image"]))
        try:
            self.assertEqual(tuple(image.size), (96, 96))
        finally:
            bpy.data.images.remove(image)
        return result

    def test_hidden_collection(self):
        self.collection.hide_render = True
        self.check_visible()
        self.assertTrue(self.collection.hide_render)

    def test_excluded_collection(self):
        layer = bpy.context.view_layer.layer_collection.children["Inside"]
        layer.exclude = True
        self.check_visible()
        self.assertTrue(layer.exclude)

    def test_border(self):
        render = self.scene.render
        render.use_border = render.use_crop_to_border = True
        render.border_max_x = render.border_max_y = .5
        self.check_visible()
        self.assertTrue(render.use_border and render.use_crop_to_border)
        self.assertEqual((render.border_max_x, render.border_max_y), (.5, .5))

    def test_modifier(self):
        self.inner.location.x = 0
        self.inner.scale = (1.9,) * 3
        mod = self.inner.modifiers.new("Expand", "DISPLACE")
        mod.strength, mod.mid_level = .2, 0
        mod.show_viewport, mod.show_render = False, True
        self.check_visible()
        self.assertFalse(mod.show_viewport)
        self.assertTrue(mod.show_render)

    def test_unmatched(self):
        self.inner.location.x = 0
        result = self.expose(inner=["in", "coverr*"], outer=["shell", "missing"], exclude=["ghost"])
        self.assertIs(result["clean"], False)
        self.assertIs(result["incomplete"], True)
        self.assertEqual(result["unmatched"], dict(inner=["coverr*"], outer=["missing"], exclude=["ghost"]))

    def test_override(self):
        layer = bpy.context.view_layer
        mat = bpy.data.materials.new("Override")
        layer.material_override = mat
        self.check_visible()
        self.assertEqual(layer.material_override, mat)

    def test_film(self):
        self.scene.render.film_transparent = True
        self.check_visible()
        self.assertTrue(self.scene.render.film_transparent)

    def test_compositor(self):
        tree = bpy.data.node_groups.new("Black", "CompositorNodeTree")
        tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        output = tree.nodes.new("NodeGroupOutput")
        output.inputs[0].default_value = (0, 0, 0, 1)
        self.scene.compositing_node_group = tree
        self.check_visible()
        self.assertEqual(self.scene.compositing_node_group, tree)

    def share_mesh(self, material):
        if material:
            self.inner.data.materials.append(bpy.data.materials.new("RubberA"))
        other = self.inner.copy()
        other.name = "in_R"
        other.location.x = -.8
        self.collection.objects.link(other)
        self.request["inner"] = ["in", "in_R"]

    def check_mesh(self, material):
        left, right = (bpy.data.objects[name] for name in ("in", "in_R"))
        self.assertEqual(left.data, right.data)
        for obj in (left, right):
            self.assertEqual([m and m.name for m in obj.data.materials], ["RubberA"] if material else [])

    def roundtrip(self, material):
        self.share_mesh(material)
        bpy.ops.wm.save_as_mainfile(filepath=str(self.root / "initial.blend"))
        plus_ops.run(self.root, dict(self.request, blend="initial.blend", save_as="checked.blend"))
        bpy.ops.wm.open_mainfile(filepath=str(self.root / "checked.blend"), load_ui=False, use_scripts=False)
        self.check_mesh(material)

    def test_saved_material(self):
        self.roundtrip(True)

    def test_saved_no_slots(self):
        self.roundtrip(False)

    def test_failure(self):
        self.share_mesh(True)
        self.collection.hide_render = True
        with patch.object(plus_visual, "_load_rgba_topdown", side_effect=RuntimeError("injected")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.expose()
        self.assertTrue(self.collection.hide_render)
        self.check_mesh(True)

    def test_shared_roles(self):
        self.outer.data = self.inner.data
        self.outer.scale = (2,) * 3
        result = self.check_visible()
        pixels = plus_visual._load_rgba_topdown(self.root / result["views"][0]["image"])
        # The shell covers the image center. Only the protrusion should be red.
        red, green, blue = pixels[48, 48, :3]
        self.assertGreater(green, .1)
        self.assertAlmostEqual(red, green, places=2)
        self.assertAlmostEqual(blue, green, places=2)
        self.assertTrue(((pixels[:, :, 0] > .85) & (pixels[:, :, 1] < .2)).any())
        self.assertEqual(self.outer.data, self.inner.data)
        self.assertEqual(len(self.outer.data.materials), 0)

    def test_camera_misses_everything(self):
        spec = {"name": "wrong", "eye": [20, 0, 0], "target": [21, 0, 0], "lens": 50}
        result = self.expose(views=[spec])
        self.assertFalse(result["clean"])
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["empty_views"], ["wrong"])

    def test_front(self):
        self.inner.location = (0, .8, 0)
        self.assertTrue(self.expose()["clean"])
        self.assertTrue(self.expose(front_axis="-Y")["clean"])
        self.check_visible(front_axis="+Y")
        self.assertTrue(self.expose(front_axis="+Y", views=["back"])["clean"])


if __name__ == "__main__":
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use a disposable factory-startup background instance")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ExposureTests)
    if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
        raise AssertionError("Exposure regression")
