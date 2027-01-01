"""Run in background Blender with --factory-startup --offline-mode --python-exit-code 1."""

import json
from pathlib import Path
import sys

import bpy


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src/blender_mcp"))
    import plus_quality

    def quality(**options):
        result = plus_quality.run(root, {"op": "quality", **options})
        json.dumps(result, allow_nan=False)
        return result

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.mesh.primitive_cube_add()
    a = bpy.context.object
    a.name = "Body A"
    material = bpy.data.materials.new("Body")
    a.data.materials.append(material)
    b = a.copy()
    b.data = a.data.copy()
    b.name = "Body B"
    collection = bpy.data.collections.new("Parts")
    bpy.context.scene.collection.children.link(collection)
    collection.objects.link(b)
    b.location.x = 3
    bpy.context.view_layer.update()
    good = quality()
    assert good["clean"] and good["complete"] and not good["truncated"], good
    assert not good["issues"] and good["counts"]["checked_pairs"] == 1, good
    assert quality(objects=["collection:Parts"])["counts"]["matched_objects"] == 1
    assert quality(objects=[a.name], symmetry_axis="X")["clean"]
    off_center = quality(objects=[b.name], symmetry_axis="X")
    assert off_center["issues"][0]["code"] == "asymmetric_vertices", off_center
    a.location.x = -3
    bpy.context.view_layer.update()
    assert quality(symmetry_axis="X")["clean"]
    a.location.x = -3.001
    bpy.context.view_layer.update()
    assert not quality(symmetry_axis="X")["clean"]
    assert quality(symmetry_axis="X", symmetry_tolerance_mm=2)["clean"]
    a.location.x = 0
    bpy.context.view_layer.update()
    before = (bpy.context.scene.frame_current, bpy.context.active_object, len(bpy.data.meshes))

    b.location.x = 1
    bpy.context.view_layer.update()
    assert {issue["code"] for issue in quality(objects=["Body *"])["issues"]} == {"object_intersection"}
    b.location.x = 0
    b.scale *= 0.5
    bpy.context.view_layer.update()
    assert {issue["code"] for issue in quality()["issues"]} == {"object_containment"}

    texture = material.node_tree.nodes.new("ShaderNodeTexImage")
    texture.image = bpy.data.images.new("Missing image", 1, 1)
    texture.image.source = "FILE"
    texture.image.filepath = "//plus_quality_smoke_missing_095188.png"
    b.data.uv_layers.remove(b.data.uv_layers.active)
    for polygon in b.data.polygons:
        polygon.flip()
    b.data.update()
    bpy.context.view_layer.update()
    bad = quality(objects=[b.name])
    assert {issue["code"] for issue in bad["issues"]} >= {
        "no_uv_layer", "missing_texture", "negative_signed_volume"
    }, bad
    assert bad["complete"] and not bad["clean"], bad
    limited = quality(objects=[b.name], limit=1)
    assert limited["truncated"] and len(limited["issues"]) == 1 and not limited["clean"], limited
    unmatched = quality(objects=[a.name, "missing"])
    assert unmatched["unmatched"] == ["missing"] and not unmatched["complete"] and not unmatched["clean"]
    assert before == (bpy.context.scene.frame_current, bpy.context.active_object, len(bpy.data.meshes))

    mesh = bpy.data.meshes.new("Faults")
    mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 0, 0), (0, 0, 1)],
                     [], [(0, 1, 2), (0, 1, 2), (0, 3, 4), (0, 1, 3)])
    mesh.uv_layers.new(do_init=False)
    faults = bpy.data.objects.new("Faults", mesh)
    bpy.context.scene.collection.objects.link(faults)
    bpy.context.view_layer.update()
    bad = quality(objects=[faults.name])
    assert {issue["code"] for issue in bad["issues"]} >= {
        "duplicate_faces", "duplicate_vertices", "non_manifold_edges", "no_material",
        "inconsistent_normal_edges", "degenerate_uv_triangles", "degenerate_triangles",
    }, bad
    incomplete = quality(objects=[a.name, b.name, faults.name])
    assert not incomplete["complete"] and not incomplete["clean"], incomplete
    assert incomplete["counts"]["checked_pairs"] < incomplete["counts"]["total_pairs"], incomplete

    plus_quality._MAX_MESH_ELEMENTS = 1
    bounded = quality(objects=[a.name])
    assert bounded["truncated"] and not bounded["complete"] and not bounded["clean"], bounded
    assert bounded["issues"][0]["code"] == "mesh_element_limit", bounded
    print(f"plus_quality_smoke passed on Blender {bpy.app.version_string}")


if __name__ == "__main__":
    assert bpy.app.background
    main()
