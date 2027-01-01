"""Real stdio tests, no GUI. Run from this checkout's environment."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check(folder):
    root = str(folder)
    params = StdioServerParameters(command=sys.executable, args=["-B", "-m", "blender_mcp"], env={
        "BLENDER_MCP_PLUS": "1", "BLENDER_MCP_CONTEXT_LOG": "1", "DISABLE_TELEMETRY": "true",
        "BLENDER_EXECUTABLE": os.environ["BLENDER_EXECUTABLE"], "BLENDER_PORT": "1",
        "BLENDER_MCP_CPU_THREADS": "2", "BLENDER_MCP_STATE_DIR": str(folder / "state"),
        "APPDATA": root, "XDG_DATA_HOME": root, "HOME": root, "BLENDER_MCP_IDLE_SECONDS": "6",
    })

    async def call(s, name, **kw):
        response = await s.call_tool(name, {"project": root, **kw})
        assert not response.isError, response.content
        return json.loads(response.content[0].text)

    async def submit(s, request):
        return (await call(s, "local_job", action="submit", request=request))["job_id"]

    async def wait(s, key, outcome="succeeded"):
        result = await call(s, "local_job", action="status", job_id=key, wait_seconds=25, compact=False)
        assert result["status"] == outcome, result
        return result

    (folder / "shift.py").write_text(
        "import bpy\nbpy.data.objects['Cube'].location.x=1\nprint('changed\\n'*10)\n")
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        tools = (await s.list_tools()).tools
        assert len(tools) == 7
        sizes = [len(json.dumps([t.model_dump(exclude_none=True) for t in tools]))]
        for profile, count in [("assets", 9), ("all", 17), ("local", 7)]:
            await call(s, "local_project", action="profile", value=profile)
            tools = (await s.list_tools()).tools
            assert len(tools) == count, [t.name for t in tools]
            sizes.append(len(json.dumps([t.model_dump(exclude_none=True) for t in tools])))
        print("Schema chars local/assets/all/local", sizes)
        await call(s, "local_project", action="write", value="partial", revision=0)
        render = dict(op="render", engine="CYCLES", size=[96, 96], samples=1)
        key = await submit(s, {"op": "batch", "default_scene": True, "steps": [
            {"op": "diff"}, dict(render, output="before.png"),
            {"op": "script", "script": "shift.py"}, {"op": "diff"},
            dict(render, output="after.png"),
            {"op": "crop", "before": "before.png", "after": "after.png"},
            {"op": "inspect", "objects": ["Cube"]}], "save_as": "scene.blend"})
    # Deliberately reconnect. The submission must outlive its MCP client.
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        try:
            result = await wait(s, key)
            steps = [step["result"] for step in result["result"]["steps"]]
            assert "Cube" in steps[3]["changed"], steps
            assert (folder / steps[5]["path"]).stat().st_size
            assert steps[6]["objects"][0]["dimensions_mm"] == [2000]*3
            assert "x10" in steps[2]["log"]
            assert result["progress"] == {"step": 7, "total": 7}
            print("Cross-client batch", result["worker_pid"], steps[5], steps[2])
            loaded = await wait(s, await submit(s, {"op": "summary", "blend": "scene.blend"}))
            assert loaded["result"]["objects"] == 3
            assert loaded["worker_pid"] == result["worker_pid"]
            for topic in ("quality", "image_diff"):
                assert topic in await call(s, "local_project", action="help")
            # Preserve after as an image path even with a job dependency.
            delta = dict(op="image_diff", before="before.png", after="after.png",
                         output="heat.png", crop_output="detail.png")
            diff = await call(s, "local_job", action="submit_and_wait", request=delta, after=[key])
            assert diff["status"] == "succeeded", diff
            stats = diff["result"]
            assert 0 < stats["changed_percent"] <= 100 and stats["ssim"] < 1, stats
            assert stats["bbox_xyxy"] and (folder / stats["crop_path"]).is_file()
            print("Render change", stats)
            repeated = await wait(s, await submit(s, dict(delta, overwrite=True)))
            assert repeated["result"]["replaced"] == ["detail.png", "heat.png"]
            # If the next step fails, both previous PNGs must be restored.
            outputs = [folder / name for name in ("detail.png", "heat.png")]
            saved = [p.read_bytes() for p in outputs]
            rollback = dict(op="batch", steps=[
                dict(delta, overwrite=True, threshold=1),
                dict(op="quality", objects=["MissingMesh"], fail_on_issues=True)])
            aborted = await wait(s, await submit(s, rollback), "failed")
            assert "Quality check failed" in aborted["error"], aborted
            assert [p.read_bytes() for p in outputs] == saved
            qa = dict(op="quality", objects=["Cu*"])
            checked = await wait(s, await submit(s, dict(qa, blend="scene.blend")))
            assert checked["result"]["counts"]["checked_objects"] == 1, checked
            gate = dict(op="quality", objects=["MissingMesh"], fail_on_issues=True)
            failed = await wait(s, await submit(s, dict(op="batch", blend="scene.blend",
                                steps=[gate, dict(render, output="blocked.png")])), "failed")
            assert "Quality check failed" in failed["error"] and not (folder / "blocked.png").exists()
            # Existing declared outputs remain locked and verified during a re-render.
            previous = (folder / "after.png").read_bytes()
            (folder / "redraw.py").write_text(
                "import bpy\ns=bpy.context.scene\ns.render.engine='CYCLES'\ns.cycles.samples=1\n"
                "s.render.resolution_x=64\ns.render.filepath='after.png'\n"
                "bpy.ops.render.render(write_still=True)\n")
            redraw = dict(op="script", blend="scene.blend", script="redraw.py",
                          outputs=["after.png"], overwrite=True)
            updated = await wait(s, await submit(s, redraw))
            assert updated["result"]["replaced"] == ["after.png"]
            assert (folder / "after.png").read_bytes() != previous
            print("Updated declared output", updated["result"]["replaced"])
            bad = await wait(s, await submit(s, {"op":"snapshot", "output":"scene.blend"}), "failed")
            assert "fresh" in bad["error"]
            help_info = await call(s, "local_project", action="help")
            assert help_info["version_match"] is True and "running_version" in help_info and "expose" in help_info
            expose_help = await call(s, "local_project", action="help", value="expose")
            for term in ("baseline", "new", "removed", "unchanged", "front_axis", "-Y", "incomplete",
                         "unmatched", "removed_images"):
                assert term in expose_help["guide"], term
            res_info = await call(s, "local_job", action="resources")
            assert res_info["running_version"] == help_info["running_version"]
            cmp_id = await submit(s, {
                "op": "compare", "before": "before.png", "after": "after.png",
                "output": "side_by_side.png", "grid": 4,
            })
            dep_id = await submit(s, {
                "op": "inspect", "blend": "scene.blend", "objects": ["Cu*"],
                "after": [cmp_id],
            })
            multi = await call(s, "local_job", action="status", job_ids=[cmp_id, dep_id], mode="all", wait_seconds=25, compact=False)
            assert multi["done"] and multi["all_done"], multi
            assert (folder / "side_by_side.png").stat().st_size > 64
            assert Path(folder / multi["jobs"][0]["log_path"]).is_file()
            # Compare the same completed jobs with and without the MCP response filter.
            def measure(label, full, short):
                def chars(data):
                    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                print("Response chars", label, chars(full), "->", chars(short))
                assert chars(short) < chars(full)

            (folder / "progress.py").write_text(
                "import bpy, time\nprint('PLUS_PROGRESS 1/2 first', flush=True)\n"
                "print('test output ' * 80)\ntime.sleep(1)\nbpy.context.scene.cycles.device='GPU'\n")
            pending = await call(s, "local_job", action="submit_and_wait", client="codex", after=[dep_id],
                                 request={"op": "script", "script": "progress.py"}, wait_seconds=.05)
            assert pending["status"] in ("queued", "running"), pending
            assert set(pending) <= {"job_id", "status", "progress"}
            active = await call(s, "local_job", action="list", client="codex")
            assert [j["job_id"] for j in active["jobs"]] == [pending["job_id"]], active
            short = await call(s, "local_job", action="status", job_id=pending["job_id"], wait_seconds=25)
            assert short["status"] == "succeeded" and short["result"]["warning_count"] > 0, short
            assert "warnings" not in short["result"] and "log" not in short["result"]
            assert short["result"]["unreserved_gpu"] and "recent_output" not in short
            full = await wait(s, pending["job_id"])
            assert full["result"]["warnings"] and "test output" in full["result"]["log"]
            assert full["after"] == [dep_id] and full["client"] == "codex"
            assert "test output" in (folder / full["log_path"]).read_text(encoding="utf-8")
            measure("script", full, short)

            views = dict(render, blend="scene.blend", views=["front", "camera:Camera", "top"],
                         output_dir="views")
            rendered = await call(s, "local_job", action="submit_and_wait", request=views)
            assert rendered["status"] == "succeeded", rendered
            paths = [v["path"] for v in rendered["result"]["views"]]
            assert paths == ["views/render_" + n + ".png" for n in ("front", "Camera", "top")]
            assert all((folder / path).stat().st_size > 64 for path in paths)
            measure("three views", await wait(s, rendered["job_id"]), rendered)
            collision = await call(s, "local_job", action="submit_and_wait", request=views)
            assert collision["status"] == "failed" and "fresh" in collision["error"], collision
            assert collision["error_detail"] and collision["log_path"]
            replaced = await call(s, "local_job", action="submit_and_wait",
                                  request=dict(views, overwrite=True, size=[48, 48]))
            assert sorted(paths) == replaced["result"]["replaced"], replaced
            assert not list((folder / "views").glob("*.bak"))
            idle = await call(s, "local_job", action="list")
            assert idle == {"jobs": []}, idle
            history = await call(s, "local_job", action="list", active_only=False, compact=False)
            assert any(j["job_id"] == replaced["job_id"] for j in history["jobs"])
            measure("idle list", history, idle)
            note = await call(s, "local_project", action="read")
            assert note == {"revision": 1, "note":"partial"}
            stale = await s.call_tool("local_project", {"action":"write","project":root,"revision":0,"value":"stale"})
            assert stale.isError
            metrics = await call(s, "local_project", action="metrics")
            assert metrics["calls"] and metrics["estimated_response_tokens"]
            print("handoff, metrics", metrics)
        finally:
            await call(s, "local_job", action="stop")
            for _ in range(30):
                await asyncio.sleep(.2)
                if (await call(s, "local_job", action="stop"))["status"] == "stopped":
                    break


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(check(Path(temp).resolve()))
