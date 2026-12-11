"""Shared connection lifetime, cancellation and native retirement contracts."""
import asyncio
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from amplifier_module_tool_mcp import connection as shared
from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.manager import MCPManager
from amplifier_module_tool_mcp.wrapper import MCPToolWrapper


@pytest.mark.asyncio
async def test_cancel_stalled_handshake_joins_transport(monkeypatch):
    entered, cleaned = asyncio.Event(), asyncio.Event()
    @asynccontextmanager
    async def fake_client(*args, **kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield
        finally:
            cleaned.set()
    monkeypatch.setattr(shared, "Client", fake_client)
    c = shared.Connection({"command": "inert"})
    await entered.wait()
    await c.close()
    assert cleaned.is_set() and c.task.done() and c.client is None
    with pytest.raises(shared.ConnectionClosed):
        await c.ready


@pytest.mark.asyncio
async def test_handshake_timeout_joins_cleanup(monkeypatch):
    cleaned = asyncio.Event()
    @asynccontextmanager
    async def fake_client(*args, **kwargs):
        try:
            await asyncio.Event().wait()
            yield
        finally:
            cleaned.set()
    monkeypatch.setattr(shared, "Client", fake_client)
    c = shared.Connection({"command": "inert"}, handshake_timeout=.01)
    with pytest.raises(TimeoutError):
        await c.ready
    await c.close()
    assert cleaned.is_set() and c.task.done()


@pytest.mark.asyncio
async def test_retained_wrapper_cannot_reopen_disposed_manager_client():
    peer = str(Path(__file__).parent / "fixtures" / "shared_peer.py")
    c = MCPClient("fixture", sys.executable, ["-I", peer])
    manager = MCPManager({}, SimpleNamespace(hooks=None))
    manager.clients["fixture"] = c
    await c.connect()
    wrapper = MCPToolWrapper("fixture", c.get_tools()[0], c, None)
    assert (await wrapper.execute({})).success
    await manager.stop()
    result = await wrapper.execute({})
    assert not result.success and "retired" in str(result.error)
    assert not c.is_connected


@pytest.mark.asyncio
async def test_native_transient_transport_error_redacted_but_success_preserved(monkeypatch):
    peer = str(Path(__file__).parent / "fixtures" / "shared_peer.py")
    c = MCPClient("fixture", sys.executable, ["-I", peer], redact_connection_details=True)
    try:
        await c.connect()
        send = c.session.send_request
        async def failing(*args, **kwargs):
            raise RuntimeError("private-sentinel")
        monkeypatch.setattr(c.session, "send_request", failing)
        with pytest.raises(RuntimeError) as failure:
            await c.call_tool("echo", {})
        assert "private-sentinel" not in str(failure.value)
        assert failure.value.__cause__ is None
        monkeypatch.setattr(c.session, "send_request", send)
        assert (await c.call_tool("echo", {"value": "private-sentinel"})).content
    finally:
        await c.disconnect()
