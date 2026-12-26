"""Unit tests for face_orientation look pass, topology normals, diagnose_geometry, and repair_mesh."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import json
import math
import sys
import types

import pytest

from blender_mcp import blender_scripts, server


def _exec_script(script: str, args: dict) -> dict:
    code = blender_scripts.build(script, args)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(code, {})
    return blender_scripts.parse_result(out.getvalue())


class _Vec:
    def __init__(self, coords=(0.0, 0.0, 0.0)):
        if isinstance(coords, _Vec):
            coords = coords._c
        self._c = [float(coords[0]), float(coords[1]), float(coords[2])]

    @property
    def x(self):
        return self._c[0]

    @property
    def y(self):
        return self._c[1]

    @property
    def z(self):
        return self._c[2]

    @property
    def length(self):
        return math.sqrt(sum(v * v for v in self._c))

    def copy(self):
        return _Vec(self._c)

    def dot(self, other):
        return sum(a * b for a, b in zip(self._c, other._c))

    def normalized(self):
        ln = self.length
        return _Vec([v / ln for v in self._c]) if ln else _Vec((0.0, 0.0, 0.0))

    def to_track_quat(self, *_a):
        return types.SimpleNamespace(to_matrix=lambda: types.SimpleNamespace(to_4x4=lambda: _Mat()))

    def __add__(self, other):
        return _Vec([a + b for a, b in zip(self._c, other._c)])

    def __sub__(self, other):
        return _Vec([a - b for a, b in zip(self._c, other._c)])

    def __mul__(self, scalar):
        return _Vec([a * scalar for a in self._c])

    def __truediv__(self, scalar):
        return _Vec([a / scalar for a in self._c])

    def __getitem__(self, idx):
        return self._c[idx]

    def __iter__(self):
        return iter(self._c)


class _Mat:
    def __init__(self, rows=None, offset=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0)):
        if rows is not None:
            self.rows = [list(r) for r in rows]
        else:
            sx, sy, sz = scale
            ox, oy, oz = offset
            self.rows = [
                [sx, 0.0, 0.0, ox],
                [0.0, sy, 0.0, oy],
                [0.0, 0.0, sz, oz],
                [0.0, 0.0, 0.0, 1.0],
            ]

    @classmethod
    def Translation(cls, vec):
        return cls(offset=(vec[0], vec[1], vec[2]))

    def copy(self):
        return _Mat(self.rows)

    def inverted(self):
        return self.copy()

    def determinant(self):
        r = self.rows
        return (
            r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1])
            - r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0])
            + r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0])
        )

    def __matmul__(self, other):
        if isinstance(other, _Vec):
            r = self.rows
            return _Vec((
                r[0][0] * other[0] + r[0][1] * other[1] + r[0][2] * other[2] + r[0][3],
                r[1][0] * other[0] + r[1][1] * other[1] + r[1][2] * other[2] + r[1][3],
                r[2][0] * other[0] + r[2][1] * other[1] + r[2][2] * other[2] + r[2][3],
            ))
        return self.copy()


class _FakeList(list):
    def ensure_lookup_table(self):
        pass

    def index_update(self):
        for idx, item in enumerate(self):
            item.index = idx


class _BMVert:
    def __init__(self, index, co=(0.0, 0.0, 0.0)):
        self.index = index
        self.co = _Vec(co)
        self.link_edges = []
        self.is_boundary = False


class _BMEdge:
    def __init__(self, index, verts, *, link_faces=None, is_manifold=True, is_boundary=False, is_contiguous=True):
        self.index = index
        self.verts = tuple(verts)
        self.link_faces = list(link_faces) if link_faces is not None else []
        self.is_manifold = is_manifold
        self.is_boundary = is_boundary
        self.is_contiguous = is_contiguous

    def other_vert(self, vert):
        return self.verts[1] if self.verts[0] is vert else self.verts[0]


class _BMFace:
    def __init__(self, index, verts, *, normal=(0.0, 0.0, 1.0), area=1.0, flipped_on_recalc=False):
        self.index = index
        self.verts = list(verts)
        self.normal = _Vec(normal)
        self._area = float(area)
        self._flipped_on_recalc = flipped_on_recalc

    def calc_area(self):
        return self._area


class _FakeMeshData:
    def __init__(
        self,
        name,
        *,
        verts=None,
        edges=None,
        faces=None,
        doubles_to_remove=0,
        degenerate_to_remove=(0, 0),
    ):
        self.name = name
        self.verts_spec = list(verts or [])
        self.edges_spec = list(edges or [])
        self.faces_spec = list(faces or [])
        self.vertices = [types.SimpleNamespace(index=i, co=_Vec(v)) for i, v in enumerate(self.verts_spec)]
        self.doubles_to_remove = doubles_to_remove
        self.degenerate_to_remove = degenerate_to_remove
        self.to_mesh_calls = 0
        self.update_calls = 0

    def copy(self):
        return _FakeMeshData(
            f"{self.name}_copy",
            verts=list(self.verts_spec),
            edges=[dict(e) for e in self.edges_spec],
            faces=[dict(f) for f in self.faces_spec],
            doubles_to_remove=self.doubles_to_remove,
            degenerate_to_remove=self.degenerate_to_remove,
        )

    def update(self):
        self.update_calls += 1


class _FakeBMesh:
    allocated: list["_FakeBMesh"] = []
    transforms: list[tuple[str | None, _Mat]] = []
    recalc_calls: int = 0
    reverse_calls: int = 0
    ops_order: list[str] = []

    def __init__(self):
        self.verts = _FakeList()
        self.edges = _FakeList()
        self.faces = _FakeList()
        self.freed = False
        self.source_name = None
        self.source_mesh = None
        _FakeBMesh.allocated.append(self)

    def _populate_from_mesh(self, mesh: _FakeMeshData, obj_name: str | None = None):
        self.source_mesh = mesh
        self.source_name = obj_name or mesh.name
        self.verts = _FakeList(_BMVert(i, co) for i, co in enumerate(mesh.verts_spec))
        self.edges = _FakeList()
        self.faces = _FakeList()
        for idx, spec in enumerate(mesh.faces_spec):
            fverts = [self.verts[vi] for vi in spec["verts"]]
            self.faces.append(
                _BMFace(
                    idx,
                    fverts,
                    normal=spec.get("normal", (0.0, 0.0, 1.0)),
                    area=spec.get("area", 1.0),
                    flipped_on_recalc=spec.get("flipped_on_recalc", False),
                )
            )
        for idx, spec in enumerate(mesh.edges_spec):
            everts = [self.verts[vi] for vi in spec["verts"]]
            link_faces = [self.faces[fi] for fi in spec.get("link_faces", [])]
            edge = _BMEdge(
                idx,
                everts,
                link_faces=link_faces,
                is_manifold=spec.get("is_manifold", True),
                is_boundary=spec.get("is_boundary", False),
                is_contiguous=spec.get("is_contiguous", True),
            )
            self.edges.append(edge)
            for v in everts:
                v.link_edges.append(edge)

    def from_mesh(self, mesh):
        self._populate_from_mesh(mesh)

    def from_object(self, obj, _depsgraph):
        self._populate_from_mesh(obj.eval_data or obj.data, obj_name=obj.name)

    def copy(self):
        clone = _FakeBMesh()
        clone.source_name = self.source_name
        clone.source_mesh = self.source_mesh
        clone.verts = _FakeList(_BMVert(v.index, v.co) for v in self.verts)
        clone.faces = _FakeList(
            _BMFace(
                f.index,
                [clone.verts[v.index] for v in f.verts],
                normal=f.normal,
                area=f._area,
                flipped_on_recalc=f._flipped_on_recalc,
            )
            for f in self.faces
        )
        for e in self.edges:
            everts = [clone.verts[v.index] for v in e.verts]
            link_faces = [clone.faces[f.index] for f in e.link_faces]
            ne = _BMEdge(
                e.index,
                everts,
                link_faces=link_faces,
                is_manifold=e.is_manifold,
                is_boundary=e.is_boundary,
                is_contiguous=e.is_contiguous,
            )
            clone.edges.append(ne)
            for v in everts:
                v.link_edges.append(ne)
        return clone

    def normal_update(self):
        pass

    def to_mesh(self, mesh):
        mesh.to_mesh_calls += 1
        mesh.verts_spec = [tuple(v.co) for v in self.verts]
        mesh.vertices = [types.SimpleNamespace(index=i, co=v.co.copy()) for i, v in enumerate(self.verts)]
        mesh.edges_spec = [
            {
                "verts": [v.index for v in e.verts],
                "link_faces": [f.index for f in e.link_faces],
                "is_manifold": e.is_manifold,
                "is_boundary": e.is_boundary,
                "is_contiguous": e.is_contiguous,
            }
            for e in self.edges
        ]
        mesh.faces_spec = [
            {
                "verts": [v.index for v in f.verts],
                "normal": tuple(f.normal),
                "area": f._area,
                "flipped_on_recalc": f._flipped_on_recalc,
            }
            for f in self.faces
        ]

    def clear(self):
        self.verts = _FakeList()
        self.edges = _FakeList()
        self.faces = _FakeList()

    def free(self):
        self.freed = True


class _FakeVertexGroup:
    def __init__(self, name):
        self.name = name
        self.weights: dict[int, float] = {}
        self.remove_calls = 0

    def remove(self, indices):
        self.remove_calls += 1
        for i in indices:
            self.weights.pop(i, None)

    def add(self, indices, weight, _mode):
        for i in indices:
            self.weights[i] = weight


class _FakeVertexGroups(list):
    def get(self, name):
        return next((g for g in self if g.name == name), None)

    def new(self, *, name):
        vg = _FakeVertexGroup(name)
        self.append(vg)
        return vg


class _FakeModifier:
    def __init__(self, name, mod_type):
        self.name = name
        self.type = mod_type
        self.mode = None
        self.vertex_group = None
        self.invert_vertex_group = False
        self.show_viewport = True


class _FakeModifiers(list):
    def new(self, name, type):
        mod = _FakeModifier(name, type)
        self.append(mod)
        return mod


class _FakeCollection:
    def __init__(self):
        self.linked = []
        self.objects = types.SimpleNamespace(link=lambda obj: self.linked.append(obj))


class _FakeObject:
    def __init__(
        self,
        name,
        *,
        obj_type="MESH",
        data=None,
        eval_data=None,
        bound_box=None,
        matrix_world=None,
        visible=True,
        mode="OBJECT",
        deformed_verts=None,
    ):
        self.name = name
        self.type = obj_type
        self.data = data
        self.eval_data = eval_data
        self.bound_box = bound_box if bound_box is not None else [
            (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
            (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1),
        ]
        self.matrix_world = matrix_world or _Mat()
        self._visible = visible
        self.mode = mode
        self.update_from_editmode_calls = 0
        self.vertex_groups = _FakeVertexGroups()
        self.modifiers = _FakeModifiers()
        self.users_collection = []
        self._deformed_verts = deformed_verts
        self.to_mesh_clear_calls = 0

    def visible_get(self):
        return self._visible

    def update_from_editmode(self):
        self.update_from_editmode_calls += 1

    def evaluated_get(self, _depsgraph):
        return self

    def to_mesh(self):
        if self._deformed_verts is None:
            return self.data
        return types.SimpleNamespace(
            vertices=[types.SimpleNamespace(co=_Vec(c)) for c in self._deformed_verts]
        )

    def to_mesh_clear(self):
        self.to_mesh_clear_calls += 1

    def copy(self):
        dup = _FakeObject(
            f"{self.name}_copy",
            obj_type=self.type,
            data=self.data,
            bound_box=list(self.bound_box),
            matrix_world=self.matrix_world.copy(),
            visible=self._visible,
            mode="OBJECT",
        )
        return dup


def _install_fake_blender(monkeypatch, objects, *, overlap_map=None, self_overlap_map=None):
    _FakeBMesh.allocated = []
    _FakeBMesh.transforms = []
    _FakeBMesh.recalc_calls = 0
    _FakeBMesh.reverse_calls = 0
    _FakeBMesh.ops_order = []

    overlap_calls = []
    mode_changes = []
    collection = _FakeCollection()
    for obj in objects:
        if not obj.users_collection:
            obj.users_collection = [collection]

    obj_map = {o.name: o for o in objects}
    active_box = {"obj": objects[0] if objects else None}

    def mode_set(*, mode):
        active = active_box["obj"]
        mode_changes.append((active.name if active else None, mode))
        if active is not None:
            active.mode = mode

    bpy_mod = types.SimpleNamespace(
        data=types.SimpleNamespace(objects=obj_map),
        context=types.SimpleNamespace(
            scene=types.SimpleNamespace(objects=objects, collection=collection),
            evaluated_depsgraph_get=lambda: object(),
            view_layer=types.SimpleNamespace(objects=None),
        ),
        ops=types.SimpleNamespace(object=types.SimpleNamespace(mode_set=mode_set)),
    )

    class _ViewLayerObjects:
        @property
        def active(self):
            return active_box["obj"]

        @active.setter
        def active(self, value):
            active_box["obj"] = value

    bpy_mod.context.view_layer.objects = _ViewLayerObjects()

    def _transform(bm, *, matrix, verts):
        _FakeBMesh.transforms.append((bm.source_name, matrix))
        for v in verts:
            v.co = matrix @ v.co

    def _recalc_face_normals(bm, *, faces):
        _FakeBMesh.recalc_calls += 1
        _FakeBMesh.ops_order.append("recalculate_normals")
        for f in faces:
            if f._flipped_on_recalc:
                f.normal = _Vec((-f.normal.x, -f.normal.y, -f.normal.z))
                f._flipped_on_recalc = False

    def _reverse_faces(bm, *, faces):
        _FakeBMesh.reverse_calls += 1
        for f in faces:
            f.normal = _Vec((-f.normal.x, -f.normal.y, -f.normal.z))

    def _remove_doubles(bm, *, verts, dist):
        _FakeBMesh.ops_order.append("merge_by_distance")
        n = bm.source_mesh.doubles_to_remove if bm.source_mesh else 0
        if n > 0:
            bm.verts[:] = bm.verts[:-n]
            bm.verts.index_update()

    def _dissolve_degenerate(bm, *, edges, dist):
        _FakeBMesh.ops_order.append("dissolve_degenerate")
        ne, nf = bm.source_mesh.degenerate_to_remove if bm.source_mesh else (0, 0)
        if ne > 0:
            bm.edges[:] = bm.edges[:-ne]
            bm.edges.index_update()
        if nf > 0:
            bm.faces[:] = bm.faces[:-nf]
            bm.faces.index_update()

    def _delete(bm, *, geom, context):
        _FakeBMesh.ops_order.append(f"delete_{context.lower()}")
        if context == "EDGES":
            dead = set(id(e) for e in geom)
            bm.edges[:] = [e for e in bm.edges if id(e) not in dead]
            for e in geom:
                for v in e.verts:
                    if e in v.link_edges:
                        v.link_edges.remove(e)
            bm.edges.index_update()
        elif context == "VERTS":
            dead = set(id(v) for v in geom)
            bm.verts[:] = [v for v in bm.verts if id(v) not in dead]
            bm.verts.index_update()

    bmesh_mod = types.SimpleNamespace(
        new=_FakeBMesh,
        ops=types.SimpleNamespace(
            transform=_transform,
            recalc_face_normals=_recalc_face_normals,
            reverse_faces=_reverse_faces,
            remove_doubles=_remove_doubles,
            dissolve_degenerate=_dissolve_degenerate,
            delete=_delete,
        ),
    )

    class _FakeBVH:
        def __init__(self, name):
            self.name = name

        @classmethod
        def FromBMesh(cls, bm, epsilon=0.0):
            return cls(bm.source_name)

        def overlap(self, other):
            overlap_calls.append((self.name, other.name))
            if self is other or self.name == other.name:
                return list((self_overlap_map or {}).get(self.name, []))
            return list((overlap_map or {}).get((self.name, other.name), []))

    mathutils_mod = types.SimpleNamespace(Vector=_Vec, Matrix=_Mat)
    bvhtree_mod = types.SimpleNamespace(BVHTree=_FakeBVH)

    monkeypatch.setitem(sys.modules, "bpy", bpy_mod)
    monkeypatch.setitem(sys.modules, "bmesh", bmesh_mod)
    monkeypatch.setitem(sys.modules, "mathutils", mathutils_mod)
    monkeypatch.setitem(sys.modules, "mathutils.bvhtree", bvhtree_mod)
    return types.SimpleNamespace(
        overlap_calls=overlap_calls,
        mode_changes=mode_changes,
        collection=collection,
        active_box=active_box,
    )


def _install_look_stubs(monkeypatch, *, fail_draw=False):
    shading = types.SimpleNamespace(
        type="MATERIAL",
        light="FLAT",
        color_type="OBJECT",
        show_backface_culling=True,
        show_xray=True,
        xray_alpha=0.5,
    )
    overlay = types.SimpleNamespace(
        show_overlays=False,
        show_face_orientation=False,
        show_wireframes=True,
        show_cursor=True,
        show_extras=True,
        show_relationship_lines=True,
        show_bones=False,
    )
    observed = {}

    class _FakeBuffer:
        def __init__(self, size):
            self.size = size
            self.dimensions = size

    class _FakeOffScreen:
        def __init__(self, w, h):
            self.w = w
            self.h = h
            self.freed = False
            self.texture_color = types.SimpleNamespace(read=lambda: _FakeBuffer(w * h * 4))

        def draw_view3d(self, *_a, **_k):
            observed["shading"] = vars(shading).copy()
            observed["overlay"] = vars(overlay).copy()
            if fail_draw:
                raise RuntimeError("draw failed")

        def free(self):
            self.freed = True

    class _FakeImage:
        def __init__(self, name, w, h, alpha=True):
            self.name = name
            self.pixels = types.SimpleNamespace(foreach_set=lambda _buf: None)
            self.filepath_raw = ""
            self.file_format = ""
            self.saved = False

        def save(self):
            self.saved = True

    images = []

    def _new_image(name, w, h, alpha=True):
        img = _FakeImage(name, w, h, alpha=alpha)
        images.append(img)
        return img

    region = types.SimpleNamespace(type="WINDOW", width=256, height=256)
    r3d = types.SimpleNamespace(view_matrix=_Mat(), window_matrix=_Mat(), view_perspective="PERSP")
    space = types.SimpleNamespace(shading=shading, overlay=overlay, region_3d=r3d)
    area = types.SimpleNamespace(type="VIEW_3D", spaces=types.SimpleNamespace(active=space), regions=[region])
    cube = _FakeObject("Cube")

    bpy_mod = types.SimpleNamespace(
        data=types.SimpleNamespace(
            objects={"Cube": cube},
            images=types.SimpleNamespace(new=_new_image, remove=lambda _img: None),
        ),
        context=types.SimpleNamespace(
            screen=types.SimpleNamespace(areas=[area]),
            scene=types.SimpleNamespace(
                objects=[cube],
                camera=None,
                frame_current=1,
                render=types.SimpleNamespace(engine="BLENDER_EEVEE_NEXT"),
            ),
            view_layer=object(),
            evaluated_depsgraph_get=lambda: object(),
        ),
    )

    class _FakeArray:
        def __init__(self, shape, data=None):
            self.shape = shape
            self.data = data

        def ravel(self):
            return self

        def __setitem__(self, key, value):
            pass

    np_mod = types.SimpleNamespace(
        float32=float,
        asarray=lambda buf, dtype=float: _FakeArray((buf.size,)),
        ones=lambda shape, dtype=float: _FakeArray(shape),
    )

    # Reshape returns a lightweight array carrying (h, w, 4).
    class _ReshapeArray(_FakeArray):
        def reshape(self, *shape):
            return _ReshapeArray(shape)

        def __truediv__(self, _val):
            return self

    np_mod.asarray = lambda buf, dtype=float: _ReshapeArray((buf.size,))

    gpu_mod = types.SimpleNamespace(types=types.SimpleNamespace(GPUOffScreen=_FakeOffScreen))
    mathutils_mod = types.SimpleNamespace(Vector=_Vec, Matrix=_Mat)

    monkeypatch.setitem(sys.modules, "bpy", bpy_mod)
    monkeypatch.setitem(sys.modules, "gpu", gpu_mod)
    monkeypatch.setitem(sys.modules, "numpy", np_mod)
    monkeypatch.setitem(sys.modules, "mathutils", mathutils_mod)
    return shading, overlay, observed, images


# ---------------------------------------------------------------------------
# 1. look(shading="face_orientation")
# ---------------------------------------------------------------------------

def test_look_accepts_face_orientation_and_passes_to_script(monkeypatch):
    sent = []

    def fake_run(script, args):
        sent.append(args)
        return {"error": "stop"}

    monkeypatch.setattr(server, "_run_script", fake_run)
    asyncio.run(server.look(None, mode="viewport", shading="face_orientation"))
    assert sent[-1]["shading"] == "face_orientation"


def test_look_face_orientation_sets_and_restores_viewport(monkeypatch):
    shading, overlay, observed, images = _install_look_stubs(monkeypatch)
    info = _exec_script(
        blender_scripts.LOOK,
        {"mode": "viewport", "shading": "face_orientation", "filepath": "/tmp/fake.png", "max_size": 256},
    )
    assert info["mode"] == "viewport"
    assert len(images) == 1 and images[0].saved is True
    assert observed["shading"]["type"] == "SOLID"
    assert observed["shading"]["light"] == "STUDIO"
    assert observed["shading"]["color_type"] == "SINGLE"
    assert observed["shading"]["show_backface_culling"] is False
    assert observed["shading"]["show_xray"] is False
    assert observed["overlay"]["show_overlays"] is True
    assert observed["overlay"]["show_face_orientation"] is True
    assert observed["overlay"]["show_wireframes"] is False
    # Restored afterwards
    assert shading.type == "MATERIAL"
    assert shading.light == "FLAT"
    assert shading.color_type == "OBJECT"
    assert shading.show_backface_culling is True
    assert shading.show_xray is True
    assert overlay.show_overlays is False
    assert overlay.show_face_orientation is False
    assert overlay.show_wireframes is True


def test_look_face_orientation_restores_on_draw_error(monkeypatch):
    shading, overlay, observed, _ = _install_look_stubs(monkeypatch, fail_draw=True)
    with pytest.raises(RuntimeError, match="draw failed"):
        _exec_script(
            blender_scripts.LOOK,
            {"mode": "viewport", "shading": "face_orientation", "filepath": "/tmp/fake.png", "max_size": 256},
        )
    assert observed["shading"]["show_backface_culling"] is False
    assert observed["shading"]["show_xray"] is False
    assert observed["overlay"]["show_face_orientation"] is True
    assert shading.type == "MATERIAL"
    assert shading.light == "FLAT"
    assert shading.color_type == "OBJECT"
    assert shading.show_backface_culling is True
    assert shading.show_xray is True
    assert overlay.show_overlays is False
    assert overlay.show_face_orientation is False
    assert overlay.show_wireframes is True


# ---------------------------------------------------------------------------
# 2. SCENE_SUMMARY -> topology(obj)
# ---------------------------------------------------------------------------

def _topology_fn():
    tree = ast.parse(blender_scripts.SCENE_SUMMARY)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "topology")
    scope = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<topology>", "exec"), scope)
    return scope["topology"]


def test_scene_summary_topology_reports_inconsistent_normals(monkeypatch):
    mesh = _FakeMeshData(
        "Patch",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (2, 0, 0), (2, 1, 0), (9, 9, 9)],
        faces=[{"verts": [0, 1, 2, 3]}, {"verts": [1, 4, 5]}],
        edges=[
            {"verts": [1, 2], "is_manifold": True, "is_boundary": False, "is_contiguous": False},
            {"verts": [0, 1], "is_manifold": False, "is_boundary": True, "is_contiguous": True},
            {"verts": [2, 3], "is_manifold": False, "is_boundary": False, "is_contiguous": True},
            {"verts": [4, 5], "is_manifold": True, "is_boundary": False, "is_contiguous": True},
        ],
    )
    obj = _FakeObject("Patch", data=mesh)
    _install_fake_blender(monkeypatch, [obj])
    topology = _topology_fn()
    line = topology(obj)
    assert "1 quads, 1 tris, 0 ngons" in line
    assert "1 non-manifold" in line
    assert "1 boundary" in line
    assert "1 inconsistent-normal edges" in line
    assert "1 loose verts" in line
    assert _FakeBMesh.allocated[-1].freed is True


# ---------------------------------------------------------------------------
# 3. Server tool validation, annotations, and read_only flags
# ---------------------------------------------------------------------------

def test_tool_annotations_and_read_only_routing(monkeypatch):
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    diag = tools["diagnose_geometry"].annotations
    rep = tools["repair_mesh"].annotations
    assert (diag.readOnlyHint, diag.destructiveHint, diag.idempotentHint, diag.openWorldHint) == (
        True, False, True, False
    )
    assert (rep.readOnlyHint, rep.destructiveHint, rep.idempotentHint, rep.openWorldHint) == (
        False, True, False, False
    )

    sent = []

    class _FakeConn:
        def send_command(self, cmd, params, read_only=False):
            sent.append((cmd, read_only))
            return {"result": blender_scripts.RESULT_MARKER + json.dumps({"ok": True})}

    monkeypatch.setattr(server, "get_blender_connection", lambda: _FakeConn())
    asyncio.run(server.diagnose_geometry(None, objects=["Cube"]))
    asyncio.run(server.repair_mesh(None, object_name="Cube", operations=["recalculate_normals"]))
    assert sent == [("execute_code", True), ("execute_code", False)]


def test_diagnose_geometry_validates_args_before_touching_blender(monkeypatch):
    monkeypatch.setattr(
        server, "_run_script", lambda *a: (_ for _ in ()).throw(AssertionError("should not run"))
    )
    assert asyncio.run(server.diagnose_geometry(None, checks=[])).startswith("Error:")
    assert asyncio.run(server.diagnose_geometry(None, checks=["bogus"])).startswith("Error:")
    assert asyncio.run(server.diagnose_geometry(None, epsilon=-0.1)).startswith("Error:")
    assert asyncio.run(server.diagnose_geometry(None, max_indices=-1)).startswith("Error:")


def test_repair_mesh_validates_args_before_touching_blender(monkeypatch):
    monkeypatch.setattr(
        server, "_run_edit_script", lambda *a: (_ for _ in ()).throw(AssertionError("should not run"))
    )
    assert asyncio.run(server.repair_mesh(None, object_name=" ", operations=["delete_loose"])).startswith("Error:")
    assert asyncio.run(server.repair_mesh(None, object_name="Cube", operations=[])).startswith("Error:")
    assert asyncio.run(server.repair_mesh(None, object_name="Cube", operations=["unknown"])).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(None, object_name="Cube", operations=["delete_loose"], merge_distance=-1.0)
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(None, object_name="Cube", operations=["mask_intersections"])
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(
            None, object_name="Cube", operations=["mask_intersections"], clipping_targets=["Cube"]
        )
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(
            None, object_name="Cube", operations=["mask_intersections"], clipping_targets=["Body"], mask_grow_rings=-1
        )
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(
            None, object_name="Cube", operations=["mask_intersections"], clipping_targets=["Body"], mask_epsilon=-0.01
        )
    ).startswith("Error:")


# ---------------------------------------------------------------------------
# 4. DIAGNOSE_GEOMETRY script behavior
# ---------------------------------------------------------------------------

def test_diagnose_aabb_prefilter_skips_distant_pair(monkeypatch):
    m_a = _FakeMeshData("A", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    m_b = _FakeMeshData("B", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    obj_a = _FakeObject("A", data=m_a, matrix_world=_Mat(offset=(0, 0, 0)))
    obj_b = _FakeObject("B", data=m_b, matrix_world=_Mat(offset=(10, 0, 0)))
    env = _install_fake_blender(monkeypatch, [obj_a, obj_b], overlap_map={("A", "B"): [(0, 0)]})

    result = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"checks": ["intersections"]})
    assert result["aabb_candidate_pair_count"] == 0
    assert result["intersections"] == []
    assert env.overlap_calls == []
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_diagnose_pairwise_bvh_overlap_world_transform_and_cap(monkeypatch):
    m_a = _FakeMeshData(
        "Shirt",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)],
        faces=[{"verts": [0, 1, 2]}, {"verts": [1, 2, 3]}, {"verts": [0, 2, 3]}],
    )
    m_b = _FakeMeshData(
        "Body",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)],
        faces=[{"verts": [0, 1, 2]}],
    )
    mat_a = _Mat(offset=(1.0, 2.0, 3.0))
    mat_b = _Mat(offset=(1.2, 2.0, 3.0))
    obj_a = _FakeObject("Shirt", data=m_a, matrix_world=mat_a)
    obj_b = _FakeObject("Body", data=m_b, matrix_world=mat_b)
    env = _install_fake_blender(
        monkeypatch, [obj_a, obj_b], overlap_map={("Shirt", "Body"): [(0, 0), (1, 0), (2, 0)]}
    )

    result = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["Shirt", "Body"], "checks": ["intersections"], "max_indices": 2},
    )
    assert result["aabb_candidate_pair_count"] == 1
    assert env.overlap_calls == [("Shirt", "Body")]
    assert _FakeBMesh.transforms == [("Shirt", mat_a), ("Body", mat_b)]
    [hit] = result["intersections"]
    assert hit["object_a"] == "Shirt" and hit["object_b"] == "Body"
    assert hit["overlapping_pair_count"] == 3
    assert hit["object_a_face_count"] == 3
    assert hit["object_a_face_indices"] == [0, 1]
    assert hit["object_a_vertex_count"] == 4
    assert hit["object_a_vertex_indices"] == [0, 1]
    assert hit["truncated"] is True
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_diagnose_self_intersections_filters_self_dupes_and_adjacent(monkeypatch):
    mesh = _FakeMeshData(
        "Folded",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (2, 0, 0), (2, 1, 0), (2, 2, 0)],
        faces=[
            {"verts": [0, 1, 2]},  # 0
            {"verts": [2, 3, 0]},  # 1 (shares verts 0, 2 with face 0)
            {"verts": [4, 5, 6]},  # 2 (disjoint from face 0)
        ],
    )
    obj = _FakeObject("Folded", data=mesh)
    _install_fake_blender(
        monkeypatch,
        [obj],
        self_overlap_map={"Folded": [(0, 0), (1, 1), (0, 1), (1, 0), (0, 2), (2, 0)]},
    )

    result = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["Folded"], "checks": ["self_intersections"]},
    )
    si = result["objects"]["Folded"]["self_intersections"]
    assert si["self_intersecting_pair_count"] == 1
    assert si["self_intersecting_face_count"] == 2
    assert si["self_intersecting_face_indices"] == [0, 2]
    assert si["sample_pairs"] == [[0, 2]]
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_diagnose_normals_is_readonly_and_handles_edit_mode(monkeypatch):
    mesh = _FakeMeshData(
        "Shell",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)],
        faces=[
            {"verts": [0, 1, 2], "normal": (0, 0, 1), "flipped_on_recalc": False},
            {"verts": [0, 2, 3], "normal": (0, 0, -1), "flipped_on_recalc": True},
        ],
        edges=[
            {"verts": [0, 2], "is_manifold": True, "is_boundary": False, "is_contiguous": False},
        ],
    )
    obj = _FakeObject("Shell", data=mesh, mode="EDIT", matrix_world=_Mat(scale=(-1.0, 1.0, 1.0)))
    _install_fake_blender(monkeypatch, [obj])

    result = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["Shell"], "checks": ["topology", "normals"], "evaluated": False},
    )
    assert obj.update_from_editmode_calls >= 1
    assert mesh.to_mesh_calls == 0
    normals = result["objects"]["Shell"]["normals"]
    assert normals["inconsistent_normal_edges"] == 1
    assert normals["inconsistent_edge_indices"] == [0]
    assert normals["flipped_faces"] == 1
    assert normals["flipped_face_indices"] == [1]
    assert normals["negative_scale"] is True
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_diagnose_reports_missing_and_non_mesh_objects(monkeypatch):
    lamp = _FakeObject("Sun", obj_type="LIGHT")
    _install_fake_blender(monkeypatch, [lamp])
    assert "No object named 'Ghost'" in _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["Ghost"]}
    )["error"]
    assert "Not a mesh object: Sun (LIGHT)" in _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["Sun"]}
    )["error"]


# ---------------------------------------------------------------------------
# 5. REPAIR_MESH script behavior
# ---------------------------------------------------------------------------

def test_repair_mesh_runs_ordered_operations_and_reports_before_after(monkeypatch):
    mesh = _FakeMeshData(
        "Raw",
        # 0..3: faces 0 & 1; 4..5: loose edge 1; 6: duplicate vertex dropped by merge_by_distance
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (5, 5, 5), (6, 6, 6), (0, 0, 0)],
        faces=[
            {"verts": [0, 1, 2], "normal": (0, 0, 1), "flipped_on_recalc": False},
            {"verts": [0, 2, 3], "normal": (0, 0, -1), "flipped_on_recalc": True},
            {"verts": [0, 1, 1], "normal": (0, 0, 1), "area": 0.0},
        ],
        edges=[
            {"verts": [0, 2], "link_faces": [0, 1], "is_manifold": True, "is_contiguous": False},
            {"verts": [1, 2], "link_faces": [0], "is_manifold": False, "is_boundary": True, "is_contiguous": True},
            {"verts": [2, 3], "link_faces": [1], "is_manifold": False, "is_boundary": True, "is_contiguous": True},
            {"verts": [3, 0], "link_faces": [1], "is_manifold": False, "is_boundary": True, "is_contiguous": True},
            {"verts": [4, 5], "link_faces": [], "is_manifold": False, "is_boundary": False},
            {"verts": [0, 1], "link_faces": [0, 2], "is_manifold": True, "is_contiguous": True},
        ],
        doubles_to_remove=1,
        degenerate_to_remove=(1, 1),
    )
    obj = _FakeObject("Raw", data=mesh)
    _install_fake_blender(monkeypatch, [obj])

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": "Raw",
            "operations": [
                "merge_by_distance",
                "dissolve_degenerate",
                "delete_loose",
                "recalculate_normals",
            ],
            "merge_distance": 0.001,
            "recalc_inside": False,
        },
    )
    assert res["source_object"] == "Raw" and res["object"] == "Raw" and res["copied"] is False
    assert [op["operation"] for op in res["operations"]] == [
        "merge_by_distance",
        "dissolve_degenerate",
        "delete_loose",
        "recalculate_normals",
    ]
    assert res["operations"][0]["vertices_merged"] == 1
    assert res["operations"][1]["edges_removed"] == 1
    assert res["operations"][1]["faces_removed"] == 1
    assert res["operations"][2]["loose_edges_removed"] == 1
    assert res["operations"][2]["loose_vertices_removed"] == 2
    assert res["operations"][3]["inside"] is False
    assert res["operations"][3]["faces_flipped"] == 1
    assert res["before"]["flipped_faces"] == 1
    assert res["after"]["flipped_faces"] == 0
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_repair_mesh_recalc_inside_reverses_faces(monkeypatch):
    mesh = _FakeMeshData(
        "Box",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)],
        faces=[{"verts": [0, 1, 2], "normal": (0, 0, 1), "flipped_on_recalc": False}],
    )
    obj = _FakeObject("Box", data=mesh)
    _install_fake_blender(monkeypatch, [obj])

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Box", "operations": ["recalculate_normals"], "recalc_inside": True},
    )
    assert _FakeBMesh.reverse_calls == 1
    assert res["operations"][0]["inside"] is True
    assert res["operations"][0]["faces_flipped"] == 1


@pytest.mark.parametrize("grow_rings,expected_verts", [(0, [0, 1]), (1, [0, 1, 2]), (2, [0, 1, 2, 3])])
def test_repair_mesh_mask_intersections_grow_rings_and_idempotence(monkeypatch, grow_rings, expected_verts):
    # Chain of verts 0 -- 1 -- 2 -- 3 -- 4; face 0 uses [0, 1].
    body = _FakeMeshData(
        "Body",
        verts=[(0, 0, 0), (1, 0, 0), (2, 0, 0), (3, 0, 0), (4, 0, 0)],
        faces=[{"verts": [0, 1]}],
        edges=[
            {"verts": [0, 1], "link_faces": [0]},
            {"verts": [1, 2], "link_faces": []},
            {"verts": [2, 3], "link_faces": []},
            {"verts": [3, 4], "link_faces": []},
        ],
    )
    shirt = _FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body_obj = _FakeObject("Body", data=body)
    shirt_obj = _FakeObject("Shirt", data=shirt)
    _install_fake_blender(monkeypatch, [body_obj, shirt_obj], overlap_map={("Body", "Shirt"): [(0, 0)]})

    args = {
        "object_name": "Body",
        "operations": ["mask_intersections"],
        "clipping_targets": ["Shirt"],
        "mask_group_name": "HideUnderShirt",
        "mask_grow_rings": grow_rings,
    }
    res1 = _exec_script(blender_scripts.REPAIR_MESH, args)
    op1 = res1["operations"][0]
    assert op1["vertex_group"] == "HideUnderShirt"
    assert op1["seed_vertex_count"] == 2
    assert op1["masked_vertex_count"] == len(expected_verts)
    vg = body_obj.vertex_groups.get("HideUnderShirt")
    assert sorted(vg.weights.keys()) == expected_verts
    assert all(w == 1.0 for w in vg.weights.values())
    assert len(body_obj.modifiers) == 1
    mod = body_obj.modifiers[0]
    assert mod.type == "MASK"
    assert mod.mode == "VERTEX_GROUP"
    assert mod.vertex_group == "HideUnderShirt"
    assert mod.invert_vertex_group is True

    # Re-run: clears group weights and reuses the existing MASK modifier.
    _exec_script(blender_scripts.REPAIR_MESH, args)
    assert vg.remove_calls == 1
    assert len(body_obj.modifiers) == 1
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_repair_mesh_copy_object_preserves_original_and_restores_edit_mode(monkeypatch):
    mesh = _FakeMeshData(
        "Src",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)],
        faces=[{"verts": [0, 1, 2], "normal": (0, 0, -1), "flipped_on_recalc": True}],
    )
    src = _FakeObject("Src", data=mesh, mode="EDIT")
    env = _install_fake_blender(monkeypatch, [src])

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Src", "operations": ["recalculate_normals"], "copy_object": True},
    )
    assert res["source_object"] == "Src"
    assert res["object"] == "Src_repaired"
    assert res["copied"] is True
    assert mesh.to_mesh_calls == 0
    assert len(env.collection.linked) == 1
    assert env.collection.linked[0].name == "Src_repaired"
    assert src.mode == "EDIT"
    assert env.mode_changes == [("Src", "OBJECT"), ("Src", "EDIT")]


# ---------------------------------------------------------------------------
# 6. Edit Mode, evaluated depsgraph, and deform-modifier edge cases
# ---------------------------------------------------------------------------

def test_diagnose_flushes_edit_mode_before_depsgraph_and_uses_evaluated_matrix(monkeypatch):
    events = []
    raw_mat = _Mat(offset=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0))
    eval_mat = _Mat(offset=(5.0, 0.0, 0.0), scale=(-1.0, 1.0, 1.0))
    mesh = _FakeMeshData("Rigged", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    other_mesh = _FakeMeshData("Probe", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])

    rigged = _FakeObject("Rigged", data=mesh, mode="EDIT", matrix_world=raw_mat)
    probe = _FakeObject("Probe", data=other_mesh, matrix_world=_Mat(offset=(4.5, 0.0, 0.0)))
    ev_rigged = types.SimpleNamespace(
        bound_box=list(rigged.bound_box),
        matrix_world=eval_mat,
        to_mesh=lambda: mesh,
        to_mesh_clear=lambda: None,
    )

    rigged.update_from_editmode = lambda: events.append("update_from_editmode")
    rigged.evaluated_get = lambda _dg: ev_rigged

    env = _install_fake_blender(monkeypatch, [rigged, probe], overlap_map={("Rigged", "Probe"): [(0, 0)]})
    bpy_mod = sys.modules["bpy"]
    bpy_mod.context.view_layer.update = lambda: events.append("view_layer.update")
    bpy_mod.context.evaluated_depsgraph_get = lambda: (events.append("evaluated_depsgraph_get"), object())[1]

    res = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["Rigged", "Probe"], "checks": ["normals", "intersections"], "evaluated": True},
    )
    assert events == ["update_from_editmode", "view_layer.update", "evaluated_depsgraph_get"]
    assert res["objects"]["Rigged"]["normals"]["negative_scale"] is True
    assert res["aabb_candidate_pair_count"] == 1
    assert env.overlap_calls == [("Rigged", "Probe")]
    assert _FakeBMesh.transforms[0] == ("Rigged", eval_mat)
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_diagnose_explicit_empty_objects_list_does_not_scan_scene(monkeypatch):
    cube = _FakeObject("Cube", data=_FakeMeshData("Cube", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]))
    _install_fake_blender(monkeypatch, [cube])
    res = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"objects": []})
    assert res["objects"] == {}
    assert res["aabb_candidate_pair_count"] == 0
    assert res["intersections"] == []


def test_repair_mesh_mask_intersections_rerun_mutes_existing_mask_for_deformed_positions(monkeypatch):
    body_mesh = _FakeMeshData(
        "Body",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)],
        faces=[{"verts": [0, 1, 2]}],
        edges=[{"verts": [0, 1], "link_faces": [0]}, {"verts": [1, 2], "link_faces": [0]}, {"verts": [2, 0], "link_faces": [0]}],
    )
    shirt_mesh = _FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh)
    shirt = _FakeObject("Shirt", data=shirt_mesh)

    arm_mod = _FakeModifier("Armature", "ARMATURE")
    arm_mod.show_viewport = True
    existing_mask = _FakeModifier("MCP_Mask_Hide", "MASK")
    existing_mask.vertex_group = "Hide"
    existing_mask.show_viewport = True
    body.modifiers.extend([arm_mod, existing_mask])

    seen_show_viewport = []

    def _to_mesh():
        seen_show_viewport.append(existing_mask.show_viewport)
        # Simulate MASK shrinking evaluated vertex count when left enabled.
        verts = [(0, 0, 0), (1, 0, 0)] if existing_mask.show_viewport else [(0, 0, 1), (1, 0, 1), (1, 1, 1)]
        return types.SimpleNamespace(vertices=[types.SimpleNamespace(co=_Vec(c)) for c in verts])

    body.to_mesh = _to_mesh
    _install_fake_blender(monkeypatch, [body, shirt], overlap_map={("Body", "Shirt"): [(0, 0)]})

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": "Body",
            "operations": ["mask_intersections"],
            "clipping_targets": ["Shirt"],
            "mask_group_name": "Hide",
            "mask_grow_rings": 0,
        },
    )
    assert seen_show_viewport == [False]
    assert existing_mask.show_viewport is True
    assert res["operations"][0]["deformed_positions_used"] is True
    assert body.to_mesh_clear_calls == 1


def test_repair_mesh_mask_intersections_uses_shape_keys_without_modifiers(monkeypatch):
    body_mesh = _FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body_mesh.shape_keys = types.SimpleNamespace(key_blocks=[object()])
    shirt_mesh = _FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh, deformed_verts=[(0, 0, 0.5), (1, 0, 0.5), (1, 1, 0.5)])
    shirt = _FakeObject("Shirt", data=shirt_mesh)
    _install_fake_blender(monkeypatch, [body, shirt], overlap_map={("Body", "Shirt"): [(0, 0)]})

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Shirt"]},
    )
    assert res["operations"][0]["deformed_positions_used"] is True


def test_repair_mesh_mask_intersections_skips_topology_modifier_position_sync(monkeypatch):
    body_mesh = _FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    shirt_mesh = _FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh, deformed_verts=[(0, 0, 0.5), (1, 0, 0.5), (1, 1, 0.5)])
    subsurf = _FakeModifier("Subsurf", "SUBSURF")
    subsurf.show_viewport = True
    body.modifiers.append(subsurf)
    shirt = _FakeObject("Shirt", data=shirt_mesh)
    _install_fake_blender(monkeypatch, [body, shirt], overlap_map={("Body", "Shirt"): [(0, 0)]})

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Shirt"]},
    )
    assert res["operations"][0]["deformed_positions_used"] is False


def test_repair_mesh_copy_object_updates_view_layer_and_uses_eval_matrices(monkeypatch):
    events = []
    body_mesh = _FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    shirt_mesh = _FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh, matrix_world=_Mat(offset=(0, 0, 0)))
    shirt_eval_mat = _Mat(offset=(0.5, 0.0, 0.0))
    shirt = _FakeObject("Shirt", data=shirt_mesh, mode="EDIT", matrix_world=_Mat(offset=(20, 0, 0)))
    shirt.update_from_editmode = lambda: events.append("shirt.update_from_editmode")
    shirt.evaluated_get = lambda _dg: types.SimpleNamespace(
        bound_box=list(shirt.bound_box),
        matrix_world=shirt_eval_mat,
        to_mesh=lambda: shirt_mesh,
        to_mesh_clear=lambda: None,
    )

    _install_fake_blender(monkeypatch, [body, shirt], overlap_map={("Body_repaired", "Shirt"): [(0, 0)]})
    sys.modules["bpy"].context.view_layer.update = lambda: events.append("view_layer.update")

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": "Body",
            "operations": ["mask_intersections"],
            "clipping_targets": ["Shirt"],
            "copy_object": True,
        },
    )
    assert res["object"] == "Body_repaired"
    assert events.count("view_layer.update") >= 2
    assert events.index("shirt.update_from_editmode") < events.index("view_layer.update", 1)
    assert ("Shirt", shirt_eval_mat) in _FakeBMesh.transforms


def test_repair_mesh_non_object_mode_sculpt_restored_and_unknown_op_fails_closed(monkeypatch):
    mesh = _FakeMeshData("Clay", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    clay = _FakeObject("Clay", data=mesh, mode="SCULPT")
    env = _install_fake_blender(monkeypatch, [clay])

    err = _exec_script(blender_scripts.REPAIR_MESH, {"object_name": "Clay", "operations": ["nope"]})
    assert "Unknown operations" in err["error"]
    assert env.mode_changes == []

    res = _exec_script(
        blender_scripts.REPAIR_MESH, {"object_name": "Clay", "operations": ["recalculate_normals"]}
    )
    assert res["object"] == "Clay"
    assert clay.mode == "SCULPT"
    assert env.mode_changes == [("Clay", "OBJECT"), ("Clay", "SCULPT")]


def test_repair_mesh_refuses_shared_and_library_datablocks_and_bounds_long_group_names(monkeypatch):
    shared_mesh = _FakeMeshData("Shared", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    shared_mesh.users = 2
    obj = _FakeObject("DupA", data=shared_mesh)
    _install_fake_blender(monkeypatch, [obj])

    err = _exec_script(blender_scripts.REPAIR_MESH, {"object_name": "DupA", "operations": ["delete_loose"]})
    assert "shared by 2 objects" in err["error"]

    shared_mesh.users = 1
    shared_mesh.library = object()
    err_lib = _exec_script(blender_scripts.REPAIR_MESH, {"object_name": "DupA", "operations": ["delete_loose"]})
    assert "library-linked" in err_lib["error"]

    shared_mesh.library = None
    long_target_name = "T" * 70
    long_target = _FakeObject(
        long_target_name,
        data=_FakeMeshData(long_target_name, verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    _install_fake_blender(monkeypatch, [obj, long_target], overlap_map={("DupA", long_target_name): [(0, 0)]})
    res1 = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "DupA", "operations": ["mask_intersections"], "clipping_targets": [long_target_name]},
    )
    res2 = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "DupA", "operations": ["mask_intersections"], "clipping_targets": [long_target_name]},
    )
    vg_name = res1["operations"][0]["vertex_group"]
    mod_name = res1["operations"][0]["modifier_name"]
    assert len(vg_name.encode("utf-8")) <= 54
    assert len(mod_name.encode("utf-8")) <= 63
    assert res2["operations"][0]["vertex_group"] == vg_name
    assert len(obj.vertex_groups) == 1
    assert len(obj.modifiers) == 1


def test_repair_mesh_cleans_up_copied_object_on_error(monkeypatch):
    mesh = _FakeMeshData("Src", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    src = _FakeObject("Src", data=mesh)
    _install_fake_blender(monkeypatch, [src])
    removed = []
    bpy_mod = sys.modules["bpy"]
    bpy_mod.data.objects = types.SimpleNamespace(
        get=lambda name: src if name == "Src" else None,
        remove=lambda o, do_unlink=True: removed.append(("obj", o.name, do_unlink)),
    )
    bpy_mod.data.meshes = types.SimpleNamespace(
        remove=lambda m: removed.append(("mesh", m.name)),
    )

    def _boom(_bm, *, faces):
        raise RuntimeError("recalc boom")

    sys.modules["bmesh"].ops.recalc_face_normals = _boom
    with pytest.raises(RuntimeError, match="recalc boom"):
        _exec_script(
            blender_scripts.REPAIR_MESH,
            {"object_name": "Src", "operations": ["recalculate_normals"], "copy_object": True},
        )
    assert ("obj", "Src_repaired", True) in removed
    assert ("mesh", "Src_copy") in removed


def test_server_rejects_non_finite_floats_and_blank_names(monkeypatch):
    monkeypatch.setattr(
        server, "_run_script", lambda *a: (_ for _ in ()).throw(AssertionError("should not run"))
    )
    monkeypatch.setattr(
        server, "_run_edit_script", lambda *a: (_ for _ in ()).throw(AssertionError("should not run"))
    )
    assert asyncio.run(server.diagnose_geometry(None, epsilon=float("nan"))).startswith("Error:")
    assert asyncio.run(server.diagnose_geometry(None, epsilon=float("inf"))).startswith("Error:")
    assert asyncio.run(server.diagnose_geometry(None, objects=["  "])).startswith("Error:")

    assert asyncio.run(
        server.repair_mesh(None, object_name="Cube", operations=["delete_loose"], merge_distance=float("nan"))
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(None, object_name="Cube", operations=["delete_loose"], merge_distance=float("inf"))
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(
            None,
            object_name="Cube",
            operations=["mask_intersections"],
            clipping_targets=["Body"],
            mask_epsilon=float("inf"),
        )
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(
            None,
            object_name="Cube",
            operations=["mask_intersections"],
            clipping_targets=["  "],
        )
    ).startswith("Error:")
    assert asyncio.run(
        server.repair_mesh(
            None,
            object_name="Cube",
            operations=["mask_intersections"],
            clipping_targets=["Body"],
            mask_group_name="   ",
        )
    ).startswith("Error:")


# ---------------------------------------------------------------------------
# 7. Datablock guards, cleanup, and error recovery
# ---------------------------------------------------------------------------

def test_repair_mesh_mask_intersections_refuses_shared_and_library_mesh_data(monkeypatch):
    shared_mesh = _FakeMeshData("SharedShirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    shared_mesh.users = 2
    shirt = _FakeObject("Shirt_A", data=shared_mesh)
    jacket = _FakeObject("Jacket", data=_FakeMeshData("Jacket", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]))
    _install_fake_blender(monkeypatch, [shirt, jacket], overlap_map={("Shirt_A", "Jacket"): [(0, 0)]})

    err_shared = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Shirt_A", "operations": ["mask_intersections"], "clipping_targets": ["Jacket"]},
    )
    assert "shared by 2 objects" in err_shared["error"]
    assert len(shirt.vertex_groups) == 0

    shared_mesh.users = 1
    shared_mesh.library = object()
    err_lib = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Shirt_A", "operations": ["mask_intersections"], "clipping_targets": ["Jacket"]},
    )
    assert "library-linked" in err_lib["error"]
    assert len(shirt.vertex_groups) == 0


def test_repair_mesh_copy_object_skips_library_collections(monkeypatch):
    mesh = _FakeMeshData("LinkedMesh", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    src = _FakeObject("LinkedObj", data=mesh)
    lib_coll = types.SimpleNamespace(
        library=object(),
        objects=types.SimpleNamespace(link=lambda _o: (_ for _ in ()).throw(RuntimeError("read-only library collection"))),
    )
    src.users_collection = [lib_coll]
    env = _install_fake_blender(monkeypatch, [src])
    # Re-assign because _install_fake_blender preserves non-empty users_collection.
    assert src.users_collection == [lib_coll]

    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "LinkedObj", "operations": ["recalculate_normals"], "copy_object": True},
    )
    assert res["object"] == "LinkedObj_repaired"
    assert res["copied"] is True
    assert len(env.collection.linked) == 1
    assert env.collection.linked[0].name == "LinkedObj_repaired"


def test_repair_mesh_mask_intersections_preserves_deform_sync_with_collision_and_cloth(monkeypatch):
    coat_mesh = _FakeMeshData("Coat", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    coat = _FakeObject("Coat", data=coat_mesh)

    # Case 1: ARMATURE + COLLISION + WEIGHTED_NORMAL
    body_mesh = _FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh, deformed_verts=[(0, 0, 0.2), (1, 0, 0.2), (1, 1, 0.2)])
    body.modifiers.extend([
        _FakeModifier("Armature", "ARMATURE"),
        _FakeModifier("Collision", "COLLISION"),
        _FakeModifier("WeightedNormal", "WEIGHTED_NORMAL"),
    ])
    _install_fake_blender(monkeypatch, [body, coat], overlap_map={("Body", "Coat"): [(0, 0)]})
    res_body = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Coat"]},
    )
    assert res_body["operations"][0]["deformed_positions_used"] is True

    # Case 2: CLOTH-only modifier
    inner_mesh = _FakeMeshData("Inner", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    inner = _FakeObject("Inner", data=inner_mesh, deformed_verts=[(0, 0, 0.3), (1, 0, 0.3), (1, 1, 0.3)])
    inner.modifiers.append(_FakeModifier("Cloth", "CLOTH"))
    _install_fake_blender(monkeypatch, [inner, coat], overlap_map={("Inner", "Coat"): [(0, 0)]})
    res_cloth = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Inner", "operations": ["mask_intersections"], "clipping_targets": ["Coat"]},
    )
    assert res_cloth["operations"][0]["deformed_positions_used"] is True


def test_repair_mesh_mode_switch_failure_restores_active_and_reports_cancelled(monkeypatch):
    mesh = _FakeMeshData("Clay", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    other = _FakeObject("Other", data=_FakeMeshData("Other", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]))
    clay = _FakeObject("Clay", data=mesh, mode="EDIT")
    env = _install_fake_blender(monkeypatch, [other, clay])
    assert env.active_box["obj"] is other

    # Case 1: mode_set('OBJECT') returns {'CANCELLED'} -> returns error without mutating.
    monkeypatch.setattr(sys.modules["bpy"].ops.object, "mode_set", lambda *, mode: {"CANCELLED"})
    err = _exec_script(blender_scripts.REPAIR_MESH, {"object_name": "Clay", "operations": ["delete_loose"]})
    assert "Could not switch" in err["error"]
    assert env.active_box["obj"] is other
    assert mesh.to_mesh_calls == 0

    # Case 2: mode_set('OBJECT') raises RuntimeError -> finally restores prev_active.
    def _boom_mode(*, mode):
        raise RuntimeError("poll failed")

    monkeypatch.setattr(sys.modules["bpy"].ops.object, "mode_set", _boom_mode)
    with pytest.raises(RuntimeError, match="poll failed"):
        _exec_script(blender_scripts.REPAIR_MESH, {"object_name": "Clay", "operations": ["delete_loose"]})
    assert env.active_box["obj"] is other

    # Case 3: mode_set('OBJECT') succeeds, restore returns {'CANCELLED'} -> surfaced in warnings.
    def _cancel_restore(*, mode):
        if mode == "OBJECT":
            clay.mode = "OBJECT"
            return {"FINISHED"}
        return {"CANCELLED"}

    monkeypatch.setattr(sys.modules["bpy"].ops.object, "mode_set", _cancel_restore)
    res = _exec_script(blender_scripts.REPAIR_MESH, {"object_name": "Clay", "operations": ["recalculate_normals"]})
    assert env.active_box["obj"] is other
    assert any("Failed to restore EDIT mode" in w for w in res.get("warnings", []))


def test_excluded_or_hidden_target_falls_back_to_base_mesh_with_warning(monkeypatch):
    def _raise_from_object(self, _obj, _dg):
        raise ValueError("Object not in active depsgraph")

    body_mesh = _FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    coat_mesh = _FakeMeshData("HiddenCoat", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh)
    coat = _FakeObject("HiddenCoat", data=coat_mesh)
    _install_fake_blender(monkeypatch, [body, coat], overlap_map={("Body", "HiddenCoat"): [(0, 0)]})

    orig_from_object = _FakeBMesh.from_object

    def _from_object_fallback(self, obj, dg):
        if obj.name == "HiddenCoat":
            _raise_from_object(self, obj, dg)
        return orig_from_object(self, obj, dg)

    monkeypatch.setattr(_FakeBMesh, "from_object", _from_object_fallback)

    diag = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["HiddenCoat"], "checks": ["topology"], "evaluated": True},
    )
    assert diag["objects"]["HiddenCoat"]["evaluated_fallback"] is True
    assert all(bm.freed for bm in _FakeBMesh.allocated)

    rep = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": "Body",
            "operations": ["recalculate_normals", "mask_intersections"],
            "clipping_targets": ["HiddenCoat"],
        },
    )
    assert rep["operations"][1]["intersecting_face_count"] == 1
    assert any("HiddenCoat" in w and "base mesh" in w for w in rep.get("warnings", []))
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_edit_mode_evaluated_uses_to_mesh_instead_of_empty_from_object(monkeypatch):
    """Regression test for Blender 4.0 returning 0 verts from bm.from_object() in EDIT mode."""
    body_mesh = _FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    edit_mesh = _FakeMeshData("EditTarget", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    body = _FakeObject("Body", data=body_mesh)
    edit_target = _FakeObject("EditTarget", data=edit_mesh, mode="EDIT")
    _install_fake_blender(monkeypatch, [body, edit_target], overlap_map={("Body", "EditTarget"): [(0, 0)]})

    orig_from_object = _FakeBMesh.from_object

    def _empty_in_edit_mode(self, obj, dg):
        if obj.mode == "EDIT":
            self.clear()
            self.source_name = obj.name
            self.verts = _FakeList([])
            self.edges = _FakeList([])
            self.faces = _FakeList([])
            return
        return orig_from_object(self, obj, dg)

    monkeypatch.setattr(_FakeBMesh, "from_object", _empty_in_edit_mode)

    diag = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["EditTarget"], "checks": ["topology"], "evaluated": True},
    )
    assert diag["objects"]["EditTarget"]["topology"]["vertices"] == 3
    assert diag["objects"]["EditTarget"]["topology"]["faces"] == 1
    assert "evaluated_fallback" not in diag["objects"]["EditTarget"]
    assert edit_target.to_mesh_clear_calls == 1
    assert all(bm.freed for bm in _FakeBMesh.allocated)

    edit_target.to_mesh_clear_calls = 0
    rep = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": "Body",
            "operations": ["mask_intersections"],
            "clipping_targets": ["EditTarget"],
        },
    )
    assert rep["operations"][0]["intersecting_face_count"] == 1
    assert "warnings" not in rep
    assert edit_target.to_mesh_clear_calls == 1
    assert all(bm.freed for bm in _FakeBMesh.allocated)


# ---------------------------------------------------------------------------
# 8. Split seams, negative scale, Unicode names, and boundary cases
# ---------------------------------------------------------------------------

def test_diagnose_self_intersections_skips_split_seam_and_keeps_coincident_duplicates(monkeypatch):
    # Faces 0 & 1 share 2 seam coords (distinct indices); faces 0 & 2 share 1 corner coord;
    # faces 0 & 3 are coincident duplicates (all 3 coords match); faces 0 & 4 are disjoint.
    mesh = _FakeMeshData(
        "Seamed",
        verts=[
            (0, 0, 0), (1, 0, 0), (0, 1, 0),   # face 0
            (0, 0, 0), (1, 0, 0), (0, -1, 0),  # face 1 (split edge: 2 coords shared)
            (0, 0, 0), (-1, 0, 0), (0, 1, 1),  # face 2 (split corner: 1 coord shared)
            (0, 0, 0), (1, 0, 0), (0, 1, 0),   # face 3 (coincident duplicate)
            (5, 5, 5), (6, 5, 5), (5, 6, 5),   # face 4 (disjoint)
        ],
        faces=[
            {"verts": [0, 1, 2]},
            {"verts": [3, 4, 5]},
            {"verts": [6, 7, 8]},
            {"verts": [9, 10, 11]},
            {"verts": [12, 13, 14]},
        ],
    )
    obj = _FakeObject("Seamed", data=mesh)
    _install_fake_blender(
        monkeypatch,
        [obj],
        self_overlap_map={"Seamed": [(0, 1), (0, 2), (0, 3), (0, 4)]},
    )
    si = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["Seamed"], "checks": ["self_intersections"]},
    )["objects"]["Seamed"]["self_intersections"]
    assert si["sample_pairs"] == [[0, 3], [0, 4]]
    assert si["self_intersecting_pair_count"] == 2
    assert si["self_intersecting_face_indices"] == [0, 3, 4]
    assert all(bm.freed for bm in _FakeBMesh.allocated)


@pytest.mark.parametrize(
    "verts,edges,expected_v,expected_e",
    [
        ([], [], 0, 0),
        ([(0, 0, 0), (1, 0, 0), (2, 0, 0)], [{"verts": [0, 1], "link_faces": []}], 3, 1),
    ],
)
def test_diagnose_and_repair_empty_and_zero_face_meshes(monkeypatch, verts, edges, expected_v, expected_e):
    obj = _FakeObject("Empty", data=_FakeMeshData("Empty", verts=verts, edges=edges, faces=[]))
    tgt = _FakeObject(
        "Target",
        data=_FakeMeshData("Target", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    _install_fake_blender(monkeypatch, [obj, tgt])

    diag = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["Empty", "Target"]})
    assert diag["objects"]["Empty"]["topology"]["vertices"] == expected_v
    assert diag["objects"]["Empty"]["topology"]["edges"] == expected_e
    assert diag["objects"]["Empty"]["topology"]["faces"] == 0
    assert diag["objects"]["Empty"]["normals"]["flipped_faces"] == 0
    assert diag["objects"]["Empty"]["self_intersections"]["self_intersecting_pair_count"] == 0
    assert diag["intersections"] == []

    rep = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": "Empty",
            "operations": [
                "merge_by_distance",
                "dissolve_degenerate",
                "delete_loose",
                "recalculate_normals",
                "mask_intersections",
            ],
            "clipping_targets": ["Target"],
        },
    )
    assert rep["after"]["faces"] == 0
    assert rep["operations"][4]["masked_vertex_count"] == 0
    assert all(bm.freed for bm in _FakeBMesh.allocated)


@pytest.mark.parametrize(
    "scale,expected_neg",
    [
        ((-1.0, 1.0, 1.0), True),
        ((-1.0, -1.0, -1.0), True),
        ((-1.0, -1.0, 1.0), False),
        ((1.0, 1.0, 1.0), False),
    ],
)
def test_repair_mesh_recalculate_normals_warns_on_negative_world_scale(monkeypatch, scale, expected_neg):
    obj = _FakeObject(
        "Scaled",
        data=_FakeMeshData("Scaled", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
        matrix_world=_Mat(scale=scale),
    )
    _install_fake_blender(monkeypatch, [obj])
    rep = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Scaled", "operations": ["recalculate_normals"]},
    )
    assert rep["operations"][0]["negative_scale"] is expected_neg
    has_warn = any("negative world scale" in w for w in rep.get("warnings", []))
    assert has_warn is expected_neg


@pytest.mark.parametrize(
    "scale,expected_neg",
    [
        ((-1.0, 1.0, 1.0), True),
        ((-1.0, -1.0, 1.0), False),
        ((-1.0, -1.0, -1.0), True),
        ((2.0, 2.0, 2.0), False),
    ],
)
def test_diagnose_normals_negative_scale_parity(monkeypatch, scale, expected_neg):
    obj = _FakeObject(
        "Scaled",
        data=_FakeMeshData("Scaled", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
        matrix_world=_Mat(scale=scale),
    )
    _install_fake_blender(monkeypatch, [obj])
    res = _exec_script(
        blender_scripts.DIAGNOSE_GEOMETRY,
        {"objects": ["Scaled"], "checks": ["normals"]},
    )
    assert res["objects"]["Scaled"]["normals"]["negative_scale"] is expected_neg


@pytest.mark.parametrize(
    "obj_name,target_name,group_name",
    [
        ("❤♻_衣" * 10, "❤♻_衣" * 8, "❤♻" * 30),
        ("A" * 60, "T" * 60, "G" * 70),
    ],
)
def test_repair_mesh_bounded_unicode_and_copy_names(monkeypatch, obj_name, target_name, group_name):
    src = _FakeObject(
        obj_name,
        data=_FakeMeshData(obj_name, verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    tgt = _FakeObject(
        target_name,
        data=_FakeMeshData(target_name, verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    _install_fake_blender(monkeypatch, [src, tgt])

    r1 = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": obj_name,
            "operations": ["mask_intersections"],
            "clipping_targets": [target_name],
            "mask_group_name": group_name,
            "copy_object": True,
        },
    )
    r2 = _exec_script(
        blender_scripts.REPAIR_MESH,
        {
            "object_name": obj_name,
            "operations": ["mask_intersections"],
            "clipping_targets": [target_name],
            "mask_group_name": group_name,
            "copy_object": True,
        },
    )
    vg = r1["operations"][0]["vertex_group"]
    mod = r1["operations"][0]["modifier_name"]
    for text, limit in [(vg, 54), (mod, 63), (r1["object"], 63)]:
        raw = text.encode("utf-8")
        assert len(raw) <= limit
        assert raw.decode("utf-8") == text
    assert r2["operations"][0]["vertex_group"] == vg
    assert r2["operations"][0]["modifier_name"] == mod
    assert r2["object"] == r1["object"]


@pytest.mark.parametrize("max_indices,expected_len,expected_trunc", [(0, 0, True), (1, 1, True), (2, 2, False), (3, 2, False)])
def test_diagnose_max_indices_boundary_truncation(monkeypatch, max_indices, expected_len, expected_trunc):
    mesh_a = _FakeMeshData(
        "A",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (2, 0, 0), (2, 1, 0), (2, 2, 0), (9, 9, 9), (8, 8, 8)],
        edges=[
            {"verts": [0, 1], "is_manifold": False, "is_boundary": False, "is_contiguous": False},
            {"verts": [1, 2], "is_manifold": False, "is_boundary": False, "is_contiguous": False},
            {"verts": [2, 0], "is_manifold": True, "is_boundary": False, "is_contiguous": False},
            {"verts": [3, 4], "is_manifold": True, "is_boundary": False, "is_contiguous": False},
            {"verts": [4, 5], "is_manifold": False, "is_boundary": True, "is_contiguous": True},
        ],
        faces=[
            {"verts": [0, 1, 2], "area": 0.0, "normal": (0, 0, 1), "flipped_on_recalc": True},
            {"verts": [3, 4, 5], "area": 0.0, "normal": (0, 0, 1), "flipped_on_recalc": True},
        ],
    )
    mesh_b = _FakeMeshData("B", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}])
    a = _FakeObject("A", data=mesh_a)
    b = _FakeObject("B", data=mesh_b)
    _install_fake_blender(
        monkeypatch,
        [a, b],
        self_overlap_map={"A": [(0, 1)]},
        overlap_map={("A", "B"): [(0, 0), (1, 0)]},
    )
    res = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["A", "B"], "max_indices": max_indices})
    topo = res["objects"]["A"]["topology"]
    norm = res["objects"]["A"]["normals"]
    si = res["objects"]["A"]["self_intersections"]
    pair = res["intersections"][0]
    assert len(topo["non_manifold_edge_indices"]) == expected_len
    assert len(topo["loose_vertex_indices"]) == expected_len
    assert len(topo["degenerate_face_indices"]) == expected_len
    assert topo["truncated"] is expected_trunc
    assert len(norm["inconsistent_edge_indices"]) == expected_len
    assert len(norm["flipped_face_indices"]) == expected_len
    assert norm["truncated"] is expected_trunc
    assert len(si["self_intersecting_face_indices"]) == expected_len
    assert si["truncated"] is expected_trunc
    assert len(pair["object_a_face_indices"]) == expected_len
    assert len(pair["object_a_vertex_indices"]) == min(6, max_indices)
    assert pair["truncated"] is True


def test_diagnose_epsilon_expands_aabb_and_server_clamps_max_indices(monkeypatch):
    a = _FakeObject("A", data=_FakeMeshData("A", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]))
    b = _FakeObject(
        "B",
        data=_FakeMeshData("B", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
        matrix_world=_Mat(offset=(1.05, 0.0, 0.0)),
    )
    env = _install_fake_blender(monkeypatch, [a, b], overlap_map={("A", "B"): [(0, 0)]})

    r0 = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["A", "B"], "checks": ["intersections"], "epsilon": 0.0})
    r1 = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["A", "B"], "checks": ["intersections"], "epsilon": 0.1})
    assert r0["aabb_candidate_pair_count"] == 0
    assert env.overlap_calls == [("A", "B")]
    assert r1["aabb_candidate_pair_count"] == 1
    assert len(r1["intersections"]) == 1

    captured = {}
    monkeypatch.setattr(server, "_run_script", lambda _s, args: (captured.update(args), {"objects": {}, "intersections": []})[1])
    asyncio.run(server.diagnose_geometry(None, checks=["topology", "normals", "topology"], max_indices=99999))
    assert captured["checks"] == ["topology", "normals"]
    assert captured["max_indices"] == 5000


def test_repair_mesh_mask_intersections_multi_target_aabb_and_stale_weight_clear(monkeypatch):
    body = _FakeObject(
        "Body",
        data=_FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    near = _FakeObject(
        "Near",
        data=_FakeMeshData("Near", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    far = _FakeObject(
        "Far",
        data=_FakeMeshData("Far", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
        matrix_world=_Mat(offset=(50.0, 0.0, 0.0)),
    )
    overlap_map = {("Body", "Near"): [(0, 0)], ("Body", "Far"): [(0, 0)]}
    env = _install_fake_blender(monkeypatch, [body, near, far], overlap_map=overlap_map)

    r1 = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Near", "Far", "Near"]},
    )
    assert r1["operations"][0]["clipping_targets"] == ["Near", "Far"]
    assert r1["operations"][0]["vertex_group"] == "MCP_HideClipped"
    assert env.overlap_calls == [("Body", "Near")]
    assert len(body.vertex_groups[0].weights) == 3

    overlap_map[("Body", "Near")] = []
    r2 = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Near", "Far"]},
    )
    assert r2["operations"][0]["masked_vertex_count"] == 0
    assert body.vertex_groups[0].remove_calls == 1
    assert body.vertex_groups[0].weights == {}


def test_repair_mesh_mask_intersections_restores_muted_mask_on_bvh_error(monkeypatch):
    body = _FakeObject(
        "Body",
        data=_FakeMeshData("Body", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    mask_mod = _FakeModifier("MCP_Mask_Hide", "MASK")
    mask_mod.show_viewport = True
    body.modifiers.append(mask_mod)
    shirt = _FakeObject(
        "Shirt",
        data=_FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    _install_fake_blender(monkeypatch, [body, shirt])

    def _boom(cls, _bm, epsilon=0.0):
        raise RuntimeError("BVH boom")

    monkeypatch.setattr(sys.modules["mathutils.bvhtree"].BVHTree, "FromBMesh", classmethod(_boom))
    with pytest.raises(RuntimeError, match="BVH boom"):
        _exec_script(
            blender_scripts.REPAIR_MESH,
            {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Shirt"]},
        )
    assert mask_mod.show_viewport is True
    assert all(bm.freed for bm in _FakeBMesh.allocated)


def test_repair_mesh_chained_all_five_operations_and_error_cases(monkeypatch):
    body = _FakeObject(
        "Body",
        data=_FakeMeshData(
            "Body",
            verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (1, 1, 0), (5, 5, 5)],
            edges=[
                {"verts": [0, 1], "link_faces": [0]},
                {"verts": [1, 2], "link_faces": [0]},
                {"verts": [2, 0], "link_faces": [0]},
            ],
            faces=[{"verts": [0, 1, 2], "normal": (0, 0, 1), "flipped_on_recalc": True}],
        ),
    )
    shirt = _FakeObject(
        "Shirt",
        data=_FakeMeshData("Shirt", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]),
    )
    lamp = _FakeObject("Sun", obj_type="LIGHT")
    _install_fake_blender(monkeypatch, [body, shirt, lamp], overlap_map={("Body", "Shirt"): [(0, 0)]})

    all_ops = ["merge_by_distance", "dissolve_degenerate", "delete_loose", "recalculate_normals", "mask_intersections"]
    res = _exec_script(
        blender_scripts.REPAIR_MESH,
        {"object_name": "Body", "operations": all_ops, "clipping_targets": ["Shirt"]},
    )
    assert [op["operation"] for op in res["operations"]] == all_ops

    bad_cases = [
        {"object_name": "Missing", "operations": ["recalculate_normals"]},
        {"object_name": "Sun", "operations": ["recalculate_normals"]},
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Missing"]},
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Sun"]},
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Body"]},
        {"object_name": "Body", "operations": []},
        {"object_name": "Body", "operations": ["merge_by_distance"], "merge_distance": float("nan")},
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Shirt"], "mask_epsilon": float("inf")},
        {"object_name": "Body", "operations": ["mask_intersections"], "clipping_targets": ["Shirt"], "mask_group_name": "   "},
    ]
    for args in bad_cases:
        err = _exec_script(blender_scripts.REPAIR_MESH, args)
        assert isinstance(err, dict) and "error" in err, f"Expected error for {args}, got {err}"


def test_diagnose_visibility_default_and_object_deduplication(monkeypatch):
    vis = _FakeObject("Visible", data=_FakeMeshData("Visible", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]), visible=True)
    hid = _FakeObject("Hidden", data=_FakeMeshData("Hidden", verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0)], faces=[{"verts": [0, 1, 2]}]), visible=False)
    _install_fake_blender(monkeypatch, [vis, hid])

    default_res = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"checks": ["topology"]})
    assert list(default_res["objects"]) == ["Visible"]

    explicit_res = _exec_script(blender_scripts.DIAGNOSE_GEOMETRY, {"objects": ["Hidden", "Hidden"], "checks": ["topology"]})
    assert list(explicit_res["objects"]) == ["Hidden"]


def test_server_tools_propagate_script_errors_and_runtime_exceptions(monkeypatch):
    monkeypatch.setattr(server, "_run_script", lambda _s, _a: {"error": "bad scene"})
    assert asyncio.run(server.diagnose_geometry(None)) == "Error: bad scene"
    monkeypatch.setattr(server, "_run_script", lambda _s, _a: (_ for _ in ()).throw(RuntimeError("socket down")))
    assert "socket down" in asyncio.run(server.diagnose_geometry(None))

    monkeypatch.setattr(server, "_run_edit_script", lambda _s, _a: {"error": "bad mesh"})
    assert asyncio.run(server.repair_mesh(None, "Cube", ["recalculate_normals"])) == "Error: bad mesh"
    monkeypatch.setattr(server, "_run_edit_script", lambda _s, _a: (_ for _ in ()).throw(RuntimeError("edit boom")))
    assert "edit boom" in asyncio.run(server.repair_mesh(None, "Cube", ["recalculate_normals"]))


def test_scene_summary_topology_flushes_edit_mode_and_frees_bmesh(monkeypatch):
    mesh = _FakeMeshData(
        "EditObj",
        verts=[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)],
        edges=[{"verts": [0, 2], "is_manifold": True, "is_boundary": False, "is_contiguous": False}],
        faces=[{"verts": [0, 1, 2]}, {"verts": [0, 2, 3]}],
    )
    obj = _FakeObject("EditObj", data=mesh, mode="EDIT")
    _install_fake_blender(monkeypatch, [obj])

    line = _topology_fn()(obj)
    assert obj.update_from_editmode_calls == 1
    assert "1 inconsistent-normal edges" in line
    assert all(bm.freed for bm in _FakeBMesh.allocated)



