"""Blender-side operations. Invoked from the headless loop or a live addon."""
from contextlib import ExitStack, contextmanager, redirect_stdout, redirect_stderr
import io
import os
from pathlib import Path
import runpy
import sys
import time

import bpy
from plus_shared import (
    IMAGE_SUFFIXES,
    StepFailure,
    brief,
    format_exception,
    guard,
    image_targets,
    inside,
    job_paths,
    protect_image,
    render_paths,
)


class _TeeStream(io.TextIOBase):
    """Captures script output while streaming lines to the worker pipe for live progress/logs."""

    def __init__(self, sink, passthrough=None, forbidden_token: str = ""):
        self.sink = sink
        self.passthrough = passthrough
        self.forbidden_token = forbidden_token
        self._pending = ""

    def write(self, data: str) -> int:
        if not isinstance(data, str):
            data = str(data)
        self.sink.write(data)
        if self.passthrough is not None and data:
            safe = data.replace(self.forbidden_token, "<marker>") if self.forbidden_token else data
            self._pending += safe
            if "\n" in self._pending or len(self._pending) >= 512:
                try:
                    self.passthrough.write(self._pending)
                    self.passthrough.flush()
                except OSError:
                    pass
                self._pending = ""
        return len(data)

    def flush(self) -> None:
        self.sink.flush()
        if self.passthrough is not None and self._pending:
            try:
                self.passthrough.write(self._pending)
                if not self._pending.endswith("\n"):
                    self.passthrough.write("\n")
                self.passthrough.flush()
            except OSError:
                pass
            self._pending = ""


def _new_output(root, name, suffix, replacing=()):
    path = inside(root, name, suffix)
    if path.exists() and path not in replacing:
        raise FileExistsError(f"Choose a fresh output name: {name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _verified(root, path):
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Missing or empty output: {path.relative_to(root)}")
    if path.suffix.lower() == ".png":
        with path.open("rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n" or path.stat().st_size < 33:
                raise RuntimeError(f"Invalid PNG: {path.name}")
            f.seek(-12, os.SEEK_END)
            if f.read(12) != b"\0\0\0\0IEND\xaeB\x60\x82":
                raise RuntimeError(f"Incomplete PNG: {path.name}")
    elif path.suffix.lower() in {".jpg", ".jpeg"}:
        with path.open("rb") as f:
            head = f.read(2)
            if head != b"\xff\xd8" or path.stat().st_size < 4:
                raise RuntimeError(f"Invalid JPEG: {path.name}")
    elif path.suffix.lower() == ".webp":
        with path.open("rb") as f:
            head = f.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
                raise RuntimeError(f"Invalid WebP: {path.name}")
    return {"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size}


def _cycles_backend() -> str:
    addon = bpy.context.preferences.addons.get("cycles")
    prefs = getattr(addon, "preferences", None) if addon else None
    backend = getattr(prefs, "compute_device_type", None)
    return backend if backend and backend != "NONE" else "GPU"


@contextmanager
def _reset_cycles_cpu(op, warnings):
    changed = []

    @bpy.app.handlers.persistent
    def force_cpu(scene, *_):
        cycles = getattr(scene, "cycles", None)
        if cycles is not None and cycles.device == "GPU":
            # The RNA default is CPU. An explicit script assignment to CPU
            # sets the property again and must survive save_as.
            cycles.property_unset("device")
            if cycles.device != "CPU":
                raise RuntimeError("Expected CPU as the default Cycles device")
            changed.append(scene)
            if len(changed) == 1:
                warnings.append("Cycles GPU temporarily switched to CPU without gpu=true reservation.")

    # A script may load another file or select GPU before invoking render.
    handlers = bpy.app.handlers.render_init
    handlers.append(force_cpu)
    try:
        for scene in bpy.data.scenes:
            force_cpu(scene)
        yield
    finally:
        if force_cpu in handlers:
            handlers.remove(force_cpu)
        for scene in changed:
            try:
                cycles = scene.cycles
            except ReferenceError:  # Script deleted the scene or loaded another file.
                continue
            if op not in {"script", "rebuild"} or not cycles.is_property_set("device"):
                cycles.device = "GPU"


def _script(root, req, extra=None):
    path = inside(root, req["script"], ".py")
    old_argv, old_path, old_dir = sys.argv[:], sys.path[:], os.getcwd()
    old_bytecode = sys.dont_write_bytecode
    before = set(sys.modules)
    cap = io.StringIO()
    live_pipe = sys.stdout if (bpy.app.background and extra is None) else None
    tee = _TeeStream(cap, passthrough=live_pipe, forbidden_token=req.get("_worker_marker", ""))
    outputs = {inside(root, name) for name in req.get("outputs", [])}
    for output in outputs:
        if output.exists() and output not in req.get("_replacing", ()):
            raise FileExistsError(f"Choose a fresh output name: {output.relative_to(root)}")
        output.parent.mkdir(parents=True, exist_ok=True)
    args = list(map(str, req.get("args", [])))
    for index in req.get("path_args", []):
        if type(index) is not int or not 0 <= index < len(args):
            raise ValueError("path_args requires valid zero-based argument indexes")
        args[index] = str(inside(root, args[index]))

    pre_devices = {
        sc.name: getattr(getattr(sc, "cycles", None), "device", None)
        for sc in bpy.data.scenes
    }
    gpu_renders: list[str] = []

    # Blender resolves bare relative render paths independently of Python's cwd.
    # Persist across scripts that call read_factory_settings/open_mainfile.
    @bpy.app.handlers.persistent
    def prepare(scene, *_):
        raw = scene.render.filepath
        if raw and not raw.startswith("//") and not Path(raw).is_absolute():
            scene.render.filepath = str(inside(root, raw))
        if (scene.render.engine == "CYCLES"
                and getattr(getattr(scene, "cycles", None), "device", None) == "GPU"):
            gpu_renders.append(_cycles_backend())

    @bpy.app.handlers.persistent
    def written(scene, *_):
        out_path = Path(bpy.path.abspath(scene.render.filepath)).resolve()
        if out_path.is_relative_to(root) and out_path.suffix.lower() == ".png":
            outputs.add(out_path)

    hooks = [(bpy.app.handlers.render_init, prepare), (bpy.app.handlers.render_write, written)]
    try:
        for registry, callback in hooks:
            registry.append(callback)
        sys.argv = [str(path), "--", *args]
        sys.path[:0] = [str(path.parent), str(root)]
        sys.dont_write_bytecode = True
        os.chdir(root)
        with redirect_stdout(tee), redirect_stderr(tee):
            try:
                runpy.run_path(
                    str(path),
                    run_name="__main__",
                    init_globals={"root": root, "request": req, **(extra or {})},
                )
            except SystemExit as exc:
                tee.flush()
                if extra is not None or exc.code not in (None, 0):
                    exc._plus_output = cap.getvalue()
                    raise
            except BaseException as exc:
                tee.flush()
                exc._plus_output = cap.getvalue()
                raise
            finally:
                tee.flush()
    finally:
        for registry, callback in hooks:
            if callback in registry:
                registry.remove(callback)
        os.chdir(old_dir)
        sys.argv[:], sys.path[:] = old_argv, old_path
        sys.dont_write_bytecode = old_bytecode
        for key in set(sys.modules) - before:
            filename = getattr(sys.modules.get(key), "__file__", None)
            if filename and Path(filename).resolve().is_relative_to(root):
                sys.modules.pop(key, None)

    fold_dep = req.get("fold_deprecations", True) is not False
    try:
        verified = [_verified(root, out) for out in sorted(outputs)] if outputs else []
    except BaseException as exc:
        exc._plus_output = cap.getvalue()
        raise

    result: dict = {"log": brief(cap.getvalue(), fold_deprecations=fold_dep)}
    if verified:
        result["outputs"] = verified

    if extra is None and not req.get("gpu", False):
        post_gpu = any(
            getattr(getattr(sc, "cycles", None), "device", None) == "GPU"
            and (pre_devices.get(sc.name) != "GPU" or sc.render.engine == "CYCLES")
            for sc in bpy.data.scenes
        )
        if gpu_renders or post_gpu:
            backend = gpu_renders[-1] if gpu_renders else _cycles_backend()
            result["unreserved_gpu"] = True
            result["warnings"] = [
                f"Cycles device is GPU ({backend}) without gpu=true reservation; "
                "set gpu=true (and vram_mb) to prevent concurrent GPU contention."
            ]
    return result


def _configure_render(scene, req):
    r = scene.render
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
    r.image_settings.file_format = "PNG"
    r.use_file_extension = True
    r.use_multiview = False


def _render_png(root, scene, out):
    scene.render.filepath = str(out)
    if "FINISHED" not in bpy.ops.render.render(scene=scene.name, write_still=True) or not out.is_file():
        raise RuntimeError("Render did not create the requested PNG")
    return _verified(root, out)


def _render(root, req):
    source = bpy.context.scene
    paths = render_paths(root, req)
    if paths is None:
        out = _new_output(root, req["output"], ".png", req["_replacing"])
        _configure_render(source, req)
        return {**_render_png(root, source, out), "engine": source.render.engine}

    from plus_visual import _camera, _parse_views, render_bounds
    views = _parse_views(source, req)
    for path in paths:
        _new_output(root, path.relative_to(root).as_posix(), ".png", req["_replacing"])
    bounds = render_bounds() if any(v["kind"] != "scene_cam" for v in views) else None
    with ExitStack() as stack:
        # Keep source lights, materials and objects while isolating render settings and camera.
        scene = source.copy()
        stack.callback(bpy.data.scenes.remove, scene)
        _configure_render(scene, req)
        # A saved camera cut or render region must not override an explicit view.
        scene.timeline_markers.clear()
        r = scene.render
        r.use_border = r.use_crop_to_border = False
        size = (r.resolution_x * r.pixel_aspect_x, r.resolution_y * r.pixel_aspect_y)
        results = []
        for i, (spec, path) in enumerate(zip(views, paths), 1):
            with ExitStack() as view_stack:
                cam = spec.get("camera")
                if cam is None:
                    cam = _camera(view_stack, spec, bounds, size)
                    scene.collection.objects.link(cam)
                scene.camera = cam
                print(f"PLUS_PROGRESS {i}/{len(views)} {path.stem}", flush=True)
                results.append({"view": spec["name"], **_render_png(root, scene, path)})
        return {"engine": r.engine, "views": results}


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
    if op == "image_diff":
        import plus_image_diff
        return plus_image_diff.run(root, req)
    if op == "quality":
        import plus_quality
        if type(req.get("fail_on_issues", False)) is not bool:
            raise ValueError("fail_on_issues must be a boolean")
        report = plus_quality.run(root, req)
        if req.get("fail_on_issues") and not report["clean"]:
            raise ValueError(f"Quality check failed: {report['counts']}, "
                             f"complete={report['complete']}, first issues={report['issues'][:3]}")
        return report
    if op == "inspect":
        from plus_inspect import inspect_scene
        return inspect_scene(req)
    if op in {"diff", "rebuild", "crop"}:
        import plus_scene
        return plus_scene.run(root, req)
    if op in {"expose", "protrude", "compare"}:
        import plus_visual
        return plus_visual.run(root, req)
    if op == "summary":
        scene = bpy.context.scene
        return {"scene": scene.name, "file": bpy.data.filepath, "objects": len(scene.objects),
                "names": sorted(ob.name for ob in scene.objects)[:max(0, min(100, int(req.get("limit", 8))))],
                "camera": scene.camera.name if scene.camera else None, "unit_scale": scene.unit_settings.scale_length}
    if op == "snapshot":
        out = _new_output(root, req["output"], ".blend")
        if "FINISHED" not in bpy.ops.wm.save_as_mainfile(filepath=str(out), copy=True, relative_remap=True):
            raise RuntimeError("Copy failed")
        return _verified(root, out)
    raise ValueError(f"Unknown operation {op}")


def _check_replacements(root, originals):
    for path, old in originals.items():
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError(f"Refusing non-image replacement: {path.name}")
        _verified(root, path)
        current = path.stat()
        if (old.st_ino, old.st_mtime_ns, old.st_size) == (current.st_ino, current.st_mtime_ns, current.st_size):
            raise RuntimeError(f"Declared image was not rewritten: {path.name}")
        image = bpy.data.images.load(str(path), check_existing=False)
        try:
            if min(image.size) < 1 or not image.has_data:
                raise RuntimeError(f"Cannot decode replacement image: {path.name}")
        finally:
            bpy.data.images.remove(image)


def run(root: Path, request: dict, *, job_id=None, worker_marker: str = "") -> dict:
    live = not bpy.app.background
    steps = request.get("steps") if request.get("op") == "batch" else [request]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        raise ValueError("Use 1 to 64 steps per batch")
    source = inside(root, request["blend"], ".blend") if request.get("blend") else None
    _, resources = job_paths(root, request)
    if live and request.get("op") == "import_scene":
        resources.add(inside(root, request["source"], ".blend"))
    fold_dep = request.get("fold_deprecations", True) is not False
    with ExitStack() as stack:
        for res in sorted(resources):
            stack.enter_context(guard(res, wait=not live))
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
        originals = {}
        batch_warnings = []
        for i, step in enumerate(steps, 1):
            if not live:
                print(f"PLUS_STEP {i}/{len(steps)}", flush=True)
            current = {
                "fold_deprecations": fold_dep,
                **step,
                "threads": request.get("threads"),
                "gpu": request.get("gpu", False),
                "_worker_marker": worker_marker,
            }
            start = time.perf_counter()
            try:
                targets = image_targets(root, step, request.get("overwrite", False))
                replacing = {}
                for path in targets:
                    if path.exists():
                        if path in originals:
                            raise ValueError(f"Duplicate replacement in one batch: {path}")
                        replacing[path] = protect_image(path, job_id)
                        originals[path] = replacing[path]
                current["_replacing"] = tuple(replacing)
                device_warnings = []
                with ExitStack() as step_stack:
                    if not live and not current["gpu"] and step["op"] != "snapshot":
                        step_stack.enter_context(_reset_cycles_cpu(step["op"], device_warnings))
                    result = _one(root, current, live)
                if device_warnings:
                    result.setdefault("warnings", []).extend(device_warnings)
                if replacing:
                    if step["op"] in {"expose", "protrude"}:
                        written = {inside(root, v["image"]) for v in result.get("views", []) if v.get("image")}
                        checked = {p: old for p, old in replacing.items() if p in written}
                    else:
                        checked = replacing
                    if checked:
                        _check_replacements(root, checked)
                        result["replaced"] = sorted(p.relative_to(root).as_posix() for p in checked)
                if result.get("warnings"):
                    batch_warnings.extend(result["warnings"])
            except (Exception, SystemExit) as exc:
                msg, detail = format_exception(
                    exc, root, step=i, op=step["op"], fold_deprecations=fold_dep
                )
                raise StepFailure(msg, detail) from exc
            results.append({"op": step["op"], "ms": round(1000*(time.perf_counter()-start)), "result": result})
        if request["op"] == "batch":
            answer = {"steps": results}
            if batch_warnings:
                answer["warnings"] = batch_warnings
        else:
            answer = results[0]["result"]
        if request.get("save_as"):
            answer["saved"] = _one(root, {"op": "snapshot", "output": request["save_as"]}, False)
        return answer
