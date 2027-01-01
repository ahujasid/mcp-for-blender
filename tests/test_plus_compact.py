"""Compact local_job contract without a Blender process."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from blender_mcp import plus_jobs as jobs, plus_tools as tools


class CompactJobs(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        wake = patch.object(jobs, "_wake")
        wake.start()
        self.addCleanup(wake.stop)
        with jobs._queue(self.root) as (db, _):
            result = {"warnings": ["CPU"], "steps": [
                {"op": "script", "ms": 100, "result": {"log": "test" * 300, "warnings": ["CPU"],
                 "unreserved_gpu": True, "outputs": [{"path": "x.png", "bytes": 55}]}},
                {"op": "expose", "ms": 30, "result": {"clean": False, "incomplete": True,
                 "unmatched": {"inner": ["oops"]}}},
            ]}
            for key, state in [("busy", "running"), ("done", "succeeded"), ("bad", "failed")]:
                db.execute("INSERT INTO jobs(job_id,status,client,resources,progress,result,error,error_detail)"
                           " VALUES (?,?,?,?,?,?,?,?)", (key, state, "claude", '{"workers":1}', '{"step":1}',
                           json.dumps(result) if key == "done" else None,
                           "fail" if key == "bad" else None, '{"line":8}' if key == "bad" else None))
                jobs._append_log(self.root, key, "log content")

    def call(self, action, key="", request=None, wait=0, **kwargs):
        return tools._job(self.root, action, request, key, wait, **kwargs)

    def test_wait_limit(self):
        for action, wait, elapsed in (("submit_and_wait", None, 120), ("status", 300, 120),
                                      ("status", 60, 60), ("status", None, 0)):
            with self.subTest(action=action, wait=wait), patch.object(tools, "time") as clock, \
                    patch.object(jobs, "submit", return_value={"job_id": "busy"}), \
                    patch.object(jobs, "manage", return_value={"status": "running"}):
                clock.monotonic.side_effect = [0, elapsed - .25, elapsed] if elapsed else [0, 0]
                self.call(action, request={"op": "summary"}, wait=wait)
                self.assertEqual(clock.sleep.call_count, int(bool(elapsed)))

    def test_submit_wait(self):
        with patch.object(jobs, "submit", return_value={"status": "queued", "job_id": "done"}) as submit:
            item = self.call("submit_and_wait", request={"op": "summary"}, wait=None,
                             client="codex", after=["done"])
            submit.assert_called_once_with(self.root, {"op": "summary"}, client="codex", after=["done"])
            self.assertEqual(item["status"], "succeeded")
        with patch.object(jobs, "submit", return_value={"status": "queued", "job_id": "busy"}) as submit:
            item = self.call("submit_and_wait", request={"op": "summary"}, wait=0)
            self.assertEqual(item["job_id"], "busy")
            submit.assert_called_once()
        with patch.object(tools, "safe_mode_enabled", return_value=True), patch.object(jobs, "submit") as submit:
            with self.assertRaisesRegex(ValueError, "safe mode"):
                self.call("submit_and_wait", request={"op": "batch", "steps": [{"op": "script"}]})
            submit.assert_not_called()

    def test_active_and_history(self):
        self.assertEqual(self.call("list")["jobs"], [
            {"job_id": "busy", "status": "running", "progress": {"step": 1}, "client": "claude"}])
        self.assertEqual(len(self.call("list", active_only=False)["jobs"]), 3)
        self.assertEqual(len(self.call("list", request={"active_only": False, "limit": 2})["jobs"]), 2)
        self.assertEqual(self.call("list", client="codex")["jobs"], [])

    def test_progress_and_failures(self):
        with patch.object(jobs, "_read_recent_output", side_effect=AssertionError("unnecessary log read")):
            busy = self.call("status", "busy")
            self.assertEqual(busy, {"job_id": "busy", "status": "running", "progress": {"step": 1}})
        self.assertIn("recent_output", self.call("status", "busy", compact=False))
        failed = self.call("status", "bad")
        self.assertEqual(failed["error_detail"]["line"], 8)
        self.assertEqual(failed["error"], "fail")
        self.assertTrue((self.root / failed["log_path"]).is_file())

    def test_success_and_multi(self):
        multi = self.call("status", job_ids=["done", "busy"], mode="any")
        self.assertTrue(multi["done"])
        self.assertFalse(multi["all_done"])
        done, busy = multi["jobs"]
        self.assertNotIn("recent_output", busy)
        self.assertNotIn("recent_output", done)
        result = done["result"]
        self.assertEqual(result["warning_count"], 1)
        self.assertNotIn("warnings", result)
        script, check = [s["result"] for s in result["steps"]]
        self.assertNotIn("log", script)
        self.assertNotIn("warnings", script)
        self.assertTrue(script["unreserved_gpu"])
        self.assertEqual(script["outputs"][0]["path"], "x.png")
        self.assertTrue(check["incomplete"])
        self.assertEqual(check["unmatched"]["inner"], ["oops"])
        full = self.call("status", "done", compact=False)
        self.assertIn("recent_output", full)
        self.assertEqual(full["result"]["warnings"], ["CPU"])
        self.assertEqual(len(full["result"]["steps"][0]["result"]["log"]), 1200)


if __name__ == "__main__":
    unittest.main()
