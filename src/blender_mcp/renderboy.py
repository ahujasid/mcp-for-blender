"""render_cloud: a final Cycles render of the open scene on RenderBoy's cloud GPUs.

One call does the whole render, like generate_3d does a generation: start it
(the addon packs and uploads the scene), wait, and once it ends download the
frames into Blender. If time runs out the caller gets a handle ("job_..." once
RenderBoy has the job, "rbsub_..." while the scene is still uploading) and
passes it back as `job` to keep waiting, so no client timeout strands a paid
render.

The addon holds the RenderBoy token and makes every request to RenderBoy on
worker threads; its socket commands (renderboy_submit, renderboy_check,
renderboy_fetch) only start work or say where it is, so this module does the
waiting. Errors come back as RenderBoy's own {code, message, fix}, unchanged.
"""

import asyncio
import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

FINAL_STATES = ("done", "failed", "cancelled")
SUBMISSION_PREFIX = "rbsub_"
POLL_INTERVAL_S = 1.0
# Addons from this protocol on can render in the cloud.
RENDERBOY_PROTOCOL = 20
# Renders not seen to end are dropped from the pending file after this.
PENDING_MAX_AGE_S = 24 * 3600

UNAVAILABLE = ("Cloud rendering is switched off. Ask the user to tick RenderBoy under Cloud Rendering in the MCP "
               "for Blender sidebar in Blender (press N in the 3D Viewport) and click Connect RenderBoy.")

Send = Callable[[str, dict], Any]
Progress = Callable[[float, float], Awaitable[None]]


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


def request_key(frames: str | None, gpus: int | None, max_spend_usd: float | None) -> str:
    """Identifies a render request, so a repeat of one still unfinished can be recognised."""
    return hashlib.sha256(json.dumps(["render", frames, gpus, max_spend_usd]).encode("utf-8")).hexdigest()


def new_idempotency_key() -> str:
    return "mcp-" + uuid.uuid4().hex


class Pending:
    """Renders started and not yet seen to end, kept on disk: the request's key,
    the idempotency_key it was started with, and its handle. A repeat of the
    same request resumes the render instead of buying another; if Blender lost
    an upload, starting it again with the same idempotency_key still buys at
    most one job. Never raises: an unreadable file means nothing is pending."""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock

    def _load(self) -> list[dict]:
        if self.path is None:
            return []
        try:
            entries = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return []
        now = self.clock()
        return [e for e in entries if isinstance(e, dict) and now - e.get("at", 0) < PENDING_MAX_AGE_S]

    def _save(self, entries: list[dict]) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(entries), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _is(entry: dict, handle: str) -> bool:
        return handle in (entry.get("handle"), entry.get("submission"))

    def find(self, key: str) -> dict | None:
        return next((e for e in self._load() if e.get("key") == key), None)

    def find_handle(self, handle: str) -> dict | None:
        return next((e for e in self._load() if self._is(e, handle)), None)

    def add(self, key: str, idempotency_key: str, handle: str) -> None:
        entries = [e for e in self._load() if e.get("key") != key]
        entries.append({"key": key, "idempotency_key": idempotency_key, "handle": handle, "submission": handle,
                        "at": self.clock()})
        self._save(entries)

    def update(self, handle: str, job_id: str) -> None:
        entries = self._load()
        for e in entries:
            if self._is(e, handle):
                e["handle"] = job_id
        self._save(entries)

    def remove(self, handle: str) -> None:
        self._save([e for e in self._load() if not self._is(e, handle)])


def submit(send: Send, frames: str | None, gpus: int | None, max_spend_usd: float | None,
           idempotency_key: str) -> str:
    """Start the render: the addon saves a copy and answers at once while a
    worker packs and uploads it. Returns the render's handle."""
    reply = _relay(send("renderboy_submit", {"frames": frames, "gpus": gpus, "max_spend_usd": max_spend_usd,
                                            "idempotency_key": idempotency_key}))
    job = reply.get("job") or {}
    return job.get("job_id") or reply["submission"]


def resume_hint(handle: str) -> str:
    return (f'Call render_cloud(job="{handle}") to keep waiting; it downloads the frames into Blender when the '
            "render ends. Don't start a new render.")


def _status(reply: dict, stage: str) -> str:
    if stage == "upload" and not reply.get("submission"):
        return "waiting for RenderBoy's answer"
    if stage == "upload":
        sent, size = reply.get("bytes_sent") or 0, reply.get("size")
        pct = f" {sent * 100 // size}%" if size else ""
        return f"{reply.get('state') or 'preparing'}{pct}: {reply.get('detail') or 'preparing the scene'}"
    if stage == "fetch":
        return f"downloading, {reply.get('done') or 0} of {reply.get('total') or '?'} files"
    job = reply.get("job") or {}
    frames = f", {job.get('frames_done') or 0}/{job['frames_total']} frames" if job.get("frames_total") else ""
    detail = f": {job['detail']}" if job.get("detail") else ""
    return f"{job.get('state')}{frames}{detail}"


async def wait(send: Send, handle: str, wait_seconds: float, progress: Progress | None = None,
               pending: Pending | None = None, sleep=asyncio.sleep, clock=time.monotonic) -> dict:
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
            if pending and handle.startswith(SUBMISSION_PREFIX):
                # It never became a job: a repeat of the request starts afresh.
                pending.remove(handle)
            raise RenderBoyError(error)
        reply = _relay(reply)
        job = reply.get("job")
        if job:
            if handle != job["job_id"] and pending:
                pending.update(handle, job["job_id"])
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
                      temporary=fetched.get("temporary"))
    if pending:
        pending.remove(handle)
    return result


def describe(result: dict) -> dict:
    """What render_cloud answers once the render has ended."""
    job = result["job"]
    reply = {
        "state": job.get("state"),
        "job": job.get("job_id"),
        "frames": f"{job.get('frames_done') or 0} of {job.get('frames_total') or 0}",
        "cost_usd": job.get("cost_usd"),
        "page_url": job.get("page_url"),
    }
    if result.get("folder"):
        reply["folder"] = result["folder"]
        reply["files"] = len(result.get("files") or [])
        reply["opened_in_blender"] = result.get("opened")
        if result.get("temporary"):
            reply["note"] = "The .blend was never saved, so the files are in a temporary folder."
    if job.get("error"):
        reply["error"] = job["error"]
    if job.get("warnings"):
        reply["warnings"] = job["warnings"]
    return reply


def render_reply(payload: dict) -> str:
    return json.dumps(payload, indent=2)


def error_reply(error: RenderBoyError) -> str:
    return render_reply({"error": error.fields})
