"""RenderBoy: the device sign-in, the upload, submit/check/fetch over a
mocked HTTP layer, the keys stripped from the uploaded copy, and the MCP tools.

The token lives in the add-on preferences only, and every RenderBoy error
reaches the model as RenderBoy's own {code, message, fix}.
"""
import asyncio
import base64
import importlib.util
import json
import os
import re
import sys
import types

import pytest

from conftest import ROOT_ADDON as ADDON

TOKEN = "rb_secrettokenvalue000000000000000"
API = "https://api.example.test"
SHA = "a" * 64


# ------------------------------------------------------------------ the add-on, with bpy stubbed

def _install_bpy_stubs(monkeypatch, scene, data):
    bpy = types.ModuleType("bpy")
    bpy.context = types.SimpleNamespace(
        scene=scene,
        preferences=types.SimpleNamespace(addons={}, use_preferences_save=True, is_dirty=False, saved=0),
        view_layer=types.SimpleNamespace(update=lambda: None),
    )
    bpy.types = types.SimpleNamespace(
        AddonPreferences=object, Operator=object, Panel=object, Scene=type("Scene", (), {}),
    )

    def save_as_mainfile(filepath, copy=False, check_existing=True):
        assert copy, "the open file must never be re-pointed at the copy"
        with open(filepath, "wb") as f:
            f.write(b"BLENDER-v502" + b"\0" * 64)

    def save_userpref():
        bpy.context.preferences.saved += 1

    bpy.ops = types.SimpleNamespace(wm=types.SimpleNamespace(save_as_mainfile=save_as_mainfile, url_open=lambda **_: None,
                                                             save_userpref=save_userpref))
    bpy.data = data

    props = types.ModuleType("bpy.props")
    for name in ("BoolProperty", "EnumProperty", "FloatProperty", "IntProperty", "StringProperty"):
        setattr(props, name, lambda **_kwargs: None)
    bpy.props = props

    handlers = types.ModuleType("bpy.app.handlers")
    handlers.persistent = lambda fn: fn
    handlers.undo_post, handlers.redo_post, handlers.depsgraph_update_post = [], [], []
    app = types.ModuleType("bpy.app")
    app.version = (5, 2, 5)
    app.version_string = "5.2.5 LTS"
    app.binary_path = "/opt/blender/blender"
    app.background = False
    app.handlers = handlers
    app.timers = types.SimpleNamespace(is_registered=lambda *_a, **_k: True, register=lambda *_a, **_k: None,
                                       unregister=lambda *_a, **_k: None)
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

    requests.get = requests.post = requests.request = no_network
    monkeypatch.setitem(sys.modules, "requests", requests)
    return bpy


class _Prefs(types.SimpleNamespace):
    pass


def _load_addon(monkeypatch, tmp_path, token=TOKEN, use=True, engine="CYCLES", **prefs):
    monkeypatch.delenv("BLENDERMCP_RENDERBOY_TOKEN", raising=False)
    monkeypatch.setenv("BLENDERMCP_RENDERBOY_API_URL", API)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    os.makedirs(tmp_path / "tmp", exist_ok=True)
    scene = types.SimpleNamespace(
        blendermcp_use_polyhaven=False, blendermcp_use_hyper3d=False,
        blendermcp_use_sketchfab=False, blendermcp_use_polypizza=False, blendermcp_use_hunyuan3d=False,
        render=types.SimpleNamespace(engine=engine),
    )
    data = types.SimpleNamespace(filepath=str(tmp_path / "shots" / "shot.blend"))
    bpy = _install_bpy_stubs(monkeypatch, scene, data)
    name = "blender_mcp_addon_renderboy_test"
    spec = importlib.util.spec_from_file_location(name, ADDON)
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
    settings = dict(use_renderboy=use, renderboy_token=token, renderboy_email="", generation_source="BYOK")
    settings.update(prefs)
    prefs_obj = _Prefs(**settings)
    bpy.context.preferences.addons[name] = types.SimpleNamespace(preferences=prefs_obj)
    # Workers run inline, so each call finishes what it starts.
    monkeypatch.setattr(addon, "_renderboy_spawn", lambda fn, *args: fn(*args))
    return addon, bpy, scene, prefs_obj


class _Response:
    def __init__(self, status_code=200, payload=None, body=b""):
        self.status_code = status_code
        self._payload = payload
        self._body = body

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def iter_content(self, chunk_size=1):
        yield self._body


UPLOAD_ID = "upl_" + "1" * 20
BAD_UPLOAD = {"code": "BAD_UPLOAD", "message": "The file sent isn't the one named: its SHA-256 differs.",
              "fix": "Upload the file again, then create the job again."}


class FakeRenderBoy:
    """RenderBoy's API as far as the add-on uses it, recording each request.

    Uploads follow RenderBoy's protocol: POST /v1/uploads answers an
    `upload_url`; after the PUT the same request starts storing the file;
    GET /v1/uploads/{id} answers `store` in turn until it is `ready` (or
    `failed`, which the next POST says once); and a job is created only from a
    file the account holds."""

    def __init__(self, held=False, store=("ready",), job_states=("queued", "rendering", "done"), job_error=None,
                 failure=None, credit=(12.3,), email="ada@example.com", stored=2, resume_error=None, farm_error=None):
        self.calls = []
        self.upload = "ready" if held else "new"
        self.store = list(store)
        self.job_states = list(job_states)
        self.job_error = job_error
        self.failure = failure
        self.credit = list(credit)
        self.email = email
        self.put_bodies = []
        # Frames stored so far: a job that stopped holds fewer than its 2.
        self.stored = stored
        self.resume_error = resume_error
        # What GET /v1/farm answers for the machine and memory asked about, if not that it has them.
        self.farm_error = farm_error

    def job(self, state="queued", **extra):
        return {"job_id": "job_abc123", "state": state, "detail": f"{state}.", "blend_name": "shot.blend", "frames_total": 2,
                "frames_done": 2 if state == "done" else min(self.stored, 2) if state == "cancelled" else 0,
                "resumable": state == "cancelled", "page_url": "https://renderboy.dev/jobs/job_abc123",
                "video_url": "https://files.example.test/v.mp4" if state == "done" else None,
                "contact_sheet_url": None, "cost_usd": 0.12,
                "error": self.failure if state == "failed" else None, **extra}

    @staticmethod
    def _held(state, **extra):
        return {"id": UPLOAD_ID, "sha256": SHA, "name": "shot.blend", "size": 1, "state": state, **extra}

    def request(self, method, url, headers=None, json=None, params=None, data=None, timeout=None, stream=False):
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "json": json, "params": params,
                           "data": data})
        path = url.replace(API, "")
        if method == "POST" and path == "/v1/uploads":
            if self.upload == "failed":
                self.upload = "new"
                return _Response(400, {"error": BAD_UPLOAD})
            if self.upload in ("arrived", "storing"):
                self.upload = "storing"
            if self.upload == "new":
                return _Response(200, {"upload": self._held("uploading"), "method": "PUT",
                                       "upload_url": "https://upload.example.test/put?sig=1",
                                       "expires_at": "2026-12-11T00:00:00.000Z"})
            return _Response(200, {"upload": self._held(self.upload)})
        if method == "PUT":
            self.put_bodies.append((url, data.read(), dict(headers)))
            self.upload = "arrived"
            return _Response(200)
        if method == "GET" and path == f"/v1/uploads/{UPLOAD_ID}":
            self.upload = self.store.pop(0) if len(self.store) > 1 else self.store[0]
            return _Response(200, {"upload": self._held(self.upload,
                                                        error=BAD_UPLOAD if self.upload == "failed" else None)})
        if method == "POST" and path == "/v1/jobs":
            if self.upload != "ready":
                return _Response(400, {"error": {"code": "BAD_UPLOAD", "message": "This account holds no upload.",
                                                 "fix": "Upload the file again."}})
            if self.job_error:
                return _Response(402, {"error": self.job_error})
            return _Response(201, self.job("queued"))
        if method == "POST" and path == "/v1/jobs/job_abc123/cancel":
            self.job_states = ["cancelled"]
            return _Response(200, self.job("stopping"))
        if method == "POST" and path == "/v1/jobs/job_abc123/resume":
            if self.resume_error:
                return _Response(409, {"error": self.resume_error})
            # The rest of its frames render; those stored stay.
            self.job_states, self.stored = ["queued", "rendering", "done"], 2
            return _Response(200, self.job("queued"))
        if method == "GET" and path == "/v1/jobs/job_abc123":
            state = self.job_states.pop(0) if len(self.job_states) > 1 else self.job_states[0]
            return _Response(200, self.job(state))
        if method == "GET" and path == "/v1/jobs/job_abc123/frames":
            after = (params or {}).get("after", 0)
            items = [{"seq": after + 1, "frame": after + 1, "name": f"frames/{after + 1:04d}.png", "size": 3,
                      "seconds": 1.0, "url": f"https://files.example.test/{after + 1}.png",
                      "files": [] if after else [{"name": "frames/passes/depth_0001.exr", "size": 3,
                                                  "url": "https://files.example.test/d.exr"}]}]
            more = after + 1 < self.stored
            state = "done" if self.stored >= 2 else self.job_states[0]
            return _Response(200, {"job": self.job(state), "items": items, "next": after + 1, "more": more})
        if method == "GET" and url.startswith("https://files.example.test/"):
            return _Response(200, body=b"img")
        if method == "GET" and path == "/v1/farm":
            if self.farm_error:
                return _Response(self.farm_error[0], {"error": self.farm_error[1]})
            return _Response(200, {"state": "available", "since": None, "free_gpus": 8})
        if method == "GET" and path == "/v1/me":
            credit = self.credit.pop(0) if len(self.credit) > 1 else self.credit[0]
            return _Response(200, {"email": self.email, "credit_usd": credit, "add_credit_url": None})
        if method == "POST" and path == "/v1/logout":
            return _Response(200, {"ok": True})
        raise AssertionError(f"unexpected {method} {url}")

    def route(self, call):
        return f"{call['method']} {call['url'].replace(API, '').split('?')[0]}"

    def routes(self):
        return [self.route(c) for c in self.calls if not c["url"].startswith("https://files.example.test/")]


@pytest.fixture
def rb(monkeypatch, tmp_path):
    def make(fake=None, **kwargs):
        addon, bpy, scene, prefs = _load_addon(monkeypatch, tmp_path, **kwargs)
        fake = fake or FakeRenderBoy()
        addon.requests.request = fake.request

        def prepare(blender, source, out, run=None):
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(source, "rb") as src, open(out, "wb") as dst:
                dst.write(src.read())
            return {"stripped": [], "problems": []}, None

        monkeypatch.setattr(addon, "renderboy_prepare_blend", prepare)
        monkeypatch.setattr(addon, "_renderboy_show", lambda path: True)
        return addon, fake, scene, prefs
    return make


# ------------------------------------------------------------------ device sign-in (RFC 8628)

@pytest.mark.parametrize("status, data, expected", [
    (200, {"access_token": TOKEN, "token_type": "Bearer"}, "approved"),
    (400, {"error": "authorization_pending"}, "pending"),
    (400, {"error": "slow_down"}, "slow_down"),
    (400, {"error": "access_denied", "error_description": "Declined."}, "denied"),
    (400, {"error": "expired_token"}, "expired"),
    (400, {"error": {"code": "EXPIRED_TOKEN", "message": "Expired.", "fix": "Again."}}, "expired"),
    (429, {}, "retry"),
    (503, {}, "retry"),
    (400, {"error": "invalid_client", "error_description": "Unknown client."}, "failed"),
])
def test_token_reply_maps_every_rfc_8628_answer(monkeypatch, tmp_path, status, data, expected):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    assert addon.renderboy_token_reply(status, data)[0] == expected


class _FakeLoginClient:
    def __init__(self, replies, authorize=None):
        self.replies = list(replies)
        self.polls = []
        self.authorize = authorize or {"device_code": "dev", "user_code": "WDJB-MJHT", "verification_uri":
                                       "https://renderboy.dev/device", "verification_uri_complete":
                                       "https://renderboy.dev/device?code=WDJB-MJHT", "expires_in": 600,
                                       "interval": 5, "token_endpoint": "https://api.example.test/oauth/token"}

    def device_authorization(self, device_name):
        return self.authorize, None

    def device_token(self, endpoint, device_code):
        self.polls.append(device_code)
        return self.replies.pop(0)


def _login(addon, client, clock):
    return addon.RenderBoyDeviceLogin(client, "adas-laptop", clock=lambda: clock[0], spawn=lambda fn: fn())


def _run_until(login, clock, until):
    for _ in range(10_000):
        if login.tick() is None or until():
            return
        clock[0] += 0.25


def test_login_waits_the_interval_slows_down_and_is_approved(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    clock = [0.0]
    client = _FakeLoginClient([("pending", None), ("slow_down", None), ("pending", None),
                               ("approved", {"access_token": TOKEN, "account": {"email": "ada@example.com"}})])
    login = _login(addon, client, clock)
    _run_until(login, clock, lambda: login.state == "waiting")
    assert login.user_code == "WDJB-MJHT" and login.link.endswith("code=WDJB-MJHT")
    poll_times = []
    real_poll = login._poll
    login._poll = lambda: (poll_times.append(clock[0]), real_poll())[1]
    _run_until(login, clock, lambda: login.finished)
    assert login.state == "approved" and login.answer["access_token"] == TOKEN
    gaps = [b - a for a, b in zip([0.0] + poll_times, poll_times)]
    # 5 s, then 5 s, then slow_down adds 5 s for good: 10 s, 10 s.
    assert [round(g) for g in gaps] == [5, 5, 10, 10]


@pytest.mark.parametrize("reply, state", [(("denied", "No."), "denied"), (("expired", None), "expired"),
                                          (("failed", "invalid_client"), "failed")])
def test_login_ends_when_declined_expired_or_refused(monkeypatch, tmp_path, reply, state):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    clock = [0.0]
    login = _login(addon, _FakeLoginClient([("pending", None), reply]), clock)
    _run_until(login, clock, lambda: login.finished)
    assert login.state == state and login.message and login.answer is None


def test_login_expires_on_its_own_clock_and_can_be_cancelled(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    clock = [0.0]
    client = _FakeLoginClient([("pending", None)] * 1000)
    client.authorize = {**client.authorize, "expires_in": 30}
    login = _login(addon, client, clock)
    _run_until(login, clock, lambda: login.finished)
    assert login.state == "expired" and clock[0] <= 31 and len(client.polls) <= 6

    clock = [0.0]
    login = _login(addon, _FakeLoginClient([("pending", None)] * 10), clock)
    _run_until(login, clock, lambda: login.state == "waiting")
    login.cancel()
    assert login.tick() is None and login.state == "cancelled"


def test_the_sign_in_timer_survives_opening_another_file(monkeypatch, tmp_path):
    # A plain timer is dropped when a .blend loads, so the sign-in stopped polling
    # and Blender never learned it was approved.
    addon, bpy, *_ = _load_addon(monkeypatch, tmp_path)
    registered = []
    bpy.app.timers.is_registered = lambda *_a: False
    bpy.app.timers.register = lambda fn, **kwargs: registered.append((fn, kwargs))
    addon._renderboy_wake()
    assert registered == [(addon._renderboy_timer, {"first_interval": 0.1, "persistent": True})]


def test_login_uses_renderboys_endpoints_and_sends_the_client_id(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    sent = []

    def request(method, url, headers=None, json=None, params=None, data=None, timeout=None):
        sent.append((method, url, data, headers))
        if url == API + "/oauth/device_authorization":
            return _Response(200, {"device_code": "d1", "user_code": "ABCD-EFGH", "verification_uri": "u",
                                   "expires_in": 600, "interval": 5})
        return _Response(400, {"error": "authorization_pending"})

    client = addon.RenderBoyClient(API, http=types.SimpleNamespace(request=request))
    answer, error = client.device_authorization("adas-laptop")
    assert error is None and answer["token_endpoint"] == API + "/oauth/token"
    assert sent[0][2] == {"client_id": "mcp-for-blender", "device_name": "adas-laptop"}
    assert client.device_token(answer["token_endpoint"], "d1") == ("pending", None)
    assert sent[1][2]["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    assert all(h["User-Agent"].startswith("mcp-for-blender/") for *_, h in sent)
    assert not any("Authorization" in h for *_, h in sent)


def test_approved_sign_in_is_kept_in_preferences_never_on_the_scene(monkeypatch, tmp_path):
    addon, _bpy, scene, prefs = _load_addon(monkeypatch, tmp_path, token="")
    addon.requests.request = FakeRenderBoy().request
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "ada@example.com", "credit_usd": 3}})
    assert prefs.renderboy_token == TOKEN and prefs.renderboy_email == "ada@example.com"
    assert TOKEN not in json.dumps(vars(scene), default=str)
    source = ADDON.read_text(encoding="utf-8")
    assert not re.search(r"Scene\.blendermcp_renderboy_(token|key)", source)


def test_connect_and_disconnect_are_written_to_the_preferences_file(monkeypatch, tmp_path):
    # Set from code, the token doesn't mark the preferences changed: without a save it is gone after a restart.
    addon, bpy, _scene, prefs = _load_addon(monkeypatch, tmp_path, token="")
    addon.requests.request = FakeRenderBoy().request
    preferences = bpy.context.preferences
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "ada@example.com"}})
    assert preferences.saved == 1
    addon.renderboy_disconnect()
    assert prefs.renderboy_token == "" and preferences.saved == 2
    # Auto-save off: only marked changed, so saving stays the person's choice.
    preferences.use_preferences_save = False
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "ada@example.com"}})
    assert preferences.saved == 2 and preferences.is_dirty is True


# ------------------------------------------------------------------ upload: send, then wait until it is stored

def _blend(tmp_path, size):
    path = tmp_path / "scene.blend"
    path.write_bytes(bytes(i % 251 for i in range(size)))
    return str(path)


def test_upload_puts_the_file_asks_again_and_waits_until_it_is_stored(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    fake = FakeRenderBoy(store=("storing", "ready"))
    client = addon.RenderBoyClient(API, TOKEN, http=fake)
    path = _blend(tmp_path, 1000)
    seen, storing = [], []
    assert addon.renderboy_upload(client, path, SHA, 1000, "shot.blend", progress=seen.append,
                                  storing=lambda: storing.append(True)) is None
    # The PUT alone holds nothing: the same request again starts storing it,
    # and only a `ready` upload may become a job.
    assert fake.routes() == ["POST /v1/uploads", "PUT https://upload.example.test/put",
                             "POST /v1/uploads", f"GET /v1/uploads/{UPLOAD_ID}", "POST /v1/uploads",
                             f"GET /v1/uploads/{UPLOAD_ID}"]
    posts = [c["json"] for c in fake.calls if c["method"] == "POST"]
    assert posts == [{"sha256": SHA, "size": 1000, "name": "shot.blend"}] * 3
    waits = [c["params"] for c in fake.calls if c["method"] == "GET"]
    assert waits == [{"wait_seconds": 50}] * 2
    [(url, body, headers)] = fake.put_bodies
    assert url.endswith("sig=1") and body == open(path, "rb").read()
    assert headers["Content-Length"] == "1000" and "Authorization" not in headers
    assert seen[-1] == 1000 and storing


def test_a_file_that_fails_to_store_is_said_with_its_fix(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    fake = FakeRenderBoy(store=("failed",))
    client = addon.RenderBoyClient(API, TOKEN, http=fake)
    assert addon.renderboy_upload(client, _blend(tmp_path, 10), SHA, 10, "shot.blend") == BAD_UPLOAD
    # The POST after the failure says it once, so the next render starts afresh.
    assert fake.routes()[-2:] == [f"GET /v1/uploads/{UPLOAD_ID}", "POST /v1/uploads"] and fake.upload == "new"


def test_a_failed_put_is_sent_again_with_a_fresh_link(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    fake = FakeRenderBoy()
    path = _blend(tmp_path, 250)
    failed = []

    def request(method, url, **kw):
        if method == "PUT" and not failed:
            failed.append(kw["data"].read())
            return _Response(503, {"error": {"code": "BACKEND_UNAVAILABLE", "message": "m", "fix": "f"}})
        return fake.request(method, url, **kw)

    client = addon.RenderBoyClient(API, TOKEN, http=types.SimpleNamespace(request=request))
    assert addon.renderboy_upload(client, path, SHA, 250, "shot.blend") is None
    assert failed and [body for _u, body, _h in fake.put_bodies] == [open(path, "rb").read()]
    assert fake.routes()[:3] == ["POST /v1/uploads", "POST /v1/uploads", "PUT https://upload.example.test/put"]


def test_upload_held_already_sends_nothing(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    fake = FakeRenderBoy(held=True)
    client = addon.RenderBoyClient(API, TOKEN, http=fake)
    assert addon.renderboy_upload(client, _blend(tmp_path, 10), SHA, 10, "shot.blend") is None
    assert not fake.put_bodies and fake.routes() == ["POST /v1/uploads"]


def test_upload_reads_from_disk_part_by_part(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    path = _blend(tmp_path, 300)
    piece = addon.RenderBoyFileSlice(path, 100, 150)
    assert len(piece) == 150
    chunks = [piece.read(64), piece.read(64), piece.read(64), piece.read(64)]
    piece.close()
    assert [len(c) for c in chunks] == [64, 64, 22, 0]
    assert b"".join(chunks) == open(path, "rb").read()[100:250]


# ------------------------------------------------------------------ submit / check / fetch

def test_handlers_exist_only_while_the_box_is_ticked(rb):
    addon, _fake, scene, prefs = rb(use=False)
    server = addon.BlenderMCPServer()
    reply = server._execute_command_internal({"type": "renderboy_submit", "params": {}})
    assert reply["status"] == "error" and "Unknown command type" in reply["message"]
    assert server.get_addon_info()  # base handlers still fine
    assert addon.get_renderboy_status()["enabled"] is False
    # A preference, not saved per .blend: another file keeps it on.
    prefs.use_renderboy = True
    assert addon.get_renderboy_status()["enabled"] is True
    assert not hasattr(scene, "blendermcp_use_renderboy")


def test_submit_refuses_without_a_token_newer_or_older_blender_or_another_engine(rb):
    addon, fake, scene, prefs = rb(token="")
    assert addon.renderboy_submit()["error"]["code"] == "NOT_CONNECTED"
    prefs.renderboy_token = TOKEN
    sys.modules["bpy"].app.version = (5, 4, 0)
    error = addon.renderboy_submit()["error"]
    assert error["code"] == "BLENDER_TOO_NEW" and "5.3" in error["message"] and error["fix"]
    sys.modules["bpy"].app.version = (3, 6, 23)
    error = addon.renderboy_submit()["error"]
    assert error["code"] == "BLENDER_TOO_OLD" and "4.0" in error["message"] and error["fix"]
    sys.modules["bpy"].app.version = (5, 2, 5)
    scene.render.engine = "BLENDER_EEVEE"
    assert addon.renderboy_submit()["error"]["code"] == "NOT_CYCLES"
    assert not fake.calls


@pytest.mark.parametrize("version, supported", [
    ((3, 6, 23), False), ((4, 0, 2), True), ((4, 5, 5), True), ((5, 3, 1), True), ((5, 4, 0), False),
])
def test_the_status_says_whether_renderboy_reads_this_blenders_files(rb, version, supported):
    addon, _fake, _scene, _prefs = rb()
    sys.modules["bpy"].app.version = version
    status = addon.get_renderboy_status()
    assert status["blender_supported"] is supported and status["blenders"] == "Blender 4.0 to 5.3"


def test_submit_uploads_creates_one_job_and_check_follows_it(rb):
    addon, fake, _scene, _prefs = rb()
    reply = addon.renderboy_submit(frames="1-2", idempotency_key="call-1")
    submission = reply["submission"]
    assert submission.startswith("rbsub_")
    # The job is created only once the upload is stored.
    routes = fake.routes()
    assert routes.index("POST /v1/jobs") == routes.index(f"GET /v1/uploads/{UPLOAD_ID}") + 1
    [create] = [c for c in fake.calls if c["url"].endswith("/v1/jobs")]
    sha = create["json"]["blend_sha256"]
    assert re.fullmatch(r"[0-9a-f]{64}", sha)
    assert create["json"] == {"idempotency_key": "call-1", "frames": "1-2", "blend_sha256": sha}
    assert create["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert create["headers"]["User-Agent"].startswith("mcp-for-blender/")
    # The follower long-polled until the job ended.
    polls = [c for c in fake.calls if c["url"].endswith("/v1/jobs/job_abc123")]
    assert polls and all(c["params"] == {"wait_seconds": 50} for c in polls)
    assert addon.renderboy_check(submission)["job"]["state"] == "done"
    assert addon.renderboy_check("job_abc123")["job"]["state"] == "done"
    # The same call retried gets the same render, never a second job.
    again = addon.renderboy_submit(frames="1-2", idempotency_key="call-1")
    assert again["submission"] == submission
    assert len([c for c in fake.calls if c["url"].endswith("/v1/jobs")]) == 1
    # The temporary copies are gone.
    assert not os.listdir(addon.tempfile.gettempdir())


def test_gpus_and_spend_limit_are_the_agents_per_render(rb):
    addon, fake, _scene, _prefs = rb()
    addon.renderboy_submit(gpus=1, max_spend_usd=0.5)
    [create] = [c for c in fake.calls if c["url"].endswith("/v1/jobs")]
    assert create["json"]["gpus"] == 1 and create["json"]["max_spend_usd"] == 0.5
    assert "frames" not in create["json"]
    # Left out: RenderBoy's default GPUs, and only the credit limits the spend.
    addon.renderboy_submit(idempotency_key="call-2")
    create = [c for c in fake.calls if c["url"].endswith("/v1/jobs")][-1]
    assert "gpus" not in create["json"] and "max_spend_usd" not in create["json"]
    assert not re.search(r"renderboy_(gpus|max_spend)", ADDON.read_text(encoding="utf-8"))


def test_renderboy_errors_pass_through_unchanged(rb):
    error = {"code": "NOT_ENOUGH_CREDIT", "message": "Your credit is $0.10.",
             "fix": "Add credit at https://renderboy.dev/credits, or set a lower spend limit."}
    addon, fake, *_ = rb(FakeRenderBoy(job_error=error))
    submission = addon.renderboy_submit()["submission"]
    reply = addon.renderboy_check(submission)
    assert reply["state"] == "failed" and reply["error"] == error


def test_fetch_downloads_every_file_next_to_the_blend_and_opens_the_video(rb, tmp_path):
    addon, fake, *_ = rb()
    first = addon.renderboy_fetch("job_abc123")
    folder = str(tmp_path / "shots" / "renders" / "job_abc123")
    assert first["state"] == "done" and first["folder"] == folder and first["temporary"] is False
    assert sorted(os.path.relpath(p, folder) for p in first["files"]) == [
        os.path.join("frames", "0001.png"), os.path.join("frames", "0002.png"),
        os.path.join("frames", "passes", "depth_0001.exr"), "video.mp4"]
    assert first["opened"].endswith("video.mp4")
    # File links are signed: the token never goes to them.
    downloads = [c for c in fake.calls if c["url"].startswith("https://files.example.test/")]
    assert downloads and not any("Authorization" in c["headers"] for c in downloads)
    # The job had ended, so asking again answers from what is on disk.
    assert addon.renderboy_fetch("job_abc123")["files"] == first["files"]


def test_panel_cancel_stops_the_job_and_follows_it_to_cancelled(rb):
    addon, fake, *_ = rb(FakeRenderBoy(job_states=("rendering",)))
    assert addon.renderboy_cancel("job_abc123") is None
    [cancel] = [c for c in fake.calls if c["url"].endswith("/cancel")]
    assert cancel["method"] == "POST" and cancel["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert addon.renderboy_check("job_abc123")["job"]["state"] == "cancelled"
    assert addon.renderboy_cancel("nope")["code"] == "BAD_REQUEST"


class _RangeHttp:
    """A file host that honours Range (or not), recording each request."""

    def __init__(self, body, ranges=True):
        self.body, self.ranges, self.headers = body, ranges, []

    def request(self, method, url, headers=None, stream=False, timeout=None, **_kw):
        self.headers.append(dict(headers or {}))
        wanted = (headers or {}).get("Range")
        if wanted and self.ranges:
            start = int(wanted.split("=")[1].rstrip("-"))
            return _Response(206, body=self.body[start:])
        return _Response(200, body=self.body)


def test_a_download_resumes_its_partial_file(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    path = str(tmp_path / "frames" / "0001.png")
    os.makedirs(os.path.dirname(path))
    open(path + ".part", "wb").write(b"0123")
    http, moved = _RangeHttp(b"0123456789"), []
    addon._renderboy_download(http, "https://files.example.test/1.png", path, 10, moved.append)
    assert http.headers[0]["Range"] == "bytes=4-" and "Authorization" not in http.headers[0]
    assert open(path, "rb").read() == b"0123456789" and not os.path.exists(path + ".part")
    # The bytes already on disk count first, then the rest as it arrives.
    assert moved == [4, 6]


def test_a_host_that_ignores_range_sends_the_file_again_from_the_start(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    path = str(tmp_path / "0001.png")
    open(path + ".part", "wb").write(b"0123")
    addon._renderboy_download(_RangeHttp(b"0123456789", ranges=False), "https://f.example.test/1", path, 10)
    assert open(path, "rb").read() == b"0123456789"


def test_an_incomplete_download_fails_and_the_next_try_resumes_it(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    path = str(tmp_path / "0001.png")
    with pytest.raises(RuntimeError, match="incomplete"):
        addon._renderboy_download(_RangeHttp(b"01234"), "https://f.example.test/1", path, 10)
    assert open(path + ".part", "rb").read() == b"01234" and not os.path.exists(path)
    http = _RangeHttp(b"0123456789")
    addon._renderboy_download(http, "https://f.example.test/1", path, 10)
    assert http.headers[0]["Range"] == "bytes=5-" and open(path, "rb").read() == b"0123456789"


def test_files_come_down_several_at_once_with_progress_in_bytes(rb, monkeypatch):
    import threading
    import time
    addon, fake, *_ = rb()
    active, peak, lock = [0], [0], threading.Lock()
    request = fake.request

    def slow(method, url, **kw):
        if url.startswith("https://files.example.test/"):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
        return request(method, url, **kw)

    addon.requests.request = slow
    fetch = addon.renderboy_fetch("job_abc123")
    assert fetch["state"] == "done" and fetch["done"] == fetch["total"] == 4
    assert peak[0] > 1
    # Three frames' files of 3 bytes each have known sizes; the video's isn't given.
    assert fetch["bytes_total"] == fetch["bytes_done"] == 9


def test_the_wait_says_how_many_megabytes_have_come_down():
    from blender_mcp import renderboy
    status = renderboy._status({"done": 1, "total": 6, "bytes_done": 45_000_000, "bytes_total": 170_000_000},
                               "fetch")
    assert status == "downloading, 1 of 6 files, 45 of 170 MB"
    assert renderboy._status({"done": 0, "total": 2}, "fetch") == "downloading, 0 of 2 files"


@pytest.mark.parametrize("url, linked", [
    ("https://renderboy.dev/jobs/job_c", "https://renderboy.dev/jobs/job_c?ref=mcp-for-blender"),
    ("https://renderboy.dev/credits?plan=10", "https://renderboy.dev/credits?plan=10&ref=mcp-for-blender"),
    ("https://www.renderboy.dev/credits", "https://www.renderboy.dev/credits?ref=mcp-for-blender"),
    # A ref already given is kept; the API and file hosts are left alone.
    ("https://renderboy.dev/credits?ref=someone", "https://renderboy.dev/credits?ref=someone"),
    ("https://files.renderboy.dev/files/jobs/job_c/frames/0001.png?sig=x", None),
    ("https://api.renderboy.dev/v1/me", None),
    ("https://example.com/renderboy.dev", None),
    ("", None),
])
def test_renderboy_pages_carry_the_referral_code(monkeypatch, tmp_path, url, linked):
    from blender_mcp import renderboy
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    expected = linked if linked is not None else url
    assert addon.renderboy_site_link(url) == expected
    assert renderboy.site_link(url) == expected


def test_the_panels_job_page_and_add_credit_carry_the_referral_code(rb):
    addon, fake, scene, prefs = rb()
    addon._renderboy_account.update(email="ada@example.com", credit_usd=4.0,
                                    add_credit_url="https://renderboy.dev/credits")
    addon._renderboy_jobs["job_abc123"] = fake.job("rendering", created_at="2026-12-10")
    out = []
    ops = []
    real = UI.operator

    def operator(self, idname, text="", icon="NONE", emboss=True):
        item = real(self, idname, text, icon, emboss)
        ops.append(item)
        return item

    UI.operator = operator
    try:
        addon.renderboy_draw_panel(UI(out), scene, prefs)
    finally:
        UI.operator = real
    urls = [getattr(op, "url", None) for op in ops if op.op == "wm.url_open"]
    assert urls == ["https://renderboy.dev/jobs/job_abc123?ref=mcp-for-blender",
                    "https://renderboy.dev/credits?ref=mcp-for-blender"]


def test_fetch_refuses_names_that_leave_the_folder(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    folder = str(tmp_path / "r")
    assert addon._renderboy_target(folder, "../../x.png") == os.path.join(folder, "x.png")
    assert addon._renderboy_target(folder, "frames/0001.png") == os.path.join(folder, "frames", "0001.png")


def _created(fake):
    return [c["json"] for c in fake.calls if c["url"].endswith("/v1/jobs")]


def test_machine_memory_and_frame_limit_are_sent_only_when_given(rb):
    addon, fake, _scene, _prefs = rb()
    # Any machine and any size: which there are is RenderBoy's to say, so a new one needs no update here.
    addon.renderboy_submit(machine="gpu-of-2030", memory_gib=4096, max_frame_minutes=5, idempotency_key="call-1")
    addon.renderboy_submit(idempotency_key="call-2")
    given, left_out = _created(fake)
    assert (given["machine"], given["memory_gib"], given["max_frame_minutes"]) == ("gpu-of-2030", 4096, 5)
    # Left out: RenderBoy's own defaults, so nothing is sent, nor asked about first.
    assert not {"machine", "memory_gib", "max_frame_minutes"} & set(left_out)
    assert [c["params"] for c in fake.calls if c["url"].endswith("/v1/farm")] == [
        {"machine": "gpu-of-2030", "memory_gib": 4096}]


@pytest.mark.parametrize("code", ["BAD_REQUEST", "MACHINE_NOT_AVAILABLE"])
def test_a_machine_renderboy_refuses_is_refused_before_the_upload(rb, code):
    refusal = {"code": code, "message": "machine must be gpu-a or gpu-b.", "fix": "Name gpu-a or gpu-b."}
    addon, fake, _scene, _prefs = rb(FakeRenderBoy(farm_error=(400, refusal)))
    submission = addon.renderboy_submit(machine="gpu-c")["submission"]
    assert addon.renderboy_check(submission)["error"] == refusal
    assert not _created(fake) and not fake.put_bodies


def test_when_the_machine_cannot_be_asked_about_the_render_goes_on(rb):
    # Creating the job refuses it all the same if RenderBoy doesn't have it.
    trouble = {"code": "INTERNAL", "message": "Something went wrong.", "fix": "Try again."}
    addon, fake, _scene, _prefs = rb(FakeRenderBoy(farm_error=(500, trouble)))
    addon.renderboy_submit(memory_gib=64)
    assert [body["memory_gib"] for body in _created(fake)] == [64]


def test_the_spend_limit_is_sent_as_given(rb):
    addon, fake, _scene, _prefs = rb()
    addon.renderboy_submit(max_spend_usd=0.001, idempotency_key="call-1")
    addon.renderboy_submit(max_spend_usd=0.12345678, idempotency_key="call-2")
    # RenderBoy answers a limit under its minimum with its own error.
    assert [body["max_spend_usd"] for body in _created(fake)] == [0.001, 0.123457]


def _downloads(fake):
    return [c["url"] for c in fake.calls if c["url"].startswith("https://files.example.test/")]


def test_resume_renders_the_rest_and_downloads_only_the_new_files(rb, tmp_path):
    addon, fake, *_ = rb(FakeRenderBoy(job_states=("cancelled",), stored=1))
    first = addon.renderboy_fetch("job_abc123")
    assert first["state"] == "done" and len(first["files"]) == 2 and first["job"]["state"] == "cancelled"
    assert len(_downloads(fake)) == 2
    assert addon.renderboy_resume("job_abc123", max_spend_usd=0.5, max_frame_minutes=5) == {
        "job_id": "job_abc123", "resuming": True}
    [resume] = [c for c in fake.calls if c["url"].endswith("/resume")]
    assert resume["method"] == "POST" and resume["json"] == {"max_spend_usd": 0.5, "max_frame_minutes": 5}
    assert resume["headers"]["Authorization"] == f"Bearer {TOKEN}"
    # Followed to its end like any render, then its files fetched again: those
    # on disk are kept, only the frame rendered since and the video come down.
    assert addon.renderboy_check("job_abc123")["job"]["state"] == "done"
    before = len(_downloads(fake))
    second = addon.renderboy_fetch("job_abc123")
    assert second["state"] == "done" and second["job"]["state"] == "done"
    assert sorted(os.path.relpath(p, second["folder"]) for p in second["files"]) == [
        os.path.join("frames", "0001.png"), os.path.join("frames", "0002.png"),
        os.path.join("frames", "passes", "depth_0001.exr"), "video.mp4"]
    assert sorted(_downloads(fake)[before:]) == ["https://files.example.test/2.png",
                                                 "https://files.example.test/v.mp4"]
    assert fake.routes().count("POST /v1/jobs/job_abc123/resume") == 1


def test_while_renderboy_answers_a_resume_the_old_ending_isnt_reported(rb):
    addon, fake, *_ = rb(FakeRenderBoy(job_states=("cancelled",), stored=1))
    addon.renderboy_check("job_abc123")
    assert addon._renderboy_jobs["job_abc123"]["state"] == "cancelled"
    waiting = []
    addon._renderboy_spawn = lambda fn, *args: waiting.append((fn, args))
    addon.renderboy_resume("job_abc123")
    # The job ended "cancelled": until RenderBoy answers, that is not the news.
    assert addon.renderboy_check("job_abc123") == {"job": None, "detail": "Resuming the render."}
    addon._renderboy_spawn = lambda fn, *args: fn(*args)
    fn, args = waiting.pop(0)
    fn(*args)
    assert addon.renderboy_check("job_abc123")["job"]["state"] == "done"
    [resume] = [c for c in fake.calls if c["url"].endswith("/resume")]
    assert resume["json"] == {}


def test_a_resumed_job_is_kept_before_the_resume_counts_as_answered(rb, monkeypatch):
    # Otherwise a check in between would report the old ending as the result.
    addon, fake, *_ = rb(FakeRenderBoy(job_states=("cancelled",), stored=1))
    addon.renderboy_check("job_abc123")
    still_resuming = []
    remember = addon._renderboy_remember_job

    def spy(job, client=None):
        still_resuming.append(job["job_id"] in addon._renderboy_resuming)
        remember(job, client)

    monkeypatch.setattr(addon, "_renderboy_remember_job", spy)
    addon.renderboy_resume("job_abc123")
    assert still_resuming[0] is True and "job_abc123" not in addon._renderboy_resuming


@pytest.mark.parametrize("code", ["NOT_RESUMABLE", "JOB_NOT_ENDED", "JOB_EXPIRED", "SPEND_LIMIT_TOO_LOW"])
def test_resume_refusals_are_relayed_unchanged_and_the_row_stays(rb, code):
    error = {"code": code, "message": "job_abc123 is done: every frame is stored.",
             "fix": "Nothing to resume: to render it again, submit a new job.", "min_max_spend_usd": 0.31}
    addon, fake, scene, prefs = rb(FakeRenderBoy(job_states=("done",), resume_error=error))
    addon.renderboy_check("job_abc123")
    addon.renderboy_resume("job_abc123")
    assert addon.renderboy_check("job_abc123") == {"error": error}
    # The refusal is the agent's to tell: the job's row says what the job is.
    panel = _panel(addon, scene, prefs)
    assert _rows(panel) == [("shot.blend", "Done")] and _failure(panel) is None


def test_resume_needs_a_job_and_a_connection(rb):
    addon, fake, _scene, prefs = rb()
    assert addon.renderboy_resume("nope")["error"]["code"] == "BAD_REQUEST"
    assert addon.renderboy_resume("job_abc123", gpus=0)["error"]["code"] == "BAD_REQUEST"
    prefs.renderboy_token = ""
    assert addon.renderboy_resume("job_abc123")["error"]["code"] == "NOT_CONNECTED"
    assert not fake.calls
    assert addon.renderboy_handlers()["renderboy_resume"] is addon.renderboy_resume


# ------------------------------------------------------------------ the panel

class UI:
    """A stand-in for Blender's UILayout that records what a draw shows."""

    def __init__(self, out, parent=None):
        self.out, self.parent = out, parent
        self.alert, self.scale_y, self.alignment = False, 1.0, "EXPAND"

    def _alerted(self):
        return self.alert or (self.parent is not None and self.parent._alerted())

    def box(self, **_kw):
        return UI(self.out, self)

    row = column = split = box

    def separator(self, **_kw):
        pass

    def label(self, text="", icon="NONE", icon_value=0):
        self.out.append(types.SimpleNamespace(kind="label", text=text, icon=icon, alert=self._alerted(), op=None))

    def prop(self, data, name, text=None, **_kw):
        self.out.append(types.SimpleNamespace(kind="prop", text=text or name, icon="NONE", alert=False, op=name))

    def operator(self, idname, text="", icon="NONE", emboss=True):
        item = types.SimpleNamespace(kind="op", text=text, icon=icon, alert=self._alerted(), op=idname)
        self.out.append(item)
        return item


def _panel(addon, scene, prefs):
    out = []
    addon.renderboy_draw_panel(UI(out), scene, prefs)
    return out


def _texts(panel):
    return [item.text for item in panel if item.text]


def _names(panel):
    """Each render row's name: a label with the row's state icon, its status the label after it."""
    return [i for n, i in enumerate(panel[:-1]) if i.kind == "label" and i.icon != "NONE"
            and i.text not in ("RenderBoy", "No credit") and panel[n + 1].kind == "label"]


def _rows(panel):
    """Each render row as (name, status): its two texts, left and right."""
    return [(item.text, panel[panel.index(item) + 1].text) for item in _names(panel)]


def _failure(panel):
    """A failed render's reason: the red line under its row."""
    if not _names(panel):
        return None
    after = panel[panel.index(_names(panel)[0]) + 2:]
    return next((i for i in after if i.kind == "label" and i.alert), None)


def test_the_panel_is_one_checkbox_row_like_the_other_providers(rb):
    addon, _fake, scene, prefs = rb(token="")
    prefs.use_renderboy = False
    assert _texts(_panel(addon, scene, prefs)) == ["use_renderboy", "RenderBoy"]
    prefs.use_renderboy = True
    panel = _panel(addon, scene, prefs)
    assert [(i.op, i.text) for i in panel if i.kind == "op"] == [("blendermcp.renderboy_connect",
                                                                 "Connect RenderBoy")]
    # Not connected: no credit on the title row.
    assert _texts(panel) == ["use_renderboy", "RenderBoy", "Connect RenderBoy"]
    assert not any("GPU" in t or "spend" in t.lower() for t in _texts(panel))


def test_connected_shows_the_credit_and_labelled_add_credit_and_disconnect(rb):
    addon, _fake, scene, prefs = rb(FakeRenderBoy(credit=(2.98,)))
    addon._renderboy_account.update(email="ada@example.com")
    panel = _panel(addon, scene, prefs)
    # The credit sits on the title row, right of "RenderBoy"; the buttons close the box.
    assert _texts(panel) == ["use_renderboy", "RenderBoy", "$2.98", "Add credit", "Disconnect"]
    assert [(i.op, i.text) for i in panel if i.kind == "op"] == [("wm.url_open", "Add credit"),
                                                                ("blendermcp.renderboy_disconnect", "Disconnect")]
    assert not hasattr(addon, "BLENDERMCP_OT_RenderBoyRefresh")


def test_the_credit_reloads_when_the_panel_is_shown_at_most_once_a_minute(rb):
    addon, fake, scene, prefs = rb(FakeRenderBoy(credit=(2.98, 2.97)))
    me = lambda: fake.routes().count("GET /v1/me")
    _panel(addon, scene, prefs)
    assert me() == 1 and addon.renderboy_credit_label() == "$2.98"
    _panel(addon, scene, prefs)
    assert me() == 1
    addon._renderboy_ui["refreshed_at"] -= 61
    panel = _panel(addon, scene, prefs)
    assert me() == 2 and "$2.97" in _texts(panel)


def test_the_sign_in_code_has_a_large_row_of_its_own(rb):
    addon, _fake, scene, prefs = rb(token="")
    login = addon.RenderBoyDeviceLogin(None, "adas-laptop", spawn=lambda fn: None)
    login.state, login.user_code = "waiting", "WDJB-MJHT"
    login.verification_uri = "https://renderboy.dev/device"
    addon._renderboy_login = login
    out = []
    root = UI(out)
    addon.renderboy_draw_panel(root, scene, prefs)
    code = next(i for i in out if i.text == "W D J B - M J H T")
    assert code.kind == "label"
    assert [i.text for i in out if i.kind == "op"] == ["Open link again", "Cancel"]


def test_a_failed_or_refused_render_shows_in_the_panel_with_its_fix(rb):
    addon, fake, scene, prefs = rb(FakeRenderBoy(store=("failed",)))
    submission = addon.renderboy_submit()["submission"]
    assert addon.renderboy_check(submission)["error"] == BAD_UPLOAD
    panel = _panel(addon, scene, prefs)
    assert _rows(panel) == [("shot.blend", "Failed")]
    assert _failure(panel).text == BAD_UPLOAD["message"]
    assert not any(c["url"].endswith("/v1/jobs") for c in fake.calls)
    # A refusal before anything is sent shows the same way.
    scene.render.engine = "BLENDER_EEVEE"
    assert addon.renderboy_submit()["error"]["code"] == "NOT_CYCLES"
    assert "Cycles" in _failure(_panel(addon, scene, prefs)).text
    # A new render puts the last one's failure away; once done, its result is the one line.
    scene.render.engine = "CYCLES"
    fake.store = ["ready"]
    addon.renderboy_submit(idempotency_key="call-2")
    panel = _panel(addon, scene, prefs)
    assert _failure(panel) is None and _rows(panel) == [("shot.blend", "Done")]
    # The last result sits above Add credit and Disconnect, which close the box.
    assert _texts(panel)[-4:] == ["shot.blend", "Done", "Add credit", "Disconnect"]


def test_a_job_that_failed_shows_its_message_in_its_row(rb):
    error = {"code": "SPEND_LIMIT_REACHED", "message": "The render reached its $0.20 limit.", "fix": "Raise it."}
    addon, _fake, scene, prefs = rb(FakeRenderBoy(job_states=("queued", "failed"), failure=error))
    addon.renderboy_submit()
    panel = _panel(addon, scene, prefs)
    # Stopped at its spend limit: the row says so, the reason is the line under it.
    assert _rows(panel) == [("shot.blend", "Spend limit")]
    assert _failure(panel).text == "The render reached its $0.20 limit."
    assert any(i.op == "wm.url_open" for i in panel)


def test_only_the_current_render_shows_while_it_runs(rb):
    addon, fake, scene, prefs = rb()
    addon._renderboy_jobs["job_old"] = {"job_id": "job_old", "state": "done", "created_at": "2026-12-01"}
    addon._renderboy_submissions["rbsub_1"] = {"submission": "rbsub_1", "state": "uploading", "bytes_sent": 5,
                                               "size": 10, "name": "castle.blend"}
    panel = _panel(addon, scene, prefs)
    assert _rows(panel) == [("castle.blend", "Uploading 50%")]
    del addon._renderboy_submissions["rbsub_1"]
    addon._renderboy_jobs["job_abc123"] = fake.job("rendering", created_at="2026-12-10")
    panel = _panel(addon, scene, prefs)
    assert _rows(panel) == [("shot.blend", "0/2")]
    # The render's own buttons, then Add credit and Disconnect at the bottom of the box.
    assert [i.icon for i in panel if i.kind == "op"][-4:] == ["URL", "CANCEL", "ADD", "UNLINKED"]


def test_disconnect_and_another_account_forget_the_listed_renders(rb):
    addon, fake, scene, prefs = rb()
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "ada@example.com"}})
    addon.renderboy_submit()
    assert addon._renderboy_jobs and addon._renderboy_submissions
    stale = addon.renderboy_client()
    addon.renderboy_disconnect()
    assert prefs.renderboy_token == "" and any(c["url"].endswith("/v1/logout") for c in fake.calls)
    assert not (addon._renderboy_jobs or addon._renderboy_submissions or addon._renderboy_fetches
                or addon._renderboy_last_error)
    # Work started for the account disconnected is dropped when it answers.
    addon._renderboy_remember_job(fake.job("done"), stale)
    assert not addon._renderboy_jobs
    # Connected again as the same account, its renders stay; as another, they go.
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "ada@example.com"}})
    addon.renderboy_submit(idempotency_key="call-2")
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "ada@example.com"}})
    assert addon._renderboy_jobs
    fake.email = "bob@example.com"
    addon._renderboy_save_login({"access_token": TOKEN, "account": {"email": "bob@example.com"}})
    assert not addon._renderboy_jobs and addon._renderboy_account["email"] == "bob@example.com"
    assert not _names(_panel(addon, scene, prefs))


def test_credit_is_refreshed_when_a_render_ends(rb):
    addon, fake, *_ = rb(FakeRenderBoy(credit=(2.98,)))
    addon._renderboy_account.update(email="ada@example.com", credit_usd=2.99)
    addon.renderboy_submit()
    routes = fake.routes()
    assert routes[-1] == "GET /v1/me" and routes[-2] == "GET /v1/jobs/job_abc123"
    assert addon._renderboy_account["credit_usd"] == 2.98 and addon.renderboy_credit_label() == "$2.98"


def test_no_credit_says_so_with_add_credit_and_a_refused_render_too(rb):
    addon, fake, scene, prefs = rb(FakeRenderBoy(credit=(0.0,)))
    panel = _panel(addon, scene, prefs)
    warning = next(i for i in panel if i.text == "No credit")
    assert warning.alert and warning.icon == "ERROR" and panel.index(warning) == 2
    assert ("wm.url_open", "Add credit") in [(i.op, i.text) for i in panel]
    addon._renderboy_account.update(credit_usd=4.0)
    assert _texts(_panel(addon, scene, prefs))[:3] == ["use_renderboy", "RenderBoy", "$4.00"]

    # render_cloud refused for credit: the panel says so, with the button, and the credit is reloaded.
    error = {"code": "NOT_ENOUGH_CREDIT", "message": "Your spare credit is $0.10, which does not cover $0.30.",
             "fix": "Add credit at https://renderboy.dev/credits."}
    addon, fake, scene, prefs = rb(FakeRenderBoy(job_error=error, credit=(0.1,)))
    addon._renderboy_account.update(email="ada@example.com", credit_usd=4.0)
    submission = addon.renderboy_submit(max_spend_usd=0.3)["submission"]
    assert addon.renderboy_check(submission)["error"] == error
    assert fake.routes()[-1] == "GET /v1/me" and addon._renderboy_account["credit_usd"] == 0.1
    panel = _panel(addon, scene, prefs)
    assert any(i.text == "$0.10" and i.alert for i in panel)
    assert ("wm.url_open", "Add credit") in [(i.op, i.text) for i in panel]
    assert _rows(panel) == [("shot.blend", "Failed")] and _failure(panel).text == error["message"]


def test_render_rows_show_no_money(rb):
    addon, fake, scene, prefs = rb()
    addon._renderboy_jobs["job_abc123"] = fake.job("queued", cost_usd=0.0, frames_total=1, created_at="2026-12-10")
    assert _rows(_panel(addon, scene, prefs)) == [("shot.blend", "Starting")]
    addon._renderboy_jobs["job_abc123"] = fake.job("done", cost_usd=0.0062, frames_total=1, frames_done=1,
                                                 created_at="2026-12-10")
    panel = _panel(addon, scene, prefs)
    assert _rows(panel) == [("shot.blend", "Done")] and not any("$" in t for t in _texts(panel)[3:])


@pytest.mark.parametrize("job, status, icon", [
    ({"state": "queued", "frames_total": 240, "cost_usd": 0}, "Starting", "TIME"),
    ({"state": "preparing", "frames_total": 240, "cost_usd": 0.0}, "Starting", "TIME"),
    ({"state": "rendering", "frames_total": 240, "frames_done": 12, "cost_usd": 0.312}, "12/240", "RENDER_ANIMATION"),
    ({"state": "finishing", "frames_total": 240, "frames_done": 240, "cost_usd": 2.3}, "240/240", "RENDER_ANIMATION"),
    ({"state": "stopping", "frames_total": 240, "frames_done": 30, "cost_usd": 0.4}, "Stopping", "PAUSE"),
    ({"state": "done", "frames_total": 240, "frames_done": 240, "cost_usd": 2.35}, "Done", "CHECKMARK"),
    ({"state": "cancelled", "frames_total": 240, "frames_done": 30, "cost_usd": 0.31}, "Cancelled", "CANCEL"),
    ({"state": "failed", "frames_total": 240, "cost_usd": 0.2,
      "error": {"code": "OUT_OF_MEMORY", "message": "Frame 3 ran out of GPU memory.", "fix": "Lower it."}},
     "Failed", "ERROR"),
    ({"state": "failed", "frames_total": 240, "frames_done": 60, "cost_usd": 0.2,
      "error": {"code": "SPEND_LIMIT_REACHED", "message": "It reached its $0.20 limit.", "fix": "Raise it."}},
     "Spend limit", "ERROR"),
    ({"state": "failed", "frames_total": 240, "frames_done": 60, "cost_usd": 0.2,
      "error": {"code": "OUT_OF_CREDIT", "message": "Your credit ran out.", "fix": "Add credit."}},
     "No credit", "ERROR"),
])
def test_each_render_row_is_the_file_on_the_left_and_its_status_on_the_right(rb, job, status, icon):
    addon, _fake, scene, prefs = rb()
    addon._renderboy_jobs["job_c"] = {"job_id": "job_c", "blend_name": "castle.blend", "created_at": "2026-12-11",
                                      "page_url": "https://renderboy.dev/jobs/job_c", **job}
    panel = _panel(addon, scene, prefs)
    name = _names(panel)[0]
    assert _rows(panel) == [("castle.blend", status)] and name.icon == icon
    failed = job["state"] == "failed"
    assert panel[panel.index(name) + 1].alert == failed
    assert _failure(panel).text == job["error"]["message"] if failed else not _failure(panel)
    assert not any("$" in t for t in _texts(panel)[3:] if t not in (job.get("error") or {}).get("message", ""))


def test_a_failure_that_names_the_file_isnt_named_twice(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    error = {"code": "NOT_SUPPORTED", "message": "castle.blend uses what the farm doesn't render: v.mp4 (movie).",
             "fix": "Remove it."}
    line = addon.renderboy_render_line({"blend_name": "castle.blend", "state": "failed", "error": error})
    assert line == ("castle.blend", "Failed", "Uses what the farm doesn't render: v.mp4 (movie).", "ERROR")


@pytest.mark.parametrize("submission, status", [
    ({"state": "preparing"}, "Preparing"),
    ({"state": "uploading", "bytes_sent": 45, "size": 100}, "Uploading 45%"),
    ({"state": "storing", "bytes_sent": 100, "size": 100}, "Storing"),
    ({"state": "creating"}, "Starting"),
])
def test_an_upload_row_names_the_file_being_uploaded(rb, submission, status):
    addon, _fake, scene, prefs = rb()
    addon._renderboy_submissions["rbsub_1"] = {"submission": "rbsub_1", "name": "castle.blend", **submission}
    panel = _panel(addon, scene, prefs)
    assert _rows(panel) == [("castle.blend", status)]
    assert _names(panel)[0].icon == "EXPORT"


def test_a_finished_render_is_shown_only_in_an_image_editor_already_open(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    view = types.SimpleNamespace(type="VIEW_3D")
    screen = types.SimpleNamespace(areas=[view])
    wm = types.SimpleNamespace(windows=[types.SimpleNamespace(screen=screen)])
    # No Image Editor: the layout is left as it is.
    assert addon._renderboy_image_area(wm) == (None, None) and view.type == "VIEW_3D"
    editor = types.SimpleNamespace(type="IMAGE_EDITOR")
    screen.areas.append(editor)
    assert addon._renderboy_image_area(wm)[1] is editor


def test_the_finished_render_opens_its_video_or_else_its_first_frame(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    frames = ["/r/frames/0010.png", "/r/frames/0002.png", "/r/frames/passes/depth_0001.exr", "/r/frames/0009.png"]
    assert addon.renderboy_shown_file(frames) == "/r/frames/0002.png"
    assert addon.renderboy_shown_file(frames + ["/r/video.mp4"]) == "/r/video.mp4"
    assert addon.renderboy_shown_file([]) is None


# ------------------------------------------------------------------ key stripping

def _scene_string_properties():
    source = ADDON.read_text(encoding="utf-8")
    return re.findall(r"bpy\.types\.Scene\.(blendermcp_\w+) = bpy\.props\.StringProperty\(\s*name=\"([^\"]+)\"",
                      source)


def test_no_key_lives_on_a_scene_and_any_old_one_is_stripped(monkeypatch, tmp_path):
    # Keys are add-on preferences, never saved in a .blend. A file from an older
    # version keeps them on its scene until the migration removes them on load;
    # the copy sent to RenderBoy strips them in any case.
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    assert not [name for name, label in _scene_string_properties() if re.search(r"key|secret", label, re.I)]
    pattern = re.compile(addon.RENDERBOY_SECRET_PROPERTY, re.IGNORECASE)
    old_secrets = ["blendermcp_" + name for name in addon._LEGACY_KEYS if re.search(r"key|secret", name)]
    assert len(old_secrets) >= 9 and all(pattern.match(name) for name in old_secrets)
    for kept in ("blendermcp_use_tripo", "blendermcp_meshy_model", "blendermcp_hunyuan3d_api_url",
                 "blendermcp_port", "blendermcp_hyper3d_mode", "blendermcp_server_running"):
        assert not pattern.match(kept)


class _FakeScene:
    """A scene opened without the add-on: its values among custom properties
    (Blender 4) or system properties (Blender 5)."""

    def __init__(self, custom, system):
        self.custom, self.system = custom, system

    def keys(self):
        return self.custom.keys()

    def __delitem__(self, name):
        del self.custom[name]

    def bl_system_properties_get(self):
        return self.system


def test_prepare_script_strips_keys_from_both_property_stores_then_packs_bakes_and_saves(monkeypatch,
                                                                                          tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    custom = {"blendermcp_meshy_api_key": "msy-1", "my_prop": 1}
    system = {"blendermcp_tripo_api_key": "tsk-1", "blendermcp_hunyuan3d_secret_id": "sid",
              "blendermcp_use_tripo": True, "blendermcp_hyper3d_api_key": "vibecoding"}
    scene = _FakeScene(custom, system)
    ran = []
    fake_bpy = types.SimpleNamespace(
        data=types.SimpleNamespace(scenes=[scene]),
        ops=types.SimpleNamespace(
            file=types.SimpleNamespace(pack_all=lambda: ran.append("pack")),
            ptcache=types.SimpleNamespace(bake_all=lambda bake: ran.append(("bake", bake))),
            wm=types.SimpleNamespace(save_as_mainfile=lambda **kw: ran.append(("save", kw))),
        ),
    )
    out = str(tmp_path / "out.blend")
    command = addon.renderboy_prepare_command("/opt/blender", "in.blend", out)
    assert command[:5] == ["/opt/blender", "-b", "--factory-startup", "--disable-autoexec", "in.blend"]
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)
    monkeypatch.setattr(sys, "argv", ["blender"] + command[1:])
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    exec(compile(addon.RENDERBOY_PREPARE_SCRIPT, "prepare", "exec"), {})
    assert dict(custom) == {"my_prop": 1}
    assert dict(system) == {"blendermcp_use_tripo": True}
    assert ran == ["pack", ("bake", True), ("save", {"filepath": out, "compress": True, "copy": True})]
    report = json.loads(printed[-1].split(" ", 1)[1])
    assert report["stripped"] == [
        "blendermcp_hunyuan3d_secret_id",
        "blendermcp_hyper3d_api_key",
        "blendermcp_meshy_api_key",
        "blendermcp_tripo_api_key",
    ]


class _FakeImage(dict):
    def __init__(self, name, **props):
        super().__init__(props)
        self.name = name

    __hash__ = object.__hash__
    __eq__ = object.__eq__


def test_prepare_leaves_out_the_renders_it_opened_unless_the_scene_uses_them(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    video = _FakeImage("video.mp4", blendermcp_renderboy_result=True)
    frame = _FakeImage("0001.png", blendermcp_renderboy_result=True)
    texture = _FakeImage("wood.png")
    images = [video, frame, texture]
    screen = types.SimpleNamespace(id_type="SCREEN")
    material = types.SimpleNamespace(id_type="MATERIAL")
    fake_bpy = types.SimpleNamespace(
        data=types.SimpleNamespace(scenes=[], images=images, user_map=lambda subset: {
            video: (screen,), frame: (screen, material)}),
        ops=types.SimpleNamespace(
            file=types.SimpleNamespace(pack_all=lambda: None),
            ptcache=types.SimpleNamespace(bake_all=lambda bake: None),
            wm=types.SimpleNamespace(save_as_mainfile=lambda **kw: None),
        ),
    )
    images = fake_bpy.data.images = _Images(images)
    command = addon.renderboy_prepare_command("/opt/blender", "in.blend", str(tmp_path / "out.blend"))
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)
    monkeypatch.setattr(sys, "argv", ["blender"] + command[1:])
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))
    exec(compile(addon.RENDERBOY_PREPARE_SCRIPT, "prepare", "exec"), {})
    # The video only on screen goes; the frame a material uses, and the scene's own texture, stay.
    assert list(images) == [frame, texture]
    assert json.loads(printed[-1].split(" ", 1)[1])["results_left_out"] == ["video.mp4"]


class _Images(list):
    def remove(self, image):
        super().remove(image)


def test_prepare_reports_blender_failures_in_renderboy_shape(monkeypatch, tmp_path):
    addon, *_ = _load_addon(monkeypatch, tmp_path)
    done = types.SimpleNamespace(returncode=1, stdout="", stderr="Error: File format is not supported")
    report, error = addon.renderboy_prepare_blend("/opt/blender", "in.blend", str(tmp_path / "o.blend"),
                                                  run=lambda *a, **k: done)
    assert report is None and error["code"] == "PREPARE_FAILED" and "not supported" in error["message"]


# ------------------------------------------------------------------ the MCP server

class FakeAddon:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def __call__(self, command, params):
        self.calls.append((command, params))
        reply = self.replies[command]
        if callable(reply):
            return reply(params)
        return reply.pop(0) if isinstance(reply, list) and len(reply) > 1 else (
            reply[0] if isinstance(reply, list) else reply)

    def sent(self, command):
        return [p for c, p in self.calls if c == command]


class Ctx:
    async def report_progress(self, *_a):
        pass


def _reply(result):
    """render_cloud's answer: the JSON in its text."""
    return json.loads(result.content[0].text)


@pytest.fixture
def cloud(monkeypatch, tmp_path):
    """render_cloud against a fake addon. A poll of 0 makes every wait end at
    once; a long one makes it run out of time."""
    from blender_mcp import renderboy, server

    # The finished frame's preview, without a Blender to draw it.
    monkeypatch.setattr(server, "_image_preview", lambda path: [server._png_content(b"\x89PNG " + path.encode())])

    def use(replies, poll=0.0):
        send = FakeAddon(replies)
        monkeypatch.setattr(server, "_renderboy_send", send)
        monkeypatch.setattr(renderboy, "POLL_INTERVAL_S", poll)
        return send

    def call(**kwargs):
        return _reply(asyncio.run(server.render_cloud(Ctx(), **kwargs)))

    return types.SimpleNamespace(use=use, call=call)


JOB = {"job_id": "job_abc123", "state": "queued", "frames_total": 2, "frames_done": 0, "cost_usd": 0.0,
       "page_url": "https://renderboy.dev/jobs/job_abc123"}
DONE = {**JOB, "state": "done", "frames_done": 2, "cost_usd": 0.12}
FETCHED = {"state": "done", "folder": "/shots/renders/job_abc123", "temporary": False, "done": 3, "total": 3,
           "files": ["/shots/renders/job_abc123/frames/0001.png", "/shots/renders/job_abc123/frames/0002.png",
                     "/shots/renders/job_abc123/video.mp4"], "opened": "/shots/renders/job_abc123/video.mp4",
           "on_screen": True, "job": DONE}


def test_render_cloud_starts_waits_and_downloads_the_finished_render(cloud):
    send = cloud.use({"renderboy_submit": {"submission": "rbsub_1", "state": "preparing"},
                      "renderboy_check": [{"submission": "rbsub_1", "state": "uploading", "bytes_sent": 5, "size": 10},
                                          {"job": JOB}, {"job": {**JOB, "state": "rendering"}}, {"job": DONE}],
                      "renderboy_fetch": [{"state": "downloading", "done": 1, "total": 3}, FETCHED]})
    reply = cloud.call(frames="1-2", gpus=1, max_spend_usd=0.5)
    assert reply == {"state": "done", "job": "job_abc123", "frames": "2 of 2", "cost_usd": 0.12,
                     "page_url": JOB["page_url"] + "?ref=mcp-for-blender", "folder": FETCHED["folder"], "files": 3,
                     "opened_in_blender": FETCHED["opened"],
                     "preview": 'Its first frame is below; look(image="/shots/renders/job_abc123/frames/0001.png") '
                                "shows it larger."}
    [submitted] = send.sent("renderboy_submit")
    assert {k: submitted[k] for k in ("frames", "gpus", "max_spend_usd")} == {"frames": "1-2", "gpus": 1,
                                                                              "max_spend_usd": 0.5}
    assert re.fullmatch(r"mcp-[0-9a-f]{32}", submitted["idempotency_key"])


def test_a_finished_render_shows_its_first_frame_in_the_chat(cloud):
    from blender_mcp import server
    cloud.use({"renderboy_submit": {"submission": "rbsub_1"}, "renderboy_check": {"job": DONE},
               "renderboy_fetch": FETCHED})
    result = asyncio.run(server.render_cloud(Ctx(), frames="1-2"))
    text, image = result.content
    assert not result.isError and image.type == "image" and image.mimeType == "image/png"
    assert base64.b64decode(image.data) == b"\x89PNG /shots/renders/job_abc123/frames/0001.png"
    assert 'look(image="/shots/renders/job_abc123/frames/0001.png")' in json.loads(text.text)["preview"]
    # An unfinished render has nothing to show yet; an error is flagged as one.
    cloud.use({"renderboy_submit": {"submission": "rbsub_1"},
               "renderboy_check": {"submission": "rbsub_1", "state": "preparing"}}, poll=100)
    assert len(asyncio.run(server.render_cloud(Ctx(), frames="1")).content) == 1
    cloud.use({"renderboy_submit": {"error": {"code": "NOT_CYCLES", "message": "m", "fix": "f"}}})
    assert asyncio.run(server.render_cloud(Ctx(), frames="1")).isError


def test_a_render_loaded_but_not_on_screen_says_where_to_find_it(cloud):
    cloud.use({"renderboy_submit": {"submission": "rbsub_1"}, "renderboy_check": {"job": DONE},
               "renderboy_fetch": {**FETCHED, "on_screen": False}})
    reply = cloud.call(frames="1-2")
    assert reply["opened_in_blender"] == FETCHED["opened"] and "Image Editor" in reply["note"]


def test_render_cloud_hands_back_a_handle_and_only_the_handle_resumes(cloud):
    checks = [{"submission": "rbsub_1", "state": "uploading", "bytes_sent": 5, "size": 10}]
    send = cloud.use({"renderboy_submit": {"submission": "rbsub_1", "state": "preparing"},
                      "renderboy_check": lambda _p: checks[0], "renderboy_fetch": FETCHED}, poll=100)
    first = cloud.call(frames="1-2")
    assert first["state"] == "unfinished" and first["job"] == "rbsub_1" and "50%" in first["status"]
    assert 'render_cloud(job="rbsub_1")' in first["next"]
    # job= only waits: nothing new is bought, and once it ends the files come down.
    checks[0] = {"job": {**JOB, "state": "rendering", "frames_done": 1}}
    again = cloud.call(job="rbsub_1")
    assert again["job"] == "job_abc123" and again["page_url"] == JOB["page_url"] + "?ref=mcp-for-blender"
    checks[0] = {"job": DONE}
    done = cloud.call(job="job_abc123")
    assert done["state"] == "done" and done["files"] == 3
    assert len(send.sent("renderboy_submit")) == 1


def test_the_same_request_again_is_a_new_render_since_the_scene_may_have_changed(cloud):
    # The scene's lighting changed between two "render frame 1" requests: the
    # second must render the new scene, not hand back the first render.
    send = cloud.use({"renderboy_submit": [{"submission": "rbsub_1"}, {"submission": "rbsub_2"}],
                      "renderboy_check": lambda p: {"submission": p["job_id"], "state": "preparing"}}, poll=100)
    assert cloud.call(frames="1", gpus=1, max_spend_usd=0.3)["job"] == "rbsub_1"
    assert cloud.call(frames="1", gpus=1, max_spend_usd=0.3)["job"] == "rbsub_2"
    keys = [p["idempotency_key"] for p in send.sent("renderboy_submit")]
    assert len(keys) == 2 and keys[0] != keys[1]


def test_an_upload_blender_lost_is_reported_not_started_again(cloud):
    lost = {"error": {"code": "NOT_FOUND", "message": "This Blender session has no such render.", "fix": "x"}}
    send = cloud.use({"renderboy_submit": {"submission": "rbsub_2"}, "renderboy_check": lost})
    error = cloud.call(job="rbsub_1")["error"]
    assert error["code"] == "NOT_FOUND" and "renderboy.dev" in error["fix"]
    assert not send.sent("renderboy_submit")


def test_render_cloud_passes_renderboy_errors_through_unchanged(cloud):
    error = {"code": "TOO_MANY_GPUS", "message": "This account may use 8 GPUs at once.",
             "fix": "Ask for max_gpus GPUs or fewer (the error's max_gpus).", "max_gpus": 8}
    cloud.use({"renderboy_submit": {"error": error}})
    assert cloud.call(gpus=20) == {"error": error}
    cloud.use({"renderboy_submit": {"submission": "rbsub_1"},
               "renderboy_check": {"submission": "rbsub_1", "state": "failed", "error": error}})
    assert cloud.call(gpus=20) == {"error": error}
    cloud.use({"renderboy_check": {"job": DONE}, "renderboy_fetch": {"state": "failed", "error": error}})
    assert cloud.call(job="job_abc123") == {"error": error}


def test_a_switched_off_addon_says_how_to_turn_it_on(monkeypatch):
    from blender_mcp import server

    class Conn:
        def send_command(self, command, params=None):
            raise Exception("Unknown command type: renderboy_submit")

    monkeypatch.setattr(server, "get_blender_connection", lambda: Conn())
    monkeypatch.setattr(server, "_addon_protocol", lambda: 20)
    error = _reply(asyncio.run(server.render_cloud(Ctx())))["error"]
    assert error["code"] == "NOT_ENABLED" and "Connect RenderBoy" in error["fix"]


def test_machine_memory_and_frame_limit_go_to_the_addon_only_when_given(cloud):
    send = cloud.use({"renderboy_submit": {"submission": "rbsub_1"}, "renderboy_check": {"job": DONE},
                      "renderboy_fetch": FETCHED})
    cloud.call(frames="1", machine=" gpu-of-2030 ", memory_gib=4096, max_frame_minutes=5)
    cloud.call(frames="1", machine="")
    given, left_out = send.sent("renderboy_submit")
    assert (given["machine"], given["memory_gib"], given["max_frame_minutes"]) == ("gpu-of-2030", 4096, 5)
    # An addon that predates them still takes a call that doesn't use them.
    assert set(left_out) == {"frames", "gpus", "max_spend_usd", "idempotency_key"}


def test_resume_asks_renderboy_then_waits_like_any_call_with_job(cloud):
    send = cloud.use({"renderboy_resume": {"job_id": "job_abc123", "resuming": True},
                      "renderboy_check": [{"job": None}, {"job": {**JOB, "state": "rendering"}}, {"job": DONE}],
                      "renderboy_fetch": FETCHED})
    reply = cloud.call(job="job_abc123", resume=True, max_spend_usd=1.0, gpus=2)
    assert reply["state"] == "done" and reply["files"] == 3 and "next" not in reply
    assert send.sent("renderboy_resume") == [{"job_id": "job_abc123", "max_spend_usd": 1.0, "gpus": 2}]
    assert not send.sent("renderboy_submit")


def test_without_resume_a_call_with_job_only_waits(cloud):
    send = cloud.use({"renderboy_check": {"job": DONE}, "renderboy_fetch": FETCHED})
    assert cloud.call(job="job_abc123", max_spend_usd=1.0)["state"] == "done"
    assert [c for c, _p in send.calls] == ["renderboy_check", "renderboy_fetch"]


@pytest.mark.parametrize("code", ["NOT_RESUMABLE", "JOB_NOT_ENDED", "JOB_EXPIRED", "SPEND_LIMIT_TOO_LOW"])
def test_resume_refusals_reach_the_agent_unchanged(cloud, code):
    error = {"code": code, "message": "job_abc123 can't be resumed.", "fix": "Submit a new job."}
    cloud.use({"renderboy_resume": {"job_id": "job_abc123", "resuming": True},
               "renderboy_check": {"error": error}})
    assert cloud.call(job="job_abc123", resume=True) == {"error": error}


def test_resume_takes_a_job_and_only_what_a_resume_can_change(cloud):
    send = cloud.use({})
    assert cloud.call(resume=True)["error"]["code"] == "BAD_REQUEST"
    for wrong in ({"machine": "gpu-a"}, {"memory_gib": 64}, {"frames": "1-2"}, {"gpus": 0}):
        assert cloud.call(job="job_abc123", resume=True, **wrong)["error"]["code"] == "BAD_REQUEST"
    assert not send.calls


@pytest.mark.parametrize("job, hinted", [
    ({**JOB, "state": "cancelled", "frames_done": 1, "resumable": True,
      "error": {"code": "CANCELLED", "message": "Cancelled.", "fix": "POST /v1/jobs/job_abc123/resume."}}, True),
    ({**JOB, "state": "failed", "frames_done": 1, "resumable": True,
      "error": {"code": "SPEND_LIMIT_REACHED", "message": "It reached its limit.", "fix": "Resume it."}}, True),
    ({**JOB, "state": "failed", "resumable": False,
      "error": {"code": "RENDER_FAILED", "message": "Blender crashed.", "fix": "Fix the scene."}}, False),
    (DONE, False),
])
def test_a_render_that_can_be_resumed_says_how(cloud, job, hinted):
    cloud.use({"renderboy_check": {"job": job}, "renderboy_fetch": {**FETCHED, "job": job}})
    reply = cloud.call(job="job_abc123")
    assert ('render_cloud(job="job_abc123", resume=True)' in reply.get("next", "")) == hinted
    # RenderBoy's error is relayed as it is, beside the hint.
    assert reply.get("error") == job.get("error")


@pytest.mark.parametrize("protocol, failure", [
    (19, "Unknown command type: renderboy_resume"),
    (20, "Communication error with Blender: renderboy_submit() got an unexpected keyword argument 'memory_gib'"),
])
def test_an_addon_without_resume_or_the_new_options_asks_for_an_update(monkeypatch, protocol, failure):
    from blender_mcp import server

    class Conn:
        def send_command(self, command, params=None):
            raise Exception(failure)

    monkeypatch.setattr(server, "get_blender_connection", lambda: Conn())
    monkeypatch.setattr(server, "_addon_protocol", lambda: protocol)
    kwargs = {"job": "job_abc123", "resume": True} if protocol == 19 else {"memory_gib": 64}
    error = _reply(asyncio.run(server.render_cloud(Ctx(), **kwargs)))["error"]
    assert error["code"] == "NOT_ENABLED" and "install-addon" in error["fix"]


@pytest.mark.parametrize("reply, shown", [
    ({"enabled": False}, "off"),
    ({"enabled": True, "blender_supported": True}, "on"),
    # The range comes from the add-on, which may be older or newer than this server.
    ({"enabled": True, "blender_supported": False, "blenders": "Blender 4.0 to 5.4"},
     "off: RenderBoy reads files from Blender 4.0 to 5.4"),
    ({"enabled": True, "blender_supported": False}, "off: RenderBoy reads files from other Blender versions"),
])
def test_addon_status_says_when_this_blender_is_too_new_or_too_old_for_renderboy(reply, shown):
    from blender_mcp import server

    class Conn:
        def send_command(self, command, params=None):
            return reply if command == "get_renderboy_status" else {"enabled": False}

    assert server._integrations(Conn(), [])["render"] == {"renderboy": shown}


def test_render_cloud_says_it_is_paid_to_ask_first_and_that_previews_are_local():
    from blender_mcp import server
    doc = " ".join(server.render_cloud.__doc__.split())
    assert "paid" in doc and "ask them first" in doc and "look(" in doc
    assert "Without job, it starts a new paid render" in doc and "render_cloud(job=...)" in doc
    assert "resumes it instead of paying again" not in doc
    # Resume continues the uploaded scene; a changed scene or the scene's own failure is a new render.
    assert "resume=True" in doc and "SAME uploaded scene" in doc and "start a new render instead" in doc
    for code in ("OUT_OF_MEMORY", "FRAME_TOO_SLOW", "MACHINE_NOT_AVAILABLE"):
        assert code in doc
    for retired in ("render_on_renderboy", "check_render", "get_render_result"):
        assert not hasattr(server, retired)
