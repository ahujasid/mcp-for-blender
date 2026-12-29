"""The Mint asset source: free CC0 models, no API key.

Every request here is mocked; the suite never touches the network.
"""
import asyncio
import types

import pytest

from blender_mcp import openai_apps
from blender_mcp import server as mcp_server
from mcp.types import CallToolResult
from test_polypizza import FakeObject, FakeResponse, _load_addon

# A trimmed result in the shape the live search returns. Newer pictures have a version in their address.
TRUCK = {
    "name": "Blue Pickup Truck",
    "category": "Cars and trucks",
    "style": "realistic",
    "triangles": 19286,
    "dimensionsMeters": [0.7, 0.6, 1.9],
    "glbUrl": "https://cdn.mint.gg/owned-artifacts/abc",
    "pageUrl": "https://mint.gg/free-3d-models/blue-pickup-truck",
    "previewImageUrl": "https://mint.gg/free-3d-models/blue-pickup-truck.webp?v=2026-12-23",
}
# One of the CC0 models by others that the library carries, too.
SOFA = {
    "name": "Victorian Sofa",
    "style": "realistic",
    "triangles": 9000,
    "glbUrl": "https://mint.gg/examples/library-imports/victorian-sofa.glb",
    "pageUrl": "https://mint.gg/free-3d-models/victorian-sofa",
    "previewImageUrl": "https://mint.gg/free-3d-models/victorian-sofa.webp",
}
GLB = b"glTF\x02\x00\x00\x00rest-of-the-file"


def _answer(status_code=200, payload=None, content=b"", closest=None):
    """A response, for a file with the redirect that led to it."""
    response = FakeResponse(status_code, payload, content)
    response.history = [FakeResponse(307, headers={"X-Mint-Model": closest} if closest else {})] if content else []
    return response


def _addon(monkeypatch, enabled=True):
    addon = _load_addon(monkeypatch, types.SimpleNamespace(use_mint=enabled))
    return addon, addon.BlenderMCPServer()


def _answers(monkeypatch, addon, *responses):
    """Install a requests.get that hands back `responses` in order."""
    calls, queue = [], list(responses)

    def fake_get(url, headers=None, params=None, timeout=None):
        assert timeout and headers["User-Agent"].startswith("mcp-for-blender/")
        calls.append({"url": url, "params": params})
        return queue.pop(0)

    monkeypatch.setattr(addon.requests, "get", fake_get, raising=False)
    return calls


# --- switched on by its checkbox -----------------------------------------------

@pytest.mark.parametrize("enabled", [True, False])
def test_commands_exist_only_while_the_box_is_ticked(monkeypatch, enabled):
    _module, server = _addon(monkeypatch, enabled)
    assert server.get_mint_status() == {"enabled": enabled}
    reply = server.execute_command({"type": "search_mint_models", "params": {"query": ""}})
    assert ("Unknown command" in str(reply)) is not enabled


# --- search and preview ------------------------------------------------------------

def test_search_lists_mints_own_models_only(monkeypatch):
    addon, server = _addon(monkeypatch)
    calls = _answers(monkeypatch, addon, _answer(payload={"match": "named", "models": [SOFA, TRUCK, TRUCK]}))

    result = server.search_mint_models("  pickup \n truck ", style="low-poly", limit=1)

    # Asks for all it can get, because the models by others are taken out afterwards.
    assert calls == [{"url": "https://mint.gg/free-3d-models/search.json",
                      "params": {"q": "pickup truck", "limit": 24, "style": "low-poly"}}]
    assert result == {"exact": True, "results": [{
        "id": "blue-pickup-truck",
        "name": "Blue Pickup Truck",
        "style": "realistic",
        "triangles": 19286,
        "thumbnail": "https://mint.gg/free-3d-models/blue-pickup-truck.webp?v=2026-12-23",
    }]}


def test_preview_uses_the_address_the_search_gave(monkeypatch):
    addon, server = _addon(monkeypatch)
    calls = _answers(monkeypatch, addon, _answer(payload={"models": [TRUCK]}), _answer(content=b"picture"))
    server.search_mint_models("truck")
    assert server.get_mint_model_preview("blue-pickup-truck") == {"image_data": "cGljdHVyZQ==", "format": "webp"}
    assert calls[1]["url"] == TRUCK["previewImageUrl"]
    assert "wasn't in the last search" in server.get_mint_model_preview("../x")["error"]
    assert len(calls) == 2


def test_search_cuts_a_query_the_api_would_refuse(monkeypatch):
    addon, server = _addon(monkeypatch)
    calls = _answers(monkeypatch, addon, _answer(payload={"models": []}))
    server.search_mint_models("truck " * 40)
    assert 0 < len(calls[0]["params"]["q"]) <= 80


def test_search_refuses_what_cannot_work_without_a_request(monkeypatch):
    addon, server = _addon(monkeypatch)
    calls = _answers(monkeypatch, addon)
    assert "keyword" in server.search_mint_models("  ")["error"]
    assert "realistic, stylized, low-poly" in server.search_mint_models("car", style="Vehicles")["error"]
    assert calls == []


@pytest.mark.parametrize("response, expected", [
    (_answer(429, {}), "per minute"),
    (_answer(503, {}), "503"),
    (_answer(200, {"error": "changed"}), "Unexpected response"),
])
def test_search_errors_are_messages(monkeypatch, response, expected):
    addon, server = _addon(monkeypatch)
    _answers(monkeypatch, addon, response)
    assert expected in server.search_mint_models("car")["error"]


# --- import ----------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["../../etc/passwd", "a/b", "Pickup Truck", "", None, "x?y=1", "-a", "a--b"])
def test_only_ids_reach_a_url_or_a_file_name(monkeypatch, bad):
    addon, server = _addon(monkeypatch)
    calls = _answers(monkeypatch, addon)
    assert "Invalid Mint model id" in server.download_mint_model(bad, 1.0)["error"]
    assert calls == []


@pytest.mark.parametrize("size", [0, -1, float("nan"), float("inf")])
def test_an_impossible_size_is_refused(monkeypatch, size):
    addon, server = _addon(monkeypatch)
    calls = _answers(monkeypatch, addon)
    assert "target_size" in server.download_mint_model("blue-pickup-truck", size)["error"]
    assert calls == []


@pytest.mark.parametrize("response, expected", [
    (_answer(404), "No Mint model has the ID"),
    (_answer(500), "500"),
    (_answer(200, content=b"<!DOCTYPE html>"), "not a valid GLB"),
    # A guessed id gets the closest model's file, which must not pass for the one asked for.
    (_answer(200, content=GLB, closest="blue-pickup-truck"), "The closest is 'blue-pickup-truck'"),
])
def test_download_errors_are_messages(monkeypatch, response, expected):
    addon, server = _addon(monkeypatch)
    _answers(monkeypatch, addon, response)
    assert expected in server.download_mint_model("pickup-truck", 5.5)["error"]


def _object(name, location=(0, 0, 0), scale=(1, 1, 1), parent=None, collection="Collection"):
    obj = FakeObject(name)
    obj.location, obj.scale, obj.parent = list(location), list(scale), parent
    obj.data = types.SimpleNamespace(name=name)
    obj.users_collection = [types.SimpleNamespace(name=collection)]
    return obj


def _import(monkeypatch, addon, server, objects, bounds, size):
    """Import a model whose file holds `objects`, with their bounds before and after scaling."""
    scene, seen, queue = [_object("already-there")], {"measured": []}, list(bounds)
    _answers(monkeypatch, addon, _answer(content=GLB))

    def gltf(filepath):
        seen["folder"] = addon.os.path.dirname(filepath)
        with open(filepath, "rb") as f:
            assert f.read() == GLB
        scene.extend(objects)

    def world_bounds(objs):
        seen["measured"].append(list(objs))
        return queue.pop(0)

    addon.bpy.data = types.SimpleNamespace(objects=scene)
    addon.bpy.ops.import_scene.gltf = gltf
    monkeypatch.setattr(addon, "_world_bounds", world_bounds)
    result = server.download_mint_model("blue-pickup-truck", size)
    assert not addon.os.path.exists(seen["folder"])
    return result, seen["measured"]


def test_a_model_of_one_object_is_sized_named_and_tagged(monkeypatch):
    addon, server = _addon(monkeypatch)
    mesh = _object("Mesh")
    result, _ = _import(monkeypatch, addon, server, [mesh],
                        [((-1, 0, -0.5), (1, 0.5, 0.5)), ((-2.75, 0, -1.375), (2.75, 1.375, 1.375))], 5.5)
    assert mesh.scale == [2.75] * 3
    assert (mesh.name, mesh.data.name) == ("blue-pickup-truck", "blue-pickup-truck")
    assert mesh.custom_properties == {"mint_id": "blue-pickup-truck", "mint_licence": "CC0 1.0",
                                      "mint_url": "https://mint.gg/free-3d-models/blue-pickup-truck"}
    assert result == {
        "success": True, "imported_objects": ["blue-pickup-truck"], "licence": "CC0 1.0",
        "url": "https://mint.gg/free-3d-models/blue-pickup-truck", "dimensions": [5.5, 1.375, 2.75],
        "world_bounding_box": [[-2.75, 0, -1.375], [2.75, 1.375, 1.375]],
    }


def test_several_roots_keep_their_shape_and_bone_shapes_dont_count(monkeypatch):
    addon, server = _addon(monkeypatch)
    body, wheel = _object("body"), _object("wheel", location=(1, 0, -0.5), scale=(2, 2, 2))
    hub = _object("hub", location=(9, 9, 9), parent=wheel)
    bone_shape = _object("Icosphere", collection="glTF_not_exported")
    result, measured = _import(monkeypatch, addon, server, [body, wheel, hub, bone_shape],
                               [((-1, 0, 0), (1, 1, 1)), ((-2, 0, 0), (2, 2, 2))], 4)
    # Neither what was in the scene nor the bone shape is measured or touched.
    assert measured == [[body, wheel, hub]] * 2
    # The roots move apart with their size; a child follows its parent.
    assert (body.scale, wheel.scale, wheel.location) == ([2] * 3, [4] * 3, [2, 0, -1])
    assert (hub.scale, hub.location) == ([1, 1, 1], [9, 9, 9])
    assert body.custom_properties and wheel.custom_properties
    assert not hub.custom_properties and not bone_shape.custom_properties
    assert result["imported_objects"] == ["body", "wheel", "hub"]


def test_a_file_without_a_mesh_is_an_error(monkeypatch):
    addon, server = _addon(monkeypatch)
    result, _ = _import(monkeypatch, addon, server, [_object("empty")], [None], 1)
    assert "no mesh" in result["error"]


# --- the tools the AI calls --------------------------------------------------------

def _tools(monkeypatch, replies):
    sent = []

    def send_command(command, params=None, **_kwargs):
        sent.append((command, params))
        return replies[command]

    monkeypatch.setattr(mcp_server, "get_blender_connection",
                        lambda: types.SimpleNamespace(send_command=send_command))
    return sent


FOUND = {"id": "blue-pickup-truck", "name": "Blue Pickup Truck", "style": "realistic", "triangles": 19286,
         "thumbnail": None}


def test_search_assets_lists_ids_and_attaches_previews(monkeypatch):
    sent = _tools(monkeypatch, {
        "search_mint_models": {"exact": True, "results": [FOUND]},
        "get_mint_model_preview": {"image_data": "cGljdHVyZQ==", "format": "webp"},
    })
    reply = asyncio.run(mcp_server.search_assets(None, source="mint", query="pickup truck", category="Low Poly",
                                                 previews=3))
    assert sent == [("search_mint_models", {"query": "pickup truck", "style": "low-poly", "limit": 20}),
                    ("get_mint_model_preview", {"model_id": "blue-pickup-truck"})]
    assert isinstance(reply, CallToolResult)
    text, image = reply.content
    assert "Blue Pickup Truck (ID: blue-pickup-truck)" in text.text and "19286" in text.text and "CC0" in text.text
    assert "closest" not in text.text and "http" not in text.text
    assert image.mimeType == "image/webp"


def test_search_assets_says_when_nothing_has_that_name(monkeypatch):
    sent = _tools(monkeypatch, {"search_mint_models": {"exact": False, "results": [FOUND]}})
    assert "these are the closest" in asyncio.run(
        mcp_server.search_assets(None, source="mint", query="battle tank", category="Stylised"))
    assert sent[0][1]["style"] == "stylized"
    _tools(monkeypatch, {"search_mint_models": {"exact": False, "results": []}})
    assert "one plain noun" in asyncio.run(mcp_server.search_assets(None, source="mint", query="qwxz"))
    assert "needs a query" in asyncio.run(mcp_server.search_assets(None, source="mint"))


def test_import_asset_needs_a_size_and_reports_what_arrived(monkeypatch):
    sent = _tools(monkeypatch, {"download_mint_model": {
        "success": True, "imported_objects": ["blue-pickup-truck"], "licence": "CC0 1.0",
        "dimensions": [5.0, 1.25, 2.5], "world_bounding_box": [[-2.5, 0, -1.25], [2.5, 1.25, 1.25]],
        "url": "https://mint.gg/free-3d-models/blue-pickup-truck",
    }})
    assert "target_size" in asyncio.run(mcp_server.import_asset(None, source="mint", id="blue-pickup-truck"))
    assert sent == []
    reply = asyncio.run(mcp_server.import_asset(None, source="mint", id="blue-pickup-truck", target_size=5.0))
    assert sent == [("download_mint_model", {"model_id": "blue-pickup-truck", "target_size": 5.0})]
    assert "5.000 x 1.250 x 2.500" in reply and "min=[-2.5, 0, -1.25]" in reply and "CC0 1.0" in reply
    assert "download_mint_model" in openai_apps.SCENE_CHANGING_COMMANDS


def test_import_errors_reach_the_ai(monkeypatch):
    _tools(monkeypatch, {"download_mint_model": {"error": "No Mint model has the ID 'x'"}})
    reply = asyncio.run(mcp_server.import_asset(None, source="mint", id="x", target_size=1))
    assert reply.startswith("Error: No Mint model has the ID 'x'")
