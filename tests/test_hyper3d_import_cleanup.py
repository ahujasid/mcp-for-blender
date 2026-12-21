"""Rodin imports remove the downloaded GLB from the temp folder."""
import os
import types

import pytest

from test_meshy import _load_addon


class _Download:
    def __init__(self, payload=None):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield b"glTF"


def _server(monkeypatch, imported):
    addon, _bpy, _prefs = _load_addon(
        monkeypatch, use_hyper3d=True, hyper3d_api_key="rodin-key", hyper3d_mode="MAIN_SITE"
    )
    addon.requests.post = lambda *_a, **_k: _Download({"list": [{"name": "model.glb", "url": "https://x/m.glb"}]})
    addon.requests.get = lambda url, **_k: _Download(
        {"model_mesh": {"url": "https://x/m.glb"}} if "queue.fal.run" in url else None
    )
    server = addon.BlenderMCPServer()
    monkeypatch.setattr(server, "_get_hyper3d_api_key", lambda: "rodin-key")
    monkeypatch.setattr(server, "_clean_imported_glb", imported)
    return server


def _import(server, path):
    if path == "main_site":
        return server.import_generated_asset_main_site("task123", "chair")
    return server.import_generated_asset_fal_ai("req123", "chair")


@pytest.mark.parametrize("path", ["main_site", "fal_ai"])
def test_temp_glb_removed_after_successful_import(monkeypatch, path):
    seen = []

    def imported(filepath, mesh_name):
        seen.append(filepath)
        assert os.path.exists(filepath)
        return types.SimpleNamespace(
            name=mesh_name,
            type="EMPTY",
            location=types.SimpleNamespace(x=0, y=0, z=0),
            rotation_euler=types.SimpleNamespace(x=0, y=0, z=0),
            scale=types.SimpleNamespace(x=1, y=1, z=1),
        )

    result = _import(_server(monkeypatch, imported), path)

    assert result["succeed"] is True
    assert seen and not os.path.exists(seen[0])


@pytest.mark.parametrize("path", ["main_site", "fal_ai"])
def test_temp_glb_removed_after_failed_import(monkeypatch, path):
    seen = []

    def imported(filepath, mesh_name):
        seen.append(filepath)
        raise RuntimeError("bad glb")

    result = _import(_server(monkeypatch, imported), path)

    assert result == {"succeed": False, "error": "bad glb"}
    assert seen and not os.path.exists(seen[0])
