"""Run in background Blender with --factory-startup --offline-mode --python-exit-code 1."""

import json
from pathlib import Path
import runpy

import bpy


def main():
    source = Path(__file__).resolve().parents[1] / "src/blender_mcp/plus_inspect.py"
    inspect = runpy.run_path(str(source))["inspect_scene"]
    scene = bpy.context.scene
    scene.unit_settings.scale_length = .001
    a = scene.objects["Cube"]
    b = a.copy()
    scene.collection.objects.link(b)
    b.location.x = 3
    mat = bpy.data.materials.new("Test")
    if not mat.node_tree:
        mat.use_nodes = True
    node = mat.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = bpy.data.images.new("Broken", 1, 1)
    node.image.source = "FILE"
    node.image.filepath = "//no_such_image_345235.png"
    a.data.materials.append(mat)
    a.data.uv_layers.remove(a.data.uv_layers.active)
    bpy.context.view_layer.update()
    names = [a.name, b.name]
    before = (scene.frame_current, bpy.context.active_object, tuple(a.location), len(bpy.data.meshes))
    result = inspect({"objects": names, "clearance_mm": .5,
                      "motion_offsets_mm": [[.75, 0, 0], [1.5, 0, 0]]})
    print(json.dumps(result, allow_nan=False))
    row = result["objects"][0]
    assert row["dimensions_mm"] == [2., 2., 2.]
    assert row["geometry"]["closed"]
    assert set(row["materials"]["issues"]) >= {"no_uv_layer", "missing_texture:Broken"}
    pair = result["pairs"][0]
    assert pair["surface_gap_mm"] == 1 and pair["clearance_ok"]
    assert pair["motion"][0]["surface_gap_mm"] == .25
    assert pair["motion"][0]["clearance_ok"] is False
    assert pair["motion"][1]["collision"]
    assert before == (scene.frame_current, bpy.context.active_object, tuple(a.location), len(bpy.data.meshes))
    assert inspect({"objects": names, "limit": 1})["truncated"]
    b.location.x = 0
    b.scale *= .5
    pair = inspect({"objects": names})["pairs"][0]
    assert pair["containment"] and pair["collision"] and pair["surface_gap_mm"] == .5, pair
    b.location.x = 4
    array = a.modifiers.new("Test", "ARRAY")
    array.count = 2
    result = inspect({"objects": names})
    assert result["objects"][0]["dimensions_mm"][0] == 4
    assert result["pairs"][0]["surface_gap_mm"] == .5
    mesh = bpy.data.meshes.new("Test")
    mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)] * 2)
    bad = bpy.data.objects.new("Bad", mesh)
    scene.collection.objects.link(bad)
    stats = inspect({"objects": [bad.name], "checks": ["geometry"]})["objects"][0]["geometry"]
    assert stats["duplicate_faces"] == 1 and stats["inconsistent_normal_edges"] == 3
    bpy.ops.mesh.primitive_uv_sphere_add()
    sphere = bpy.context.object
    second = sphere.copy()
    scene.collection.objects.link(second)
    second.location.x = 1
    pair = inspect({"objects": [sphere.name, second.name], "checks": ["collision"]})
    assert pair["pairs"][0]["collision"]

    # Wildcard and collection: selectors with two-group cross-only comparison.
    col = bpy.data.collections.new("輪子")
    scene.collection.children.link(col)
    dark0 = a.copy()
    dark0.data = a.data.copy()
    dark0.modifiers.clear()
    dark0.name = "車身_dark_0"
    dark0.location = (10, 0, 0)
    scene.collection.objects.link(dark0)
    dark1 = dark0.copy()
    dark1.name = "車身_dark_1"
    dark1.location = (20, 0, 0)
    scene.collection.objects.link(dark1)

    wheels = []
    for idx, x_pos in enumerate((10.5, 30.0, 40.0)):
        w = dark0.copy()
        w.name = f"輪_{idx}"
        w.location = (x_pos, 0, 0)
        col.objects.link(w)
        wheels.append(w)
    bpy.context.view_layer.update()

    cross = inspect({
        "objects": ["車身_dark*"],
        "against": ["collection:輪子"],
        "checks": ["collision", "clearance"],
        "clearance_mm": 0.5,
    })
    assert cross["groups"] == {
        "objects": ["車身_dark_0", "車身_dark_1"],
        "against": ["輪_0", "輪_1", "輪_2"],
    }, cross["groups"]
    assert cross["total_pairs"] == 6, cross
    assert len(cross["pairs"]) == 6
    # Closest pair (overlapping at x=10 vs 10.5 on size-2 cube) is ranked first.
    assert cross["pairs"][0]["objects"] == ["車身_dark_0", "輪_0"]
    assert cross["pairs"][0]["collision"] is True
    # No intra-group pairs like (車身_dark_0, 車身_dark_1) or (輪_1, 輪_2).
    for row_pair in cross["pairs"]:
        left_n, right_n = row_pair["objects"]
        assert left_n.startswith("車身_dark_") and right_n.startswith("輪_"), row_pair
    print("plus_inspect_smoke passed")


if __name__ == "__main__":
    assert bpy.app.background
    main()
