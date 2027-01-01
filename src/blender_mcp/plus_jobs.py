"""Project-local durable Blender queue. Only the owning daemon controls child processes."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager

if __package__:
    from .plus_shared import (
        DeprecationFolder,
        disk_version,
        finish_images,
        image_targets,
        inside,
        job_paths,
        tail_lines,
        version_info,
    )
else:
    from plus_shared import (
        DeprecationFolder,
        disk_version,
        finish_images,
        image_targets,
        inside,
        job_paths,
        tail_lines,
        version_info,
    )

_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_KEYS = ("workers", "threads", "memory_mb", "gpu", "vram_mb")
_ACTIVE_STATES = ("queued", "running", "cancelling")
_FAILED_DEP_STATES = ("failed", "cancelled", "timed_out")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PROGRESS_RE = re.compile(r"^PLUS_PROGRESS(?:\s+(\d+)\s*/\s*(\d+))?(?:\s+(.*\S))?\s*$")


def _ram():
    if os.name == "nt":
        info = (ctypes.c_ulonglong * 8)(64)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(info):
            return info[1] >> 20, info[2] >> 20
    elif Path("/proc/meminfo").exists():
        fields = {s.split(":")[0]: int(s.split()[1]) // 1024
                  for s in Path("/proc/meminfo").read_text().splitlines()}
        return fields["MemTotal"], fields.get("MemAvailable")
    return 8192, None


_gpu_cache = (0.0, None)


def _graphics_env():
    """Some Windows stdio clients omit the program directory NVML needs."""
    env = os.environ.copy()
    if os.name == "nt" and "ProgramW6432" not in os.environ:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion",
                                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                directory = winreg.QueryValueEx(key, "ProgramFilesDir")[0]
                env["ProgramW6432"] = directory
                if "ProgramFiles" not in os.environ:
                    env["ProgramFiles"] = directory
        except OSError:
            pass
    return env


def _gpu_sample():
    """Optional, absolute nvidia-smi path; never resolve tools from a project."""
    global _gpu_cache
    binary = os.getenv("BLENDER_MCP_NVIDIA_SMI")
    if not binary or not Path(binary).is_absolute():
        return None
    if time.monotonic() - _gpu_cache[0] < 2:
        return _gpu_cache[1]
    try:
        text = subprocess.check_output(
            [binary, "--query-gpu=memory.free,utilization.gpu", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL, timeout=2, text=True, env=_graphics_env(), creationflags=_HIDDEN)
        free, busy = map(int, text.splitlines()[0].split(","))
        value = {"free_mb": free, "utilization_percent": busy}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        value = None
    _gpu_cache = time.monotonic(), value
    return value


def _limits():
    def setting(name, default):
        return int(os.getenv("BLENDER_MCP_" + name, default))
    limits = dict(workers=setting("MAX_WORKERS", 1),
                  threads=setting("CPU_THREADS", os.cpu_count() or 1),
                  memory_mb=setting("MEMORY_MB", _ram()[0] * 3 // 4),
                  gpu=setting("GPU_SLOTS", 1), vram_mb=setting("VRAM_MB", 0))
    if min(limits.values()) < 0 or min(limits[k] for k in _KEYS[:3]) == 0:
        raise ValueError("Invalid Blender resource limits")
    return limits


def _validate_client(client) -> str | None:
    if client is None or client == "":
        return None
    if not isinstance(client, str):
        raise ValueError("client must be a string")
    cleaned = client.strip()
    if not cleaned or len(cleaned) > 64 or any(ord(c) < 32 for c in cleaned):
        raise ValueError("client must be 1..64 printable characters")
    return cleaned


def _validate_after(after) -> list[str]:
    if after is None or after == []:
        return []
    if isinstance(after, str):
        after = [after]
    if not isinstance(after, list) or not (1 <= len(after) <= 64):
        raise ValueError("after must be a list of 1..64 job IDs")
    seen = []
    for item in after:
        if not isinstance(item, str) or not _SAFE_ID.fullmatch(item):
            raise ValueError(f"Invalid after job_id: {item!r}")
        if item not in seen:
            seen.append(item)
    return seen


def _normalize(request):
    """Accept legacy nested reservations and expose a single canonical request."""
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    data = dict(request)
    nested = data.pop("resources", {})
    if not isinstance(nested, dict):
        raise ValueError("resources must be an object")
    allowed = {"threads", "gpu", "memory_mb", "vram_mb"}
    unknown = set(nested) - allowed
    if unknown:
        raise ValueError(f"Unknown resource keys: {sorted(unknown)}")
    for source in (data, nested.copy()):
        if "gpu" in source:
            gpu = source["gpu"]
            if type(gpu) not in (int, bool) or gpu not in (0, 1):
                raise ValueError("gpu must be true/false or 1/0")
            source["gpu"] = bool(gpu)
        for key in allowed & source.keys():
            if key != "gpu" and type(source[key]) is not int:
                raise ValueError(f"{key} must be an integer")
            if key in data and data[key] != source[key]:
                raise ValueError(f"Conflicting resource settings for {key}")
            data[key] = source[key]
    if data.get("op") == "batch":
        for step in data.get("steps") or []:
            if isinstance(step, dict) and (allowed | {"resources"}) & step.keys():
                raise ValueError("Set resources on the batch, not individual steps")
    return data


def _reservation(request):
    limits = _limits()
    gpu = request.get("gpu", False)
    timeout = request.get("timeout_seconds", 600)
    if type(gpu) is not bool or type(timeout) not in (float, int) or not (0 < timeout <= 604800):
        raise ValueError("Expected boolean gpu and timeout_seconds in (0, 604800]")
    resources = dict(workers=1, threads=request.get("threads", max(1, limits["threads"] // limits["workers"])),
                     memory_mb=request.get("memory_mb", min(1024, limits["memory_mb"])),
                     gpu=int(gpu), vram_mb=request.get("vram_mb", 0))
    for k, value in resources.items():
        if type(value) is not int or value < int(k in _KEYS[:3]):
            raise ValueError(f"Invalid {k} reservation")
        if value > limits[k] and not (k == "vram_mb" and not limits[k]):
            raise ValueError(f"{k} exceeds limit {limits[k]}")
    if resources["vram_mb"] and not gpu:
        raise ValueError("vram_mb requires gpu=true")
    return resources


def _lock(path, wait=False):
    """OS releases this lock even if the daemon dies."""
    file = path.open("a+b")
    deadline = time.monotonic() + 5
    while True:
        try:
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return file
        except OSError:
            if not wait:
                file.close()
                return None
            if time.monotonic() > deadline:
                file.close()
                raise
            time.sleep(.02)


@contextmanager
def _budget():
    folder = Path(os.getenv("BLENDER_MCP_STATE_DIR") or Path.home() / ".cache" / "blender-mcp")
    folder.mkdir(parents=True, exist_ok=True)
    with _lock(folder / "budget.lock", wait=True):
        used = dict.fromkeys(_KEYS, 0)
        for path in folder.glob("worker-*.lease"):
            if not re.fullmatch(r"worker-[0-9a-f]{32}\.lease", path.name) or path.is_symlink():
                continue
            stale = _lock(path)
            if stale:
                stale.close()
                path.unlink()
                continue
            # Byte 0 is exclusively locked on Windows.
            with path.open("rb") as f:
                f.seek(1)
                lease = json.loads(f.read())
            for k in used:
                used[k] += lease[k]
        yield folder, dict(limits=_limits(), used=used, available_memory_mb=_ram()[1])


def _reserve(resources):
    if resources["vram_mb"]:
        sample = _gpu_sample()
        if sample and sample["free_mb"] < resources["vram_mb"]:
            return None
    with _budget() as (folder, stats):
        for k, limit in stats["limits"].items():
            if k == "vram_mb" and not limit:
                continue
            if resources[k] > limit:
                raise ValueError(f"{k} exceeds daemon limit {limit}")
            if stats["used"][k] + resources[k] > limit:
                return None
        free = stats["available_memory_mb"]
        if free is not None and free < resources["memory_mb"]:
            return None
        path = folder / ("worker-" + uuid.uuid4().hex + ".lease")
        path.write_bytes(b" " + json.dumps(resources).encode())
        return _lock(path)


def _log_rel(job_id: str) -> str | None:
    if not isinstance(job_id, str) or not _SAFE_ID.fullmatch(job_id):
        return None
    return f".blender-mcp/logs/{job_id}.log"


def _log_file(root: Path, job_id: str, *, create_dir: bool = False) -> Path | None:
    rel = _log_rel(job_id)
    if not rel:
        return None
    path = inside(root, rel)
    if create_dir:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _append_log(root: Path, job_id: str, text: str) -> None:
    path = _log_file(root, job_id, create_dir=True)
    if path is None or path.is_symlink():
        return
    try:
        with path.open("a", encoding="utf-8", errors="replace") as handle:
            handle.write(text)
            if text and not text.endswith("\n"):
                handle.write("\n")
    except OSError:
        pass


def _read_recent_output(root: Path, job_id: str) -> list[str]:
    path = _log_file(root, job_id)
    if path is None or not path.is_file() or path.is_symlink():
        return []
    try:
        size = path.stat().st_size
        if size == 0:
            return []
        with path.open("rb") as handle:
            if size > 12288:
                handle.seek(size - 12288)
                raw = handle.read().decode("utf-8", "replace")
                raw = raw.split("\n", 1)[-1]
            else:
                raw = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    user_lines = []
    for line in raw.splitlines():
        if line.startswith("--- ERROR ---"):
            break
        if line.startswith("[job ") and line.endswith("]"):
            continue
        user_lines.append(line)
    return tail_lines("\n".join(user_lines), limit_lines=8, limit_chars=900, fold_deprecations=True)


@contextmanager
def _queue(root):
    folder = root / ".blender-mcp" / "jobs"
    if (not folder.resolve().is_relative_to(root.resolve())
            or any((folder / f).is_symlink() for f in ("queue.sqlite3", "manager.lock"))):
        raise ValueError("Queue escapes project")
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "queue.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, status TEXT, created REAL, started REAL, finished REAL,
                request TEXT, resources TEXT, result TEXT, error TEXT, worker_pid INTEGER)""")
            existing_cols = {r[1] for r in db.execute("PRAGMA table_info('jobs')").fetchall()}
            for col in ("progress", "after_jobs", "client", "error_detail"):
                if col not in existing_cols:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
            db.execute("CREATE TABLE IF NOT EXISTS manager (id INTEGER PRIMARY KEY, launching REAL, stop INTEGER)")
            db.execute("INSERT OR IGNORE INTO manager VALUES (1,0,0)")
            yield db, folder / "manager.lock"
    finally:
        db.close()


def _compact_result(result):
    """Trim only known job/step metadata, never arbitrary diagnostic objects."""
    short = {k: v for k, v in result.items() if k not in ("log", "warnings", "steps")}
    if result.get("warnings"):
        short["warning_count"] = len(result["warnings"])
    if "exposed" in result and "baseline" not in result:
        short["includes_normal_openings"] = True
    if "steps" in result:
        short["steps"] = [
            {"op": step["op"], "result": _compact_result(step["result"])}
            for step in result["steps"]
        ]
    return short


def _public(row, summary=False, root: Path | None = None, *, compact=False):
    if row is None:
        raise ValueError("Unknown job_id")
    if compact and (summary or row["status"] in _ACTIVE_STATES or row["status"] == "succeeded"):
        data = dict(job_id=row["job_id"], status=row["status"])
        if summary and row["client"]:
            data["client"] = row["client"]
        if row["status"] in _ACTIVE_STATES and row["progress"]:
            data["progress"] = json.loads(row["progress"])
        if not summary and row["status"] == "succeeded" and row["result"]:
            data["result"] = _compact_result(json.loads(row["result"]))
        return data

    data = {}
    for k, v in dict(row).items():
        if v is None or k == "request":
            continue
        if summary and k in ("result", "error_detail"):
            continue
        if k == "after_jobs":
            parsed = json.loads(v)
            if parsed:
                data["after"] = parsed
        elif k in ("result", "resources", "progress", "error_detail"):
            data[k] = json.loads(v)
        else:
            data[k] = v
    job_id = data.get("job_id", "")
    rel_log = _log_rel(job_id)
    if root is not None and rel_log:
        log_path = inside(root, rel_log)
        if log_path.is_file():
            data["log_path"] = rel_log
            if not summary:
                recent = _read_recent_output(root, job_id)
                if recent:
                    data["recent_output"] = recent
    return data


def _dep_cancel_reason(dep_id: str, dep_status: str, dep_error: str | None) -> str:
    base = f"Cancelled because dependency {dep_id} {dep_status}"
    if dep_error:
        first_line = str(dep_error).splitlines()[0].strip()
        if first_line:
            return f"{base}: {first_line[:240]}"
    return base


def _cascade_dependencies(db, root: Path | None = None) -> set[str]:
    """Cancel queued jobs whose dependencies failed/cancelled, and return waiting job_ids."""
    not_ready: set[str] = set()
    changed = True
    while changed:
        changed = False
        queued_rows = db.execute(
            "SELECT job_id, after_jobs FROM jobs WHERE status='queued' ORDER BY rowid"
        ).fetchall()
        for row in queued_rows:
            raw_after = row["after_jobs"]
            if not raw_after:
                continue
            deps = json.loads(raw_after)
            if not deps:
                continue
            failed_reason = None
            waiting_dep = False
            for dep_id in deps:
                dep = db.execute(
                    "SELECT status, error FROM jobs WHERE job_id=?", (dep_id,)
                ).fetchone()
                if dep is None:
                    failed_reason = f"Cancelled because dependency {dep_id} does not exist"
                    break
                if dep["status"] in _FAILED_DEP_STATES:
                    failed_reason = _dep_cancel_reason(dep_id, dep["status"], dep["error"])
                    break
                if dep["status"] != "succeeded":
                    waiting_dep = True
            if failed_reason:
                now = time.time()
                db.execute(
                    "UPDATE jobs SET status='cancelled', finished=?, error=? WHERE job_id=?",
                    (now, failed_reason, row["job_id"]),
                )
                if root is not None:
                    _append_log(root, row["job_id"], f"[job cancelled] {failed_reason}")
                not_ready.discard(row["job_id"])
                changed = True
            elif waiting_dep:
                not_ready.add(row["job_id"])
    return not_ready


def _recover(db, root: Path | None = None):
    orphaned = db.execute(
        "SELECT job_id FROM jobs WHERE status IN ('running','cancelling')"
    ).fetchall()
    if orphaned:
        now = time.time()
        db.execute(
            """UPDATE jobs SET status='failed', finished=?, error='Manager interrupted'
               WHERE status IN ('running','cancelling')""",
            (now,),
        )
        if root is not None:
            for row in orphaned:
                _append_log(root, row["job_id"], "\n--- ERROR ---\nManager interrupted\n")
    _cascade_dependencies(db, root)


def _wake(db, path, root):
    idle = _lock(path)
    if idle:
        idle.close()
        _recover(db, root)
        if db.execute("SELECT 1 FROM jobs WHERE status='queued' LIMIT 1").fetchone():
            # Concurrent submit/status calls can arrive before the new process takes its lock.
            launching = db.execute("SELECT launching FROM manager WHERE id=1").fetchone()[0]
            if 0 < time.time() - launching < 3:
                return
            db.execute("UPDATE manager SET launching=?, stop=0 WHERE id=1", (time.time(),))
            manager = subprocess.Popen(
                [os.getenv("BLENDER_MCP_PYTHON") or sys.executable,
                 "-B", str(Path(__file__).resolve()), str(root)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, creationflags=_HIDDEN)
            threading.Thread(target=manager.wait, daemon=True).start()


def submit(root: Path, request: dict, *, client: str | None = None,
           after: list[str] | str | None = None) -> dict:
    raw = dict(request) if isinstance(request, dict) else request
    if not isinstance(raw, dict):
        raise ValueError("request must be an object")
    req_client = raw.pop("client", None)
    if (raw.get("op") in ("crop", "compare", "image_diff")
            and "before" in raw and isinstance(raw.get("after"), str)):
        req_after = raw.pop("after_jobs", None)
    else:
        req_after = raw.pop("after", None)
    if client is not None and req_client is not None and client != req_client:
        raise ValueError("Conflicting client values in tool arguments and request")
    if after is not None and req_after is not None and after != req_after:
        raise ValueError("Conflicting after values in tool arguments and request")
    effective_client = _validate_client(
        client if client is not None else (req_client if req_client is not None else os.getenv("BLENDER_MCP_CLIENT"))
    )
    deps = _validate_after(after if after is not None else req_after)

    normalized = _normalize(raw)
    resources = _reservation(normalized)
    job_paths(root, normalized)
    idle = float(os.getenv("BLENDER_MCP_IDLE_SECONDS", 15))
    if not 0 <= idle <= 86400:
        raise ValueError("BLENDER_MCP_IDLE_SECONDS must be between 0 and 86400")
    job_id = uuid.uuid4().hex
    data = json.dumps(normalized, allow_nan=False)
    if len(data) > 4_000_000:
        raise ValueError("Request exceeds 4 MB")

    now = time.time()
    after_json = json.dumps(deps) if deps else None
    with _queue(root) as (db, path):
        _recover_if_idle(db, path, root)
        failed_reason = None
        for dep_id in deps:
            dep = db.execute("SELECT status, error FROM jobs WHERE job_id=?", (dep_id,)).fetchone()
            if dep is None:
                raise ValueError(f"Unknown after job_id: {dep_id}")
            if dep["status"] in _FAILED_DEP_STATES and failed_reason is None:
                failed_reason = _dep_cancel_reason(dep_id, dep["status"], dep["error"])

        log_path = _log_file(root, job_id, create_dir=True)
        if log_path is not None and not log_path.exists():
            log_path.write_text("", encoding="utf-8")

        if failed_reason:
            db.execute(
                """INSERT INTO jobs(job_id,status,created,finished,request,resources,error,after_jobs,client)
                   VALUES (?,'cancelled',?,?,?,?,?,?,?)""",
                (job_id, now, now, data, json.dumps(resources), failed_reason, after_json, effective_client),
            )
            _append_log(root, job_id, f"[job cancelled] {failed_reason}")
            out = dict(job_id=job_id, status="cancelled", error=failed_reason,
                       resources=resources, log_path=_log_rel(job_id))
        else:
            db.execute(
                """INSERT INTO jobs(job_id,status,created,request,resources,after_jobs,client)
                   VALUES (?,'queued',?,?,?,?,?)""",
                (job_id, now, data, json.dumps(resources), after_json, effective_client),
            )
            _wake(db, path, root)
            out = dict(job_id=job_id, status="queued", resources=resources, log_path=_log_rel(job_id))
        if deps:
            out["after"] = deps
        if effective_client:
            out["client"] = effective_client
        return out


def _recover_if_idle(db, lock_path: Path, root: Path) -> bool:
    idle = _lock(lock_path)
    if idle:
        idle.close()
        _recover(db, root)
        return True
    return False


def manage(root: Path, action: str, job_id: str = "", *,
           job_ids: list[str] | None = None, mode: str = "all",
           active_only: bool = True, limit: int = 10,
           client: str | None = None, compact: bool = False) -> dict:
    if action == "resources":
        sample = _gpu_sample()
        with _budget() as (_, stats):
            return dict(stats, gpu_sample=sample, **version_info())
    if action not in ("list", "cancel", "status", "stop"):
        raise ValueError("Unknown job action")

    filter_client = _validate_client(client)
    with _queue(root) as (db, path):
        if action == "cancel":
            now = time.time()
            db.execute(
                """UPDATE jobs SET status=CASE status WHEN 'running' THEN 'cancelling'
                   ELSE 'cancelled' END, finished=CASE WHEN status='queued' THEN ? END
                   WHERE status IN ('queued','running') AND job_id=?""",
                (now, job_id),
            )
            _cascade_dependencies(db, root)
            _wake(db, path, root)
            return _public(db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone(), False, root)

        if action == "stop":
            now = time.time()
            if filter_client is not None:
                rows = db.execute(
                    "SELECT job_id, status FROM jobs WHERE status IN ('queued','running','cancelling') AND client=?",
                    (filter_client,),
                ).fetchall()
                any_running = any(r["status"] in ("running", "cancelling") for r in rows)
                db.execute(
                    """UPDATE jobs SET status=CASE status WHEN 'running' THEN 'cancelling'
                       WHEN 'cancelling' THEN 'cancelling' ELSE 'cancelled' END,
                       finished=CASE WHEN status='queued' THEN ? END,
                       error=CASE WHEN status='queued' AND error IS NULL THEN ? ELSE error END
                       WHERE status IN ('queued','running') AND client=?""",
                    (now, f"Stopped by client {filter_client}", filter_client),
                )
                for r in rows:
                    if r["status"] == "queued":
                        _append_log(root, r["job_id"], f"[job cancelled] Stopped by client {filter_client}")
                _cascade_dependencies(db, root)
                idle = _recover_if_idle(db, path, root)
                if not idle:
                    _wake(db, path, root)
                return dict(
                    status="stopped" if (idle or not any_running) else "stopping",
                    client=filter_client,
                    cancelled_job_ids=[r["job_id"] for r in rows],
                )

            db.execute(
                """UPDATE jobs SET status=CASE status WHEN 'running' THEN 'cancelling'
                   ELSE 'cancelled' END, finished=CASE WHEN status='queued' THEN ? END
                   WHERE status IN ('queued','running')""",
                (now,),
            )
            _cascade_dependencies(db, root)
            db.execute("UPDATE manager SET stop=1, launching=0 WHERE id=1")
            idle = _recover_if_idle(db, path, root)
            return dict(status="stopped" if idle else "stopping")

        _cascade_dependencies(db, root)
        _wake(db, path, root)

        if action == "list":
            if type(active_only) is not bool:
                raise ValueError("active_only must be true or false")
            if type(limit) is not int or not (1 <= limit <= 100):
                raise ValueError("limit must be an integer in 1..100")
            clauses = []
            params: list = []
            if active_only:
                clauses.append("status IN ('queued','running','cancelling')")
            if filter_client is not None:
                clauses.append("client = ?")
                params.append(filter_client)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            fields = "job_id,status,client,progress" if compact else "*"
            rows = db.execute(
                f"SELECT {fields} FROM jobs {where} ORDER BY rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return dict(jobs=[_public(r, True, root, compact=compact) for r in rows])

        # action == "status"
        def status(jid):
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
            return _public(row, False, root, compact=compact)

        if job_ids is not None:
            if (not isinstance(job_ids, list) or not (1 <= len(job_ids) <= 100)
                    or not all(isinstance(x, str) and x for x in job_ids)):
                raise ValueError("job_ids must be a list of 1..100 job IDs")
            if mode not in ("any", "all"):
                raise ValueError("mode must be 'any' or 'all'")
            items = [status(jid) for jid in job_ids]
            terminal = [item["status"] not in _ACTIVE_STATES for item in items]
            all_done = all(terminal)
            any_done = any(terminal)
            return dict(
                mode=mode,
                done=all_done if mode == "all" else any_done,
                all_done=all_done,
                any_done=any_done,
                jobs=items,
            )
        return status(job_id)


class _Worker:
    def __init__(self, root: Path, threads: int):
        self.root = root
        self.threads = threads
        self.code_version = disk_version()
        self.token = uuid.uuid4().hex
        self.proc = subprocess.Popen(
            [os.getenv("BLENDER_EXECUTABLE") or "blender", "-b", "--factory-startup",
             "--disable-autoexec", "-t", str(threads), "--python-exit-code", "1",
             "--python", str(Path(__file__).with_name("plus_worker.py").resolve()),
             "--", str(root), self.token],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=_graphics_env(), creationflags=_HIDDEN)
        self._io_lock = threading.Lock()
        self.log_handle = None
        self.dep_folder = DeprecationFolder(enabled=True)
        self.step_info = (1, 1)
        self.progress = None
        self.reply = None
        self.tail = b""
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _write_log(self, text: str) -> None:
        clean = text.rstrip("\r\n")
        with self._io_lock:
            if self.log_handle is not None:
                try:
                    self.log_handle.write(clean + "\n")
                    self.log_handle.flush()
                except OSError:
                    pass

    def _read(self):
        marker = self.token.encode()
        while line := self.proc.stdout.readline(1_100_000):
            stripped = line.strip()
            if match := re.fullmatch(rb"PLUS_STEP (\d{1,3})/(\d{1,3})", stripped):
                step_i, step_n = int(match[1]), int(match[2])
                self.step_info = (step_i, step_n)
                self.progress = dict(step=step_i, total=step_n)
            elif line.startswith(marker):
                try:
                    self.reply = json.loads(line[len(marker):])
                except ValueError:
                    self.reply = {"error": "Invalid Blender response"}
            else:
                text_line = line.decode("utf-8", "replace").rstrip("\r\n")
                if pmatch := _PROGRESS_RE.match(text_line.strip()):
                    cur, total_sub, msg = pmatch.group(1), pmatch.group(2), pmatch.group(3)
                    if cur is not None or msg:
                        step_i, step_n = self.step_info
                        prog: dict = dict(step=step_i, total=step_n)
                        if cur is not None and total_sub is not None:
                            prog["current"] = int(cur)
                            prog["of"] = int(total_sub)
                        if msg:
                            prog["message"] = msg[:300]
                        self.progress = prog
                        self._write_log(text_line)
                        continue
                self.tail = (self.tail + line)[-4096:]
                filtered = self.dep_folder.feed_line(text_line)
                if filtered is not None:
                    self._write_log(filtered)

    def start(self, row):
        req = json.loads(row["request"])
        fold_dep = req.get("fold_deprecations", True) is not False
        with self._io_lock:
            if self.log_handle is not None:
                try:
                    self.log_handle.close()
                except OSError:
                    pass
                self.log_handle = None
            log_path = _log_file(self.root, row["job_id"], create_dir=True)
            if log_path is not None and not log_path.is_symlink():
                try:
                    self.log_handle = log_path.open("a", encoding="utf-8", errors="replace", newline="\n")
                except OSError:
                    self.log_handle = None
            self.dep_folder = DeprecationFolder(enabled=fold_dep)
        self.step_info = (1, 1)
        self.progress = None
        self.reply = None
        self.tail = b""
        self.deadline = time.monotonic() + req.get("timeout_seconds", 600)

        def write():
            try:
                self.proc.stdin.write(row["job_id"].encode() + b" " + row["request"].encode() + b"\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self.reply = {"error": "Blender input closed"}
        threading.Thread(target=write, daemon=True).start()

    def finish_log(self, outcome: str, response: dict) -> None:
        summaries = self.dep_folder.summary_lines()
        with self._io_lock:
            if self.log_handle is not None:
                try:
                    for item in summaries:
                        self.log_handle.write(item + "\n")
                    if response.get("error"):
                        self.log_handle.write(f"\n--- ERROR ({outcome}) ---\n{response['error']}\n")
                    self.log_handle.flush()
                    self.log_handle.close()
                except OSError:
                    pass
                self.log_handle = None

    def close(self, graceful=False):
        if graceful and self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.reader.join()
        with self._io_lock:
            if self.log_handle is not None:
                try:
                    self.log_handle.close()
                except OSError:
                    pass
                self.log_handle = None
        self.proc.stdin.close()
        self.proc.stdout.close()


def _finish(db, job_id, status, reply):
    result = json.dumps(reply["result"]) if "result" in reply else None
    detail = json.dumps(reply["error_detail"]) if "error_detail" in reply else None
    db.execute(
        "UPDATE jobs SET status=?,finished=?,result=?,error=?,error_detail=? WHERE job_id=?",
        (status, time.time(), result, reply.get("error"), detail, job_id),
    )


def _overlap(left, right):
    if not left or not right:
        return False
    return (not left.isdisjoint(right)
            or any(parent in right for path in left for parent in path.parents)
            or any(parent in left for path in right for parent in path.parents))


def _tick(db, root, active, pool):
    for job_id, (worker, lease) in list(active.items()):
        status = db.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        if worker.progress:
            prog_json = json.dumps(worker.progress)
            db.execute("UPDATE jobs SET progress=? WHERE job_id=? AND progress IS NOT ?",
                       (prog_json, job_id, prog_json))
        if status == "cancelling":
            outcome, response = "cancelled", {}
        elif time.monotonic() >= worker.deadline:
            outcome, response = "timed_out", {"error": "Blender job exceeded timeout_seconds"}
        elif worker.reply is not None:
            response = worker.reply
            outcome = "failed" if "error" in response else "succeeded"
        elif worker.proc.poll() is not None:
            outcome = "failed"
            response = {"error": f"Blender exited ({worker.proc.returncode}): " +
                        worker.tail.decode("utf8", "replace")}
        else:
            continue
        # Wait for the writer to exit before restoring an interrupted image.
        if outcome != "succeeded":
            worker.finish_log(outcome, response)
            worker.close()
        else:
            worker.finish_log(outcome, response)
        try:
            finish_images(worker.images, job_id, outcome == "succeeded")
        except OSError as exc:
            outcome, response = "failed", {"error": str(exc)}
        _finish(db, job_id, outcome, response)
        if outcome == "succeeded" and not pool and worker.code_version == disk_version():
            pool.append(worker)
        elif worker.proc.poll() is None:
            worker.close()
        lease.close()
        del active[job_id]

    not_ready = _cascade_dependencies(db, root)

    # Preserve order between conflicting jobs, but let independent views bypass
    # a waiting writer or a saturated GPU. Reads of the same .blend can coexist.
    reads, writes = set(), set()
    for worker, _ in active.values():
        reads.update(worker.claims[0])
        writes.update(worker.claims[1])
    waiting = False
    current_disk = disk_version()
    for row in db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY rowid").fetchall():
        try:
            # A still-running older client may have submitted nested resources.
            original = json.loads(row["request"])
            request = _normalize(original)
            resources = _reservation(request)
            inputs, outputs = job_paths(root, request)
            # Directory claims include descendants, including a project-wide read or write.
            conflict = (root in writes or _overlap(outputs, reads | writes)
                        or _overlap(inputs, writes))
            reads.update(inputs)
            writes.update(outputs)
            if row["job_id"] in not_ready or conflict:
                waiting = True
                continue
            if "resources" in original:
                db.execute("UPDATE jobs SET request=?,resources=? WHERE job_id=?",
                           (json.dumps(request), json.dumps(resources), row["job_id"]))
                row = db.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            lease = _reserve(resources)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            _append_log(root, row["job_id"], f"\n--- ERROR (failed) ---\n{exc}\n")
            _finish(db, row["job_id"], "failed", {"error": str(exc)[:4096]})
            _cascade_dependencies(db, root)
            continue
        if not lease:
            # An idle scene can occupy the RAM needed to admit the next job.
            if pool:
                pool.pop().close(graceful=True)
            waiting = True
            continue
        worker = pool.pop() if pool else None
        try:
            if worker and (
                worker.threads != resources["threads"]
                or worker.proc.poll() is not None
                or worker.code_version != current_disk
            ):
                worker.close(graceful=True)
                worker = None
            worker = worker or _Worker(root, resources["threads"])
            worker.claims = inputs, outputs
            steps = request["steps"] if request.get("op") == "batch" else [request]
            worker.images = set().union(*(image_targets(root, s, request.get("overwrite", False)) for s in steps))
            worker.start(row)
            active[row["job_id"]] = worker, lease
            db.execute("UPDATE jobs SET status='running',started=?,worker_pid=? WHERE job_id=?",
                       (time.time(), worker.proc.pid, row["job_id"]))
        except OSError as exc:
            if worker:
                worker.close()
            lease.close()
            _append_log(root, row["job_id"], f"\n--- ERROR (failed) ---\n{exc}\n")
            _finish(db, row["job_id"], "failed", {"error": str(exc)[:4096]})
            _cascade_dependencies(db, root)
    return waiting


def _serve(root):
    active, pool = {}, []
    idle_since = time.monotonic()
    idle_seconds = max(0, float(os.getenv("BLENDER_MCP_IDLE_SECONDS", 15)))
    with _queue(root) as (db, path):
        owner = _lock(path)
        if not owner:
            return
        _recover(db, root)
        db.execute("UPDATE manager SET launching=0 WHERE id=1")
        if not db.execute("SELECT 1 FROM jobs WHERE status='queued' LIMIT 1").fetchone():
            owner.close()
            return
    try:
        while True:
            with _queue(root) as (db, _):
                waiting = _tick(db, root, active, pool)
                if active or waiting:
                    idle_since = time.monotonic()
                else:
                    stop = db.execute("SELECT stop FROM manager WHERE id=1").fetchone()[0]
                    if stop or time.monotonic() - idle_since >= idle_seconds:
                        for worker in pool:
                            worker.close(graceful=True)
                        pool.clear()
                        # Submitters acquire the database transaction before checking ownership.
                        owner.close()
                        return
            time.sleep(.1 if active else .25)
    finally:
        for job_id, (worker, lease) in active.items():
            worker.close()
            lease.close()
            finish_images(worker.images, job_id, False)
        for worker in pool:
            worker.close()
        owner.close()


if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
