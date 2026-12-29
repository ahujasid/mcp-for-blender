"""Project-local durable Blender queue. Only the owning daemon controls child processes."""
from __future__ import annotations

import ctypes
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager

_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_KEYS = ("workers", "threads", "memory_mb", "gpu", "vram_mb")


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
            if not db.execute("SELECT 1 FROM pragma_table_info('jobs') WHERE name='progress'").fetchone():
                db.execute("ALTER TABLE jobs ADD COLUMN progress TEXT")
            db.execute("CREATE TABLE IF NOT EXISTS manager (id INTEGER PRIMARY KEY, launching REAL, stop INTEGER)")
            db.execute("INSERT OR IGNORE INTO manager VALUES (1,0,0)")
            yield db, folder / "manager.lock"
    finally:
        db.close()


def _public(row, summary=False):
    if row is None:
        raise ValueError("Unknown job_id")
    return {k: json.loads(v) if k in ("result", "resources", "progress") else v
            for k, v in dict(row).items()
            if v is not None and k != "request" and not (summary and k == "result")}


def _recover(db):
    db.execute("""UPDATE jobs SET status='failed', finished=?, error='Manager interrupted'
                  WHERE status IN ('running','cancelling')""", (time.time(),))


def _wake(db, path, root):
    idle = _lock(path)
    if idle:
        idle.close()
        _recover(db)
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


def submit(root: Path, request: dict) -> dict:
    resources = _reservation(request)
    idle = float(os.getenv("BLENDER_MCP_IDLE_SECONDS", 15))
    if not 0 <= idle <= 86400:
        raise ValueError("BLENDER_MCP_IDLE_SECONDS must be between 0 and 86400")
    job_id = uuid.uuid4().hex
    data = json.dumps(request, allow_nan=False)
    if len(data) > 4_000_000:
        raise ValueError("Request exceeds 4 MB")
    with _queue(root) as (db, path):
        db.execute("INSERT INTO jobs(job_id,status,created,request,resources) VALUES (?,'queued',?,?,?)",
                   (job_id, time.time(), data, json.dumps(resources)))
        _wake(db, path, root)
    return dict(job_id=job_id, status="queued", resources=resources)


def manage(root: Path, action: str, job_id: str = "") -> dict:
    if action == "resources":
        sample = _gpu_sample()
        with _budget() as (_, stats):
            return dict(stats, gpu_sample=sample)
    if action not in ("list", "cancel", "status", "stop"):
        raise ValueError("Unknown job action")
    with _queue(root) as (db, path):
        if action in ("cancel", "stop"):
            db.execute("""UPDATE jobs SET status=CASE status WHEN 'running' THEN 'cancelling'
                           ELSE 'cancelled' END, finished=CASE WHEN status='queued' THEN ? END
                           WHERE status IN ('queued','running') AND (?='stop' OR job_id=?)""",
                       (time.time(), action, job_id))
        if action == "stop":
            db.execute("UPDATE manager SET stop=1, launching=0 WHERE id=1")
            idle = _lock(path)
            if idle:
                idle.close()
                _recover(db)
            return dict(status="stopped" if idle else "stopping")
        _wake(db, path, root)
        if action == "list":
            return dict(jobs=[_public(r, True) for r in db.execute(
                "SELECT * FROM jobs ORDER BY rowid DESC LIMIT 100")])
        return _public(db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())


class _Worker:
    def __init__(self, root, threads):
        self.threads = threads
        self.token = uuid.uuid4().hex
        self.proc = subprocess.Popen(
            [os.getenv("BLENDER_EXECUTABLE") or "blender", "-b", "--factory-startup",
             "--disable-autoexec", "-t", str(threads), "--python-exit-code", "1",
             "--python", str(Path(__file__).with_name("plus_worker.py").resolve()),
             "--", str(root), self.token],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=_graphics_env(), creationflags=_HIDDEN)
        self.progress = None
        self.reply = None
        self.tail = b""
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        marker = self.token.encode()
        while line := self.proc.stdout.readline(1_100_000):
            if match := re.fullmatch(rb"PLUS_STEP (\d{1,3})/(\d{1,3})", line.strip()):
                self.progress = dict(step=int(match[1]), total=int(match[2]))
            elif line.startswith(marker):
                try:
                    self.reply = json.loads(line[len(marker):])
                except ValueError:
                    self.reply = {"error": "Invalid Blender response"}
            else:
                self.tail = (self.tail + line)[-4096:]

    def start(self, row):
        self.progress = None
        self.reply = None
        self.tail = b""
        self.deadline = time.monotonic() + json.loads(row["request"]).get("timeout_seconds", 600)

        def write():
            try:
                self.proc.stdin.write(row["request"].encode() + b"\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self.reply = {"error": "Blender input closed"}
        threading.Thread(target=write, daemon=True).start()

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
        self.proc.stdin.close()
        self.proc.stdout.close()


def _finish(db, job_id, status, reply):
    result = json.dumps(reply["result"]) if "result" in reply else None
    db.execute("UPDATE jobs SET status=?,finished=?,result=?,error=? WHERE job_id=?",
               (status, time.time(), result, reply.get("error"), job_id))


def _tick(db, root, active, pool):
    for job_id, (worker, lease) in list(active.items()):
        status = db.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        if worker.progress:
            db.execute("UPDATE jobs SET progress=? WHERE job_id=? AND progress IS NOT ?",
                       (json.dumps(worker.progress), job_id, json.dumps(worker.progress)))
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
        _finish(db, job_id, outcome, response)
        if outcome == "succeeded" and not pool:
            pool.append(worker)
        else:
            worker.close()
        lease.close()
        del active[job_id]

    while True:
        row = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
        if not row:
            return False
        resources = json.loads(row["resources"])
        try:
            lease = _reserve(resources)
        except (ValueError, OSError) as exc:
            _finish(db, row["job_id"], "failed", {"error": str(exc)[:4096]})
            continue
        if not lease:
            # An idle scene can occupy the RAM needed to admit the next job.
            if pool:
                pool.pop().close(graceful=True)
            return True
        worker = pool.pop() if pool else None
        try:
            if worker and (worker.threads != resources["threads"] or worker.proc.poll() is not None):
                worker.close(graceful=True)
                worker = None
            worker = worker or _Worker(root, resources["threads"])
            worker.start(row)
            active[row["job_id"]] = worker, lease
            db.execute("UPDATE jobs SET status='running',started=?,worker_pid=? WHERE job_id=?",
                       (time.time(), worker.proc.pid, row["job_id"]))
        except OSError as exc:
            if worker:
                worker.close()
            lease.close()
            _finish(db, row["job_id"], "failed", {"error": str(exc)[:4096]})


def _serve(root):
    active, pool = {}, []
    idle_since = time.monotonic()
    idle_seconds = max(0, float(os.getenv("BLENDER_MCP_IDLE_SECONDS", 15)))
    with _queue(root) as (db, path):
        owner = _lock(path)
        if not owner:
            return
        _recover(db)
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
        for worker, lease in active.values():
            worker.close()
            lease.close()
        for worker in pool:
            worker.close()
        owner.close()


if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
