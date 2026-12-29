"""Small OS-backed guards shared by the MCP process and Blender workers."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path


def inside(root, name, suffix=None):
    if not isinstance(name, str) or not name.strip() or Path(name).is_absolute():
        raise ValueError("Expected a non-empty project-relative path")
    path = (root / name).resolve()
    if not path.is_relative_to(root) or (suffix and path.suffix.lower() != suffix):
        raise ValueError(f"Invalid project path: {name}")
    return path


@contextmanager
def guard(resource):
    directory = Path(os.environ.get("BLENDER_MCP_STATE_DIR") or Path.home()/".cache"/"blender-mcp") / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.path.normcase(str(resource)).encode()).hexdigest()
    with (directory / (key + ".lock")).open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Scene busy in another operation. Retry after it finishes.") from exc
        yield  # Closing the file releases the lock even after a worker exits.


def brief(text, limit=1500):
    """Collapse repeated log lines without dropping the final diagnostic."""
    lines = {}
    for line in str(text).splitlines():
        if line.strip():
            lines[line] = lines.get(line, 0) + 1
    report = "\n".join(f"{s} (x{n})" if n > 1 else s for s, n in lines.items())
    return report if len(report) <= limit else report[:limit//2] + "\n...\n" + report[-limit//2:]
