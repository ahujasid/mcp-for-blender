"""Read-only, current-frame mesh diagnostics. Loaded inside Blender."""

import math
import os
from itertools import combinations, islice

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_line_line
from mathutils.kdtree import KDTree

_CHECKS = ("measure", "collision", "geometry", "clearance", "materials")


def _materials(obj, mesh):
    issues = []
    slots = obj.material_slots
    if not slots:
        issues.append("no_material")
    if not mesh.uv_layers:
        issues.append("no_uv_layer")
    if slots and any(face.material_index >= len(slots) for face in mesh.polygons):
        issues.append("invalid_material_index")
    seen = set()

    def visit(tree):
        if not tree or tree in seen:
            return
        seen.add(tree)
        for node in tree.nodes:
            if len(issues) >= 11:
                break
            if node.type == "GROUP":
                visit(node.node_tree)
            elif node.type == "UVMAP" and node.uv_map and node.uv_map not in mesh.uv_layers:
                issues.append("missing_uv:" + node.uv_map)
            elif node.type in {"TEX_IMAGE", "TEX_ENVIRONMENT"}:
                image = node.image
                if not image:
                    issues.append("empty_texture:" + node.name)
                elif image.source in {"FILE", "MOVIE"} and not image.packed_files:
                    path = bpy.path.abspath(image.filepath, library=image.library)
                    if not os.path.isfile(path):
                        issues.append("missing_texture:" + image.name)

    for i, slot in enumerate(slots):
        if len(issues) >= 11:
            break
        if slot.material:
            visit(slot.material.node_tree)
        else:
            issues.append(f"empty_slot:{i}")
    return {"slots": len(slots), "uv_layers": len(mesh.uv_layers),
            "issues": issues[:10], "truncated": len(issues) > 10}


def _topology(mesh, points, triangles):
    faces = set()
    duplicates = 0
    edges = {tuple(sorted(e.vertices)): [] for e in mesh.edges}
    for polygon in mesh.polygons:
        vertices = list(polygon.vertices)
        key = tuple(sorted(tuple(points[i]) for i in vertices))
        duplicates += key in faces
        faces.add(key)
        for i, j in zip(vertices, vertices[1:] + vertices[:1]):
            edges.setdefault((min(i, j), max(i, j)), []).append(i < j)
    non_manifold = sum(len(s) != 2 for s in edges.values())
    inconsistent = sum(len(s) == 2 and s[0] == s[1] for s in edges.values())
    origin = points[0]
    volume6 = 0.0
    degenerate = 0
    for i, j, k in triangles:
        normal = (points[j] - points[i]).cross(points[k] - points[i])
        degenerate += normal.length_squared == 0
        volume6 += (points[i] - origin).dot(normal)
    closed = bool(triangles) and not (non_manifold or duplicates or degenerate)
    return {
        "vertices": len(points), "faces": len(mesh.polygons),
        "duplicate_faces": duplicates, "degenerate_triangles": degenerate,
        "non_manifold_edges": non_manifold,
        "boundary_edges": sum(len(s) == 1 for s in edges.values()),
        "loose_edges": sum(not s for s in edges.values()),
        "inconsistent_normal_edges": inconsistent, "closed": closed,
        "negative_signed_volume": volume6 < 0 if closed and not inconsistent else None,
    }


class _Surface:
    def __init__(self, points, triangles, closed):
        self.points = points
        self.triangles = triangles
        self.closed = closed
        self.tree = BVHTree.FromPolygons(points, triangles, all_triangles=True)
        edges = set()
        parent = {}

        def root(i):
            parent.setdefault(i, i)
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for a, b, c in triangles:
            for i, j in ((a, b), (b, c), (c, a)):
                edges.add((min(i, j), max(i, j)))
                parent[root(i)] = root(j)
        self.vertices = [points[i] for i in parent]
        self.samples = [points[i] for i in parent if root(i) == i]
        self.edges = [(points[i], points[j]) for i, j in edges]

    def inside(self, point):
        """Majority ray parity for closed shells, with a bounded crossing count."""
        votes = 0
        for xyz in ((1, .137, .283), (.251, 1, .347), (.419, .113, 1)):
            direction = Vector(xyz).normalized()
            p = point
            for count in range(128):
                hit = self.tree.ray_cast(p, direction)[0]
                if hit is None:
                    votes += count % 2
                    break
                p = hit + direction * (max(hit.length, (hit - p).length, 1e-6) * 1e-6)
            else:
                return None
        return votes >= 2

    def overlaps(self, other):
        # BVHTree.overlap allocates a Python tuple per hit. Cap that allocation
        # for pathological meshes with many coincident faces.
        batch = max(1, 250000 // len(other.triangles))
        if len(self.triangles) <= batch:
            return bool(self.tree.overlap(other.tree))
        for i in range(0, len(self.triangles), batch):
            group = self.triangles[i:i + batch]
            vertices = [self.points[j] for triangle in group for j in triangle]
            indices = [(j, j + 1, j + 2) for j in range(0, len(vertices), 3)]
            tree = BVHTree.FromPolygons(vertices, indices, all_triangles=True)
            if tree.overlap(other.tree):
                return True
        return False


def _gap(a, b):
    """Vertex/face minima plus interior edge/edge minima on triangulated surfaces."""
    best = min(y.tree.find_nearest(p)[3] for x, y in ((a, b), (b, a)) for p in x.vertices)
    if not best:
        return 0.
    index = KDTree(len(b.edges))
    radius = 0.
    for i, (p, q) in enumerate(b.edges):
        index.insert((p + q) * .5, i)
        radius = max(radius, (p - q).length * .5)
    index.balance()
    budget = 250000
    for p, q in a.edges:
        u = q - p
        # Any closer segment must have its midpoint within this radius.
        nearby = index.find_range((p + q) * .5, best + radius + u.length * .5)
        budget -= len(nearby)
        if budget < 0:
            return None
        for _, i, _ in nearby:
            r, s = b.edges[i]
            pair = intersect_line_line(p, q, r, s)
            if pair:
                x, y = pair
                v = s - r
                if 0 <= (x - p).dot(u) <= u.length_squared and 0 <= (y - r).dot(v) <= v.length_squared:
                    best = min(best, (x - y).length)
    return best


def _pair(a, b, scale, threshold, distance):
    if not a or not b:
        return {"collision": None, "surface_gap_mm": None, "clearance_ok": None,
                "reason": "surface_unavailable"}
    overlap = a.overlaps(b)
    gap = 0. if overlap else _gap(a, b) if distance else None
    contained = False
    if not overlap and gap != 0:
        for x, y in ((a, b), (b, a)):
            if y.closed:
                results = [y.inside(p) for p in x.samples[:32]]
                if any(results):
                    contained = True
                    break
                if None in results or len(x.samples) > 32:
                    contained = None
    collision = overlap or gap == 0 or contained
    mm = gap * scale if gap is not None else None
    row = {"collision": collision, "containment": contained,
           "surface_gap_mm": round(mm, 6) if mm is not None else None,
           "clearance_ok": False if collision else (
               mm >= threshold if mm is not None and collision is False else None)}
    if distance and gap is None:
        row["reason"] = "edge_pair_limit"
    elif contained is None:
        row["reason"] = "containment_limit"
    return row


def inspect_scene(request: dict) -> dict:
    """Measure evaluated world meshes; motion offsets translate the first mesh only."""
    checks = request.get("checks", list(_CHECKS))
    if not isinstance(checks, list) or not checks or any(c not in _CHECKS for c in checks):
        raise ValueError(f"checks must be a nonempty subset of {_CHECKS}")
    limit = request.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    threshold = request.get("clearance_mm", 10)
    if type(threshold) not in (int, float) or not math.isfinite(threshold) or threshold < 0:
        raise ValueError("clearance_mm must be finite and nonnegative")
    scene = bpy.context.scene
    scale = scene.unit_settings.scale_length * 1000
    offsets = request.get("motion_offsets_mm", [])
    if not isinstance(offsets, list) or len(offsets) > 32 or any(
        not isinstance(v, list) or len(v) != 3 or
        any(type(n) not in (int, float) or not math.isfinite(n) for n in v) for v in offsets
    ):
        raise ValueError("motion_offsets_mm accepts up to 32 XYZ triples")
    names = request.get("objects")
    if names is None or names == []:
        names = [o.name for o in scene.objects if o.type == "MESH"]
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        raise ValueError("objects must be a list of names")
    names = list(dict.fromkeys(names))
    pair_checks = bool(set(checks) & {"collision", "measure", "clearance"} or offsets)
    result = {"mm_per_unit": scale, "objects": [], "pairs": [], "clearance_mm": threshold,
              "truncated": len(names) > limit}
    graph = bpy.context.evaluated_depsgraph_get()
    surfaces = {}
    for name in names[:limit]:
        row = {"name": name[:256]}
        result["objects"].append(row)
        obj = scene.objects.get(name)
        if not obj or obj.type != "MESH":
            row["error"] = "missing_or_non_mesh"
            continue
        evaluated = obj.evaluated_get(graph)
        mesh = evaluated.data
        if "materials" in checks:
            row["materials"] = _materials(evaluated, mesh)
        if not mesh.vertices:
            row["error"] = "empty_mesh"
            continue
        if not (pair_checks or "geometry" in checks):
            continue
        world = evaluated.matrix_world
        points = [world @ v.co for v in mesh.vertices]
        if not all(math.isfinite(n) for p in points for n in p):
            row["error"] = "nonfinite_coordinates"
            continue
        if "measure" in checks:
            row["dimensions_mm"] = [
                round((max(p[i] for p in points) - min(p[i] for p in points)) * scale, 6)
                for i in range(3)
            ]
        if not ("geometry" in checks or pair_checks and len(names) > 1):
            continue
        triangles = [tuple(t.vertices) for t in mesh.loop_triangles]
        stats = _topology(mesh, points, triangles)
        if "geometry" in checks:
            row["geometry"] = stats
        if pair_checks:
            surfaces[name] = None
            if not triangles or stats["degenerate_triangles"] or len(triangles) > 50000:
                row["surface_error"] = "empty_degenerate_or_over_50000_triangles"
            else:
                surfaces[name] = _Surface(points, triangles, stats["closed"])

    distance = "measure" in checks or "clearance" in checks or bool(offsets)
    pairs = list(islice(combinations(surfaces, 2), limit + 1))
    result["truncated"] |= len(pairs) > limit
    for left, right in pairs[:limit]:
        a, b = surfaces[left], surfaces[right]
        row = {"objects": [left, right], **_pair(a, b, scale, threshold, distance)}
        if offsets and left == names[0] and a and b:
            row["motion"] = []
            for offset in offsets:
                shift = Vector(offset) / scale
                moved = _Surface([p + shift for p in a.points], a.triangles, a.closed)
                row["motion"].append({"offset_mm": offset, **_pair(moved, b, scale, threshold, True)})
        result["pairs"].append(row)
    return result
