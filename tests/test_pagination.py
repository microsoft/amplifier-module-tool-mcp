"""Pagination contract through the single shared catalog implementation."""
import asyncio
from types import SimpleNamespace

import pytest
from mcp import types
from amplifier_module_tool_mcp.connection import Connection


async def catalog(kind, pages, **limits):
    c = Connection.__new__(Connection)
    c.ready = asyncio.get_running_loop().create_future()
    c.ready.set_result({})
    c.client = SimpleNamespace(server_capabilities=types.ServerCapabilities.model_validate({kind: {}}))
    c._catalog_lock = asyncio.Lock()
    c._catalog, c.catalog_epoch = {}, 0
    c.catalog_ttl, c.auth, c.request_hooks = 300, None, ()
    calls = []
    async def invoke(method, args, kwargs, epoch, guard):
        calls.append(kwargs.get("cursor"))
        return pages[len(calls)-1]
    c._invoke = invoke
    return await c._all(kind, **limits), calls


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tools", "resources", "prompts"])
async def test_empty_cursor_followed(kind):
    def item(name):
        return {"name": name, "uri": "file:///" + name, "inputSchema": {}}
    result, calls = await catalog(kind, [{kind: [item("a")], "nextCursor": ""}, {kind: [item("b")]}])
    assert [r["name"] for r in result] == ["a", "b"]
    assert calls == [None, ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tools", "resources", "prompts"])
async def test_repeated_cursor_raises_not_partial_catalog(kind):
    with pytest.raises(ValueError, match="repeated"):
        await catalog(kind, [{kind: [], "nextCursor": "loop"}] * 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tools", "resources", "prompts"])
async def test_page_cap_raises_not_partial_catalog(kind):
    with pytest.raises(ValueError, match="page limit"):
        await catalog(kind, [{kind: [], "nextCursor": "more"}], max_pages=1)


@pytest.mark.asyncio
async def test_malformed_page_is_not_terminal_success():
    with pytest.raises(KeyError):
        await catalog("tools", [{"nextCursor": None}])
