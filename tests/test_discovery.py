"""Shared capability-aware discovery; no duplicate legacy discovery engine."""
import asyncio
from types import SimpleNamespace

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from amplifier_module_tool_mcp.connection import Connection


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tools", "resources", "prompts"])
async def test_absent_capability_does_not_send(kind):
    c = Connection.__new__(Connection)
    c.ready = asyncio.get_running_loop().create_future()
    c.ready.set_result({})
    c.client = SimpleNamespace(server_capabilities=types.ServerCapabilities())
    assert await c._all(kind) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tools", "resources", "prompts"])
@pytest.mark.parametrize("code", [-32601, -32602])
async def test_advertised_capability_errors_are_not_swallowed(kind, code):
    c = Connection.__new__(Connection)
    c.ready = asyncio.get_running_loop().create_future()
    c.ready.set_result({})
    c.client = SimpleNamespace(server_capabilities=types.ServerCapabilities.model_validate({kind: {}}))
    c._catalog_lock = asyncio.Lock()
    c._catalog, c.catalog_epoch = {}, 0
    c.auth, c.request_hooks = None, ()
    c.catalog_ttl = 300
    async def invoke(*args):
        raise MCPError(code, "fixture failure")
    c._invoke = invoke
    with pytest.raises(MCPError) as error:
        await c._all(kind)
    assert error.value.code == code
