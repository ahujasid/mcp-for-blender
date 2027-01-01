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
  "action": "submit_and_wait",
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

Use `submit_and_wait` for a single call that enqueues once and waits up to `wait_seconds` (default 120, maximum 120). A job may still be queued or running when the wait ends. Continue with `status` and the same `job_id`. Submitting again creates a second job. The separate `timeout_seconds` limits actual execution. Use `submit` to enqueue immediately and receive the ID and log path, for example when submitting several independent jobs.

`status` accepts one `job_id` or multiple `job_ids` with `mode="any"|"all"`. Its default wait is zero. Set `wait_seconds=120` to reduce polling. Put `compact` and `wait_seconds` alongside `action`, outside `request`.

- `compact=true` is the MCP default. Active replies show the job ID, state and available progress, including `PLUS_PROGRESS current/total text`. Success returns the operation result without logs, step timings or warning text. Check `warning_count`, `unreserved_gpu` and any diagnostic flags such as `incomplete`.
- To see logs, warning text, resource usage and `recent_output`, call `status` with the same ID and `compact=false`. Use this mode from the start for scripts whose useful result is printed. The full log lives at `.blender-mcp/logs/<job_id>.log` with repeated deprecation warnings folded by default.
- Failures keep `error`, `error_detail`, the script location, traceback tail and last output. The direct cause appears in `error_detail.cause` unless suppressed with `from None`.

Tag submissions with `client` (e.g. `"claude"` or `"codex"`). Use `cancel` with one `job_id`, `stop` with `client` to cancel only that client's jobs, or `stop` without `client` to cancel **all** jobs in the project. `list` defaults to queued, running and cancelling jobs. Set `active_only=false` for history. Use `limit` (default 10, maximum 100) and `client` to filter. Submit dependent follow-up jobs with `after=[job_id]`; if a prerequisite fails, times out or is cancelled, dependent jobs cancel automatically with the upstream reason. `resources` and `local_project(action="help")` report `running_version` and `disk_version` and warn when the client needs to reconnect after an update. A client disconnect does not cancel a queued job. A later client can read it. An interrupted manager marks orphaned running jobs failed on recovery. Recheck output before retrying. Timed-out or cancelled operations may have partial outputs.

Use `local_project` with action `help` and optional value such as `rebuild` for the operation schemas.

| Feature numbers | Behavior |
| --- | --- |
| 01–04, 07–09 | Project SQLite queue, detached manager, reusable Blender process, ordered admission for conflicting paths, OS leases, status, cancellation and runtime timeout. Each job starts clean or loads its input blend. Up to 64 steps share one scene. |
| 05–06 | Use `rebuild` with an object of named `parts`. Each part declares a relative Python `script`, external `inputs` and `depends_on` names. Script globals include bpy, root, part and dependencies. Create only independent new objects. Cache keys use Blender version, files and dependency hashes. Restores reusable objects and associated assets from local blend libraries. Set force=true to bypass. |
| 10, 50 | `local_live` reads the GUI using summary, diff or inspect. snapshot with a fresh output saves a copy. Send the copy to local_job, then use import_scene with source and optional scene to append the saved result as a new scene. The previous scene remains. Use expected_file for a path check. Guarded GUI calls serialize by port or report busy. Writers protect project state and outputs with OS locks. |
| 11, 13–16 | diff compares a named snapshot of transforms, base mesh, UV, common materials and related fields. Set update=false to preserve the baseline. crop compares matching images and writes the changed rectangle. script runs a trusted project file with sys.argv=[path, "--", *args]. batch executes ordered steps and stops at the first error. Repeated script output is collapsed. |
| 17, 20 | `local_project` action profile, value local/assets/all selects discovery per server process. Clients may need to refresh tool lists. Profiles are not access controls. metrics summarizes the opt-in upstream local context log across clients (duration, image count, estimated response tokens and last tool-list length). Text estimates use characters/4 and images use pixels/750. Model prompts, thinking, provider caches and billing are outside this instrument. |
| 18, 47–49 | Both clients use the same skill and local project. Use `local_project` read, then write with value and matching revision. Conflicting writes fail. Store a short progress note, job IDs and paths. |
| 21–25 | `inspect` checks evaluated mesh dimensions in mm, intersecting surfaces, approximate closed-shell containment, clearance and optional sampled translations. Selectors accept exact names, wildcards (`車身_dark*`) and collections (`collection:輪子`). Pass `against=[...]` to compare two groups without intra-group all-pairs. `expose` checks multiple exterior camera angles for `inner` parts poking out of an `outer` shell, listing exposed objects, 3D spot coordinates and areas in mm² with red-highlighted PNGs. `compare` builds side-by-side comparison images with optional crop, two-point landmark alignment and grid overlay. |

### Scheduling and script outputs

Jobs that read the same blend can run together when they write separate files and their reservations fit. A waiting GPU job does not block unrelated CPU work. Conflicting jobs keep their submission order. Existing outputs are protected by default. The queue will never retry a partially executed script.

For trusted checks that never write project files, use `{"op":"script","script":"check.py","read_only":true,"inputs":["build/model.blend"]}`. Multiple readers can run together. Declare all files or directories read by the script in `inputs`, relative to the project. The queue also tracks the script itself and the job's `blend`. Omitting `inputs` or using `[]` reserves a read of the entire project. A conflicting writer waits for earlier readers and a reader waits for earlier conflicting writers. Add `after=[job_id]` when the check requires the producer to succeed. Ordering alone permits the check to run after a failed write.

Set `read_only` on each applicable script step. Do not combine it with outputs, overwrite or save_as on that step. Other batch steps retain their own claims. This flag is a scheduling promise. Python file writes are unrestricted. Writers can also declare `inputs` alongside their `outputs`.

By default, a trusted script without an output manifest gets exclusive access to the project in the background queue. For independent jobs, declare **all** files the script will write in `outputs`. Only do this when there are no other shared writes. For example:

```json
{
  "op": "script",
  "script": "launch.py",
  "args": ["scene.py", "build/views", "front"],
  "path_args": [0, 1],
  "outputs": ["build/views/front.png"],
  "resources": {"gpu": 1, "vram_mb": 4096, "memory_mb": 4096}
}
```

`path_args` converts zero-based argument positions to absolute paths under the project. A script's bare relative render path is resolved against the project before rendering. Blender's `//` paths retain their blend-relative meaning. The worker checks declared files for existence and nonzero size and checks PNG headers and end markers. It also reports project PNG stills detected by the render-write callback. Declare every expected file to catch a skipped render. No general Python I/O is intercepted.

Use either request-level fields or `request.resources` for gpu (boolean or 0/1), memory_mb, vram_mb and threads. Conflicting values, unexpected nested keys and step-level resource settings are rejected. Set the reservation on the whole batch. Without `gpu=true`, the worker temporarily selects CPU for Cycles and warns when it downgrades a scene. `save_as` preserves the original device and intentional script changes. A script that leaves GPU enabled can also report `unreserved_gpu: true`.

### Rendering several views in one job

```json
{
  "project": "C:/work/room",
  "action": "submit_and_wait",
  "request": {
    "op": "render",
    "blend": "room.blend",
    "output_dir": "preview",
    "views": ["front_left", "top", "camera:Kitchen", {"name":"entry","eye":[2,-4,1.6],"target":[0,0,1.2],"lens":35}],
    "engine": "CYCLES",
    "size": [960, 540],
    "samples": 8
  }
}
```

Use an existing camera name for interior shots. Replace `Kitchen` with the exact name from the scene. A custom perspective uses world-space `eye`, `target` and a focal length in millimeters. Presets and `{"name":"corner","direction":[1,-1,1]}` use orthographic framing of the scene bounds. Preset directions follow `front_axis` as in `expose`. For example, a closed room may show its exterior from a preset.

Choose 1–32 views, or omit `views` with `output_dir` to render all 14 presets (13 with `include_bottom=false`). The worker uses the scene materials and lighting, ignores camera cuts and crop borders in the temporary scene, and reports per-view progress. Each entry of `result.views` has `view`, `path` and `bytes`. PNG filenames use `prefix` (default `render_`) and the sanitized view name. Duplicate names are rejected. Provide `overwrite=true` to replace existing images. For a single still use `output` and optional `camera` instead of `output_dir` and `views`.

### Checking shell visibility

Use `local_project(action="help", value="expose")` for a short reference. This example checks a saved revision against a previous scene in the same project.

```json
{
  "op": "expose",
  "blend": "v16_cybertruck.blend",
  "baseline": "v15_cybertruck.blend",
  "outer": ["collection:車身", "collection:輪子", "collection:車艙", "collection:後照鏡和雨刷"],
  "inner": ["車身_dark*"],
  "views": ["low_back_left"],
  "front_axis": "-Y",
  "size": [640, 480],
  "output_dir": "build/preview/expose"
}
```

- The default 14 presets place the front camera on −Y looking toward +Y, back on +Y, left on −X and right on +X. For a vehicle facing +Y set `front_axis="+Y"`. This rotates the horizontal presets 180°. The example keeps the original −Y convention so the recorded `low_back_left` view stays reproducible. The other choices are `+X` and `-X`. Named cameras and explicit world directions stay fixed. Use `include_bottom=false` to skip the bottom preset.
- Both files use the same camera and framing. Keep object names, world origin, orientation and units consistent. The baseline uses the matching scene name or its only scene. Each pixel identifies the visible inner object. Differences are grouped by connected pixels **after** comparison. Red `new` and blue `removed` spots include the object, view, world-space center, estimated area in mm² and `pixel_bbox` measured from the upper left. `unchanged.area_mm2` sums visible area across views, so one surface can count more than once.
- Without a baseline, `exposed` includes visible inner meshes through normal openings. A single view cannot prove geometric penetration. With a baseline, `clean=true` means the comparison is complete and found no new exposure. Removed spots can still have blue images. Without a baseline, clean requires no reported exposure. `min_pixels` defaults to 2 per object per view and change direction. Increase resolution for small defects.
- `inner` takes precedence over `outer`. Optional `exclude` removes meshes from both groups. Check `unmatched` and `baseline_unmatched` for failed selectors, `skipped` for missing geometry and `empty_views` for cameras missing the model. Incomplete checks always set `incomplete=true` and `clean=false`. Selected meshes render in isolated scenes even when their collections are excluded. The diagnostic uses render modifiers and ignores the original materials, borders, compositor and film settings.
- Reuse an output directory with `overwrite=true` to replace the checked views. For a complete check, `removed_images` lists stale images deleted for views with no reported spots. Only `{prefix}{view}.png` paths for this run qualify (default prefix `expose_`). Deletion requires an export tag or matching older queue history and file timestamp. Unknown images are kept with a warning. Without overwrite, use a fresh directory.

### Quality checks and render differences

Run these as local_job requests. Both use Blender's own Python and NumPy. They require no AI service.
For a report only, submit `{"op":"quality","blend":"room.blend","objects":["Door*","collection:Walls"]}`.
To check before spending time rendering, run the following batch with your scene camera.

```json
{
  "op": "batch",
  "blend": "room.blend",
  "steps": [
    {"op":"quality","fail_on_issues":true},
    {"op":"render","output":"new.png","size":[960,540],"engine":"CYCLES","samples":16},
    {"op":"image_diff","before":"old.png","after":"new.png","output":"heat.png","crop_output":"detail.png"}
  ]
}
```

- `quality` evaluates the current frame, including modifiers. Omit objects to check all scene meshes. Inspect `clean`, `complete`, `counts` and `issues`. A report can succeed with findings. With `fail_on_issues=true` findings or incomplete coverage stop the batch before the next step. Run report-only first to see details. Open surfaces, intentional intersections, nested parts and untextured meshes can be legitimate.
- Checks cover topology, coincident vertices, winding, material slots, external FILE/MOVIE textures, UV problems and inter-object surface contact or containment. For hidden parts use `expose` with explicit outer and inner selectors. To test mirror symmetry across the world X=0 plane, add `"symmetry_axis":"X","symmetry_tolerance_mm":0.1`. This checks reflected vertex positions across the selection, including separate left and right objects. Y and Z are supported. It does not compare materials or connectivity.
- Coverage caps are 250 meshes, 500,000 combined vertices, edges and loops, 50,000 triangles per collision surface and 25 million potential triangle pairs for overlapping bounds. Split large selections and check `complete`. The issue list defaults to 50 rows (`limit` 1–500). `truncated` flags omitted data.
- `image_diff` needs aligned images with equal pixel dimensions. Lock the camera, sampling seed and lighting when comparing geometry. The maximum absolute decoded RGBA channel difference must exceed `threshold` (default 0.03, range 0–1). Values are clipped to this range. `changed_percent` is 0–100. `bbox_xyxy` uses a top-left origin and exclusive end coordinates. The optional crop contains the changed region of the after image. No detected changes returns a null box and a full-size crop. The independent SSIM score averages local luminance similarity in windows up to 7×7 on a mid-gray background.
- Heatmap and crop must be distinct PNG paths separate from the inputs. For separate jobs, keep the after image in `request.after` and pass the producer job ID in `local_job(after=[...])`. Existing `diff` compares scene state, `compare` makes a side-by-side panel, and `crop` provides a lightweight crop.

### Re-rendering existing images

To update existing images, keep the output manifest and add `"overwrite": true` next to `"op": "script"`, `"op": "render"`, `"op": "compare"`, `"op": "image_diff"` or `"op": "expose"`. For a batch set it on the relevant step, or on the whole batch with per-step overrides. The flag must be a JSON boolean. Only declared PNG, JPEG and WebP outputs and built-in PNG renders can be replaced. Blend files, snapshots and other files remain create-only.

Existing images are backed up beside the target and checked with SHA-256 before the writer runs. The worker checks for a changed file and decodes the image. The response lists updated paths in `replaced`. The manager restores original images when a step fails, the worker exits unexpectedly, or the job is cancelled or times out. New files and arbitrary undeclared script writes are outside that rollback. Avoid external edits during the job. If the manager or computer itself stops abruptly, inspect the hidden `.filename.job_id.bak` before resubmitting.

### Limits

- Scripts and project data must be trusted. Scripts run with the user's permissions, can write files independently, and are not sandboxed. Safe mode disables new script and rebuild submissions. Snapshots always require fresh names. A batch has no global rollback. Locks coordinate participating clients, not manual edits, other applications or arbitrary script I/O. A live command still runs on Blender's main thread.
- Jobs use `.blender-mcp` under the project for queue data, local notes, snapshots, crops and cached assets. Keep this folder private. An ignore file is created on first use. Do not share credentials or commit generated project state. The queue is intended for local disks. Scripts must explicitly declare files needed for cache invalidation. Diff is not a full binary comparison.
- Motion checks cover only supplied translations, up to 32. A null collision or clearance is inconclusive. Pair tests skip degenerate surfaces or objects over 50,000 triangles. Distance estimation stops after 250,000 nearby edge pairs. These checks do not certify a construction design.

### Resource controls

Set identical environment values for both clients. `BLENDER_MCP_MAX_WORKERS` (default 1), `BLENDER_MCP_CPU_THREADS`, `BLENDER_MCP_MEMORY_MB`, `BLENDER_MCP_GPU_SLOTS` (default 1) and `BLENDER_MCP_VRAM_MB` (default 0, unlimited) control active reservations across projects. Request threads, memory_mb, gpu and vram_mb at the top level. These are scheduling budgets, not operating system hard limits. Optional `BLENDER_MCP_NVIDIA_SMI` is an absolute executable path for sampling free memory and utilization of the first GPU. If unavailable, admission relies on reservations. Cycles GPU jobs require gpu=true. Use `BLENDER_MCP_IDLE_SECONDS` to control idle shutdown (default 15). The default timeout_seconds is 600 from worker start. A job waiting on resources can be cancelled.

### Verification

With BLENDER_EXECUTABLE set, use the installed environment to run `python tests/test_plus_jobs.py`, `python tests/test_plus_compact.py` and `python tests/plus_mcp_smoke.py`. Run the following scripts using Blender.

```text
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_quality_smoke.py
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_image_diff_smoke.py
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_render_views_smoke.py
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_scene_smoke.py
blender -b --factory-startup --offline-mode --python-exit-code 1 --python tests/plus_inspect_smoke.py
```
