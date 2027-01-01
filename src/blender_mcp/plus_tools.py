"""Opt-in local tools. All simulator state is local to the project."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import time

from mcp.server.fastmcp import Context
from mcp.types import Tool

from . import context_log, plus_jobs
from .plus_shared import brief, inside, version_info
from .safe_mode import safe_mode_enabled

ENABLED = os.getenv("BLENDER_MCP_PLUS") == "1"
CORE = {"get_scene_info", "get_addon_status", "execute_blender_code", "look",
        "local_job", "local_project", "local_live"}
PROFILES = {"local": CORE, "assets": CORE | {"search_assets", "import_asset"}, "all": None}
PROFILE = os.environ.get("BLENDER_MCP_PROFILE", "local")
_JOB_OPS = {
    "quality", "image_diff", "inspect", "summary", "diff", "rebuild", "crop", "batch",
    "render", "snapshot", "script", "expose", "protrude", "compare",
}
INSTRUCTIONS = """Local Blender. Use local_project(action='help') for schemas and version checks.
Use local_job for headless background tasks and local_live for GUI snapshots/inspection. Use
project-relative paths under an absolute existing project. No cloud without permission. Use
local_project(action='profile', value='all') to discover optional tools. Treat scripts as trusted
local code only."""
GUIDE = {
    "job": (
        "local_job(project, action, request?, job_id?, job_ids?, mode='all', wait_seconds?, "
        "active_only=true, limit=10, client?, after?, compact=true). submit_and_wait submits once, "
        "waits up to 120s (default 120), then returns status. If active, reuse job_id with status, never resubmit. "
        "submit queues immediately and returns job_id and log_path (.blender-mcp/logs/<job_id>.log). "
        "status waits 0-120s (default 0) on job_id or job_ids (mode='any'|'all'). Compact replies show "
        "progress while active, results and warning_count on success, full errors on failure. "
        "Use compact=false for recent_output, logs and warning text. list shows active jobs by default, "
        "active_only=false includes history. Filter by client and limit (1-100). "
        "resources includes running_version and disk_version. stop with client stops only that client's jobs; "
        "without client cancels all jobs in project."
    ),
    "request": (
        "op required. Optional blend='input.blend' (else empty; default_scene=true for cube), "
        "save_as='fresh.blend', after=['prev_job_id'], client='claude'|'codex', timeout_seconds=600, "
        "gpu=false, threads, memory_mb, vram_mb (also accepted in resources), fold_deprecations=true. "
        "Create-only by default. Set overwrite=true for named PNG/JPEG/WebP image outputs on "
        "script/render/compare/image_diff/expose or batch. Never replaces .blend."
    ),
    "batch": (
        "steps=[{op:...},...] up to 64 ordered operations in a single scene. Set blend, save_as and "
        "resource limits on the batch. Put gpu, threads, memory_mb, vram_mb at request level or in "
        "request.resources, never in steps."
    ),
    "script": (
        "script='trusted.py', args=[], path_args=[zero-based indexes to absolutize]. Declare "
        "outputs=['view.png',...] to verify expected files and allow independent jobs to overlap. "
        "For trusted scripts that never write, set read_only=true. List all project inputs in "
        "inputs=['data.csv',...] or omit for a project-wide read. Scheduling only, no sandbox. "
        "Use after=[job_id] to require successful completion of a producer. "
        "overwrite=true permits replacing listed PNG, JPEG and WebP images. Print 'PLUS_PROGRESS i/n text' "
        "for live progress updates. Without gpu=true, Cycles temporarily uses CPU with a warning. "
        "save_as preserves the device including deliberate script changes. error_detail reports the "
        "final exception, file, line, traceback tail, last output and any unsuppressed cause."
    ),
    "render": (
        "Single PNG: output='view.png', camera?. Multi-view: output_dir='views', prefix='render_', "
        "views=['front','front_left','camera:Camera'] or expose-style specs. Omit views for all 14 presets. "
        "front_axis='-Y', include_bottom=true. Each view returns view and path. "
        "Both modes: overwrite=false, engine='CYCLES' or 'BLENDER_EEVEE', size=[w,h], samples?."
    ),
    "import_scene": "GUI only. Appends a trusted source='result.blend' as a separate scene, switches to it and preserves the previous scene. Set scene if ambiguous.",
    "summary": "limit=8. snapshot: output='fresh.blend'. Live mode accepts expected_file for checking.",
    "image_diff": (
        "Same-size before/after images, output='heat.png', optional crop_output='detail.png', "
        "threshold=0.03 (0..1). Returns changed_pixels, changed_percent, bbox_xyxy (top-left, "
        "exclusive end), ssim. No changes: null box and full after crop. Pass dependencies as "
        "local_job(after=[job_id]) outside request."
    ),
    "quality": (
        "Check scene meshes for geometry, surface intersections, UV and material/texture problems. "
        "Optional objects=['Door*','collection:Walls'], limit=50 issue rows. Check clean and complete. Optional symmetry_axis (X/Y/Z, world origin), symmetry_tolerance_mm=0.1. "
        "Put before render in batch with fail_on_issues=true to stop on findings or incomplete checks."
    ),
    "inspect": (
        "objects=[names, '車身_dark*' wildcards, or 'collection:輪子'], optional against=[second group] "
        "for cross-group checks without intra-group all-pairs. checks=['measure','geometry','collision',"
        "'clearance','materials'], clearance_mm=10, motion_offsets_mm=[[x,y,z]], limit=20 (1..500)."
    ),
    "expose": (
        "outer=['collection:車身'], inner=['車身_dark*'], exclude=[] (inner wins over outer). "
        "Optional baseline='old.blend' compares visibility using identical cameras. Red new and blue "
        "removed spots give object, 3D center, area_mm2 and pixel_bbox. unchanged totals area only. "
        "Without baseline, all visible inner parts are red, including normal openings. "
        "Check incomplete, unmatched and baseline_unmatched. clean requires complete checks and no new "
        "spots (no visible spots without baseline). Default front_axis='-Y' views from -Y, back from +Y. "
        "Use +Y, +X or -X to rotate presets only. views=[preset or {name,direction}], include_bottom=true, "
        "size=[640,480], min_pixels=2, output_dir='build/preview/expose', prefix='expose_'. "
        "overwrite=true can remove old PNGs for checked views without reported spots (removed_images)."
    ),
    "compare": (
        "Side-by-side before/after or reference photo + render comparison. left/right (or before/after) "
        "image paths, output='compare.png', optional align={'left':[[x1,y1],[x2,y2]],'right':[[u1,v1],[u2,v2]]} "
        "(pixel or 0..1 normalized coordinates; optional rotate=true), crop=[x0,y0,x1,y1] or left_crop/right_crop, "
        "grid=true|divisions|{step,opacity}, layout='horizontal'|'vertical', overwrite=false."
    ),
    "diff": "snapshot='default', update=true. Compares with last named baseline.",
    "crop": "before='a.png', after='b.png', threshold=0.01, padding=8. Returns changed region path.",
    "rebuild": "parts={name:{script:'part.py',inputs:[],depends_on:[]}}, force=false. Trusted scripts must create independent objects, never reset or edit other parts.",
    "handoff": "local_project(action='read' or 'write',project=...,value='note',revision=0). Read first and pass current revision to write.",
    "tools": "local_project(action='profile',value='local'|'assets'|'all') changes discovery in this server process. metrics returns local estimates, not billing.",
}


def _root(project):
    path = Path(project)
    if not path.is_absolute() or not path.is_dir() or path.resolve() == Path(path.anchor):
        raise ValueError("Use an existing absolute project directory, not a drive root")
    path = path.resolve()
    state = inside(path, ".blender-mcp")
    state.mkdir(exist_ok=True)
    ignore = state / ".gitignore"
    try:
        with ignore.open("x", encoding="utf-8") as f:
            f.write("*\n")
    except FileExistsError:
        pass
    return path


def _handoff(root, write, text, revision):
    db = sqlite3.connect(inside(root, ".blender-mcp/handoff.db"))
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS handoff (rev INTEGER PRIMARY KEY, note TEXT)")
            rev, note = db.execute("SELECT rev,note FROM handoff LIMIT 1").fetchone() or (0, "")
            if write:
                if revision != rev:
                    raise ValueError(f"Stale handoff; read revision {rev} before writing")
                if len(text) > 4096:
                    raise ValueError("Keep handoffs under 4096 characters")
                db.execute("DELETE FROM handoff")
                rev, note = rev + 1, text
                db.execute("INSERT INTO handoff VALUES (?,?)", (rev, note))
            return {"revision": rev, "note": note}
    finally:
        db.close()


def _metrics():
    path = context_log.context_log_path()
    out = dict(enabled=context_log.context_log_enabled(), calls=0, images=0, duration_ms=0,
               estimated_response_tokens=0, last_schema_chars=0)
    if path.exists():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("event") == "tools/list":
                    out["last_schema_chars"] = row.get("total_chars", 0)
                elif row.get("event") == "tools/call":
                    out["calls"] += 1
                    out["duration_ms"] += row.get("duration_ms", 0)
                    out["images"] += len(row.get("images", []))
                    out["estimated_response_tokens"] += row.get("est_tokens", 0)
    return out


def _job(root, action, request, job_id, wait, *, job_ids=None, mode="all",
         active_only=True, limit=10, client=None, after=None, compact=True):
    if wait is None:
        wait = 120 if action == "submit_and_wait" else 0
    if action in {"submit", "submit_and_wait"}:
        if not isinstance(request, dict) or request.get("op") not in _JOB_OPS:
            raise ValueError("Specify request.op. See local_project help.")
        if safe_mode_enabled() and any(s.get("op") in {"script", "rebuild"}
                                       for s in [request, *request.get("steps", [])]):
            raise ValueError("Script execution and rebuild are disabled in safe mode")
        if action == "submit_and_wait" and (job_id or job_ids is not None):
            raise ValueError("Use status to wait for an existing job")
        submitted = plus_jobs.submit(root, request, client=client, after=after)
        if action == "submit":
            return submitted
        action, job_id = "status", submitted["job_id"]
    elif isinstance(request, dict):
        if job_ids is None and "job_ids" in request:
            job_ids = request["job_ids"]
        if mode == "all" and "mode" in request:
            mode = request["mode"]
        if active_only and "active_only" in request:
            active_only = request["active_only"]
        if limit == 10 and "limit" in request:
            limit = request["limit"]
        if client is None and "client" in request:
            client = request["client"]

    deadline = time.monotonic() + max(0, min(120, wait))
    while True:
        data = plus_jobs.manage(
            root, action, job_id,
            job_ids=job_ids, mode=mode,
            active_only=active_only, limit=limit,
            client=client, compact=compact,
        )
        if action != "status" or time.monotonic() >= deadline:
            return data
        if job_ids is not None:
            if data.get("done"):
                return data
        elif data["status"] not in {"running", "queued", "cancelling"}:
            return data
        time.sleep(.25)


def _live(connection, root, request):
    if request.get("op") not in {"inspect", "summary", "diff", "snapshot", "import_scene"}:
        raise ValueError("Use summary, inspect, diff, snapshot or import_scene")
    directory = str(Path(__file__).resolve().parent)
    # Both processes run on the same host. No project source is interpolated as code.
    code = f"""import sys, json, pathlib
sys.path.insert(0, {directory!r})
try:
    import plus_ops
    print('BLENDER_LOCAL_RESULT ' + json.dumps(plus_ops.run(pathlib.Path({str(root)!r}), json.loads({json.dumps(request)!r}))))
finally:
    sys.path.pop(0)
"""
    blender = connection()
    if blender.host not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("Live project paths require a local Blender")
    value = blender.send_command("execute_code", {"code": code})["result"]
    return json.loads(value.rsplit("BLENDER_LOCAL_RESULT ", 1)[1].strip())


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def visible(tools: list[Tool]):
    selected = PROFILES.get(PROFILE, CORE)
    return tools if selected is None else [t for t in tools if t.name in selected]


def _help_payload(topic: str) -> dict:
    ver = version_info()
    if not topic:
        return {**ver, **GUIDE}
    if topic == "version":
        return ver
    if topic in GUIDE:
        return {**ver, "topic": topic, "guide": GUIDE[topic]}
    return {**ver, "topics": list(GUIDE)}


def register(mcp, connection):
    @mcp.tool()
    async def local_job(
        project: str,
        action: str,
        request: dict | None = None,
        job_id: str = "",
        job_ids: list[str] | None = None,
        mode: str = "all",
        wait_seconds: float | None = None,
        active_only: bool = True,
        limit: int = 10,
        client: str | None = None,
        after: list[str] | None = None,
        compact: bool = True,
    ) -> str:
        """Headless Blender. submit_and_wait (default/max 120s) or submit. If still active use status with job_id or job_ids. compact=false for logs. list defaults to active jobs. cancel, resources, stop. See local_project help."""
        try:
            return _dump(await asyncio.to_thread(
                _job, _root(project), action, request, job_id, wait_seconds,
                job_ids=job_ids, mode=mode, active_only=active_only,
                limit=limit, client=client, after=after, compact=compact,
            ))
        except Exception as exc:
            raise ValueError(brief(exc)) from exc

    @mcp.tool()
    async def local_live(project: str, request: dict) -> str:
        """Open GUI scene. request.op: summary, inspect, diff, snapshot (output=fresh.blend), import_scene (source=result.blend). Optional expected_file."""
        try:
            return _dump(await asyncio.to_thread(_live, connection, _root(project), request))
        except Exception as exc:
            raise ValueError(brief(exc)) from exc

    @mcp.tool()
    async def local_project(ctx: Context, action: str = "help", project: str = "", value: str = "",
                            revision: int = -1) -> str:
        """help (value=topic; includes running_version vs disk_version), read/write shared handoff, metrics, profile (value=local/assets/all)."""
        global PROFILE
        if action == "help":
            return _dump(_help_payload(value))
        if action == "profile":
            if value not in PROFILES:
                raise ValueError("Choose local, assets or all")
            PROFILE = value
            await ctx.session.send_tool_list_changed()
            return _dump({"profile": PROFILE, "tools": [t.name for t in visible(await mcp.list_tools())]})
        if action == "metrics":
            return _dump(await asyncio.to_thread(_metrics))
        if action in {"read", "write"}:
            return _dump(_handoff(_root(project), action == "write", value, revision))
        raise ValueError("Unknown project action")
