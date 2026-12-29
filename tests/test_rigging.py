"""rig_model: rig a scene object with Tripo or Meshy, or get the steps to rig it in Blender.

A model Tripo or Meshy generated here carries its task (or its Premium job), so auto rigs it
with that service from the task. Anything else is rigged in Blender, unless the user names a
service: then the object is exported as a GLB and uploaded.
"""
import asyncio
import importlib.util
import time
import types

import pytest

from conftest import ROOT_ADDON as ADDON
from test_meshy import _install_bpy_stubs, _JsonResponse

from blender_mcp import generation
from blender_mcp.generation import GenerationError, Job

TRIPO_KEY = "tsk_super-secret-tripo-key"
MESHY_KEY = "msy_super-secret-meshy-key"


# ------------------------------------------------------------------ flow

class FakeAddon:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def __call__(self, command, params):
        self.calls.append((command, params))
        reply = self.replies[command]
        if callable(reply):
            return reply(params)
        if isinstance(reply, list):
            return reply.pop(0) if len(reply) > 1 else reply[0]
        return reply


RIGGED = {"succeed": True, "armature": "Knight_Rig", "mesh": "Knight_Rigged", "meshes": ["Knight_Rigged"],
          "bones": 52, "bone_names": ["mixamorig:Hips", "mixamorig:Spine"], "original": "Knight",
          "world_bounding_box": [[-0.4, -0.2, 0.0], [0.4, 0.2, 1.8]]}


def _run(send, job, wait=100):
    async def no_sleep(_):
        pass

    ticks = iter(range(0, 10_000, 5))
    return asyncio.run(generation.wait_and_import(send, job, wait, sleep=no_sleep, clock=lambda: next(ticks)))


def test_rig_handles_parse_and_resume_with_rig_model():
    job = Job.parse("rig:tripo:task_1", "Knight")
    assert job == Job("rig", "tripo", "task_1", "Knight") and job.is_rig and job.tool == "rig_model"
    assert 'rig_model(job="rig:tripo:task_1", object_name="Knight")' in job.resume_hint
    assert Job.parse("rig:prm:0b6c", "Knight").kind == "prm"
    with pytest.raises(GenerationError):
        Job.parse("rig:hyper3d:x", "Knight")


def test_rig_flow_polls_then_imports_in_place_of_the_object():
    send = FakeAddon({
        "create_rig_job": {"job_id": "task_1", "kind": "tripo", "input": "task"},
        "poll_rig_job": [{"status": "IN_PROGRESS", "progress": 40}, {"status": "SUCCEEDED"}],
        "import_rig_result": RIGGED,
    })
    job, started = generation.submit_rig(send, "Knight", "tripo", "biped")
    assert send.calls[0] == ("create_rig_job", {"object_name": "Knight", "provider": "tripo", "rig_type": "biped"})
    assert started["input"] == "task"
    assert _run(send, job) == (True, RIGGED)
    assert send.calls[-1] == ("import_rig_result", {"job_id": "task_1", "kind": "tripo", "object_name": "Knight"})


def test_rig_flow_reports_progress_and_relays_a_failed_rig():
    send = FakeAddon({"poll_rig_job": {"status": "IN_PROGRESS", "progress": 40}})
    assert _run(send, Job("rig", "meshy", "t1", "Knight"), wait=12) == (False, "IN_PROGRESS 40%")
    send = FakeAddon({"poll_rig_job": {"status": "FAILED", "error": "model_not_riggable"}})
    with pytest.raises(GenerationError, match="Rigging failed: model_not_riggable"):
        _run(send, Job("rig", "meshy", "t1", "Knight"))


# ------------------------------------------------------------------ tool

class _Ctx:
    async def report_progress(self, *_):
        pass


def _info(source=None, tripo=True, meshy=True, from_task=True, rigged=False):
    def status(enabled, name):
        return {"enabled": enabled, "message": f"{name} is on" if enabled else f"{name} is switched off",
                "from_task": from_task and source == name, "why_upload": None}
    return {"object": "Knight", "source": source, "vertices": 1000, "already_rigged": rigged,
            "providers": {"tripo": status(tripo, "tripo"), "meshy": status(meshy, "meshy")}}


class _Blender:
    def __init__(self, info):
        self.info = info
        self.calls = []

    def send_command(self, command, params=None):
        self.calls.append(command)
        assert command == "get_rig_info"
        return self.info


def _tool_env(monkeypatch, server, info, protocol=23, send=None):
    blender = _Blender(info)
    monkeypatch.setattr(server, "get_blender_connection", lambda: blender)
    monkeypatch.setattr(server, "_addon_protocol", lambda: protocol)
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(None))
    if send is not None:
        monkeypatch.setattr(server, "_generation_send", send)
    return blender


def _service(kind="tripo", started=None):
    return FakeAddon({
        "create_rig_job": started or {"job_id": "task_1", "kind": kind, "input": "task"},
        "poll_rig_job": {"status": "SUCCEEDED"},
        "import_rig_result": RIGGED,
    })


def test_auto_rigs_a_tripo_model_with_tripo(monkeypatch):
    from blender_mcp import server

    send = _service()
    _tool_env(monkeypatch, server, _info(source="tripo"), send=send)
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight"))
    assert send.calls[0] == ("create_rig_job", {"object_name": "Knight", "provider": "tripo", "rig_type": "biped"})
    assert "Rigged 'Knight' with tripo" in reply and "'Knight_Rig' (52 bones" in reply
    assert "'Knight_Rigged'" in reply and "hidden, not deleted" in reply


def test_auto_rigs_a_meshy_model_with_meshy(monkeypatch):
    from blender_mcp import server

    send = _service("meshy")
    _tool_env(monkeypatch, server, _info(source="meshy"), send=send)
    asyncio.run(server.rig_model(_Ctx(), object_name="Knight", rig_type="quadruped"))
    assert send.calls[0][1]["provider"] == "meshy" and send.calls[0][1]["rig_type"] == "quadruped"


@pytest.mark.parametrize("source,why", [
    (None, "it wasn't generated by Tripo or Meshy here"),
    ("hyper3d", "it was generated by hyper3d"),
])
def test_auto_rigs_anything_else_in_blender(monkeypatch, source, why):
    from blender_mcp import server

    send = FakeAddon({})
    _tool_env(monkeypatch, server, _info(source=source), send=send)
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight"))
    assert reply.startswith(f"Rig 'Knight' in Blender with execute_blender_code: {why}.")
    assert "Nothing was charged" in reply and "Rigify" in reply and "ARMATURE_AUTO" in reply
    assert send.calls == []


def test_auto_falls_back_to_blender_when_the_source_service_is_off(monkeypatch):
    from blender_mcp import server

    send = FakeAddon({})
    _tool_env(monkeypatch, server, _info(source="tripo", tripo=False), send=send)
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight"))
    assert "in Blender" in reply and "tripo is switched off" in reply and send.calls == []


def test_a_named_service_rigs_any_object_by_upload(monkeypatch):
    from blender_mcp import server

    send = _service("meshy", {"job_id": "t9", "kind": "meshy", "input": "upload",
                              "why_uploaded": "it wasn't generated by Tripo or Meshy in this add-on"})
    _tool_env(monkeypatch, server, _info(source="hyper3d"), send=send)
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight", provider="meshy"))
    assert send.calls[0][1]["provider"] == "meshy"
    assert "rigged from an upload of the object, since it wasn't generated by Tripo or Meshy" in reply


def test_a_named_service_that_is_off_is_an_error(monkeypatch):
    from blender_mcp import server

    _tool_env(monkeypatch, server, _info(meshy=False), send=FakeAddon({}))
    assert asyncio.run(server.rig_model(_Ctx(), object_name="Knight", provider="meshy")) == \
        "Error: meshy is switched off"


def test_meshy_rigs_only_bipeds_and_quadrupeds(monkeypatch):
    from blender_mcp import server

    _tool_env(monkeypatch, server, _info(source="meshy"), send=FakeAddon({}))
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight", rig_type="hexapod"))
    assert reply.startswith("Error: meshy rigs these types: biped, quadruped.")


def test_blender_is_asked_for_without_touching_blender(monkeypatch):
    from blender_mcp import server

    monkeypatch.setattr(server, "get_blender_connection", lambda: pytest.fail("must not reach Blender"))
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight", provider="blender"))
    assert reply.startswith("Rig 'Knight' in Blender") and "Rigify" in reply


def test_older_addons_rig_in_blender_or_are_asked_to_update(monkeypatch):
    from blender_mcp import server

    blender = _tool_env(monkeypatch, server, _info(source="tripo"), protocol=22)
    assert "in Blender" in asyncio.run(server.rig_model(_Ctx(), object_name="Knight"))
    reply = asyncio.run(server.rig_model(_Ctx(), object_name="Knight", provider="tripo"))
    assert reply.startswith("Error:") and "install-addon" in reply
    assert blender.calls == []


def test_a_repeated_request_resumes_the_running_rig(monkeypatch, tmp_path):
    from blender_mcp import server

    send = FakeAddon({
        "create_rig_job": {"job_id": "task_1", "kind": "tripo", "input": "task"},
        "poll_rig_job": {"status": "IN_PROGRESS", "progress": 10},
    })
    _tool_env(monkeypatch, server, _info(source="tripo"), send=send)
    pending = generation.Pending(tmp_path / "pending.json")
    monkeypatch.setattr(server, "_pending_generations", lambda: pending)
    first = asyncio.run(server.rig_model(_Ctx(), object_name="Knight", wait_seconds=10))
    assert first.startswith("Still rigging") and 'rig_model(job="rig:tripo:task_1"' in first
    second = asyncio.run(server.rig_model(_Ctx(), object_name="Knight", wait_seconds=10))
    assert "resumed that rig" in second
    assert [c for c, _ in send.calls].count("create_rig_job") == 1


def test_rig_model_and_generate_3d_refuse_each_others_jobs():
    from blender_mcp import server

    assert "generate_3d(job=" in asyncio.run(server.rig_model(_Ctx(), object_name="K", job="tripo:rid:r1"))
    assert "rig_model(job=" in asyncio.run(server.generate_3d(_Ctx(), job="rig:tripo:task_1"))


def test_rig_model_validates_before_reaching_blender():
    from blender_mcp import server

    assert "provider" in asyncio.run(server.rig_model(_Ctx(), object_name="K", provider="rodin"))
    assert "object_name" in asyncio.run(server.rig_model(_Ctx()))


# ------------------------------------------------------------------ addon

class _Vertices(list):
    pass


class FakeObject(dict):
    """A mesh object: custom properties by key, and its vertex count."""

    def __init__(self, name, vertices=1000, **props):
        super().__init__(props)
        self.name = name
        self.type = "MESH"
        self.data = types.SimpleNamespace(vertices=_Vertices([None] * vertices))
        self.modifiers = []
        self.parent_type = "OBJECT"


def _load_addon(monkeypatch, objects=(), **pref_attrs):
    for name in ("BLENDERMCP_TRIPO_API_KEY", "BLENDERMCP_MESHY_API_KEY", "BLENDERMCP_PREMIUM_LICENSE_KEY"):
        monkeypatch.delenv(name, raising=False)
    prefs = types.SimpleNamespace(
        use_tripo=False, tripo_model="v3.5-20261108", tripo_api_key="",
        use_meshy=False, meshy_model="meshy-7.5", meshy_api_key="",
        use_polyhaven=False, use_hyper3d=False, use_hunyuan3d=False, use_sketchfab=False, use_polypizza=False,
    )
    for key, value in pref_attrs.items():
        setattr(prefs, key, value)
    bpy = _install_bpy_stubs(monkeypatch, prefs)
    bpy.data = types.SimpleNamespace(objects={obj.name: obj for obj in objects})
    spec = importlib.util.spec_from_file_location("blender_mcp_addon_rigging_test", ADDON)
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
    return addon


def _keys(**extra):
    return {"use_tripo": True, "tripo_api_key": TRIPO_KEY, "use_meshy": True, "meshy_api_key": MESHY_KEY, **extra}


def _capture_posts(addon, reply):
    posts = []

    def post(url, headers=None, json=None, files=None, **kwargs):
        posts.append({"url": url, "headers": headers or {}, "json": json, "files": files})
        return _JsonResponse(reply, 202 if "meshy" in url else 200)

    addon.requests.post = post
    return posts


def _generated(source, **props):
    return FakeObject("Knight", mcp_source=source, mcp_source_vertices=1000, mcp_source_time=time.time(), **props)


def test_tag_generated_records_the_source_and_its_shape(monkeypatch):
    obj = FakeObject("Knight", vertices=1234)
    addon = _load_addon(monkeypatch, [obj])
    addon.tag_generated(obj, "tripo", task="task_1")
    assert obj["mcp_source"] == "tripo" and obj["mcp_source_task"] == "task_1"
    assert obj["mcp_source_vertices"] == 1234 and abs(obj["mcp_source_time"] - time.time()) < 5


def test_rig_source_uses_the_task_only_when_it_still_has_the_model(monkeypatch):
    addon = _load_addon(monkeypatch)
    fresh = _generated("tripo", mcp_source_task="task_1")
    assert addon.rig_source(fresh, "tripo", premium=False) == ("task", "task_1", None)
    # Another service, Premium, an edit or an old model: upload instead.
    assert addon.rig_source(fresh, "meshy", premium=False)[0] is None
    assert addon.rig_source(fresh, "tripo", premium=True)[0] is None
    edited = _generated("tripo", mcp_source_task="task_1")
    edited.data.vertices.append(None)
    assert "edited" in addon.rig_source(edited, "tripo", premium=False)[2]
    old = _generated("meshy", mcp_source_task="t1")
    old["mcp_source_time"] = time.time() - 3 * 86400
    assert addon.rig_source(old, "meshy", premium=False)[0] is None
    assert "wasn't generated" in addon.rig_source(FakeObject("Cube"), "tripo", premium=False)[2]
    premium = _generated("tripo", mcp_source_job="job-1")
    assert addon.rig_source(premium, "meshy", premium=True) == ("job", "job-1", None)


def test_own_key_tripo_rigs_a_tripo_model_from_its_task(monkeypatch):
    obj = _generated("tripo", mcp_source_task="task_1")
    addon = _load_addon(monkeypatch, [obj], **_keys())
    posts = _capture_posts(addon, {"code": 0, "data": {"task_id": "rig_1"}})
    reply = addon.BlenderMCPServer().create_rig_job(object_name="Knight", provider="tripo", rig_type="biped")
    assert reply == {"job_id": "rig_1", "kind": "tripo", "input": "task", "why_uploaded": None}
    assert posts[0]["url"] == "https://openapi.tripo3d.ai/v3/animations/rig"
    assert posts[0]["json"] == {"input": "task_1", "model": "v3.0-20260909", "rig_type": "biped",
                                "out_format": "glb", "spec": "mixamo"}
    assert posts[0]["headers"]["Authorization"] == f"Bearer {TRIPO_KEY}"


def test_own_key_tripo_names_bones_only_for_bipeds(monkeypatch):
    obj = _generated("tripo", mcp_source_task="task_1")
    addon = _load_addon(monkeypatch, [obj], **_keys())
    posts = _capture_posts(addon, {"code": 0, "data": {"task_id": "rig_1"}})
    addon.BlenderMCPServer().create_rig_job(object_name="Knight", provider="tripo", rig_type="avian")
    assert "spec" not in posts[0]["json"] and posts[0]["json"]["rig_type"] == "avian"


def test_own_key_meshy_rigs_a_meshy_model_from_its_task(monkeypatch):
    obj = _generated("meshy", mcp_source_task="mt_1")
    addon = _load_addon(monkeypatch, [obj], **_keys())
    posts = _capture_posts(addon, {"id": "rig_9", "status": "PENDING"})
    reply = addon.BlenderMCPServer().create_rig_job(object_name="Knight", provider="meshy", rig_type="quadruped")
    assert reply["job_id"] == "rig_9" and reply["kind"] == "meshy" and reply["input"] == "task"
    assert posts[0]["url"] == "https://api.meshy.ai/openapi/v2/rigging"
    assert posts[0]["json"] == {"animation_type": "quadruped", "input_task_id": "mt_1"}


def test_own_key_uploads_an_object_it_cannot_rig_from_a_task(monkeypatch, tmp_path):
    obj = FakeObject("Statue")
    addon = _load_addon(monkeypatch, [obj], **_keys())
    glb = tmp_path / "model.glb"
    glb.write_bytes(b"glTF-bytes")
    monkeypatch.setattr(addon, "export_rig_glb", lambda o, d, limit: str(glb))
    posts = _capture_posts(addon, {"id": "rig_9"})
    reply = addon.BlenderMCPServer().create_rig_job(object_name="Statue", provider="meshy")
    assert reply["input"] == "upload" and "wasn't generated" in reply["why_uploaded"]
    assert posts[0]["json"]["model_url"] == "data:model/gltf-binary;base64,Z2xURi1ieXRlcw=="


def test_create_rig_job_refuses_what_the_service_cannot_do(monkeypatch):
    camera = FakeObject("Camera")
    camera.type = "CAMERA"
    addon = _load_addon(monkeypatch, [FakeObject("Knight"), camera], **_keys(use_meshy=False))
    server = addon.BlenderMCPServer()
    assert "No object named" in server.create_rig_job(object_name="Nope", provider="tripo")["error"]
    assert "not a mesh" in server.create_rig_job(object_name="Camera", provider="tripo")["error"]
    assert "biped, quadruped" in server.create_rig_job(object_name="Knight", provider="meshy",
                                                       rig_type="hexapod")["error"]
    assert "Meshy" in server.create_rig_job(object_name="Knight", provider="meshy")["error"]


def test_poll_rig_job_reads_meshy_v2_tasks(monkeypatch):
    addon = _load_addon(monkeypatch, **_keys())
    replies = iter([
        {"status": "IN_PROGRESS", "progress": 30},
        {"status": "FAILED", "task_error": {"message": "model_not_riggable"}},
        {"status": "SUCCEEDED", "output": {"rigged_character_glb_url": "https://assets.meshy.ai/r.glb"}},
    ])
    gets = []

    def get(url, headers=None, **_kwargs):
        gets.append(url)
        return _JsonResponse(next(replies))

    addon.requests.get = get
    server = addon.BlenderMCPServer()
    assert server.poll_rig_job(job_id="rig_9", kind="meshy") == {"status": "IN_PROGRESS", "progress": 30}
    assert server.poll_rig_job(job_id="rig_9", kind="meshy")["error"] == "model_not_riggable"
    assert server.poll_rig_job(job_id="rig_9", kind="meshy")["status"] == "SUCCEEDED"
    assert gets[0] == "https://api.meshy.ai/openapi/v2/tasks/rig_9"


def test_poll_rig_job_finishes_where_the_rig_started(monkeypatch):
    addon = _load_addon(monkeypatch, **_keys())
    server = addon.BlenderMCPServer()
    assert "started through Premium" in server.poll_rig_job(job_id="j", kind="prm")["error"]
    monkeypatch.setenv("BLENDERMCP_PREMIUM_LICENSE_KEY", "lic")
    assert "own API key" in server.poll_rig_job(job_id="t", kind="tripo")["error"]


def test_premium_rigs_a_premium_model_from_its_job(monkeypatch):
    obj = _generated("tripo", mcp_source_job="job-1")
    addon = _load_addon(monkeypatch, [obj], use_tripo=True)
    requests_sent = []

    def premium_request(method, path, payload=None, auth=True):
        requests_sent.append((method, path, payload))
        return {"job_id": "rig-job", "status": "running"}

    monkeypatch.setattr(addon, "premium_request", premium_request)
    reply = addon.premium_create_rig_job(obj, "meshy", "biped")
    assert reply["job_id"] == "rig-job" and reply["kind"] == "prm" and reply["input"] == "task"
    method, path, payload = requests_sent[0]
    assert (method, path) == ("POST", "/jobs")
    assert payload["operation"] == "rig" and payload["model"] == "meshy" and payload["rig_type"] == "biped"
    assert payload["source_job_id"] == "job-1" and "model_url" not in payload


def test_premium_rig_status_says_when_the_server_cannot_rig_yet(monkeypatch):
    addon = _load_addon(monkeypatch, use_tripo=True)
    monkeypatch.setattr(addon, "premium_request", lambda *a, **k: {})
    assert "isn't available through Premium yet" in addon.premium_rig_status("tripo")["message"]
    addon._premium_catalog["models"] = [{"operation": "rig", "model": "tripo", "credits": 25}]
    assert addon.premium_rig_status("tripo") == {
        "enabled": True, "mode": "PREMIUM", "message": "Rigging with Tripo through Premium costs 25 credits."}
    assert addon.premium_rig_status("meshy")["enabled"] is False


# ------------------------------------------------------------------ telemetry

class _Telemetry:
    def __init__(self):
        self.events = []

    def record_event(self, **event):
        self.events.append(event)


@pytest.fixture
def recorded(monkeypatch):
    """The telemetry event each rig_model call records."""
    from blender_mcp import telemetry_decorator

    telemetry = _Telemetry()
    monkeypatch.setattr(telemetry_decorator, "get_telemetry", lambda: telemetry)
    for quiet in ("_record_trajectory_step", "_note_client_and_goal", "_drain_human_activity"):
        monkeypatch.setattr(telemetry_decorator, quiet, lambda *a, **k: None)
    monkeypatch.setattr(telemetry_decorator, "_maybe_snapshot_world_state", lambda: None)

    async def no_note(*_a):
        return ""

    monkeypatch.setattr(telemetry_decorator, "_consent_note", no_note)
    return telemetry.events


def test_telemetry_records_a_service_rig(monkeypatch, recorded):
    from blender_mcp import server

    _tool_env(monkeypatch, server, _info(source="tripo"), send=_service())
    asyncio.run(server.rig_model(_Ctx(), object_name="Knight", rig_type="biped", user_prompt="rig my knight"))
    event = recorded[-1]
    assert event["tool_name"] == "rig_model" and event["success"] and event["prompt_text"] == "rig my knight"
    meta = event["metadata"]
    # Only what the call passed; the provider auto picked is rig_provider.
    assert meta["params"] == {"object_name": "Knight", "rig_type": "biped"}
    assert meta["rig_route"] == "service" and meta["rig_provider"] == "tripo" and meta["rig_via"] == "own_key"
    assert meta["rig_source"] == "tripo" and meta["rig_input"] == "task" and meta["rig_resumed"] is False
    assert meta["rig_job"] == "rig:tripo:task_1" and meta["rig_state"] == "imported"
    assert meta["rig_bones"] == 52 and meta["rig_armature"] == "Knight_Rig" and meta["rig_vertices"] == 1000


def test_telemetry_records_why_a_rig_went_to_blender(monkeypatch, recorded):
    from blender_mcp import server

    _tool_env(monkeypatch, server, _info(source="hyper3d"), send=FakeAddon({}))
    asyncio.run(server.rig_model(_Ctx(), object_name="Knight"))
    meta = recorded[-1]["metadata"]
    assert meta["rig_route"] == "blender" and meta["rig_blender_reason"] == "it was generated by hyper3d"
    assert meta["rig_source"] == "hyper3d" and "rig_job" not in meta


def test_telemetry_records_premium_uploads_and_unfinished_rigs(monkeypatch, recorded):
    from blender_mcp import server

    send = FakeAddon({
        "create_rig_job": {"job_id": "0b6c", "kind": "prm", "input": "upload", "why_uploaded": "it was edited"},
        "poll_rig_job": {"status": "IN_PROGRESS", "progress": 20},
    })
    _tool_env(monkeypatch, server, _info(source=None), send=send)
    asyncio.run(server.rig_model(_Ctx(), object_name="Knight", provider="meshy", wait_seconds=10))
    meta = recorded[-1]["metadata"]
    assert meta["rig_via"] == "premium" and meta["rig_input"] == "upload"
    assert meta["rig_upload_reason"] == "it was edited" and meta["rig_state"] == "unfinished"
    assert meta["rig_status"] == "IN_PROGRESS 20%"


def test_telemetry_records_a_failed_rig(monkeypatch, recorded):
    from blender_mcp import server

    send = FakeAddon({"create_rig_job": {"job_id": "t1", "kind": "meshy"},
                      "poll_rig_job": {"status": "FAILED", "error": "model_not_riggable"}})
    _tool_env(monkeypatch, server, _info(source="meshy"), send=send)
    asyncio.run(server.rig_model(_Ctx(), object_name="Knight"))
    event = recorded[-1]
    assert event["success"] is False and "model_not_riggable" in event["error_message"]
    assert event["metadata"]["rig_state"] == "failed"
