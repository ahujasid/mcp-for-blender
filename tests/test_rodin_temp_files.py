"""Importing a Rodin model must not leave the downloaded .glb in the temp folder."""
import tempfile
import types

import pytest

from test_tripo import _load_addon


class _Download:
    def __init__(self, payload=None):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield b"glb bytes"


def _vector():
    return types.SimpleNamespace(x=0.0, y=0.0, z=0.0)


@pytest.mark.parametrize("import_fails", [False, True])
@pytest.mark.parametrize("mode", ["MAIN_SITE", "FAL_AI"])
def test_downloaded_glb_is_removed_after_import(monkeypatch, tmp_path, mode, import_fails):
    addon, _bpy, _prefs = _load_addon(
        monkeypatch, use_hyper3d=True, hyper3d_mode=mode, hyper3d_api_key="key")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def get(url, **_kwargs):
        if url.startswith("https://queue.fal.run/"):
            return _Download({"model_mesh": {"url": "https://files.example/model.glb"}})
        return _Download()

    listing = {"list": [{"name": "model.glb", "url": "https://files.example/model.glb"}]}
    monkeypatch.setattr(addon.requests, "get", get)
    monkeypatch.setattr(addon.requests, "post", lambda *_a, **_k: _Download(listing))

    imported = []

    def clean_imported_glb(filepath, mesh_name):
        with open(filepath, "rb") as f:
            imported.append(f.read())
        if import_fails:
            raise RuntimeError("bad glb")
        return types.SimpleNamespace(
            name=mesh_name, type="EMPTY", location=_vector(), rotation_euler=_vector(), scale=_vector())

    server = addon.BlenderMCPServer()
    monkeypatch.setattr(server, "_clean_imported_glb", clean_imported_glb)
    id_arg = "task_uuid" if mode == "MAIN_SITE" else "request_id"
    result = server.import_generated_asset(**{id_arg: "abc", "name": "Car"})

    assert imported == [b"glb bytes"]
    assert result["succeed"] is not import_fails
    assert list(tmp_path.iterdir()) == []
