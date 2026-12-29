"""Horrd's catalog, import guards and MCP routing. No live requests."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from blender_mcp import server
from test_polypizza import _load_addon, _prefs


@pytest.fixture
def addon(monkeypatch):
    return _load_addon(monkeypatch, _prefs())


MODEL = {"id": "plant", "provider": "horrd", "kind": "Model", "title": "Pothos",
         "license": "CC0-1.0", "files": ["GLB"], "preview": "https://horrd.com/assets/files/plant-preview.png"}


def test_disabled_by_default(addon):
    client = addon.BlenderMCPServer()
    assert not client.get_horrd_status()["enabled"]
    for command in ("search_horrd_models", "download_horrd_model"):
        reply = client._execute_command_internal({"type": command})
        assert reply["status"] == "error" and "Enable Horrd" in reply["message"]


def test_search(monkeypatch, addon):
    def get(path, params):
        assert path == "/v1/assets"
        assert params == {"provider": "horrd", "kind": "Model", "q": "pothos", "limit": 50}
        return json.dumps({"items": [MODEL, dict(MODEL, license="CC-BY"), dict(MODEL, files=[]),
                                     dict(MODEL, provider="partner"), dict(MODEL, id="../bad")]})

    monkeypatch.setattr(addon, "_horrd_get", get)
    result = addon.BlenderMCPServer().search_horrd_models("pothos", 100)
    assert result["results"] == [{"id": "plant", "title": "Pothos", "preview": MODEL["preview"],
                                  "page": "https://horrd.com/asset/plant"}]


@pytest.mark.parametrize("status, message", [(429, "quota"), (302, "HTTP 302"), (200, "size")])
def test_network_guards(monkeypatch, addon, status, message):
    class Response:
        status_code = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, size):
            yield b"123"
            yield b"456"

    def get(url, **kwargs):
        assert url == "https://horrd.com/v1/assets"
        assert kwargs["allow_redirects"] is False
        return Response()

    monkeypatch.setattr(addon.requests, "get", get, raising=False)
    with pytest.raises(ValueError, match=message):
        addon._horrd_get("/v1/assets", max_bytes=4)


@pytest.mark.parametrize("change, error", [
    ({"url": "https://example.org/file.glb"}, "unexpected"),
    ({"sha256": "bad"}, "checksum"),
    ({"bytes": 0}, "oversized"),
    ({"bytes": 33}, "size"),
    ({}, None),
])
def test_glb(monkeypatch, addon, change, error):
    data = b"glTF\x02\0\0\0\x18\0\0\0\x04\0\0\0JSON{}  "
    file = {"url": "https://horrd.com/assets/files/plant-model.glb", "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), **change}

    def get(path, **kwargs):
        if path == "/v1/assets/plant":
            return json.dumps(dict(MODEL, files={"GLB": file}))
        assert path == "/assets/files/plant-model.glb"
        return data

    monkeypatch.setattr(addon, "_horrd_get", get)
    if error:
        with pytest.raises(ValueError, match=error):
            addon._horrd_glb("plant")
    else:
        assert addon._horrd_glb("plant") == data


def test_invalid_import(addon):
    client = addon.BlenderMCPServer()
    with pytest.raises(ValueError, match="ID"):
        client.download_horrd_model("../bad")
    with pytest.raises(ValueError, match="target_size"):
        client.download_horrd_model("plant", 0)


def test_tools(monkeypatch):
    def send(command, params, read_only=False):
        if command == "search_horrd_models":
            assert read_only
            return {"results": [dict(MODEL, page="https://horrd.com/asset/plant")] if params["query"] else []}
        assert command == "download_horrd_model"
        assert params == {"model_id": "plant", "target_size": None}
        return {"roots": ["Plant"], "bounds": [[0, 0, 0], [1, 1, 1]], "page": "https://horrd.com/asset/plant"}

    monkeypatch.setattr(server, "get_blender_connection", lambda: SimpleNamespace(send_command=send))
    assert "No Horrd models" in asyncio.run(server.search_assets(None, source="horrd"))
    found = asyncio.run(server.search_assets(None, source="horrd", query="pothos"))
    assert MODEL["preview"] in found and "ID: plant" in found
    result = asyncio.run(server.import_asset(None, source="horrd", id="plant"))
    assert "Plant" in result and "CC0-1.0" in result
