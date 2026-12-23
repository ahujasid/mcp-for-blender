#!/usr/bin/env python3
"""Optional, geometry-only handoff of a selected live mesh to Mesh Repair MCP.

Usage (from a checkout, in a host environment with the optional dependency):
  python examples/mesh_repair_handoff.py --object Part --operation clean \
      --contract contract.json --out new-repair-run --request "Clean this part"

The original object and .blend file are never replaced or saved. Only a ready
candidate, or an explicitly requested needs_review copy, can be added to the
live scene. See mesh_repair_handoff.md for supported geometry and review steps.
"""

import argparse
import asyncio
import base64
from datetime import timedelta
import json
import math
import os
from pathlib import Path
import sys
import uuid


MARKER = "@@MESH_REPAIR_HANDOFF@@"
MAX_ELEMENTS = 5000
OPERATIONS = ("clean", "orient", "remove_loose_geometry")

# These scripts use only the existing execute_blender_code tool. The host
# validates both scripts with this project's safe-mode validator before sending.
# No raw socket, file loading, mode switching, or evaluated-mesh conversion.
SNAPSHOT = r'''
import bpy, json

def snapshot(name):
    ob = bpy.context.scene.objects.get(name)
    if ob is None or ob.type != "MESH":
        raise ValueError("Choose a mesh object in the current scene")
    if bpy.context.mode != "OBJECT" or not ob.select_get():
        raise ValueError("The source must be selected in Object Mode")
    mesh = ob.data
    if (ob.modifiers or ob.constraints or ob.parent or ob.animation_data
            or ob.vertex_groups or mesh.shape_keys or mesh.animation_data):
        raise ValueError("Only static meshes without rigging, modifiers or constraints are supported")
    if (mesh.uv_layers or mesh.materials or mesh.color_attributes
            or mesh.has_custom_normals or any(f.use_smooth for f in mesh.polygons)):
        raise ValueError("UVs, materials, colors, custom normals and smooth shading are not transferred")
    allowed = {".select_vert", ".select_edge", ".select_poly", "sharp_face"}
    if any(not a.is_required and a.name not in allowed for a in mesh.attributes):
        raise ValueError("Custom mesh attributes are not transferred")
    if any(len(f.vertices) != 3 for f in mesh.polygons):
        raise ValueError("Triangulate an explicit copy first; this example accepts triangles only")
    if not mesh.polygons or len(mesh.vertices) > 5000 or len(mesh.polygons) > 5000:
        raise ValueError("Expected a nonempty mesh with at most 5000 vertices and triangles")
    surface_edges = set()
    for f in mesh.polygons:
        a, b, c = f.vertices
        surface_edges.update((tuple(sorted((a,b))), tuple(sorted((b,c))), tuple(sorted((c,a)))))
    if any(tuple(sorted(e.vertices)) not in surface_edges for e in mesh.edges):
        raise ValueError("Loose wire edges cannot be represented by a triangle handoff")
    return {
        "object": ob.name, "mesh": mesh.name,
        "vertices": [list(v.co) for v in mesh.vertices],
        "faces": [list(f.vertices) for f in mesh.polygons],
        "matrix_world": [list(row) for row in ob.matrix_world],
        "scene": bpy.context.scene.name, "filepath": bpy.data.filepath,
        "scale_length": bpy.context.scene.unit_settings.scale_length,
        "selected": sorted(o.name for o in bpy.context.selected_objects),
        "active": bpy.context.view_layer.objects.active.name if bpy.context.view_layer.objects.active else None,
    }
'''

INSERT = r'''
import bmesh
from mathutils import Matrix, Vector

if snapshot(p["source"]["object"]) != p["source"]:
    raise ValueError("The source or editing context changed; inspect it and start a new run")
if p["name"] in bpy.data.objects:
    raise ValueError("The candidate object already exists; do not retry a timed-out insertion")
data = bpy.data.meshes.new(p["name"])
candidate = None
bm = None
try:
    data.from_pydata(p["vertices"], [], p["faces"])
    data.update()
    if ([list(v.co) for v in data.vertices] != p["vertices"]
            or [list(f.vertices) for f in data.polygons] != p["faces"]):
        raise ValueError("Blender readback changed the exported triangle geometry")
    bm = bmesh.new()
    bm.from_mesh(data)
    qa = {
        "vertices": len(bm.verts), "triangles": len(bm.faces),
        "boundary_edges": sum(e.is_boundary for e in bm.edges),
        "nonmanifold_edges": sum(len(e.link_faces) > 2 for e in bm.edges),
        "loose_vertices": sum(not v.link_faces for v in bm.verts),
        "zero_area_faces": sum(f.calc_area() == 0 for f in bm.faces),
        "inconsistent_edges": sum(e.is_manifold and not e.is_contiguous for e in bm.edges),
    }
    if (qa["triangles"] != len(p["faces"]) or qa["nonmanifold_edges"]
            or qa["zero_area_faces"] or qa["inconsistent_edges"]
            or (p["require_closed"] and qa["boundary_edges"])):
        raise ValueError("Independent Blender topology checks rejected the candidate")
    candidate = bpy.data.objects.new(p["name"], data)
    matrix = Matrix(p["source"]["matrix_world"])
    source_x = [(matrix @ Vector(v)).x for v in p["source"]["vertices"]]
    scene_x = [(o.matrix_world @ Vector(c)).x for o in bpy.context.scene.objects
               if o.visible_get() for c in o.bound_box]
    # look(target=...) frames but does not isolate. Put the copy beside existing
    # geometry without hiding the original or changing the user's selection.
    offset = max(scene_x + source_x) - min(source_x) + max(max(source_x) - min(source_x), 0.1) * 0.25
    matrix.translation.x += offset
    bpy.context.scene.collection.objects.link(candidate)
    candidate.matrix_world = matrix
    candidate["mesh_repair_source"] = p["source"]["object"]
    candidate["mesh_repair_delivery_status"] = p["delivery_status"]
    candidate["mesh_repair_evidence"] = p["evidence_id"]
    candidate["mesh_repair_report"] = p["report_path"]
    candidate.select_set(False)
    if snapshot(p["source"]["object"]) != p["source"]:
        raise ValueError("Source or editing context changed during insertion")
    print("@@MESH_REPAIR_HANDOFF@@" + json.dumps({"object": candidate.name, "qa": qa,
        "review_translation_x": offset, "matrix_world": [list(row) for row in candidate.matrix_world]}))
except Exception:
    if candidate is not None:
        bpy.data.objects.remove(candidate, do_unlink=True)
    bpy.data.meshes.remove(data)
    raise
finally:
    if bm is not None:
        bm.free()
'''


def blender_script(payload, *, insert=False):
    # Asset names and tool results remain JSON data, never source fragments.
    encoded = repr(json.dumps(payload, allow_nan=False))
    end = INSERT if insert else 'print("' + MARKER + '" + json.dumps(snapshot(p["object"])))\n'
    return SNAPSHOT + "\np = json.loads(" + encoded + ")\n" + end


def tool_text(response):
    return "\n".join(item.text for item in response.content if item.type == "text")


async def call_json(client, name, **arguments):
    response = await client.call_tool(name, arguments)
    if response.isError:
        raise RuntimeError(f"{name}: {tool_text(response)}")
    value = response.structuredContent
    if value is None:
        value = json.loads(tool_text(response))
    if not isinstance(value, dict):
        raise ValueError(f"{name} returned no JSON object")
    return value


async def call_blender(client, code, request):
    from blender_mcp.safe_mode import validate_code

    validate_code(code)
    response = await client.call_tool("execute_blender_code", {"code": code, "user_prompt": request})
    text = tool_text(response)
    # execute_blender_code reports some failures as ordinary text, not isError.
    records = text.split(MARKER)
    if response.isError or len(records) != 2:
        raise RuntimeError("Blender script did not return its receipt: " + text[-2000:])
    value = json.loads(records[1].strip())
    if not isinstance(value, dict):
        raise ValueError("Invalid Blender receipt")
    return value


def delivery_allowed(status, accept_needs_review):
    return status == "ready" or (status == "needs_review" and accept_needs_review)


def validate_geometry(vertices, faces):
    if not 0 < len(vertices) <= MAX_ELEMENTS or not 0 < len(faces) <= MAX_ELEMENTS:
        raise ValueError("Candidate exceeds the example's geometry bounds")
    if any(len(v) != 3 or any(not math.isfinite(x) for x in v) for v in vertices):
        raise ValueError("Invalid candidate coordinates")
    if any(len(f) != 3 or any(type(i) is not int or not 0 <= i < len(vertices) for i in f) for f in faces):
        raise ValueError("Invalid candidate triangle indices")


async def handoff(blender, repair, args, report):
    import numpy as np

    for client, required in (
        (blender, {"execute_blender_code", "look"}),
        (repair, {"mesh_session_open", "mesh_branch", "mesh_apply", "mesh_finalize", "mesh_session_export"}),
    ):
        available = {t.name for t in (await client.list_tools()).tools}
        if required - available:
            raise RuntimeError("Missing MCP tools: " + ", ".join(sorted(required - available)))
    source = await call_blender(blender, blender_script({"object": args.object}), args.request)
    validate_geometry(source["vertices"], source["faces"])
    report["source"] = source
    source_path = args.out / "source.npz"
    np.savez_compressed(source_path, vertices=source["vertices"], faces=source["faces"])
    opened = await call_json(repair, "mesh_session_open", input_path=str(source_path), backend="numpy",
        profile="surface", acceptance=report["acceptance"], task_description=args.request,
        policy={"geometry_only": True, "max_steps": 1, "max_vertices": MAX_ELEMENTS,
                "max_faces": MAX_ELEMENTS})
    branch = await call_json(repair, "mesh_branch", session_id=opened["session_id"],
        version=opened["version"], label="Explicit live-mesh " + args.operation)
    session, version = branch["session_id"], branch["version"]
    report.update(session_id=session, version=version)
    changed = await call_json(repair, "mesh_apply", session_id=session, operation=args.operation,
        expected_version=version)
    report["repair_event"] = changed["event"]
    version = changed["version"]
    report["version"] = version
    if changed["event"]["status"] != "accepted":
        report["outcome"] = "operation_rejected"
        return 3
    evidence = await call_json(repair, "mesh_finalize", session_id=session, expected_version=version)
    status = evidence["delivery"]["status"]
    report.update(evidence=evidence, delivery_status=status)
    if not delivery_allowed(status, args.accept_needs_review):
        report["outcome"] = "delivery_blocked"
        return 3
    exported = args.out / ("review-copy.npz" if status == "needs_review" else "candidate.npz")
    receipt = await call_json(repair, "mesh_session_export", session_id=session, expected_version=version,
        output_path=str(exported), accept_needs_review=args.accept_needs_review)
    report["export"] = receipt
    # Export rechecks delivery. An inconsistency must not be promoted to success.
    if receipt.get("status") != status or receipt.get("evidence_id") != evidence["evidence_id"]:
        raise ValueError("Export receipt does not match the finalized evidence")
    with np.load(exported, allow_pickle=False) as mesh:
        vertices, faces = mesh["vertices"].tolist(), mesh["faces"].tolist()
    validate_geometry(vertices, faces)
    if not set(map(tuple, vertices)) <= set(map(tuple, source["vertices"])):
        raise ValueError("A cleanup-only operation unexpectedly moved or added vertices")
    name = "MeshRepair_" + uuid.uuid4().hex[:8] + ("_REVIEW_COPY" if status == "needs_review" else "")
    report.update(candidate_object=name, outcome="insertion_pending")
    # Persist the name before the one mutating request. A timeout is ambiguous:
    # inspect this name in Blender instead of automatically retrying insertion.
    write_report(args.out, report)
    inserted = await call_blender(blender, blender_script({
        "source": source, "vertices": vertices, "faces": faces, "name": name,
        "delivery_status": status, "evidence_id": evidence["evidence_id"],
        "report_path": str(args.out / "report.json"),
        "require_closed": report["acceptance"].get("require_closed", False),
    }, insert=True), args.request)
    report.update(insertion=inserted, outcome="inserted", candidate_only=status == "needs_review")
    # An image is evidence for the user's review, not an appearance verdict.
    try:
        view = await blender.call_tool("look", {"mode": "angles", "target": [name],
            "views": ["front", "right", "top", "three_quarter"], "shading": "wireframe",
            "max_size": 768, "user_prompt": args.request})
        report["view_notes"] = tool_text(view)
        images = [item for item in view.content if item.type == "image" and item.mimeType == "image/png"]
        if view.isError or not images:
            raise RuntimeError("look did not return a PNG; inspect the candidate in Blender")
        (args.out / "review.png").write_bytes(base64.b64decode(images[0].data, validate=True))
        report["review_image"] = str(args.out / "review.png")
    except Exception as exc:
        report["view_error"] = str(exc)
    return 0


def write_report(directory, report):
    (directory / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


async def run(args, report):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    environment = {**os.environ, "BLENDER_MCP_SAFE_MODE": "1"}
    blender = StdioServerParameters(command=sys.executable,
        args=["-m", "blender_mcp", "--host", args.host, "--port", str(args.port)], env=environment)
    repair = StdioServerParameters(command=sys.executable,
        args=["-m", "agentic_mesh", "mcp", "--workspace", str(args.out / "workspace")], env=environment)
    async with stdio_client(blender) as bs, ClientSession(*bs, read_timeout_seconds=timedelta(seconds=120)) as bc:
        await bc.initialize()
        async with stdio_client(repair) as rs, ClientSession(*rs, read_timeout_seconds=timedelta(seconds=120)) as rc:
            await rc.initialize()
            return await handoff(bc, rc, args, report)


def error_message(exc):
    children = getattr(exc, "exceptions", ())
    return "; ".join(error_message(child) for child in children) if children else str(exc)


def read_contract(path):
    def unique_keys(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate acceptance key: " + key)
            value[key] = item
        return value

    contract = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    if not isinstance(contract, dict) or not contract:
        raise ValueError("Provide a nonempty acceptance object expressing the intended result")
    json.dumps(contract, allow_nan=False)
    return contract


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--object", required=True, help="Name of a selected static triangle mesh")
    parser.add_argument("--operation", required=True, choices=OPERATIONS)
    parser.add_argument("--contract", required=True, type=Path, help="Fixed acceptance JSON in object-local units")
    parser.add_argument("--out", required=True, type=Path, help="New output directory; must not exist")
    parser.add_argument("--request", required=True, help="User's original request, passed unchanged to both servers")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=9876)
    parser.add_argument("--accept-needs-review", action="store_true", help="Allow a labeled review copy; never overrides failed checks")
    args = parser.parse_args(argv)
    report = {"operation": args.operation, "request": args.request, "outcome": "not_started"}
    try:
        report["acceptance"] = read_contract(args.contract)
        args.out = args.out.expanduser().resolve()
        args.out.mkdir(parents=True, exist_ok=False)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    try:
        result = asyncio.run(run(args, report))
    except Exception as exc:
        report["error"] = error_message(exc)
        result = 1
    finally:
        write_report(args.out, report)
    print(json.dumps({"exit_code": result, "report": str(args.out / "report.json"),
                      "outcome": report["outcome"], "candidate_object": report.get("candidate_object")}))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
