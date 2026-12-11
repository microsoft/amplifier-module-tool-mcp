"""Native adapter/mount uses the same connection and host-owned policy."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from amplifier_core import ModuleCoordinator
from mcp import types

import amplifier_module_tool_mcp as module
from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.interaction import InteractionHandlers
from amplifier_module_tool_mcp.native_features import UnavailableSkillsPolicy
from amplifier_module_tool_mcp.subscriptions import SubscriptionOptions

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(20)]
PEER = Path(__file__).parent / "fixtures/modern_features_peer.py"


async def test_native_handler_completes_form_and_preserves_single_connection():
    contexts = []
    async def form(pending, key, params):
        contexts.append(pending.context)
        assert isinstance(params, types.ElicitRequestFormParams)
        return types.ElicitResult(action="accept", content={"value": "native"})
    client = MCPClient("native", sys.executable, [str(PEER)], discovery="tools",
                       interaction_handlers=InteractionHandlers(form=form), interaction_context="session")
    try:
        await client.connect()
        session = client.session
        result = await client.call_tool("form", {"owner": "native"})
        assert json.loads(result.content[0].text)["params"]["inputResponses"]["input"]["content"] == {"value": "native"}
        assert client.session is session and contexts[0].startswith("session:")
        task = await client.invoke_tool("task", {}, context="task", task=True)
        assert (await client.task_get(task.task.handle_id, context="task")).status == "working"
        assert client.skills_supported and (await client.skills_list())["skills"]
        await client.events_list()
        assert not (await client.events_poll("changed", {}, context="native-poll"))["events"]
    finally:
        await client.disconnect()
    assert not client.is_connected


async def test_native_mount_injects_existing_clients_and_preserves_real_host_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    coordinator = ModuleCoordinator()
    calls = []
    class EnforcedHostPolicy:
        # Host policy implementation is elsewhere. This identity sentinel tests
        # assembly ownership only, not arbitrary-tool/child security acceptance.
        async def observe(self, *args): calls.append(("observe", args))
        async def check(self, *args): calls.append(("check", args))
        async def activate(self, *args): calls.append(("activate", args))
        async def invalidate(self, *args): calls.append(("invalidate", args))
    policy = EnforcedHostPolicy()
    coordinator.register_capability("mcp.skills_policy", policy)
    handler_servers = []
    def handlers(server):
        handler_servers.append(server)
        return InteractionHandlers()
    coordinator.register_capability("mcp.interactions", handlers)
    config = {"servers": {"fixture": {"command": sys.executable, "args": [str(PEER)]}},
              "visibility": {"enabled": False}}
    cleanup = await module.mount(coordinator, config)
    try:
        clients = coordinator.get_capability("mcp.skills_clients")
        assert coordinator.get_capability("mcp.skills_policy") is policy
        assert len(clients) == 1 and clients["fixture"].skills_supported
        assert handler_servers == ["fixture"]
        assert (await clients["fixture"].skills_get("skill://test/a"))["skill"]["uri"] == "skill://test/a"
        observed = clients["fixture"].observed_skill("skill://test/a")
        assert observed["source_binding"] == clients["fixture"].source_binding
        observed["entry"]["uri"] = "not-the-original"
        assert clients["fixture"].observed_skill("skill://test/a")["entry"]["uri"] == "skill://test/a"
        wrapper = coordinator.get("tools", "mcp_fixture_echo")
        assert wrapper.client is clients["fixture"]
        assert (await wrapper.execute({})).success
    finally:
        await cleanup()
    assert coordinator.get_capability("mcp.skills_clients") is None
    assert coordinator.get_capability("mcp.skills_policy") is policy
    assert not clients["fixture"].is_connected


async def test_native_without_enforcing_host_refuses_activation_not_safe_reads():
    policy = UnavailableSkillsPolicy()
    await policy.observe("s", {"uri": "skill://s"}, "binding")
    await policy.check("s", "skill://s", "binding", "skill://s/SKILL.md")
    with pytest.raises(ValueError, match="enforcement"):
        await policy.activate("s", {"uri": "skill://s"}, "binding")
    await policy.invalidate("s", "skill://s", "binding")


async def test_native_configuration_change_blocks_extension_dispatch():
    client = MCPClient("native", sys.executable, [str(PEER)], discovery="tools")
    try:
        await client.connect()
        client.config["command"] = "changed"
        with pytest.raises(ValueError, match="configuration"):
            await client.skills_list()
    finally:
        await client.disconnect()
