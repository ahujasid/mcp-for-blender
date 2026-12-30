"""A rendered look must not write the user's compositor outputs.

File Output nodes save to disk on every render, write_still=False included, so
look's quick preview used to replace finished renders with a small, few-sample
version. These run the LOOK script's own functions against stand-ins for bpy.
"""
import ast
import types

import pytest

from blender_mcp import blender_scripts


class _Node:
    def __init__(self, type, mute=False, node_tree=None):
        self.type, self.mute, self.node_tree = type, mute, node_tree


class _Tree:
    def __init__(self, *nodes):
        self.nodes = list(nodes)


def _setup_render(scene):
    """Run the script's setup_render on scene; returns what puts its changes back."""
    main = next(n for n in ast.parse(blender_scripts.build(blender_scripts.LOOK, {})).body
                if isinstance(n, ast.FunctionDef))
    functions = [n for n in main.body if isinstance(n, ast.FunctionDef)
                 and n.name in ("set_attr", "file_outputs", "setup_render")]
    script = {"scene": scene, "saved": [], "info": {}, "QUICK_SAMPLES": 16, "QUICK_SECONDS": 8,
              "bpy": types.SimpleNamespace(data=types.SimpleNamespace(images=[]))}
    exec(compile(ast.Module(functions, []), "look", "exec"), script)
    script["setup_render"]()

    def restore():
        for obj, attr, value in reversed(script["saved"]):
            setattr(obj, attr, value)
    return restore


def _scene(**compositor):
    render = types.SimpleNamespace(engine="BLENDER_WORKBENCH", image_settings=types.SimpleNamespace())
    return types.SimpleNamespace(render=render, **compositor)


# Blender 5.0 replaced scene.node_tree with scene.compositing_node_group.
@pytest.mark.parametrize("attribute", ["compositing_node_group", "node_tree"])
def test_file_outputs_are_muted_for_the_look_and_restored(attribute):
    top, nested, already_muted = _Node("OUTPUT_FILE"), _Node("OUTPUT_FILE"), _Node("OUTPUT_FILE", mute=True)
    grade = _Node("CURVE_RGB")
    inner = _Tree(nested)
    # The same group twice, and an empty group node, which has no tree.
    tree = _Tree(top, grade, already_muted, _Node("GROUP", node_tree=inner), _Node("GROUP", node_tree=inner),
                 _Node("GROUP"))

    restore = _setup_render(_scene(**{attribute: tree}))

    assert top.mute and nested.mute and already_muted.mute
    assert not grade.mute, "the rest of the compositor still shapes the picture"
    restore()
    assert not top.mute and not nested.mute
    assert already_muted.mute, "a node the user muted stays muted"


@pytest.mark.parametrize("compositor", [{}, {"node_tree": None}, {"compositing_node_group": None}])
def test_a_scene_without_a_compositor_still_renders(compositor):
    _setup_render(_scene(**compositor))
