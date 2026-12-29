"""Blender-side operations. Invoked from the headless loop or a live addon."""
from contextlib import ExitStack, redirect_stdout, redirect_stderr
import io
import os
from pathlib import Path
import runpy
import sys
import time

import bpy
from plus_shared import brief, guard, inside


def _new_output(root, name, suffix):
    path = inside(root, name, suffix)
    if path.exists():
        raise FileExistsError(f"Choose a fresh output name: {name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _script(root, req, extra=None):
    path = inside(root, req["script"], ".py")
    old_argv, old_path, old_dir = sys.argv[:], sys.path[:], os.getcwd()
    old_bytecode = sys.dont_write_bytecode
    before = set(sys.modules)
    cap = io.StringIO()
    try:
        sys.argv = [str(path), "--", *map(str, req.get("args", []))]
        sys.path[:0] = [str(path.parent), str(root)]
        sys.dont_write_bytecode = True
        os.chdir(root)
        with redirect_stdout(cap), redirect_stderr(cap):
            runpy.run_path(str(path), run_name="__main__", init_globals={"root": root, "request": req, **(extra or {})})
    finally:
        os.chdir(old_dir)
        sys.argv[:], sys.path[:] = old_argv, old_path
        sys.dont_write_bytecode = old_bytecode
        for key in set(sys.modules) - before:
            filename = getattr(sys.modules.get(key), "__file__", None)
            if filename and Path(filename).resolve().is_relative_to(root):
                sys.modules.pop(key, None)
    return {"log": brief(cap.getvalue())}


def _render(root, req):
    scene = bpy.context.scene
    r = scene.render
    out = _new_output(root, req["output"], ".png")
    if req.get("camera"):
        cam = scene.objects[req["camera"]]
        if cam.type != "CAMERA":
            raise ValueError("Expected a camera")
        scene.camera = cam
    if req.get("engine"):
        r.engine = req["engine"]
    if req.get("threads"):
        r.threads_mode = "FIXED"
        r.threads = int(req["threads"])
    if req.get("size"):
        w, h = map(int, req["size"])
        if not (4 <= w <= 16384 and 4 <= h <= 16384):
            raise ValueError("Bad render dimensions")
        r.resolution_x, r.resolution_y, r.resolution_percentage = w, h, 100
    if r.engine == "CYCLES":
        scene.cycles.device = "CPU"
        if req.get("gpu"):
            prefs = bpy.context.preferences.addons["cycles"].preferences
            for backend in ("OPTIX", "CUDA", "HIP", "ONEAPI", "METAL"):
                try:
                    prefs.compute_device_type = backend
                    prefs.get_devices()
                except (TypeError, RuntimeError):
                    continue
                if any(d.type == backend for d in prefs.devices):
                    for d in prefs.devices:
                        d.use = d.type == backend
                    scene.cycles.device = "GPU"
                    break
            if scene.cycles.device != "GPU":
                raise RuntimeError("No compatible Cycles GPU. Resubmit with gpu=false.")
        if req.get("samples"):
            scene.cycles.samples = max(1, int(req["samples"]))
    r.filepath = str(out)
    r.image_settings.file_format = "PNG"
    r.use_file_extension = True
    r.use_multiview = False
    if "FINISHED" not in bpy.ops.render.render(write_still=True) or not out.is_file():
        raise RuntimeError("Render did not create the requested PNG")
    return {"path": str(out.relative_to(root)), "bytes": out.stat().st_size, "engine": r.engine}


def _one(root, req, live):
    op = req["op"]
    if live and op not in {"diff", "inspect", "summary", "snapshot", "import_scene"}:
        raise ValueError("Unknown live operation")
    if op == "import_scene":
        if not live:
            raise ValueError("import_scene requires an open GUI")
        path = inside(root, req["source"], ".blend")
        if not path.is_file() or (bpy.data.filepath and Path(bpy.data.filepath).resolve() == path):
            raise ValueError("Choose a separate Blender file")
        previous = bpy.context.window.scene.name
        with bpy.data.libraries.load(str(path), link=False) as (src, dst):
            name = req.get("scene")
            if not name and len(src.scenes) == 1:
                name = src.scenes[0]
            if name not in src.scenes:
                raise ValueError(f"Choose scene from {src.scenes[:20]}")
            dst.scenes = [name]
        bpy.context.window.scene = dst.scenes[0]
        return {"active": bpy.context.window.scene.name, "previous": previous}
    if op == "script":
        return _script(root, req)
    if op == "render":
        return _render(root, req)
    if op == "inspect":
        from plus_inspect import inspect_scene
        return inspect_scene(req)
    if op in {"diff", "rebuild", "crop"}:
        import plus_scene
        return plus_scene.run(root, req)
    if op == "summary":
        scene = bpy.context.scene
        return {"scene": scene.name, "file": bpy.data.filepath, "objects": len(scene.objects),
                "names": sorted(ob.name for ob in scene.objects)[:max(0, min(100, int(req.get("limit", 8))))],
                "camera": scene.camera.name if scene.camera else None, "unit_scale": scene.unit_settings.scale_length}
    if op == "snapshot":
        out = _new_output(root, req["output"], ".blend")
        if "FINISHED" not in bpy.ops.wm.save_as_mainfile(filepath=str(out), copy=True, relative_remap=True):
            raise RuntimeError("Copy failed")
        return {"path": str(out.relative_to(root)), "bytes": out.stat().st_size}
    raise ValueError(f"Unknown operation {op}")


def run(root: Path, request: dict) -> dict:
    live = not bpy.app.background
    steps = request.get("steps") if request.get("op") == "batch" else [request]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        raise ValueError("Use 1 to 64 steps per batch")
    source = inside(root, request["blend"], ".blend") if request.get("blend") else None
    resources = set()
    for step in steps:
        if step["op"] in {"script", "rebuild", "diff", "crop"}:
            resources.add(str(root))
        if step["op"] == "import_scene":
            resources.add(str(inside(root, step["source"], ".blend")))
        if step.get("output"):
            resources.add(str(inside(root, step["output"])))
    if request.get("save_as"):
        resources.add(str(inside(root, request["save_as"], ".blend")))
    with ExitStack() as stack:
        for res in sorted(resources):
            stack.enter_context(guard(res))
        if live:
            if source or request.get("save_as"):
                raise ValueError("Use snapshot for a live copy; never open files over the active scene")
            if request.get("expected_file") and Path(bpy.data.filepath).resolve() != inside(root, request["expected_file"]):
                raise ValueError("Active Blender file differs from expected_file")
        elif source:
            if not source.is_file():
                raise FileNotFoundError(source)
            if "FINISHED" not in bpy.ops.wm.open_mainfile(filepath=str(source), load_ui=False, use_scripts=False):
                raise RuntimeError("Unable to open scene")
        else:
            bpy.ops.wm.read_factory_settings(use_empty=not request.get("default_scene", False))
        results = []
        for i, step in enumerate(steps, 1):
            if not live:
                print(f"PLUS_STEP {i}/{len(steps)}", flush=True)
            current = {**step, "threads": request.get("threads"), "gpu": request.get("gpu", False)}
            start = time.perf_counter()
            try:
                result = _one(root, current, live)
            except Exception as exc:
                raise RuntimeError(f"Step {i} {step['op']}: {brief(exc)}") from exc
            results.append({"op": step["op"], "ms": round(1000*(time.perf_counter()-start)), "result": result})
        answer = {"steps": results} if request["op"] == "batch" else results[0]["result"]
        if request.get("save_as"):
            answer["saved"] = _one(root, {"op": "snapshot", "output": request["save_as"]}, False)
        return answer
