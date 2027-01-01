"""Read-only quality checks on the current frame's evaluated meshes."""

from itertools import combinations
import math
from pathlib import Path

import bpy
from mathutils.kdtree import KDTree

from plus_inspect import _Surface, _aabb_gap, _materials, _pair, _topology, resolve_mesh_objects


_MAX_OBJECTS = 250
_MAX_MESH_ELEMENTS = 500_000
_MAX_SURFACE_TRIANGLES = 50_000
_MAX_TRIANGLE_PAIRS = 25_000_000


def run(root: Path, request: dict) -> dict:
    """Check selected scene meshes and report findings and coverage separately."""
    limit = request.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be 1..500")

    scene = bpy.context.scene
    axis = request.get("symmetry_axis")
    tolerance = request.get("symmetry_tolerance_mm", 0.1)
    if axis is not None and axis not in ("X", "Y", "Z"):
        raise ValueError("symmetry_axis must be X, Y or Z")
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("symmetry_tolerance_mm must be finite and nonnegative")
    vertices = {}
    names, unmatched = resolve_mesh_objects(scene, request.get("objects"), allow_all=True)
    total_pairs = len(names) * (len(names) - 1) // 2
    issues = []
    issue_count = 0
    checked_objects = 0
    checked_pairs = 0
    complete = not unmatched
    truncated = len(names) > _MAX_OBJECTS

    def report(code, objects=(), *, count=None, detail=None):
        nonlocal issue_count
        issue_count += 1
        if len(issues) == limit:
            return
        row = {"code": code, "objects": list(objects)}
        if count is not None:
            row["count"] = count
        if detail is not None:
            row["detail"] = detail
        issues.append(row)

    if unmatched:
        report("unmatched_objects", count=len(unmatched))
        truncated |= len(unmatched) > limit
    if not names and not unmatched:
        report("no_mesh_objects")
    if len(names) > _MAX_OBJECTS:
        complete = False
        report("object_limit", count=len(names) - _MAX_OBJECTS)

    graph = bpy.context.evaluated_depsgraph_get()
    elements_left = _MAX_MESH_ELEMENTS
    surfaces = {}
    for name in names[:_MAX_OBJECTS]:
        evaluated = scene.objects[name].evaluated_get(graph)
        mesh = evaluated.data
        elements = len(mesh.vertices) + len(mesh.edges) + len(mesh.loops)
        if elements > elements_left:
            complete = False
            truncated = True
            report("mesh_element_limit", (name,), count=elements)
            continue
        elements_left -= elements
        checked_objects += 1

        material_info = _materials(evaluated, mesh)
        for finding in material_info["issues"]:
            code, _, detail = finding.partition(":")
            report(code, (name,), detail=detail or None)
        if material_info["truncated"]:
            complete = False
            truncated = True
            report("material_issue_limit", (name,))

        if not mesh.vertices:
            report("empty_mesh", (name,))
            complete = False
            continue
        points = [evaluated.matrix_world @ vertex.co for vertex in mesh.vertices]
        if not all(math.isfinite(n) for point in points for n in point):
            report("nonfinite_coordinates", (name,))
            complete = False
            continue
        if axis:
            vertices[name] = points
        triangles = [tuple(triangle.vertices) for triangle in mesh.loop_triangles]
        topology = _topology(mesh, points, triangles)
        for code in ("duplicate_faces", "degenerate_triangles", "non_manifold_edges",
                     "inconsistent_normal_edges", "negative_signed_volume"):
            if topology[code]:
                report(code, (name,), count=int(topology[code]))

        duplicate_vertices = len(points) - len({tuple(point) for point in points})
        if duplicate_vertices:
            report("duplicate_vertices", (name,), count=duplicate_vertices)
        used_vertices = {index for edge in mesh.edges for index in edge.vertices}
        if len(used_vertices) < len(points):
            report("loose_vertices", (name,), count=len(points) - len(used_vertices))

        active_uv = mesh.uv_layers.active
        if active_uv is not None:
            uv = [tuple(item.vector) for item in active_uv.uv]
            nonfinite = sum(not all(math.isfinite(n) for n in point) for point in uv)
            if nonfinite:
                report("nonfinite_uv_coordinates", (name,), count=nonfinite, detail=active_uv.name)
            else:
                degenerate = 0
                for triangle in mesh.loop_triangles:
                    (ax, ay), (bx, by), (cx, cy) = (uv[index] for index in triangle.loops)
                    degenerate += (bx - ax) * (cy - ay) == (by - ay) * (cx - ax)
                if degenerate:
                    report("degenerate_uv_triangles", (name,), count=degenerate, detail=active_uv.name)

        if not triangles:
            report("no_faces", (name,))
        elif len(names) > 1 and not topology["degenerate_triangles"]:
            if len(triangles) > _MAX_SURFACE_TRIANGLES:
                truncated = True
                report("surface_triangle_limit", (name,), count=len(triangles))
            else:
                surfaces[name] = _Surface(points, triangles, topology["closed"])

    # Search across the whole selection so separate left/right parts can match.
    if axis and vertices and complete:
        tree = KDTree(sum(map(len, vertices.values())))
        for points in vertices.values():
            for point in points:
                tree.insert(point, 0)
        tree.balance()
        component = "XYZ".index(axis)
        epsilon = tolerance / (scene.unit_settings.scale_length * 1000)
        for name, points in vertices.items():
            missing = 0
            for point in points:
                reflected = point.copy()
                reflected[component] *= -1
                if tree.find(reflected)[2] > epsilon:
                    missing += 1
            if missing:
                report("asymmetric_vertices", (name,), count=missing, detail=axis)

    triangle_pairs_left = _MAX_TRIANGLE_PAIRS
    for (left_name, left), (right_name, right) in combinations(surfaces.items(), 2):
        if _aabb_gap(left, right) > 0:
            checked_pairs += 1
            continue
        triangle_pairs = len(left.triangles) * len(right.triangles)
        if triangle_pairs > triangle_pairs_left:
            truncated = True
            continue
        triangle_pairs_left -= triangle_pairs
        pair = _pair(left, right, 1, 0, False)
        if pair["collision"] is None:
            continue
        checked_pairs += 1
        if pair["collision"]:
            report("object_containment" if pair["containment"] else "object_intersection",
                   (left_name, right_name))

    if checked_pairs != total_pairs:
        complete = False
        report("unchecked_pairs", count=total_pairs - checked_pairs)

    result = {
        "clean": complete and issue_count == 0,
        "complete": complete,
        "truncated": truncated or issue_count > len(issues),
        "issues": issues,
        "counts": {
            "matched_objects": len(names),
            "checked_objects": checked_objects,
            "checked_pairs": checked_pairs,
            "total_pairs": total_pairs,
            "issues": issue_count,
        },
    }
    if unmatched:
        result["unmatched"] = unmatched[:limit]
    return result
