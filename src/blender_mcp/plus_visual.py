"""Multi-view shell exposure (poke-through) diagnostics and comparison image builder."""
from __future__ import annotations

import json
import math
import sqlite3
import zlib
from pathlib import Path
import shutil
from contextlib import ExitStack, closing, contextmanager
from uuid import uuid4

import bpy
from mathutils import Matrix, Vector
import numpy as np

from plus_inspect import resolve_mesh_objects
from plus_ops import _new_output, _verified
from plus_shared import IMAGE_SUFFIXES, _PRESET_VIEWS, expose_filenames, inside

_PRESET_MAP = dict(_PRESET_VIEWS)


def _load_rgba_topdown(path: Path) -> np.ndarray:
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        w, h = image.size
        if w < 1 or h < 1 or len(image.pixels) != w * h * 4:
            raise ValueError(f"Unreadable image: {path.name}")
        buf = np.empty(w * h * 4, dtype=np.float32)
        image.pixels.foreach_get(buf)
        return buf.reshape(h, w, 4)[::-1].copy()
    finally:
        bpy.data.images.remove(image)


def _save_rgba_topdown(arr: np.ndarray, dest: Path) -> None:
    h, w, c = arr.shape
    if c != 4 or h < 1 or w < 1:
        raise ValueError("Expected HxWx4 RGBA array")
    dest.parent.mkdir(parents=True, exist_ok=True)
    suffix = dest.suffix.lower()
    fmt = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}.get(suffix)
    if not fmt:
        raise ValueError(f"Unsupported image format: {suffix}")
    clipped = np.clip(arr[::-1], 0.0, 1.0).astype(np.float32, copy=False)
    image = bpy.data.images.new("MCP output", width=w, height=h, alpha=True)
    try:
        image.pixels.foreach_set(clipped.ravel())
        image.file_format = fmt
        image.filepath_raw = str(dest)
        image.save()
    finally:
        bpy.data.images.remove(image)


def _bilinear_sample(src: np.ndarray, u: np.ndarray, v: np.ndarray,
                     bg=(0.06, 0.06, 0.07, 1.0)) -> np.ndarray:
    """Vectorized bilinear sampler for top-down HxWx4 float32 images."""
    sh, sw, _ = src.shape
    valid = (u >= 0.0) & (u <= sw - 1.0) & (v >= 0.0) & (v <= sh - 1.0)
    uc = np.clip(u, 0.0, max(0.0, sw - 1.0))
    vc = np.clip(v, 0.0, max(0.0, sh - 1.0))

    x0 = np.floor(uc).astype(np.int32)
    y0 = np.floor(vc).astype(np.int32)
    x1 = np.minimum(x0 + 1, sw - 1)
    y1 = np.minimum(y0 + 1, sh - 1)

    fx = (uc - x0)[..., None].astype(np.float32)
    fy = (vc - y0)[..., None].astype(np.float32)

    p00 = src[y0, x0]
    p10 = src[y0, x1]
    p01 = src[y1, x0]
    p11 = src[y1, x1]

    top = p00 * (1.0 - fx) + p10 * fx
    bot = p01 * (1.0 - fx) + p11 * fx
    sampled = top * (1.0 - fy) + bot * fy
    if not valid.all():
        bg_arr = np.array(bg, dtype=np.float32)
        sampled = np.where(valid[..., None], sampled, bg_arr)
    return sampled


def _resize_rgba(src: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    sh, sw, _ = src.shape
    if (sw, sh) == (target_w, target_h):
        return src
    xs = (np.arange(target_w, dtype=np.float32) + 0.5) * (sw / target_w) - 0.5
    ys = (np.arange(target_h, dtype=np.float32) + 0.5) * (sh / target_h) - 0.5
    grid_x, grid_y = np.meshgrid(np.clip(xs, 0.0, sw - 1.0), np.clip(ys, 0.0, sh - 1.0))
    return _bilinear_sample(src, grid_x, grid_y)


def _resolve_box(box, w: int, h: int, coord_space: str = "auto") -> tuple[int, int, int, int]:
    if (not isinstance(box, list) or len(box) != 4
            or any(type(n) not in (int, float) or not math.isfinite(n) for n in box)):
        raise ValueError("crop box must be [x0, y0, x1, y1]")
    x0, y0, x1, y1 = map(float, box)
    use_norm = coord_space == "normalized" or (
        coord_space == "auto" and all(0.0 <= v <= 1.0 for v in (x0, y0, x1, y1))
    )
    if use_norm:
        x0, x1 = x0 * w, x1 * w
        y0, y1 = y0 * h, y1 * h
    ix0, iy0 = max(0, int(math.floor(x0))), max(0, int(math.floor(y0)))
    ix1, iy1 = min(w, int(math.ceil(x1))), min(h, int(math.ceil(y1)))
    if ix1 - ix0 < 2 or iy1 - iy0 < 2:
        raise ValueError(f"Crop region is empty or smaller than 2x2 pixels: {box}")
    return ix0, iy0, ix1, iy1


def _resolve_points(pts, w: int, h: int, coord_space: str = "auto") -> tuple[np.ndarray, np.ndarray]:
    if (not isinstance(pts, list) or len(pts) != 2
            or any(not isinstance(p, list) or len(p) != 2
                   or any(type(n) not in (int, float) or not math.isfinite(n) for n in p)
                   for p in pts)):
        raise ValueError("Alignment points must be [[x1, y1], [x2, y2]]")
    flat = [float(pts[0][0]), float(pts[0][1]), float(pts[1][0]), float(pts[1][1])]
    use_norm = coord_space == "normalized" or (
        coord_space == "auto" and all(0.0 <= v <= 1.0 for v in flat)
    )
    if use_norm:
        p1 = np.array([flat[0] * w, flat[1] * h], dtype=np.float64)
        p2 = np.array([flat[2] * w, flat[3] * h], dtype=np.float64)
    else:
        p1 = np.array([flat[0], flat[1]], dtype=np.float64)
        p2 = np.array([flat[2], flat[3]], dtype=np.float64)
    if float(np.linalg.norm(p2 - p1)) < 1e-3:
        raise ValueError("Alignment landmark points must be distinct")
    return p1, p2


def _draw_grid(panel: np.ndarray, spec) -> dict:
    h, w, _ = panel.shape
    opacity = 0.42
    step = None
    divisions = None
    if spec is True:
        divisions = 8
    elif type(spec) is int:
        if spec < 2:
            raise ValueError("grid integer must be >= 2")
        if spec <= 24:
            divisions = spec
        else:
            step = spec
    elif isinstance(spec, dict):
        opacity = float(spec.get("opacity", 0.42))
        if not 0.0 < opacity <= 1.0:
            raise ValueError("grid.opacity must be in (0, 1]")
        if "step" in spec:
            step = int(spec["step"])
        else:
            divisions = int(spec.get("divisions", 8))
    else:
        raise ValueError("grid must be bool, integer, or {step|divisions, opacity}")

    if step is None:
        step = max(8, min(w, h) // max(2, divisions))
    if step < 4:
        raise ValueError("grid step must be >= 4 pixels")

    out = panel.copy()
    xs = list(range(step, w, step))
    ys = list(range(step, h, step))
    bright = np.array([0.15, 0.92, 1.0, 1.0], dtype=np.float32)
    shadow = np.array([0.02, 0.05, 0.08, 1.0], dtype=np.float32)

    for idx, x in enumerate(xs):
        alpha = min(1.0, opacity * (1.25 if (idx + 1) % 4 == 0 else 0.85))
        out[:, x, :3] = out[:, x, :3] * (1.0 - alpha) + bright[:3] * alpha
        if x + 1 < w:
            s_alpha = alpha * 0.45
            out[:, x + 1, :3] = out[:, x + 1, :3] * (1.0 - s_alpha) + shadow[:3] * s_alpha

    for idx, y in enumerate(ys):
        alpha = min(1.0, opacity * (1.25 if (idx + 1) % 4 == 0 else 0.85))
        out[y, :, :3] = out[y, :, :3] * (1.0 - alpha) + bright[:3] * alpha
        if y + 1 < h:
            s_alpha = alpha * 0.45
            out[y + 1, :, :3] = out[y + 1, :, :3] * (1.0 - s_alpha) + shadow[:3] * s_alpha

    return out, {"step_px": step, "lines_x": len(xs), "lines_y": len(ys)}


def compare_images(root: Path, request: dict) -> dict:
    """Build a side-by-side comparison image with optional 2-point alignment, crop and grid."""
    left_name = request.get("left") or request.get("before")
    right_name = request.get("right") or request.get("after")
    out_name = request.get("output")
    if not left_name or not right_name or not out_name:
        raise ValueError("compare requires left/right (or before/after) and output")
    out_suffix = Path(out_name).suffix.lower()
    if out_suffix not in IMAGE_SUFFIXES:
        raise ValueError("compare output must be a PNG, JPEG or WebP path")

    out_path = _new_output(root, out_name, out_suffix, request.get("_replacing", ()))
    left = _load_rgba_topdown(inside(root, left_name))
    right = _load_rgba_topdown(inside(root, right_name))

    coord_space = request.get("coord_space", "auto")
    if coord_space not in ("auto", "pixel", "normalized"):
        raise ValueError("coord_space must be 'auto', 'pixel' or 'normalized'")

    aligned_info = None
    align_spec = request.get("align")
    if align_spec is not None:
        if not isinstance(align_spec, dict):
            raise ValueError("align must be an object with left/right (or before/after) point pairs")
        l_pts = align_spec.get("left") or align_spec.get("before")
        r_pts = align_spec.get("right") or align_spec.get("after")
        if l_pts is None or r_pts is None:
            raise ValueError("align requires left and right 2-point lists")
        hl, wl = left.shape[:2]
        hr, wr = right.shape[:2]
        p1, p2 = _resolve_points(l_pts, wl, hl, align_spec.get("coord_space", coord_space))
        q1, q2 = _resolve_points(r_pts, wr, hr, align_spec.get("coord_space", coord_space))
        da = p2 - p1
        db = q2 - q1
        len_a = float(np.linalg.norm(da))
        len_b = float(np.linalg.norm(db))
        scale = len_a / len_b
        allow_rot = align_spec.get("rotate", True)
        if type(allow_rot) is not bool:
            raise ValueError("align.rotate must be true or false")
        dtheta = (math.atan2(db[1], db[0]) - math.atan2(da[1], da[0])) if allow_rot else 0.0
        scale_inv = len_b / len_a
        cos_t = math.cos(dtheta) * scale_inv
        sin_t = math.sin(dtheta) * scale_inv

        xs = np.arange(wl, dtype=np.float32) - float(p1[0])
        ys = np.arange(hl, dtype=np.float32) - float(p1[1])
        dx, dy = np.meshgrid(xs, ys)
        u = float(q1[0]) + cos_t * dx - sin_t * dy
        v = float(q1[1]) + sin_t * dx + cos_t * dy
        right = _bilinear_sample(right, u, v)
        aligned_info = {
            "scale": round(scale, 6),
            "rotation_deg": round(-math.degrees(dtheta), 4),
        }

    shared_crop = request.get("crop")
    l_crop = request.get("left_crop") if "left_crop" in request else request.get("before_crop", shared_crop)
    r_crop = request.get("right_crop") if "right_crop" in request else request.get("after_crop", shared_crop)
    cropped = False
    if aligned_info is not None and (l_crop is not None or r_crop is not None):
        box_spec = l_crop if l_crop is not None else r_crop
        x0, y0, x1, y1 = _resolve_box(box_spec, left.shape[1], left.shape[0], coord_space)
        left = left[y0:y1, x0:x1]
        right = right[y0:y1, x0:x1]
        cropped = True
    else:
        if l_crop is not None:
            x0, y0, x1, y1 = _resolve_box(l_crop, left.shape[1], left.shape[0], coord_space)
            left = left[y0:y1, x0:x1]
            cropped = True
        if r_crop is not None:
            x0, y0, x1, y1 = _resolve_box(r_crop, right.shape[1], right.shape[0], coord_space)
            right = right[y0:y1, x0:x1]
            cropped = True

    layout = request.get("layout", "horizontal")
    if layout not in ("horizontal", "vertical"):
        raise ValueError("layout must be 'horizontal' or 'vertical'")
    gap = request.get("gap", 4)
    if type(gap) is not int or not 0 <= gap <= 128:
        raise ValueError("gap must be an integer in 0..128")

    if layout == "horizontal":
        if left.shape[0] != right.shape[0]:
            target_h = min(4096, max(left.shape[0], right.shape[0]))
            if left.shape[0] != target_h:
                new_w = max(2, round(left.shape[1] * (target_h / left.shape[0])))
                left = _resize_rgba(left, new_w, target_h)
            if right.shape[0] != target_h:
                new_w = max(2, round(right.shape[1] * (target_h / right.shape[0])))
                right = _resize_rgba(right, new_w, target_h)
    else:
        if left.shape[1] != right.shape[1]:
            target_w = min(4096, max(left.shape[1], right.shape[1]))
            if left.shape[1] != target_w:
                new_h = max(2, round(left.shape[0] * (target_w / left.shape[1])))
                left = _resize_rgba(left, target_w, new_h)
            if right.shape[1] != target_w:
                new_h = max(2, round(right.shape[0] * (target_w / right.shape[1])))
                right = _resize_rgba(right, target_w, new_h)

    panels = [left, right]
    if request.get("include_overlay"):
        if left.shape == right.shape:
            blend = left * 0.5 + right * 0.5
            blend[:, :, 3] = 1.0
            panels.append(blend)

    grid_info = None
    grid_spec = request.get("grid", False)
    if grid_spec:
        styled = []
        for panel in panels:
            drawn, grid_info = _draw_grid(panel, grid_spec)
            styled.append(drawn)
        panels = styled

    divider_color = np.array([0.14, 0.14, 0.16, 1.0], dtype=np.float32)
    pieces = []
    for idx, panel in enumerate(panels):
        if idx > 0 and gap > 0:
            if layout == "horizontal":
                div = np.broadcast_to(divider_color, (panel.shape[0], gap, 4)).copy()
            else:
                div = np.broadcast_to(divider_color, (gap, panel.shape[1], 4)).copy()
            pieces.append(div)
        pieces.append(panel)

    canvas = np.concatenate(pieces, axis=1 if layout == "horizontal" else 0)
    _save_rgba_topdown(canvas, out_path)
    meta = _verified(root, out_path)
    meta["size"] = [int(canvas.shape[1]), int(canvas.shape[0])]
    meta["layout"] = layout
    meta["cropped"] = cropped
    meta["aligned"] = aligned_info if aligned_info is not None else False
    if grid_info is not None:
        meta["grid"] = grid_info
    return meta


def _camera_basis(offset_dir: Vector) -> tuple[Vector, Vector, Vector]:
    """Return (right, up, forward) unit vectors for a camera looking along -offset_dir."""
    forward = (-offset_dir).normalized()
    ref_up = Vector((0.0, 0.0, 1.0))
    if abs(forward.dot(ref_up)) > 0.98:
        ref_up = Vector((0.0, 1.0, 0.0)) if forward.z < 0 else Vector((0.0, -1.0, 0.0))
    right = forward.cross(ref_up).normalized()
    up = right.cross(forward).normalized()
    return right, up, forward


def _draw_callout_box(img: np.ndarray, x0: int, y0: int, x1: int, y1: int, pad: int = 7) -> None:
    """Draw a high-contrast 2px yellow-red callout frame around an exposed pixel cluster."""
    h, w, _ = img.shape
    bx0 = max(0, x0 - pad)
    by0 = max(0, y0 - pad)
    bx1 = min(w - 1, x1 + pad)
    by1 = min(h - 1, y1 + pad)
    border = np.array([1.0, 0.82, 0.08, 1.0], dtype=np.float32)
    for t in range(2):
        yt0 = min(h - 1, by0 + t)
        yb0 = max(0, by1 - t)
        xl0 = min(w - 1, bx0 + t)
        xr0 = max(0, bx1 - t)
        img[yt0, bx0:bx1 + 1] = border
        img[yb0, bx0:bx1 + 1] = border
        img[by0:by1 + 1, xl0] = border
        img[by0:by1 + 1, xr0] = border


def _cluster_pixels(coords_yx: list[tuple[int, int]], hits_xyz: list[Vector],
                    areas_mm2: list[float], cell: int = 12) -> list[dict]:
    """Group exposed pixels of an object into connected 2D screen regions for accurate spot locations."""
    buckets: dict[tuple[int, int], list[int]] = {}
    for idx, (py, px) in enumerate(coords_yx):
        buckets.setdefault((py // cell, px // cell), []).append(idx)

    parent = {k: k for k in buckets}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for cy, cx in list(buckets):
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                nb = (cy + dy, cx + dx)
                if nb in parent:
                    parent[find((cy, cx))] = find(nb)

    groups: dict[tuple[int, int], list[int]] = {}
    for key, indices in buckets.items():
        groups.setdefault(find(key), []).extend(indices)

    spots = []
    for indices in groups.values():
        pts = [hits_xyz[i] for i in indices]
        pxs = [coords_yx[i][1] for i in indices]
        pys = [coords_yx[i][0] for i in indices]
        cx = sum(p.x for p in pts) / len(pts)
        cy = sum(p.y for p in pts) / len(pts)
        cz = sum(p.z for p in pts) / len(pts)
        spots.append({
            "pixels": len(indices),
            "area_mm2": round(sum(areas_mm2[i] for i in indices), 3),
            "center": [round(cx, 4), round(cy, 4), round(cz, 4)],
            "bbox_min": [
                round(min(p.x for p in pts), 4),
                round(min(p.y for p in pts), 4),
                round(min(p.z for p in pts), 4),
            ],
            "bbox_max": [
                round(max(p.x for p in pts), 4),
                round(max(p.y for p in pts), 4),
                round(max(p.z for p in pts), 4),
            ],
            "pixel_bbox": [min(pxs), min(pys), max(pxs), max(pys)],
        })
    spots.sort(key=lambda s: s["area_mm2"], reverse=True)
    return spots


def _parse_views(scene, request: dict) -> list[dict]:
    front = request.get("front_axis", "-Y")
    axes = {"-Y": (1, 0), "+X": (0, 1), "+Y": (-1, 0), "-X": (0, -1)}
    if front not in axes:
        raise ValueError("front_axis must be -Y, +Y, +X or -X")

    def preset(vec):
        x, y, z = vec
        c, s = axes[front]
        return Vector((c*x - s*y, s*x + c*y, z))

    include_bottom = request.get("include_bottom", True)
    if type(include_bottom) is not bool:
        raise ValueError("include_bottom must be true or false")
    raw_views = request.get("views")
    if raw_views is None:
        return [
            {"name": name, "kind": "ortho_dir", "direction": preset(vec)}
            for name, vec in _PRESET_VIEWS
            if include_bottom or name != "bottom"
        ]
    if not isinstance(raw_views, list) or not (1 <= len(raw_views) <= 32):
        raise ValueError("views must be a list of 1..32 view presets or view specs")
    parsed = []
    for item in raw_views:
        if isinstance(item, str):
            if item in _PRESET_MAP:
                parsed.append({"name": item, "kind": "ortho_dir", "direction": preset(_PRESET_MAP[item])})
                continue
            cam_name = item[len("camera:"):] if item.startswith("camera:") else item
            cam_obj = scene.objects.get(cam_name)
            if cam_obj is not None and cam_obj.type == "CAMERA":
                parsed.append({"name": cam_name, "kind": "scene_cam", "camera": cam_obj})
                continue
            raise ValueError(f"Unknown view preset or camera: {item}")
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
            vname = item["name"].strip()
            if "direction" in item:
                vec = item["direction"]
                if not isinstance(vec, list) or len(vec) != 3 or Vector(vec).length < 1e-6:
                    raise ValueError(f"Invalid view direction for {vname}")
                parsed.append({"name": vname, "kind": "ortho_dir", "direction": Vector(vec)})
                continue
            if "eye" in item and "target" in item:
                eye, target = Vector(item["eye"]), Vector(item["target"])
                if (target - eye).length < 1e-6:
                    raise ValueError(f"eye and target coincide for {vname}")
                parsed.append({
                    "name": vname,
                    "kind": "persp" if item.get("lens") else "ortho_dir",
                    "direction": eye - target,
                    "eye": eye,
                    "target": target,
                    "lens": float(item.get("lens", 50.0)),
                })
                continue
        raise ValueError(f"Invalid view entry: {item!r}")
    return parsed


@contextmanager
def _baseline_scene(root, filename, scene_name):
    """Link for exact object names. Remove only IDs introduced by this load."""
    path = inside(root, filename, ".blend")
    if not path.is_file():
        raise FileNotFoundError(path)
    with ExitStack() as stack:
        # Blender refuses to link the open file. A sibling copy preserves // paths
        # and compares against the saved file even if the current scene has edits.
        if bpy.data.filepath and path.samefile(bpy.data.filepath):
            copy = path.with_name(f".expose-{uuid4().hex}.blend")
            stack.callback(copy.unlink, missing_ok=True)
            shutil.copyfile(path, copy)
            path = copy
        before = set(bpy.data.user_map())
        try:
            with bpy.data.libraries.load(str(path), link=True) as (src, dst):
                if scene_name not in src.scenes and len(src.scenes) != 1:
                    raise ValueError("Baseline must contain the active scene name or a single scene")
                dst.scenes = [scene_name] if scene_name in src.scenes else list(src.scenes)
        finally:
            added = set(bpy.data.user_map()) - before
            if added:
                stack.callback(bpy.data.batch_remove, added)
        if not dst.scenes[0]:
            raise ValueError("Could not link baseline scene")
        yield dst.scenes[0]


def _select(scene, request):
    groups, unmatched = {}, {}
    for key in ("inner", "outer", "exclude"):
        if key == "exclude" and not request.get(key):
            groups[key], unmatched[key] = [], []
        else:
            groups[key], unmatched[key] = resolve_mesh_objects(scene, request.get(key))
    excluded = set(groups["exclude"])
    inner = [n for n in groups["inner"] if n not in excluded]
    excluded.update(inner)
    outer = [n for n in groups["outer"] if n not in excluded]
    return inner, outer, unmatched


def _mask_material(stack):
    """Float EXR stores object ID, camera-space depth and incidence from the same render."""
    mat = bpy.data.materials.new("_mcp_expose_mask")
    stack.callback(bpy.data.materials.remove, mat, do_unlink=True)
    mat.use_nodes = True
    tree = mat.node_tree
    tree.nodes.clear()
    geom = tree.nodes.new("ShaderNodeNewGeometry")
    dot = tree.nodes.new("ShaderNodeVectorMath")
    dot.operation = "DOT_PRODUCT"
    obj = tree.nodes.new("ShaderNodeObjectInfo")
    cam = tree.nodes.new("ShaderNodeCameraData")
    rgb = tree.nodes.new("ShaderNodeCombineColor")
    emit = tree.nodes.new("ShaderNodeEmission")
    out = tree.nodes.new("ShaderNodeOutputMaterial")
    tree.links.new(geom.outputs["True Normal"], dot.inputs[0])
    tree.links.new(geom.outputs["Incoming"], dot.inputs[1])
    tree.links.new(obj.outputs["Object Index"], rgb.inputs["Red"])
    tree.links.new(cam.outputs["View Z Depth"], rgb.inputs["Green"])
    tree.links.new(dot.outputs["Value"], rgb.inputs["Blue"])
    tree.links.new(rgb.outputs["Color"], emit.inputs["Color"])
    tree.links.new(emit.outputs["Emission"], out.inputs["Surface"])
    return mat


def _mask_scene(stack, source, selection, ids, material, size, corners, skipped):
    # Isolate all render state, including layer exclusions, compositor and borders.
    # Never write to the source objects or their (possibly shared) material slots.
    scene = bpy.data.scenes.new("_mcp_expose")
    stack.callback(bpy.data.scenes.remove, scene)
    scene.frame_set(source.frame_current, subframe=source.frame_subframe)
    scene.view_layers[0].material_override = material
    r = scene.render
    r.engine = "CYCLES"
    r.resolution_x, r.resolution_y = size
    r.resolution_percentage = 100
    r.image_settings.file_format = "OPEN_EXR"
    r.image_settings.color_depth = "32"
    r.image_settings.color_mode = "RGBA"
    r.film_transparent = True
    r.use_compositing = r.use_sequencer = False
    scene.cycles.device = "CPU"
    scene.cycles.samples = 1
    scene.cycles.use_denoising = False
    scene.cycles.filter_width = 0.01
    scene.cycles.max_bounces = 0
    inner, outer, _ = selection
    copies = {}
    for name in inner + outer:
        obj = source.objects[name].copy()
        stack.callback(bpy.data.objects.remove, obj, do_unlink=True)
        scene.collection.objects.link(obj)
        obj.hide_viewport = obj.hide_render = False
        obj.visible_camera = True
        obj.is_holdout = obj.is_shadow_catcher = False
        obj.pass_index = ids[name] if name in inner else 0
        # This graph is for framing only. The actual mask, positions and area
        # all use render evaluation, including render-only subdivisions.
        for mod in obj.modifiers:
            mod.show_viewport = mod.show_render
            if mod.type == "SUBSURF":
                mod.levels = mod.render_levels
        copies[name] = obj
    layer = scene.view_layers[0]
    layer.update()
    graph = layer.depsgraph
    for name, obj in copies.items():
        ev = obj.evaluated_get(graph)
        if not ev.data.polygons:
            skipped.append(name)
            continue
        corners.extend(ev.matrix_world @ Vector(p) for p in ev.bound_box)
    return scene


def render_bounds():
    """Frame evaluated scene geometry without including camera and light objects."""
    graph = bpy.context.evaluated_depsgraph_get()
    corners = [instance.matrix_world @ Vector(corner)
               for instance in graph.object_instances
               if instance.show_self and not instance.object.hide_render
               and instance.object.type not in {"CAMERA", "LIGHT", "EMPTY", "ARMATURE", "SPEAKER", "LIGHT_PROBE"}
               for corner in instance.object.bound_box]
    if not corners:
        raise ValueError("No geometry to frame for render views")
    return tuple(Vector([limit(v[i] for v in corners) for i in range(3)]) for limit in (min, max))


def _camera(stack, spec, bounds, size):
    width, height = size
    aspect = width / height
    if spec["kind"] == "scene_cam":
        original = spec["camera"]
        if original.data.type not in {"ORTHO", "PERSP"}:
            raise ValueError("expose requires an orthographic or perspective camera")
        data = original.data.copy()
        matrix = original.matrix_world.normalized()
    else:
        data = bpy.data.cameras.new("_mcp_expose_cam")
        right, up, forward = _camera_basis(spec["direction"])
        matrix = Matrix((right, up, -forward)).transposed().to_4x4()
        lower, upper = bounds
        middle = (lower + upper) * .5
        diagonal = max((upper - lower).length, .1)
        if spec["kind"] == "persp":
            data.lens = spec["lens"]
            matrix.translation = spec["eye"]
        else:
            data.type = "ORTHO"
            extent = upper - lower
            w, h = (max(.02, sum(abs(axis[i]) * extent[i] for i in range(3))) * 1.10
                    for axis in (right, up))
            data.ortho_scale = max(w, h * aspect) if aspect >= 1 else max(h, w / aspect)
            matrix.translation = middle - forward * (diagonal + 1.0)
        data.clip_start = .01
        data.clip_end = max(100., (matrix.translation - middle).length + diagonal + 5)
    stack.callback(bpy.data.cameras.remove, data, do_unlink=True)
    cam = bpy.data.objects.new("_mcp_expose_cam", data)
    stack.callback(bpy.data.objects.remove, cam, do_unlink=True)
    cam.matrix_world = matrix
    return cam


def _render_mask(scene, cam, path, size):
    scene.collection.objects.link(cam)
    scene.camera = cam
    scene.render.filepath = str(path)
    try:
        if "FINISHED" not in bpy.ops.render.render(scene=scene.name, write_still=True):
            raise RuntimeError("Expose mask render failed")
        data = _load_rgba_topdown(path)
        if data.shape[:2] != tuple(reversed(size)) or not np.isfinite(data).all():
            raise RuntimeError("Invalid expose mask dimensions or values")
        return data
    finally:
        scene.camera = None
        scene.collection.objects.unlink(cam)
        path.unlink(missing_ok=True)


def _samples(cam, scene, data, ys, xs, mm):
    """Unproject pixel centers using the same camera frame as the EXR."""
    height, width = data.shape[:2]
    frame = np.array(cam.data.view_frame(scene=scene), dtype=np.float64)
    ortho = cam.data.type == "ORTHO"
    if not ortho:
        frame /= -frame[:, 2:3]
    left, bottom = frame[:, :2].min(axis=0)
    dx, dy = np.ptp(frame[:, :2], axis=0) / (width, height)
    depth = data[ys, xs, 1]
    scale = 1.0 if ortho else depth
    x = (left + (xs + .5) * dx) * scale
    y = (bottom + (height - ys - .5) * dy) * scale
    matrix = np.array(cam.matrix_world)
    points = np.column_stack((x, y, -depth)) @ matrix[:3, :3].T + matrix[:3, 3]
    cosine = np.maximum(.25, np.abs(data[ys, xs, 2]))
    area = dx * dy * (mm * scale) ** 2 / cosine
    if not ortho:
        area /= np.sqrt(1 + (x*x + y*y) / (depth*depth))
    return points, area


def _expose_tag(path):
    # Standard PNG text chunk before IEND. Keep the name in the tag so a
    # renamed export cannot silently authorize a deletion at its new path.
    payload = b"tEXtBlenderMCP-Expose\x00" + path.name.encode("utf-8").hex().encode("ascii")
    return (len(payload) - 4).to_bytes(4, "big") + payload + zlib.crc32(payload).to_bytes(4, "big")


def _tag_expose(path):
    with path.open("r+b") as stream:
        stream.seek(-12, 2)
        end = stream.read()
        stream.seek(-12, 2)
        stream.write(_expose_tag(path) + end)


def _previous_expose(root, path):
    tag = _expose_tag(path)
    stamp = path.stat()
    if stamp.st_size > len(tag) + 12:
        with path.open("rb") as stream:
            stream.seek(-12 - len(tag), 2)
            if stream.read(len(tag)) == tag:
                return True
    # Older exports predate the tag. Require a successful expose job naming
    # this exact PNG whose execution interval covers its last modification.
    queue = root / ".blender-mcp" / "jobs" / "queue.sqlite3"
    if not queue.is_file() or queue.resolve() != queue:
        return False
    name = path.relative_to(root).as_posix()
    try:
        with closing(sqlite3.connect(queue.as_uri() + "?mode=ro", uri=True)) as db:
            for request, result in db.execute(
                "SELECT request, result FROM jobs WHERE status='succeeded' AND started<=? AND finished>=?",
                (stamp.st_mtime, stamp.st_mtime),
            ):
                rows = json.loads(result)
                steps = rows.get("steps", [{"op": json.loads(request)["op"], "result": rows}])
                for step in steps:
                    if step["op"] in {"expose", "protrude"} and any(
                        view.get("image") == name for view in step["result"].get("views", [])
                    ):
                        return True
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        pass
    return False


def expose_scene(root: Path, request: dict) -> dict:
    """Compare visible inner surfaces in a shared camera frame, or list all openings."""
    scene = bpy.context.scene
    size = request.get("size", [640, 480])
    if (not isinstance(size, list) or len(size) != 2
            or any(type(v) is not int or not 64 <= v <= 4096 for v in size)):
        raise ValueError("size must be [width, height] integers in 64..4096")
    minimum = request.get("min_pixels", 2)
    if type(minimum) is not int or minimum < 1:
        raise ValueError("min_pixels must be a positive integer")
    folder = request.get("output_dir") or request.get("output")
    out_dir = inside(root, folder or f".blender-mcp/scene/expose-{uuid4().hex[:10]}")
    views = _parse_views(scene, request)
    paths = [out_dir / name for name in expose_filenames(request)]
    replacing = set(request.get("_replacing", ()))
    for path in paths:
        if path.is_symlink() or (path.exists() and path not in replacing):
            raise FileExistsError(f"Choose a fresh output_dir or set overwrite=true: {path.relative_to(root)}")

    baseline = request.get("baseline")
    current = _select(scene, request)
    report = {
        "exposed": [], "views": [], "clean": False, "incomplete": False,
        "outer_objects": len(current[1]), "inner_objects": len(current[0]), "checked_views": 0,
        "unmatched": current[2], "removed_images": [],
    }
    if baseline is not None:
        report.update(baseline=baseline, new=[], removed=[], unchanged={"area_mm2": 0.0})
    else:
        report["warnings"] = ["可見區域包含正常開口。Visible inner surfaces include normal openings."]
    summary = {}
    stale = []
    with ExitStack() as stack:
        versions = [(scene, current)]
        if baseline is not None:
            old = stack.enter_context(_baseline_scene(root, baseline, scene.name))
            previous = _select(old, request)
            report["baseline_unmatched"] = previous[2]
            versions.append((old, previous))
        report["incomplete"] = any(any(sel[2].values()) for _, sel in versions)
        if any(not inner or not outer for _, (inner, outer, _) in versions):
            report["incomplete"] = True
            report.setdefault("warnings", []).append("No inner or outer meshes after selection.")
            return report

        owners = sorted({n for _, sel in versions for n in sel[0]})
        if len(owners) > 32767:
            raise ValueError("Too many inner meshes for a render object index")
        ids = {name: index for index, name in enumerate(owners, 1)}
        corners, skipped = [], []
        material = _mask_material(stack)
        masks = [_mask_scene(stack, src, sel, ids, material, size, corners, skipped)
                 for src, sel in versions]
        if skipped:
            report.update(incomplete=True, skipped=sorted(set(skipped)))
        if not corners:
            return report
        bounds = tuple(Vector([limit(v[i] for v in corners) for i in range(3)])
                       for limit in (min, max))
        scratch = inside(root, f".blender-mcp/scene/_expose_tmp_{uuid4().hex}.exr")
        scratch.parent.mkdir(parents=True, exist_ok=True)
        for spec, path in zip(views, paths):
            with ExitStack() as view_stack:
                cam = _camera(view_stack, spec, bounds, size)
                data = [_render_mask(mask, cam, scratch, size) for mask in masks]
                report["checked_views"] += 1
                if any(not np.any(arr[:, :, 3] > .5) for arr in data):
                    report["incomplete"] = True
                    report.setdefault("empty_views", []).append(spec["name"])
                    continue
                layers = [np.rint(arr[:, :, 0]).astype(np.int32) for arr in data]
                if any(np.any((layer < 0) | (layer > len(owners))) for layer in layers):
                    raise RuntimeError("Invalid expose object index")
                changed = layers[0] > 0
                if baseline is not None:
                    changed = layers[0] != layers[1]
                    ys, xs = np.nonzero((layers[0] > 0) & ~changed)
                    _, area = _samples(cam, masks[0], data[0], ys, xs, scene.unit_settings.scale_length * 1000)
                    report["unchanged"]["area_mm2"] += float(area.sum())
                if not changed.any():
                    stale.append(path)
                    continue
                shade = np.where(data[0][:, :, 3] > .5, .18 + .50 * np.abs(data[0][:, :, 2]), .06)
                img = np.ones_like(data[0])
                img[:, :, :3] = shade[:, :, None]
                objects, frames = [], []
                for index, layer in enumerate(layers):
                    kind = ("new", "removed")[index]
                    color = (1., .01, .01, 1.) if index == 0 else (.01, .55, 1., 1.)
                    mm = versions[index][0].unit_settings.scale_length * 1000
                    for label in np.unique(layer[changed]):
                        if not label:
                            continue
                        ys, xs = np.nonzero(changed & (layer == label))
                        if len(xs) < minimum:
                            continue
                        owner = owners[label - 1]
                        img[ys, xs] = color
                        stride = max(1, len(xs) // 6000) if baseline is None else 1
                        points, areas = _samples(cam, masks[index], data[index], ys[::stride], xs[::stride], mm)
                        areas *= len(xs) / len(points)
                        spots = _cluster_pixels(list(zip(ys[::stride].tolist(), xs[::stride].tolist())),
                                                list(map(Vector, points)), areas.tolist(),
                                                cell=12 if baseline is None else 1)
                        for spot in spots:
                            spot["pixels"] = round(spot["pixels"] * len(xs) / len(points))
                            frames.append(spot["pixel_bbox"])
                            if baseline is not None:
                                report[kind].append(dict(spot, view=spec["name"], object=owner))
                        obj = dict(object=owner, pixels=len(xs), area_mm2=round(float(areas.sum()), 3),
                                   center=spots[0]["center"], bbox_min=points.min(axis=0).round(4).tolist(),
                                   bbox_max=points.max(axis=0).round(4).tolist())
                        if baseline is None:
                            obj["spots"] = spots
                            agg = summary.setdefault(owner, dict(object=owner, views=[], total_pixels=0,
                                                                  max_area_mm2=0.0))
                            agg["views"].append(spec["name"])
                            agg["total_pixels"] += len(xs)
                            if obj["area_mm2"] >= agg["max_area_mm2"]:
                                agg.update(max_area_mm2=obj["area_mm2"], center=obj["center"],
                                           bbox_min=obj["bbox_min"], bbox_max=obj["bbox_max"], spots=spots)
                        else:
                            obj["change"] = kind
                        objects.append(obj)
                if not objects:
                    stale.append(path)
                    continue
                for frame in frames:
                    _draw_callout_box(img, *frame)
                _save_rgba_topdown(img, path)
                _tag_expose(path)
                report["views"].append(dict(view=spec["name"], image=_verified(root, path)["path"],
                                            exposed_pixels=sum(o["pixels"] for o in objects),
                                            area_mm2=round(sum(o["area_mm2"] for o in objects), 3),
                                            objects=objects))
    if baseline is not None:
        report["unchanged"]["area_mm2"] = round(report["unchanged"]["area_mm2"], 3)
    report["exposed"] = sorted(summary.values(), key=lambda o: o["max_area_mm2"], reverse=True)
    report["clean"] = not report["incomplete"] and not (report["new"] if baseline is not None else summary)
    if not report["incomplete"]:
        for path in stale:
            if path in replacing:
                if not _previous_expose(root, path):
                    report.setdefault("warnings", []).append(f"Kept unrecognized image: {path.name}")
                    continue
                path.unlink()
                report["removed_images"].append(str(path))
    return report


def run(root: Path, request: dict) -> dict:
    root = root.resolve(strict=True)
    op = request["op"]
    if op in {"expose", "protrude"}:
        return expose_scene(root, request)
    if op == "compare":
        return compare_images(root, request)
    raise ValueError(f"Unknown visual operation: {op}")
