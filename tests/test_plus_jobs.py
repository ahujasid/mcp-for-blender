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
    from plus_worker import dispatch
finally:
    sys.path.pop(0)


class TestWorkerProtocol(unittest.TestCase):
    def test_mixed_versions(self):
        key = "a" * 32
        body = '{"op":"summary"}'
        def old(root, request):
            return request["op"]

        def current(root, request, *, job_id=None):
            return job_id

        self.assertEqual(dispatch(".", key + " " + body, old), "summary")
        self.assertEqual(dispatch(".", body, old), "summary")
        self.assertIsNone(dispatch(".", body, current))
        self.assertEqual(dispatch(".", key + " " + body, current), key)

    def test_unsafe_downgrade_is_rejected(self):
        def old(root, request):
            self.fail("Must not run an unprotected overwrite")

        for line in ['{"op":"render","overwrite":true}',
                     "b" * 32 + ' {"op":"batch","steps":[{"op":"script","overwrite":true}]}']:
            with self.assertRaisesRegex(RuntimeError, "Image replacement"):
                dispatch(".", line, old)

    def test_no_retry_on_internal_type_error(self):
        called = []
        def handler(root, request, *, job_id=None):
            called.append(job_id)
            raise TypeError("internal script error")

        key = "f" * 32
        with self.assertRaisesRegex(TypeError, "internal script error"):
            dispatch(".", key + ' {"op":"script"}', handler)
        self.assertEqual(called, [key])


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

    def test_read_only_claims(self):
        root = self.root
        check = dict(op="script", script="check.py", read_only=True)
        self.assertEqual(jobs.job_paths(root, check), ({root, root / "check.py"}, set()))
        named = dict(check, inputs=["a.txt"], blend="x.blend", outputs=[])
        self.assertEqual(jobs.job_paths(root, named),
                         ({root / "check.py", root / "a.txt", root / "x.blend"}, set()))
        self.assertEqual(jobs.job_paths(root, dict(check, read_only=False))[1], {root})
        for bad in (dict(check, read_only=1), dict(check, inputs="x"), dict(check, inputs=["../x"]),
                    dict(check, outputs=["x.txt"]), dict(check, output="x.txt"),
                    dict(check, output_dir="out"), dict(check, save_as="x.blend"),
                    dict(check, overwrite=True), dict(op="summary", read_only=True),
                    dict(op="batch", steps=[check], read_only=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                jobs.job_paths(root, bad)

    @unittest.skipUnless(os.getenv("BLENDER_EXECUTABLE"), "Needs Blender")
    def test_read_only_scheduling(self):
        root = self.root
        self.addCleanup(self.stop, root)
        (root / "hold.py").write_text(
            "import time\nwhile not (root/'release').exists(): time.sleep(.05)\n")
        (root / "write.py").write_text(
            "import time\nwhile not (root/'publish').exists(): time.sleep(.05)\n"
            "(root/'a.txt').write_text('ready')\n")
        (root / "check.py").write_text("assert (root/'a.txt').read_text() == 'ready'\n")
        hold = dict(op="script", script="hold.py", read_only=True)
        first = jobs.submit(root, hold)
        second = jobs.submit(root, hold)
        a = self.wait_for(root, first, "running", progress=True)
        b = self.wait_for(root, second, "running", progress=True)
        self.assertNotEqual(a["worker_pid"], b["worker_pid"])
        (root / "release").touch()
        self.wait_for(root, second, "succeeded")
        self.wait_for(root, first, "succeeded")
        (root / "release").unlink()

        reader = jobs.submit(root, hold)
        self.wait_for(root, reader, "running", progress=True)
        writer = jobs.submit(root, dict(op="script", script="write.py", outputs=["a.txt"]))
        self.wait_for(root, jobs.submit(root, {"op": "summary"}), "succeeded")
        self.assertEqual(jobs.manage(root, "status", writer["job_id"])["status"], "queued")
        (root / "release").touch()
        end = self.wait_for(root, reader, "succeeded")["finished"]
        self.assertGreaterEqual(self.wait_for(root, writer, "running", progress=True)["started"], end)

        check = dict(hold, script="check.py")
        blocked = [jobs.submit(root, check), jobs.submit(root, dict(check, inputs=["a.txt"])),
                   jobs.submit(root, dict(check, inputs=["other.txt"]), after=[writer["job_id"]])]
        self.wait_for(root, jobs.submit(root, dict(hold, inputs=["release"])), "succeeded")
        for item in blocked:
            self.assertEqual(jobs.manage(root, "status", item["job_id"])["status"], "queued")
        (root / "publish").touch()
        end = self.wait_for(root, writer, "succeeded")["finished"]
        for item in blocked:
            self.assertGreaterEqual(self.wait_for(root, item, "succeeded")["started"], end)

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

    def test_resources(self):
        nested = {"resources": {"gpu": 1, "vram_mb": 4096, "memory_mb": 2048}}
        normalized = jobs._normalize(nested)
        self.assertIs(normalized["gpu"], True)
        self.assertEqual(jobs._reservation(normalized)["vram_mb"], 4096)
        self.assertEqual(jobs._normalize({"gpu": 0}), {"gpu": False})
        for bad in (dict(nested, gpu=False), {"gpu": 2}, {"resources": {"gup": 1}},
                    {"gpu": "false"}, {"resources": None}, {"memory_mb": True},
                    {"op": "batch", "steps": [{"op": "summary", "gpu": True}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                jobs.submit(self.root, bad)

    @unittest.skipUnless(os.getenv("BLENDER_EXECUTABLE"), "Needs Blender")
    def test_project_scheduling(self):
        root = self.root
        self.addCleanup(self.stop, root)
        (root / "hold.py").write_text(
            "import time\n"
            "while not (root/'release').exists(): time.sleep(.05)\n"
            "(root/'a.txt').write_text('done')\n")
        (root / "other.py").write_text("(root/'b.txt').write_text('done')\n")
        first = jobs.submit(root, {"op": "script", "script": "hold.py"})
        second = jobs.submit(root, {"op": "script", "script": "other.py"})
        self.wait_for(root, first, "running", progress=True)
        self.assertEqual(jobs.manage(root, "status", second["job_id"])["status"], "queued")
        (root / "release").touch()
        done = self.wait_for(root, first, "succeeded")
        self.assertGreaterEqual(self.wait_for(root, second, "succeeded")["started"], done["finished"])

        # A conflicting writer waits without blocking an unrelated output.
        for name in ("release", "a.txt", "b.txt"):
            (root / name).unlink()
        held = jobs.submit(root, {"op": "script", "script": "hold.py", "outputs": ["a.txt"]})
        self.wait_for(root, held, "running", progress=True)
        conflict = jobs.submit(root, {"op": "script", "script": "hold.py", "outputs": ["a.txt"]})
        other = jobs.submit(root, {"op": "script", "script": "other.py", "outputs": ["b.txt"]})
        self.wait_for(root, other, "succeeded")
        self.assertEqual(jobs.manage(root, "status", conflict["job_id"])["status"], "queued")
        (root / "release").touch()
        self.wait_for(root, held, "succeeded")
        self.assertIn("fresh output", self.wait_for(root, conflict, "failed")["error"])

    @unittest.skipUnless(os.getenv("BLENDER_EXECUTABLE"), "Needs Blender")
    def test_script_outputs(self):
        root = self.root
        self.addCleanup(self.stop, root)
        (root / "draw.py").write_text(
            "import bpy,sys\n"
            "from pathlib import Path\n"
            "assert Path(sys.argv[-1])==root/'preview'\n"
            "bpy.ops.wm.read_factory_settings(use_empty=False)\n"
            "s=bpy.context.scene\n"
            "s.render.engine='CYCLES'\n"
            "s.cycles.samples=1\n"
            "s.render.resolution_x=s.render.resolution_y=32\n"
            "s.render.filepath='preview/image.png'\n"
            "bpy.ops.render.render(write_still=True)\n")
        job = jobs.submit(root, {"op": "script", "script": "draw.py", "args": ["preview"],
                                 "path_args": [0], "resources": {"memory_mb": 1024, "gpu": 0}})
        result = self.wait_for(root, job, "succeeded")["result"]
        output = root / result["outputs"][0]["path"]
        self.assertEqual(output, root / "preview/image.png")
        self.assertGreater(output.stat().st_size, 32)
        (root / "noop.py").write_text("print('done')\n")
        missing = jobs.submit(root, {"op": "script", "script": "noop.py", "outputs": ["missing.png"]})
        self.assertIn("Missing or empty", self.wait_for(root, missing, "failed")["error"])

    @unittest.skipUnless(os.getenv("BLENDER_EXECUTABLE"), "Needs Blender")
    def test_replace_images(self):
        root = self.root
        self.addCleanup(self.stop, root)
        target = root / "preview.png"
        def run(req, status="succeeded"):
            return self.wait_for(root, jobs.submit(root, req), status)

        render = dict(op="render", default_scene=True, engine="CYCLES", samples=1,
                      size=[32, 32], output=target.name)
        run(render)
        old = target.read_bytes()
        self.assertIn("fresh output", run(render, "failed")["error"])
        self.assertEqual(old, target.read_bytes())
        result = run(dict(render, size=[48, 48], overwrite=True))
        self.assertEqual(result["result"]["replaced"], [target.name])
        self.assertNotEqual(old, target.read_bytes())
        (root / "original.png").write_bytes(old)
        script = dict(op="script", script="draw.py", outputs=[target.name], overwrite=True)
        draw = root / script["script"]
        draw.write_text("(root/'preview.png').write_bytes((root/'original.png').read_bytes())")
        run(script)
        self.assertEqual(old, target.read_bytes())
        failed_batch = dict(op="batch", default_scene=True, overwrite=True, steps=[
            dict(render, size=[48, 48]), {"op":"script", "script":"missing.py", "outputs":["missing.png"]}])
        self.assertIn("Step 2", run(failed_batch, "failed")["error"])
        self.assertEqual(old, target.read_bytes())
        draw.write_text("pass")
        self.assertIn("not rewritten", run(script, "failed")["error"])
        draw.write_text("(root/'preview.png').write_bytes(b'invalid')")
        run(script, "failed")
        self.assertEqual(old, target.read_bytes())
        draw.write_text("(root/'preview.png').write_bytes(b'partial')\nimport time; time.sleep(20)")
        job = jobs.submit(root, script)
        self.wait_for(root, job, "running", progress=True)
        deadline = time.monotonic() + 10
        while target.read_bytes() != b"partial" and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertEqual(target.read_bytes(), b"partial")
        jobs.manage(root, "cancel", job["job_id"])
        self.wait_for(root, job, "cancelled")
        self.assertEqual(old, target.read_bytes())
        self.assertFalse(list(root.glob("*.bak")))
        self.assertFalse(list(root.glob("*.partial")))
        for bad in [dict(script, overwrite="true"), dict(script, outputs=[]),
                    dict(script, outputs=["model.blend"]), dict(script, outputs=["../image.png"])]:
            with self.assertRaises(ValueError):
                jobs.submit(root, bad)

    def test_stale_and_cancel(self):
        with jobs._queue(self.root) as (db, path):
            db.execute("INSERT INTO jobs(job_id,status) VALUES ('one','running')")
            db.execute("INSERT INTO jobs(job_id,status) VALUES ('two','queued')")
        with jobs._lock(path):
            self.assertEqual(jobs.manage(self.root, "cancel", "two")["status"], "cancelled")
        self.assertEqual(jobs.manage(self.root, "status", "one")["status"], "failed")
        self.assertEqual(len(jobs.manage(self.root, "list", active_only=False)["jobs"]), 2)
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

    def test_version_detection_and_filtering(self):
        from blender_mcp import plus_tools
        from blender_mcp.plus_shared import RUNNING_VERSION, version_info

        res = jobs.manage(self.root, "resources")
        self.assertEqual(res["running_version"], RUNNING_VERSION)
        self.assertEqual(res["disk_version"], RUNNING_VERSION)
        self.assertTrue(res["version_match"])
        mismatch = version_info(running="2.7.0+plus.0 (deadbeef)")
        self.assertFalse(mismatch["version_match"])
        self.assertTrue(mismatch["reconnect_required"])
        self.assertIn("重新連線", mismatch["version_warning"])
        with patch.object(plus_tools, "version_info", return_value=mismatch):
            h = plus_tools._help_payload("inspect")
            self.assertTrue(h["reconnect_required"])
            self.assertIn("collection:", h["guide"])

        # Test default list limit=10, active_only, client tagging, and client-scoped stop.
        with jobs._queue(self.root) as (db, lock_path):
            for i in range(7):
                jid = f"claude_{i:02d}"
                st = "queued" if i >= 5 else "succeeded"
                db.execute("INSERT INTO jobs(job_id,status,client) VALUES (?,?,?)", (jid, st, "claude"))
            for i in range(6):
                jid = f"codex_{i:02d}"
                st = "queued" if i >= 4 else "succeeded"
                db.execute("INSERT INTO jobs(job_id,status,client) VALUES (?,?,?)", (jid, st, "codex"))
        with jobs._lock(lock_path):
            # Lock manager.lock so _wake doesn't launch real Blender on dummy rows.
            self.assertEqual(len(jobs.manage(self.root, "list")["jobs"]), 4)
            self.assertEqual(len(jobs.manage(self.root, "list", active_only=False)["jobs"]), 10)
            self.assertEqual(len(jobs.manage(self.root, "list", limit=4)["jobs"]), 4)
            active = jobs.manage(self.root, "list", active_only=True, limit=20)["jobs"]
            self.assertEqual(len(active), 4)
            self.assertTrue(all(r["status"] == "queued" for r in active))
            only_claude = jobs.manage(self.root, "list", active_only=False, client="claude", limit=20)["jobs"]
            self.assertEqual(len(only_claude), 7)
            self.assertTrue(all(r["client"] == "claude" for r in only_claude))

            stopped = jobs.manage(self.root, "stop", client="claude")
            self.assertEqual(stopped["client"], "claude")
            self.assertEqual(set(stopped["cancelled_job_ids"]), {"claude_05", "claude_06"})
            # Codex queued jobs must remain untouched.
            rem_active = jobs.manage(self.root, "list", active_only=True, limit=20)["jobs"]
            self.assertEqual({r["job_id"] for r in rem_active}, {"codex_04", "codex_05"})

            # Multi-job status check (any vs all).
            multi_any = jobs.manage(self.root, "status", job_ids=["codex_00", "codex_05"], mode="any")
            self.assertTrue(multi_any["done"])
            self.assertTrue(multi_any["any_done"])
            self.assertFalse(multi_any["all_done"])
            multi_all = jobs.manage(self.root, "status", job_ids=["codex_00", "codex_05"], mode="all")
            self.assertFalse(multi_all["done"])

    @unittest.skipUnless(os.getenv("BLENDER_EXECUTABLE"), "Needs Blender")
    def test_error_logs_dependencies_progress_and_gpu_warning(self):
        root = self.root
        self.addCleanup(self.stop, root)

        # 1 & 3: Traceback with filename/line/last_output + full untruncated log with folded DeprecationWarnings.
        (root / "crash_detail.py").write_text(
            "import warnings\n"
            "warnings.simplefilter('always', DeprecationWarning)\n"
            "for i in range(120):\n"
            "    print(f'STEP_LOG_{i:03d}_' + 'x'*20)\n"
            "for _ in range(25):\n"
            "    warnings.warn('legacy_mesh_call is deprecated', DeprecationWarning, stacklevel=1)\n"
            "def broken_helper():\n"
            "    print('FINAL_CLUE_BEFORE_CRASH')\n"
            "    return 1 / 0\n"
            "broken_helper()\n",
            encoding="utf-8",
        )
        crashed = jobs.submit(root, {"op": "script", "script": "crash_detail.py"}, client="claude")
        failed_row = self.wait_for(root, crashed, "failed")
        self.assertEqual(failed_row["client"], "claude")
        self.assertIn("crash_detail.py", failed_row["error"])
        self.assertIn("line 9", failed_row["error"])
        self.assertIn("broken_helper", failed_row["error"])
        self.assertIn("ZeroDivisionError", failed_row["error"])
        self.assertIn("FINAL_CLUE_BEFORE_CRASH", failed_row["error"])
        self.assertEqual(failed_row["error_detail"]["file"], "crash_detail.py")
        self.assertEqual(failed_row["error_detail"]["line"], 9)
        self.assertIn("FINAL_CLUE_BEFORE_CRASH", "\n".join(failed_row["error_detail"]["last_output"]))

        log_file = root / failed_row["log_path"]
        self.assertTrue(log_file.is_file())
        full_log = log_file.read_text(encoding="utf-8")
        # Nothing truncated in the middle of the log file:
        for marker in ("STEP_LOG_000_", "STEP_LOG_060_", "STEP_LOG_119_", "FINAL_CLUE_BEFORE_CRASH"):
            self.assertIn(marker, full_log)
        # 25 identical DeprecationWarnings collapsed to 1 in the stream + summary line:
        stream_log = full_log.split("--- ERROR", 1)[0]
        self.assertEqual(stream_log.count("DeprecationWarning: legacy_mesh_call is deprecated"), 1)
        self.assertIn("[DeprecationWarning folded x25: legacy_mesh_call is deprecated]", stream_log)

        # 4: after=[job_id] dependency chain (both failure cascade and success chain).
        dep_cancelled = jobs.submit(root, {"op": "summary", "after": [crashed["job_id"]]})
        self.assertEqual(dep_cancelled["status"], "cancelled")
        self.assertIn(crashed["job_id"], dep_cancelled["error"])

        (root / "slow_fail.py").write_text(
            "import time\nwhile not (root/'let_fail').exists(): time.sleep(.05)\nraise ValueError('bad_geometry')\n",
            encoding="utf-8",
        )
        parent_fail = jobs.submit(root, {"op": "script", "script": "slow_fail.py"})
        child_wait = jobs.submit(root, {"op": "summary", "after": [parent_fail["job_id"]]})
        grandchild_wait = jobs.submit(root, {"op": "summary", "after": [child_wait["job_id"]]})
        self.wait_for(root, parent_fail, "running", progress=True)
        self.assertEqual(jobs.manage(root, "status", child_wait["job_id"])["status"], "queued")
        (root / "let_fail").touch()
        self.wait_for(root, parent_fail, "failed")
        child_done = self.wait_for(root, child_wait, "cancelled")
        grand_done = self.wait_for(root, grandchild_wait, "cancelled")
        self.assertIn("bad_geometry", child_done["error"])
        self.assertIn(child_wait["job_id"], grand_done["error"])

        # Success chain: save .blend first, then inspect it via after=[save_job].
        save_job = jobs.submit(root, {"op": "summary", "default_scene": True, "save_as": "chained.blend"})
        check_job = jobs.submit(root, {"op": "summary", "blend": "chained.blend"}, after=[save_job["job_id"]])
        self.wait_for(root, save_job, "succeeded")
        chained_res = self.wait_for(root, check_job, "succeeded")
        self.assertEqual(chained_res["result"]["objects"], 3)

        # 5 & 11: Live PLUS_PROGRESS + recent_output while running, plus unreserved GPU warning.
        (root / "prog_gpu.py").write_text(
            "import bpy, time\n"
            "print('building chassis')\n"
            "print('PLUS_PROGRESS 3/5 組裝車艙')\n"
            "while not (root/'finish_prog').exists(): time.sleep(.05)\n"
            "bpy.context.scene.render.engine = 'CYCLES'\n"
            "bpy.context.scene.cycles.device = 'GPU'\n",
            encoding="utf-8",
        )
        pjob = jobs.submit(root, {"op": "script", "script": "prog_gpu.py", "outputs": []})
        deadline = time.monotonic() + 20
        live_row = None
        while time.monotonic() < deadline:
            live_row = jobs.manage(root, "status", pjob["job_id"])
            if (live_row["status"] == "running"
                    and live_row.get("progress", {}).get("current") == 3
                    and "building chassis" in "\n".join(live_row.get("recent_output", []))):
                break
            time.sleep(.1)
        self.assertEqual(live_row["progress"], {
            "step": 1, "total": 1, "current": 3, "of": 5, "message": "組裝車艙",
        })
        (root / "finish_prog").touch()
        done_prog = self.wait_for(root, pjob, "succeeded")
        self.assertTrue(done_prog["result"]["unreserved_gpu"])
        self.assertTrue(any("GPU" in w for w in done_prog["result"]["warnings"]))

        # Preserve .blend overwrite prohibition on compare and expose as well.
        for bad_blend in (
            {"op": "compare", "left": "a.png", "right": "b.png", "output": "chained.blend", "overwrite": True},
            {"op": "expose", "outer": ["Cube"], "inner": ["Cube"], "output_dir": "chained.blend", "overwrite": True},
        ):
            with self.assertRaises(ValueError):
                jobs.submit(root, bad_blend)


if __name__ == "__main__":
    unittest.main()
