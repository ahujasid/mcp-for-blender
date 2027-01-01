"""Blender main-thread entry point. Standard input is private to the queue."""
import inspect
import json
import re
from pathlib import Path
import sys


def dispatch(root, line, run, *, worker_marker: str = ""):
    """Handle either queue protocol without retrying a script after an exception."""
    line = line.lstrip()
    if line.startswith("{"):
        job_id, body = None, line
    else:
        job_id, _, body = line.partition(" ")
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise ValueError("Invalid queue job ID")
    request = json.loads(body)
    if not isinstance(request, dict):
        raise ValueError("Expected a job object")
    params = inspect.signature(run).parameters
    kwargs = {}
    if job_id and "job_id" in params:
        kwargs["job_id"] = job_id
    if worker_marker and "worker_marker" in params:
        kwargs["worker_marker"] = worker_marker
    if job_id and "job_id" in params:
        return run(root, request, **kwargs)

    # During an update an older queue or operation module may still be live.
    # Image rollback requires a job ID known to both the manager and the worker.
    steps = request.get("steps", []) if request.get("op") == "batch" else []
    if request.get("overwrite") or any(step.get("overwrite") for step in steps):
        raise RuntimeError("Image replacement requires a compatible queue and worker. Reconnect after updating.")
    return run(root, request, **kwargs)


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import plus_ops
    from plus_shared import format_exception

    root_path = Path(sys.argv[-2])
    marker = sys.argv[-1]
    for line in sys.stdin:
        try:
            result = dispatch(root_path, line, plus_ops.run, worker_marker=marker)
            payload = json.dumps({"result": result}, allow_nan=False)
            if len(payload) > 1_000_000:
                raise ValueError("Result exceeds 1 MB. Write large outputs to project files.")
        except Exception as exc:
            text, detail = format_exception(exc, root_path)
            payload = json.dumps({"error": text, "error_detail": detail}, allow_nan=False)
        print("\n" + marker + payload, flush=True)


if __name__ == "__main__":
    main()
