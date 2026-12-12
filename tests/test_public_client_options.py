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
@pytest.mark.parametrize("parent_policy, configured_policy, writes_cache", [
    ("1", None, False),
    (None, None, True),
    ("1", "", True),
    (None, "1", False),
])
async def test_filtered_environment_preserves_bytecode_policy(
        tmp_path, monkeypatch, parent_policy, configured_policy, writes_cache):
    peer = Path(__file__).parent / "fixtures" / "stdio_host_options.py"
    (tmp_path / "bytecode_probe.py").write_text("value = 'imported'\n")
    if parent_policy is None:
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    else:
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", parent_policy)
    monkeypatch.setenv("MCP_TEST_LATE", "must-not-inherit")
    env = {"MCP_TEST_SENTINEL": "explicit"}
    if configured_policy is not None:
        env["PYTHONDONTWRITEBYTECODE"] = configured_policy
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(tmp_path)!r}); "
        "import bytecode_probe; sys.dont_write_bytecode = True; "
        f"import runpy; runpy.run_path({str(peer)!r}, run_name='__main__')"
    )
    # No site imports; Python still honors the transport's environment policy.
    client = MCPClient("fixture", sys.executable, ["-S", "-c", code],
                       env=env, cwd=tmp_path, inherit_environment=False,
                       discovery="tools", read_timeout_seconds=3)
    try:
        await client.connect()
        result = await client.call_tool("report", {}, reconnect=False)
        report = json.loads(result.content[0].text)
        assert report["sentinel"] == "explicit" and report["late"] is None
        assert bool(list(tmp_path.rglob("*.pyc"))) is writes_cache
    finally:
        await client.disconnect()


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
