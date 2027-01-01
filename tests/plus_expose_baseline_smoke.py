"""Blender -b --factory-startup --python-exit-code 1 --python tests/plus_expose_baseline_smoke.py
Optionally append -- <directory with copies of v15_cybertruck.blend and v16_cybertruck.blend>.
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/blender_mcp"))
from plus_visual import expose_scene, _load_rgba_topdown
from plus_shared import job_paths


def cube(name, side, x, y):
    bpy.ops.mesh.primitive_cube_add(size=side, location=(x, y, 0))
    bpy.context.object.name = name


def synthetic(root):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    cube("body", 2, 0, 0)
    cube("part_open", .45, -.5, -1)
    cube("part_moved", .35, .4, -1)
    bpy.ops.wm.save_as_mainfile(filepath=str(root / "old.blend"))
    params = dict(op="expose", outer=["body"], inner=["part_*"], views=["front"], size=[160, 120])
    req = dict(params, baseline="old.blend")
    # Read the actual saved state even when the active file has unsaved changes.
    bpy.data.objects["part_moved"].location.x = 1.5
    bpy.context.view_layer.update()
    original = set(bpy.data.user_map())
    report = expose_scene(root, req)
    print("SYNTHETIC", report, flush=True)
    assert {item["object"] for item in report["new"]} == {"part_moved"}
    assert {item["object"] for item in report["removed"]} == {"part_moved"}
    assert report["unchanged"]["area_mm2"] > 0 and not report["clean"]
    assert abs(report["new"][0]["center"][0] - 1.5) < .02
    assert abs(report["removed"][0]["center"][0] - .4) < .02
    assert not [v.name for v in set(bpy.data.user_map()) - original if v.name != "Render Result"]
    image = _load_rgba_topdown(root / report["views"][0]["image"])
    assert np.any((image[:, :, 0] > .85) & (image[:, :, 2] < .2))
    assert np.any((image[:, :, 2] > .85) & (image[:, :, 0] < .2))
    ordinary = expose_scene(root, params)
    assert "包含正常開口" in str(ordinary["warnings"])
    assert root / "old.blend" in job_paths(root, req)[0]


def truck(root):
    params = dict(op="expose", outer=["collection:車身", "collection:輪子", "collection:車艙",
                                    "collection:後照鏡和雨刷"],
                  inner=["車身_dark*"], views=["low_back_left"], size=[640, 480])
    for version, old, kind in [(16, 15, "removed"), (15, 16, "new"), (15, 15, None)]:
        bpy.ops.wm.open_mainfile(filepath=str(root / f"v{version}_cybertruck.blend"),
                                 load_ui=False, use_scripts=False)
        result = expose_scene(root, dict(params, baseline=f"v{old}_cybertruck.blend"))
        print("TRUCK", version, old, result.get("new"), result.get("removed"), flush=True)
        assert not result["incomplete"]
        if kind is None:
            assert result["new"] == result["removed"] == [] and result["clean"]
            continue
        def corner(spot):
            x0, y0, x1, y1 = spot["pixel_bbox"]
            return (spot["object"] == "車身_dark_4" and spot["area_mm2"] > 0
                    and len(spot["center"]) == 3 and x0 - 6 <= 555 <= x1 + 6
                    and y0 - 6 <= 292 <= y1 + 6 and x1 - x0 < 70)
        assert any(corner(spot) for spot in result[kind]), result[kind]


if __name__ == "__main__":
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use a disposable factory-startup background instance")
    with TemporaryDirectory() as folder:
        synthetic(Path(folder).resolve())
    if "--" in sys.argv:
        truck(Path(sys.argv[sys.argv.index("--") + 1]).resolve())
    print("PLUS_EXPOSE_BASELINE_SMOKE OK")
