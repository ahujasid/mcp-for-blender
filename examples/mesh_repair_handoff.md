# Selected live mesh cleanup with a second MCP server

[`mesh_repair_handoff.py`](mesh_repair_handoff.py) is an optional host-side example
for handing a selected Blender mesh to the external
[Mesh Repair MCP](https://github.com/alphadl/mesh-repair-mcp) server. It uses this
project's existing `execute_blender_code` and `look` tools and adds no tools or
dependencies to the normal MCP for Blender installation.

The example snapshots the current in-memory triangle geometry, applies one
explicit operation on a separate repair branch, checks fixed acceptance
requirements, and adds a new object for visual review. It never saves or replaces
the current `.blend` file. Unsaved changes to the source are included in the
snapshot; the original object, its mesh data, selection and active object are
left in place.

## Supported input

Use a selected, static triangle mesh in **Object Mode**, with at most 5,000
vertices and 5,000 triangles. The example refuses modifiers, parents,
constraints, animation, vertex groups, shape keys, UVs, material slots, colors,
custom mesh attributes, custom normals and smooth shading. Loose wire edges
cannot be represented; unused vertices can. If preparation is necessary, make
and inspect an explicit copy yourself first.

This is a geometry handoff, not a scene or attribute round trip. Collection
membership, object custom properties and other presentation settings are not
copied. It is deliberately limited to these operations:

| `--operation` | Requested change |
| --- | --- |
| `clean` | Merge exactly coincident vertices, remove duplicate/degenerate triangles and unused vertices. Do not use this when coincident, separately indexed surfaces are intentional. |
| `orient` | Make triangle winding consistent using Mesh Repair's default nested-shell-preserving orientation behavior. |
| `remove_loose_geometry` | Remove vertices unused by triangles, preserving separately indexed vertices used by faces. |

There is no automatic hole filling, component removal, voxel remeshing or
inference of which opening is a defect. The server can reject an operation that
violates its policy even when the operation was requested.

## Run from a checkout

1. Install the add-on and connect it in a running **GUI Blender** as described
   in the main README. Keep other modeling clients idle during the handoff.
2. In a separate host Python 3.10+ environment, install this checkout and the
   optional server. These dependencies do not belong in Blender's Python:

   ```sh
   python -m venv .venv-repair
   .venv-repair/bin/python -m pip install -e . "mesh-repair-mcp==0.6.0"
   ```

   On Windows, use `.venv-repair\Scripts\python.exe` in place of the Unix
   interpreter path. The example starts both servers using that interpreter,
   through `python -m blender_mcp` and `python -m agentic_mesh mcp`.
3. Write `contract.json` using the intended result. For a closed solid with one
   connected component and no through-holes, for example:

   ```json
   {
     "require_closed": true,
     "expected_components": 1,
     "expected_genus": 0
   }
   ```

   A part with a through-bore needs a different topology target. Coordinates,
   dimensions and tolerances in this contract use **object-local units**;
   object transforms and the scene unit scale are recorded separately. See the
   external server's [delivery contract documentation](https://github.com/alphadl/mesh-repair-mcp/blob/v0.6.0/docs/delivery.md)
   for dimensions and other explicit constraints. The example passes the
   contract unchanged and does not weaken it after a failure.
4. Select the source mesh, then run:

   ```sh
   .venv-repair/bin/python examples/mesh_repair_handoff.py \
     --object Part --operation clean --contract contract.json \
     --out /absolute/path/to/new-repair-run \
     --request "Clean duplicate geometry from Part and keep the original"
   ```

   Replace `--request` with the user's original request; it is passed unchanged
   as `user_prompt` to MCP for Blender and as the repair task description.
   `--host` and `--port` select the existing Blender connection, defaulting to
   `localhost:9876`. The output directory must not already exist.

The host enables `BLENDER_MCP_SAFE_MODE=1` for its MCP for Blender process and
also validates both generated scripts locally with the same validator. Source
names and returned coordinates are encoded as data. The handoff uses no raw
socket commands, external `.blend` datablock loading or safe-mode exception.

## Read the result before using the copy

`report.json` records the source snapshot, unchanged contract, operation event,
session/revision, finalized evidence and export receipt. `source.npz` and the
separate `workspace/` retain the geometric baseline and repair history.

| Result | Behavior |
| --- | --- |
| `ready` | Export and read back the same finalized revision; add a separate live object. |
| `needs_review` | Stop before export and insertion by default. Inspect the evidence first. Passing `--accept-needs-review` on a new run allows a `_REVIEW_COPY` object and `review-copy.npz`; the verdict stays `needs_review`. |
| `failed` or an unrecognized status | Do not export or add a live object, including when `--accept-needs-review` is set. |
| Rejected operation | Preserve the baseline and return the rejection event; no live copy. |

Even a successful cleanup can remain `needs_review` because shape preservation
uses finite surface samples. The example retains that uncertainty instead of
turning passing topology checks into an overall `ready` result.

Before insertion the script rechecks that the source geometry, transform and
editing context still match the snapshot. The return path compares the decoded
NPZ with Blender's actual mesh data and runs independent BMesh checks for
boundary/nonmanifold edges, zero-area faces and inconsistent winding. These
checks do not replace the server's contract or prove appearance or intended
design. No geometric verdict is converted into a human review.

The new, **unselected** object keeps the source's orientation and scale but is
translated along world X beyond the current visible scene bounds for review.
The translation and resulting matrix are in `report.json`. This avoids
overlapping the original because `look(target=...)` frames an object without
isolating it. After reviewing, you can position the copy as needed. The original
is never hidden or moved by the example.

The final `look` call requests four wireframe views and saves `review.png` when
available. Read `view_notes`: older add-ons can fall back to a plain viewport.
If capture fails, the copy remains and `view_error` explains that manual Blender
inspection is required. Inspect shape, winding and intended openings yourself
before using or saving the copy.

Exit status `0` means a copy was inserted; visual acceptance is still pending.
Status `3` means the delivery or operation gate blocked it. Status `1` means an
execution error. If an error leaves `outcome: "insertion_pending"`, inspect the
reported `candidate_object` in Blender before retrying: a connection timeout
does not prove that insertion failed. The example never retries a mutating call.

## Validation

Normal unit tests need only the project's test environment:

```sh
python -m pytest tests/test_mesh_repair_handoff.py tests/test_safe_mode.py
```

For optional real Blender and Mesh Repair MCP checks, install the optional
dependency above and set `BLENDER_TEST_EXECUTABLE` to a Blender executable:

```sh
BLENDER_TEST_EXECUTABLE=/path/to/blender \
  python -m pytest tests/test_mesh_repair_handoff.py
```

Those smoke tests execute the exact generated scripts in a real background
Blender process and call the actual repair server over MCP stdio. They exercise
duplicate-face cleanup, fixed-contract failure, review gating, source/context
preservation, unsupported attributes and stale-source rejection. Their test-only
transport does **not** exercise the GUI add-on's socket or viewport capture;
those still require the live GUI setup described above.
