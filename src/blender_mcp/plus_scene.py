"""Blender-side scene operations. The caller serializes requests per project.

Part scripts are trusted, additive builders. They may read dependencies but must
create independent objects, never mutate existing data or reset the scene.
"""

import hashlib
import json
from graphlib import TopologicalSorter
from pathlib import Path
from uuid import uuid4

import bpy
import numpy as np

from plus_shared import inside


def _state_path(state, name):
    path = inside(state, name)
    if path != state / name or path.parent != state:
        raise ValueError("Unexpected scene cache path")
    return path


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _hash_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write(path, value):
    temp = path.with_name(uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf8") as stream:
            json.dump(value, stream, sort_keys=True)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _geometry(mesh):
    digest = hashlib.sha256()
    for items, attr, width, dtype in (
        (mesh.vertices, "co", 3, np.float32),
        (mesh.edges, "vertices", 2, np.int32),
        (mesh.loops, "vertex_index", 1, np.int32),
        (mesh.polygons, "loop_total", 1, np.int32),
        (mesh.polygons, "material_index", 1, np.int32),
        (mesh.polygons, "use_smooth", 1, np.bool_),
    ):
        buf = np.empty(len(items) * width, dtype=dtype)
        items.foreach_get(attr, buf)
        digest.update(str(len(items)).encode())
        digest.update(buf)
    for layer in mesh.uv_layers:
        buf = np.empty(len(layer.uv) * 2, dtype=np.float32)
        layer.uv.foreach_get("vector", buf)
        digest.update(layer.name.encode())
        digest.update(buf)
    return digest.hexdigest()


def _settings(item):
    """Stable scalar RNA values, excluding runtime and datablock identity."""
    return {
        prop.identifier: getattr(item, prop.identifier)
        for prop in item.bl_rna.properties
        if not prop.is_readonly and prop.type in {"FLOAT", "INT", "BOOLEAN", "ENUM"}
        and not getattr(prop, "is_array", False) and not getattr(prop, "is_enum_flag", False)
    }


def _material(mat):
    if mat is None:
        return None
    shader = []
    if mat.node_tree:
        for node in mat.node_tree.nodes:
            sockets = []
            for socket in node.inputs:
                value = getattr(socket, "default_value", None)
                if isinstance(value, bpy.types.ID):
                    value = value.name_full
                elif value is not None and not isinstance(value, (str, float, int)):
                    value = list(value)
                sockets.append(value)
            image = getattr(node, "image", None)
            shader.append([node.name, node.type, sockets, image.filepath if image else None,
                           _settings(node)])
        shader.extend([link.from_node.name, link.from_socket.identifier,
                       link.to_node.name, link.to_socket.identifier] for link in mat.node_tree.links)
    return [mat.name, list(mat.diffuse_color), mat.metallic, mat.roughness, _digest(shader)]


def _snapshot(objects):
    bpy.context.view_layer.update()
    result = {}
    for obj in objects:
        fields = {
            "type": obj.type,
            "transform": [v for row in obj.matrix_world for v in row],
            "parent": obj.parent.name if obj.parent else None,
            "visibility": [obj.hide_render, obj.hide_viewport, obj.hide_get()],
            "materials": [_material(slot.material) for slot in obj.material_slots],
            "modifiers": [[m.type, _settings(m)] for m in obj.modifiers],
        }
        if obj.type == "MESH":
            fields["geometry"] = _geometry(obj.data)
        elif obj.type in {"LIGHT", "CAMERA", "CURVE", "FONT"}:
            fields["data"] = _settings(obj.data)
            if obj.type == "FONT":
                fields["text"] = obj.data.body
        result[obj.name_full] = fields
    return result


def _diff(state, request):
    path = _state_path(state, "snapshot-" + _digest(request.get("snapshot", "default")) + ".json")
    baseline = not path.exists()
    old = {} if baseline else json.loads(path.read_text(encoding="utf8"))
    new = _snapshot(bpy.context.scene.objects)
    fields = {
        name: sorted(k for k in new[name].keys() | old[name].keys()
                     if new[name].get(k) != old[name].get(k))
        for name in old.keys() & new.keys() if old[name] != new[name]
    }
    if request.get("update", True):
        _write(path, new)
    return dict(added=sorted(new.keys() - old.keys()), removed=sorted(old.keys() - new.keys()),
                changed=sorted(fields), fields=fields, baseline=baseline)


def _pixels(path):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        w, h = image.size
        if not w or not h or len(image.pixels) != w * h * 4:
            raise ValueError("Expected a readable RGBA image")
        pixels = np.empty(w * h * 4, dtype=np.float32)
        image.pixels.foreach_get(pixels)
        return pixels.reshape(h, w, 4)
    finally:
        bpy.data.images.remove(image)


def _crop(root, state, request):
    pad, threshold = request.get("padding", 8), request.get("threshold", 0.01)
    if (type(pad) is not int or pad < 0 or type(threshold) not in (float, int)
            or not 0 <= threshold <= 1):
        raise ValueError("Expected nonnegative integer padding and threshold in [0, 1]")
    before = _pixels(inside(root, request["before"]))
    after = _pixels(inside(root, request["after"]))
    if before.shape != after.shape:
        raise ValueError("Image sizes differ")
    h, w, _ = after.shape
    np.subtract(before, after, out=before)
    mask = np.abs(before, out=before).max(axis=2) > threshold
    count = int(mask.sum())
    if not count:
        return dict(path=None, bbox=None, changed_pixels=0)
    rows, cols = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    x0, x1 = max(0, int(cols[0]) - pad), min(w, int(cols[-1]) + pad + 1)
    y0, y1 = max(0, int(rows[0]) - pad), min(h, int(rows[-1]) + pad + 1)
    dest = state / f"crop-{uuid4().hex}.png"
    image = bpy.data.images.new("MCP crop", width=x1 - x0, height=y1 - y0, alpha=True)
    try:
        image.pixels.foreach_set(after[y0:y1, x0:x1].ravel())
        image.file_format = "PNG"
        image.filepath_raw = str(dest)
        image.save()
    finally:
        bpy.data.images.remove(image)
    return dict(path=dest.relative_to(root).as_posix(), bbox=[x0, h - y1, x1, h - y0],
                changed_pixels=count)


def _plan(root, parts):
    if not isinstance(parts, dict) or not parts:
        raise ValueError("Expected a nonempty parts mapping")
    graph, keys = {}, {}
    for name, spec in parts.items():
        if not isinstance(spec, dict) or not isinstance(name, str):
            raise ValueError("Expected named part specifications")
        deps = spec.get("depends_on", [])
        if not name or not isinstance(deps, list) or not set(deps) <= parts.keys():
            raise ValueError(f"Invalid part or missing dependency for {name}")
        graph[name] = deps
    for name in TopologicalSorter(graph).static_order():
        spec = parts[name]
        script = inside(root, spec["script"], ".py")
        if not isinstance(spec.get("inputs", []), list):
            raise ValueError(f"Expected a Python script and list of inputs for {name}")
        files = [script] + [inside(root, f) for f in spec.get("inputs", [])]
        keys[name] = _digest([bpy.app.version, name, spec, [_hash_file(f) for f in files],
                              [keys[d] for d in graph[name]]])
    return keys


def _replace(root, state, name, script, dependencies, owner, old, cache, key):
    """Stage one replacement while retaining the original objects on failure."""
    from plus_ops import _script

    scene = bpy.context.scene
    if any(o.library or len(o.users_scene) != 1 or o.mode != "OBJECT" for o in old):
        raise ValueError(f"Cannot replace shared, linked or edited objects for {name}")
    if len({o.get("_mcp_member") for o in old}) != len(old):
        raise ValueError(f"Duplicate managed objects in {name}, refusing to remove copies")
    originals = [(o, o.name) for o in old]
    before = set(bpy.data.objects)
    try:
        for obj in old:
            obj.name = uuid4().hex
        if cache:
            with bpy.data.libraries.load(str(cache), link=False) as (src, dst):
                dst.objects = list(src.objects)
            for obj in dst.objects:
                scene.collection.objects.link(obj)
        else:
            _script(root, {"script": script}, dict(bpy=bpy, part=name, dependencies=dependencies))
        created = sorted(set(bpy.data.objects) - before, key=lambda o: o.name)
        if not created or any(o.library or o.name not in scene.objects for o in created):
            raise ValueError(f"Expected independent new local scene objects for {name}")
        # Blender may uniquify names of appended materials and objects. Keep
        # the expected signature with this instance, not with the library.
        signature = _digest(_snapshot(created))
        for obj in created:
            obj["_mcp_part"] = owner
            obj["_mcp_source"] = key
            obj["_mcp_state"] = signature
            obj["_mcp_member"] = uuid4().hex
        if not cache:
            cache = state / f"{uuid4().hex}.blend"
            bpy.data.libraries.write(str(cache), set(created), path_remap="ABSOLUTE")
            with bpy.data.libraries.load(str(cache), link=False) as (src, _):
                names = sorted(src.objects)
            if names != [obj.name for obj in created]:
                cache.unlink()
                raise ValueError(f"{name} references objects outside its own part")
            _write(_state_path(state, key + ".json"),
                   dict(file=cache.name, sha256=_hash_file(cache)))
    except BaseException as exc:
        for obj in set(bpy.data.objects) - before:
            bpy.data.objects.remove(obj, do_unlink=True)
        for obj, original in originals:
            obj.name = original
        if isinstance(exc, SystemExit):
            raise RuntimeError(f"Builder for {name} exited early") from exc
        raise
    for obj in old:
        bpy.data.objects.remove(obj, do_unlink=True)
    return created


def _rebuild(root, state, request):
    if bpy.context.mode != "OBJECT":
        raise ValueError("Switch to Object Mode before rebuilding")
    parts = request["parts"]
    keys = _plan(root, parts)
    managed = {}
    for obj in bpy.context.scene.objects:
        tag = obj.get("_mcp_part")
        if isinstance(tag, str):
            managed.setdefault(tag, []).append(obj)
    live, rebuilt, restored, skipped = {}, [], [], []
    for name, key in keys.items():
        spec = parts[name]
        owner = _digest([str(root), name])
        old = sorted(managed.get(owner, []), key=lambda o: o.name)
        meta = _state_path(state, key + ".json")
        cache = None
        if meta.exists() and not request.get("force", False):
            info = json.loads(meta.read_text(encoding="utf8"))
            if (old and all(o.get("_mcp_source") == key for o in old)
                    and _digest(_snapshot(old)) == old[0].get("_mcp_state")):
                skipped.append(name)
                live[name] = old
                continue
            library = _state_path(state, info["file"])
            if library.is_file() and _hash_file(library) == info["sha256"]:
                cache = library
        deps = {dep: live[dep] for dep in spec.get("depends_on", [])}
        live[name] = _replace(root, state, name, spec["script"],
                              deps, owner, old, cache, key)
        (restored if cache else rebuilt).append(name)
    return dict(rebuilt=rebuilt, restored=restored, skipped=skipped,
                objects={name: [o.name for o in items] for name, items in live.items()})


def run(root: Path, request: dict) -> dict:
    root = root.resolve(strict=True)
    state = inside(root, ".blender-mcp/scene")
    if state != root / ".blender-mcp/scene":
        raise ValueError("Unexpected scene state directory")
    state.mkdir(parents=True, exist_ok=True)
    op = request["op"]
    if op == "diff":
        return _diff(state, request)
    if op == "crop":
        return _crop(root, state, request)
    if op == "rebuild":
        return _rebuild(root, state, request)
    raise ValueError(f"Unknown scene operation: {op}")
