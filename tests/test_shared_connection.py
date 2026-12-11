import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from mcp.shared.exceptions import MCPError

from amplifier_module_tool_mcp.connection import Connection, CatalogChanged
from amplifier_module_tool_mcp.schema import validate, SchemaValidationError
from amplifier_module_tool_mcp.results import bounded_result, ResultTooLarge, wire
from mcp import types

pytestmark = pytest.mark.timeout(20)
PEER = str(Path(__file__).parent / "fixtures" / "shared_peer.py")


def connection(mode="normal", **kwargs):
    return Connection({"command": sys.executable, "args": ["-I", PEER, mode]}, **kwargs)


@pytest.mark.asyncio
async def test_actual_modern_stdio_null_protocol_errors_corrected_call_and_binding():
    c = connection()
    try:
        ready = await c.ready
        assert ready["protocolVersion"] == "2026-07-28"
        assert ready["instructions"] == "Fixture instructions"
        tools = await c.all_tools()
        assert tools[0]["_meta"]["ui"]["resourceUri"] == "ui://fixture"
        with c.approval_scope(c.approval_binding(), "null", {"value": None}):
            result = await c.request("call_tool", "null", {"value": None})
        assert "structuredContent" in result and result["structuredContent"] is None
        assert json.loads(result["content"][0]["text"])["args"] == {"value": None}
        with pytest.raises(MCPError):
            await c.request("call_tool", "fail", {})
        with pytest.raises(SchemaValidationError):
            await c.request("call_tool", "echo", {"value": 42})
        result = await c.request("call_tool", "echo", {"value": "corrected"})
        assert json.loads(result["content"][0]["text"])["count"] == 3
        assert c.is_connected
    finally:
        await c.close()
    assert c.task.done()


@pytest.mark.asyncio
async def test_resource_only_discovery_and_exact_text():
    c = connection("resources")
    try:
        await c.ready
        assert await c.all_tools() == []
        assert (await c.all_resources())[0]["uri"] == "file:///skill"
        assert (await c.request("read_resource", "file:///skill"))["contents"][0]["text"] == "skill text"
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_active_timeout_closes_without_replay():
    c = connection()
    await c.ready
    await c.all_tools()
    with pytest.raises(TimeoutError):
        await c.request("call_tool", "hang", {}, timeout=1)
    assert c.task.done() and not c.is_connected


@pytest.mark.asyncio
async def test_same_session_interrupt_while_call_pending():
    c = connection()
    try:
        await c.ready
        await c.all_tools()
        pending = asyncio.create_task(c.request("call_tool", "hang", {}))
        await asyncio.sleep(.5)
        result = await c.interrupt("interrupt", {})
        assert json.loads(result["content"][0]["text"])["count"] == 2
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_epoch_dispatch_guard_and_notification():
    c = connection()
    try:
        await c.ready
        await c.all_tools()
        await c._catalog_changed()
        with pytest.raises(CatalogChanged):
            await c.request("call_tool", "echo", {}, expected_epoch=0)
        assert c.is_connected
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_empty_cursor_ttl_zero_and_bounds(monkeypatch):
    c = connection()
    try:
        await c.ready
        calls = []
        async def page(method, args, kwargs, epoch, guard):
            cursor = kwargs.get("cursor")
            calls.append(cursor)
            return {"tools": [{"name": "first" if cursor is None else "second", "inputSchema": {}}],
                    "nextCursor": "" if cursor is None else None, "ttlMs": 0 if cursor == "" else 5000}
        monkeypatch.setattr(c, "_invoke", page)
        assert len(await c.all_tools()) == 2
        assert calls == [None, ""]
        assert c.catalog_deadline <= time.monotonic()
        await c.all_tools()
        assert len(calls) == 4
        with pytest.raises(ValueError, match="too many"):
            await c.all_tools(refresh=True, max_items=1)
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_offline_schema_and_dialect():
    await validate({"type": "null"}, None)
    with pytest.raises(SchemaValidationError):
        await validate({"$ref": "https://never-fetch.invalid/schema"}, {})
    with pytest.raises(SchemaValidationError, match="dialect"):
        await validate({"$schema": "https://unknown.invalid/schema"}, {})
    await validate({"$defs": {"s": {"type": "string"}}, "$ref": "#/$defs/s"}, "ok")


def test_wire_explicit_null_media_meta_and_aggregate_limit():
    value = types.CallToolResult(content=[types.ImageContent(type="image", data="AAAA", mime_type="image/png")],
                                 structured_content=None, _meta={"ui": "kept"})
    result = wire(value)
    assert result["structuredContent"] is None and result["_meta"] == {"ui": "kept"}
    assert result["content"][0]["type"] == "image"
    assert "isError" not in result
    with pytest.raises(ResultTooLarge):
        bounded_result({"content": [], "structuredContent": "x" * 1000}, 100)


@pytest.mark.asyncio
async def test_expired_catalog_compares_unselected_tool_too(monkeypatch):
    c = connection()
    try:
        await c.ready
        await c.all_tools()
        original = c.session.list_tools
        async def changed(**kwargs):
            page = await original(**kwargs)
            page.tools[1].description = "changed sibling"
            return page
        monkeypatch.setattr(c.session, "list_tools", changed)
        c.catalog_deadline = 0
        with pytest.raises(CatalogChanged, match="definition changed"):
            await c.request("call_tool", "echo", {})
        assert c.catalog_epoch == 1 and c.is_connected
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_resources_identified_by_uri_not_display_name(monkeypatch):
    c = connection()
    try:
        await c.ready
        async def page(*args):
            return {"resources": [{"name": "same", "uri": "file:///a"},
                                  {"name": "same", "uri": "file:///b"}]}
        monkeypatch.setattr(c, "_invoke", page)
        assert len(await c.all_resources()) == 2
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_validation_timeout_and_cancel_leave_no_child_processes():
    import multiprocessing
    # Catastrophic backtracking is contained in a killable validator, not the loop.
    before = {p.pid for p in multiprocessing.active_children()}
    with pytest.raises(SchemaValidationError, match="time limit"):
        await validate({"type": "string", "pattern": "^(a+)+$"}, "a" * 40 + "!", timeout=.3)
    task = asyncio.create_task(validate(
        {"type": "string", "pattern": "^(a+)+$"}, "a" * 40 + "!", timeout=.3))
    await asyncio.sleep(.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert {p.pid for p in multiprocessing.active_children()} == before


def test_shared_client_import_does_not_import_amplifier_core():
    import subprocess
    code = (
        "import sys; "
        "import amplifier_module_tool_mcp.connection; "
        "assert 'amplifier_core' not in sys.modules"
    )
    assert subprocess.run([sys.executable, "-c", code], timeout=10).returncode == 0