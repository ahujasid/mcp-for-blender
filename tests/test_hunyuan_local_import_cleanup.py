"""The local Hunyuan3D import removes its downloaded GLB even when the import fails."""
import os
import types

import pytest

from test_meshy import _load_addon


class _Reply:
    status_code = 200
    content = b"glTF"


@pytest.mark.parametrize("import_fails", [False, True])
def test_temp_glb_removed_after_import(monkeypatch, import_fails):
    addon, bpy, _prefs = _load_addon(monkeypatch, use_hunyuan3d=True)
    addon.requests.post = lambda *_a, **_k: _Reply()
    handlers = []
    bpy.app.timers.register = handlers.append
    seen = []

    def gltf(filepath):
        seen.append(filepath)
        assert os.path.exists(filepath)
        if import_fails:
            raise RuntimeError("bad glb")

    bpy.ops.import_scene.gltf = gltf
    server = addon.BlenderMCPServer()
    monkeypatch.setattr(server, "_get_hunyuan3d_api_url", lambda: "http://localhost:8081")

    assert server.create_hunyuan_job_local_site(text_prompt="a chair")["status"] == "DONE"
    assert len(handlers) == 1
    if import_fails:
        with pytest.raises(RuntimeError):
            handlers[0]()
    else:
        handlers[0]()

    assert seen and not os.path.exists(seen[0])
