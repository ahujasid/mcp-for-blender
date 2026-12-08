"""generate_3d drives every provider through one submit/poll/import flow.

A fake addon replays each provider's real reply shapes, so these pin the
shapes the flow depends on: Premium and fal request ids, Rodin main-site
subscription keys, Tencent-style Hunyuan responses, and Meshy's one task, or
the preview then refine of addons before protocol 19.
"""

import asyncio
import base64
import json

import pytest

from blender_mcp import generation
from blender_mcp.generation import GenerationError, Job, choose_provider


class FakeAddon:
    def __init__(self, replies):
        # command -> reply, a list of replies consumed in order, or a function of the params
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


def _run(send, job, wait=100, pending=None):
    async def no_sleep(_):
        pass

    ticks = iter(range(0, 10_000, 5))
    return asyncio.run(generation.wait_and_import(send, job, wait, sleep=no_sleep, clock=lambda: next(ticks),
                                                  pending=pending))


# -------------------------------------------------------------- provider choice

def test_auto_prefers_premium_generators():
    assert choose_provider("auto", ["hyper3d", "tripo"], {}) == ("tripo", True)
    assert choose_provider("auto", ["hyper3d", "tripo", "meshy"], {}) == ("tripo", True)
    assert choose_provider("auto", ["hyper3d", "meshy"], {}) == ("meshy", True)
    assert choose_provider("auto", ["hunyuan3d", "hyper3d"], {}) == ("hyper3d", True)
    assert choose_provider("auto", ["hunyuan3d"], {"hyper3d": True}) == ("hunyuan3d", True)


def test_auto_falls_back_to_own_keys():
    assert choose_provider("auto", [], {"tripo": False, "hunyuan3d": False, "hyper3d": True}) == ("hyper3d", False)
    assert choose_provider("auto", [], {"tripo": True, "hunyuan3d": True, "hyper3d": True}) == ("hunyuan3d", False)
    assert choose_provider("auto", [], {"tripo": True, "hunyuan3d": False, "hyper3d": False}) == ("tripo", False)


def test_nothing_enabled_points_at_setup():
    with pytest.raises(GenerationError, match="No 3D generator"):
        choose_provider("auto", [], {"tripo": False, "hunyuan3d": False, "hyper3d": False})


def test_tripo_own_key_when_enabled():
    assert choose_provider("tripo", [], {"tripo": True}) == ("tripo", False)
    assert choose_provider("auto", [], {"hunyuan3d": False, "hyper3d": False, "tripo": True, "meshy": True}) == (
        "tripo", False)


def test_tripo_needs_key_or_premium():
    with pytest.raises(GenerationError, match="Tripo"):
        choose_provider("tripo", [], {"hunyuan3d": True, "tripo": False})


def test_explicit_provider_must_be_on_in_premium():
    with pytest.raises(GenerationError, match="not switched on"):
        choose_provider("hyper3d", ["tripo"], {})


# ------------------------------------------------------------------ flows

def test_tripo_submit_poll_import():
    send = FakeAddon({
        "create_tripo_job": {"request_id": "r1", "status": "IN_QUEUE"},
        "poll_tripo_job_status": [{"status": "IN_PROGRESS"}, {"status": "COMPLETED"}],
        "import_generated_asset_tripo": {"succeed": True},
    })
    job = generation.submit(send, "tripo", "Chest", "a chest", None, "high", None, True)
    assert job.handle == "tripo:rid:r1"
    assert send.calls[0] == ("create_tripo_job", {"text_prompt": "a chest", "image": None, "quality": "high"})
    assert _run(send, job) == (True, "Chest")
    assert send.calls[-1] == ("import_generated_asset_tripo", {"request_id": "r1", "name": "Chest"})


def test_tripo_own_key_submit_poll_import():
    send = FakeAddon({
        "create_tripo_job": {"task_id": "t1", "model": "H3.1"},
        "poll_tripo_job_status": [
            {"status": "running", "progress": 10},
            {"status": "success", "model_url": "https://cdn.example/model.glb"},
        ],
        "import_generated_asset_tripo": {"succeed": True},
    })
    job = generation.submit(send, "tripo", "Teapot", "a teapot", None, None, None, False)
    assert job.handle == "tripo:task:t1"
    assert send.calls[0] == ("create_tripo_job", {"text_prompt": "a teapot", "image": None})
    assert _run(send, job) == (True, "Teapot")
    assert send.calls[-1] == (
        "import_generated_asset_tripo",
        {"name": "Teapot", "model_url": "https://cdn.example/model.glb"},
    )


def test_tripo_long_prompts_are_rejected_before_sending():
    send = FakeAddon({})
    with pytest.raises(GenerationError, match="1024"):
        generation.submit(send, "tripo", "X", "x" * 1025, None, None, None, True)
    assert send.calls == []


def test_tripo_failed_task_says_why():
    send = FakeAddon({
        "create_tripo_job": {"task_id": "t1"},
        "poll_tripo_job_status": [{"status": "failed", "error": "banned content"}],
    })
    job = generation.submit(send, "tripo", "Teapot", "a teapot", None, None, None, False)
    with pytest.raises(GenerationError, match="banned content"):
        _run(send, job)


def test_tripo_switched_off_relays_the_addon_setup_steps(monkeypatch):
    from blender_mcp import server

    class OffBlender:
        def send_command(self, command, params=None, **_kw):
            if command == "get_tripo_status":
                return {"enabled": False, "message": """Tripo integration is currently disabled. To enable it:
                            1. In the 3D Viewport, find the MCP for Blender panel"""}
            return {"enabled": False}

    monkeypatch.setattr(server, "get_blender_connection", lambda: OffBlender())
    monkeypatch.setattr(server, "_premium_generators", lambda _: [])
    reply = asyncio.run(server.generate_3d(None, prompt="a stool", provider="tripo", wait_seconds=10))
    assert reply == ("Error: Tripo integration is currently disabled. To enable it: 1. In the 3D Viewport, "
                     "find the MCP for Blender panel")


def test_premium_error_codes_are_relayed_not_retried():
    send = FakeAddon({"create_tripo_job": {"code": "QUOTA_EXHAUSTED", "message": "You've used all generations."}})
    with pytest.raises(GenerationError, match="used all generations.*don't retry"):
        generation.submit(send, "tripo", "X", "x", None, None, None, True)


def test_hunyuan_polls_tencent_shapes_and_imports_the_glb():
    send = FakeAddon({
        "create_hunyuan_job": {"Response": {"JobId": "42"}},
        "poll_hunyuan_job_status": [
            {"Response": {"Status": "RUN"}},
            {"Response": {"Status": "DONE", "ResultFile3Ds": [
                {"Type": "OBJ", "Url": "https://x/model.zip"}, {"Type": "GLB", "Url": "https://x/model.glb"}]}},
        ],
        "import_generated_asset_hunyuan": {"succeed": True},
    })
    job = generation.submit(send, "hunyuan3d", "Lamp", "a lamp", None, "high", None, supports_quality=False)
    assert job.handle == "hunyuan3d:job:job_42"
    assert "quality" not in send.calls[0][1]  # older addons reject unknown arguments
    assert _run(send, job) == (True, "Lamp")
    assert send.calls[-1] == ("import_generated_asset_hunyuan", {"name": "Lamp", "zip_file_url": "https://x/model.glb"})


def test_hunyuan_failure_says_why():
    send = FakeAddon({"poll_hunyuan_job_status": {"Response": {"Status": "FAIL", "ErrorMessage": "bad prompt"}}})
    with pytest.raises(GenerationError, match="bad prompt"):
        _run(send, Job("hunyuan3d", "job", "job_1", "X"))


def test_rodin_main_site_uses_subscription_key_then_task_uuid():
    send = FakeAddon({
        "create_rodin_job": {"submit_time": True, "uuid": "u1", "jobs": {"subscription_key": "s1"}},
        "poll_rodin_job_status": [{"status_list": ["Done", "Generating"]}, {"status_list": ["Done", "Done"]}],
        "import_generated_asset": {"succeed": True},
    })
    job = generation.submit(send, "hyper3d", "Car", "a car", None, None, [2.0, 1.0, 1.0], True)
    assert job.handle == "hyper3d:main:u1|s1"
    assert send.calls[0][1]["bbox_condition"] == [100, 50, 50]
    assert _run(send, job) == (True, "Car")
    assert ("poll_rodin_job_status", {"subscription_key": "s1"}) in send.calls
    assert send.calls[-1] == ("import_generated_asset", {"task_uuid": "u1", "name": "Car"})


def test_rodin_sends_every_image_in_a_folder(tmp_path):
    front, side = b"\x89PNG\r\n\x1a\nfront", b"\xff\xd8\xffside"
    for name, data in (("b_side.jpg", side), ("a_front.png", front), ("notes.txt", b"x")):
        (tmp_path / name).write_bytes(data)
    (tmp_path / "sub.png").mkdir()
    send = FakeAddon({"create_rodin_job": {"request_id": "q1"}})
    generation.submit(send, "hyper3d", "Car", None, str(tmp_path), None, None, True)
    assert send.calls[0][1]["images"] == [(".png", base64.b64encode(front).decode("ascii")),
                                          (".jpg", base64.b64encode(side).decode("ascii"))]


def test_rodin_folder_needs_one_to_five_images(tmp_path):
    send = FakeAddon({})
    with pytest.raises(GenerationError, match="No PNG, JPEG or WebP"):
        generation.submit(send, "hyper3d", "Car", None, str(tmp_path), None, None, True)
    for i in range(generation.RODIN_MAX_IMAGES + 1):
        (tmp_path / f"{i}.png").write_bytes(b"x")
    with pytest.raises(GenerationError, match="up to 5 images"):
        generation.submit(send, "hyper3d", "Car", None, str(tmp_path), None, None, True)
    assert send.calls == []


@pytest.mark.parametrize("provider", ["tripo", "meshy", "hunyuan3d"])
def test_single_image_providers_refuse_a_folder(tmp_path, provider):
    send = FakeAddon({})
    with pytest.raises(GenerationError, match="not a folder"):
        generation.submit(send, provider, "Car", None, str(tmp_path), None, None, True)
    assert send.calls == []


def test_rodin_fal_and_premium_use_request_id():
    send = FakeAddon({
        "create_rodin_job": {"request_id": "q1"},
        "poll_rodin_job_status": {"status": "COMPLETED"},
        "import_generated_asset": {"succeed": True},
    })
    job = generation.submit(send, "hyper3d", "Car", None, "https://img/car.png", None, None, True)
    assert send.calls[0][1]["images"] == ["https://img/car.png"]
    assert send.calls[0][1]["text_prompt"] is None
    assert _run(send, job) == (True, "Car")
    assert send.calls[-1] == ("import_generated_asset", {"request_id": "q1", "name": "Car"})


def test_running_out_of_time_returns_a_resumable_handle():
    send = FakeAddon({"poll_tripo_job_status": {"status": "IN_PROGRESS"}})
    job = Job("tripo", "rid", "r9", "Robot")
    imported, detail = _run(send, job, wait=20)
    assert not imported and detail == "IN_PROGRESS"
    assert Job.parse(job.handle, "Robot") == job


def test_failed_import_is_an_error():
    send = FakeAddon({
        "poll_tripo_job_status": {"status": "COMPLETED"},
        "import_generated_asset_tripo": {"succeed": False, "error": "download failed"},
    })
    with pytest.raises(GenerationError, match="download failed"):
        _run(send, Job("tripo", "rid", "r1", "X"))


def test_bad_handles_are_rejected():
    for handle in ("", "tripo", "meshy:rid:1", "tripo:rid:"):
        with pytest.raises(GenerationError):
            Job.parse(handle, "X")


def test_default_name_comes_from_the_prompt():
    assert generation.default_name("a weathered wooden treasure chest") == "AWeatheredWooden"
    assert generation.default_name(None) == "Generated"


# -------------------------------------------------------------- stranded jobs

def test_errors_after_submit_keep_the_handle():
    class FlakyAddon(FakeAddon):
        def __call__(self, command, params):
            raise ConnectionError("Socket timeout while waiting for response from Blender")

    job = Job("tripo", "rid", "r7", "Chest")
    with pytest.raises(GenerationError) as e:
        _run(FlakyAddon({}), job)
    assert job.handle in str(e.value) and "Socket timeout" in str(e.value)


def test_pending_jobs_survive_on_disk_until_settled(tmp_path):
    path = tmp_path / "pending-generations.json"
    job = Job("tripo", "rid", "r1", "Robot")
    key = generation.request_key("tripo", "a robot", None, "high", None)
    generation.Pending(path).add(key, job)

    # A fresh instance, as after a restart, still finds it; a different request doesn't.
    assert generation.Pending(path).find(key) == job
    assert generation.Pending(path).find(generation.request_key("tripo", "a robot", None, None, None)) is None

    send = FakeAddon({"poll_tripo_job_status": {"status": "COMPLETED"},
                      "import_generated_asset_tripo": {"succeed": True}})
    asyncio.run(generation.wait_and_import(send, job, 100, sleep=lambda _: asyncio.sleep(0),
                                           pending=generation.Pending(path)))
    assert generation.Pending(path).find(key) is None


@pytest.mark.parametrize("bad_timestamp", ["1000000", None, float("inf"), float("nan")])
def test_pending_file_with_a_bad_timestamp_never_raises(tmp_path, bad_timestamp):
    """A half-written or hand-edited entry must not break every generation call."""
    path = tmp_path / "pending.json"
    path.write_text(json.dumps([
        {"key": "bad", "handle": "tripo:rid:bad", "name": "Bad", "started_at": bad_timestamp},
        {"key": "good", "handle": "tripo:rid:good", "name": "Good", "started_at": 9999999999.0},
    ]))

    pending = generation.Pending(path)
    assert pending.find("good") == Job("tripo", "rid", "good", "Good")
    assert pending.find("bad") is None
    assert pending.refine_for("bad") is None
    # A write must still work so a new generation can recover the file.
    pending.add("fresh", Job("tripo", "rid", "new", "New"))
    assert pending.find("fresh") == Job("tripo", "rid", "new", "New")


def test_failed_jobs_leave_pending_but_interrupted_ones_stay(tmp_path):
    path = tmp_path / "pending.json"
    failed, cut = Job("tripo", "rid", "f1", "A"), Job("tripo", "rid", "c1", "B")
    generation.Pending(path).add("kf", failed)
    generation.Pending(path).add("kc", cut)

    send = FakeAddon({"poll_tripo_job_status": {"status": "FAILED", "error": "bad input"}})
    with pytest.raises(GenerationError):
        asyncio.run(generation.wait_and_import(send, failed, 100, pending=generation.Pending(path)))
    send = FakeAddon({"poll_tripo_job_status": {"status": "IN_PROGRESS"}})
    asyncio.run(generation.wait_and_import(send, cut, 1, pending=generation.Pending(path)))

    assert generation.Pending(path).find("kf") is None
    assert generation.Pending(path).find("kc") == cut


def test_old_or_unreadable_pending_entries_are_ignored(tmp_path):
    path = tmp_path / "pending.json"
    now = [1_000_000.0]
    pending = generation.Pending(path, clock=lambda: now[0])
    pending.add("k", Job("tripo", "rid", "r1", "A"))
    now[0] += generation.PENDING_MAX_AGE_S + 1
    assert pending.find("k") is None

    path.write_text("not json")
    assert generation.Pending(path).find("k") is None
    generation.Pending(path).add("k2", Job("tripo", "rid", "r2", "B"))
    assert generation.Pending(path).find("k2") is not None
    assert generation.Pending(None).find("k2") is None


def test_repeating_an_unfinished_request_resumes_instead_of_paying_again(tmp_path, monkeypatch):
    from blender_mcp import server

    send = FakeAddon({"create_tripo_job": {"request_id": "r1"},
                      "poll_tripo_job_status": {"status": "IN_PROGRESS"}})
    path = tmp_path / "pending.json"
    monkeypatch.setattr(server, "get_blender_connection", lambda: None)
    monkeypatch.setattr(server, "_premium_generators", lambda _: ["tripo"])
    monkeypatch.setattr(server, "_addon_protocol", lambda: 13)
    monkeypatch.setattr(server, "_generation_send", send)
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(path))
    monkeypatch.setattr(generation, "POLL_INTERVAL_S", 0.0)

    class Ctx:
        async def report_progress(self, *_):
            pass

    async def call(**kw):
        return await server.generate_3d(Ctx(), image="/tmp/ref.png", quality="high", wait_seconds=10, **kw)

    monkeypatch.setattr(generation, "submit", lambda send_, *a, **k: Job("tripo", "rid", send_("create_tripo_job", {})["request_id"], "Ref"))
    first = asyncio.run(call())
    second = asyncio.run(call())
    assert 'job="tripo:rid:r1"' in first and 'job="tripo:rid:r1"' in second
    assert "resumed" in second
    assert [c for c, _ in send.calls].count("create_tripo_job") == 1


# ------------------------------------------------------------------- Meshy
#
# From protocol 19 the addon makes text and images as one Meshy task (API v2).
# Older addons make text as two paid tasks: a preview (mesh), then a refine
# (texture). One preview must never get a second refine, whichever way the
# flow is resumed.

def _meshy(statuses, **replies):
    """A fake addon from before protocol 19, whose text makes a preview. Its
    Meshy tasks report `statuses[task_id]` in order (the last one repeats).
    Edit the lists between calls to move a task along."""
    def poll(params):
        queue = statuses[params["task_id"]]
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, dict):
            return reply
        result = {"status": reply, "progress": 100 if reply == "SUCCEEDED" else 50}
        if reply == "SUCCEEDED" and params["kind"] != "t2p":
            result["model_url"] = f"https://assets.meshy.ai/{params['task_id']}.glb"
        return result

    return FakeAddon({
        "create_meshy_job": {"task_id": "p1", "kind": "t2p", "model": "meshy-7.5"},
        "refine_meshy_job": {"task_id": "r1", "kind": "t2r"},
        "poll_meshy_job_status": poll,
        "import_generated_asset_meshy": {"succeed": True},
        **replies,
    })


def _count(send, command):
    return [c for c, _ in send.calls].count(command)


def _start_meshy(send, path, prompt="a teapot"):
    """Submit as generate_3d does: the job is written down before any polling."""
    job = generation.submit(send, "meshy", "Teapot", prompt, None, None, None, True)
    key = generation.request_key("meshy", prompt, None, None, None)
    generation.Pending(path).add(key, job)
    return job, key


def test_meshy_text_previews_refines_once_and_imports_the_refine(tmp_path):
    path = tmp_path / "pending.json"
    send = _meshy({"p1": ["IN_PROGRESS", "SUCCEEDED"], "r1": ["PENDING", "IN_PROGRESS", "SUCCEEDED"]})
    job, key = _start_meshy(send, path)
    assert job.handle == "meshy:t2p:p1"
    assert send.calls[0] == ("create_meshy_job", {"text_prompt": "a teapot", "image": None})

    assert _run(send, job, pending=generation.Pending(path)) == (True, "Teapot")

    assert _count(send, "refine_meshy_job") == 1
    assert ("refine_meshy_job", {"preview_task_id": "p1"}) in send.calls
    assert ("poll_meshy_job_status", {"task_id": "r1", "kind": "t2r"}) in send.calls
    assert send.calls[-1] == ("import_generated_asset_meshy",
                              {"name": "Teapot", "model_url": "https://assets.meshy.ai/r1.glb"})
    assert job.handle == "meshy:t2r:r1"
    assert generation.Pending(path).find(key) is None


def test_meshy_text_on_api_v2_is_one_task_then_import(tmp_path):
    """The current addon makes text as one task and reports it as "i2m", a kind
    every server knows, so nothing is refined."""
    path = tmp_path / "pending.json"
    send = _meshy({"t1": ["PENDING", "IN_PROGRESS", "SUCCEEDED"]},
                  create_meshy_job={"task_id": "t1", "kind": "i2m", "model": "meshy-7.5"})
    job, key = _start_meshy(send, path)
    assert job.handle == "meshy:i2m:t1"

    assert _run(send, job, pending=generation.Pending(path)) == (True, "Teapot")

    assert _count(send, "refine_meshy_job") == 0
    assert ("poll_meshy_job_status", {"task_id": "t1", "kind": "i2m"}) in send.calls
    assert send.calls[-1] == ("import_generated_asset_meshy",
                              {"name": "Teapot", "model_url": "https://assets.meshy.ai/t1.glb"})
    assert generation.Pending(path).find(key) is None


def test_meshy_quality_and_bbox_are_not_sent():
    send = _meshy({})
    generation.submit(send, "meshy", "Teapot", "a teapot", None, "high", [1, 1, 1], True)
    assert send.calls[0] == ("create_meshy_job", {"text_prompt": "a teapot", "image": None})


def test_meshy_pose_mode_is_sent_only_when_set():
    send = _meshy({})
    generation.submit(send, "meshy", "Cat", "a ninja cat", None, None, None, True, pose_mode="a-pose")
    assert send.calls[0] == ("create_meshy_job", {"text_prompt": "a ninja cat", "image": None, "pose_mode": "a-pose"})


def test_pose_mode_keeps_request_keys_apart():
    plain = generation.request_key("meshy", "a cat", None, None, None)
    assert plain == generation.request_key("meshy", "a cat", None, None, None, None)
    assert plain != generation.request_key("meshy", "a cat", None, None, None, "a-pose")


def test_meshy_timeout_mid_preview_then_resume_refines_once(tmp_path):
    path = tmp_path / "pending.json"
    statuses = {"p1": ["IN_PROGRESS"], "r1": ["SUCCEEDED"]}
    send = _meshy(statuses)
    job, _key = _start_meshy(send, path)

    imported, _detail = _run(send, job, wait=20, pending=generation.Pending(path))
    assert not imported and job.handle == "meshy:t2p:p1"
    assert _count(send, "refine_meshy_job") == 0

    statuses["p1"] = ["SUCCEEDED"]
    resumed = generation.Job.parse("meshy:t2p:p1", "Teapot")
    assert _run(send, resumed, pending=generation.Pending(path)) == (True, "Teapot")
    assert _count(send, "refine_meshy_job") == 1


def test_meshy_resume_with_the_old_preview_handle_after_refine_does_not_refine_again(tmp_path):
    path = tmp_path / "pending.json"
    statuses = {"p1": ["SUCCEEDED"], "r1": ["IN_PROGRESS"]}
    send = _meshy(statuses)
    job, key = _start_meshy(send, path)

    imported, _detail = _run(send, job, wait=20, pending=generation.Pending(path))
    assert not imported
    assert _count(send, "refine_meshy_job") == 1
    # The hint the caller hands back now names the refine, and so does a retry of the request.
    assert job.handle == "meshy:t2r:r1" and 'job="meshy:t2r:r1"' in job.resume_hint
    assert generation.Pending(path).find(key).handle == "meshy:t2r:r1"

    # The agent kept the preview handle from an earlier reply. A fresh Pending
    # reads the file as a restarted server would.
    statuses["r1"] = ["SUCCEEDED"]
    stale = generation.Job.parse("meshy:t2p:p1", "Teapot")
    assert _run(send, stale, pending=generation.Pending(path)) == (True, "Teapot")
    assert _count(send, "refine_meshy_job") == 1
    assert send.calls[-1][1]["model_url"] == "https://assets.meshy.ai/r1.glb"


def test_meshy_stale_preview_handle_after_import_does_not_refine_again(tmp_path):
    path = tmp_path / "pending.json"
    send = _meshy({"p1": ["SUCCEEDED"], "r1": ["SUCCEEDED"]})
    job, key = _start_meshy(send, path)
    assert _run(send, job, pending=generation.Pending(path)) == (True, "Teapot")
    assert generation.Pending(path).find(key) is None

    stale = generation.Job.parse("meshy:t2p:p1", "Teapot")
    assert _run(send, stale, pending=generation.Pending(path)) == (True, "Teapot")
    assert _count(send, "refine_meshy_job") == 1


def test_meshy_refine_records_outlive_completion_but_age_out(tmp_path):
    path = tmp_path / "pending.json"
    now = [1_000_000.0]
    pending = generation.Pending(path, clock=lambda: now[0])
    job = Job("meshy", "t2r", "r1", "Teapot")
    pending.add("k", job)
    pending.record_refine("p1", job.handle)

    pending.remove(job)
    assert pending.find("k") is None
    assert pending.refine_for("p1") == "meshy:t2r:r1"
    assert pending.refine_for("p2") is None

    now[0] += generation.PENDING_MAX_AGE_S + 1
    assert pending.refine_for("p1") is None


def test_meshy_resent_request_resumes_across_restarts_without_paying_again(tmp_path, monkeypatch):
    from blender_mcp import server

    statuses = {"p1": ["IN_PROGRESS"], "r1": ["IN_PROGRESS"]}
    send = _meshy(statuses)
    path = tmp_path / "pending.json"
    monkeypatch.setattr(server, "get_blender_connection", lambda: None)
    monkeypatch.setattr(server, "_premium_generators", lambda _: [])
    monkeypatch.setattr(server, "_own_key_generators", lambda _: {"meshy": True})
    monkeypatch.setattr(server, "_generation_send", send)
    # A new Pending per call, as a restarted server would read the file.
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(path))
    # One poll per call, then the reply.
    monkeypatch.setattr(generation, "POLL_INTERVAL_S", 1000.0)

    class Ctx:
        async def report_progress(self, *_):
            pass

    def call():
        return asyncio.run(server.generate_3d(Ctx(), prompt="a ceramic teapot", provider="meshy", wait_seconds=10))

    first = call()
    assert 'job="meshy:t2p:p1"' in first

    statuses["p1"] = ["SUCCEEDED"]
    second = call()
    assert "resumed" in second and 'job="meshy:t2r:r1"' in second

    third = call()
    assert "resumed" in third and 'job="meshy:t2r:r1"' in third

    statuses["r1"] = ["SUCCEEDED"]
    fourth = call()
    assert "Generated and imported" in fourth

    assert _count(send, "create_meshy_job") == 1
    assert _count(send, "refine_meshy_job") == 1
    assert _count(send, "import_generated_asset_meshy") == 1


@pytest.mark.parametrize("image", ["https://example.com/teapot.png", "/Users/me/Pictures/teapot.png"])
def test_meshy_image_is_one_task_then_import(image):
    send = _meshy({"i1": ["IN_PROGRESS", "SUCCEEDED"]},
                  create_meshy_job={"task_id": "i1", "kind": "i2m", "model": "meshy-7.5"})
    job = generation.submit(send, "meshy", "Teapot", None, image, None, None, True)
    assert job.handle == "meshy:i2m:i1"
    # The addon reads a local path and sends it as a data URI.
    assert send.calls[0] == ("create_meshy_job", {"text_prompt": None, "image": image})

    assert _run(send, job) == (True, "Teapot")
    assert _count(send, "refine_meshy_job") == 0
    assert ("poll_meshy_job_status", {"task_id": "i1", "kind": "i2m"}) in send.calls
    assert send.calls[-1] == ("import_generated_asset_meshy",
                              {"name": "Teapot", "model_url": "https://assets.meshy.ai/i1.glb"})


def test_meshy_failed_preview_says_why_and_clears_pending(tmp_path):
    path = tmp_path / "pending.json"
    send = _meshy({"p1": [{"status": "FAILED", "progress": 10, "error": "Prompt was flagged"}]})
    job, key = _start_meshy(send, path)

    with pytest.raises(GenerationError, match="Prompt was flagged"):
        _run(send, job, pending=generation.Pending(path))
    assert _count(send, "refine_meshy_job") == 0
    assert generation.Pending(path).find(key) is None


def test_meshy_failed_refine_says_why_and_clears_pending(tmp_path):
    path = tmp_path / "pending.json"
    send = _meshy({"p1": ["SUCCEEDED"], "r1": [{"status": "CANCELED", "progress": 0, "error": "CANCELED"}]})
    job, key = _start_meshy(send, path)

    with pytest.raises(GenerationError, match="CANCELED"):
        _run(send, job, pending=generation.Pending(path))
    assert generation.Pending(path).find(key) is None


@pytest.mark.parametrize("message", [
    "Meshy rejected the API key",
    "Out of Meshy credits. Top up at meshy.ai",
    "Meshy rate limit hit, wait and retry",
])
def test_meshy_api_errors_are_relayed_without_retrying(tmp_path, message):
    send = _meshy({}, create_meshy_job={"error": message})
    with pytest.raises(GenerationError, match=message):
        generation.submit(send, "meshy", "X", "a teapot", None, None, None, True)
    assert _count(send, "create_meshy_job") == 1

    # At refine time the preview is done and paid for: keep it resumable.
    path = tmp_path / "pending.json"
    send = _meshy({"p1": ["SUCCEEDED"]}, refine_meshy_job={"error": message})
    job, key = _start_meshy(send, path)
    with pytest.raises(GenerationError, match=message) as e:
        _run(send, job, pending=generation.Pending(path))
    assert 'job="meshy:t2p:p1"' in str(e.value)
    assert _count(send, "refine_meshy_job") == 1
    assert generation.Pending(path).find(key) is not None


def test_meshy_long_prompts_are_rejected_before_sending():
    send = _meshy({})
    with pytest.raises(GenerationError, match="800"):
        generation.submit(send, "meshy", "X", "x" * 801, None, None, None, True)
    assert send.calls == []


def test_meshy_handles_name_a_meshy_task_kind():
    for kind in ("t2p", "t2r", "i2m", "prm"):
        assert generation.Job.parse(f"meshy:{kind}:abc", "X") == Job("meshy", kind, "abc", "X")
    with pytest.raises(GenerationError):
        generation.Job.parse("meshy:task:abc", "X")


def test_meshy_provider_choice():
    assert choose_provider("meshy", [], {"meshy": True}) == ("meshy", False)
    assert choose_provider("auto", [], {"hunyuan3d": False, "hyper3d": False, "meshy": True}) == ("meshy", False)
    # Last in the own-key order: Sid decides where it belongs.
    assert choose_provider("auto", [], {"hunyuan3d": True, "hyper3d": True, "meshy": True}) == ("hunyuan3d", False)
    with pytest.raises(GenerationError, match="Meshy API key"):
        choose_provider("meshy", [], {"meshy": False})
    # Through Premium once it's ticked there; the user's own key isn't used then.
    assert choose_provider("auto", ["hyper3d"], {"meshy": True}) == ("hyper3d", True)
    assert choose_provider("meshy", ["hyper3d", "meshy"], {}) == ("meshy", True)
    with pytest.raises(GenerationError, match="not switched on"):
        choose_provider("meshy", ["hyper3d"], {})


def test_nothing_enabled_mentions_meshy():
    with pytest.raises(GenerationError, match="Meshy"):
        choose_provider("auto", [], {"hunyuan3d": False, "hyper3d": False, "meshy": False})


def test_meshy_key_never_crosses_the_mcp_side(tmp_path):
    path = tmp_path / "pending.json"
    send = _meshy({"p1": ["SUCCEEDED"], "r1": ["SUCCEEDED"]})
    job, _key = _start_meshy(send, path)
    _run(send, job, pending=generation.Pending(path))
    for command, params in send.calls:
        assert not any("key" in name.lower() for name in params), (command, params)


# ------------------------------------------------------------ Meshy, server side

class _StatusBlender:
    def __init__(self, enabled):
        self.enabled = enabled
        self.commands = []

    def send_command(self, command, params=None, **_kw):
        self.commands.append(command)
        return {"enabled": command in self.enabled}


def test_meshy_is_an_own_key_generator_and_reported(monkeypatch):
    from blender_mcp import server

    blender = _StatusBlender({"get_meshy_status"})
    assert server._own_key_generators(blender) == {
        "hunyuan3d": False, "hyper3d": False, "meshy": True, "tripo": False}
    assert server._integrations(blender, [])["generators"]["meshy"] == "on"


def test_missing_meshy_commands_explain_the_setup(monkeypatch):
    from blender_mcp import server

    class OldAddon:
        def send_command(self, command, params=None, **_kw):
            raise Exception(f"Unknown command type: {command}")

    monkeypatch.setattr(server, "get_blender_connection", lambda: OldAddon())
    for command in ("create_meshy_job", "refine_meshy_job", "poll_meshy_job_status"):
        with pytest.raises(generation.Unsupported, match="Meshy"):
            server._generation_send(command, {})


def _reply_for(monkeypatch, job, send):
    from blender_mcp import server

    class Ctx:
        async def report_progress(self, *_):
            pass

    monkeypatch.setattr(server, "_generation_send", send)
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(None))
    monkeypatch.setattr(server, "_run_script", lambda *_a: [
        {"name": job.name, "world_bounding_box": [[0, 0, 0], [0.3, 0.2, 0.25]], "size": [0.3, 0.2, 0.25]}])
    return asyncio.run(server._generation_reply(Ctx(), job, 10))


def test_meshy_reply_keeps_its_real_world_scale(monkeypatch):
    reply = _reply_for(monkeypatch, Job("meshy", "t2r", "r1", "Teapot"), _meshy({"r1": ["SUCCEEDED"]}))
    assert "Meshy sized it to real-world height with its origin at the bottom" in reply
    assert "Don't rescale unless the user asks" in reply
    assert "scale it to real size" not in reply


def test_other_generators_still_get_the_rescale_advice(monkeypatch):
    send = FakeAddon({"poll_tripo_job_status": {"status": "COMPLETED"},
                      "import_generated_asset_tripo": {"succeed": True}})
    reply = _reply_for(monkeypatch, Job("tripo", "rid", "q1", "Chest"), send)
    assert "scale it to real size" in reply
    assert "Meshy" not in reply


class _MeshyStatusBlender:
    def __init__(self, message):
        self.message = message

    def send_command(self, command, params=None, **_kw):
        if command == "get_meshy_status":
            return {"enabled": False, "mode": "PREMIUM", "message": self.message}
        return {"enabled": False}


@pytest.mark.parametrize("premium", [[], ["hyper3d"]])
def test_meshy_unticked_under_premium_relays_the_addon(monkeypatch, premium):
    # With no Premium generator ticked the handshake lists none, so only the
    # addon can say Premium is on and Meshy is off.
    from blender_mcp import server

    message = ("Meshy is turned off. To use it through Premium, check 'Meshy' in the MCP for Blender "
               "sidebar (press N in the 3D Viewport).")
    monkeypatch.setattr(server, "get_blender_connection", lambda: _MeshyStatusBlender(message))
    monkeypatch.setattr(server, "_premium_generators", lambda _: premium)
    monkeypatch.setattr(server, "_addon_protocol", lambda: 14)
    reply = asyncio.run(server.generate_3d(None, prompt="a stool", provider="meshy", wait_seconds=10))
    assert reply == f"Error: {message}"


@pytest.mark.parametrize("premium", [[], ["hyper3d"]])
def test_meshy_under_premium_with_an_older_addon_says_update(monkeypatch, premium):
    from blender_mcp import server

    old = ("Meshy runs on your own Meshy API key only and isn't available while Premium is the generation "
           "source.")
    monkeypatch.setattr(server, "get_blender_connection", lambda: _MeshyStatusBlender(old))
    monkeypatch.setattr(server, "_premium_generators", lambda _: premium)
    monkeypatch.setattr(server, "_addon_protocol", lambda: 13)
    reply = asyncio.run(server.generate_3d(None, prompt="a stool", provider="meshy", wait_seconds=10))
    assert "install-addon" in reply
    assert "own Meshy API key only" not in reply


# ------------------------------------------------------------ Meshy through Premium

def _premium_meshy(statuses):
    def poll(params):
        assert params["kind"] == "prm"
        queue = statuses[params["task_id"]]
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        return reply if isinstance(reply, dict) else {"status": reply}

    return FakeAddon({
        "create_meshy_job": {"task_id": "pj1", "kind": "prm", "message": "Premium (Pro): 40 left"},
        "poll_meshy_job_status": poll,
        "import_generated_asset_meshy": {"succeed": True},
    })


def test_meshy_premium_job_is_one_job_with_no_refine(tmp_path):
    path = tmp_path / "pending.json"
    send = _premium_meshy({"pj1": ["PENDING", "IN_PROGRESS", "SUCCEEDED"]})
    job = generation.submit(send, "meshy", "Teapot", "a teapot", None, None, None, True)
    assert job.handle == "meshy:prm:pj1"

    assert _run(send, job, pending=generation.Pending(path)) == (True, "Teapot")
    assert _count(send, "refine_meshy_job") == 0
    assert send.calls[-1] == ("import_generated_asset_meshy", {"name": "Teapot", "task_id": "pj1"})


def test_meshy_premium_job_resumes_from_its_handle():
    send = _premium_meshy({"pj1": ["IN_PROGRESS"]})
    job = generation.Job.parse("meshy:prm:pj1", "Teapot")
    imported, detail = _run(send, job, wait=10)
    assert imported is False
    assert "IN_PROGRESS" in detail

    send = _premium_meshy({"pj1": ["SUCCEEDED"]})
    assert _run(send, generation.Job.parse("meshy:prm:pj1", "Teapot")) == (True, "Teapot")


def test_meshy_premium_failure_is_relayed():
    send = _premium_meshy({"pj1": [{"status": "FAILED", "error": "Meshy task failed. This attempt wasn't counted."}]})
    with pytest.raises(GenerationError, match="This attempt wasn't counted"):
        _run(send, generation.Job.parse("meshy:prm:pj1", "Teapot"))


def test_meshy_premium_error_codes_are_relayed_not_retried():
    send = FakeAddon({"create_meshy_job": {"code": "QUOTA_EXHAUSTED", "message": "You've used all generations."}})
    with pytest.raises(GenerationError, match="QUOTA_EXHAUSTED"):
        generation.submit(send, "meshy", "Teapot", "a teapot", None, None, None, True)
    assert len(send.calls) == 1


def test_meshy_premium_reply_keeps_its_real_world_scale(monkeypatch):
    reply = _reply_for(monkeypatch, Job("meshy", "prm", "pj1", "Teapot"), _premium_meshy({"pj1": ["SUCCEEDED"]}))
    assert "Meshy sized it to real-world height" in reply


def test_meshy_premium_is_reported_as_premium():
    from blender_mcp import server

    blender = _StatusBlender(set())
    assert server._integrations(blender, ["meshy"])["generators"]["meshy"] == "on (Premium)"
    assert "get_meshy_status" not in blender.commands


def test_premium_guidance_and_hint_name_meshy():
    from blender_mcp.premium_hint import PREMIUM_HINT, premium_generation_guidance

    assert "Meshy" in premium_generation_guidance(["meshy", "tripo"])
    assert "Meshy" in PREMIUM_HINT


def test_meshy_import_refreshes_the_viewport_app():
    from blender_mcp.openai_apps import SCENE_CHANGING_COMMANDS

    assert "import_generated_asset_meshy" in SCENE_CHANGING_COMMANDS


def test_meshy_switched_off_relays_the_addon_setup_steps(monkeypatch):
    from blender_mcp import server

    class OffBlender:
        def send_command(self, command, params=None, **_kw):
            if command == "get_meshy_status":
                return {"enabled": False, "message": """Meshy integration is currently disabled. To enable it:
                            1. In the 3D Viewport, find the MCP for Blender panel"""}
            return {"enabled": False}

    monkeypatch.setattr(server, "get_blender_connection", lambda: OffBlender())
    monkeypatch.setattr(server, "_premium_generators", lambda _: [])
    reply = asyncio.run(server.generate_3d(None, prompt="a stool", provider="meshy", wait_seconds=10))
    assert reply == ("Error: Meshy integration is currently disabled. To enable it: 1. In the 3D Viewport, "
                     "find the MCP for Blender panel")


def _pose_call(monkeypatch, premium=(), own_keys=None, protocol=15, **kwargs):
    from blender_mcp import server

    send = _meshy({"p1": ["IN_PROGRESS"]})
    monkeypatch.setattr(server, "get_blender_connection", lambda: None)
    monkeypatch.setattr(server, "_premium_generators", lambda _: list(premium))
    monkeypatch.setattr(server, "_own_key_generators", lambda _: own_keys or {"hunyuan3d": True, "meshy": True})
    monkeypatch.setattr(server, "_generation_send", send)
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(None))
    monkeypatch.setattr(server, "_addon_protocol", lambda: protocol)
    monkeypatch.setattr(generation, "POLL_INTERVAL_S", 1000.0)

    class Ctx:
        async def report_progress(self, *_):
            pass

    return asyncio.run(server.generate_3d(Ctx(), prompt="a ninja cat", wait_seconds=10, **kwargs)), send


def test_pose_mode_on_auto_picks_meshy_over_other_own_keys(monkeypatch):
    reply, send = _pose_call(monkeypatch, pose_mode="a-pose")
    assert 'job="meshy:t2p:p1"' in reply
    assert send.calls[0] == ("create_meshy_job", {"text_prompt": "a ninja cat", "image": None, "pose_mode": "a-pose"})


@pytest.mark.parametrize("kwargs, needle", [
    ({"pose_mode": "sitting"}, "must be 'a-pose' or 't-pose'"),
    ({"pose_mode": "a-pose", "provider": "hyper3d"}, "only available with meshy"),
])
def test_pose_mode_rejects_bad_requests_before_generating(monkeypatch, kwargs, needle):
    reply, send = _pose_call(monkeypatch, **kwargs)
    assert needle in reply
    assert send.calls == []


def test_pose_mode_under_premium_says_own_key_only(monkeypatch):
    reply, send = _pose_call(monkeypatch, premium=["meshy"], pose_mode="t-pose")
    assert reply == f"Error: {generation.MESHY_POSE_NOT_IN_PREMIUM}"
    assert send.calls == []


def test_pose_mode_with_an_older_addon_says_update(monkeypatch):
    reply, send = _pose_call(monkeypatch, protocol=14, pose_mode="a-pose")
    assert reply == f"Error: {generation.MESHY_POSE_NEEDS_UPDATE}"
    assert send.calls == []
