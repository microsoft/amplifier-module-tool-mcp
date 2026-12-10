"""Public adapter options through real SDK transport rather than private setters."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.streamable_http_client import MCPStreamableHTTPClient
from amplifier_module_tool_mcp.connection import ConnectionClosed, CatalogChanged


@pytest.mark.parametrize("client", [lambda **kw: MCPClient("s", "inert", [], **kw),
                                     lambda **kw: MCPStreamableHTTPClient("s", "https://invalid.test", **kw)])
@pytest.mark.parametrize("options", [{"discovery": "other"}, {"discovery": []},
    *[{"read_timeout_seconds": v} for v in (0, -1, True, "1", float("inf"), float("nan"))]])
def test_invalid_options(client, options):
    with pytest.raises(ValueError):
        client(**options)


def test_cwd_and_environment_validation():
    with pytest.raises(ValueError, match="absolute"):
        MCPClient("s", "inert", [], cwd="relative")
    with pytest.raises(ValueError, match="boolean"):
        MCPClient("s", "inert", [], inherit_environment=0)


@pytest.mark.asyncio
async def test_cwd_minimal_environment_paginated_tools(tmp_path, monkeypatch):
    peer = Path(__file__).parent / "fixtures" / "stdio_host_options.py"
    monkeypatch.setenv("MCP_TEST_LATE", "must-not-inherit")
    monkeypatch.setenv("TERM", "fixture-term")
    original = os.getcwd()
    c = MCPClient("fixture", sys.executable, ["-I", str(peer)],
                  env={"MCP_TEST_SENTINEL": "explicit"}, cwd=tmp_path,
                  inherit_environment=False, discovery="tools", read_timeout_seconds=3)
    try:
        await c.connect()
        result = await c.call_tool("report", {}, reconnect=False)
        report = json.loads(result.content[0].text)
        assert report["cwd"] == str(tmp_path)
        assert report["sentinel"] == "explicit" and report["late"] is None
        assert report["calls"].count("tools/list") == 2
        assert "resources/list" not in report["calls"] and "prompts/list" not in report["calls"]
        assert [t["name"] for t in c.get_tools()] == ["report", "second"]
        assert os.getcwd() == original
    finally:
        await c.disconnect()
    with pytest.raises(ConnectionClosed):
        await c.call_tool("report", {}, reconnect=False)


@pytest.mark.asyncio
async def test_notification_unchanged_catalog_continues_changed_schema_refused(monkeypatch):
    peer = Path(__file__).parent / "fixtures" / "shared_peer.py"
    c = MCPClient("fixture", sys.executable, ["-I", str(peer)])
    try:
        await c.connect()
        await c._connection._catalog_changed()
        assert (await c.call_tool("echo", {})).content
        assert c._catalog_epoch == c._connection.catalog_epoch
        original = c.session.list_tools
        async def changed(**kwargs):
            page = await original(**kwargs)
            page.tools[0].description = "changed"
            return page
        monkeypatch.setattr(c.session, "list_tools", changed)
        await c._connection._catalog_changed()
        with pytest.raises(CatalogChanged, match="remount"):
            await c.call_tool("echo", {})
        assert c.is_connected
    finally:
        await c.disconnect()
