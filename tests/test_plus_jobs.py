"""Queue tests. Set BLENDER_EXECUTABLE to run the background Blender smoke test."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "blender_mcp"))
try:
    import plus_jobs as jobs
finally:
    sys.path.pop(0)


class TestJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, BLENDER_MCP_STATE_DIR=str(self.root / "state"),
                         BLENDER_MCP_PYTHON=sys.executable, BLENDER_MCP_CPU_THREADS="2",
                         BLENDER_MCP_GPU_SLOTS="1", BLENDER_MCP_MAX_WORKERS="2",
                         BLENDER_MCP_MEMORY_MB="2048", BLENDER_MCP_VRAM_MB="4096",
                         BLENDER_MCP_IDLE_SECONDS="2")
        env.start()
        self.addCleanup(env.stop)

    def test_reservation(self):
        with self.assertRaises(ValueError):
            jobs.submit(self.root, {"gpu": True, "vram_mb": 4097})
        with self.assertRaises(ValueError):
            jobs.submit(self.root, {"threads": 3})
        with self.assertRaises(ValueError):
            jobs.submit(self.root, {"timeout_seconds": float("nan")})
        resources = jobs._reservation({"gpu": True, "memory_mb": 1})
        with jobs._reserve(resources):
            self.assertIsNone(jobs._reserve(resources))
            stats = jobs.manage(self.root, "resources")
            self.assertEqual(stats["used"], resources)
        self.assertEqual(jobs.manage(self.root, "resources")["used"]["workers"], 0)

    def test_stale_and_cancel(self):
        with jobs._queue(self.root) as (db, path):
            db.execute("INSERT INTO jobs(job_id,status) VALUES ('one','running')")
            db.execute("INSERT INTO jobs(job_id,status) VALUES ('two','queued')")
        with jobs._lock(path):
            self.assertEqual(jobs.manage(self.root, "cancel", "two")["status"], "cancelled")
        self.assertEqual(jobs.manage(self.root, "status", "one")["status"], "failed")
        self.assertEqual(len(jobs.manage(self.root, "list")["jobs"]), 2)
        with self.assertRaises(ValueError):
            jobs.manage(self.root, "cancel", "../unknown")

    def wait_for(self, root, job, status, progress=False):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            row = jobs.manage(root, "status", job["job_id"])
            if row["status"] == status and (not progress or row.get("progress")):
                return row
            if row["status"] not in ("queued", "running", "cancelling"):
                self.fail(str(row))
            time.sleep(.1)
        self.fail(str(row))

    def stop(self, root):
        end = time.monotonic() + 10
        while jobs.manage(root, "stop")["status"] != "stopped":
            if time.monotonic() > end:
                self.fail("Manager still running")
            time.sleep(.2)

    @unittest.skipUnless(os.getenv("BLENDER_EXECUTABLE"), "Needs Blender")
    def test_blender(self):
        root, other = self.root, self.root / "second"
        other.mkdir()
        self.addCleanup(self.stop, root)
        self.addCleanup(self.stop, other)
        (root / "pause.py").write_text("import time\ntime.sleep(20)\n")
        first = jobs.submit(root, {"op": "summary", "default_scene": True})
        first = self.wait_for(root, first, "succeeded")
        second = self.wait_for(root, jobs.submit(root, {"op": "summary"}), "succeeded")
        self.assertEqual(first["worker_pid"], second["worker_pid"])
        self.assertEqual(second["result"]["objects"], 0)
        pause = {"op": "script", "script": "pause.py", "gpu": True}
        running = jobs.submit(root, pause)
        progress = self.wait_for(root, running, "running", progress=True)
        self.assertEqual(progress["progress"], {"step": 1, "total": 1})
        blocked = jobs.submit(other, {"op": "summary", "gpu": True})
        time.sleep(.6)
        self.assertEqual(jobs.manage(other, "status", blocked["job_id"])["status"], "queued")
        jobs.manage(root, "cancel", running["job_id"])
        self.wait_for(root, running, "cancelled")
        self.wait_for(other, blocked, "succeeded")
        timeout = jobs.submit(root, dict(pause, timeout_seconds=.5))
        self.wait_for(root, timeout, "timed_out")


if __name__ == "__main__":
    unittest.main()
