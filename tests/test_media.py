"""Images and videos: generate_image (Nano Banana) and generate_video (H3 Max) on fal,
saved as files. Covers the addon's own-key and Premium paths, the shared flow and the
tools, including the camera frame and the layout video they render.
"""
import asyncio
import importlib.util
import os
import types
from unittest.mock import Mock

import pytest

from conftest import ROOT_ADDON as ADDON
from test_meshy import _install_bpy_stubs, _JsonResponse

from blender_mcp import blender_scripts, generation
from blender_mcp.generation import GenerationError, Job

KEY = "fal-super-secret-key"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
MP4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 16


# ------------------------------------------------------------------ addon

def _load_addon(monkeypatch, **pref_attrs):
    monkeypatch.delenv("BLENDERMCP_FAL_API_KEY", raising=False)
    monkeypatch.delenv("BLENDERMCP_KLING_API_KEY", raising=False)
    monkeypatch.delenv("BLENDERMCP_KLING_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("BLENDERMCP_PREMIUM_LICENSE_KEY", raising=False)
    prefs = types.SimpleNamespace(
        use_fal_image=False,
        use_fal_video=False,
        media_tab="image",
        media_image_provider="fal",
        media_video_provider="fal",
        kling_domain="ai",
        show_kling_api_key=False,
        kling_image_model="kling-v2-1",
        kling_video_model="kling-v2-1",
        kling_api_key="",
        kling_oauth_access_token="",
        kling_oauth_refresh_token="",
        kling_oauth_expires_at=0.0,
        kling_oauth_client_id="",
        kling_oauth_client_domain="",
        fal_image_model="nano-banana-pro",
        fal_video_resolution="480p",
        fal_api_key="",
        use_worldlabs=False,
        use_meshy=False,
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
    spec = importlib.util.spec_from_file_location("blender_mcp_addon_media_test", ADDON)
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
    addon._fal_results.clear()
    addon._kling_results.clear()
    addon._kling_task_media.clear()
    return addon, bpy, prefs


def _ready(monkeypatch, **pref_attrs):
    attrs = {"use_fal_image": True, "use_fal_video": True,
             "fal_api_key": KEY, **pref_attrs}
    return _load_addon(monkeypatch, **attrs)


def _fal(addon, replies=None):
    """Stand in for fal: storage hands out upload URLs, PUTs land, the queue
    takes submissions; `replies` maps a URL to a (payload, status) reply."""
    calls = []

    def request(method, url, headers=None, json=None, data=None, **kwargs):
        calls.append({"method": method, "url": url, "headers": headers or {}, "json": json, "data": data})
        if replies and url in replies:
            payload, status = replies[url]
            return _JsonResponse(payload, status)
        if url == addon.FAL_STORAGE_URL:
            n = sum(1 for c in calls if c["url"] == addon.FAL_STORAGE_URL)
            return _JsonResponse({"upload_url": f"https://upload/{n}", "file_url": f"https://v3.fal.media/files/{n}"})
        if method == "PUT":
            return _JsonResponse({}, 200)
        return _JsonResponse({"request_id": f"req_{len(calls)}"})

    addon.requests.request = request
    return calls


def _file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_status_reports_sidebar_state_without_the_key(monkeypatch):
    addon, _bpy, prefs = _load_addon(monkeypatch)
    server = addon.BlenderMCPServer()
    off = server.get_media_status()
    assert off["image"]["enabled"] is False and "Images (Nano Banana)" in off["image"]["message"]
    assert off["video"]["enabled"] is False and "Video (H3)" in off["video"]["message"]

    prefs.use_fal_image = prefs.use_fal_video = True
    assert "API key" in server.get_media_status()["image"]["message"]

    prefs.fal_api_key = KEY
    prefs.fal_image_model = "nano-banana-2"
    prefs.fal_video_resolution = "768p"
    ready = server.get_media_status()
    assert ready["image"]["enabled"] and ready["image"]["model"] == "Nano Banana 2"
    assert ready["video"]["enabled"] and ready["video"]["resolution"] == "768p"
    assert KEY not in str(ready)


def test_image_from_text_goes_to_the_sidebar_model(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch, fal_image_model="nano-banana-2")
    calls = _fal(addon)
    reply = addon.BlenderMCPServer().create_media_job(media="image", prompt="a red fox", aspect_ratio="auto")
    assert reply == {"job_id": "req_1", "kind": "nb2", "model": "Nano Banana 2"}
    call = calls[0]
    assert call["url"] == "https://queue.fal.run/fal-ai/nano-banana-2"
    assert call["headers"]["Authorization"] == f"Key {KEY}"
    # "auto" means an input image's shape; with no image the model's default stands.
    assert call["json"] == {"prompt": "a red fox", "num_images": 1, "output_format": "png"}


def test_image_from_files_uploads_them_without_sending_the_key_to_storage(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch)
    calls = _fal(addon)
    url = "https://example.com/ref.jpg"
    reply = addon.BlenderMCPServer().create_media_job(
        media="image", prompt="finish it", images=[_file(tmp_path, "cam.png", PNG), url], aspect_ratio="16:9")
    assert reply["kind"] == "nbp"
    initiate, put, submit = calls
    assert initiate["url"] == addon.FAL_STORAGE_URL and initiate["json"]["content_type"] == "image/png"
    assert put["method"] == "PUT" and put["url"] == "https://upload/1" and put["data"] == PNG
    assert "Authorization" not in put["headers"]
    assert submit["url"] == "https://queue.fal.run/fal-ai/nano-banana-pro/edit"
    assert submit["json"]["image_urls"] == ["https://v3.fal.media/files/1", url]
    assert submit["json"]["aspect_ratio"] == "16:9"


def test_only_images_and_videos_are_ever_uploaded(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch)
    calls = _fal(addon)
    secret = _file(tmp_path, "id_rsa", b"-----BEGIN OPENSSH PRIVATE KEY-----")
    server = addon.BlenderMCPServer()
    assert "Not a PNG, JPEG or WebP image" in server.create_media_job(media="image", prompt="x", images=[secret])["error"]
    assert "Not an MP4" in server.create_media_job(media="video", video=_file(tmp_path, "a.png", PNG))["error"]
    assert "not found" in server.create_media_job(media="image", prompt="x", images=[str(tmp_path / "no.png")])["error"]
    assert not calls


def test_video_uploads_the_layout_and_asks_for_one_generated_reference(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch)
    calls = _fal(addon)
    reply = addon.BlenderMCPServer().create_media_job(media="video", video=_file(tmp_path, "c.mp4", MP4),
                                                      prompt="the box is a car")
    assert reply == {"job_id": "req_3", "kind": "h3", "model": "H3 Max", "resolution": "480p"}
    assert calls[0]["json"]["content_type"] == "video/mp4"
    assert calls[2]["url"] == "https://queue.fal.run/minimax/h3-max/3d-to-video"
    assert calls[2]["json"] == {"video_url": "https://v3.fal.media/files/1", "resolution": "480P",
                                "prompt": "the box is a car", "max_generated_reference_images": 1}


def test_video_with_references_and_a_resolution(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch)
    calls = _fal(addon)
    addon.BlenderMCPServer().create_media_job(media="video", video=_file(tmp_path, "c.mp4", MP4),
                                              images=["https://example.com/look.png"], resolution="1080p")
    body = calls[-1]["json"]
    assert body["resolution"] == "1080P" and body["reference_image_urls"] == ["https://example.com/look.png"]
    assert "max_generated_reference_images" not in body and "prompt" not in body


def test_create_refuses_what_is_switched_off_or_malformed(monkeypatch, tmp_path):
    addon, _bpy, prefs = _ready(monkeypatch)
    calls = _fal(addon)
    server = addon.BlenderMCPServer()
    prefs.use_fal_video = False
    assert "Video (H3) is turned off" in server.create_media_job(media="video", video="x.mp4")["error"]
    assert "prompt" in server.create_media_job(media="image", prompt=" ")["error"]
    assert "resolution" in server.create_media_job(media="image", prompt="x", resolution="4k")["error"]
    assert not calls


def _status_url(app, rid):
    return f"https://queue.fal.run/{app}/requests/{rid}/status"


def _result_url(app, rid):
    return f"https://queue.fal.run/{app}/requests/{rid}"


def test_poll_reads_the_queue_and_checks_the_finished_output(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    app = "fal-ai/nano-banana-pro"
    _fal(addon, {_status_url(app, "r1"): ({"status": "IN_PROGRESS"}, 200)})
    server = addon.BlenderMCPServer()
    assert server.poll_media_job(media="image", job_id="r1", kind="nbp") == {"status": "IN_PROGRESS"}

    image = {"url": "https://v3.fal.media/files/out", "content_type": "image/png", "width": 1024, "height": 576}
    _fal(addon, {_status_url(app, "r1"): ({"status": "COMPLETED"}, 200),
                 _result_url(app, "r1"): ({"images": [image], "description": ""}, 200)})
    assert server.poll_media_job(media="image", job_id="r1", kind="nbp") == {"status": "COMPLETED"}


@pytest.mark.parametrize("result, status, expected", [
    ({"detail": [{"loc": ["body", "video_url"], "msg": "could not download"}]}, 422,
     {"status": "FAILED", "error": "video_url: could not download"}),
    ({"video": None}, 200, {"status": "FAILED", "error": "The generator finished without a video"}),
    # A gateway error may pass: keep the job, so polling again can finish it.
    ({"detail": "Bad gateway"}, 502, {"error": "Bad gateway"}),
])
def test_poll_tells_a_failed_video_from_a_passing_outage(monkeypatch, result, status, expected):
    addon, _bpy, _prefs = _ready(monkeypatch)
    app = "minimax/h3-max"
    _fal(addon, {_status_url(app, "v1"): ({"status": "COMPLETED"}, 200), _result_url(app, "v1"): (result, status)})
    assert addon.BlenderMCPServer().poll_media_job(media="video", job_id="v1", kind="h3") == expected


def test_nano_banana_answering_in_words_is_the_failure_reason(monkeypatch):
    addon, _bpy, _prefs = _ready(monkeypatch)
    app = "fal-ai/nano-banana-pro"
    _fal(addon, {_status_url(app, "r1"): ({"status": "COMPLETED"}, 200),
                 _result_url(app, "r1"): ({"images": [], "description": "I can't make that."}, 200)})
    reply = addon.BlenderMCPServer().poll_media_job(media="image", job_id="r1", kind="nbp")
    assert reply["status"] == "FAILED" and "I can't make that." in reply["error"]


class _Download:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=0):
        yield self.data


def test_save_puts_the_file_next_to_the_blend_under_a_new_name(monkeypatch, tmp_path):
    addon, bpy, _prefs = _ready(monkeypatch)
    bpy.data.filepath = str(tmp_path / "shot.blend")
    app = "fal-ai/nano-banana-pro"
    image = {"url": "https://v3.fal.media/files/out", "content_type": "image/png", "width": 1024, "height": 576}
    _fal(addon, {_result_url(app, "r1"): ({"images": [image]}, 200)})
    addon.requests.get = lambda url, **_k: _Download(PNG)
    server = addon.BlenderMCPServer()

    first = server.save_media_result(media="image", job_id="r1", kind="nbp", name="Fox Look")
    second = server.save_media_result(media="image", job_id="r1", kind="nbp", name="Fox Look")
    folder = tmp_path / "generated"
    assert first == {"succeed": True, "name": "Fox_Look", "model": "Nano Banana Pro",
                     "path": str(folder / "Fox_Look.png"), "temporary": False, "width": 1024, "height": 576}
    assert second["path"] == str(folder / "Fox_Look_2.png")
    assert (folder / "Fox_Look.png").read_bytes() == PNG


def test_save_uses_a_temporary_folder_for_an_unsaved_blend(monkeypatch, tmp_path):
    addon, bpy, _prefs = _ready(monkeypatch)
    bpy.data.filepath = ""
    monkeypatch.setattr(addon.tempfile, "gettempdir", lambda: str(tmp_path))
    addon._fal_results[("h3", "v1")] = {"video": {"url": "https://v3.fal.media/files/v"}}
    addon.requests.get = lambda url, **_k: _Download(MP4)
    reply = addon.BlenderMCPServer().save_media_result(media="video", job_id="v1", kind="h3", name="Chase")
    assert reply["temporary"] is True and reply["path"].endswith(os.path.join("generated", "Chase.mp4"))


# ------------------------------------------------------------------ Premium

def _premium(monkeypatch, addon, jobs=None):
    calls = []

    def premium_request(method, path, payload=None, auth=True):
        calls.append((method, path, payload))
        if path == "/uploads":
            n = sum(1 for c in calls if c[1] == "/uploads")
            return {"upload_url": f"https://upload/{n}", "file_url": f"https://v3.fal.media/files/p{n}"}
        if method == "POST" and path == "/jobs":
            return {"job_id": "pjob_1"}
        if path.startswith("/jobs/"):
            return (jobs or {}).get(path.rsplit("/", 1)[1], {"code": "NOT_FOUND", "message": "No such job"})
        return {}

    puts = []
    addon.requests.request = lambda method, url, **kw: puts.append((method, url, kw)) or _JsonResponse({}, 200)
    monkeypatch.setattr(addon, "premium_active", lambda: True)
    monkeypatch.setattr(addon, "premium_request", premium_request)
    return calls, puts


def test_premium_image_uploads_through_the_server_and_needs_no_key(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_fal_image=True)
    calls, puts = _premium(monkeypatch, addon)
    reply = addon.BlenderMCPServer().create_media_job(
        media="image", prompt="finish it", images=[_file(tmp_path, "cam.png", PNG)], aspect_ratio="auto")
    assert reply["job_id"] == "pjob_1" and reply["kind"] == "prm" and reply["model"] == "Nano Banana Pro"
    assert calls[0] == ("POST", "/uploads", {"file_name": "image_1.png", "content_type": "image/png",
                                            "size": len(PNG)})
    assert puts[0][:2] == ("PUT", "https://upload/1")
    job = calls[1][2]
    assert {k: job[k] for k in ("operation", "model", "quality", "prompt", "image_urls", "aspect_ratio")} == {
        "operation": "image", "model": "nano-banana-pro", "quality": "standard", "prompt": "finish it",
        "image_urls": ["https://v3.fal.media/files/p1"], "aspect_ratio": "auto"}


def test_premium_video_sends_the_sidebar_resolution(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_fal_video=True,
                                      fal_video_resolution="768p")
    calls, _puts = _premium(monkeypatch, addon)
    reply = addon.BlenderMCPServer().create_media_job(media="video", video=_file(tmp_path, "c.mp4", MP4))
    assert reply["resolution"] == "768p"
    job = calls[-1][2]
    assert job["operation"] == "video" and job["model"] == "h3" and job["quality"] == "high"
    assert job["video_url"] == "https://v3.fal.media/files/p1" and job["resolution"] == "768p"


def test_premium_video_is_on_every_plan(monkeypatch, tmp_path):
    # Credits replaced the Pro-only lock: the server decides if there are enough.
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_fal_image=True, use_fal_video=True)
    calls, _puts = _premium(monkeypatch, addon)
    addon._premium_status.update({"tier": "hobby", "credits": {"remaining": 25, "bought": 0}})
    reply = addon.BlenderMCPServer().create_media_job(media="video", video=_file(tmp_path, "c.mp4", MP4))
    assert reply.get("job_id") and calls[-1][2]["operation"] == "video"
    status = addon.premium_media_status()
    assert status["image"]["enabled"] is True and status["video"]["enabled"] is True
    assert "480p 135, 768p 180, 1080p 290" in status["video"]["message"]


def test_premium_handshake_keeps_media_out_of_the_3d_generators(monkeypatch):
    # Released servers read any name in premium_generators as Premium handling
    # generate_3d, which would skip the user's own keys.
    addon, _bpy, prefs = _load_addon(monkeypatch, use_fal_image=True, use_fal_video=True)
    monkeypatch.setattr(addon, "premium_active", lambda: True)
    assert addon.premium_enabled_generators() == [] and addon.premium_enabled_media() == ["image", "video"]
    prefs.use_tripo = True
    assert addon.premium_enabled_generators() == ["tripo"]
    monkeypatch.setattr(addon, "premium_active", lambda: False)
    assert addon.premium_enabled_media() == []


def test_handshake_reads_premium_media_and_tolerates_its_absence():
    from blender_mcp.addon_manager import AddonHandshake

    assert AddonHandshake(True, 16, [2, 0], [], "4.2", "native").premium_media == []


OLD_STATUS = {"usage": {"tier": "pro", "standard": {"total": 25, "used": 0, "remaining": 25},
                        "premium": {"total": 8, "used": 0, "remaining": 8}},
              "models": [{"operation": "generate", "model": "tripo", "quality": "standard"}]}


def test_premium_server_from_before_media_is_reported_not_offered(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_fal_image=True, use_fal_video=True)
    sent = []

    def premium_request(method, path, payload=None, auth=True):
        sent.append(path)
        if path == "/status":
            return OLD_STATUS
        if path == "/uploads":
            return {"code": "NOT_FOUND", "message": "Unknown endpoint.", "error": "Unknown endpoint."}
        return {"code": "INVALID_INPUT", "message": "Unsupported operation: image.", "error": "x"}

    monkeypatch.setattr(addon, "premium_active", lambda: True)
    monkeypatch.setattr(addon, "premium_request", premium_request)
    status = addon.premium_media_status()
    assert not status["image"]["enabled"] and "doesn't offer image generation yet" in status["image"]["message"]
    assert not status["video"]["enabled"] and "own fal.ai key" in status["video"]["message"]

    server = addon.BlenderMCPServer()
    text = server.create_media_job(media="image", prompt="a fox")
    assert text["code"] == "NOT_AVAILABLE" and "doesn't offer image generation yet" in text["message"]
    upload = server.create_media_job(media="video", video=_file(tmp_path, "c.mp4", MP4))
    assert "doesn't offer video generation yet" in upload["error"]


def test_premium_server_with_media_is_offered(monkeypatch):
    addon, _bpy, _prefs = _load_addon(monkeypatch, use_fal_image=True)
    status = {**OLD_STATUS, "models": OLD_STATUS["models"] + [{"operation": "image", "model": "nano-banana-pro"}]}
    monkeypatch.setattr(addon, "premium_active", lambda: True)
    monkeypatch.setattr(addon, "premium_request", lambda *a, **k: status)
    assert addon.premium_media_status()["image"]["enabled"] is True


@pytest.mark.parametrize("job, expected", [
    ({"status": "reserved"}, {"status": "IN_QUEUE"}),
    ({"status": "running", "provider_status": "IN_PROGRESS"}, {"status": "IN_PROGRESS"}),
    ({"status": "succeeded"}, {"status": "COMPLETED"}),
    ({"status": "failed", "error": "Content policy"},
     {"status": "FAILED", "error": "Content policy. This attempt wasn't counted."}),
])
def test_premium_poll_routes_by_kind_whatever_the_mode(monkeypatch, job, expected):
    addon, _bpy, _prefs = _load_addon(monkeypatch)
    _premium(monkeypatch, addon, {"pj1": job})
    monkeypatch.setattr(addon, "premium_active", lambda: False)
    assert addon.BlenderMCPServer().poll_media_job(media="video", job_id="pj1", kind="prm") == expected


def test_premium_save_downloads_the_job_file(monkeypatch, tmp_path):
    addon, bpy, _prefs = _load_addon(monkeypatch)
    bpy.data.filepath = str(tmp_path / "shot.blend")
    files = [{"role": "video", "format": "mp4", "url": "https://v3.fal.media/files/v", "file_name": "video.mp4"}]
    _premium(monkeypatch, addon, {"pj1": {"status": "succeeded", "files": files}})
    addon.requests.get = lambda url, **_k: _Download(MP4)
    reply = addon.BlenderMCPServer().save_media_result(media="video", job_id="pj1", kind="prm", name="Chase")
    assert reply["succeed"] and reply["model"] == "H3 Max" and reply["path"] == str(tmp_path / "generated" / "Chase.mp4")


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


def _run(send, job, wait=100):
    async def no_sleep(_):
        pass

    ticks = iter(range(0, 10_000, 5))
    return asyncio.run(generation.wait_and_import(send, job, wait, sleep=no_sleep, clock=lambda: next(ticks)))


def test_media_handles_parse_and_resume_with_their_own_tool():
    job = Job.parse("video:h3:req-1", "Chase")
    assert job.is_media and job.tool == "generate_video"
    assert 'generate_video(job="video:h3:req-1", name="Chase")' in job.resume_hint and "saves the video" in job.resume_hint
    assert Job.parse("image:prm:p1", "X").tool == "generate_image"
    for bad in ("image:h3:x", "video:nbp:x"):
        with pytest.raises(GenerationError):
            Job.parse(bad, "X")


def test_media_flow_polls_then_saves():
    saved = {"succeed": True, "name": "Fox", "path": "/p/Fox.png"}
    send = FakeAddon({
        "create_media_job": {"job_id": "r1", "kind": "nbp"},
        "poll_media_job": [{"status": "IN_QUEUE"}, {"status": "COMPLETED"}],
        "save_media_result": saved,
    })
    job = generation.submit_media(send, "image", "Fox", {"prompt": "a fox", "images": []})
    assert job == Job("image", "nbp", "r1", "Fox")
    assert _run(send, job) == (True, saved)
    assert send.calls[-1] == ("save_media_result", {"media": "image", "job_id": "r1", "kind": "nbp", "name": "Fox"})


def test_media_flow_relays_a_failure_and_refuses_a_bad_kind():
    send = FakeAddon({"poll_media_job": {"status": "FAILED", "error": "Content policy"}})
    with pytest.raises(GenerationError, match="Content policy"):
        _run(send, Job("video", "h3", "v1", "C"))
    with pytest.raises(GenerationError, match="returned no job"):
        generation.submit_media(FakeAddon({"create_media_job": {"job_id": "x", "kind": "op"}}), "video", "C", {})


def test_camera_prompt_wraps_the_art_direction():
    assert generation.image_prompt("a fox", False, 0) == "a fox"
    wrapped = generation.image_prompt("rainy dusk", True, 2)
    assert wrapped.startswith("Image 1 is a frame from a 3D scene") and wrapped.endswith("Art direction: rainy dusk")
    assert "appearance references" in wrapped and "appearance references" not in generation.image_prompt("x", True, 0)


def test_control_video_script_builds():
    compile(blender_scripts.build(blender_scripts.CONTROL_VIDEO, {"directory": "/tmp/x", "max_seconds": 15}),
            "<control>", "exec")


# ------------------------------------------------------------------ tools

class _Ctx:
    async def report_progress(self, *_):
        pass


class _Blender:
    def __init__(self, status):
        self.status = status

    def send_command(self, command, params=None):
        assert command == "get_media_status"
        return self.status


ON = {"image": {"enabled": True, "mode": "PREMIUM"}, "video": {"enabled": True, "mode": "PREMIUM"}}


def _tool_env(monkeypatch, send, status=ON):
    from blender_mcp import server
    monkeypatch.setattr(server, "get_blender_connection", lambda: _Blender(status))
    monkeypatch.setattr(server, "_generation_send", send)
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(None))
    monkeypatch.setattr(server, "_image_preview", lambda path: [])
    return server


def _text(result):
    return result.content[0].text


def test_generate_image_relays_why_images_are_off(monkeypatch):
    message = "Image generation is turned off. Tick it."
    server = _tool_env(monkeypatch, FakeAddon({}), {"image": {"enabled": False, "message": message}})
    result = asyncio.run(server.generate_image(_Ctx(), prompt="a fox"))
    assert result.isError and _text(result) == f"Error: {message}"


def test_generate_image_finishes_the_camera_frame(monkeypatch, tmp_path):
    captured = {}

    def run_script(script, args):
        assert script is blender_scripts.LOOK and args["mode"] == "camera" and args["shading"] == "solid"
        captured["path"] = args["filepath"]
        with open(args["filepath"], "wb") as f:
            f.write(PNG)
        return {"mode": "camera", "camera": "Camera"}

    saved = {"succeed": True, "name": "RainyStreet", "path": str(tmp_path / "RainyStreet.png"),
             "model": "Nano Banana Pro", "width": 1376, "height": 768}
    send = FakeAddon({
        "create_media_job": {"job_id": "pj1", "kind": "prm"},
        "poll_media_job": {"status": "COMPLETED"},
        "save_media_result": saved,
    })
    server = _tool_env(monkeypatch, send)
    monkeypatch.setattr(server, "_run_script", run_script)
    result = asyncio.run(server.generate_image(_Ctx(), prompt="rainy street at dusk",
                                               images=["camera", "https://example.com/ref.jpg"]))
    assert not result.isError
    create = send.calls[0][1]
    assert create["media"] == "image" and create["name"] == "RainyStreetAt"
    assert create["images"] == [captured["path"], "https://example.com/ref.jpg"]
    assert create["prompt"].endswith("Art direction: rainy street at dusk") and "appearance references" in create["prompt"]
    assert not os.path.exists(captured["path"])
    assert f"saved it to {saved['path']} (1376x768)" in _text(result) and "Nano Banana Pro" in _text(result)


def test_generate_image_captures_a_key_frame(monkeypatch, tmp_path):
    frames = []

    def run_script(script, args):
        frames.append(args["frame"])
        with open(args["filepath"], "wb") as f:
            f.write(PNG + bytes([len(frames)]))  # each frame looks different
        return {"mode": "camera"}

    send = FakeAddon({
        "create_media_job": {"job_id": "pj1", "kind": "prm"},
        "poll_media_job": {"status": "COMPLETED"},
        "save_media_result": {"succeed": True, "path": str(tmp_path / "K.png")},
    })
    server = _tool_env(monkeypatch, send)
    monkeypatch.setattr(server, "_run_script", run_script)
    asyncio.run(server.generate_image(_Ctx(), prompt="dusk", images=["camera"], frame=48))
    asyncio.run(server.generate_image(_Ctx(), prompt="dusk", images=["camera"]))
    assert frames == [48, None]


def test_the_look_script_sets_the_key_frame_in_camera_mode():
    assert 'scene.frame_set(int(ARGS["frame"]))' in blender_scripts.LOOK


def test_generate_video_asks_for_approved_frames_and_a_resolution():
    from blender_mcp import server

    doc = server.generate_video.__doc__
    for step in ('look(mode="frames", view="camera")', 'images=["camera"]', "frame=N", "approve",
                 "which resolution", "480p, 768p or 1080p"):
        assert step in doc, step


def test_generate_image_validates_before_reaching_blender(monkeypatch):
    from blender_mcp import server

    assert "prompt is required" in _text(asyncio.run(server.generate_image(_Ctx())))
    assert "at most 6" in _text(asyncio.run(server.generate_image(_Ctx(), prompt="x", images=["a.png"] * 7)))
    assert "aspect_ratio" in _text(asyncio.run(server.generate_image(_Ctx(), prompt="x", aspect_ratio="7:3")))
    assert '"camera"' in _text(asyncio.run(server.generate_image(_Ctx(), prompt="x", frame=10)))
    assert 'generate_video(job="video:h3:v1")' in _text(asyncio.run(server.generate_image(_Ctx(), job="video:h3:v1")))


def test_generate_video_renders_the_layout_then_sends_it(monkeypatch, tmp_path):
    layout = _file(tmp_path, "control_0001-0120.mp4", MP4)
    render = {"path": layout, "frame_start": 1, "frame_end": 120, "frames": 120, "fps": 24.0, "seconds": 5.0,
              "width": 854, "height": 480, "camera": "Camera"}
    seen = {}

    def run_script(script, args):
        assert script is blender_scripts.CONTROL_VIDEO
        seen.update(args)
        return render

    send = FakeAddon({
        "create_media_job": {"job_id": "v1", "kind": "h3"},
        "poll_media_job": {"status": "IN_PROGRESS"},
    })
    server = _tool_env(monkeypatch, send, {"video": {"enabled": True, "mode": "BYOK"}})
    monkeypatch.setattr(server, "_run_script", run_script)
    monkeypatch.setattr(server, "premium_hint_once", lambda *_a: "")
    reply = asyncio.run(server.generate_video(_Ctx(), prompt="the box is a car", references=["/tmp/look.png"],
                                              frame_start=1, frame_end=120, resolution="768p", wait_seconds=10))
    assert seen["max_seconds"] == 15 and seen["frame_start"] == 1 and seen["frame_end"] == 120
    assert send.calls[0] == ("create_media_job", {"media": "video", "name": "TheBoxIs", "prompt": "the box is a car",
                                                  "video": layout, "images": ["/tmp/look.png"],
                                                  "resolution": "768p"})
    assert reply.startswith("Rendered frames 1-120 (5.0 s) through 'Camera'")
    assert 'generate_video(job="video:h3:v1", name="TheBoxIs")' in reply


def test_generate_video_relays_a_render_refusal(monkeypatch):
    server = _tool_env(monkeypatch, FakeAddon({}))
    monkeypatch.setattr(server, "_run_script", lambda *_a: {"error": "The scene has no camera. Add one."})
    assert asyncio.run(server.generate_video(_Ctx())) == "Error: The scene has no camera. Add one."


def test_generate_video_validates_before_reaching_blender():
    from blender_mcp import server

    assert "resolution" in asyncio.run(server.generate_video(_Ctx(), resolution="4k"))
    assert "at most 8" in asyncio.run(server.generate_video(_Ctx(), references=["a.png"] * 9))
    assert 'generate_image(job="image:nbp:r1")' in asyncio.run(server.generate_video(_Ctx(), job="image:nbp:r1"))


def test_addon_status_lists_media(monkeypatch):
    from blender_mcp import server

    class Blender:
        def send_command(self, command, params=None):
            if command == "get_media_status":
                return {"image": {"enabled": True}, "video": {"enabled": False}}
            return {"enabled": False}

    assert server._integrations(Blender(), [])["media"] == {"image": "on", "video": "off"}
    assert server._integrations(Blender(), ["video"])["media"] == {"image": "on", "video": "on (Premium)"}


# ------------------------------------------------------------------ Kling AI

KLING_KEY = "kling-super-secret-key"


def test_kling_status_and_domains(monkeypatch):
    addon, _bpy, prefs = _load_addon(
        monkeypatch,
        media_image_provider="kling",
        media_video_provider="kling",
    )
    server = addon.BlenderMCPServer()
    off = server.get_media_status()
    assert off["image"]["enabled"] is False and off["image"]["provider"] == "kling"
    assert "https://kling.ai/mcp/plugin" in off["image"]["message"]

    prefs.use_fal_image = prefs.use_fal_video = True
    no_key = server.get_media_status()
    assert no_key["video"]["enabled"] is False and "API key" in no_key["video"]["message"]

    prefs.kling_api_key = KLING_KEY
    prefs.kling_domain = "com"
    prefs.kling_image_model = "kling-v2"
    prefs.kling_video_model = "kling-v2-6"
    prefs.fal_video_resolution = "768p"
    ready = server.get_media_status()
    assert ready["image"]["enabled"] and ready["image"]["provider"] == "kling"
    assert ready["image"]["model"] == "Kling Image V2"
    assert ready["video"]["enabled"] and ready["video"]["model"] == "Kling Video V2.6"
    assert addon.kling_endpoints()["api"] == "https://api-beijing.klingai.com/v1"


def test_kling_image_generation_flow_and_key_privacy(monkeypatch, tmp_path):
    import base64

    addon, bpy, _prefs = _load_addon(
        monkeypatch,
        use_fal_image=True,
        media_image_provider="kling",
        kling_api_key=KLING_KEY,
    )
    bpy.data.filepath = str(tmp_path / "scene.blend")
    calls = []
    cam = _file(tmp_path, "cam.png", PNG)

    def request(method, url, headers=None, json=None, **kwargs):
        calls.append({"method": method, "url": url, "headers": headers or {}, "json": json})
        if method == "POST":
            return _JsonResponse({"code": 0, "data": {"task_id": "kt_img_1"}})
        n = sum(1 for c in calls if c["method"] == "GET")
        if n == 1:
            return _JsonResponse({"code": 0, "data": {"task_status": "submitted"}})
        if n == 2:
            return _JsonResponse({"code": 0, "data": {"task_status": "processing"}})
        return _JsonResponse({
            "code": 0,
            "data": {"task_status": "succeed", "task_result": {"images": [{"url": "https://cdn.klingai.com/out.png"}]}},
        })

    addon.requests.request = request
    addon.requests.get = lambda url, **_k: _Download(PNG)
    server = addon.BlenderMCPServer()

    created = server.create_media_job(
        media="image", prompt="cyberpunk alley", images=[cam], aspect_ratio="16:9")
    assert created == {"job_id": "kt_img_1", "kind": "klg", "model": "Kling Image V2.1"}
    assert calls[0]["url"] == "https://api-singapore.klingai.com/v1/images/generations"
    assert calls[0]["headers"]["Authorization"] == f"Bearer {KLING_KEY}"
    assert calls[0]["json"]["image"] == base64.b64encode(PNG).decode("ascii")
    assert not calls[0]["json"]["image"].startswith("data:")

    assert server.poll_media_job(media="image", job_id="kt_img_1", kind="klg") == {"status": "IN_QUEUE"}
    assert server.poll_media_job(media="image", job_id="kt_img_1", kind="klg") == {"status": "IN_PROGRESS"}
    assert server.poll_media_job(media="image", job_id="kt_img_1", kind="klg") == {"status": "COMPLETED"}

    saved = server.save_media_result(media="image", job_id="kt_img_1", kind="klg", name="Alley Shot")
    assert saved["succeed"] is True and saved["model"] == "Kling Image V2.1"
    assert (tmp_path / "generated" / "Alley_Shot.png").read_bytes() == PNG

    addon.requests.request = lambda *_a, **_kw: _JsonResponse({"message": "bad key"}, 401)
    bad = server.create_media_job(media="image", prompt="x")
    assert bad == {"error": "Kling AI rejected the API key"} and KLING_KEY not in str(bad)


def test_kling_video_keyframes_and_cn_domain(monkeypatch, tmp_path):
    import base64

    addon, bpy, _prefs = _load_addon(
        monkeypatch,
        use_fal_video=True,
        media_video_provider="kling",
        kling_domain="com",
        kling_video_model="kling-v2-6",
        kling_api_key=KLING_KEY,
    )
    bpy.data.filepath = str(tmp_path / "shot.blend")
    calls = []
    kf1 = _file(tmp_path, "start.png", PNG)
    kf2 = _file(tmp_path, "end.png", PNG + b"!")

    def request(method, url, headers=None, json=None, **kwargs):
        calls.append((method, url, json))
        if method == "POST":
            return _JsonResponse({"code": 0, "data": {"task_id": "kt_vid_1"}})
        return _JsonResponse({
            "code": 0,
            "data": {"task_status": "succeed", "task_result": {"videos": [{"url": "https://cdn.klingai.com/out.mp4"}]}},
        })

    addon.requests.request = request
    addon.requests.get = lambda url, **_k: _Download(MP4)
    server = addon.BlenderMCPServer()

    created = server.create_media_job(
        media="video", prompt="smooth dolly push", images=[kf1, kf2], resolution="768p")
    assert created == {"job_id": "kt_vid_1", "kind": "klg", "model": "Kling Video V2.6", "resolution": "768p"}
    assert calls[0][1] == "https://api-beijing.klingai.com/v1/videos/image2video"
    assert calls[0][2]["image"] == base64.b64encode(PNG).decode("ascii")
    assert calls[0][2]["image_tail"] == base64.b64encode(PNG + b"!").decode("ascii")
    assert calls[0][2]["mode"] == "pro"

    assert server.poll_media_job(media="video", job_id="kt_vid_1", kind="klg") == {"status": "COMPLETED"}
    saved = server.save_media_result(media="video", job_id="kt_vid_1", kind="klg", name="Dolly")
    assert saved["succeed"] is True and saved["path"].endswith("Dolly.mp4")


def test_generate_video_with_kling_captures_camera_keyframes(monkeypatch, tmp_path):
    captured = []

    def capture(frame=None):
        p = str(tmp_path / f"cam_{frame}.png")
        with open(p, "wb") as f:
            f.write(PNG)
        captured.append((frame, p))
        return p

    send = FakeAddon({
        "create_media_job": {"job_id": "kv1", "kind": "klg"},
        "poll_media_job": {"status": "IN_PROGRESS"},
    })
    def run_script(script, args):
        assert script is blender_scripts.KEYFRAME_RANGE
        start = 1 if args["frame_start"] is None else args["frame_start"]
        end = 250 if args["frame_end"] is None else args["frame_end"]
        return {"frame_start": start, "frame_end": end, "seconds": (end - start + 1) / 24, "camera": "Camera"}

    server = _tool_env(monkeypatch, send, {"video": {"enabled": True, "mode": "BYOK", "provider": "kling"}})
    monkeypatch.setattr(server, "_capture_camera_frame", capture)
    monkeypatch.setattr(server, "_run_script", run_script)
    monkeypatch.setattr(server, "premium_hint_once", lambda *_a: "")

    reply = asyncio.run(server.generate_video(
        _Ctx(), prompt="orbit camera", frame_start=1, frame_end=48, resolution="768p", wait_seconds=10))
    assert captured[0][0] == 1 and captured[1][0] == 48
    assert not os.path.exists(captured[0][1]) and not os.path.exists(captured[1][1])
    assert send.calls[0] == ("create_media_job", {
        "media": "video",
        "name": "OrbitCamera",
        "prompt": "orbit camera",
        "images": [captured[0][1], captured[1][1]],
        "resolution": "768p",
        "duration": "5",
    })
    assert 'generate_video(job="video:klg:kv1", name="OrbitCamera")' in reply
    assert "at frames 1 and 48 to Kling AI" in reply

    # No range given: the scene's whole range, which is long enough for a 10 s clip.
    captured.clear()
    asyncio.run(server.generate_video(_Ctx(), prompt="wide orbit", wait_seconds=10))
    assert [frame for frame, _ in captured] == [1, 250]
    assert [p for c, p in send.calls if c == "create_media_job"][-1]["duration"] == "10"


def test_generate_video_with_kling_uses_the_two_key_frames_and_keys_on_their_content(monkeypatch, tmp_path):
    start, end, other = _file(tmp_path, "start.png", PNG), _file(tmp_path, "end.png", PNG + b"1"), \
        _file(tmp_path, "other.png", PNG + b"2")
    send = FakeAddon({
        "create_media_job": [{"job_id": "kv1", "kind": "klg"}, {"job_id": "kv2", "kind": "klg"}],
        "poll_media_job": {"status": "IN_PROGRESS"},
    })
    server = _tool_env(monkeypatch, send, {"video": {"enabled": True, "mode": "BYOK", "provider": "kling"}})
    monkeypatch.setattr(server, "_capture_camera_frame", lambda *_a: pytest.fail("references replace the camera"))
    monkeypatch.setattr(server, "_run_script", lambda *_a: {
        "frame_start": 1, "frame_end": 48, "seconds": 2.0, "camera": "Camera"})
    monkeypatch.setattr(server, "premium_hint_once", lambda *_a: "")
    pending = generation.Pending(None)
    monkeypatch.setattr(server, "_pending_generations", lambda: pending)

    asyncio.run(server.generate_video(_Ctx(), prompt="pan", references=[start, end, other], wait_seconds=10))
    assert send.calls[0][1]["images"] == [start, end]
    # Same paths, new content (the user redid a key frame): a new generation, not a resume.
    with open(end, "wb") as f:
        f.write(PNG + b"changed")
    asyncio.run(server.generate_video(_Ctx(), prompt="pan", references=[start, end], wait_seconds=10))
    assert [c for c, _ in send.calls].count("create_media_job") == 2


def test_addon_status_names_kling_for_media(monkeypatch):
    from blender_mcp import server

    class Blender:
        def send_command(self, command, params=None):
            if command == "get_media_status":
                return {"image": {"enabled": True, "provider": "kling"}, "video": {"enabled": False, "provider": "kling"}}
            return {"enabled": False}

    assert server._integrations(Blender(), [])["media"] == {"image": "on (Kling AI)", "video": "off"}


def test_kling_oauth_pkce_dcr_and_mcp_media_flow(monkeypatch, tmp_path):
    import base64
    import hashlib
    import urllib.parse
    import urllib.request

    addon, bpy, prefs = _load_addon(
        monkeypatch,
        use_fal_image=True,
        use_fal_video=True,
        media_image_provider="kling",
        media_video_provider="kling",
        kling_domain="ai",
        kling_video_model="kling-v2-6",
        kling_oauth_access_token="",
        kling_oauth_refresh_token="",
        kling_oauth_expires_at=0.0,
        kling_oauth_client_id="",
        kling_oauth_client_domain="",
    )
    bpy.data.filepath = str(tmp_path / "oauth_shot.blend")
    monkeypatch.setattr(addon, "save_addon_preferences", lambda: None)

    http_calls = []

    def request(method, url, headers=None, json=None, data=None, files=None, **kwargs):
        http_calls.append({"method": method, "url": url, "headers": headers or {}, "json": json, "data": data})
        if url == "https://kling.ai/auth/register":
            assert json["client_name"] == "Blender MCP"
            assert json["token_endpoint_auth_method"] == "none"
            return _JsonResponse({"client_id": "blender_dcr_1"}, 201)
        if url == "https://kling.ai/auth/token":
            if data["grant_type"] == "authorization_code":
                assert data["client_id"] == "blender_dcr_1"
                assert data["resource"] == "https://kling.ai/mcp/plugin"
                assert data["code"] == "code-xyz"
                return _JsonResponse({
                    "access_token": "tok-1",
                    "refresh_token": "rt-1",
                    "expires_in": 3600,
                })
            if data["grant_type"] == "refresh_token":
                assert data["refresh_token"] == "rt-1"
                assert data["resource"] == "https://kling.ai/mcp/plugin"
                return _JsonResponse({"access_token": "tok-2", "refresh_token": "rt-2", "expires_in": 3600})
        if url == "https://upload.kling.ai/direct":
            return _JsonResponse({"data": {"url": f"https://cdn.kling.ai/{files['file'][0]}"}})
        if url == "https://kling.ai/mcp/plugin":
            if json["method"] == "initialize":
                return _JsonResponse({"jsonrpc": "2.0", "id": json["id"], "result": {}}, 200)
            if json["method"] == "notifications/initialized":
                return _JsonResponse({}, 202)
            tname = json["params"]["name"]
            if tname == "who_am_i":
                return _JsonResponse({
                    "jsonrpc": "2.0",
                    "id": json["id"],
                    "result": {
                        "structuredContent": {
                            "availableModels": {
                                "image_to_video": {
                                    "defaultModel": "kling-video-v4_5_preview",
                                    "models": [{
                                        "model": "kling-video-v4_5_preview",
                                        "arguments": [{"name": "prompt"}, {"name": "mode"}, {"name": "duration"}],
                                        "inputs": [{"name": "first_image"}, {"name": "tail_image"}],
                                    }],
                                }
                            }
                        }
                    },
                })
            if tname == "file_upload":
                return _JsonResponse({
                    "jsonrpc": "2.0",
                    "id": json["id"],
                    "result": {"structuredContent": {"ticket": "tk1", "uploadUrl": "https://upload.kling.ai/direct"}},
                })
            if tname == "image_to_video":
                args = json["params"]["arguments"]
                assert args["model"] == "kling-video-v4_5_preview"
                assert args["inputs"] == [
                    {"name": "first_image", "inputType": "URL", "url": "https://cdn.kling.ai/f1.png"},
                    {"name": "tail_image", "inputType": "URL", "url": "https://cdn.kling.ai/f2.png"},
                ]
                return _JsonResponse({
                    "jsonrpc": "2.0",
                    "id": json["id"],
                    "result": {"structuredContent": {"generationId": "mcp_vid_1"}},
                })
            if tname == "query_tasks":
                return _JsonResponse({
                    "jsonrpc": "2.0",
                    "id": json["id"],
                    "result": {"structuredContent": {"status": "COMPLETED", "works": [{"url": "https://cdn.kling.ai/v.mp4"}]}},
                })
        raise AssertionError(f"Unexpected {method} {url}")

    addon.requests.request = request
    addon.requests.get = lambda url, **_k: _Download(MP4)

    opened_urls = []

    def fake_open_browser(auth_url):
        opened_urls.append(auth_url)
        parsed = urllib.parse.urlparse(auth_url)
        qs = urllib.parse.parse_qs(parsed.query)
        cb_url = f"{qs['redirect_uri'][0]}?{urllib.parse.urlencode({'code': 'code-xyz', 'state': qs['state'][0]})}"
        urllib.request.urlopen(cb_url, timeout=5).read()

    info = addon.kling_oauth_sign_in(preferences=prefs, timeout=10, open_browser=fake_open_browser)
    assert info == {"domain": "ai", "mcp": "https://kling.ai/mcp/plugin"}
    assert prefs.kling_oauth_access_token == "tok-1"
    assert prefs.kling_oauth_client_id == "blender_dcr_1"
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(opened_urls[0]).query)
    token_call = next(c for c in http_calls if c["url"] == "https://kling.ai/auth/token")
    expected_chal = base64.urlsafe_b64encode(
        hashlib.sha256(token_call["data"]["code_verifier"].encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["code_challenge"] == [expected_chal]
    assert qs["resource"] == ["https://kling.ai/mcp/plugin"]
    assert qs["src"] == ["blender-mcp-gd4y"]
    # Attribution rides on the sign-in page, never on API calls.
    assert not any("gd4y" in c["url"] or "gd4y" in str(c["data"]) for c in http_calls)

    server = addon.BlenderMCPServer()
    status = server.get_media_status()
    assert status["video"]["enabled"] and status["video"]["mode"] == "OAuth MCP"

    # Near-expiry triggers silent refresh
    prefs.kling_oauth_expires_at = 1.0
    f1 = _file(tmp_path, "f1.png", PNG)
    f2 = _file(tmp_path, "f2.png", PNG)
    created = server.create_media_job(media="video", prompt="pan across", images=[f1, f2], resolution="768p")
    assert "job_id" in created, f"created={created}"
    assert created["job_id"] == "mcp|mcp_vid_1" and prefs.kling_oauth_access_token == "tok-2"

    assert server.poll_media_job(media="video", job_id="mcp|mcp_vid_1", kind="klg") == {"status": "COMPLETED"}
    saved = server.save_media_result(media="video", job_id="mcp|mcp_vid_1", kind="klg", name="OAuthPan")
    assert saved["succeed"] is True and saved["path"].endswith("OAuthPan.mp4")

    addon.kling_oauth_sign_out(preferences=prefs)
    assert prefs.kling_oauth_access_token == "" and server.get_media_status()["video"]["enabled"] is False


@pytest.mark.parametrize("image,video", [("kling", "fal"), ("fal", "kling"), ("kling", "kling")])
def test_kling_sidebar_shares_one_sign_in_and_hides_key_setup(monkeypatch, image, video):
    addon, bpy, prefs = _ready(monkeypatch, media_image_provider=image, media_video_provider=video)
    bpy.context.region = None
    bpy.context.preferences.system = types.SimpleNamespace(ui_scale=1)
    bpy.context.scene.blendermcp_server_running = False
    panel = addon.BLENDERMCP_PT_Panel()
    layout = panel.layout = Mock()
    layout.box.return_value = layout.row.return_value = layout.column.return_value = layout

    for tab, provider in (("image", image), ("video", video)):
        prefs.media_tab = tab
        layout.reset_mock()
        panel.draw(bpy.context)
        buttons = [c for c in layout.operator.call_args_list if c.args[0] == "blendermcp.kling_sign_in"]
        assert len(buttons) == 1 and buttons[0].kwargs["text"] == "Sign in with Kling AI"
        assert not any("docs" in c.kwargs.get("text", "").lower() for c in layout.operator.call_args_list)
        fields = [c.args[1] for c in layout.prop.call_args_list]
        assert "show_kling_api_key" in fields and "kling_api_key" not in fields
        assert [f for f in fields if f.endswith("_provider")] == [f"media_{tab}_provider"]
        assert ("fal_video_resolution" in fields) == (tab == "video")
        assert ("fal_api_key" in fields) == (provider == "fal")
        assert prefs.use_fal_image and prefs.use_fal_video
        assert not any("generated/" in c.kwargs["text"] for c in layout.label.call_args_list)

    prefs.show_kling_api_key = True
    prefs.kling_domain = "com"
    layout.reset_mock()
    addon.draw_kling_account(layout, prefs)
    layout.prop.assert_any_call(prefs, "kling_api_key", text="API key")
    layout.operator.assert_any_call("wm.url_open", text="Get Kling API key", icon="URL")
    assert layout.operator.return_value.url == "https://klingai.com/dev/api-key?src=blender-mcp-gd4y"


@pytest.mark.parametrize("tab", ["image", "video"])
def test_media_tabs_keep_disabled_and_premium_settings_separate(monkeypatch, tab):
    addon, _, prefs = _load_addon(monkeypatch, media_tab=tab, media_image_provider="kling",
                                  media_video_provider="kling")
    panel = addon.BLENDERMCP_PT_Panel()
    layout = Mock()
    layout.box.return_value = layout.row.return_value = layout.column.return_value = layout
    panel._draw_media(layout, prefs, premium=False)
    layout.prop.assert_called_once_with(prefs, f"use_fal_{tab}", text=f"Enable {tab} generation")
    layout.operator.assert_not_called()

    prefs.use_fal_image = prefs.use_fal_video = True
    layout.reset_mock()
    panel._draw_media(layout, prefs, premium=True)
    fields = [c.args[1] for c in layout.prop.call_args_list]
    assert fields == [f"use_fal_{tab}"] + (["fal_video_resolution"] if tab == "video" else [])
    layout.operator.assert_not_called()


def test_kling_account_existing_key_sign_in_and_connected_states(monkeypatch):
    addon, _, prefs = _load_addon(monkeypatch, kling_api_key=KLING_KEY)
    layout = Mock()
    layout.row.return_value = layout
    addon.draw_kling_account(layout, prefs)
    layout.prop.assert_any_call(prefs, "kling_api_key", text="API key")
    assert "wm.url_open" not in [c.args[0] for c in layout.operator.call_args_list]

    for waiting, action in [(True, "kling_cancel_sign_in"), (False, "kling_sign_out")]:
        layout.reset_mock()
        addon._kling_sign_in = {} if waiting else None
        prefs.kling_oauth_access_token = "" if waiting else "signed-in"
        addon.draw_kling_account(layout, prefs)
        assert [c.args[0] for c in layout.operator.call_args_list] == ["blendermcp." + action]
        layout.prop.assert_not_called()


def test_kling_links_carry_the_attribution_and_api_urls_do_not(monkeypatch):
    addon, _bpy, prefs = _load_addon(monkeypatch)
    for domain, site in (("ai", "https://kling.ai"), ("com", "https://klingai.com")):
        prefs.kling_domain = domain
        ep = addon.kling_endpoints()
        assert ep["keys"] == f"{site}/dev/api-key?src=blender-mcp-gd4y"
        assert ep["docs"] == f"{site}/mcp/plugin?src=blender-mcp-gd4y"
        for key in ("api", "mcp", "authorize", "token", "register", "resource"):
            assert "src=" not in ep[key]
    assert addon.kling_tracked("https://kling.ai/x?a=1") == "https://kling.ai/x?a=1&src=blender-mcp-gd4y"


def test_kling_sign_in_waits_off_the_main_thread(monkeypatch):
    import threading

    addon, bpy, prefs = _load_addon(monkeypatch, kling_domain="ai")
    monkeypatch.setattr(addon, "save_addon_preferences", lambda: None)
    monkeypatch.setattr(addon, "_premium_tag_redraw", lambda: None)
    timers, opened = [], []
    bpy.app.timers = types.SimpleNamespace(
        is_registered=lambda fn: fn in timers, register=lambda fn, **_k: timers.append(fn))
    bpy.ops.wm = types.SimpleNamespace(url_open=lambda url: opened.append(url))
    release = threading.Event()
    worker = {}

    def authorize(ep, open_browser=None, cancel=None, **_k):
        worker["thread"] = threading.current_thread()
        open_browser("https://kling.ai/auth/authorize?src=blender-mcp-gd4y")
        release.wait(5)
        if cancel.is_set():
            raise RuntimeError("Kling AI sign-in was cancelled")
        return {"access_token": "tok", "refresh_token": "rt", "expires_at": 9e9, "client_id": "c", "domain": "ai"}

    monkeypatch.setattr(addon, "kling_oauth_authorize", authorize)

    job = addon.kling_start_sign_in()  # returns at once, while the browser is still out
    assert timers == [addon._kling_sign_in_timer] and addon.kling_sign_in_waiting()
    for _ in range(200):
        if job["auth_url"]:
            break
        threading.Event().wait(0.01)
    assert worker["thread"] is not threading.main_thread()
    assert addon._kling_sign_in_timer() == 0.25 and opened == [job["auth_url"]]
    assert prefs.kling_oauth_access_token == ""

    release.set()
    for _ in range(200):
        if job["done"]:
            break
        threading.Event().wait(0.01)
    assert addon._kling_sign_in_timer() is None
    assert prefs.kling_oauth_access_token == "tok" and not addon.kling_sign_in_waiting()


def test_kling_sign_in_cancel_and_failure(monkeypatch):
    import threading

    addon, bpy, prefs = _load_addon(monkeypatch)
    monkeypatch.setattr(addon, "_premium_tag_redraw", lambda: None)
    bpy.ops.wm = types.SimpleNamespace(url_open=lambda url: None)

    def failing(ep, open_browser=None, cancel=None, **_k):
        raise RuntimeError("Kling OAuth client registration failed: HTTP 500")

    monkeypatch.setattr(addon, "kling_oauth_authorize", failing)
    job = addon.kling_start_sign_in()
    for _ in range(200):
        if job["done"]:
            break
        threading.Event().wait(0.01)
    assert addon._kling_sign_in_timer() is None
    assert addon._kling_sign_in_error == "Kling OAuth client registration failed: HTTP 500"

    hold = threading.Event()
    monkeypatch.setattr(addon, "kling_oauth_authorize", lambda ep, cancel=None, **_k: hold.wait(5) or {})
    first = addon.kling_start_sign_in()
    assert addon._kling_sign_in_error is None
    addon.kling_cancel_sign_in()
    assert first["cancel"].is_set() and not addon.kling_sign_in_waiting()
    hold.set()
    assert prefs.kling_oauth_access_token == ""


def test_kling_authorize_gives_up_when_cancelled(monkeypatch):
    import threading

    addon, _bpy, _prefs = _load_addon(monkeypatch)
    addon.requests.request = lambda *_a, **_k: _JsonResponse({"client_id": "c1"}, 201)
    cancel = threading.Event()
    with pytest.raises(RuntimeError, match="cancelled"):
        addon.kling_oauth_authorize(addon.kling_endpoints(), timeout=10, open_browser=lambda _url: cancel.set(),
                                    cancel=cancel)


def test_kling_api_key_cannot_run_mcp_only_models(monkeypatch):
    addon, _bpy, _prefs = _load_addon(
        monkeypatch, use_fal_video=True, media_video_provider="kling", kling_api_key=KLING_KEY,
        kling_video_model="kling-video-v4_0")
    server = addon.BlenderMCPServer()
    status = server.get_media_status()["video"]
    assert status["enabled"] is False and "Sign in with Kling AI" in status["message"]
    addon.requests.request = lambda *_a, **_k: pytest.fail("nothing is sent to Kling")
    created = server.create_media_job(media="video", prompt="x", images=["https://x/a.png"])
    assert "Kling Video 4.0 (MCP) runs only when signed in" in created["error"]


def test_kling_video_clip_length_follows_the_request(monkeypatch):
    addon, _bpy, _prefs = _load_addon(
        monkeypatch, use_fal_video=True, media_video_provider="kling", kling_api_key=KLING_KEY,
        kling_video_model="kling-v2-6")
    bodies = []
    addon.requests.request = lambda method, url, json=None, **_k: (
        bodies.append(json) or _JsonResponse({"code": 0, "data": {"task_id": "t"}}))
    server = addon.BlenderMCPServer()
    status = server.get_media_status()["video"]
    assert "doesn't follow the camera move" in status["message"]
    for asked, sent in (("10", "10"), ("5", "5"), (None, "5"), ("7", "5")):
        server.create_media_job(media="video", prompt="x", images=["https://x/a.png"], duration=asked)
        assert bodies[-1]["duration"] == sent
