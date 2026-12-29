"""Blender main-thread entry point. Standard input is private to the queue."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plus_ops
from plus_shared import brief


def main():
    root, marker = sys.argv[-2:]
    for line in sys.stdin:
        try:
            result = plus_ops.run(Path(root), json.loads(line))
            payload = json.dumps({"result": result}, allow_nan=False)
            if len(payload) > 1_000_000:
                raise ValueError("Result exceeds 1 MB. Write large outputs to project files.")
        except Exception as exc:
            payload = json.dumps({"error": brief(f"{type(exc).__name__}: {exc}")})
        print("\n" + marker + payload, flush=True)


if __name__ == "__main__":
    main()
