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
from .plus_shared import brief, inside
from .safe_mode import safe_mode_enabled

ENABLED = os.getenv("BLENDER_MCP_PLUS") == "1"
CORE = {"get_scene_info", "get_addon_status", "execute_blender_code", "look",
        "local_job", "local_project", "local_live"}
PROFILES = {"local": CORE, "assets": CORE | {"search_assets", "import_asset"}, "all": None}
PROFILE = os.environ.get("BLENDER_MCP_PROFILE", "local")
INSTRUCTIONS = """Local Blender. Use local_project(action='help') for schemas. Use local_job for
headless background tasks and local_live for GUI snapshots/inspection. Use project-relative paths
under an absolute existing project. No cloud without permission. Use local_project(action='profile',
value='all') to discover optional tools. Treat scripts as trusted local code only."""
GUIDE = {
    "job": "local_job(project, action, request?, job_id?, wait_seconds?). submit returns ID; status can wait 0-40s. list, resources, cancel, stop (cancels all jobs in project).",
    "request": "op required. Optional blend='input.blend' (else empty; default_scene=true for cube), save_as='fresh.blend', timeout_seconds=600, gpu=false, threads, memory_mb, vram_mb. Fresh outputs only.",
    "batch": "steps=[{op:...},...] up to 64 ordered operations in a single scene. Set blend, save_as and resources at top level.",
    "script": "script='trusted.py', args=[]; runs in project, sys.argv=[path,'--',*args]. No sandbox. Runs as __main__.",
    "render": "output='fresh.png', camera?, engine='CYCLES' or 'BLENDER_EEVEE', size=[w,h], samples?.",
    "import_scene": "GUI only. Appends a trusted source='result.blend' as a separate scene, switches to it and preserves the previous scene. Set scene if ambiguous.",
    "summary": "limit=8. snapshot: output='fresh.blend'. Live mode accepts expected_file for checking.",
    "inspect": "objects=[names], checks=['measure','geometry','collision','clearance','materials'], clearance_mm=10, motion_offsets_mm=[[x,y,z]], limit=20.",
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


def _job(root, action, request, job_id, wait):
    if action == "submit":
        if not isinstance(request, dict) or request.get("op") not in {
                "inspect", "summary", "diff", "rebuild", "crop", "batch", "render", "snapshot", "script"}:
            raise ValueError("Specify request.op. See local_project help.")
        if safe_mode_enabled() and any(s.get("op") in {"script", "rebuild"}
                                       for s in [request, *request.get("steps", [])]):
            raise ValueError("Script execution and rebuild are disabled in safe mode")
        return plus_jobs.submit(root, request)
    deadline = time.monotonic() + max(0, min(40, wait))
    while True:
        data = plus_jobs.manage(root, action, job_id)
        if action != "status" or data["status"] not in {"running", "queued", "cancelling"} or time.monotonic() >= deadline:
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


def register(mcp, connection):
    @mcp.tool()
    async def local_job(project: str, action: str, request: dict | None = None,
                        job_id: str = "", wait_seconds: float = 0) -> str:
        """Headless Blender. submit request={op:summary|inspect|diff|crop|script|rebuild|render|snapshot|batch}, status (wait up to 40s), list, cancel, resources, stop. See local_project help."""
        try:
            return _dump(await asyncio.to_thread(_job, _root(project), action, request, job_id, wait_seconds))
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
        """help (value=topic), read/write shared handoff, metrics, profile (value=local/assets/all)."""
        global PROFILE
        if action == "help":
            return _dump(GUIDE if not value else GUIDE.get(value, list(GUIDE)))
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
