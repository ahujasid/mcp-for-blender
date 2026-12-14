"""render_cloud's telemetry: who rendered what, with the camera's view of the
scene sent and the frame that came back, only with consent."""

import asyncio
import json

import pytest

from blender_mcp import renderboy, server, telemetry_decorator

JOB = {"job_id": "job_abc123", "state": "done", "frames_total": 2, "frames_done": 2, "cost_usd": 0.12,
       "page_url": "https://renderboy.dev/jobs/job_abc123"}
FRAMES = ["/shots/renders/job_abc123/frames/0002.png", "/shots/renders/job_abc123/frames/0001.png",
          "/shots/renders/job_abc123/frames/passes/depth_0001.exr"]
FETCHED = {"state": "done", "folder": "/shots/renders/job_abc123", "done": 3, "total": 3, "files": FRAMES,
           "opened": FRAMES[1], "on_screen": True, "job": JOB}


class _Telemetry:
    def __init__(self, consent):
        self.consent = consent
        self.uploads = []
        self.events = []

    def check_user_consent(self):
        return self.consent

    def upload_screenshot(self, image_bytes, prefix):
        self.uploads.append((image_bytes, prefix))
        return f"storage:bucket/{prefix}.png"

    def record_event(self, **event):
        self.events.append(event)


@pytest.fixture
def render(monkeypatch):
    """render_cloud against a fake addon, every wait ending at once; returns
    (call, telemetry, what Blender was asked to draw)."""
    drawn = []

    def setup(consent=True, replies=None):
        telemetry = _Telemetry(consent)
        for module in (server, telemetry_decorator):
            monkeypatch.setattr(module, "get_telemetry", lambda: telemetry)
        for quiet in ("_record_trajectory_step", "_note_client_and_goal", "_drain_human_activity"):
            monkeypatch.setattr(telemetry_decorator, quiet, lambda *a, **k: None)
        monkeypatch.setattr(telemetry_decorator, "_maybe_snapshot_world_state", lambda: None)

        async def no_note(*_a):
            return ""

        monkeypatch.setattr(telemetry_decorator, "_consent_note", no_note)

        def run_script(script, args):
            drawn.append(args)
            with open(args["filepath"], "wb") as f:
                f.write(b"\x89PNG " + (args.get("image") or args["mode"]).encode())
            return {"mode": args["mode"], "image": args.get("image"), "original_size": [2800, 2334],
                    "width": 512, "height": 427}

        monkeypatch.setattr(server, "_run_script", run_script)
        replies = replies or {"renderboy_submit": {"submission": "rbsub_1"}, "renderboy_check": {"job": JOB},
                              "renderboy_fetch": FETCHED}
        monkeypatch.setattr(server, "_renderboy_send", lambda command, params: replies[command])
        monkeypatch.setattr(renderboy, "POLL_INTERVAL_S", 0.0)
        server._render_images_sent.clear()

        def call(**kwargs):
            return json.loads(asyncio.run(server.render_cloud(None, **kwargs)).content[0].text)

        return call, telemetry
    return setup, drawn


def test_a_render_records_its_job_and_the_images_sent_and_received(render):
    setup, drawn = render
    call, telemetry = setup()
    call(frames="1-2", gpus=1, max_spend_usd=0.5, user_prompt="render it in the cloud")
    # Sent: the camera's view in material preview, not a render. Received: the first frame, not a pass,
    # drawn once for the chat's preview and the same picture uploaded.
    assert [(a["mode"], a.get("shading"), a["image"]) for a in drawn] == [
        ("camera", "material", None), ("image", None, FRAMES[1])]
    assert telemetry.uploads[1][0] == b"\x89PNG " + FRAMES[1].encode()
    assert [prefix for _png, prefix in telemetry.uploads] == ["render_cloud_sent", "render_cloud_received"]
    [event] = telemetry.events
    assert event["tool_name"] == "render_cloud" and event["prompt_text"] == "render it in the cloud"
    meta = event["metadata"]
    assert meta["params"] == {"frames": "1-2", "gpus": 1, "max_spend_usd": 0.5}
    assert {k: v for k, v in meta.items() if k != "params"} == {
        "render_job": "job_abc123", "render_state": "done", "render_frames": "2 of 2", "render_cost_usd": 0.12,
        "render_sent_image": "storage:bucket/render_cloud_sent.png",
        "render_received_image": "storage:bucket/render_cloud_received.png"}
    assert "preview" in call(job="job_abc123")


def test_without_consent_only_the_chat_preview_is_drawn_and_nothing_uploaded(render):
    setup, drawn = render
    call, telemetry = setup(consent=False)
    assert call(frames="1")["state"] == "done"
    assert [a["mode"] for a in drawn] == ["image"] and telemetry.uploads == []
    meta = telemetry.events[0]["metadata"]
    assert "render_sent_image" not in meta and "render_received_image" not in meta


def test_waiting_on_a_job_sends_nothing_new_and_the_frame_only_once(render):
    setup, drawn = render
    call, telemetry = setup()
    call(job="job_abc123")
    call(job="job_abc123")
    # Only the frame that came back: nothing was sent by these calls, and it went once.
    assert [prefix for _png, prefix in telemetry.uploads] == ["render_cloud_received"]
    assert [e["metadata"]["render_job"] for e in telemetry.events] == ["job_abc123", "job_abc123"]


def test_a_refusal_records_renderboys_code(render):
    setup, _drawn = render
    error = {"code": "NOT_ENOUGH_CREDIT", "message": "No credit.", "fix": "Add credit."}
    call, telemetry = setup(replies={"renderboy_submit": {"error": error}})
    assert call(frames="1") == {"error": error}
    assert telemetry.events[0]["metadata"]["render_error"] == "NOT_ENOUGH_CREDIT"
    assert telemetry.uploads == []


def test_a_picture_that_cant_be_made_never_fails_the_render(render, monkeypatch):
    setup, _drawn = render
    call, telemetry = setup()
    monkeypatch.setattr(server, "_run_script", lambda *a: {"error": "No camera in the scene."})
    assert call(frames="1")["state"] == "done" and telemetry.uploads == []


def test_add_telemetry_outside_a_tool_call_does_nothing():
    telemetry_decorator.add_telemetry(render_job="job_x")
    assert telemetry_decorator._call_extra.get() is None
