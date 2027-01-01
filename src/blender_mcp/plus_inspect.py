"""Read-only, current-frame mesh diagnostics. Loaded inside Blender."""

from fnmatch import fnmatchcase
from itertools import combinations
import math
import os

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_line_line
from mathutils.kdtree import KDTree

_CHECKS = ("measure", "collision", "geometry", "clearance", "materials")


def resolve_mesh_objects(scene, selectors, *, allow_all: bool = False) -> tuple[list[str], list[str]]:
    """Expand exact names, wildcards (*, ?, [) and collection:<name> selectors to scene mesh names."""
    if selectors is None or selectors == []:
        if allow_all:
            return [o.name for o in scene.objects if o.type == "MESH"], []
        raise ValueError("objects must be a non-empty list of selectors")
    if not isinstance(selectors, list) or not all(isinstance(n, str) and n.strip() for n in selectors):
        raise ValueError("objects must be a list of non-empty selector strings")

    matched: list[str] = []
    unmatched: list[str] = []
    mesh_objects = sorted((o for o in scene.objects if o.type == "MESH"), key=lambda o: o.name)

    for sel in selectors:
        if sel in scene.objects:
            obj = scene.objects[sel]
            if obj.type == "MESH":
                matched.append(obj.name)
            else:
                unmatched.append(sel)
            continue

        if sel.startswith("collection:"):
            cname = sel[len("collection:"):]
            if not cname:
                raise ValueError("collection: selector requires a collection name")
            cols = []
            collections = scene.collection.children_recursive
            exact_col = next((c for c in collections if c.name == cname), None)
            if exact_col is not None:
                cols = [exact_col]
            elif any(ch in cname for ch in "*?["):
                cols = [
                    c for c in sorted(collections, key=lambda c: c.name)
                    if fnmatchcase(c.name, cname)
                ]
            found = sorted({
                o.name for col in cols for o in col.all_objects
                if o.name in scene.objects and o.type == "MESH"
            })
            if found:
                matched.extend(found)
            else:
                unmatched.append(sel)
            continue

        if any(ch in sel for ch in "*?["):
            found = [o.name for o in mesh_objects if fnmatchcase(o.name, sel)]
            if found:
                matched.extend(found)
            else:
                unmatched.append(sel)
            continue

        unmatched.append(sel)

    dedup_matched = list(dict.fromkeys(matched))
    matched_set = set(dedup_matched)
    dedup_unmatched = [u for u in dict.fromkeys(unmatched) if u not in matched_set]
    return dedup_matched, dedup_unmatched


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
        self.aabb_min = (
            min(p.x for p in points),
            min(p.y for p in points),
            min(p.z for p in points),
        )
        self.aabb_max = (
            max(p.x for p in points),
            max(p.y for p in points),
            max(p.z for p in points),
        )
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


def _aabb_gap(a: _Surface | None, b: _Surface | None) -> float:
    if a is None or b is None:
        return float("inf")
    sq = 0.0
    for i in range(3):
        if a.aabb_max[i] < b.aabb_min[i]:
            d = b.aabb_min[i] - a.aabb_max[i]
            sq += d * d
        elif b.aabb_max[i] < a.aabb_min[i]:
            d = a.aabb_min[i] - b.aabb_max[i]
            sq += d * d
    return math.sqrt(sq)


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
    if not distance and _aabb_gap(a, b) > 0.0:
        return {"collision": False, "containment": False, "surface_gap_mm": None, "clearance_ok": None}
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
    """Measure evaluated world meshes; supports wildcards, collection: and two-group against comparisons."""
    checks = request.get("checks", list(_CHECKS))
    if not isinstance(checks, list) or not checks or any(c not in _CHECKS for c in checks):
        raise ValueError(f"checks must be a nonempty subset of {_CHECKS}")
    limit = request.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be 1..500")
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

    objects_sel = request.get("objects")
    against_sel = request.get("against") if "against" in request else request.get("other_objects")
    if "groups" in request and request["groups"] is not None:
        if objects_sel is not None or against_sel is not None:
            raise ValueError("Specify either objects (+ optional against) or groups, not both")
        groups = request["groups"]
        if not isinstance(groups, list) or len(groups) != 2:
            raise ValueError("groups must be a 2-element list [group_a, group_b]")
        objects_sel, against_sel = groups[0], groups[1]

    two_group = against_sel is not None
    if two_group:
        group_a, un_a = resolve_mesh_objects(scene, objects_sel, allow_all=False)
        group_b, un_b = resolve_mesh_objects(scene, against_sel, allow_all=False)
        unmatched = list(dict.fromkeys(un_a + un_b))
        matched_names = list(dict.fromkeys(group_a + group_b))
        eval_limit = max(limit, 250)
    else:
        group_a, unmatched = resolve_mesh_objects(scene, objects_sel, allow_all=True)
        group_b = []
        matched_names = group_a
        eval_limit = limit

    all_display = matched_names + [u for u in unmatched if u not in set(matched_names)]
    pair_checks = bool(set(checks) & {"collision", "measure", "clearance"} or offsets)
    result: dict = {
        "mm_per_unit": scale,
        "objects": [],
        "pairs": [],
        "clearance_mm": threshold,
        "truncated": len(all_display) > limit,
    }
    if two_group:
        result["groups"] = {"objects": group_a, "against": group_b}
    if unmatched:
        result["unmatched"] = unmatched

    graph = bpy.context.evaluated_depsgraph_get()
    surfaces: dict[str, _Surface | None] = {}
    need_multi = len(matched_names) > 1

    to_process = list(dict.fromkeys(all_display[:limit] + (matched_names[:eval_limit] if two_group else [])))
    if two_group and len(matched_names) > eval_limit:
        result["truncated"] = True

    for idx, name in enumerate(to_process):
        include_row = idx < limit
        row = {"name": name[:256]}
        if include_row:
            result["objects"].append(row)
        obj = scene.objects.get(name)
        if not obj or obj.type != "MESH":
            row["error"] = "missing_or_non_mesh"
            continue
        evaluated = obj.evaluated_get(graph)
        mesh = evaluated.data
        if include_row and "materials" in checks:
            row["materials"] = _materials(evaluated, mesh)
        if not mesh.vertices:
            row["error"] = "empty_mesh"
            continue
        if not (pair_checks or (include_row and "geometry" in checks)):
            continue
        world = evaluated.matrix_world
        points = [world @ v.co for v in mesh.vertices]
        if not all(math.isfinite(n) for p in points for n in p):
            row["error"] = "nonfinite_coordinates"
            continue
        if include_row and "measure" in checks:
            row["dimensions_mm"] = [
                round((max(p[i] for p in points) - min(p[i] for p in points)) * scale, 6)
                for i in range(3)
            ]
        if not ((include_row and "geometry" in checks) or (pair_checks and need_multi)):
            continue
        triangles = [tuple(t.vertices) for t in mesh.loop_triangles]
        stats = _topology(mesh, points, triangles)
        if include_row and "geometry" in checks:
            row["geometry"] = stats
        if pair_checks and need_multi:
            surfaces[name] = None
            if not triangles or stats["degenerate_triangles"] or len(triangles) > 50000:
                row["surface_error"] = "empty_degenerate_or_over_50000_triangles"
            else:
                surfaces[name] = _Surface(points, triangles, stats["closed"])

    if not pair_checks or not need_multi:
        return result

    distance = "measure" in checks or "clearance" in checks or bool(offsets)
    if two_group:
        seen_keys: set[frozenset[str]] = set()
        candidates: list[tuple[str, str]] = []
        for left in group_a:
            if left not in surfaces:
                continue
            for right in group_b:
                if right not in surfaces or left == right:
                    continue
                pair_key = frozenset((left, right))
                if pair_key in seen_keys:
                    continue
                seen_keys.add(pair_key)
                candidates.append((left, right))
        result["total_pairs"] = len(candidates)
    else:
        candidates = list(combinations(surfaces, 2))

    result["truncated"] |= len(candidates) > limit

    if len(candidates) <= limit and not two_group:
        ordered_candidates = candidates
    else:
        ordered_candidates = sorted(
            candidates,
            key=lambda pair: _aabb_gap(surfaces.get(pair[0]), surfaces.get(pair[1])),
        )

    evaluated_rows: list[dict] = []
    gap_cutoff = float("inf")
    group_a_set = set(group_a)

    for left, right in ordered_candidates:
        a, b = surfaces[left], surfaces[right]
        lower_bound = _aabb_gap(a, b)
        if (len(evaluated_rows) >= limit and not offsets
                and lower_bound > 0.0 and lower_bound > gap_cutoff):
            break
        row = {"objects": [left, right], **_pair(a, b, scale, threshold, distance)}
        if offsets and a and b and (left in group_a_set if two_group else left == group_a[0]):
            row["motion"] = []
            for offset in offsets:
                shift = Vector(offset) / scale
                moved = _Surface([p + shift for p in a.points], a.triangles, a.closed)
                row["motion"].append({"offset_mm": offset, **_pair(moved, b, scale, threshold, True)})
        evaluated_rows.append(row)
        if len(evaluated_rows) >= limit and distance and not offsets:
            finite_gaps = sorted(
                (0.0 if r.get("collision") else (r["surface_gap_mm"] / scale))
                for r in evaluated_rows
                if r.get("collision") or r.get("surface_gap_mm") is not None
            )
            if len(finite_gaps) >= limit:
                gap_cutoff = finite_gaps[limit - 1]

    if two_group or len(candidates) > limit:
        evaluated_rows.sort(
            key=lambda r: (
                0 if r.get("collision") is True else (1 if r.get("clearance_ok") is False else 2),
                r["surface_gap_mm"] if r.get("surface_gap_mm") is not None else float("inf"),
            )
        )
    result["pairs"] = evaluated_rows[:limit]
    return result
