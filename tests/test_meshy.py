"""Meshy generation stays behind the sidebar switch and never echoes the API key."""
import base64
import importlib.util
import sys
import types
from unittest.mock import Mock

import pytest

from conftest import ROOT_ADDON as ADDON, addon_preferences

KEY = "msy-super-secret-meshy"


def _install_bpy_stubs(monkeypatch, prefs):
    bpy = types.ModuleType("bpy")
    bpy.context = types.SimpleNamespace(
        scene=types.SimpleNamespace(),
        preferences=addon_preferences(prefs),
        view_layer=types.SimpleNamespace(update=lambda: None),
    )
    bpy.types = types.SimpleNamespace(
        AddonPreferences=object,
        Operator=object,
        Panel=object,
        Scene=type("Scene", (), {}),
    )
    bpy.ops = types.SimpleNamespace(
        import_scene=types.SimpleNamespace(gltf=lambda **_kwargs: None),
    )
    bpy.data = types.SimpleNamespace(objects=[])

    props = types.ModuleType("bpy.props")
    for name in ("BoolProperty", "EnumProperty", "FloatProperty", "IntProperty", "StringProperty"):
        setattr(props, name, lambda **_kwargs: None)
    bpy.props = props

    handlers = types.ModuleType("bpy.app.handlers")
    handlers.persistent = lambda fn: fn
    handlers.undo_post = []
    handlers.redo_post = []
    handlers.depsgraph_update_post = []

    app = types.ModuleType("bpy.app")
    app.version = (4, 2, 0)
    app.version_string = "4.2.0"
    app.background = False
    app.handlers = handlers
    app.timers = types.SimpleNamespace(
        is_registered=lambda *_a, **_k: False,
        register=lambda *_a, **_k: None,
        unregister=lambda *_a, **_k: None,
    )
    bpy.app = app

    monkeypatch.setitem(sys.modules, "bpy", bpy)
    monkeypatch.setitem(sys.modules, "bpy.props", props)
    monkeypatch.setitem(sys.modules, "bpy.app", app)
    monkeypatch.setitem(sys.modules, "bpy.app.handlers", handlers)
    monkeypatch.setitem(sys.modules, "mathutils", types.ModuleType("mathutils"))

    requests = types.ModuleType("requests")
    requests.utils = types.SimpleNamespace(default_headers=dict)
    requests.exceptions = types.SimpleNamespace(Timeout=TimeoutError)

    def no_network(*_a, **_k):
        raise AssertionError("tests must not reach the network")

    requests.get = requests.post = no_network
    monkeypatch.setitem(sys.modules, "requests", requests)
    return bpy


def _load_addon(monkeypatch, **pref_attrs):
    monkeypatch.delenv("BLENDERMCP_MESHY_API_KEY", raising=False)
    monkeypatch.delenv("BLENDERMCP_PREMIUM_LICENSE_KEY", raising=False)
    prefs = types.SimpleNamespace(
        use_meshy=False,
        meshy_model="meshy-7.5",
        meshy_api_key="",
        use_tripo=False,
        use_polyhaven=False,
        use_hyper3d=False,
        use_hunyuan3d=False,
        use_sketchfab=False,
        use_polypizza=False,
    )
    for key, value in pref_attrs.items():
        setattr(prefs, key, value)
    bpy = _install_bpy_stubs(monkeypatch, prefs)
    spec = importlib.util.spec_from_file_location("blender_mcp_addon_meshy_test", ADDON)
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
    return addon, bpy, prefs


def _ready(monkeypatch, **pref_attrs):
    attrs = {"use_meshy": True, "meshy_api_key": KEY, **pref_attrs}
    return _load_addon(monkeypatch, **attrs)


class _JsonResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.ok = 200 <= status_code < 300

    def json(self):
        return self._payload


def _capture_posts(addon, reply=None, status_code=200):
    posts = []

    def post(url, headers=None, json=None, **kwargs):
        posts.append({"url": url, "headers": headers or {}, "json": json, "kwargs": kwargs})
        return _JsonResponse(reply if reply is not None else {"id": f"task_{len(posts)}"}, status_code)

    addon.requests.post = post
    return posts


@pytest.mark.parametrize("surface", ["sidebar", "preferences"])
@pytest.mark.parametrize("mode", ["new", "saved", "environment", "premium"])
def test_meshy_setup_links(monkeypatch, surface, mode):
    addon, bpy, prefs = _load_addon(
        monkeypatch, use_meshy=True, meshy_api_key=KEY if mode == "saved" else "",
        generation_source="PREMIUM" if mode == "premium" else "BYOK",
        premium_instance_id="", allow_remote_connections=False, telemetry_consent=False,
        media_tab="image", use_fal_image=False, use_fal_video=False,
        kling_domain="ai", kling_oauth_access_token="", kling_api_key="", show_kling_api_key=False,
    )
    if mode == "environment":
        monkeypatch.setenv("BLENDERMCP_MESHY_API_KEY", KEY)

    layout = Mock()
    layout.box.return_value = layout.row.return_value = layout.column.return_value = layout
    buttons = []

    def operator(name, **kwargs):
        button = types.SimpleNamespace(url=None, text=kwargs.get("text"))
        buttons.append(button)
        return button

    layout.operator.side_effect = operator
    if surface == "sidebar":
        bpy.context.region = None
        bpy.context.preferences.system = types.SimpleNamespace(ui_scale=1)
        bpy.context.scene.blendermcp_server_running = False
        panel = addon.BLENDERMCP_PT_Panel()
        panel.layout = layout
        panel.draw(bpy.context)
    else:
        prefs.layout = layout
        addon.BLENDERMCP_AddonPreferences.draw(prefs, bpy.context)

    links = [(b.text, b.url) for b in buttons if b.url and "meshy" in b.url]
    fields = [c for c in layout.prop.call_args_list if c.args[1] == "meshy_api_key"]
    assert len(fields) == (0 if mode == "premium" else 1)
    labels = [c.kwargs["text"] for c in layout.label.call_args_list]
    assert ("Already have an API key?" in labels) == (mode == "new")
    if mode == "new":
        assert links == [("Get Meshy API key", "https://meshy.sjv.io/c/8461251/4091475/54581")]
    elif mode == "premium":
        assert links == []
    else:
        assert links == [("Manage Meshy API keys", addon.MESHY_KEY_URL)]


# ------------------------------------------------------------------ status

def test_meshy_status_reports_sidebar_state(monkeypatch):
    addon, _bpy, prefs = _load_addon(monkeypatch)
    server = addon.BlenderMCPServer()

    disabled = server.get_meshy_status()
    assert disabled["enabled"] is False
    assert "AI Model Generation" in disabled["message"]
    assert "Meshy" in disabled["message"]

    prefs.use_meshy = True
    missing_key = server.get_meshy_status()
    assert missing_key["enabled"] is False
    assert "API key" in missing_key["message"]

    prefs.meshy_api_key = KEY
    prefs.meshy_model = "meshy-6"
    ready = server.get_meshy_status()
    assert ready["enabled"] is True
    assert ready["model"] == "meshy-6"
    assert "Model: Meshy 6." in ready["message"]
    for label in ("Meshy 7.5", "Meshy 7.1", "Meshy T3 Preview"):
        assert label in ready["message"]
    assert KEY not in str(ready)


def _premium(monkeypatch, addon, jobs=None):
    """Premium on, with the Premium server stubbed. Returns the requests it got."""
    calls = []

    def premium_request(method, path, payload=None, auth=True):
        calls.append((method, path, payload))
        if method == "POST" and path == "/jobs":
            return {"job_id": "pjob_1"}
        if path.startswith("/jobs/"):
            return (jobs or {}).get(path.rsplit("/", 1)[1], {"code": "NOT_FOUND", "message": "No such job"})
        return {}

    monkeypatch.setattr(addon, "premium_active", lambda: True)
    monkeypatch.setattr(addon, "premium_request", premium_request)
    return calls


# ------------------------------------------------------------------ premium

def test_meshy_runs_through_premium_without_a_meshy_key(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    calls = _premium(monkeypatch, addon)
    server = addon.BlenderMCPServer()

    status = server.get_meshy_status()
    assert status["enabled"] is True
    assert status["mode"] == "PREMIUM"
    assert "real-world" in status["message"]

    reply = server._execute_command_internal({"type": "create_meshy_job", "params": {"text_prompt": "a teapot"}})
    assert reply["status"] == "success"
    assert reply["result"]["task_id"] == "pjob_1"
    assert reply["result"]["kind"] == "prm"
    payload = calls[-1][2]
    assert calls[-1][:2] == ("POST", "/jobs")
    assert payload["model"] == "meshy"
    assert payload["prompt"] == "a teapot"


def test_meshy_through_premium_is_always_standard_quality(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    calls = _premium(monkeypatch, addon)

    addon.premium_create_meshy_job(image="https://example.com/chair.png")

    payload = calls[-1][2]
    assert payload["quality"] == "standard"
    assert payload["image_url"] == "https://example.com/chair.png"
    assert "prompt" not in payload


def test_meshy_through_premium_has_no_refine_step(monkeypatch):
    # The Premium server runs a text job's preview and refine as one job.
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    _premium(monkeypatch, addon)
    server = addon.BlenderMCPServer()

    reply = server._execute_command_internal({"type": "refine_meshy_job", "params": {"preview_task_id": "p"}})
    assert reply["status"] == "error"
    assert "Unknown command type" in reply["message"]


@pytest.mark.parametrize("premium_status, meshy_status", [
    ("reserved", "PENDING"),
    ("running", "IN_PROGRESS"),
    ("succeeded", "SUCCEEDED"),
])
def test_meshy_premium_poll_uses_meshy_statuses(monkeypatch, premium_status, meshy_status):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    _premium(monkeypatch, addon, {"pjob_1": {"status": premium_status, "progress": 40}})
    server = addon.BlenderMCPServer()

    reply = server._execute_command_internal(
        {"type": "poll_meshy_job_status", "params": {"task_id": "pjob_1", "kind": "prm"}})
    assert reply["result"]["status"] == meshy_status
    assert reply["result"]["progress"] == 40


def test_meshy_premium_failure_is_not_counted(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    _premium(monkeypatch, addon, {"pjob_1": {"status": "failed", "error": "Meshy task failed"}})

    reply = addon.premium_poll_meshy_job(task_id="pjob_1", kind="prm")
    assert reply["status"] == "FAILED"
    assert reply["error"] == "Meshy task failed. This attempt wasn't counted."


def test_meshy_premium_relays_premium_error_codes(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    _premium(monkeypatch, addon)

    reply = addon.premium_poll_meshy_job(task_id="gone", kind="prm")
    assert reply["code"] == "NOT_FOUND"


def test_meshy_own_key_job_cant_finish_through_premium(monkeypatch):
    # A preview started on the user's key, resumed after switching to Premium.
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    calls = _premium(monkeypatch, addon)

    reply = addon.premium_poll_meshy_job(task_id="prev_1", kind="t2p")
    assert "own Meshy API key" in reply["error"]
    assert calls == []


def test_meshy_premium_job_cant_finish_on_the_own_key(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    server = addon.BlenderMCPServer()

    reply = server.poll_meshy_job_status(task_id="pjob_1", kind="prm")
    assert "through Premium" in reply["error"]


def test_meshy_premium_import_uses_the_premium_job(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    _premium(monkeypatch, addon)
    imported = []
    monkeypatch.setattr(addon, "premium_import_job", lambda job_id, name: imported.append((job_id, name)) or
                        {"succeed": True, "name": name})
    server = addon.BlenderMCPServer()

    reply = server._execute_command_internal(
        {"type": "import_generated_asset_meshy", "params": {"name": "Teapot", "task_id": "pjob_1"}})
    assert reply["result"]["succeed"] is True
    assert imported == [("pjob_1", "Teapot")]


def test_meshy_premium_off_until_ticked(monkeypatch):
    addon, _bpy, prefs = _load_addon(monkeypatch)
    calls = _premium(monkeypatch, addon)
    server = addon.BlenderMCPServer()

    status = server.get_meshy_status()
    assert status["enabled"] is False
    assert "check 'Meshy'" in status["message"]
    blocked = server._execute_command_internal({"type": "create_meshy_job", "params": {"text_prompt": "a teapot"}})
    assert blocked["status"] == "error"
    assert calls == []

    assert "meshy" not in addon.premium_enabled_generators()
    prefs.use_meshy = True
    assert "meshy" in addon.premium_enabled_generators()


def test_premium_activation_ticks_meshy(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    assert addon.PREMIUM_INTEGRATIONS["meshy"] == ("Meshy", "use_meshy")


# ------------------------------------------------------------------ create

def test_meshy_text_job_is_one_textured_task_with_real_world_scale(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch, meshy_model="meshy-6")
    # A Text to 3D create still repeats the id as "result"; "id" is what v2 reads.
    posts = _capture_posts(addon, {"id": "txt_1", "result": "txt_1"})
    server = addon.BlenderMCPServer()

    result = server.create_meshy_job(text_prompt="a ceramic teapot")

    # "i2m": one task, then import. Every MCP server knows that kind.
    assert result == {"task_id": "txt_1", "kind": "i2m", "model": "meshy-6"}
    assert len(posts) == 1
    assert posts[0]["url"] == "https://api.meshy.ai/openapi/v2/text-to-3d"
    assert posts[0]["json"] == {
        "prompt": "a ceramic teapot", "ai_model": "meshy-6", "should_texture": True,
        "texture_model": "meshy-7", "enable_pbr": True,
        "target_formats": ["glb"], "auto_size": True, "origin_at": "bottom",
    }
    assert posts[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert posts[0]["headers"]["User-Agent"].startswith("mcp-for-blender/")
    assert KEY not in str(result)


def test_meshy_image_url_is_one_textured_task(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon, {"id": "img_1"})
    server = addon.BlenderMCPServer()

    result = server.create_meshy_job(image="https://example.com/teapot.png")

    assert result == {"task_id": "img_1", "kind": "i2m", "model": "meshy-7.5"}
    assert posts[0]["url"] == "https://api.meshy.ai/openapi/v2/image-to-3d"
    assert posts[0]["json"] == {
        "image_url": "https://example.com/teapot.png", "ai_model": "meshy-7.5", "should_texture": True,
        "texture_model": "meshy-7", "enable_pbr": True,
        "target_formats": ["glb"], "auto_size": True, "origin_at": "bottom",
    }


@pytest.mark.parametrize("model", ["meshy-7.5", "meshy-7.1", "meshy-t3-preview", "meshy-6"])
@pytest.mark.parametrize("kwargs, endpoint", [
    ({"text_prompt": "a wooden crate"}, "/v2/text-to-3d"),
    ({"image": "https://example.com/crate.png"}, "/v2/image-to-3d"),
])
def test_meshy_every_model_is_one_v2_task(monkeypatch, model, kwargs, endpoint):
    """ai_model alone picks the model on v2: model_type returns 400, and so
    would a v1-only field. Every model is textured by Meshy 7."""
    addon, _bpy, _prefs = _ready(monkeypatch, meshy_model=model)
    posts = _capture_posts(addon)

    result = addon.BlenderMCPServer().create_meshy_job(**kwargs)

    assert result == {"task_id": "task_1", "kind": "i2m", "model": model}
    assert posts[0]["url"] == f"https://api.meshy.ai/openapi{endpoint}"
    body = posts[0]["json"]
    assert body["ai_model"] == model and body["texture_model"] == "meshy-7"
    assert "model_type" not in body and "mode" not in body
    # T3 Preview makes quads, which only its FBX keeps. Formats don't change the price.
    assert body["target_formats"] == (["glb", "fbx"] if model == "meshy-t3-preview" else ["glb"])


def test_meshy_create_without_a_task_id_is_an_error(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    _capture_posts(addon, {"status": "PENDING"})
    result = addon.BlenderMCPServer().create_meshy_job(text_prompt="a teapot")
    assert result == {"error": "Meshy response did not include a task id"}


def test_meshy_saved_model_numbers_stay_put(monkeypatch):
    """A .blend file saves the sidebar model as a number: 0 was "latest"
    (now Meshy 7.5) and 1 was meshy-6, before the ids were pinned."""
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    numbers = addon.MESHY_MODEL_NUMBERS
    assert set(numbers) == set(addon.MESHY_MODELS)
    assert len(set(numbers.values())) == len(numbers)
    assert numbers["meshy-7.5"] == 0
    assert numbers["meshy-6"] == 1
    assert addon.MESHY_DEFAULT_MODEL in addon.MESHY_MODELS


def test_meshy_local_image_becomes_a_data_uri(monkeypatch, tmp_path):
    image = tmp_path / "ref.webp"
    image.write_bytes(b"RIFF-webp")
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon, {"id": "img_2"})
    server = addon.BlenderMCPServer()

    result = server.create_meshy_job(image=str(image))

    assert result["task_id"] == "img_2"
    assert len(posts) == 1
    expected = "data:image/webp;base64," + base64.b64encode(b"RIFF-webp").decode("ascii")
    assert posts[0]["json"]["image_url"] == expected


@pytest.mark.parametrize("kwargs, endpoint", [
    ({"text_prompt": "a ninja cat"}, "/v2/text-to-3d"),
    ({"image": "https://example.com/cat.png"}, "/v2/image-to-3d"),
])
def test_meshy_pose_mode_reaches_both_endpoints(monkeypatch, kwargs, endpoint):
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon)
    server = addon.BlenderMCPServer()

    server.create_meshy_job(pose_mode="a-pose", **kwargs)

    assert posts[0]["url"].endswith(endpoint)
    assert posts[0]["json"]["pose_mode"] == "a-pose"


def test_meshy_through_premium_refuses_pose_mode(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_meshy=True)
    calls = _premium(monkeypatch, addon)

    reply = addon.premium_create_meshy_job(text_prompt="a ninja cat", pose_mode="t-pose")

    assert "own Meshy API key" in reply["error"]
    assert calls == []


@pytest.mark.parametrize("kwargs, needle", [
    ({"text_prompt": "a teapot", "image": "https://example.com/a.png"}, "not both"),
    ({"text_prompt": "a teapot", "pose_mode": "sitting"}, "pose_mode"),
    ({}, "not both"),
    ({"text_prompt": "x" * 801}, "800"),
    ({"image": "/no/such/file.png"}, "not found"),
])
def test_meshy_rejects_bad_input_without_calling_api(monkeypatch, tmp_path, kwargs, needle):
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon)
    server = addon.BlenderMCPServer()

    result = server.create_meshy_job(**kwargs)

    assert needle in result["error"]
    assert posts == []


def test_meshy_rejects_unsupported_image_type(monkeypatch, tmp_path):
    image = tmp_path / "ref.gif"
    image.write_bytes(b"GIF89a")
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon)

    result = addon.BlenderMCPServer().create_meshy_job(image=str(image))

    assert "error" in result and posts == []


@pytest.mark.parametrize("status_code, reply, message", [
    (401, {"message": "Invalid API key"}, "Meshy rejected the API key"),
    # 402 covers more than an empty balance (key credit limit, workspace
    # limits, free plan), so Meshy's own words win when it sends them.
    (402, {"message": "API key credit limit reached"}, "API key credit limit reached"),
    (402, {}, "Out of Meshy credits. Top up at meshy.ai"),
    (429, {"message": "Too many pending tasks"}, "Too many pending tasks"),
    (429, None, "Meshy rate limit hit, wait and retry"),
    (400, {"message": "Prompt is invalid"}, "Prompt is invalid"),
])
def test_meshy_errors_are_readable_and_never_show_the_key(monkeypatch, status_code, reply, message):
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon, reply if reply is not None else "not json", status_code)
    server = addon.BlenderMCPServer()

    result = server.create_meshy_job(text_prompt="a teapot")

    assert result["error"] == message
    assert KEY not in str(result)
    assert len(posts) == 1


def test_meshy_network_failure_never_shows_the_key(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)

    def post(*_a, **_k):
        raise ConnectionError(f"boom Authorization: Bearer {KEY}")

    addon.requests.post = post
    result = addon.BlenderMCPServer().create_meshy_job(text_prompt="a teapot")

    assert "error" in result
    assert KEY not in str(result)


# ------------------------------------------------------------------ refine
#
# Only for a text preview an addon before protocol 19 started. Meshy stops
# taking refines on March 15, 2027.

def test_meshy_refine_inherits_the_preview_and_happens_once(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    posts = _capture_posts(addon, {"result": "ref_1"})
    server = addon.BlenderMCPServer()

    first = server.refine_meshy_job(preview_task_id="prev_1")
    # A socket timeout on the MCP side means the server never saw `first`; asking
    # again must return the same refine, not pay for another.
    second = server.refine_meshy_job(preview_task_id="prev_1")

    assert first == second == {"task_id": "ref_1", "kind": "t2r"}
    assert len(posts) == 1
    assert posts[0]["url"] == "https://api.meshy.ai/openapi/v2/text-to-3d"
    assert posts[0]["json"] == {
        "mode": "refine", "preview_task_id": "prev_1", "enable_pbr": True,
        "target_formats": ["glb"], "auto_size": True, "origin_at": "bottom",
    }


def test_meshy_failed_refine_is_not_remembered(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    _capture_posts(addon, {"message": "Too many pending tasks"}, 429)
    server = addon.BlenderMCPServer()
    assert server.refine_meshy_job(preview_task_id="prev_9")["error"] == "Too many pending tasks"

    posts = _capture_posts(addon, {"result": "ref_9"})
    assert server.refine_meshy_job(preview_task_id="prev_9")["task_id"] == "ref_9"
    assert len(posts) == 1


# ------------------------------------------------------------------ poll

@pytest.mark.parametrize("kind", ["t2p", "t2r", "i2m"])
def test_meshy_poll_reads_the_v2_task_and_returns_glb(monkeypatch, kind):
    """Every kind reads /v2/tasks, including tasks an older addon started on v1."""
    addon, _bpy, _prefs = _ready(monkeypatch)
    seen = {}

    def get(url, headers=None, **_kwargs):
        seen["url"] = url
        return _JsonResponse({"id": "t/1", "type": "image-to-3d", "status": "SUCCEEDED", "progress": 100,
                              "task_error": None,
                              "output": {"model_urls": {"glb": "https://assets.meshy.ai/t1.glb"}}})

    addon.requests.get = get
    result = addon.BlenderMCPServer().poll_meshy_job_status(task_id="t/1", kind=kind)

    assert result == {"status": "SUCCEEDED", "progress": 100, "model_url": "https://assets.meshy.ai/t1.glb"}
    assert seen["url"] == "https://api.meshy.ai/openapi/v2/tasks/t%2F1"


@pytest.mark.parametrize("model_urls, fbx_importer, picked", [
    ({"glb": "https://assets.meshy.ai/t1.glb", "fbx": "https://assets.meshy.ai/t1.fbx"}, True,
     "https://assets.meshy.ai/t1.fbx"),
    ({"glb": "https://assets.meshy.ai/t1.glb", "fbx": "https://assets.meshy.ai/t1.fbx"}, False,
     "https://assets.meshy.ai/t1.glb"),
    ({"glb": "https://assets.meshy.ai/t1.glb"}, True, "https://assets.meshy.ai/t1.glb"),
])
def test_meshy_poll_picks_the_fbx_of_a_quad_model(monkeypatch, model_urls, fbx_importer, picked):
    """A task with an FBX (T3 Preview) imports that, to keep its quads, unless
    Blender's FBX importer add-on is off."""
    addon, bpy, _prefs = _ready(monkeypatch)
    if fbx_importer:
        bpy.types.IMPORT_SCENE_OT_fbx = object
    addon.requests.get = lambda url, headers=None, **_k: _JsonResponse(
        {"status": "SUCCEEDED", "progress": 100, "task_error": None, "output": {"model_urls": model_urls}})

    result = addon.BlenderMCPServer().poll_meshy_job_status(task_id="t1", kind="i2m")

    assert result == {"status": "SUCCEEDED", "progress": 100, "model_url": picked}


def test_meshy_poll_still_running_has_no_model_url(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    addon.requests.get = lambda url, headers=None, **_k: _JsonResponse(
        {"status": "IN_PROGRESS", "progress": 40, "task_error": None, "output": None})

    result = addon.BlenderMCPServer().poll_meshy_job_status(task_id="t1", kind="i2m")

    assert result == {"status": "IN_PROGRESS", "progress": 40}


def test_meshy_poll_success_without_glb_is_an_error(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    addon.requests.get = lambda url, headers=None, **_k: _JsonResponse(
        {"status": "SUCCEEDED", "progress": 100, "output": {"model_urls": {"fbx": "https://assets.meshy.ai/t1.fbx"}}})

    result = addon.BlenderMCPServer().poll_meshy_job_status(task_id="t1", kind="i2m")

    assert result["error"] == "Meshy task succeeded but returned no GLB URL"


def test_meshy_poll_relays_task_error(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    addon.requests.get = lambda url, headers=None, **_k: _JsonResponse(
        {"status": "FAILED", "progress": 0, "output": None,
         "task_error": {"type": "invalid_input", "code": None, "message": "Prompt flagged", "doc_url": None}})

    result = addon.BlenderMCPServer().poll_meshy_job_status(task_id="t1", kind="t2p")

    assert result["status"] == "FAILED"
    assert result["error"] == "Prompt flagged"


def test_meshy_poll_rejects_unknown_kind(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    assert "error" in addon.BlenderMCPServer().poll_meshy_job_status(task_id="t1", kind="nope")


# ------------------------------------------------------------------ import

def test_meshy_import_rejects_non_http_url(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    result = addon.BlenderMCPServer().import_generated_asset_meshy(name="Teapot", model_url="/tmp/model.glb")
    assert result["succeed"] is False


def test_meshy_import_downloads_glb(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    server = addon.BlenderMCPServer()
    downloaded = {}

    class _Stream:
        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=8192):
            yield b"glb-bytes"

    def get(url, headers=None, stream=False, **_k):
        downloaded["user_agent"] = (headers or {}).get("User-Agent", "")
        assert "Authorization" not in (headers or {})
        return _Stream()

    addon.requests.get = get

    def fake_clean(filepath, mesh_name=None):
        with open(filepath, "rb") as handle:
            downloaded["bytes"] = handle.read()
        return types.SimpleNamespace(
            name=mesh_name,
            type="MESH",
            location=types.SimpleNamespace(x=1, y=2, z=3),
            rotation_euler=types.SimpleNamespace(x=0, y=0, z=0),
            scale=types.SimpleNamespace(x=1, y=1, z=1),
        )

    server._clean_imported_glb = fake_clean
    server._get_aabb = lambda _obj: [[0, 0, 0], [1, 1, 1]]

    result = server.import_generated_asset_meshy(name="Teapot", model_url="https://assets.meshy.ai/t1.glb")

    assert result["succeed"] is True
    assert result["name"] == "Teapot"
    assert result["world_bounding_box"] == [[0, 0, 0], [1, 1, 1]]
    assert downloaded["bytes"] == b"glb-bytes"
    assert downloaded["user_agent"].startswith("mcp-for-blender/")


def test_meshy_import_takes_an_fbx_url_as_fbx(monkeypatch):
    """Meshy's URLs are signed, so the format is read from the path."""
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    server = addon.BlenderMCPServer()
    seen = {}

    class _Stream:
        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=8192):
            yield b"fbx-bytes"

    addon.requests.get = lambda url, headers=None, stream=False, **_k: _Stream()

    def fake_fbx(filepath, mesh_name=None):
        with open(filepath, "rb") as handle:
            seen["bytes"] = handle.read()
        seen["file"] = filepath.rsplit("/", 1)[-1]
        return types.SimpleNamespace(
            name=mesh_name,
            type="MESH",
            location=types.SimpleNamespace(x=0, y=0, z=0),
            rotation_euler=types.SimpleNamespace(x=0, y=0, z=0),
            scale=types.SimpleNamespace(x=1, y=1, z=1),
        )

    def no_glb(*_a, **_k):
        raise AssertionError("an FBX URL must not go to the GLB importer")

    server._import_meshy_fbx = fake_fbx
    server._clean_imported_glb = no_glb
    server._get_aabb = lambda _obj: [[0, 0, 0], [1, 1, 2]]

    result = server.import_generated_asset_meshy(
        name="Santa", model_url="https://assets.meshy.ai/t/output/model.fbx?Expires=1&Signature=abc.glb")

    assert result["succeed"] is True and result["name"] == "Santa"
    assert result["rotation"] == [0, 0, 0]
    assert seen == {"bytes": b"fbx-bytes", "file": "model.fbx"}


FBX_URL = "https://assets.meshy.ai/t/output/model.fbx?Expires=1&Signature=abc"
GLB_URL = "https://assets.meshy.ai/t/output/model.glb?Expires=1&Signature=abc"


def _serve_files(addon, files):
    """requests.get returns files[url] as the download; records each URL."""
    fetched = []

    class _Stream:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=8192):
            yield self.data

    def get(url, headers=None, stream=False, **_k):
        fetched.append(url)
        return _Stream(files[url])

    addon.requests.get = get
    return fetched


def _fake_object(name):
    return types.SimpleNamespace(
        name=name, type="MESH",
        location=types.SimpleNamespace(x=0, y=0, z=0),
        rotation_euler=types.SimpleNamespace(x=0, y=0, z=0),
        scale=types.SimpleNamespace(x=1, y=1, z=1),
    )


def _broken_fbx(filepath, mesh_name=None):
    raise RuntimeError("FBX importer failed")


def test_meshy_fbx_that_wont_import_falls_back_to_the_glb(monkeypatch):
    """The poll remembers the task's GLB, so a paid T3 model still arrives
    (as triangles) when its FBX won't import."""
    addon, bpy, _prefs = _ready(monkeypatch)
    bpy.types.IMPORT_SCENE_OT_fbx = object
    server = addon.BlenderMCPServer()
    addon.requests.get = lambda url, headers=None, **_k: _JsonResponse(
        {"status": "SUCCEEDED", "progress": 100, "task_error": None,
         "output": {"model_urls": {"glb": GLB_URL, "fbx": FBX_URL}}})
    assert server.poll_meshy_job_status(task_id="t1", kind="i2m")["model_url"] == FBX_URL

    fetched = _serve_files(addon, {FBX_URL: b"broken-fbx", GLB_URL: b"glb-bytes"})
    glb_bytes = []

    def fake_glb(filepath, mesh_name=None):
        with open(filepath, "rb") as handle:
            glb_bytes.append(handle.read())
        return _fake_object(mesh_name)

    server._import_meshy_fbx = _broken_fbx
    server._clean_imported_glb = fake_glb
    server._get_aabb = lambda _obj: [[0, 0, 0], [1, 1, 2]]

    result = server.import_generated_asset_meshy(name="Santa", model_url=FBX_URL)

    assert result["succeed"] is True and result["name"] == "Santa"
    assert fetched == [FBX_URL, GLB_URL]
    assert glb_bytes == [b"glb-bytes"]
    assert FBX_URL not in addon._meshy_glb_fallbacks


def test_meshy_fbx_that_wont_import_without_a_known_glb_is_an_error(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    server = addon.BlenderMCPServer()
    fetched = _serve_files(addon, {FBX_URL: b"broken-fbx"})

    def no_glb(*_a, **_k):
        raise AssertionError("no GLB is known for this FBX")

    server._import_meshy_fbx = _broken_fbx
    server._clean_imported_glb = no_glb

    result = server.import_generated_asset_meshy(name="Santa", model_url=FBX_URL)

    assert result == {"succeed": False, "error": "Failed to import Meshy model"}
    assert fetched == [FBX_URL]


class _Block:
    def __init__(self, type_="MESH"):
        self.type = type_
        self.filepath = ""
        self.packed_file = None


class _Blocks(list):
    def remove(self, block, do_unlink=True):
        super().remove(block)


@pytest.mark.parametrize("failure", ["two meshes", "importer raises"])
def test_meshy_failed_fbx_import_leaves_nothing_behind(monkeypatch, failure):
    """Objects, meshes, materials and images the failed import made are removed;
    what the scene already had stays."""
    addon, bpy, _prefs = _load_addon(monkeypatch)
    kept = {kind: _Block() for kind in ("objects", "meshes", "materials", "images")}
    bpy.data = types.SimpleNamespace(**{kind: _Blocks([block]) for kind, block in kept.items()})

    def fake_fbx(filepath):
        bpy.data.objects.extend([_Block(), _Block()] if failure == "two meshes" else [_Block()])
        bpy.data.meshes.append(_Block())
        bpy.data.materials.append(_Block())
        bpy.data.images.append(_Block())
        if failure == "importer raises":
            raise RuntimeError("FBX importer failed")

    bpy.ops.import_scene.fbx = fake_fbx

    with pytest.raises(Exception):
        addon.BlenderMCPServer._import_meshy_fbx("/tmp/model.fbx", "Santa")

    for kind, block in kept.items():
        assert list(getattr(bpy.data, kind)) == [block]


# ------------------------------------------------------------------ dispatch

def test_meshy_commands_stay_unregistered_until_enabled(monkeypatch):
    addon, _bpy, prefs = _load_addon(monkeypatch, meshy_api_key=KEY)
    server = addon.BlenderMCPServer()

    for command in ("create_meshy_job", "refine_meshy_job", "poll_meshy_job_status", "import_generated_asset_meshy"):
        blocked = server._execute_command_internal({"type": command, "params": {}})
        assert blocked["status"] == "error"
        assert "Unknown command type" in blocked["message"]

    prefs.use_meshy = True
    posts = _capture_posts(addon, {"result": "prev_1"})
    allowed = server._execute_command_internal({"type": "create_meshy_job", "params": {"text_prompt": "a teapot"}})
    assert allowed["status"] == "success"
    assert allowed["result"]["task_id"] == "prev_1"
    assert posts


def test_meshy_status_is_always_answered(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    reply = addon.BlenderMCPServer()._execute_command_internal({"type": "get_meshy_status", "params": {}})
    assert reply["status"] == "success"
    assert reply["result"]["enabled"] is False
