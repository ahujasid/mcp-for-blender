"""Small OS-backed guards shared by the MCP process and Blender workers."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import time
import traceback

PLUS_VERSION = "2.7.0+plus.2"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_INTERNAL_FILES = {"plus_ops.py", "plus_worker.py", "runpy.py"}
_DEP_HEADER = re.compile(r"^(.*?:\d+:\s*DeprecationWarning:\s*(.+)|.*?\bDeprecationWarning:\s*(.+))$")


def disk_version(directory: Path | None = None) -> str:
    """Deterministic fingerprint of all plus_*.py modules currently on disk."""
    folder = Path(directory or Path(__file__).resolve().parent)
    digest = hashlib.sha256()
    digest.update(PLUS_VERSION.encode("utf-8"))
    for attempt in range(2):
        try:
            files = sorted(folder.glob("plus_*.py"), key=lambda p: p.name)
            for path in files:
                digest.update(path.name.encode("utf-8"))
                digest.update(b"\0")
                digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
                digest.update(b"\0")
            break
        except OSError:
            if attempt == 0:
                time.sleep(0.02)
    return f"{PLUS_VERSION} ({digest.hexdigest()[:8]})"


RUNNING_VERSION = disk_version()


def version_info(running: str | None = None, directory: Path | None = None) -> dict:
    current = running or RUNNING_VERSION
    on_disk = disk_version(directory)
    matched = current == on_disk
    info = {
        "running_version": current,
        "disk_version": on_disk,
        "version_match": matched,
    }
    if not matched:
        info["reconnect_required"] = True
        info["version_warning"] = (
            f"執行中版本 ({current}) 與磁碟上版本 ({on_disk}) 不同，請重新連線 blender MCP 以載入最新程式與說明。"
        )
    return info


def inside(root, name, suffix=None):
    if not isinstance(name, str) or not name.strip() or Path(name).is_absolute():
        raise ValueError("Expected a non-empty project-relative path")
    path = (root / name).resolve()
    if not path.is_relative_to(root) or (suffix and path.suffix.lower() != suffix):
        raise ValueError(f"Invalid project path: {name}")
    return path


def _validate_direct_image(root, name):
    path = inside(root, name)
    if Path(name).suffix.lower() not in IMAGE_SUFFIXES:
        return None
    if path != (root / name).absolute() or path.is_symlink():
        raise ValueError(f"Use a direct image path: {name}")
    return path


# Direction vectors ARE camera offset directions from target center (camera looks along -offset).
_PRESET_VIEWS: list[tuple[str, tuple[float, float, float]]] = [
    ("front", (0.0, -1.0, 0.0)),
    ("back", (0.0, 1.0, 0.0)),
    ("left", (-1.0, 0.0, 0.0)),
    ("right", (1.0, 0.0, 0.0)),
    ("top", (0.0, 0.0, 1.0)),
    ("front_left", (-1.0, -1.0, 0.30)),
    ("front_right", (1.0, -1.0, 0.30)),
    ("back_left", (-1.0, 1.0, 0.30)),
    ("back_right", (1.0, 1.0, 0.30)),
    ("low_front_left", (-1.0, -1.0, -0.07)),
    ("low_front_right", (1.0, -1.0, -0.07)),
    ("low_back_left", (-1.0, 1.0, -0.07)),
    ("low_back_right", (1.0, 1.0, -0.07)),
    ("bottom", (0.0, 0.0, -1.0)),
]
_SAFE_VIEW = re.compile(r"[^A-Za-z0-9_\u4e00-\u9fff-]+")


def expose_filenames(step):
    """One filename convention for the queue's backups and Blender's view outputs."""
    prefix = step.get("prefix", "render_" if step.get("op") == "render" else "expose_")
    if not isinstance(prefix, str) or any(c in prefix for c in ("/", chr(92), "..", ":")):
        raise ValueError("prefix must be a plain filename prefix")
    views = step.get("views")
    if views is None:
        views = [name for name, _ in _PRESET_VIEWS if step.get("include_bottom", True) or name != "bottom"]
    if not isinstance(views, list) or not 1 <= len(views) <= 32:
        raise ValueError("views must contain 1..32 entries")
    names = []
    for view in views:
        name = view.removeprefix("camera:") if isinstance(view, str) else (
            view.get("name") if isinstance(view, dict) else None
        )
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Invalid expose view name")
        safe = _SAFE_VIEW.sub("_", name.strip()).strip("_") or "view"
        names.append(f"{prefix}{safe}.png")
    if len({os.path.normcase(n) for n in names}) != len(names):
        raise ValueError("Duplicate expose output filenames")
    return names


def render_paths(root, step):
    if "views" not in step and "output_dir" not in step:
        return None
    if step.get("output") or step.get("camera"):
        raise ValueError("Use output_dir and views instead of output or camera")
    folder_name = step.get("output_dir")
    if not folder_name:
        raise ValueError("Render views require output_dir")
    folder = inside(root, folder_name)
    if folder.suffix.lower() == ".blend" or folder != (root / folder_name).absolute():
        raise ValueError("Use a direct output directory, never a .blend path")
    paths = [folder / name for name in expose_filenames(step)]
    for path in paths:
        if any(c in path.name for c in '<>"|?*') or not path.name.isprintable():
            raise ValueError("Invalid render filename")
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Use a direct image path: {path.name}")
    return paths


def image_targets(root, step, default=False):
    """Only declared stills can opt in. Keep .blend and other file types create-only."""
    enabled = step.get("overwrite", default)
    if type(enabled) is not bool:
        raise ValueError("overwrite must be true or false")
    if not enabled:
        return set()
    op = step["op"]
    if op in {"render", "compare"}:
        if op == "render" and (paths := render_paths(root, step)):
            return set(paths)
        names = [step["output"]]
    elif op == "image_diff":
        names = [step.get("output")]
        if "crop_output" in step:
            names.append(step["crop_output"])
    elif op == "script":
        names = step.get("outputs")
        if not isinstance(names, list) or not names:
            raise ValueError("overwrite requires explicit script outputs")
    elif op in {"expose", "protrude"}:
        folder_name = step.get("output_dir") or step.get("output")
        if not folder_name:
            return set()
        folder = inside(root, folder_name)
        if Path(folder_name).suffix.lower() == ".blend":
            raise ValueError("Never overwrite .blend files")
        if folder != (root / folder_name).absolute() or folder.is_symlink():
            raise ValueError(f"Use a direct output directory: {folder_name}")
        allowed = {folder / name for name in expose_filenames(step)}
        if step.get("outputs") is not None:
            names = step["outputs"]
            if not isinstance(names, list) or not names:
                raise ValueError("overwrite requires explicit outputs")
            allowed.intersection_update(_validate_direct_image(root, n) for n in names)
        return {p for p in allowed if p.is_file() and not p.is_symlink()}
    else:
        if step.get("overwrite"):
            raise ValueError("overwrite only applies to script, render, compare, image_diff or expose")
        return set()
    targets = set()
    for name in names:
        path = _validate_direct_image(root, name)
        if path is not None:
            targets.add(path)
    if not targets:
        raise ValueError("overwrite requires at least one PNG, JPEG or WebP output")
    return targets


def backup_file(path, job_id):
    return path.with_name(f".{path.name}.{job_id}.bak")


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


def protect_image(path, job_id):
    """Called under the output lock. The queue owns recovery if Blender is killed."""
    if not path.is_file() or path.is_symlink() or not job_id:
        raise ValueError(f"Cannot replace {path}")
    backup = backup_file(path, job_id)
    partial = backup.with_suffix(".partial")
    with partial.open("xb") as dest, path.open("rb") as src:
        shutil.copyfileobj(src, dest)
    shutil.copystat(path, partial)
    stamp = path.stat()
    if _hash(partial) != _hash(path):
        raise RuntimeError(f"Output changed during backup: {path}")
    partial.replace(backup)
    return stamp


def finish_images(paths, job_id, success):
    errors = []
    for path in paths:
        backup = backup_file(path, job_id)
        try:
            backup.with_suffix(".partial").unlink(missing_ok=True)
            if backup.exists():
                if success or (path.is_file() and _hash(path) == _hash(backup)):
                    backup.unlink()
                else:
                    backup.replace(path)
        except OSError as exc:
            errors.append(f"{backup}: {exc}")
    if errors:
        raise OSError("Image recovery needs attention: " + "; ".join(errors))


def job_paths(root, request):
    """Read/write claims for admission. An opaque script may change the whole project."""
    steps = request.get("steps") if request.get("op") == "batch" else [request]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 64:
        raise ValueError("Use 1 to 64 steps per batch")
    if type(request.get("overwrite", False)) is not bool:
        raise ValueError("overwrite must be true or false")
    if request.get("op") == "batch" and "read_only" in request:
        raise ValueError("Set read_only on individual script steps")
    reads, writes = set(), set()
    if request.get("blend"):
        reads.add(inside(root, request["blend"], ".blend"))
    if request.get("save_as"):
        writes.add(inside(root, request["save_as"], ".blend"))
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("op"), str):
            raise ValueError("Every step requires an op")
        op = step["op"]
        if "read_only" in step and (op != "script" or type(step["read_only"]) is not bool):
            raise ValueError("read_only must be a boolean on a script step")
        image_targets(root, step, request.get("overwrite", False))
        if op == "script":
            outputs = step.get("outputs", [])
            if not isinstance(outputs, list):
                raise ValueError("script outputs must be a list of project paths")
            inputs = step.get("inputs", [])
            if not isinstance(inputs, list):
                raise ValueError("script inputs must be a list of project paths")
            reads.update(inside(root, name) for name in inputs)
            if step.get("script"):
                reads.add(inside(root, step["script"], ".py"))
            if step.get("read_only"):
                if outputs or any(step.get(k) for k in ("output", "output_dir", "save_as", "overwrite")):
                    raise ValueError("read_only scripts cannot declare writes")
                if not inputs:
                    reads.add(root)
            elif outputs:
                writes.update(inside(root, name) for name in outputs)
            else:
                writes.add(root)
        elif op == "render":
            writes.update(render_paths(root, step) or [])
        elif op == "rebuild":
            writes.add(root / ".blender-mcp" / "scene" / "parts")
        elif op == "diff":
            key = step.get("snapshot", "default")
            if not isinstance(key, str):
                raise ValueError("snapshot must be a name")
            writes.add(root / ".blender-mcp" / "scene" / hashlib.sha256(key.encode()).hexdigest())
        elif op == "image_diff":
            sources = {inside(root, step.get(k)) for k in ("before", "after")}
            outputs = [inside(root, step.get("output"), ".png")]
            if "crop_output" in step:
                outputs.append(inside(root, step["crop_output"], ".png"))
            if len(set(outputs)) != len(outputs) or sources.intersection(outputs):
                raise ValueError("Use distinct image_diff outputs separate from the inputs")
            reads.update(sources)
            writes.update(outputs)
        elif op == "crop":
            reads.update(inside(root, step[k]) for k in ("before", "after"))
        elif op == "compare":
            left = step.get("left") or step.get("before")
            right = step.get("right") or step.get("after")
            if not left or not right or not step.get("output"):
                raise ValueError("compare requires left/right (or before/after) and output")
            out_path = inside(root, step["output"])
            if out_path.suffix.lower() not in IMAGE_SUFFIXES:
                raise ValueError("compare output must be PNG, JPEG or WebP")
            reads.update((inside(root, left), inside(root, right)))
            writes.add(out_path)
        elif op in {"expose", "protrude"}:
            if step.get("baseline") is not None:
                reads.add(inside(root, step["baseline"], ".blend"))
            folder_name = step.get("output_dir") or step.get("output")
            if folder_name:
                if Path(folder_name).suffix.lower() == ".blend":
                    raise ValueError("expose output_dir cannot be a .blend path")
                writes.add(inside(root, folder_name))
            else:
                writes.add(root / ".blender-mcp" / "scene" / "expose")
        elif op == "import_scene":
            reads.add(inside(root, step["source"], ".blend"))
        if step.get("output") and op not in {"expose", "protrude"}:
            writes.add(inside(root, step["output"]))
    return reads, writes


@contextmanager
def guard(resource, *, wait=False):
    directory = Path(os.environ.get("BLENDER_MCP_STATE_DIR") or Path.home()/".cache"/"blender-mcp") / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.path.normcase(str(resource)).encode()).hexdigest()
    with (directory / (key + ".lock")).open("a+b") as handle:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError) as exc:
                if not wait:
                    raise RuntimeError("Scene busy in another operation. Retry after it finishes.") from exc
                # Only background workers wait. Their manager enforces cancel/timeout.
                time.sleep(.15)
        yield  # Closing the file releases the lock even after a worker exits.


class DeprecationFolder:
    """Stateful line filter that keeps the first occurrence of each DeprecationWarning."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.counts: dict[str, int] = {}
        self._skip_echo = False

    def feed_line(self, raw_line: str) -> str | None:
        if not self.enabled:
            return raw_line
        stripped = raw_line.rstrip("\r\n")
        if self._skip_echo:
            self._skip_echo = False
            if stripped.startswith("  ") and not _DEP_HEADER.match(stripped):
                return None
        match = _DEP_HEADER.match(stripped)
        if not match:
            return raw_line
        msg = (match.group(2) or match.group(3) or stripped).strip()
        seen = self.counts.get(msg, 0) + 1
        self.counts[msg] = seen
        has_lineno = bool(match.group(2))
        if seen == 1:
            return raw_line
        if has_lineno:
            self._skip_echo = True
        return None

    def summary_lines(self) -> list[str]:
        if not self.enabled:
            return []
        return [
            f"[DeprecationWarning folded x{count}: {msg}]"
            for msg, count in self.counts.items()
            if count > 1
        ]


def fold_warnings(text: str, *, fold_deprecations: bool = True) -> str:
    if not fold_deprecations or "DeprecationWarning" not in str(text):
        return str(text)
    folder = DeprecationFolder(enabled=True)
    kept = []
    for line in str(text).splitlines():
        out = folder.feed_line(line)
        if out is not None:
            kept.append(out)
    kept.extend(folder.summary_lines())
    return "\n".join(kept)


def tail_lines(text: str, *, limit_lines: int = 12, limit_chars: int = 1200,
               fold_deprecations: bool = True) -> list[str]:
    """Chronological tail lines with consecutive duplicates and repeated deprecations folded."""
    cleaned = fold_warnings(str(text), fold_deprecations=fold_deprecations)
    collapsed: list[tuple[str, int]] = []
    for raw in cleaned.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if len(line) > 300:
            line = line[:297] + "..."
        if collapsed and collapsed[-1][0] == line:
            collapsed[-1] = (line, collapsed[-1][1] + 1)
        else:
            collapsed.append((line, 1))
    formatted = [f"{s} (x{n})" if n > 1 else s for s, n in collapsed[-limit_lines:]]
    while len(formatted) > 1 and sum(len(s) + 1 for s in formatted) > limit_chars:
        formatted.pop(0)
    return formatted


def brief(text, limit=1500, *, fold_deprecations=True):
    """Collapse repeated log lines without dropping the final diagnostic."""
    cleaned = fold_warnings(str(text), fold_deprecations=fold_deprecations)
    lines = {}
    for line in cleaned.splitlines():
        if line.strip():
            lines[line] = lines.get(line, 0) + 1
    report = "\n".join(f"{s} (x{n})" if n > 1 else s for s, n in lines.items())
    return report if len(report) <= limit else report[:limit//2] + "\n...\n" + report[-limit//2:]


def _rel_display(filename: str, root: Path | None) -> str:
    try:
        resolved = Path(filename).resolve()
        if root is not None and resolved.is_relative_to(root.resolve()):
            return resolved.relative_to(root.resolve()).as_posix()
    except OSError:
        pass
    return filename


class StepFailure(RuntimeError):
    """Carries structured failure diagnostics alongside the human-readable error message."""

    def __init__(self, message: str, detail: dict):
        super().__init__(message)
        self.detail = detail


def format_exception(exc: BaseException, root: Path | None = None, *,
                     step: int | None = None, op: str | None = None,
                     fold_deprecations: bool = True) -> tuple[str, dict]:
    """Build both a readable traceback+output report and structured error metadata."""
    if isinstance(exc, StepFailure):
        return str(exc), exc.detail

    chain: list[BaseException] = []
    cur: BaseException | None = exc
    seen_ids = set()
    while cur is not None and id(cur) not in seen_ids:
        seen_ids.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ if cur.__cause__ is not None else (
            cur.__context__ if not cur.__suppress_context__ else None
        )

    captured = ""
    for item in chain:
        out = getattr(item, "_plus_output", None)
        if out:
            captured = out
            break

    def frames_for(item):
        frames = traceback.extract_tb(item.__traceback__)
        user = [f for f in frames if Path(f.filename).name not in _INTERNAL_FILES
                and not f.filename.startswith("<frozen ")]
        return user or frames

    selected = frames_for(exc)[-6:]

    tb_lines = []
    best_file, best_line, best_func = None, None, None
    for frame in selected:
        disp = _rel_display(frame.filename, root)
        best_file, best_line, best_func = disp, frame.lineno, frame.name
        entry = f'  File "{disp}", line {frame.lineno}, in {frame.name}'
        if frame.line:
            entry += f"\n    {frame.line.strip()}"
        tb_lines.append(entry)

    exc_type = type(exc).__name__
    exc_msg = str(exc)
    prefix = f"Step {step} {op}: " if step is not None and op else ""
    loc_suffix = f" ({best_file}:{best_line} in {best_func})" if best_file and best_line else ""
    header = f"{prefix}{exc_type}: {exc_msg}{loc_suffix}"

    parts = [header]
    if tb_lines:
        parts.append("Traceback (most recent call last):\n" + "\n".join(tb_lines) + f"\n{exc_type}: {exc_msg}")
    last_out = tail_lines(captured, limit_lines=15, limit_chars=1500,
                          fold_deprecations=fold_deprecations) if captured else []
    if last_out:
        parts.append("Last output before failure:\n" + "\n".join(last_out))

    text = "\n".join(parts)
    if len(text) > 6000:
        text = text[:1800] + "\n...\n" + text[-4000:]

    detail = {
        "type": exc_type,
        "message": exc_msg,
    }
    if len(chain) > 1:
        cause = chain[1]
        reason = {"type": type(cause).__name__, "message": str(cause)}
        frames = frames_for(cause)
        if frames:
            frame = frames[-1]
            reason.update(file=_rel_display(frame.filename, root), line=frame.lineno, function=frame.name)
        detail["cause"] = reason
    if step is not None:
        detail["step"] = step
    if op:
        detail["op"] = op
    if best_file is not None:
        detail["file"] = best_file
        detail["line"] = best_line
        detail["function"] = best_func
    if tb_lines:
        detail["traceback"] = tb_lines
    if last_out:
        detail["last_output"] = last_out
    return text, detail
