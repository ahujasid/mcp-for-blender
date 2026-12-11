"""get_scene_info's weights field: the checks a rig needs before it goes to a game engine."""
import ast
from types import SimpleNamespace as NS

from blender_mcp import blender_scripts


def _weights_fn():
    tree = ast.parse(blender_scripts.SCENE_SUMMARY)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "weights")
    scope = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<weights>", "exec"), scope)
    return scope["weights"]


def _mesh(bones, groups, verts):
    """bones: name -> use_deform; groups: names in index order; verts: [{group name: weight}]."""
    arm = NS(name="Armature", data=NS(bones=[NS(name=n, use_deform=d) for n, d in bones.items()]))
    vgroups = [NS(name=n, index=i) for i, n in enumerate(groups)]
    index = {n: i for i, n in enumerate(groups)}
    vertices = [NS(groups=[NS(group=index[n], weight=w) for n, w in v.items()]) for v in verts]
    return NS(modifiers=[NS(type="ARMATURE", object=arm)], vertex_groups=vgroups, data=NS(vertices=vertices))


def test_clean_rig_reports_only_the_count():
    weights = _weights_fn()
    obj = _mesh({"Hips": True, "Spine": True}, ["Hips", "Spine"], [{"Hips": 1.0}, {"Hips": 0.5, "Spine": 0.5}])
    assert weights(obj) == "0 of 2 verts unweighted by Armature"


def test_reports_game_engine_problems():
    weights = _weights_fn()
    bones = {n: True for n in ("A", "B", "C", "D", "E", "Empty", "NoGroup")}
    bones["Ctrl"] = False
    obj = _mesh(
        bones,
        ["A", "B", "C", "D", "E", "Empty", "Ctrl"],
        [
            {"A": 0.2, "B": 0.2, "C": 0.2, "D": 0.2, "E": 0.2},  # five bones
            {"A": 0.3, "B": 0.3},  # sums to 0.6
            {"Ctrl": 1.0},  # only a non-deform bone: unweighted
            {"A": 1.0, "Empty": 0.0},  # a zero weight doesn't count as using the bone
        ],
    )
    out = weights(obj)
    assert out.startswith("1 of 4 verts unweighted by Armature")
    assert "1 verts with more than 4 bones" in out
    assert "1 verts whose weights don't sum to 1" in out
    assert "deform bones with no group: NoGroup" in out
    assert "deform bones whose group moves no vertex: Empty" in out


def test_no_armature_gives_nothing():
    weights = _weights_fn()
    assert weights(NS(modifiers=[], vertex_groups=[], data=NS(vertices=[]))) is None


def test_reports_a_bone_that_moves_far_less_than_its_mirror_twin():
    """A real case: a Tripo warrior's left thigh moved 6 verts, the right one 37; the leg tore when walking."""
    weights = _weights_fn()
    bones = {n: True for n in ("Hips", "thigh.L", "thigh.R", "mixamorig:LeftArm", "mixamorig:RightArm")}
    verts = [{"Hips": 0.5, "thigh.L": 0.5}] * 6 + [{"Hips": 0.5, "thigh.R": 0.5}] * 37
    verts += [{"mixamorig:LeftArm": 1.0}] * 20 + [{"mixamorig:RightArm": 1.0}] * 18  # close enough: fine
    obj = _mesh(bones, list(bones), verts)
    out = weights(obj)
    assert "bones moving under a third of their mirror twin's verts: thigh.L 6 vs thigh.R 37" in out
    assert "LeftArm" not in out and "RightArm" not in out


def test_small_twins_are_not_compared():
    weights = _weights_fn()
    bones = {"eye.L": True, "eye.R": True}
    obj = _mesh(bones, list(bones), [{"eye.L": 1.0}] + [{"eye.R": 1.0}] * 15)
    assert weights(obj) == "0 of 16 verts unweighted by Armature"
