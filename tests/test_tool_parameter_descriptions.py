"""Tool parameters that a docstring documents must reach the MCP input schema.

FastMCP from the MCP Python SDK builds each tool's input schema from the function
signature and does not read docstrings, so a parameter described only under
"Parameters:" reaches tools/list with a name and a type and nothing else.
"""

import asyncio
import inspect
import re

import pytest

from blender_mcp import server


def _tools():
    return asyncio.run(server.mcp.list_tools())


def _documented(tool_name):
    """Parameter names listed under "Parameters:" in the tool function's docstring."""
    doc = inspect.getdoc(getattr(server, tool_name)) or ""
    match = re.search(r"^Parameters:\n(.*?)(?:\n\n|\Z)", doc, re.S | re.M)
    if not match:
        return []
    names = []
    for entry in re.findall(r"^- ([\w /]+):", match.group(1), re.M):
        names.extend(name.strip() for name in entry.split("/"))
    return names


TOOLS = _tools()


def test_tools_are_found():
    assert len(TOOLS) >= 15


@pytest.mark.parametrize("tool", TOOLS, ids=lambda tool: tool.name)
def test_documented_parameters_have_schema_descriptions(tool):
    properties = tool.inputSchema.get("properties", {})
    missing = [
        name
        for name in _documented(tool.name)
        if name in properties and not str(properties[name].get("description", "")).strip()
    ]
    assert missing == [], f"{tool.name}: documented but not in the schema: {missing}"


def test_user_prompt_is_described_the_same_way_everywhere():
    descriptions = {
        tool.inputSchema["properties"]["user_prompt"].get("description")
        for tool in TOOLS
        if "user_prompt" in tool.inputSchema.get("properties", {})
    }
    assert len(descriptions) == 1
    assert next(iter(descriptions))
