"""Module cleanup against the real Core coordinator, without external services."""

import importlib.util
import os
from pathlib import Path

import pytest
from amplifier_core import ModuleCoordinator
from amplifier_core.testing import MockTool

import amplifier_module_tool_mcp as module


@pytest.fixture
def mounted_config(tmp_path, monkeypatch):
    """Keep the real manager/runtime, replacing only the remote client."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    created = []

    class Client:
        def __init__(self, name, *args, **kwargs):
            self.name = name
            self.retired = self.disconnected = False
            created.append(self)

        async def connect(self):
            pass

        def bind_events(self):
            return object()  # Mount only binds; no wait or Events RPC is started.

        def get_tools(self):
            return [{"name": "read_status", "input_schema": {"type": "object"}}]

        def get_resources(self):
            return []

        def get_prompts(self):
            return []

        def retire(self):
            self.retired = True

        async def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr("amplifier_module_tool_mcp.manager.MCPClient", Client)
    return {
        "servers": {"docs": {"command": "not-executed"}},
        "event_wait_servers": ["docs"],
        "visibility": {"enabled": False},
    }, created


@pytest.fixture
def live_async_tool():
    """Optionally exercise the read-only live reference without installing it."""
    path = os.environ.get("MCP_TEST_LIVE_JOBS")
    if path:
        spec = importlib.util.spec_from_file_location("mcp_test_live_jobs", Path(path))
        jobs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(jobs)
        return jobs.AsyncTool
    jobs = pytest.importorskip(
        "amplifier_module_loop_live.jobs",
        reason="Install loop-live or set MCP_TEST_LIVE_JOBS to its read-only jobs.py",
    )
    return jobs.AsyncTool


async def wrap_live(coordinator, original, async_tool):
    wrapped = async_tool(original)
    mount_adapter = getattr(coordinator, "mount_adapter", None)
    if callable(mount_adapter):
        await mount_adapter("tools", wrapped, previous=original, name=original.name)
    else:
        await coordinator.mount("tools", wrapped, name=original.name)
    return wrapped


@pytest.mark.asyncio
async def test_direct_cleanup_retires_wait_and_removes_all_owned_tools(mounted_config):
    config, clients = mounted_config
    coordinator = ModuleCoordinator()
    cleanup = await module.mount(coordinator, config)
    tool = coordinator.get("tools", "mcp_event_wait")
    assert tool is not None
    assert set(coordinator.get("tools")) == {"mcp_event_wait", "mcp_docs_read_status"}

    await cleanup()
    assert not coordinator.get("tools")
    assert all(c.retired and c.disconnected for c in clients)
    assert (await tool.execute({})).success is False
    await cleanup()
    assert not coordinator.get("tools")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["mcp_event_wait", "mcp_docs_read_status"])
async def test_live_wrapped_cleanup_removes_adapter_and_retires_original(
    mounted_config, live_async_tool, name,
):
    config, clients = mounted_config
    coordinator = ModuleCoordinator()
    cleanup = await module.mount(coordinator, config)
    tool = coordinator.get("tools", name)
    wrapped = await wrap_live(coordinator, tool, live_async_tool)
    assert coordinator.get("tools", tool.name) is wrapped

    await cleanup()
    assert not coordinator.get("tools")
    assert all(c.retired and c.disconnected for c in clients)
    if name == "mcp_event_wait":
        assert (await wrapped.execute({"async": False})).success is False


@pytest.mark.asyncio
@pytest.mark.parametrize("adapted_replacement", [False, True])
async def test_cleanup_preserves_unrelated_same_name_replacement(
    mounted_config, live_async_tool, adapted_replacement,
):
    config, clients = mounted_config
    coordinator = ModuleCoordinator()
    cleanup = await module.mount(coordinator, config)
    original = coordinator.get("tools", "mcp_event_wait")
    await wrap_live(coordinator, original, live_async_tool)
    replacement = MockTool(name=original.name)
    await coordinator.mount("tools", replacement, name=original.name)
    if adapted_replacement:
        replacement = await wrap_live(coordinator, replacement, live_async_tool)

    await cleanup()
    assert coordinator.get("tools", original.name) is replacement
    assert set(coordinator.get("tools")) == {original.name}
    assert (await replacement.execute({})).success is True
    assert (await original.execute({})).success is False
    assert all(c.retired and c.disconnected for c in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize("cycle", [False, True])
async def test_direct_replacement_is_preserved_even_with_adapter_cycle(mounted_config, cycle):
    config, clients = mounted_config
    coordinator = ModuleCoordinator()
    cleanup = await module.mount(coordinator, config)
    original = coordinator.get("tools", "mcp_event_wait")
    replacement = MockTool(name=original.name)
    if cycle:
        replacement.original = replacement
    await coordinator.mount("tools", replacement, name=original.name)

    await cleanup()
    assert coordinator.get("tools", original.name) is replacement
    assert set(coordinator.get("tools")) == {original.name}
    assert all(c.retired and c.disconnected for c in clients)


@pytest.mark.asyncio
async def test_live_wrapped_cleanup_allows_fresh_mount_without_reviving_old_handles(
    mounted_config, live_async_tool,
):
    config, clients = mounted_config
    coordinator = ModuleCoordinator()
    first_cleanup = await module.mount(coordinator, config)
    first = coordinator.get("tools", "mcp_event_wait")
    old_wrapped = await wrap_live(coordinator, first, live_async_tool)
    await first_cleanup()
    assert not coordinator.get("tools")

    second_cleanup = await module.mount(coordinator, config)
    try:
        second = coordinator.get("tools", "mcp_event_wait")
        assert second is not first
        await first_cleanup()
        assert coordinator.get("tools", second.name) is second
        assert (await old_wrapped.execute({})).success is False
        assert clients[0].retired and clients[0].disconnected
        assert not clients[1].retired and not clients[1].disconnected
    finally:
        await second_cleanup()
    assert not coordinator.get("tools")