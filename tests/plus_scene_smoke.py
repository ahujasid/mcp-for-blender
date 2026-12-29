"""Run via blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_scene_smoke.py."""

import json
import runpy
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import bpy
import numpy as np

source = Path(__file__).resolve().parents[1] / "src/blender_mcp/plus_scene.py"
sys.path.insert(0, str(source.parent))
run = runpy.run_path(str(source))["run"]


def image(path, changed):
    img = bpy.data.images.new("fixture", width=8, height=6, alpha=True)
    data = np.zeros((6, 8, 4), dtype=np.float32)
    data[:, :, 3] = 1
    if changed:
        data[1:3, 2:5, 0] = 1
    img.pixels.foreach_set(data.ravel())
    img.file_format = "PNG"
    img.filepath_raw = str(path)
    img.save()
    bpy.data.images.remove(img)


def smoke(root):
    diff = dict(op="diff")
    first = run(root, diff)
    assert first["baseline"] and "Cube" in first["added"]
    assert not run(root, diff)["changed"]
    cube = bpy.data.objects["Cube"]
    cube.location.x += 1
    cube.data.vertices[0].co.z += 0.2
    bpy.data.objects.remove(bpy.data.objects["Light"], do_unlink=True)
    change = run(root, dict(diff, update=False))
    assert change["fields"] == {"Cube": ["geometry", "transform"]}, change
    assert change["removed"] == ["Light"] and change == run(root, diff)
    image(root / "a.png", False)
    image(root / "b.png", True)
    crop = dict(op="crop", before="a.png", after="b.png", padding=0)
    result = run(root, crop)
    assert result["bbox"] == [2, 3, 5, 5] and result["changed_pixels"] == 6, result
    output = bpy.data.images.load(str(root / result["path"]))
    assert list(output.size) == [3, 2] and output.pixels[0] == 1
    bpy.data.images.remove(output)
    assert run(root, dict(crop, before="b.png"))["path"] is None
    assert run(root, dict(crop, padding=20))["bbox"] == [0, 0, 8, 6]

    parts = {
        "cap": dict(script="cap.py", depends_on=["base"]),
        "base": dict(script="base.py", inputs=["width.txt"]),
        "side": dict(script="side.py"),
    }
    request = dict(op="rebuild", parts=parts)
    common = "bpy.ops.mesh.primitive_cube_add()\no=bpy.context.object\no.name=part\n"
    (root / "base.py").write_text(common + "o.scale.x=float((root/'width.txt').read_text())")
    (root / "width.txt").write_text("3")
    (root / "cap.py").write_text(common + "o.location.z=dependencies['base'][0].scale.x")
    side_source = common + (
        "m=bpy.data.materials.new('coat')\n"
        "if bpy.app.version < (5,0,0): m.use_nodes=True\n"
        "o.data.materials.append(m)"
    )
    (root / "side.py").write_text(side_source)
    start = run(root, request)
    assert set(start["rebuilt"]) == set(parts), start
    assert set(run(root, request)["skipped"]) == set(parts)
    side = bpy.data.objects["side"]
    run(root, diff)
    side.active_material.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.06
    assert run(root, diff)["fields"] == {"side": ["materials"]}
    assert run(root, request)["restored"] == ["side"]
    assert set(run(root, request)["skipped"]) == set(parts)
    side = bpy.data.objects["side"]
    (root / "width.txt").write_text("4")
    updated = run(root, request)
    assert updated["rebuilt"] == ["base", "cap"] and side == bpy.data.objects["side"]
    assert bpy.data.objects["cap"].location.z == 4
    bpy.data.objects["cap"].data.vertices[0].co.x += 1
    assert run(root, request)["restored"] == ["cap"]
    assert set(run(root, request)["skipped"]) == set(parts)
    (root / "side.py").write_text(common + "raise RuntimeError('fixture')")
    try:
        run(root, request)
    except RuntimeError as exc:
        assert str(exc) == "fixture"
    else:
        raise AssertionError("Failed script did not raise")
    assert bpy.data.objects["side"] == side
    (root / "side.py").write_text(common + "o.parent=bpy.data.objects['cap']")
    try:
        run(root, request)
    except ValueError as exc:
        assert "outside its own part" in str(exc)
    else:
        raise AssertionError("Cross-part object dependency was accepted")
    assert bpy.data.objects["side"] == side
    (root / "side.py").write_text(side_source)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    restore = run(root, request)
    assert set(restore["restored"]) == set(parts), restore
    assert set(run(root, request)["skipped"]) == set(parts)
    assert bpy.data.objects["cap"].location.z == 4
    saved = str(root / "scene.blend")
    bpy.ops.wm.save_as_mainfile(filepath=saved, copy=True)
    bpy.ops.wm.open_mainfile(filepath=saved, use_scripts=False)
    reopened = run(root, request)
    assert set(reopened["skipped"]) == set(parts), reopened
    bpy.data.objects.remove(bpy.data.objects["cap"], do_unlink=True)
    assert run(root, request)["restored"] == ["cap"]
    assert set(run(root, dict(request, force=True))["rebuilt"]) == set(parts)
    copy = bpy.data.objects["side"].copy()
    bpy.context.scene.collection.objects.link(copy)
    try:
        run(root, request)
    except ValueError as exc:
        assert "Duplicate" in str(exc)
    else:
        raise AssertionError("Manual copy was not protected")
    assert copy.name in bpy.data.objects
    bpy.context.view_layer.objects.active = copy
    copy.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    try:
        run(root, request)
    except ValueError as exc:
        assert "Object Mode" in str(exc)
    else:
        raise AssertionError("Edit Mode was not protected")
    finally:
        bpy.ops.object.mode_set(mode="OBJECT")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    for invalid in (dict(crop, before="../escape.png"),
                    dict(request, parts={"base": dict(script="../escape.py")}),
                    dict(request, parts={"cap": parts["cap"]}),
                    dict(request, parts={"cap": dict(script="cap.py", depends_on=["cap"])})):
        try:
            run(root, invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(invalid)
    print("PLUS_SCENE_SMOKE", json.dumps([change, result, updated, restore]))


if __name__ == "__main__":
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use a disposable factory-startup background instance")
    with TemporaryDirectory() as folder:
        smoke(Path(folder))
