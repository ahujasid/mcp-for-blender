"""Every tool argument that defaults to null must accept null.

A parameter written `name: str = None` advertises {"type": "string",
"default": null}, and a client that sends that default explicitly (some
agent frameworks fill every optional field with null) gets a validation
error instead of the default.
"""
import asyncio

from blender_mcp import server


def _accepts_null(prop):
    if prop.get("type") == "null":
        return True
    return any(_accepts_null(option) for option in prop.get("anyOf", []))


def test_null_defaults_accept_null():
    tools = asyncio.run(server.mcp.list_tools())
    bad = [
        f"{tool.name}.{name}"
        for tool in tools
        for name, prop in tool.inputSchema.get("properties", {}).items()
        if "default" in prop and prop["default"] is None and not _accepts_null(prop)
    ]
    assert not bad, f"default null but schema rejects null: {bad}"


def test_all_tools_expose_mcp_annotations():
    """Every registered tool exposes explicit MCP ToolAnnotations hints."""
    read_only_tools = {
        "get_addon_status",
        "get_scene_info",
        "look",
        "search_assets",
        "search_mentions",
        "open_viewport",
        "viewport_latest",
        "viewport_capture",
        "viewport_pick",
    }
    tools = asyncio.run(server.mcp.list_tools())
    assert tools, "Expected registered MCP tools"
    for tool in tools:
        ann = tool.annotations
        assert ann is not None, f"Tool {tool.name} is missing ToolAnnotations"
        assert ann.readOnlyHint is not None, f"Tool {tool.name} missing readOnlyHint"
        assert ann.destructiveHint is not None, f"Tool {tool.name} missing destructiveHint"
        assert ann.idempotentHint is not None, f"Tool {tool.name} missing idempotentHint"
        assert ann.openWorldHint is not None, f"Tool {tool.name} missing openWorldHint"
        if tool.name in read_only_tools:
            assert ann.readOnlyHint is True, f"{tool.name} should set readOnlyHint=True"
            assert ann.destructiveHint is False, f"{tool.name} should set destructiveHint=False"
        else:
            assert ann.readOnlyHint is False, f"{tool.name} should set readOnlyHint=False"
        if tool.name == "execute_blender_code":
            assert ann.destructiveHint is True
