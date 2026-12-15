"""World Labs Atlas worlds: generate_gaussian_world's flow, and the addon's own-key and Premium
paths. Blender imports Gaussian splats from 5.3 on, so everything stays off below it.

On the user's own key the addon runs Atlas's chain itself: an image from the prompt (for text),
its camera and depth, three rounds of views around the scene, then splats from every view.
"""
import asyncio
import base64
import importlib.util
import json
import math
import types

import pytest

from conftest import ROOT_ADDON as ADDON
from test_meshy import _install_bpy_stubs, _JsonResponse

from blender_mcp import generation
from blender_mcp.generation import GenerationError, Job

KEY = "wl_live_super-secret-key"
API = "https://api.atlas.worldlabs.ai/api/v2"


def _png(width=1280, height=720):
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big")
            + b"\x08\x02\x00\x00\x00" + b"\x00" * 16)


def _jpeg(width, height):
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03" + b"\x00" * 9
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


# ------------------------------------------------------------------ addon

def _load_addon(monkeypatch, tmp_path, version=(5, 3, 0), spz=True, **pref_attrs):
    monkeypatch.delenv("BLENDERMCP_WORLDLABS_API_KEY", raising=False)
    monkeypatch.delenv("BLENDERMCP_PREMIUM_LICENSE_KEY", raising=False)
    prefs = types.SimpleNamespace(
        use_worldlabs=False,
        worldlabs_api_key="",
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
    bpy.app.version = version
    bpy.app.version_string = ".".join(str(part) for part in version)
    bpy.app.build_options = types.SimpleNamespace(io_spz=spz)
    spec = importlib.util.spec_from_file_location("blender_mcp_addon_worldlabs_test", ADDON)
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    monkeypatch.setattr(addon, "_worldlabs_jobs_dir", lambda: str(jobs))
    return addon, bpy, prefs


def _ready(monkeypatch, tmp_path, **pref_attrs):
    return _load_addon(monkeypatch, tmp_path, **{"use_worldlabs": True, "worldlabs_api_key": KEY, **pref_attrs})


# The posed source camera and centroid from World Labs' worked example (a potter's studio
# seen from its doorway), and where that example put each round's cameras: (x, z, yaw left).
EXAMPLE_SOURCE = {
    "extrinsics": {"position": [0, 0.9668, 0], "quaternion": [-0.05953, 0.00027, 0.00452, 0.99822],
                   "coordinateSystem": "rub"},
    "intrinsics": {"width": 1280, "height": 720, "fx": 762.31, "fy": 762.31, "cx": 640, "cy": 360},
}
EXAMPLE_CENTROID = [-0.0373, 0, -2.9567]
EXAMPLE_ROUNDS = [
    [(-1.15, -1.75, -60), (1.05, -1.75, 60), (-0.9, -2.9, -35)],
    [(0.0, -4.2, 180), (-1.4, -3.8, -130), (0.9, -3.0, 140)],
    [(-1.5, -2.4, -110), (0.4, -3.5, 160), (-0.5, -0.3, -20), (1.2, -2.3, 100)],
]


class FakeAtlas:
    """Atlas's task and operation endpoints. Each task finishes on its first
    poll unless `pending` says otherwise; responses come from `results`."""

    def __init__(self, results=None):
        self.calls = []
        self.operations = {}
        self.results = results or {}
        self.pending = 0
        self.fail_next = []  # status codes for the next requests

    def __call__(self, method, url, headers=None, json=None, **kwargs):
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "json": json})
        if self.fail_next:
            return _JsonResponse({"code": "X", "detail": "busy"}, self.fail_next.pop(0))
        path = url[len(API):]
        if method == "POST" and path.startswith("/tasks:"):
            task = path[len("/tasks:"):]
            key = (headers or {}).get("Idempotency-Key")
            for op_id, op in self.operations.items():
                if op["key"] == key:
                    return _JsonResponse({"id": op_id, "done": False}, 201)
            op_id = f"op_{len(self.operations) + 1}"
            self.operations[op_id] = {"task": task, "key": key, "body": json, "polls": 0}
            return _JsonResponse({"id": op_id, "done": False}, 201)
        if method == "GET" and path.startswith("/operations/"):
            op = self.operations[path.rsplit("/", 1)[1]]
            op["polls"] += 1
            if op["polls"] <= self.pending:
                return _JsonResponse({"id": "x", "done": False})
            result = self.results.get(op["task"]) or default_result(op["task"], op["body"])
            if callable(result):
                result = result(op)
            return _JsonResponse({"id": "x", "done": True, **result})
        if method == "POST" and path.endswith(":createReadUrl"):
            return _JsonResponse({"readUrl": "https://cdn.example/fresh.spz"})
        raise AssertionError(f"unexpected {method} {url}")

    def tasks(self):
        return [op["task"] for op in self.operations.values()]

    def bodies(self, task):
        return [op["body"] for op in self.operations.values() if op["task"] == task]


def _frame(n):
    return {"imageAsset": {"assetId": f"img_{n}", "url": f"https://cdn.example/{n}.png"},
            "depth": {"depthAsset": {"assetId": f"depth_{n}"}, "confidenceAsset": {"assetId": f"conf_{n}"}},
            "camera": {**EXAMPLE_SOURCE, "n": n}}


def default_result(task, body):
    if task == "atlasTextToImage":
        return {"response": {"frames": [{"imageAsset": {"assetId": "img_text"}}]}}
    if task == "images2PosedRGBD":
        frames = [{**_frame(f"pose{i}"), "centroidWorld": EXAMPLE_CENTROID} for i in range(len(body["frames"]))]
        frames[0]["camera"] = EXAMPLE_SOURCE
        return {"response": {"frames": frames}}
    if task == "atlasGenerate":
        return {"response": {"frames": [_frame(f"view{i}") for i in range(len(body["targetCameras"]))]}}
    if task == "posedImages2Splats":
        if body["refine"]:
            return {"response": {"refinedSplats": {"2000000": {"assetId": "spz_1", "url": "https://cdn.example/w.spz"}},
                                 "draftSplat": None}}
        return {"response": {"refinedSplats": {}, "draftSplat": {"assetId": "spz_1", "url": "https://cdn.example/w.spz"}}}
    raise AssertionError(task)


def _atlas(addon, fake=None):
    fake = fake or FakeAtlas()
    addon.requests.request = fake
    return fake


def _poll_until_done(server, job_id, limit=20):
    replies = []
    for _ in range(limit):
        reply = server.poll_worldlabs_job(job_id=job_id, kind="atl")
        replies.append(reply)
        if reply["status"] != "IN_PROGRESS":
            return replies
    raise AssertionError(f"never finished: {replies[-3:]}")


def test_worldlabs_is_off_below_blender_5_3_even_through_premium(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path, version=(5, 2, 2), use_worldlabs=True,
                                      worldlabs_api_key=KEY)
    server = addon.BlenderMCPServer()
    status = server.get_worldlabs_status()
    assert status["enabled"] is False
    assert "Blender 5.3" in status["message"] and "5.2.2" in status["message"]

    monkeypatch.setattr(addon, "premium_active", lambda: True)
    assert server.get_worldlabs_status()["enabled"] is False
    assert "worldlabs" not in addon.premium_enabled_generators()
    assert "Blender 5.3" in addon.premium_create_worldlabs_job(text_prompt="a courtyard")["error"]


def test_worldlabs_needs_the_spz_importer(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path, spz=False)
    assert addon.BlenderMCPServer().get_worldlabs_status()["enabled"] is False


def test_worldlabs_status_reports_sidebar_state(monkeypatch, tmp_path):
    addon, _bpy, prefs = _load_addon(monkeypatch, tmp_path)
    server = addon.BlenderMCPServer()
    assert "World Labs Atlas" in server.get_worldlabs_status()["message"]

    prefs.use_worldlabs = True
    missing_key = server.get_worldlabs_status()
    assert missing_key["enabled"] is False and "atlas.worldlabs.ai" in missing_key["message"]

    prefs.worldlabs_api_key = KEY
    ready = server.get_worldlabs_status()
    assert ready["enabled"] is True and "Atlas" in ready["message"] and "draft" in ready["message"]
    assert KEY not in str(ready)


def test_worldlabs_commands_stay_unregistered_until_enabled(monkeypatch, tmp_path):
    addon, _bpy, prefs = _load_addon(monkeypatch, tmp_path, worldlabs_api_key=KEY)
    server = addon.BlenderMCPServer()
    for command in ("create_worldlabs_job", "poll_worldlabs_job", "import_worldlabs_world"):
        assert "Unknown command type" in server._execute_command_internal({"type": command, "params": {}})["message"]
    assert server._execute_command_internal({"type": "get_worldlabs_status", "params": {}})["status"] == "success"

    prefs.use_worldlabs = True
    _atlas(addon)
    reply = server._execute_command_internal({"type": "create_worldlabs_job",
                                              "params": {"text_prompt": "a courtyard"}})
    assert reply["result"]["kind"] == "atl" and reply["result"]["job_id"].startswith("atl_")


def test_worldlabs_text_world_runs_the_whole_chain(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    fake = _atlas(addon)
    server = addon.BlenderMCPServer()
    job = server.create_worldlabs_job(text_prompt="a cozy library", name="Library")
    assert job == {"job_id": job["job_id"], "kind": "atl", "quality": "standard"}
    first = fake.calls[0]
    assert first["url"] == f"{API}/tasks:atlasTextToImage"
    assert first["headers"]["WLT-Api-Key"] == KEY
    assert first["json"] == {"prompt": "a cozy library", "aspectRatio": "16:9"}

    replies = _poll_until_done(server, job["job_id"])
    assert replies[-1] == {"status": "SUCCEEDED"}
    assert [r["progress"] for r in replies[:-1]] == [
        "Estimating the camera and depth",
        "Generating views around the scene (round 1 of 3)",
        "Generating views around the scene (round 2 of 3)",
        "Generating views around the scene (round 3 of 3)",
        "Building the Gaussian splats (about a minute)",
    ]
    assert fake.tasks() == ["atlasTextToImage", "images2PosedRGBD", "atlasGenerate", "atlasGenerate",
                            "atlasGenerate", "posedImages2Splats"]
    pose = fake.bodies("images2PosedRGBD")[0]
    assert pose == {"frames": [{"imageAsset": {"assetId": "img_text"}}], "targetResolution": [1280, 720]}
    rounds = fake.bodies("atlasGenerate")
    assert [len(r["targetCameras"]) for r in rounds] == [3, 3, 4]
    assert [len(r["contextFrames"]) for r in rounds] == [1, 4, 7]
    assert all(r["returnDepth"] is True for r in rounds)
    # Context frames carry image, depth and camera by asset id, not the confidence map or URLs.
    assert rounds[1]["contextFrames"][1] == {"imageAsset": {"assetId": "img_view0"},
                                             "depth": {"depthAsset": {"assetId": "depth_view0"}},
                                             "camera": {**EXAMPLE_SOURCE, "n": "view0"}}
    splats = fake.bodies("posedImages2Splats")[0]
    assert len(splats["posedFrames"]) == 11 and splats["refine"] is False
    keys = [op["key"] for op in fake.operations.values()]
    assert len(set(keys)) == len(keys) and all(k.startswith(job["job_id"]) for k in keys)
    assert KEY not in json.dumps(list(fake.operations.values()))

    imported = []
    monkeypatch.setattr(addon, "import_world_assets", lambda *a: imported.append(a) or {"succeed": True})
    assert server.import_worldlabs_world("Library", job_id=job["job_id"], kind="atl") == {"succeed": True}
    assert imported == [("Library", "https://cdn.example/w.spz", EXAMPLE_SOURCE, "standard")]


def test_worldlabs_high_quality_refines_the_splats(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    fake = _atlas(addon)
    server = addon.BlenderMCPServer()
    job = server.create_worldlabs_job(text_prompt="a cozy library", quality="high")
    replies = _poll_until_done(server, job["job_id"])
    assert replies[-2]["progress"] == "Refining the Gaussian splats (15 to 30 minutes)"
    assert fake.bodies("posedImages2Splats")[0]["refine"] is True
    assert server.create_worldlabs_job(text_prompt="x", quality="ultra")["error"] == "quality must be 'standard' or 'high'"


def test_worldlabs_image_files_urls_and_folders(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    fake = _atlas(addon)
    server = addon.BlenderMCPServer()

    portrait = tmp_path / "portrait.jpg"
    portrait.write_bytes(_jpeg(900, 1600))
    server.create_worldlabs_job(image=str(portrait))
    pose = fake.calls[-1]["json"]
    assert pose["targetResolution"] == [720, 1280]
    assert base64.b64decode(pose["frames"][0]["imageAsset"]["base64"]) == _jpeg(900, 1600)

    fetched = []
    monkeypatch.setattr(addon, "_fetch_public_image", lambda url: fetched.append(url) or _png(1024, 768))
    server.create_worldlabs_job(image="https://example.com/room.png")
    assert fetched == ["https://example.com/room.png"]
    assert fake.calls[-1]["json"]["targetResolution"] == [960, 720]

    folder = tmp_path / "views"
    folder.mkdir()
    for name in ("b.png", "a.png", "c.webp.txt"):
        (folder / name).write_bytes(_png())
    server.create_worldlabs_job(image=str(folder))
    assert len(fake.calls[-1]["json"]["frames"]) == 2

    # The job file keeps no image data once the images are posed.
    saved = [json.loads(p.read_text()) for p in (tmp_path / "jobs").glob("*.json")]
    assert saved and all("images" not in job for job in saved)


def test_worldlabs_refuses_bad_images_without_calling_the_api(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    fake = _atlas(addon)
    server = addon.BlenderMCPServer()
    secret = tmp_path / "id_rsa.png"
    secret.write_text("-----BEGIN PRIVATE KEY-----")
    assert "Not a PNG" in server.create_worldlabs_job(image=str(secret))["error"]
    assert "not found" in server.create_worldlabs_job(image=str(tmp_path / "missing.png"))["error"]
    folder = tmp_path / "many"
    folder.mkdir()
    for i in range(5):
        (folder / f"{i}.png").write_bytes(_png())
    assert "up to 4" in server.create_worldlabs_job(image=str(folder))["error"]
    big = tmp_path / "big.png"
    big.write_bytes(_png() + b"\x00" * (10 * 1024 * 1024))
    assert "10 MB" in server.create_worldlabs_job(image=str(big))["error"]
    assert "either a text prompt or an image" in server.create_worldlabs_job()["error"]
    assert fake.calls == []


@pytest.mark.parametrize("data, size", [
    (_png(1280, 720), (1280, 720)),
    (_jpeg(4032, 3024), (4032, 3024)),
    (b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x00" * 8 + (1919).to_bytes(3, "little") + (1079).to_bytes(3, "little"),
     (1920, 1080)),
    (b"RIFF\x00\x00\x00\x00WEBPVP8L\x00\x00\x00\x00\x2f" + ((799) | (599 << 14)).to_bytes(4, "little"), (800, 600)),
    (b"not an image", None),
])
def test_image_dimensions_read_the_header(monkeypatch, tmp_path, data, size):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path)
    assert addon._image_dimensions(data) == size


def test_worldlabs_cameras_follow_world_labs_worked_example(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path)
    rounds = addon.worldlabs_rounds(EXAMPLE_SOURCE, EXAMPLE_CENTROID)
    assert [len(r) for r in rounds] == [3, 3, 4]
    for mine, theirs in zip(rounds, EXAMPLE_ROUNDS):
        for camera, (x, z, yaw) in zip(mine, theirs):
            position = camera["extrinsics"]["position"]
            assert math.dist((position[0], position[2]), (x, z)) < 0.03
            assert position[1] == pytest.approx(0.9668)
            fx, fy, fz = addon._atlas_forward(camera["extrinsics"]["quaternion"])
            heading = math.degrees(math.atan2(-fx, -fz))
            assert abs((heading - yaw + 180) % 360 - 180) < 1.0
            # Same tilt as the source, no roll, and the source's intrinsics.
            assert fy == pytest.approx(addon._atlas_forward(EXAMPLE_SOURCE["extrinsics"]["quaternion"])[1], abs=1e-3)
            assert camera["intrinsics"] == EXAMPLE_SOURCE["intrinsics"]
            assert camera["extrinsics"]["coordinateSystem"] == "rub"


def test_worldlabs_cameras_stay_near_in_open_scenes(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path)
    # A lake whose far shore is 72 units away: steps stop at WORLDLABS_MAX_STEP.
    rounds = addon.worldlabs_rounds(EXAMPLE_SOURCE, [9.1, 0, -72.25])
    farthest = max(math.hypot(c["extrinsics"]["position"][0], c["extrinsics"]["position"][2])
                   for r in rounds for c in r)
    assert farthest <= 1.5 * addon.WORLDLABS_MAX_STEP


def test_worldlabs_poll_retries_lost_connections_without_paying_twice(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    fake = _atlas(addon)
    server = addon.BlenderMCPServer()
    job = server.create_worldlabs_job(text_prompt="a library")["job_id"]

    fake.fail_next = [503]  # the poll itself
    assert server.poll_worldlabs_job(job_id=job, kind="atl")["status"] == "IN_PROGRESS"

    def flaky(method, url, **kwargs):
        if method == "POST" and "images2PosedRGBD" in url and not flaky.failed:
            flaky.failed = True
            return _JsonResponse({"code": "UNAVAILABLE"}, 503)
        return fake(method, url, **kwargs)
    flaky.failed = False
    addon.requests.request = flaky
    assert server.poll_worldlabs_job(job_id=job, kind="atl") == {
        "status": "IN_PROGRESS", "progress": "Making an image from the prompt"}
    assert server.poll_worldlabs_job(job_id=job, kind="atl")["progress"] == "Estimating the camera and depth"
    # The retried submission went out under the same key, and Atlas ran one pose.
    pose_posts = [c for c in fake.calls if "images2PosedRGBD" in c["url"]]
    assert fake.tasks().count("images2PosedRGBD") == 1 and len(pose_posts) == 1

    def lost(*_a, **_k):
        raise ConnectionError("network down")
    addon.requests.request = lost
    assert server.poll_worldlabs_job(job_id=job, kind="atl")["status"] == "IN_PROGRESS"


def test_worldlabs_failed_tasks_are_readable_and_throttling_is_retried(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    throttled = {"error": {"code": 8, "message": "no capacity",
                           "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "THROTTLED"}]}}
    fake = _atlas(addon, FakeAtlas({"atlasTextToImage": throttled}))
    server = addon.BlenderMCPServer()
    job = server.create_worldlabs_job(text_prompt="a library")["job_id"]
    for attempt in range(addon.WORLDLABS_THROTTLE_RETRIES):
        reply = server.poll_worldlabs_job(job_id=job, kind="atl")
        assert reply["status"] == "IN_PROGRESS" and "busy" in reply["progress"]
    reply = server.poll_worldlabs_job(job_id=job, kind="atl")
    assert reply == {"status": "FAILED", "error": "World Labs had no capacity for this world. Try again in a few minutes."}
    keys = [op["key"] for op in fake.operations.values()]
    assert len(keys) == 1 + addon.WORLDLABS_THROTTLE_RETRIES and len(set(keys)) == len(keys)

    blocked = {"error": {"code": 3, "message": "blocked", "details": [{"reason": "CONTENT_POLICY"}]}}
    _atlas(addon, FakeAtlas({"atlasTextToImage": blocked}))
    job = server.create_worldlabs_job(text_prompt="something")["job_id"]
    assert "content policy" in server.poll_worldlabs_job(job_id=job, kind="atl")["error"]


@pytest.mark.parametrize("status_code, reply, needle", [
    (401, {"detail": "bad key"}, "Marble keys don't work"),
    (402, {"code": "CREDITS_UNAVAILABLE"}, "Out of World Labs Atlas credits"),
    (403, {"code": "REGION_NOT_DECLARED"}, "sets its region"),
    (451, {"code": "REGION_NOT_SUPPORTED"}, "isn't offered in this account's region"),
    (422, {"detail": "targetResolution invalid"}, "targetResolution invalid"),
])
def test_worldlabs_errors_are_readable_and_never_show_the_key(monkeypatch, tmp_path, status_code, reply, needle):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    addon.requests.request = lambda *a, **k: _JsonResponse(reply, status_code)
    result = addon.BlenderMCPServer().create_worldlabs_job(text_prompt="a courtyard")
    assert needle in result["error"] and KEY not in str(result)


def test_worldlabs_unknown_or_unsafe_job_ids_fail_cleanly(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    server = addon.BlenderMCPServer()
    for job_id in ("atl_" + "0" * 32, "../../etc/passwd", "op_123"):
        reply = server.poll_worldlabs_job(job_id=job_id, kind="atl")
        assert reply["status"] == "FAILED" and "Generate it again" in reply["error"]
    assert "isn't finished" in server.import_worldlabs_world("X", job_id="atl_" + "0" * 32)["error"]
    assert "Premium" in server.poll_worldlabs_job(job_id="pjob_1", kind="prm")["error"]


def test_worldlabs_import_refreshes_an_old_download_link(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _ready(monkeypatch, tmp_path)
    fake = _atlas(addon)
    server = addon.BlenderMCPServer()
    job = server.create_worldlabs_job(text_prompt="a library")["job_id"]
    _poll_until_done(server, job)
    saved = addon.worldlabs_load_job(job)
    saved["finished"] -= 23 * 3600
    addon.worldlabs_save_job(saved)
    imported = []
    monkeypatch.setattr(addon, "import_world_assets", lambda *a: imported.append(a) or {"succeed": True})
    server.import_worldlabs_world("Library", job_id=job)
    assert fake.calls[-1]["url"] == f"{API}/assets/spz_1:createReadUrl"
    assert imported[0][1] == "https://cdn.example/fresh.spz"


# ------------------------------------------------------------------ addon, Premium

def _premium(monkeypatch, addon, jobs=None):
    calls = []

    def premium_request(method, path, payload=None, auth=True):
        calls.append((method, path, payload))
        if method == "POST" and path == "/jobs":
            return {"job_id": "pjob_1"}
        if path.startswith("/jobs/"):
            return (jobs or {}).get(path.rsplit("/", 1)[1], {"code": "NOT_FOUND", "message": "No such job"})
        return {}

    monkeypatch.setattr(addon, "premium_active", lambda: True)
    monkeypatch.setattr(addon, "premium_request", premium_request)
    return calls


def test_worldlabs_runs_through_premium_without_a_key(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path, use_worldlabs=True)
    calls = _premium(monkeypatch, addon)
    server = addon.BlenderMCPServer()
    assert "worldlabs" in addon.premium_enabled_generators()

    reply = server._execute_command_internal({"type": "create_worldlabs_job",
                                              "params": {"text_prompt": "a courtyard", "quality": "high"}})
    assert reply["result"]["job_id"] == "pjob_1" and reply["result"]["kind"] == "prm"
    payload = calls[-1][2]
    assert (payload["model"], payload["quality"], payload["prompt"]) == ("atlas", "high", "a courtyard")
    assert "image_aspect" not in payload


def test_worldlabs_premium_sends_the_image_and_its_shape(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path, use_worldlabs=True)
    calls = _premium(monkeypatch, addon)
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(_jpeg(3024, 4032))
    reply = addon.premium_create_worldlabs_job(image=str(photo))
    assert reply["job_id"] == "pjob_1"
    payload = calls[-1][2]
    assert payload["model"] == "atlas" and payload["quality"] == "standard"
    assert payload["image_aspect"] == 0.75 and payload["image_mime"] == "image/jpeg"
    assert base64.b64decode(payload["image_base64"]) == _jpeg(3024, 4032)

    folder = tmp_path / "views"
    folder.mkdir()
    assert "not a folder" in addon.premium_create_worldlabs_job(image=str(folder))["error"]


@pytest.mark.parametrize("job, expected", [
    ({"status": "running", "provider_status": "IN_PROGRESS"}, {"status": "IN_PROGRESS", "progress": "IN_PROGRESS"}),
    ({"status": "failed", "error": "Content policy"},
     {"status": "FAILED", "error": "Content policy. This attempt wasn't counted."}),
    ({"status": "succeeded", "files": []}, {"status": "SUCCEEDED"}),
])
def test_worldlabs_premium_poll(monkeypatch, tmp_path, job, expected):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path, use_worldlabs=True)
    _premium(monkeypatch, addon, {"pjob_1": job})
    assert addon.premium_poll_worldlabs_job(job_id="pjob_1", kind="prm") == expected
    assert "own World Labs API key" in addon.premium_poll_worldlabs_job(job_id="atl_1", kind="atl")["error"]


def test_worldlabs_premium_import_reads_the_job_files(monkeypatch, tmp_path):
    addon, _bpy, _prefs = _load_addon(monkeypatch, tmp_path, use_worldlabs=True)
    _premium(monkeypatch, addon, {"pjob_1": {"status": "succeeded", "files": [
        {"role": "splats", "format": "spz", "url": "https://cdn.example/w.spz", "file_name": "world.spz",
         "metadata": {"source_camera": EXAMPLE_SOURCE, "quality": "high", "splat_count": "2000000"}},
    ]}})
    imported = []
    monkeypatch.setattr(addon, "import_world_assets", lambda *a: imported.append(a) or {"succeed": True})
    assert addon.premium_import_worldlabs("Courtyard", job_id="pjob_1", kind="prm") == {"succeed": True}
    assert imported == [("Courtyard", "https://cdn.example/w.spz", EXAMPLE_SOURCE, "high")]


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


IMPORTED = {"succeed": True, "name": "Courtyard", "splats": "Courtyard Splats", "quality": "draft",
            "viewpoint": [0.0, 0.0, 1.6], "view_direction": [0.0, 1.0, -0.1],
            "world_bounding_box": [[-3.0, -1.0, 0.0], [3.0, 8.0, 4.0]]}


def _run(send, job, wait=100):
    async def no_sleep(_):
        pass

    ticks = iter(range(0, 10_000, 5))
    return asyncio.run(generation.wait_and_import(send, job, wait, sleep=no_sleep, clock=lambda: next(ticks)))


def test_world_handles_parse_and_resume_with_generate_gaussian_world():
    job = Job.parse("worldlabs:atl:atl_abc", "Courtyard")
    assert job == Job("worldlabs", "atl", "atl_abc", "Courtyard") and job.is_world
    assert 'generate_gaussian_world(job="worldlabs:atl:atl_abc"' in job.resume_hint
    assert "generate_3d" in Job("tripo", "rid", "r1", "X").resume_hint
    # Marble's operations ("op") are gone with Marble.
    with pytest.raises(GenerationError):
        Job.parse("worldlabs:op:abc", "X")


def test_world_flow_polls_then_imports():
    send = FakeAddon({
        "create_worldlabs_job": {"job_id": "atl_1", "kind": "atl"},
        "poll_worldlabs_job": [{"status": "IN_PROGRESS", "progress": "Generating views"}, {"status": "SUCCEEDED"}],
        "import_worldlabs_world": IMPORTED,
    })
    job = generation.submit_world(send, "Courtyard", "a courtyard", None, "high")
    assert send.calls[0] == ("create_worldlabs_job", {"text_prompt": "a courtyard", "image": None,
                                                      "name": "Courtyard", "quality": "high"})
    assert _run(send, job) == (True, IMPORTED)
    assert send.calls[-1] == ("import_worldlabs_world", {"name": "Courtyard", "job_id": "atl_1", "kind": "atl"})


def test_world_flow_returns_the_progress_when_time_runs_out():
    send = FakeAddon({"poll_worldlabs_job": {"status": "IN_PROGRESS", "progress": "Generating views"}})
    assert _run(send, Job("worldlabs", "atl", "atl_1", "C"), wait=12) == (False, "Generating views")


def test_world_flow_relays_a_failed_world():
    send = FakeAddon({"poll_worldlabs_job": {"status": "FAILED", "error": "content policy"}})
    with pytest.raises(GenerationError, match="content policy"):
        _run(send, Job("worldlabs", "atl", "atl_1", "C"))


# ------------------------------------------------------------------ tool

class _Ctx:
    async def report_progress(self, *_):
        pass


class _Blender:
    def __init__(self, status):
        self.status = status

    def send_command(self, command, params=None):
        assert command == "get_worldlabs_status"
        return self.status


def _tool_env(monkeypatch, server, status, protocol=21):
    monkeypatch.setattr(server, "get_blender_connection", lambda: _Blender(status))
    monkeypatch.setattr(server, "_addon_protocol", lambda: protocol)


def test_generate_gaussian_world_relays_why_world_labs_is_off(monkeypatch):
    from blender_mcp import server

    message = "World Labs worlds need Blender 5.3 or newer, which imports Gaussian splats; this is Blender 5.2.2."
    _tool_env(monkeypatch, server, {"enabled": False, "message": message})
    assert asyncio.run(server.generate_gaussian_world(_Ctx(), prompt="a courtyard")) == f"Error: {message}"


def test_generate_gaussian_world_asks_marble_addons_to_update(monkeypatch):
    from blender_mcp import server

    _tool_env(monkeypatch, server, {"enabled": True}, protocol=20)
    reply = asyncio.run(server.generate_gaussian_world(_Ctx(), prompt="a courtyard"))
    assert "World Labs Atlas" in reply and "install-addon" in reply


def test_generate_gaussian_world_imports_and_describes_the_world(monkeypatch):
    from blender_mcp import server

    send = FakeAddon({
        "create_worldlabs_job": {"job_id": "atl_1", "kind": "atl"},
        "poll_worldlabs_job": {"status": "SUCCEEDED"},
        "import_worldlabs_world": IMPORTED,
    })
    _tool_env(monkeypatch, server, {"enabled": True})
    monkeypatch.setattr(server, "_generation_send", send)
    monkeypatch.setattr(server, "_pending_generations", lambda: generation.Pending(None))
    reply = asyncio.run(server.generate_gaussian_world(_Ctx(), prompt="a sunlit courtyard"))
    assert "World Labs Atlas (draft):" in reply and "'Courtyard Splats'" in reply
    assert "ground is at z=0" in reply and "[0.0, 0.0, 1.6]" in reply
    assert "min [-3.0, -1.0, 0.0], max [3.0, 8.0, 4.0]" in reply
    assert send.calls[0][1] == {"text_prompt": "a sunlit courtyard", "image": None, "name": "ASunlitCourtyard",
                                "quality": "standard"}


def test_generate_gaussian_world_and_generate_3d_refuse_each_others_jobs():
    from blender_mcp import server

    assert "generate_3d(job=" in asyncio.run(server.generate_gaussian_world(_Ctx(), job="tripo:rid:r1"))
    assert "generate_gaussian_world(job=" in asyncio.run(server.generate_3d(_Ctx(), job="worldlabs:atl:atl_1"))


def test_generate_gaussian_world_validates_before_reaching_blender():
    from blender_mcp import server

    assert "quality" in asyncio.run(server.generate_gaussian_world(_Ctx(), prompt="x", quality="ultra"))
