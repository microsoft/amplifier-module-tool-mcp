"""Host selection, directory-only preflight, and legacy compatibility."""

import asyncio
import importlib.util
import inspect
import json
import sys
from pathlib import Path

import pytest
from mcp import ClientSession

from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.config import MCPServerConfig
from amplifier_module_tool_mcp.event_runtime import EventRuntime
from amplifier_module_tool_mcp.manager import MCPManager

ROOT = Path(__file__).resolve().parents[1]
MODERN = "extensions" in inspect.signature(ClientSession).parameters
SUB = {"server": "docs", "name": "ci.job.changed", "arguments": {"workspace": "demo"}}


@pytest.mark.parametrize("entries", [
    None, {}, [None], [{"server": "docs"}], [SUB, SUB],
    [{**SUB, "checkpoint_scope": ""}], [{**SUB, "callback_url": "https://example.invalid"}],
])
def test_invalid_host_selection_is_not_a_subscription(entries):
    with pytest.raises(ValueError):
        EventRuntime({"event_subscriptions": entries})


@pytest.mark.parametrize("config", [{"event_subscriptions": [SUB]}, {"event_wait_servers": ["docs"]}])
def test_endpoint_cannot_come_from_an_alias_fallback(config):
    manager = MCPManager(config, None)
    for source in ("user", "environment", "project"):
        assert not manager._event_options("docs", MCPServerConfig({}, source), False)
    assert not manager._event_options("docs", MCPServerConfig({}, "inline"), True)
    assert not manager._event_options("other", MCPServerConfig({}, "inline"), False)
    assert manager._event_options("docs", MCPServerConfig({}, "inline"), False) == {"events_enabled": True}


@pytest.mark.parametrize("names", [None, "docs", [None], ["docs", "docs"], [{}], ["a\nb"], list(range(33))])
def test_invalid_wait_server_admission(names):
    with pytest.raises(ValueError):
        EventRuntime({"event_wait_servers": names})


@pytest.mark.parametrize("definition", [
    {"url": "https://example.invalid/mcp", "account": "other"},
    {"command": "unused", "disabled": True},
])
def test_wait_never_drops_unrecognized_host_authority_fields(definition):
    manager = MCPManager({"event_wait_servers": ["docs"]}, None)
    with pytest.raises(ValueError, match="cannot interpret"):
        manager._event_options("docs", MCPServerConfig(definition, "inline"), False)


@pytest.mark.asyncio
@pytest.mark.skipif(not MODERN, reason="Events discovery requires a modern SDK")
async def test_browse_prints_two_advertisements_no_subscription(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    (home / ".amplifier").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.chdir(project)
    control, audit = tmp_path / "control", tmp_path / "wire"
    control.write_text('{"extension":true}')
    server = {
        "command": sys.executable,
        "args": [str(ROOT / "tests/fixtures/event_peer.py"), "--control", str(control), "--audit", str(audit)],
    }
    (home / ".amplifier/mcp.json").write_text(json.dumps({"mcpServers": {"docs": server}}))
    spec = importlib.util.spec_from_file_location("browse_events", ROOT / "examples/browse_events.py")
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    directory = await asyncio.wait_for(example.browse("docs"), 10)
    assert [row["name"] for row in directory] == ["unused.push.only", "ci.job.changed"]
    selected = directory[1]
    assert "poll" in selected["delivery"]
    assert selected["inputSchema"]["required"] == ["workspace"]
    assert selected["payloadSchema"]["type"] == "object"
    calls = [json.loads(line)["request"]["method"] for line in audit.read_text().splitlines()]
    assert calls == ["server/discover", "tools/list", "events/list", "events/list"]
    # A standalone utility cannot interpret another host's admission policy.
    for definition in (
        {**server, "disabled": True},
        {"url": "https://example.invalid", "account": "custom"},
    ):
        (home / ".amplifier/mcp.json").write_text(json.dumps({"mcpServers": {"docs": definition}}))
        with pytest.raises(ValueError, match="existing host client"):
            await example.browse("docs")
    assert len(audit.read_text().splitlines()) == len(calls)


@pytest.mark.asyncio
@pytest.mark.skipif(MODERN, reason="Exercise this branch with mcp==1.24.0")
async def test_floor_selected_stdio_still_discovers_real_ordinary_tool(tmp_path):
    server = tmp_path / "legacy.py"
    server.write_text(
        "from mcp.server.fastmcp import FastMCP\n"
        "server = FastMCP('floor')\n"
        "@server.tool()\ndef ping() -> str: return 'pong'\n"
        "server.run()\n"
    )
    client = MCPClient("docs", sys.executable, [str(server)], events_enabled=True, server_log_dir=tmp_path)
    try:
        await asyncio.wait_for(client.connect(), 10)
        assert [tool["name"] for tool in client.get_tools()] == ["ping"]
        with pytest.raises(ValueError, match="not negotiated"):
            client.bind_events()
        assert (await client.call_tool("ping", {})).content[0].text == "pong"
    finally:
        await client.disconnect()