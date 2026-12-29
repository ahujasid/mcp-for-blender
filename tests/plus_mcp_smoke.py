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
        result = await call(s, "local_job", action="status", job_id=key, wait_seconds=25)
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
            bad = await wait(s, await submit(s, {"op":"snapshot", "output":"scene.blend"}), "failed")
            assert "fresh" in bad["error"]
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
