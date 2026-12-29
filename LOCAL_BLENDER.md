# Local Blender for Claude Code and Codex

This fork extends [MCP for Blender](https://github.com/ahujasid/mcp-for-blender) 2.7.0 (ed60f22). It uses the upstream GUI add-on unchanged. The local tools are opt-in. They work with stdio on the same computer as Blender. Headless jobs need no GUI, add-on or cloud service. Tested on Windows with Blender 5.3.1 and Python 3.12.

## Setup

Check out the develop branch and run `uv sync --frozen --python 3.12`. Configure both clients to launch the virtual environment's Python with arguments `-B -m blender_mcp`. Avoid the upstream installer and bundled plugin wheels for this fork because they install upstream builds. Example for Claude Code on Windows, after adjusting paths:

```json
{
  "mcpServers": {
    "blender": {
      "type": "stdio",
      "command": "C:/tools/mcp-for-blender/.venv/Scripts/python.exe",
      "args": ["-B", "-m", "blender_mcp"],
      "env": {
        "BLENDER_MCP_PLUS": "1",
        "BLENDER_EXECUTABLE": "C:/Program Files/Blender Foundation/Blender 5.3/blender.exe",
        "DISABLE_TELEMETRY": "true",
        "BLENDER_MCP_CONTEXT_LOG": "1"
      }
    }
  }
}
```

In Codex use the same command and args under `[mcp_servers.blender]` and the same environment strings under `[mcp_servers.blender.env]`. Copy [skills/blender-local](skills/blender-local) into each client's user skills directory. Restart or reconnect the client. Remove the PLUS variable to restore upstream tool discovery. For GUI use, enable the checkout's addon.py in Blender. Keep the listener on loopback.

## Workflow

Use an absolute, existing, trusted project directory. Paths inside requests are relative to it. Send a job with `local_job`:

```json
{
  "project": "C:/work/room",
  "action": "submit",
  "request": {
    "op": "batch",
    "blend": "room.blend",
    "steps": [
      {"op":"inspect","objects":["Door","Desk"],"checks":["measure","clearance"],"clearance_mm":10},
      {"op":"render","engine":"CYCLES","size":[640,400],"samples":4,"output":"draft01.png"}
    ]
  }
}
```

Keep the returned job_id. Call `local_job` with the same project, action `status`, job_id and `wait_seconds` up to 40. Inspect the final status and result. A progress step is the current operation, not a rendering percentage. Use `cancel` with one job_id or `stop` to cancel **all** jobs in this project. `list` returns recent jobs, `resources` shows the worker budget. A client disconnect does not cancel a queued job. A later client can read it. An interrupted manager marks orphaned running jobs failed on recovery. Recheck output before retrying. Timed-out or cancelled operations may have partial outputs.

Use `local_project` with action `help` and optional value such as `rebuild` for the operation schemas.

| Feature numbers | Behavior |
| --- | --- |
| 01–04, 07–09 | Project SQLite queue, detached manager, reusable Blender process, FIFO admission, OS leases, status, cancellation and runtime timeout. Each job starts clean or loads its input blend. Up to 64 steps share one scene. |
| 05–06 | Use `rebuild` with an object of named `parts`. Each part declares a relative Python `script`, external `inputs` and `depends_on` names. Script globals include bpy, root, part and dependencies. Create only independent new objects. Cache keys use Blender version, files and dependency hashes. Restores reusable objects and associated assets from local blend libraries. Set force=true to bypass. |
| 10, 50 | `local_live` reads the GUI using summary, diff or inspect. snapshot with a fresh output saves a copy. Send the copy to local_job, then use import_scene with source and optional scene to append the saved result as a new scene. The previous scene remains. Use expected_file for a path check. Guarded GUI calls serialize by port or report busy. Writers protect project state and outputs with OS locks. |
| 11, 13–16 | diff compares a named snapshot of transforms, base mesh, UV, common materials and related fields. Set update=false to preserve the baseline. crop compares matching images and writes the changed rectangle. script runs a trusted project file with sys.argv=[path, "--", *args]. batch executes ordered steps and stops at the first error. Repeated script output is collapsed. |
| 17, 20 | `local_project` action profile, value local/assets/all selects discovery per server process. Clients may need to refresh tool lists. Profiles are not access controls. metrics summarizes the opt-in upstream local context log across clients (duration, image count, estimated response tokens and last tool-list length). Text estimates use characters/4 and images use pixels/750. Model prompts, thinking, provider caches and billing are outside this instrument. |
| 18, 47–49 | Both clients use the same skill and local project. Use `local_project` read, then write with value and matching revision. Conflicting writes fail. Store a short progress note, job IDs and paths. |
| 21–25 | inspect checks evaluated mesh dimensions in mm, intersecting surfaces, approximate closed-shell containment, clearance and optional sampled translations of the first object. It reports duplicate faces, topology and winding issues, missing textures, material slots and UV layers. Use small named selections on large scenes. |

### Limits

- Scripts and project data must be trusted. Scripts run with the user's permissions, can write files independently, and are not sandboxed. Safe mode disables new script and rebuild submissions. Output paths for built-in renders and snapshots must be fresh. A batch has no global rollback. Locks coordinate participating clients, not manual edits, other applications or arbitrary script I/O. A live command still runs on Blender's main thread.
- Jobs use `.blender-mcp` under the project for queue data, local notes, snapshots, crops and cached assets. Keep this folder private. An ignore file is created on first use. Do not share credentials or commit generated project state. The queue is intended for local disks. Scripts must explicitly declare files needed for cache invalidation. Diff is not a full binary comparison.
- Motion checks cover only supplied translations, up to 32. A null collision or clearance is inconclusive. Pair tests skip degenerate surfaces or objects over 50,000 triangles. Distance estimation stops after 250,000 nearby edge pairs. These checks do not certify a construction design.

### Resource controls

Set identical environment values for both clients. `BLENDER_MCP_MAX_WORKERS` (default 1), `BLENDER_MCP_CPU_THREADS`, `BLENDER_MCP_MEMORY_MB`, `BLENDER_MCP_GPU_SLOTS` (default 1) and `BLENDER_MCP_VRAM_MB` (default 0, unlimited) control active reservations across projects. Request threads, memory_mb, gpu and vram_mb at the top level. These are scheduling budgets, not operating system hard limits. Optional `BLENDER_MCP_NVIDIA_SMI` is an absolute executable path for sampling free memory and utilization of the first GPU. If unavailable, admission relies on reservations. Cycles GPU jobs require gpu=true. Use `BLENDER_MCP_IDLE_SECONDS` to control idle shutdown (default 15). The default timeout_seconds is 600 from worker start. A job waiting on resources can be cancelled.

### Verification

With BLENDER_EXECUTABLE set, use the installed environment to run `python tests/test_plus_jobs.py` and `python tests/plus_mcp_smoke.py`. Run the other two test scripts using Blender:

```text
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_scene_smoke.py
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_inspect_smoke.py
```
