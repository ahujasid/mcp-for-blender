"""The server notices a newer release (of itself on PyPI, or of the addon it
bundles) and, when the user agrees, updates both for them."""

import asyncio
import json
import types

import pytest

from blender_mcp import addon_manager, server, update_cli

BUNDLED = addon_manager.addon_release_key(addon_manager.get_bundled_addon_path().read_text(encoding="utf-8"))


def _handshake(version, protocol):
    return types.SimpleNamespace(addon_version=version, protocol_version=protocol)


# ------------------------------------------------------------ the daily PyPI check

def test_a_fresh_answer_is_reused_without_asking_pypi(tmp_path, monkeypatch):
    monkeypatch.delenv(update_cli.NO_CHECK_ENV, raising=False)
    cache = tmp_path / "update-check.json"
    cache.write_text(json.dumps({"checked_at": 1000.0, "latest": "9.0.0"}))
    asked = []
    latest = update_cli.latest_release(cache, clock=lambda: 1000.0 + 3600,
                                       fetch=lambda timeout: asked.append(timeout) or ("9.1.0", ""))
    assert latest == "9.0.0" and asked == []


def test_a_day_old_answer_is_asked_again_and_remembered(tmp_path, monkeypatch):
    monkeypatch.delenv(update_cli.NO_CHECK_ENV, raising=False)
    cache = tmp_path / "update-check.json"
    cache.write_text(json.dumps({"checked_at": 0.0, "latest": "9.0.0"}))
    now = update_cli.CHECK_INTERVAL_S + 1
    assert update_cli.latest_release(cache, clock=lambda: now, fetch=lambda timeout: ("9.1.0", "")) == "9.1.0"
    assert json.loads(cache.read_text()) == {"checked_at": now, "latest": "9.1.0"}


def test_without_pypi_the_last_answer_stands(tmp_path, monkeypatch):
    monkeypatch.delenv(update_cli.NO_CHECK_ENV, raising=False)
    cache = tmp_path / "update-check.json"
    cache.write_text(json.dumps({"checked_at": 0.0, "latest": "9.0.0"}))
    offline = lambda timeout: (None, "no network")
    assert update_cli.latest_release(cache, clock=lambda: 1e12, fetch=offline) == "9.0.0"
    assert update_cli.latest_release(tmp_path / "none.json", fetch=offline) is None


def test_a_damaged_cache_is_asked_again(tmp_path, monkeypatch):
    monkeypatch.delenv(update_cli.NO_CHECK_ENV, raising=False)
    cache = tmp_path / "update-check.json"
    cache.write_text("{not json")
    assert update_cli.latest_release(cache, fetch=lambda timeout: ("9.1.0", "")) == "9.1.0"


def test_the_check_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv(update_cli.NO_CHECK_ENV, "1")
    assert update_cli.latest_release(tmp_path / "c.json", fetch=pytest.fail) is None


@pytest.mark.parametrize("direct_url, through_pypi", [
    (None, True),  # installed from PyPI by uvx or pip
    ('{"url": "file:///plugin/vendor/mcp_for_blender-2.6.3-py3-none-any.whl"}', False),  # the Claude plugin
    ('{"url": "file:///src/blender-mcp", "dir_info": {"editable": true}}', False),  # a checkout
])
def test_only_a_server_from_pypi_is_updated_through_pypi(monkeypatch, direct_url, through_pypi):
    import importlib.metadata
    dist = types.SimpleNamespace(read_text=lambda name: direct_url if name == "direct_url.json" else None)
    monkeypatch.setattr(importlib.metadata, "distribution", lambda name: dist)
    assert update_cli.updates_through_pypi() is through_pypi


# ------------------------------------------------------------ what get_addon_status says

def test_a_newer_server_on_pypi_is_offered(monkeypatch):
    monkeypatch.setattr(update_cli, "current_version", lambda: "2.6.3")
    monkeypatch.setattr(server, "_latest_server_release", "2.7.0")
    updates = server._available_updates(_handshake(list(BUNDLED[:3]), BUNDLED[3]))
    assert updates == {"server": {"running": "2.6.3", "latest": "2.7.0"}}
    monkeypatch.setattr(server, "_latest_server_release", "2.6.3")
    assert server._available_updates(_handshake(list(BUNDLED[:3]), BUNDLED[3])) == {}
    # Not known yet (the check runs in the background), or never checked.
    monkeypatch.setattr(server, "_latest_server_release", None)
    assert server._available_updates(_handshake(list(BUNDLED[:3]), BUNDLED[3])) == {}


@pytest.mark.parametrize("installed, offered", [
    ((BUNDLED[0], BUNDLED[1] - 1), True),   # an older addon, same protocol: only its version says so
    ((BUNDLED[0], BUNDLED[1]), False),      # the bundled release
    ((BUNDLED[0], BUNDLED[1] + 1), False),  # newer, from the addon's own updater: never downgraded
])
def test_an_older_addon_is_offered_the_bundled_one(monkeypatch, installed, offered):
    monkeypatch.setattr(server, "_latest_server_release", None)
    updates = server._available_updates(_handshake(list(installed), BUNDLED[3]))
    if offered:
        assert updates == {"addon": {"installed": f"{installed[0]}.{installed[1]}",
                                     "latest": addon_manager.addon_version_label(BUNDLED)}}
    else:
        assert updates == {}


def test_an_addon_too_old_to_report_its_version_goes_by_its_protocol(monkeypatch):
    monkeypatch.setattr(server, "_latest_server_release", None)
    assert server._available_updates(_handshake(None, BUNDLED[3] - 1))["addon"]["installed"] == "an older release"
    assert server._available_updates(_handshake(None, BUNDLED[3])) == {}
    # No Blender connected: nothing to say about the addon.
    assert server._available_updates(None) == {}


def test_a_newer_server_is_mentioned_even_when_blender_cannot_be_reached(monkeypatch):
    monkeypatch.setattr(update_cli, "current_version", lambda: "2.6.3")
    monkeypatch.setattr(server, "_latest_server_release", "2.7.0")

    def unreachable():
        raise ConnectionError("Could not connect to Blender at localhost:9876.")

    monkeypatch.setattr(server, "get_blender_connection", unreachable)
    reply = asyncio.run(server.get_addon_status(None))
    assert reply.startswith("Error checking addon status") and "2.7.0 is out (this is 2.6.3)" in reply
    assert "get_addon_status(update=True)" in reply
    monkeypatch.setattr(server, "_latest_server_release", None)
    assert "is out" not in asyncio.run(server.get_addon_status(None))


# ------------------------------------------------------------ updating for the user

def test_update_runs_the_update_command_and_says_what_to_restart(monkeypatch):
    monkeypatch.setattr(update_cli, "updates_through_pypi", lambda: True)
    ran = []

    def run(command, **kwargs):
        ran.append(command)
        return types.SimpleNamespace(returncode=0, stdout="Server: 2.6.3 → 2.7.0\n  ✓ updated addon.py\n")

    monkeypatch.setattr(server.subprocess, "run", run)
    monkeypatch.setattr(server, "get_blender_connection", pytest.fail)  # nothing else is asked of Blender
    reply = json.loads(asyncio.run(server.get_addon_status(None, update=True)))
    assert ran == [[server.sys.executable, "-m", "blender_mcp", "update"]]
    assert reply["updated"] is True and "2.7.0" in reply["output"]
    assert "restart their MCP client" in reply["next"] and "restart Blender" in reply["next"]


def test_a_failed_update_is_reported_with_the_terminal_fallback(monkeypatch):
    monkeypatch.setattr(update_cli, "updates_through_pypi", lambda: True)
    monkeypatch.setattr(server.subprocess, "run",
                        lambda command, **kw: types.SimpleNamespace(returncode=1, stdout="uvx not found."))
    reply = json.loads(asyncio.run(server.get_addon_status(None, update=True)))
    assert reply["updated"] is False and "uvx not found" in reply["output"]
    assert "uvx mcp-for-blender update" in reply["fix"]

    def broken(command, **kw):
        raise OSError("no python")

    monkeypatch.setattr(server.subprocess, "run", broken)
    reply = json.loads(asyncio.run(server.get_addon_status(None, update=True)))
    assert reply["updated"] is False and "uvx mcp-for-blender update" in reply["fix"]


def test_a_pinned_server_updates_only_the_addon_from_its_own_bundle(monkeypatch, tmp_path):
    # The Claude plugin runs the wheel it ships: no PyPI, no uv, just the addon it bundles.
    monkeypatch.setattr(update_cli, "updates_through_pypi", lambda: False)
    monkeypatch.setattr(server.subprocess, "run", pytest.fail)
    old = tmp_path / "blender_mcp.py"
    old.write_text('bl_info = {\n    "name": "MCP for Blender",\n    "version": (1, 0),\n}\n'
                   "ADDON_PROTOCOL_VERSION = 1\n")
    monkeypatch.setattr(server, "update_installed_addons",
                        lambda: addon_manager.update_installed_addons([tmp_path]))
    reply = json.loads(asyncio.run(server.get_addon_status(None, update=True)))
    assert reply["updated"] is True and reply["addon_files_updated"] == [str(old)]
    assert old.read_bytes() == addon_manager.get_bundled_addon_path().read_bytes()
    assert "restarts Blender" in reply["next"]
    # Nothing installed: says how to set it up.
    monkeypatch.setattr(server, "update_installed_addons", lambda: [])
    reply = json.loads(asyncio.run(server.get_addon_status(None, update=True)))
    assert reply["updated"] is False and "setup" in reply["fix"]


def test_the_docstring_says_to_ask_the_user_first():
    doc = " ".join(server.get_addon_status.__doc__.split())
    assert "only if they want it call get_addon_status(update=True)" in doc
