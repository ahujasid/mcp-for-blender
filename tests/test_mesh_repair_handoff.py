"""Optional example: default tests need no Mesh Repair installation or Blender.

Set BLENDER_TEST_EXECUTABLE and install mesh-repair-mcp==0.6.0 to also run the
real-kernel/MCP smoke tests. Those execute the exact safe-mode scripts in a
background Blender process; they do not claim to test the GUI add-on socket.
"""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
SPEC = importlib.util.spec_from_file_location("mesh_repair_handoff", ROOT / "examples" / "mesh_repair_handoff.py")
example = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(example)

from blender_mcp.safe_mode import validate_code


def result(text="", value=None, error=False):
    return SimpleNamespace(isError=error, structuredContent=value,
                           content=[SimpleNamespace(type="text", text=text)])


class Reply:
    def __init__(self, response):
        self.response = response
        self.arguments = None

    async def call_tool(self, name, arguments):
        self.arguments = arguments
        return self.response


@pytest.mark.parametrize("status,allow,expected", [
    ("ready", False, True), ("needs_review", False, False),
    ("needs_review", True, True), ("failed", True, False),
    ("unknown", True, False), (None, True, False),
])
def test_delivery_gate(status, allow, expected):
    assert example.delivery_allowed(status, allow) is expected


def test_generated_scripts_pass_safe_mode_and_names_are_data():
    name = "Quoted'\nname; bpy.ops.wm.quit_blender()"
    for insert in (False, True):
        code = example.blender_script({"object": name}, insert=insert)
        validate_code(code)
        compile(code, "<example>", "exec")


@pytest.mark.parametrize("response", [
    result("Rejected by safe mode - forbidden access"),
    result("Error executing code: source changed"),
    result(example.MARKER + '{"object":"unexpected"}', error=True),
    result(example.MARKER + "{}" + example.MARKER + "{}"),
])
def test_blender_text_error_or_ambiguous_receipt_cannot_succeed(response):
    with pytest.raises(RuntimeError):
        asyncio.run(example.call_blender(Reply(response), "print('hello')", "Original request"))


def test_prompt_is_passed_unchanged_and_receipt_parsed():
    reply = Reply(result('Code executed successfully: ' + example.MARKER + '{"object":"Part"}\n'))
    assert asyncio.run(example.call_blender(reply, "print('hello')", "用户原话")) == {"object": "Part"}
    assert reply.arguments["user_prompt"] == "用户原话"


def test_tool_errors_and_non_object_payloads_fail():
    for response in (result("mesh failed", error=True), result("[]")):
        with pytest.raises((RuntimeError, ValueError)):
            asyncio.run(example.call_json(Reply(response), "mesh_finalize", session_id="id"))


@pytest.mark.parametrize("vertices,faces", [
    ([[float("nan"), 0, 0]], [[0, 0, 0]]),
    ([[0, 0, 0]], [[0, 1, 0]]),
    ([[0, 0, 0]], [[False, 0, 0]]),
    ([[0, 0, 0]], []),
])
def test_invalid_geometry_is_never_encoded_for_blender(vertices, faces):
    with pytest.raises(ValueError):
        example.validate_geometry(vertices, faces)


def test_help_requires_only_standard_library():
    process = subprocess.run([sys.executable, "-S", str(ROOT / "examples" / "mesh_repair_handoff.py"), "--help"],
                             capture_output=True, text=True)
    assert process.returncode == 0
    assert "--accept-needs-review" in process.stdout


def test_existing_output_directory_is_preserved(tmp_path):
    contract = tmp_path / "acceptance.json"
    contract.write_text('{"require_closed":true}')
    out = tmp_path / "out"
    out.mkdir()
    marker = out / "important.txt"
    marker.write_text("untouched")
    with pytest.raises(SystemExit) as exc:
        example.main(["--object", "Part", "--operation", "clean", "--contract", str(contract),
                      "--out", str(out), "--request", "Clean this part"])
    assert exc.value.code == 2
    assert list(out.iterdir()) == [marker]
    assert marker.read_text() == "untouched"


@pytest.mark.parametrize("text", ["{}", "[]", '{"expected_genus":0,"expected_genus":1}', '{"min_thickness":NaN}'])
def test_ambiguous_or_empty_contract_rejected(tmp_path, text):
    path = tmp_path / "contract.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        example.read_contract(path)


# A test-only stdin harness executes the same scripts in Blender's real data
# model. It neither starts nor bypasses the add-on's GUI-only TCP server.
HARNESS = r'''
import bpy, contextlib, io, json, sys
mesh = bpy.data.meshes.new("SourceGeometry")
mesh.from_pydata([(0,0,0),(1,0,0),(0,1,0),(0,0,1)], [],
                [(0,2,1),(0,1,3),(1,2,3),(0,3,2),(0,2,1)])
source = bpy.data.objects.new("Part", mesh)
bpy.context.scene.collection.objects.link(source)
for ob in bpy.context.selected_objects:
    ob.select_set(False)
source.select_set(True)
bpy.context.view_layer.objects.active = source
source.location = (4,5,6)
bpy.context.view_layer.update()
for line in sys.stdin:
    code = json.loads(line)
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            exec(code, {"bpy": bpy})
        reply = {"output": output.getvalue()}
    except Exception as exc:
        reply = {"error": str(exc)}
    print("@@KERNEL_REPLY@@" + json.dumps(reply), flush=True)
'''


class BlenderKernel:
    """Transport substitute only: all mesh inspection/mutation runs in Blender."""

    def __init__(self, executable, script):
        script.write_text(HARNESS)
        self.process = subprocess.Popen([executable, "--background", "--factory-startup", "--disable-autoexec",
            "--python-exit-code", "1", "--python", str(script)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)

    def execute(self, code):
        self.process.stdin.write(json.dumps(code) + "\n")
        self.process.stdin.flush()
        while line := self.process.stdout.readline():
            if line.startswith("@@KERNEL_REPLY@@"):
                value = json.loads(line[len("@@KERNEL_REPLY@@"):])
                return result("Error executing code: " + value["error"] if "error" in value else
                              "Code executed successfully: " + value["output"])
        raise RuntimeError("Blender exited before returning a kernel result")

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name=n) for n in ("execute_blender_code", "look")])

    async def call_tool(self, name, arguments):
        if name == "look":
            return result("No GUI viewport in the background kernel smoke test", error=True)
        validate_code(arguments["code"])
        return self.execute(arguments["code"])

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=10)


@pytest.fixture
def kernel(tmp_path):
    executable = os.environ.get("BLENDER_TEST_EXECUTABLE")
    if not executable:
        pytest.skip("Set BLENDER_TEST_EXECUTABLE for optional real Blender/MCP validation")
    pytest.importorskip("numpy")
    pytest.importorskip("agentic_mesh")
    native = BlenderKernel(executable, tmp_path / "kernel.py")
    try:
        yield native
    finally:
        native.close()


@pytest.mark.parametrize("operation,extra_contract,accept,expected_code", [
    ("clean", {}, False, 3),
    ("clean", {}, True, 0),
    ("clean", {"expected_components": 2}, True, 3),
    ("clean", {"max_surface_distance": 0.001}, False, 3),
    ("clean", {"max_surface_distance": 0.001}, True, 0),
    ("orient", {}, True, 0),
    ("remove_loose_geometry", {}, True, 0),
])
def test_real_mcp_delivery_and_native_copy(kernel, tmp_path, operation, extra_contract, accept, expected_code):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    out = tmp_path / "output"
    out.mkdir()
    if operation != "clean":
        vertices = [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]]
        faces = [[0, 2, 1], [0, 1, 3], [1, 2, 3], [0, 3, 2]]
        if operation == "orient":
            faces[0].reverse()
        else:
            vertices.append([3, 3, 3])
        kernel.execute("data = bpy.data.objects['Part'].data; data.clear_geometry(); "
                       f"data.from_pydata({vertices!r}, [], {faces!r}); data.update()")
    args = SimpleNamespace(object="Part", operation=operation, request="Clean the selected Part, preserving the original",
                           out=out, accept_needs_review=accept)
    contract = {"require_closed": True, "expected_components": 1, "expected_genus": 0, **extra_contract}
    report = {"acceptance": contract}

    async def exercise():
        server = StdioServerParameters(command=sys.executable,
            args=["-m", "agentic_mesh", "mcp", "--workspace", str(out / "workspace")], env={**os.environ})
        before = await example.call_blender(kernel, example.blender_script({"object": "Part"}), args.request)
        async with stdio_client(server) as streams, ClientSession(*streams) as repair:
            await repair.initialize()
            code = await example.handoff(kernel, repair, args, report)
        after = await example.call_blender(kernel, example.blender_script({"object": "Part"}), args.request)
        assert before == after
        return code

    assert asyncio.run(exercise()) == expected_code
    assert report["acceptance"] == contract
    if extra_contract.get("expected_components") == 2:
        assert report["delivery_status"] == "failed"
    elif operation == "clean":
        assert report["delivery_status"] == "needs_review"
    if expected_code == 0:
        assert report["insertion"]["qa"]["triangles"] == 4
        assert report["insertion"]["qa"]["boundary_edges"] == 0
        assert report["insertion"]["review_translation_x"] > 0
        assert report["candidate_only"] == (report["delivery_status"] == "needs_review")
        assert report["candidate_object"].endswith("_REVIEW_COPY") == report["candidate_only"]
        assert "view_error" in report  # No false claim of a GUI image in this test.
    else:
        assert "candidate_object" not in report
        assert not list(out.glob("*copy.npz"))
        assert not list(out.glob("candidate.npz"))


def test_native_snapshot_rejects_unsupported_assets_and_stale_writeback(kernel):
    request = "Clean Part"
    source = asyncio.run(example.call_blender(kernel, example.blender_script({"object": "Part"}), request))
    kernel.execute("bpy.data.objects['Part'].data.uv_layers.new(name='UVMap')")
    with pytest.raises(RuntimeError, match="UVs"):
        asyncio.run(example.call_blender(kernel, example.blender_script({"object": "Part"}), request))
    kernel.execute("bpy.data.objects['Part'].data.uv_layers.remove(bpy.data.objects['Part'].data.uv_layers[0]); bpy.data.objects['Part'].location.x += 1; bpy.context.view_layer.update()")
    payload = {"source": source, "name": "ShouldNotExist", "vertices": source["vertices"],
               "faces": source["faces"][:4], "require_closed": True, "delivery_status": "ready",
               "evidence_id": "test", "report_path": "test.json"}
    with pytest.raises(RuntimeError, match="changed"):
        asyncio.run(example.call_blender(kernel, example.blender_script(payload, insert=True), request))
    assert "False" in example.tool_text(kernel.execute("print('ShouldNotExist' in bpy.data.objects)"))
    kernel.execute("bpy.data.objects['Part'].modifiers.new('Subdivision', 'SUBSURF')")
    with pytest.raises(RuntimeError, match="modifiers"):
        asyncio.run(example.call_blender(kernel, example.blender_script({"object": "Part"}), request))
    kernel.execute("bpy.data.objects['Part'].modifiers.clear(); bpy.ops.object.mode_set(mode='EDIT')")
    with pytest.raises(RuntimeError, match="Object Mode"):
        asyncio.run(example.call_blender(kernel, example.blender_script({"object": "Part"}), request))
    assert "EDIT_MESH" in example.tool_text(kernel.execute("print(bpy.context.mode)"))
