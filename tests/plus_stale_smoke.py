"""Run with the checkout Python and BLENDER_EXECUTABLE set to background Blender."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/blender_mcp"))
import plus_jobs as jobs


def check(root):
    # Drive the real scheduler here so interrupts occur exactly after expose.
    active, pool = {}, []

    def run(steps, outcome="succeeded"):
        request = dict(op="batch", default_scene=True, threads=2, steps=steps)
        key = jobs.submit(root, request)["job_id"]
        marker = root / outcome
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            with jobs._queue(root) as (db, _):
                if key in active and marker.exists():
                    assert not target.exists(), "old PNG still present before interruption"
                    if outcome == "cancelled":
                        db.execute("UPDATE jobs SET status='cancelling' WHERE job_id=?", (key,))
                    elif outcome == "timed_out":
                        active[key][0].deadline = 0
                jobs._tick(db, root, active, pool)
                row = db.execute("SELECT * FROM jobs WHERE job_id=?", (key,)).fetchone()
            if row["status"] not in jobs._ACTIVE_STATES:
                assert row["status"] == outcome, dict(row)
                if row["result"]:
                    return json.loads(row["result"])["steps"][-1]["result"]
                return row["error"]
            time.sleep(.05)
        raise TimeoutError(key)

    def script(name, source):
        (root / name).write_text(source, encoding="utf8")
        return dict(op="script", script=name)

    setup = "import bpy\nbpy.ops.mesh.primitive_cube_add(size=1)\nbpy.context.object.name='in'\n"
    dirty = script("dirty.py", setup + "bpy.context.object.location.x=.8")
    clean = script("clean.py", setup)
    expose = dict(op="expose", outer=["Cube"], inner=["in"], views=["right"],
                  output_dir="images", prefix="check_", size=[96, 96])
    overwrite = dict(expose, overwrite=True)
    folder = root / "images"
    target = folder / "check_right.png"
    try:
        assert not run([dirty, expose])["clean"]
        original = target.read_bytes()
        assert original.startswith(b"\x89PNG")
        others = ["check_left.png", "other_right.png", "check_right_extra.png", "check_right.jpg"]
        for name in others:
            (folder / name).write_bytes(original)
        assert "overwrite" in run([clean, expose], "failed")
        assert target.read_bytes() == original

        for outcome in ("failed", "cancelled", "timed_out"):
            stop = script(outcome + ".py",
                          "from pathlib import Path\nimport time\n"
                          f"Path({outcome!r}).touch()\n" +
                          ("raise RuntimeError('after expose')" if outcome == "failed" else "time.sleep(120)"))
            error = run([clean, overwrite, stop], outcome)
            assert (root / outcome).exists()
            if outcome == "failed":
                assert "after expose" in error, error
            assert target.read_bytes() == original, outcome
            print("restored", outcome)

        result = run([clean, overwrite])
        assert result["clean"] and not target.exists(), result
        assert result["removed_images"] == [str(target)], result
        assert set(folder.iterdir()) == {folder / name for name in others}
        assert all((folder / name).read_bytes() == original for name in others)
        # A queued export made by an older worker has no embedded PNG tag.
        # Simulate that producer, retaining the real result and timestamps.
        legacy = script("legacy.py", "import plus_visual\nplus_visual._tag_expose = lambda path: None")
        assert not run([dirty, dict(expose, output_dir="setup"), legacy, dict(expose, output_dir="legacy")])["clean"]
        old = root / "legacy/check_right.png"
        assert b"BlenderMCP-Expose" not in old.read_bytes()
        result = run([clean, dict(overwrite, output_dir="legacy")])
        assert result["removed_images"] == [str(old)] and not old.exists(), result
        # A different producer can use the same filename in a shared folder.
        other = script("other.py", "import bpy\nimg = bpy.data.images.new('ordinary', width=8, height=8)\n"
                       "img.filepath_raw = str(root / 'images/check_right.png')\nimg.save()")
        run([other])
        ordinary = target.read_bytes()
        result = run([clean, overwrite])
        assert result["removed_images"] == [] and target.read_bytes() == ordinary, result
        print("plus_stale_smoke passed")
    finally:
        for worker, lease in active.values():
            worker.close()
            lease.close()
        for worker in pool:
            worker.close(graceful=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, patch.object(jobs, "_wake"):
        os.environ["BLENDER_MCP_STATE_DIR"] = str(Path(temp) / "state")
        check(Path(temp).resolve())
