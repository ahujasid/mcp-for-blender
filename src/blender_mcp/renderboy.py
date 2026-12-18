"""render_cloud: a final Cycles render of the open scene on RenderBoy's cloud GPUs.

One call does the whole render, like generate_3d does a generation: start it
(the addon packs and uploads the scene), wait, and once it ends download the
frames into Blender. If time runs out the caller gets a handle ("job_..." once
RenderBoy has the job, "rbsub_..." while the scene is still uploading) and
passes it back as `job` to keep waiting, so no client timeout strands a paid
render. A call without `job` always starts a new render: the scene may have
changed since the last one, so a repeat is never matched to an earlier render.
With `job` and `resume`, a render that stopped (its spend limit, the credit, a
cancel, a fault of RenderBoy's) is resumed: the same uploaded scene, only the
frames it hasn't stored.

The addon holds the RenderBoy token and makes every request to RenderBoy on
worker threads; its socket commands (renderboy_submit, renderboy_check,
renderboy_fetch, renderboy_resume) only start work or say where it is, so this
module does the waiting. Errors come back as RenderBoy's own {code, message,
fix}, unchanged.
"""

import asyncio
import json
import time
import uuid
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from typing import Any, Awaitable, Callable

FINAL_STATES = ("done", "failed", "cancelled")
SUBMISSION_PREFIX = "rbsub_"
POLL_INTERVAL_S = 1.0
# Addons from this protocol on can render in the cloud.
RENDERBOY_PROTOCOL = 20

UNAVAILABLE = ("Cloud rendering is switched off. Ask the user to tick RenderBoy under Cloud Rendering in the MCP "
               "for Blender sidebar in Blender (press N in the 3D Viewport) and click Connect RenderBoy.")

Send = Callable[[str, dict], Any]
Progress = Callable[[float, float], Awaitable[None]]


# Pages on renderboy.dev the agent hands the user carry this, so a sign-up or a
# purchase from them is counted as coming from MCP for Blender.
REF = "mcp-for-blender"


def site_link(url: str | None) -> str | None:
    """`url` with ?ref=mcp-for-blender when it is a page on renderboy.dev (not the
    API or file hosts) without a ref of its own; anything else as it is."""
    try:
        parts = urlparse(url or "")
    except ValueError:
        return url
    if parts.netloc not in ("renderboy.dev", "www.renderboy.dev"):
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(key == "ref" for key, _value in query):
        return url
    return urlunparse(parts._replace(query=urlencode(query + [("ref", REF)])))


class RenderBoyError(Exception):
    """A failure with RenderBoy's {code, message, fix}, relayed as is."""

    def __init__(self, fields: dict):
        super().__init__(fields.get("message") or fields.get("code"))
        self.fields = fields


class Lost(Exception):
    """Blender no longer knows an upload it was making (it was restarted)."""


def _relay(result: Any) -> dict:
    if not isinstance(result, dict):
        raise RenderBoyError({"code": "BAD_RESPONSE", "message": f"Unexpected reply from Blender: {result!r}",
                              "fix": "Update the Blender addon and try again."})
    if isinstance(result.get("error"), dict):
        raise RenderBoyError(result["error"])
    return result


def new_idempotency_key() -> str:
    return "mcp-" + uuid.uuid4().hex


def submit(send: Send, frames: str | None, gpus: int | None, max_spend_usd: float | None,
           idempotency_key: str, **options) -> str:
    """Start the render: the addon saves a copy and answers at once while a
    worker packs and uploads it. Returns the render's handle. `options`
    (machine, memory_gib, max_frame_minutes) are sent only when given."""
    params = {"frames": frames, "gpus": gpus, "max_spend_usd": max_spend_usd, "idempotency_key": idempotency_key}
    params.update({k: v for k, v in options.items() if v is not None})
    reply = _relay(send("renderboy_submit", params))
    job = reply.get("job") or {}
    return job.get("job_id") or reply["submission"]


def resume(send: Send, handle: str, max_spend_usd: float | None, gpus: int | None,
           max_frame_minutes: int | None) -> str:
    """Ask RenderBoy to resume a job that stopped; `wait` then follows it.
    Only the values given are sent. Returns the job's id."""
    params = {"job_id": handle, "max_spend_usd": max_spend_usd, "gpus": gpus, "max_frame_minutes": max_frame_minutes}
    reply = _relay(send("renderboy_resume", {k: v for k, v in params.items() if v is not None}))
    return reply.get("job_id") or handle


def resume_hint(handle: str) -> str:
    return (f'Call render_cloud(job="{handle}") to keep waiting; it downloads the frames into Blender when the '
            "render ends. Don't start a new render.")


def resumable_hint(handle: str) -> str:
    return (f'RenderBoy can resume this render: render_cloud(job="{handle}", resume=True) renders only the frames '
            "it hasn't stored, from the scene as it was uploaded (add max_spend_usd, the new total, if it stopped "
            "at its spend limit). Ask the user first; if the scene has changed since, start a new render instead.")


def _status(reply: dict, stage: str) -> str:
    if stage == "upload" and not reply.get("submission"):
        return "waiting for RenderBoy's answer"
    if stage == "upload":
        sent, size = reply.get("bytes_sent") or 0, reply.get("size")
        pct = f" {sent * 100 // size}%" if size else ""
        return f"{reply.get('state') or 'preparing'}{pct}: {reply.get('detail') or 'preparing the scene'}"
    if stage == "fetch":
        size = ""
        if reply.get("bytes_total"):
            size = f", {(reply.get('bytes_done') or 0) / 1e6:.0f} of {reply['bytes_total'] / 1e6:.0f} MB"
        return f"downloading, {reply.get('done') or 0} of {reply.get('total') or '?'} files{size}"
    job = reply.get("job") or {}
    frames = f", {job.get('frames_done') or 0}/{job['frames_total']} frames" if job.get("frames_total") else ""
    detail = f": {job['detail']}" if job.get("detail") else ""
    return f"{job.get('state')}{frames}{detail}"


async def wait(send: Send, handle: str, wait_seconds: float, progress: Progress | None = None,
               sleep=asyncio.sleep, clock=time.monotonic) -> dict:
    """Follow a render until it ends, then download its files into Blender.
    {"finished": True, job, folder, files, opened} once it has; else
    {"finished": False, handle, status} when time ran out."""
    start = clock()

    async def tick() -> bool:
        """Wait a beat; False when out of time."""
        elapsed = clock() - start
        if elapsed + POLL_INTERVAL_S > wait_seconds:
            return False
        if progress:
            try:
                await progress(elapsed, wait_seconds)
            except Exception:
                pass
        await sleep(POLL_INTERVAL_S)
        return True

    # 1. The scene is packed and uploaded, and RenderBoy creates the job.
    while True:
        reply = send("renderboy_check", {"job_id": handle})
        error = reply.get("error") if isinstance(reply, dict) else None
        if isinstance(error, dict):
            if handle.startswith(SUBMISSION_PREFIX) and error.get("code") == "NOT_FOUND":
                raise Lost(handle)
            raise RenderBoyError(error)
        reply = _relay(reply)
        job = reply.get("job")
        if job:
            handle = job["job_id"]
            break
        if not await tick():
            return {"finished": False, "handle": handle, "status": _status(reply, "upload")}

    # 2. It renders, until done, failed or cancelled.
    while job.get("state") not in FINAL_STATES:
        if not await tick():
            return {"finished": False, "handle": handle, "status": _status(reply, "render"), "job": job}
        reply = _relay(send("renderboy_check", {"job_id": handle}))
        job = reply.get("job") or job

    # 3. Its files come down into Blender: all of a done job, what a stopped one stored.
    result = {"finished": True, "job": job}
    if job.get("state") == "done" or job.get("frames_done"):
        while True:
            fetched = _relay(send("renderboy_fetch", {"job_id": handle}))
            if fetched.get("state") == "failed" and isinstance(fetched.get("error"), dict):
                raise RenderBoyError(fetched["error"])
            if fetched.get("state") == "done":
                break
            if not await tick():
                return {"finished": False, "handle": handle, "status": _status(fetched, "fetch"), "job": job}
        result.update(job=fetched.get("job") or job, folder=fetched.get("folder"),
                      files=fetched.get("files") or [], opened=fetched.get("opened"),
                      on_screen=fetched.get("on_screen"), temporary=fetched.get("temporary"))
    return result


def describe(result: dict) -> dict:
    """What render_cloud answers once the render has ended."""
    job = result["job"]
    reply = {
        "state": job.get("state"),
        "job": job.get("job_id"),
        "frames": f"{job.get('frames_done') or 0} of {job.get('frames_total') or 0}",
        "cost_usd": job.get("cost_usd"),
        "page_url": site_link(job.get("page_url")),
    }
    if result.get("folder"):
        reply["folder"] = result["folder"]
        reply["files"] = len(result.get("files") or [])
        reply["opened_in_blender"] = result.get("opened")
        if result.get("opened") and not result.get("on_screen"):
            reply["note"] = ("It is loaded into Blender as an image, not shown: no Image Editor is open. The user can "
                             "pick it in any Image Editor.")
        if result.get("temporary"):
            reply["note"] = " ".join(filter(None, (reply.get("note"),
                                                   "The .blend was never saved, so the files are in a temporary "
                                                   "folder.")))
    if job.get("error"):
        reply["error"] = job["error"]
    if job.get("warnings"):
        reply["warnings"] = job["warnings"]
    if job.get("state") in ("failed", "cancelled") and job.get("resumable") and job.get("job_id"):
        # Its error's fix names RenderBoy's REST route; here it is this call.
        reply["next"] = resumable_hint(job["job_id"])
    return reply


def render_reply(payload: dict) -> str:
    return json.dumps(payload, indent=2)


def error_reply(error: RenderBoyError) -> str:
    return render_reply({"error": error.fields})
