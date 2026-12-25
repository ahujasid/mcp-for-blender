"""Scripts the server runs inside Blender through the addon's execute_code command.

Building observation tools out of execute_code instead of new addon commands
means they work with every addon already installed; only this package has to
update. Each script reads its arguments from an `ARGS` dict and prints one
RESULT_MARKER line carrying its JSON result, which `parse_result` picks out of
whatever else the script printed.
"""

import json

RESULT_MARKER = "__MCP_RESULT__"


def build(script: str, args: dict) -> str:
    """Wrap a script body in a function, so it can `return` its result early.

    The addon catches Exception around execute_code, but not SystemExit, so an
    early exit must never be spelled as one.
    """
    body = "\n".join("    " + line if line.strip() else "" for line in script.strip("\n").splitlines())
    # json.loads of a Python string literal, since JSON's true/null aren't Python.
    return (
        "import json as _json\n"
        f"ARGS = _json.loads({json.dumps(json.dumps(args))})\n"
        f"def _main():\n{body}\n"
        f"print({RESULT_MARKER!r} + _json.dumps(_main()))\n"
    )


def parse_result(output: str) -> dict:
    for line in reversed((output or "").splitlines()):
        if line.startswith(RESULT_MARKER):
            return json.loads(line[len(RESULT_MARKER):])
    raise ValueError("Blender script finished without a result")


# One line per object, carrying only the fields the caller asked for, so the
# default listing stays a few tokens per object. Dimensions come from the
# evaluated world bounding box, which is what matters for placement (modifiers
# and parent scale included), and are only computed when asked for.
# In the order they appear on a line.
SCENE_FIELDS = ("location", "rotation", "scale", "size", "ground", "parent", "details", "materials",
                "modifiers", "animation", "hidden", "children", "topology", "weights", "settings")
SCENE_DEFAULT_FIELDS = ("location", "size", "children", "hidden")

SCENE_SUMMARY = r'''
import bpy, math
from mathutils import Vector

scene = bpy.context.scene
F = set(ARGS.get("fields") or ())
depsgraph = bpy.context.evaluated_depsgraph_get() if F & {"size", "ground"} else None
limit = max(1, min(int(ARGS.get("limit") or 20), 500))
query = (ARGS.get("query") or "").strip().lower()
root_name = ARGS.get("root")

def r(v):
    return round(float(v), 2)

def bounds(obj):
    if obj.type in {"EMPTY", "LIGHT", "CAMERA"}:
        return None
    try:
        ev = obj.evaluated_get(depsgraph)
        pts = [ev.matrix_world @ Vector(c) for c in ev.bound_box]
    except Exception:
        return None
    lo = [min(p[i] for p in pts) for i in range(3)]
    hi = [max(p[i] for p in pts) for i in range(3)]
    return lo, hi

def line(obj, depth=0):
    parts = [("  " * depth) + obj.name, obj.type.lower()]
    if "location" in F:
        loc = obj.matrix_world.translation
        parts.append(f"at ({r(loc.x)}, {r(loc.y)}, {r(loc.z)})")
    if "rotation" in F:
        e = obj.matrix_world.to_euler()
        parts.append(f"rot ({round(math.degrees(e.x))}, {round(math.degrees(e.y))}, {round(math.degrees(e.z))})")
    if "scale" in F:
        s = obj.matrix_world.to_scale()
        parts.append(f"scale ({r(s.x)}, {r(s.y)}, {r(s.z)})")
    b = bounds(obj) if F & {"size", "ground"} else None
    if b and "size" in F:
        parts.append(f"size {r(b[1][0] - b[0][0])}x{r(b[1][1] - b[0][1])}x{r(b[1][2] - b[0][2])}")
    if b and "ground" in F:
        if abs(b[0][2]) < 0.005:
            parts.append("on ground")
        elif b[0][2] < -0.005:
            parts.append(f"below ground by {r(-b[0][2])}")
        else:
            parts.append(f"floating {r(b[0][2])}")
    if "parent" in F and obj.parent:
        parts.append(f"parent {obj.parent.name}")
    if "details" in F:
        if obj.type == "MESH":
            parts.append(f"{len(obj.data.polygons)} faces")
        elif obj.type == "ARMATURE":
            parts.append(f"{len(obj.data.bones)} bones")
        elif obj.type == "LIGHT":
            parts.append(f"{obj.data.type.lower()} {r(obj.data.energy)}W")
    if "materials" in F:
        mats = [s.material.name for s in getattr(obj, "material_slots", []) if s.material]
        if mats:
            parts.append("mat " + ", ".join(mats[:3]) + ("..." if len(mats) > 3 else ""))
    if "modifiers" in F and obj.modifiers:
        parts.append("mods " + ", ".join(m.type.lower() for m in obj.modifiers))
    if "animation" in F and obj.animation_data and obj.animation_data.action:
        parts.append(f"anim {obj.animation_data.action.name}")
    if "hidden" in F and (obj.hide_get() or obj.hide_render):
        parts.append("hidden")
    if "children" in F and obj.children:
        parts.append(f"{len(obj.children)} children")
    if "topology" in F and obj.type == "MESH":
        parts.append(topology(obj))
    if "weights" in F and obj.type == "MESH":
        w = weights(obj)
        if w:
            parts.append(w)
    return " | ".join(parts)

def topology(obj):
    import bmesh
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        sides = [len(f.verts) for f in bm.faces]
        non_manifold = sum(1 for e in bm.edges if not e.is_manifold and not e.is_boundary)
        boundary = sum(1 for e in bm.edges if e.is_boundary)
        inconsistent = sum(1 for e in bm.edges if e.is_manifold and not e.is_contiguous)
        loose = sum(1 for v in bm.verts if not v.link_edges)
        poles = sum(1 for v in bm.verts if len(v.link_edges) not in (0, 2, 4) and not v.is_boundary)
    finally:
        bm.free()
    return (f"{sides.count(4)} quads, {sides.count(3)} tris, {sum(1 for n in sides if n > 4)} ngons; "
            f"{non_manifold} non-manifold, {boundary} boundary, {inconsistent} inconsistent-normal edges, "
            f"{loose} loose verts, {poles} poles")

def weights(obj):
    arm = next((m.object for m in obj.modifiers if m.type == "ARMATURE" and m.object), None)
    if arm is None:
        return None
    deform = {b.name for b in arm.data.bones if b.use_deform}
    groups = {g.index for g in obj.vertex_groups if g.name in deform}
    unweighted = sum(1 for v in obj.data.vertices if not any(g.group in groups and g.weight > 0 for g in v.groups))
    missing = sorted(deform - {g.name for g in obj.vertex_groups})
    return (f"{unweighted} of {len(obj.data.vertices)} verts unweighted by {arm.name}"
            + (f"; deform bones with no group: {', '.join(missing[:10])}" + ("..." if len(missing) > 10 else "") if missing else ""))

lines = []
total = 0
if root_name:
    root = bpy.data.objects.get(root_name)
    if root is None:
        return {"error": f"No object named {root_name!r}"}
    def walk(obj, depth):
        nonlocal total
        total += 1
        if len(lines) < limit:
            lines.append(line(obj, depth))
        for child in obj.children:
            walk(child, depth + 1)
    walk(root, 0)
else:
    if query:
        objs = [o for o in scene.objects if query in o.name.lower()]
    else:
        objs = [o for o in scene.objects if o.parent is None]
    total = len(objs)
    lines = [line(o) for o in objs[:limit]]

counts = {}
for o in scene.objects:
    counts[o.type.lower()] = counts.get(o.type.lower(), 0) + 1

active = bpy.context.view_layer.objects.active
selected = [o.name for o in bpy.context.selected_objects]
header = {
    "scene": scene.name,
    "object_counts": counts,
    "selected": selected[:5],
    "selected_count": len(selected),
    "active": active.name if active else None,
    "mode": bpy.context.mode,
}
if "settings" in F:
    world = scene.world
    hdri = None
    if world and world.use_nodes:
        for n in world.node_tree.nodes:
            if n.type == "TEX_ENVIRONMENT" and n.image:
                hdri = n.image.name
    header["settings"] = {
        "file": bpy.data.filepath or "(unsaved)",
        "engine": scene.render.engine,
        "frames": [scene.frame_start, scene.frame_end, scene.frame_current],
        "fps": scene.render.fps,
        "resolution": [scene.render.resolution_x, scene.render.resolution_y],
        "camera": scene.camera.name if scene.camera else None,
        "world_hdri": hdri,
        "unit_scale": scene.unit_settings.scale_length,
    }
return {"header": header, "lines": lines, "total": total, "shown": len(lines)}
'''


# Renders the 3D viewport offscreen with chosen camera matrices and shading,
# tiles the results into one PNG, and restores every setting it touched. The
# offscreen path matches the addon's own screenshot, which works while the
# Blender window is in the background.
LOOK = r'''
import bpy, math, os
import gpu
import numpy as np
from mathutils import Vector, Matrix

scene = bpy.context.scene
depsgraph = bpy.context.evaluated_depsgraph_get()
mode = ARGS["mode"]
max_size = int(ARGS.get("max_size") or 768)

if mode == "image":
    # An image in the file ("Render Result", a texture) or on disk. Float images and
    # render results go through save_render so the scene's view transform applies,
    # as it would to the final render; byte images are shown as they are.
    import os
    ref = ARGS.get("image") or ""
    src = bpy.data.images.get(ref)
    temp = []  # images this look created, removed at the end
    if src is None:
        path = bpy.path.abspath(ref)
        if not os.path.isfile(path):
            return {"error": f"No image named {ref!r} in the file and no file at {path!r}"}
        try:
            src = bpy.data.images.load(path, check_existing=False)
        except Exception as e:
            return {"error": f"Couldn't load {path!r} as an image: {e}"}
        temp.append(src)
    out = ARGS["filepath"]
    settings = scene.render.image_settings
    saved_settings = [(a, getattr(settings, a)) for a in ("file_format", "color_mode", "color_depth")]
    try:
        if src.type == "RENDER_RESULT" or src.is_float:
            settings.file_format = "PNG"
            settings.color_mode = "RGBA"
            settings.color_depth = "8"
            try:
                src.save_render(out, scene=scene)
            except Exception as e:
                return {"error": f"Couldn't read {src.name!r}" + (" (nothing rendered yet?)" if src.type == "RENDER_RESULT" else "") + f": {e}"}
            img = bpy.data.images.load(out, check_existing=False)
            temp.append(img)
        elif src in temp:
            img = src
        else:
            img = src.copy()  # never resize the user's own image
            temp.append(img)
        w0, h0 = img.size
        if not w0 or not h0:
            return {"error": f"{src.name!r} has no pixels"}
        s = min(1.0, max_size / max(w0, h0))
        if s < 1.0:
            img.scale(max(1, int(w0 * s)), max(1, int(h0 * s)))
        img.filepath_raw = out
        img.file_format = "PNG"
        img.save()
        w, h = img.size
    finally:
        for attr, value in saved_settings:
            try:
                setattr(settings, attr, value)
            except Exception:
                pass
        for im in temp:
            try:
                bpy.data.images.remove(im)
            except Exception:
                pass
    return {"mode": "image", "image": ref, "original_size": [w0, h0], "width": w, "height": h}

area = space = region = None
for a in bpy.context.screen.areas:
    if a.type == "VIEW_3D":
        area, space = a, a.spaces.active
        region = next((rg for rg in a.regions if rg.type == "WINDOW"), None)
        break
if region is None:
    return {"error": "No 3D viewport is open in Blender"}

names = ARGS.get("target") or []
if names:
    missing = [n for n in names if n not in bpy.data.objects]
    if missing:
        return {"error": "No object named " + ", ".join(repr(m) for m in missing)}
    targets = []
    def add(o):
        if o not in targets:
            targets.append(o)
            for c in o.children:
                add(c)
    for n in names:
        add(bpy.data.objects[n])
else:
    targets = [o for o in scene.objects if o.visible_get() and o.type not in {"CAMERA", "LIGHT"}]

def world_points(objs):
    pts = []
    for o in objs:
        if o.type in {"EMPTY"} and not o.children:
            pts.append(o.matrix_world.translation.copy())
            continue
        try:
            ev = o.evaluated_get(depsgraph)
            pts.extend(ev.matrix_world @ Vector(c) for c in ev.bound_box)
        except Exception:
            pts.append(o.matrix_world.translation.copy())
    return pts

pts = world_points(targets) or [Vector((0, 0, 0))]
lo = Vector([min(p[i] for p in pts) for i in range(3)])
hi = Vector([max(p[i] for p in pts) for i in range(3)])
center = (lo + hi) / 2
radius = max((hi - lo).length / 2, 0.05)

FOV = math.radians(35)

def perspective(aspect, near, far):
    f = 1 / math.tan(FOV / 2)
    return Matrix((
        (f / aspect, 0, 0, 0),
        (0, f, 0, 0),
        (0, 0, (far + near) / (near - far), 2 * far * near / (near - far)),
        (0, 0, -1, 0),
    ))

def orbit(direction, aspect):
    direction = Vector(direction).normalized()
    fit = FOV / 2 if aspect >= 1 else math.atan(math.tan(FOV / 2) * aspect)
    dist = float(ARGS.get("distance") or 0) or radius / math.sin(fit) * 1.1
    eye = center + direction * dist
    # The camera looks down its local -Z with local Y up; to_track_quat keeps
    # that Y as close to world Z as the direction allows, so the horizon stays level.
    rot = (center - eye).to_track_quat("-Z", "Y").to_matrix().to_4x4()
    view = (Matrix.Translation(eye) @ rot).inverted()
    return view, perspective(aspect, max(dist - radius * 3, dist * 0.01), dist + radius * 3)

ANGLES = {
    "front": (0, -1, 0), "back": (0, 1, 0), "right": (1, 0, 0), "left": (-1, 0, 0),
    # Top is tilted a hair toward -Y so "up" in the image is +Y, as in Blender's top view.
    "top": (0, -0.001, 1), "three_quarter": (1, -1, 0.7),
}

def direction_of(v):
    """A named angle, or any [x, y, z] direction from the target towards the eye."""
    if isinstance(v, str):
        return ANGLES.get(v)
    if isinstance(v, (list, tuple)) and len(v) == 3 and any(v):
        return tuple(float(c) for c in v)
    return None

def label(v):
    return v if isinstance(v, str) else "(" + ", ".join(f"{float(c):g}" for c in v) + ")"

def current_view():
    r3d = space.region_3d
    return r3d.view_matrix.copy(), r3d.window_matrix.copy()

def camera_view(w, h):
    cam = scene.camera
    if cam is None:
        return None
    win = cam.calc_matrix_camera(depsgraph, x=w, y=h,
                                 scale_x=scene.render.pixel_aspect_x, scale_y=scene.render.pixel_aspect_y)
    return cam.matrix_world.inverted(), win

def draw(view, win, w, h):
    off = gpu.types.GPUOffScreen(w, h)
    try:
        off.draw_view3d(scene, bpy.context.view_layer, space, region, view, win,
                        do_color_management=True)
        buf = off.texture_color.read()
    finally:
        off.free()
    buf.dimensions = w * h * 4
    return np.asarray(buf, dtype=np.float32).reshape(h, w, 4) / 255.0

def sheet(tiles, cols):
    h, w = tiles[0].shape[:2]
    rows = math.ceil(len(tiles) / cols)
    gap = 4
    out = np.ones((rows * h + (rows - 1) * gap, cols * w + (cols - 1) * gap, 4), dtype=np.float32)
    out[..., :3] = 0.08
    # Blender images are stored bottom row first, so the first tile goes top-left.
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        y = (rows - 1 - r) * (h + gap)
        x = c * (w + gap)
        out[y:y + h, x:x + w] = t
    return out

# Settings each mode changes, restored afterwards.
shading, overlay = space.shading, space.overlay
saved = []
def set_attr(obj, attr, value):
    if not hasattr(obj, attr):
        return
    saved.append((obj, attr, getattr(obj, attr)))
    try:
        setattr(obj, attr, value)
    except Exception:
        saved.pop()

requested = ARGS.get("shading")
# Rendered is a real render with the scene's engine, cut down to a quick one;
# the other shadings draw the viewport.
render = requested == "rendered"
shading_types = {
    "solid": "SOLID",
    "material": "MATERIAL",
    "wireframe": "SOLID",
    "xray": "SOLID",
    "face_orientation": "SOLID",
}
if requested in shading_types:
    set_attr(shading, "type", shading_types[requested])

# Samples per render: enough for denoising to give a clean picture. Angles and
# frames render once per tile, so each gets fewer.
QUICK_SAMPLES = 16 if mode in {"viewport", "camera"} else 8
QUICK_SECONDS = 8 if mode in {"viewport", "camera"} else 3
temp = {}  # the camera a render looks through, removed at the end

def setup_render():
    r = scene.render
    set_attr(r, "resolution_percentage", 100)
    set_attr(r, "use_border", False)
    set_attr(r, "use_motion_blur", False)
    # With strips in the sequencer, a render shows those instead of the scene.
    set_attr(r, "use_sequencer", False)
    for attr, value in (("file_format", "PNG"), ("color_mode", "RGBA"), ("color_depth", "8")):
        set_attr(r.image_settings, attr, value)
    samples = None
    if r.engine == "CYCLES":
        c = scene.cycles
        set_attr(c, "samples", min(c.samples, QUICK_SAMPLES))
        set_attr(c, "use_adaptive_sampling", True)
        set_attr(c, "use_denoising", True)
        set_attr(c, "time_limit", min(c.time_limit or QUICK_SECONDS, QUICK_SECONDS))
        samples = c.samples
    elif hasattr(scene, "eevee") and "EEVEE" in r.engine:
        set_attr(scene.eevee, "taa_render_samples", min(scene.eevee.taa_render_samples, QUICK_SAMPLES))
        samples = scene.eevee.taa_render_samples
    # Render into a slot of its own, so the user's last render survives.
    result = next((i for i in bpy.data.images if i.type == "RENDER_RESULT"), None)
    if result is not None:
        slots = result.render_slots
        if not any(s.name == "MCP look" for s in slots):
            slots.new(name="MCP look")
        index = next((i for i, s in enumerate(slots) if s.name == "MCP look"), None)
        if index is not None:
            set_attr(slots, "active_index", index)
    info["render"] = {"engine": r.engine, "samples": samples, "seconds": 0.0}

def view_camera(view, win, w, h):
    """A temporary camera that sees what view and win see."""
    if "camera" not in temp:
        obj = bpy.data.objects.new("MCP look", bpy.data.cameras.new("MCP look"))
        scene.collection.objects.link(obj)
        temp["camera"] = obj
    obj = temp["camera"]
    cam, m, big = obj.data, win, max(w, h)
    eye = view.inverted()
    cam.sensor_fit = "AUTO"  # the angle spans the longer side
    if m[3][3] == 0:
        cam.type = "PERSP"
        cam.angle = 2 * math.atan(1 / (m[0][0] if w >= h else m[1][1]))
        cam.clip_start = m[2][3] / (m[2][2] - 1)
        cam.clip_end = m[2][3] / (m[2][2] + 1)
        cam.shift_x = m[0][2] * w / (2 * big)
        cam.shift_y = m[1][2] * h / (2 * big)
    else:
        cam.type = "ORTHO"
        cam.ortho_scale = 2 / (m[0][0] if w >= h else m[1][1])
        near, far = (m[2][3] + 1) / m[2][2], (m[2][3] - 1) / m[2][2]
        # An orthographic viewport sees behind its eye and a camera can't, so step back.
        back = max(0.0, 0.001 - near)
        eye = eye @ Matrix.Translation((0, 0, back))
        cam.clip_start, cam.clip_end = near + back, far + back
        cam.shift_x = -m[0][3] * w / (2 * big)
        cam.shift_y = -m[1][3] * h / (2 * big)
    obj.matrix_world = eye
    return obj

def render_through(cam, w, h):
    import time
    r = scene.render
    set_attr(scene, "camera", cam)
    set_attr(r, "resolution_x", w)
    set_attr(r, "resolution_y", h)
    if cam is temp.get("camera"):
        set_attr(r, "pixel_aspect_x", 1.0)
        set_attr(r, "pixel_aspect_y", 1.0)
    start = time.perf_counter()
    if "FINISHED" not in bpy.ops.render.render(write_still=False):
        raise RuntimeError("the render was cancelled")
    info["render"]["seconds"] += time.perf_counter() - start
    result = next(i for i in bpy.data.images if i.type == "RENDER_RESULT")
    path = ARGS["filepath"] + ".tile.png"
    result.save_render(path, scene=scene)
    img = bpy.data.images.load(path, check_existing=False)
    try:
        iw, ih = img.size
        buf = np.empty(iw * ih * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
    finally:
        bpy.data.images.remove(img)
        os.remove(path)
    return buf.reshape(ih, iw, 4)

def draw_or_render(view, win, w, h, cam=None):
    if not render:
        return draw(view, win, w, h)
    return render_through(cam or view_camera(view, win, w, h), w, h)

info = {"mode": mode, "targets": len(targets), "center": [round(v, 2) for v in center],
        "size": [round(v, 2) for v in (hi - lo)]}

if mode != "viewport":
    # The 3D cursor, light and camera gizmos and parent lines sit across generated views
    # and read as part of the scene.
    set_attr(overlay, "show_cursor", False)
    set_attr(overlay, "show_extras", False)
    set_attr(overlay, "show_relationship_lines", False)
    if mode == "camera" or ARGS.get("view") == "camera" or shading.type in {"RENDERED", "MATERIAL"}:
        # Grid, light and camera gizmos aren't part of what's being judged.
        set_attr(overlay, "show_overlays", False)
    engine = scene.render.engine
    if not render and shading.type == "RENDERED" and "EEVEE" not in engine and engine != "BLENDER_WORKBENCH":
        # Progressive engines like Cycles draw nothing into an offscreen view.
        return {"error": f"Rendered shading can't be captured with {engine}. Render and look at "
                         "image=\"Render Result\", use material shading, or switch the engine."}
frame_before = scene.frame_current

try:
    if render:
        setup_render()
    if requested == "wireframe":
        # Edges over a plain matcap surface: topology and form in one picture.
        set_attr(shading, "light", "MATCAP")
        set_attr(shading, "color_type", "SINGLE")
        set_attr(overlay, "show_overlays", True)
        set_attr(overlay, "show_wireframes", True)
        set_attr(overlay, "wireframe_threshold", 1.0)
    elif requested == "xray":
        set_attr(shading, "show_xray", True)
        set_attr(shading, "xray_alpha", 0.35)
        set_attr(overlay, "show_overlays", True)
        set_attr(overlay, "show_bones", True)
        rigs = {o for o in targets if o.type == "ARMATURE"}
        rigs |= {m.object for o in targets for m in getattr(o, "modifiers", [])
                 if m.type == "ARMATURE" and m.object}
        for o in rigs:
            set_attr(o, "show_in_front", True)
    elif requested == "face_orientation":
        set_attr(shading, "light", "STUDIO")
        set_attr(shading, "color_type", "SINGLE")
        set_attr(overlay, "show_overlays", True)
        set_attr(overlay, "show_face_orientation", True)
        set_attr(overlay, "show_wireframes", False)

    if mode == "viewport":
        w, h = region.width, region.height
        s = min(1.0, max_size / max(w, h))
        w, h = max(1, int(w * s)), max(1, int(h * s))
        if render and space.region_3d.view_perspective == "CAMERA" and scene.camera:
            # Looking through the camera: render it, at the render's shape.
            rx, ry = scene.render.resolution_x, scene.render.resolution_y
            s = max_size / max(rx, ry)
            w, h = max(1, int(rx * s)), max(1, int(ry * s))
            image = draw_or_render(None, None, w, h, cam=scene.camera)
        else:
            image = draw_or_render(*current_view(), w, h)
    elif mode == "camera":
        rx, ry = scene.render.resolution_x, scene.render.resolution_y
        s = max_size / max(rx, ry)
        w, h = max(1, int(rx * s)), max(1, int(ry * s))
        if ARGS.get("frame") is not None:
            # A key frame; the frame before is restored with everything else.
            scene.frame_set(int(ARGS["frame"]))
        cv = camera_view(w, h)
        if cv is None:
            return {"error": "The scene has no camera. Add one or use mode='angles'."}
        info["camera"] = scene.camera.name
        image = draw_or_render(cv[0], cv[1], w, h, cam=scene.camera)
    elif mode == "frames":
        start, end = scene.frame_start, scene.frame_end
        frames = ARGS.get("frames") or []
        if not frames:
            n = max(2, min(int(ARGS.get("frame_count") or 6), 12))
            frames = sorted({round(start + (end - start) * i / (n - 1)) for i in range(n)})
        frames = frames[:12]
        cols = 3 if len(frames) > 4 else 2
        w = max(64, max_size // cols)
        h = int(w * 0.75)
        use_camera = scene.camera is not None and ARGS.get("view") == "camera"
        tiles = []
        for f in frames:
            scene.frame_set(int(f))
            if use_camera:
                view, win = camera_view(w, h)
            elif direction_of(ARGS.get("view")):
                view, win = orbit(direction_of(ARGS["view"]), w / h)
            else:
                view, win = current_view()
            tiles.append(draw_or_render(view, win, w, h, cam=scene.camera if use_camera else None))
        info["frames"] = [int(f) for f in frames]
        image = sheet(tiles, cols)
    else:
        views = ARGS.get("views") or ["front", "right", "top", "three_quarter"]
        views = [v for v in views if direction_of(v)][:6] or ["three_quarter"]
        cols = 1 if len(views) == 1 else (3 if len(views) > 4 else 2)
        w = max(64, max_size // cols)
        h = w
        tiles = [draw_or_render(*orbit(direction_of(v), 1.0), w, h) for v in views]
        info["views"] = [label(v) for v in views]
        image = sheet(tiles, cols)
finally:
    if scene.frame_current != frame_before:
        scene.frame_set(frame_before)
    for obj, attr, value in reversed(saved):
        try:
            setattr(obj, attr, value)
        except Exception:
            pass
    if "camera" in temp:
        data = temp["camera"].data
        bpy.data.objects.remove(temp["camera"])
        bpy.data.cameras.remove(data)

h, w = image.shape[:2]
img = bpy.data.images.new("mcp_look", w, h, alpha=True)
try:
    img.pixels.foreach_set(image.ravel())
    img.filepath_raw = ARGS["filepath"]
    img.file_format = "PNG"
    img.save()
finally:
    bpy.data.images.remove(img)
info["width"], info["height"] = w, h
return info
'''


# Bounding box of freshly imported objects, so a generation or import result
# says how big the thing is and whether it sits on the ground.
BOUNDS = r'''
import bpy
from mathutils import Vector
dg = bpy.context.evaluated_depsgraph_get()
out = []
for name in ARGS["names"]:
    o = bpy.data.objects.get(name)
    if o is None:
        continue
    objs = [o] + list(o.children_recursive)
    pts = []
    for x in objs:
        if x.type in {"MESH", "CURVE", "SURFACE", "FONT", "META", "CURVES", "POINTCLOUD", "VOLUME"}:
            ev = x.evaluated_get(dg)
            pts.extend(ev.matrix_world @ Vector(c) for c in ev.bound_box)
    if not pts:
        continue
    lo = [round(min(p[i] for p in pts), 3) for i in range(3)]
    hi = [round(max(p[i] for p in pts), 3) for i in range(3)]
    out.append({"name": o.name, "world_bounding_box": [lo, hi],
                "size": [round(hi[i] - lo[i], 3) for i in range(3)]})
return out
'''


# The layout video generate_video sends to H3: a viewport render through the
# scene camera over a frame range, in flat solid shading, written straight to
# an MP4 by Blender's own FFmpeg. H3 takes camera, motion and timing from it
# and invents the look. Every render setting it changes is restored.
CONTROL_VIDEO = r'''
import bpy, glob, os, time
scene = bpy.context.scene
r = scene.render
if scene.camera is None:
    return {"error": "The scene has no camera. Add one and frame the shot, then try again."}
start = scene.frame_start if ARGS.get("frame_start") is None else int(ARGS["frame_start"])
end = scene.frame_end if ARGS.get("frame_end") is None else int(ARGS["frame_end"])
if end < start:
    return {"error": f"frame_end ({end}) is before frame_start ({start})."}
fps = r.fps / (r.fps_base or 1.0)
seconds = (end - start + 1) / fps
limit = float(ARGS["max_seconds"])
if seconds > limit + 1e-6:
    return {"error": f"Frames {start}-{end} are {seconds:.1f} s at {fps:g} fps; a video is at most "
                     f"{limit:g} s ({int(limit * fps)} frames). Pass frame_start and frame_end for a shorter range."}
if seconds < 1:
    return {"error": f"Frames {start}-{end} are {seconds:.2f} s at {fps:g} fps; a video is at least 1 s."}

# Draw at most about 30 frames a second. H3 takes timing from the video's
# length, so every step-th frame written at fps/step keeps that the same.
step = next((s for s in range(1, 9) if r.fps % s == 0 and r.fps / s <= 30), 1)
# The render steps past an end off the lattice, so end on it.
last = start + (end - start) // step * step
# Even sides, which H.264 needs, at the render's shape.
long_side = int(ARGS.get("long_side") or 854)
rx, ry = r.resolution_x * r.pixel_aspect_x, r.resolution_y * r.pixel_aspect_y
s = long_side / max(rx, ry)
w, h = max(2, int(rx * s) // 2 * 2), max(2, int(ry * s) // 2 * 2)

out_dir = ARGS["directory"]
os.makedirs(out_dir, exist_ok=True)
for old in glob.glob(os.path.join(out_dir, "control*")):
    os.remove(old)

saved = []
def set_attr(obj, attr, value):
    if not hasattr(obj, attr):
        return
    saved.append((obj, attr, getattr(obj, attr)))
    try:
        setattr(obj, attr, value)
    except Exception:
        saved.pop()

frame_before = scene.frame_current
try:
    set_attr(scene, "use_preview_range", False)
    set_attr(scene, "frame_start", start)
    set_attr(scene, "frame_end", last)
    set_attr(scene, "frame_step", step)
    set_attr(r, "fps", r.fps // step)
    set_attr(r, "resolution_x", w)
    set_attr(r, "resolution_y", h)
    set_attr(r, "resolution_percentage", 100)
    set_attr(r, "pixel_aspect_x", 1.0)
    set_attr(r, "pixel_aspect_y", 1.0)
    set_attr(r, "use_border", False)
    set_attr(r, "use_stamp", False)
    set_attr(r, "film_transparent", False)
    set_attr(r, "use_file_extension", True)
    set_attr(r, "filepath", os.path.join(out_dir, "control_"))
    settings = r.image_settings
    # Blender 5.0 moved movies behind a media type.
    set_attr(settings, "media_type", "VIDEO")
    set_attr(settings, "file_format", "FFMPEG")
    if settings.file_format != "FFMPEG":
        return {"error": "This Blender can't write video files (it was built without FFmpeg)."}
    set_attr(settings, "color_mode", "RGB")
    ff = r.ffmpeg
    set_attr(ff, "format", "MPEG4")
    set_attr(ff, "codec", "H264")
    set_attr(ff, "constant_rate_factor", "MEDIUM")
    set_attr(ff, "ffmpeg_preset", "GOOD")
    set_attr(ff, "audio_codec", "NONE")

    began = time.perf_counter()
    window = bpy.context.window or next(iter(bpy.context.window_manager.windows), None)
    if window is not None and hasattr(bpy.context, "temp_override"):
        with bpy.context.temp_override(window=window, screen=window.screen):
            result = bpy.ops.render.opengl(animation=True, view_context=False)
    else:
        result = bpy.ops.render.opengl(animation=True, view_context=False)
    if "FINISHED" not in result:
        return {"error": "The viewport render was cancelled."}
    took = time.perf_counter() - began
finally:
    # Twice, in case a value only takes once others are back. A scene that
    # never wrote video reports codec NONE, which can't be set: it keeps H.264,
    # which only matters once its output is a video.
    for _ in range(2):
        for obj, attr, value in reversed(saved):
            try:
                if getattr(obj, attr) != value:
                    setattr(obj, attr, value)
            except Exception:
                pass
    if scene.frame_current != frame_before:
        scene.frame_set(frame_before)

movies = sorted(glob.glob(os.path.join(out_dir, "control*")), key=os.path.getmtime)
if not movies or not os.path.getsize(movies[-1]):
    return {"error": "The viewport render finished without writing a video."}
frames = len(range(start, last + 1, step))
return {"path": movies[-1], "frame_start": start, "frame_end": end, "frames": frames,
        "fps": round(fps / step, 3), "seconds": round(seconds, 2), "width": w, "height": h,
        "camera": scene.camera.name, "render_seconds": round(took, 1)}
'''


DIAGNOSE_CHECKS = ("topology", "normals", "self_intersections", "intersections")
REPAIR_OPERATIONS = (
    "merge_by_distance",
    "dissolve_degenerate",
    "delete_loose",
    "recalculate_normals",
    "mask_intersections",
)


# Read-only bmesh + world-space BVHTree geometry diagnostics. Returns structured
# JSON telemetry without modifying scene meshes or writing back to obj.data.
DIAGNOSE_GEOMETRY = r'''
import bpy, bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree

scene = bpy.context.scene
depsgraph = bpy.context.evaluated_depsgraph_get()
requested_names = ARGS.get("objects")
checks_list = list(ARGS.get("checks") or ("topology", "normals", "self_intersections", "intersections"))
checks = set(checks_list)
evaluated = bool(ARGS.get("evaluated", True))
epsilon = max(0.0, float(ARGS.get("epsilon") or 0.0))
raw_max = ARGS.get("max_indices")
max_indices = max(0, min(int(200 if raw_max is None else raw_max), 5000))

if requested_names:
    targets = []
    missing = []
    non_mesh = []
    seen = set()
    for name in requested_names:
        if name in seen:
            continue
        seen.add(name)
        obj = bpy.data.objects.get(name)
        if obj is None:
            missing.append(name)
        elif obj.type != "MESH":
            non_mesh.append(f"{name} ({obj.type})")
        else:
            targets.append(obj)
    if missing:
        return {"error": "No object named " + ", ".join(repr(m) for m in missing)}
    if non_mesh:
        return {"error": "Not a mesh object: " + ", ".join(non_mesh)}
else:
    targets = [o for o in scene.objects if o.type == "MESH" and o.visible_get()]

def aabb_overlaps(a_lo, a_hi, b_lo, b_hi, eps=0.0):
    return all(a_lo[k] <= b_hi[k] + eps and b_lo[k] <= a_hi[k] + eps for k in range(3))

def world_aabb(obj):
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    try:
        ev = obj.evaluated_get(depsgraph) if evaluated else obj
        bb = ev.bound_box
        if not bb:
            return None
        pts = [ev.matrix_world @ Vector(c) for c in bb]
    except Exception:
        return None
    if not pts:
        return None
    lo = [min(p[k] for p in pts) for k in range(3)]
    hi = [max(p[k] for p in pts) for k in range(3)]
    return lo, hi

def load_bmesh(obj):
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    bm = bmesh.new()
    try:
        if evaluated:
            bm.from_object(obj, depsgraph)
        else:
            bm.from_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        bm.verts.index_update()
        bm.edges.index_update()
        bm.faces.index_update()
        bm.normal_update()
        return bm
    except Exception:
        bm.free()
        raise

aabb_candidate_pairs = []
needed_for_intersections = set()
if "intersections" in checks:
    aabbs = [world_aabb(obj) for obj in targets]
    for i in range(len(targets)):
        if aabbs[i] is None:
            continue
        for j in range(i + 1, len(targets)):
            if aabbs[j] is None:
                continue
            if aabb_overlaps(aabbs[i][0], aabbs[i][1], aabbs[j][0], aabbs[j][1], epsilon):
                aabb_candidate_pairs.append((i, j))
                needed_for_intersections.add(i)
                needed_for_intersections.add(j)

need_local_checks = bool(checks & {"topology", "normals", "self_intersections"})
per_object = {}
intersections = []
bvh_cache = {}

try:
    for i, obj in enumerate(targets):
        entry = {}
        need_bm = need_local_checks or (i in needed_for_intersections)
        if not need_bm:
            per_object[obj.name] = entry
            continue
        bm = load_bmesh(obj)
        keep_bm = False
        try:
            if "topology" in checks:
                sides = [len(f.verts) for f in bm.faces]
                non_manifold = [e.index for e in bm.edges if not e.is_manifold and not e.is_boundary]
                boundary = [e.index for e in bm.edges if e.is_boundary]
                loose_verts = [v.index for v in bm.verts if not v.link_edges]
                loose_edges = sum(1 for e in bm.edges if not e.link_faces)
                degenerate = [f.index for f in bm.faces if f.calc_area() <= 1e-12]
                entry["topology"] = {
                    "vertices": len(bm.verts),
                    "edges": len(bm.edges),
                    "faces": len(bm.faces),
                    "quads": sides.count(4),
                    "tris": sides.count(3),
                    "ngons": sum(1 for n in sides if n > 4),
                    "non_manifold_edges": len(non_manifold),
                    "non_manifold_edge_indices": non_manifold[:max_indices],
                    "boundary_edges": len(boundary),
                    "boundary_edge_indices": boundary[:max_indices],
                    "loose_vertices": len(loose_verts),
                    "loose_vertex_indices": loose_verts[:max_indices],
                    "loose_edges": loose_edges,
                    "degenerate_faces": len(degenerate),
                    "degenerate_face_indices": degenerate[:max_indices],
                    "truncated": any(
                        len(lst) > max_indices
                        for lst in (non_manifold, boundary, loose_verts, degenerate)
                    ),
                }

            if "normals" in checks:
                inconsistent_edges = [e.index for e in bm.edges if e.is_manifold and not e.is_contiguous]
                negative_scale = bool(obj.matrix_world.determinant() < 0)
                bm_copy = bm.copy()
                try:
                    bm_copy.faces.ensure_lookup_table()
                    bm_copy.normal_update()
                    before_normals = [f.normal.copy() for f in bm_copy.faces]
                    if bm_copy.faces:
                        bmesh.ops.recalc_face_normals(bm_copy, faces=list(bm_copy.faces))
                        bm_copy.normal_update()
                    flipped = [
                        idx for idx, (bn, f) in enumerate(zip(before_normals, bm_copy.faces))
                        if bn.length > 0 and f.normal.length > 0 and bn.dot(f.normal) < 0
                    ]
                finally:
                    bm_copy.free()
                entry["normals"] = {
                    "inconsistent_normal_edges": len(inconsistent_edges),
                    "inconsistent_edge_indices": inconsistent_edges[:max_indices],
                    "flipped_faces": len(flipped),
                    "flipped_face_indices": flipped[:max_indices],
                    "negative_scale": negative_scale,
                    "truncated": len(inconsistent_edges) > max_indices or len(flipped) > max_indices,
                }

            need_bvh = ("self_intersections" in checks) or (i in needed_for_intersections)
            if need_bvh:
                if len(bm.faces) > 0:
                    bmesh.ops.transform(bm, matrix=obj.matrix_world, verts=bm.verts)
                    bm.faces.ensure_lookup_table()
                    bvh = BVHTree.FromBMesh(bm, epsilon=epsilon)
                else:
                    bvh = None

                if "self_intersections" in checks:
                    if bvh is not None:
                        face_verts = [frozenset(v.index for v in f.verts) for f in bm.faces]
                        filtered_pairs = []
                        hit_face_set = set()
                        for f1, f2 in bvh.overlap(bvh):
                            if f1 >= f2:
                                continue
                            if face_verts[f1] & face_verts[f2]:
                                continue
                            filtered_pairs.append([f1, f2])
                            hit_face_set.add(f1)
                            hit_face_set.add(f2)
                        hit_faces = sorted(hit_face_set)
                        entry["self_intersections"] = {
                            "self_intersecting_pair_count": len(filtered_pairs),
                            "self_intersecting_face_count": len(hit_faces),
                            "self_intersecting_face_indices": hit_faces[:max_indices],
                            "sample_pairs": filtered_pairs[:max_indices],
                            "truncated": (
                                len(hit_faces) > max_indices or len(filtered_pairs) > max_indices
                            ),
                        }
                    else:
                        entry["self_intersections"] = {
                            "self_intersecting_pair_count": 0,
                            "self_intersecting_face_count": 0,
                            "self_intersecting_face_indices": [],
                            "sample_pairs": [],
                            "truncated": False,
                        }

                if i in needed_for_intersections and bvh is not None:
                    bvh_cache[i] = (bm, bvh)
                    keep_bm = True
        finally:
            if not keep_bm:
                bm.free()
        per_object[obj.name] = entry

    if "intersections" in checks:
        for i, j in aabb_candidate_pairs:
            if i not in bvh_cache or j not in bvh_cache:
                continue
            bm_a, bvh_a = bvh_cache[i]
            bm_b, bvh_b = bvh_cache[j]
            pairs = bvh_a.overlap(bvh_b)
            if not pairs:
                continue
            faces_a = sorted({p[0] for p in pairs})
            faces_b = sorted({p[1] for p in pairs})
            verts_a = sorted({v.index for fi in faces_a for v in bm_a.faces[fi].verts})
            verts_b = sorted({v.index for fi in faces_b for v in bm_b.faces[fi].verts})
            intersections.append({
                "object_a": targets[i].name,
                "object_b": targets[j].name,
                "overlapping_pair_count": len(pairs),
                "object_a_face_count": len(faces_a),
                "object_b_face_count": len(faces_b),
                "object_a_vertex_count": len(verts_a),
                "object_b_vertex_count": len(verts_b),
                "object_a_face_indices": faces_a[:max_indices],
                "object_b_face_indices": faces_b[:max_indices],
                "object_a_vertex_indices": verts_a[:max_indices],
                "object_b_vertex_indices": verts_b[:max_indices],
                "truncated": any(
                    len(lst) > max_indices for lst in (faces_a, faces_b, verts_a, verts_b)
                ),
            })
finally:
    for bm_cached, _ in bvh_cache.values():
        bm_cached.free()

result = {
    "evaluated": evaluated,
    "epsilon": epsilon,
    "checks": checks_list,
    "objects": per_object,
}
if "intersections" in checks:
    result["aabb_candidate_pair_count"] = len(aabb_candidate_pairs)
    result["intersections"] = intersections
return result
'''


# Deterministic mesh cleanup, normal recalculation, and clipping-mask setup.
# Returns before/after JSON telemetry and preserves Edit Mode state on exit.
REPAIR_MESH = r'''
import bpy, bmesh
from mathutils.bvhtree import BVHTree

scene = bpy.context.scene
object_name = ARGS.get("object_name") or ""
operations = list(ARGS.get("operations") or ())
merge_distance = max(0.0, float(ARGS.get("merge_distance") if ARGS.get("merge_distance") is not None else 0.0001))
recalc_inside = bool(ARGS.get("recalc_inside", False))
clipping_target_names = list(ARGS.get("clipping_targets") or ())
mask_group_name = ARGS.get("mask_group_name")
raw_rings = ARGS.get("mask_grow_rings")
mask_grow_rings = max(0, int(1 if raw_rings is None else raw_rings))
mask_epsilon = max(0.0, float(ARGS.get("mask_epsilon") or 0.0))
copy_object = bool(ARGS.get("copy_object", False))

src_obj = bpy.data.objects.get(object_name)
if src_obj is None:
    return {"error": f"No object named {object_name!r}"}
if src_obj.type != "MESH":
    return {"error": f"Object {object_name!r} is not a mesh ({src_obj.type})"}

targets = []
if "mask_intersections" in operations:
    if not clipping_target_names:
        return {"error": "clipping_targets is required when 'mask_intersections' is requested"}
    seen_targets = set()
    for tname in clipping_target_names:
        if tname in seen_targets:
            continue
        seen_targets.add(tname)
        t_obj = bpy.data.objects.get(tname)
        if t_obj is None:
            return {"error": f"No clipping target object named {tname!r}"}
        if t_obj.type != "MESH":
            return {"error": f"Clipping target {tname!r} is not a mesh ({t_obj.type})"}
        if t_obj == src_obj:
            return {"error": f"Clipping target {tname!r} cannot be the same object as {object_name!r}"}
        targets.append(t_obj)

def _mesh_stats(obj):
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        bm.normal_update()
        bm_copy = bm.copy()
        try:
            bm_copy.faces.ensure_lookup_table()
            bm_copy.normal_update()
            before_n = [f.normal.copy() for f in bm_copy.faces]
            if bm_copy.faces:
                bmesh.ops.recalc_face_normals(bm_copy, faces=list(bm_copy.faces))
                bm_copy.normal_update()
            flipped = sum(
                1 for bn, f in zip(before_n, bm_copy.faces)
                if bn.length > 0 and f.normal.length > 0 and bn.dot(f.normal) < 0
            )
        finally:
            bm_copy.free()
        return {
            "vertices": len(bm.verts),
            "edges": len(bm.edges),
            "faces": len(bm.faces),
            "non_manifold_edges": sum(1 for e in bm.edges if not e.is_manifold and not e.is_boundary),
            "boundary_edges": sum(1 for e in bm.edges if e.is_boundary),
            "inconsistent_normal_edges": sum(1 for e in bm.edges if e.is_manifold and not e.is_contiguous),
            "loose_vertices": sum(1 for v in bm.verts if not v.link_edges),
            "degenerate_faces": sum(1 for f in bm.faces if f.calc_area() <= 1e-12),
            "flipped_faces": flipped,
        }
    finally:
        bm.free()

prev_active = bpy.context.view_layer.objects.active
src_was_edit = src_obj.mode == "EDIT"
if src_was_edit:
    src_obj.update_from_editmode()
    bpy.context.view_layer.objects.active = src_obj
    bpy.ops.object.mode_set(mode="OBJECT")

try:
    if copy_object:
        work_obj = src_obj.copy()
        work_obj.data = src_obj.data.copy()
        work_obj.name = f"{src_obj.name}_repaired"
        collections = list(src_obj.users_collection) or [scene.collection]
        for coll in collections:
            coll.objects.link(work_obj)
    else:
        work_obj = src_obj

    before = _mesh_stats(work_obj)
    applied = []

    for op in operations:
        if op == "merge_by_distance":
            bm = bmesh.new()
            try:
                bm.from_mesh(work_obj.data)
                before_v = len(bm.verts)
                bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=merge_distance)
                vertices_merged = before_v - len(bm.verts)
                bm.to_mesh(work_obj.data)
                work_obj.data.update()
            finally:
                bm.free()
            applied.append({
                "operation": op,
                "merge_distance": merge_distance,
                "vertices_merged": vertices_merged,
            })

        elif op == "dissolve_degenerate":
            bm = bmesh.new()
            try:
                bm.from_mesh(work_obj.data)
                before_e = len(bm.edges)
                before_f = len(bm.faces)
                bmesh.ops.dissolve_degenerate(bm, edges=list(bm.edges), dist=merge_distance)
                edges_removed = before_e - len(bm.edges)
                faces_removed = before_f - len(bm.faces)
                bm.to_mesh(work_obj.data)
                work_obj.data.update()
            finally:
                bm.free()
            applied.append({
                "operation": op,
                "dist": merge_distance,
                "edges_removed": edges_removed,
                "faces_removed": faces_removed,
            })

        elif op == "delete_loose":
            bm = bmesh.new()
            try:
                bm.from_mesh(work_obj.data)
                before_v = len(bm.verts)
                before_e = len(bm.edges)
                loose_edges = [e for e in bm.edges if not e.link_faces]
                if loose_edges:
                    bmesh.ops.delete(bm, geom=loose_edges, context="EDGES")
                loose_verts = [v for v in bm.verts if not v.link_edges]
                if loose_verts:
                    bmesh.ops.delete(bm, geom=loose_verts, context="VERTS")
                edges_removed = before_e - len(bm.edges)
                verts_removed = before_v - len(bm.verts)
                bm.to_mesh(work_obj.data)
                work_obj.data.update()
            finally:
                bm.free()
            applied.append({
                "operation": op,
                "loose_vertices_removed": verts_removed,
                "loose_edges_removed": edges_removed,
            })

        elif op == "recalculate_normals":
            bm = bmesh.new()
            try:
                bm.from_mesh(work_obj.data)
                bm.faces.ensure_lookup_table()
                bm.normal_update()
                before_n = [f.normal.copy() for f in bm.faces]
                if bm.faces:
                    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
                    if recalc_inside:
                        bmesh.ops.reverse_faces(bm, faces=list(bm.faces))
                    bm.normal_update()
                faces_flipped = sum(
                    1 for bn, f in zip(before_n, bm.faces)
                    if bn.length > 0 and f.normal.length > 0 and bn.dot(f.normal) < 0
                )
                bm.to_mesh(work_obj.data)
                work_obj.data.update()
            finally:
                bm.free()
            applied.append({
                "operation": op,
                "inside": recalc_inside,
                "faces_flipped": faces_flipped,
            })

        elif op == "mask_intersections":
            depsgraph = bpy.context.evaluated_depsgraph_get()
            bm_inner = bmesh.new()
            deformed_positions_used = False
            try:
                bm_inner.from_mesh(work_obj.data)
                bm_inner.verts.ensure_lookup_table()
                bm_inner.faces.ensure_lookup_table()
                bm_inner.verts.index_update()
                bm_inner.faces.index_update()
                if any(m.type != "MASK" for m in work_obj.modifiers):
                    ev = work_obj.evaluated_get(depsgraph)
                    ev_mesh = ev.to_mesh()
                    if ev_mesh is not None:
                        try:
                            if len(ev_mesh.vertices) == len(bm_inner.verts):
                                for v_dst, v_src in zip(bm_inner.verts, ev_mesh.vertices):
                                    v_dst.co = v_src.co.copy()
                                deformed_positions_used = True
                        finally:
                            ev.to_mesh_clear()

                hit_faces = set()
                if len(bm_inner.faces) > 0:
                    bmesh.ops.transform(bm_inner, matrix=work_obj.matrix_world, verts=bm_inner.verts)
                    bm_inner.faces.ensure_lookup_table()
                    bvh_inner = BVHTree.FromBMesh(bm_inner, epsilon=mask_epsilon)
                    for t_obj in targets:
                        if t_obj.mode == "EDIT":
                            t_obj.update_from_editmode()
                        bm_t = bmesh.new()
                        try:
                            bm_t.from_object(t_obj, depsgraph)
                            if len(bm_t.faces) == 0:
                                continue
                            bmesh.ops.transform(bm_t, matrix=t_obj.matrix_world, verts=bm_t.verts)
                            bm_t.faces.ensure_lookup_table()
                            bvh_t = BVHTree.FromBMesh(bm_t, epsilon=mask_epsilon)
                            hit_faces |= {p[0] for p in bvh_inner.overlap(bvh_t)}
                        finally:
                            bm_t.free()

                seed_verts = {v.index for fi in hit_faces for v in bm_inner.faces[fi].verts}
                masked_verts = set(seed_verts)
                frontier = set(seed_verts)
                for _ in range(mask_grow_rings):
                    next_frontier = set()
                    for vi in frontier:
                        vert = bm_inner.verts[vi]
                        for edge in vert.link_edges:
                            other_idx = edge.other_vert(vert).index
                            if other_idx not in masked_verts:
                                masked_verts.add(other_idx)
                                next_frontier.add(other_idx)
                    if not next_frontier:
                        break
                    frontier = next_frontier
            finally:
                bm_inner.free()

            default_group = (
                f"MCP_HideClipped_{targets[0].name}" if len(targets) == 1 else "MCP_HideClipped"
            )
            group_name = mask_group_name or default_group
            vg = work_obj.vertex_groups.get(group_name)
            if vg is not None:
                all_v = [v.index for v in work_obj.data.vertices]
                if all_v:
                    vg.remove(all_v)
            else:
                vg = work_obj.vertex_groups.new(name=group_name)
            if masked_verts:
                vg.add(sorted(masked_verts), 1.0, "REPLACE")

            mod_name = f"MCP_Mask_{group_name}"
            mod = next(
                (
                    m for m in work_obj.modifiers
                    if m.type == "MASK" and (m.vertex_group == group_name or m.name == mod_name)
                ),
                None,
            )
            if mod is None:
                mod = work_obj.modifiers.new(name=mod_name, type="MASK")
            mod.mode = "VERTEX_GROUP"
            mod.vertex_group = group_name
            mod.invert_vertex_group = True

            applied.append({
                "operation": op,
                "clipping_targets": [t.name for t in targets],
                "vertex_group": group_name,
                "modifier_name": mod.name,
                "intersecting_face_count": len(hit_faces),
                "seed_vertex_count": len(seed_verts),
                "masked_vertex_count": len(masked_verts),
                "grow_rings": mask_grow_rings,
                "deformed_positions_used": deformed_positions_used,
            })

    after = _mesh_stats(work_obj)
    return {
        "source_object": src_obj.name,
        "object": work_obj.name,
        "copied": copy_object,
        "operations": applied,
        "before": before,
        "after": after,
    }
finally:
    if src_was_edit:
        try:
            bpy.context.view_layer.objects.active = src_obj
            bpy.ops.object.mode_set(mode="EDIT")
        except Exception:
            pass
    try:
        bpy.context.view_layer.objects.active = prev_active
    except Exception:
        pass
'''

