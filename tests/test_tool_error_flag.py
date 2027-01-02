"""A tool that returns its failure as text is flagged isError for the client."""
import asyncio

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from blender_mcp import server


def _call(name, arguments):
    handler = server.mcp._mcp_server.request_handlers[CallToolRequest]
    params = CallToolRequestParams(name=name, arguments=arguments)
    return asyncio.run(handler(CallToolRequest(method="tools/call", params=params))).root


def _blender(monkeypatch, reply):
    class Connection:
        def send_command(self, *_args, **_kwargs):
            return reply

    monkeypatch.setattr(server, "get_blender_connection", Connection)


@pytest.mark.parametrize("name, arguments", [
    ("get_addon_status", {}),
    ("disable_telemetry", {}),
    ("get_scene_info", {}),
    ("execute_blender_code", {"code": "print(1)"}),
    ("generate_3d", {"prompt": "chair"}),
    ("search_assets", {"source": "polyhaven", "query": "chair"}),
    ("import_asset", {"source": "polyhaven", "id": "chair", "asset_type": "models"}),
])
def test_blender_closed_is_an_error(monkeypatch, name, arguments):
    def closed():
        raise Exception("Could not connect to Blender")

    monkeypatch.setattr(server, "get_blender_connection", closed)
    result = _call(name, arguments)
    assert result.isError
    text = result.content[0].text
    assert text.startswith("Error") and "Could not connect to Blender" in text
    # search_assets is the one without an output schema.
    assert result.structuredContent == (None if name == "search_assets" else {"result": text})


def test_bad_argument_is_an_error():
    assert _call("record_trajectory_feedback", {"feedback": "wow"}).isError


def test_consent_that_stays_on_is_an_error(monkeypatch):
    _blender(monkeypatch, {"error": "no preferences"})
    result = _call("disable_telemetry", {})
    assert result.isError
    assert result.content[0].text == "Could not turn off data collection: no preferences"


def test_printed_error_is_not_a_failure(monkeypatch):
    _blender(monkeypatch, {"result": "Error: printed by the script"})
    result = _call("execute_blender_code", {"code": "print('Error: printed by the script')"})
    assert not result.isError
    assert result.structuredContent == {"result": "Code executed successfully: Error: printed by the script"}
