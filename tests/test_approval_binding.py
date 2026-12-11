"""Native adapter bindings against the real shared SDK transport."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.connection import ConnectionClosed


@pytest_asyncio.fixture
async def connected(monkeypatch):
    peer = Path(__file__).parent / "fixtures" / "shared_peer.py"
    client = MCPClient("fixture", sys.executable, ["-I", str(peer)], env={"EXPLICIT": "one"})
    await client.connect()
    calls = []
    send = client.session.send_request
    async def record(request, *args, **kwargs):
        if request.method == "tools/call":
            calls.append((request.params.name, request.params.arguments))
        return await send(request, *args, **kwargs)
    monkeypatch.setattr(client.session, "send_request", record)
    try:
        yield SimpleNamespace(client=client, calls=calls)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_binding_single_use_and_no_secret_output(connected):
    c = connected.client
    binding = c.approval_binding()
    assert set(binding) == {"version", "key"} and len(binding["key"]) == 64
    assert "EXPLICIT" not in repr(binding)
    with c.approval_scope(binding, "echo", {"value": "one"}):
        await c.call_tool("echo", {"value": "one"})
        with pytest.raises(ValueError, match="changed"):
            await c.call_tool("echo", {"value": "one"})
    assert connected.calls == [("echo", {"value": "one"})]


@pytest.mark.asyncio
async def test_configuration_mutation_refuses(connected):
    c = connected.client
    with c.approval_scope(c.approval_binding(), "echo", {}):
        c.env["EXPLICIT"] = "changed"
        with pytest.raises(ValueError, match="no longer current"):
            await c.call_tool("echo", {})
    assert not connected.calls


@pytest.mark.asyncio
async def test_disconnect_no_implicit_reconnect(connected):
    c = connected.client
    with c.approval_scope(c.approval_binding(), "echo", {}):
        await c.disconnect()
        with pytest.raises(ConnectionClosed):
            await c.call_tool("echo", {}, reconnect=False)
    assert not connected.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments", [("null", {}), ("echo", {"value": "changed"})])
async def test_bound_request_is_exact(connected, tool, arguments):
    c = connected.client
    with c.approval_scope(c.approval_binding(), "echo", {}):
        with pytest.raises(ValueError, match="changed"):
            await c.call_tool(tool, arguments)
    assert not connected.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"value": (1, 2)}, {1: "not-a-string-key"}])
async def test_non_json_arguments_refused(connected, arguments):
    c = connected.client
    with pytest.raises(ValueError, match="exact JSON"):
        with c.approval_scope(c.approval_binding(), "echo", arguments):
            pytest.fail("Non-JSON arguments admitted")


@pytest.mark.asyncio
async def test_scope_expiry_reaches_inherited_queue_context(connected):
    c = connected.client
    release = asyncio.Event()
    async def deferred():
        await release.wait()
        await c.call_tool("echo", {})
    with c.approval_scope(c.approval_binding(), "echo", {}):
        task = asyncio.create_task(deferred())
    release.set()
    with pytest.raises(ValueError, match="changed"):
        await task
    assert not connected.calls


@pytest.mark.asyncio
async def test_parent_environment_does_not_relabel_connection(connected, monkeypatch):
    before = connected.client.approval_binding()
    monkeypatch.setenv("MCP_APPROVAL_FIXTURE", "changed-after-connect")
    assert connected.client.approval_binding() == before


@pytest.mark.asyncio
async def test_ordinary_calls_need_no_policy(connected):
    await connected.client.call_tool("echo", {})
    assert connected.calls == [("echo", {})]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["false", "raise", "cancelled", "truthy"])
async def test_owner_veto_expires_scope_and_cannot_revive(connected, failure):
    c = connected.client
    state = {"current": True}
    def owner():
        if state["current"]:
            return True
        if failure == "raise":
            raise RuntimeError("private reason")
        if failure == "cancelled":
            raise asyncio.CancelledError("private reason")
        return False if failure == "false" else 1
    with c.approval_scope(c.approval_binding(), "echo", {}, is_current=owner):
        state["current"] = False
        with pytest.raises(ValueError, match="owner is no longer current"):
            await c.call_tool("echo", {})
        state["current"] = True
        with pytest.raises(ValueError, match="changed"):
            await c.call_tool("echo", {})
    assert not connected.calls
    with c.approval_scope(c.approval_binding(), "echo", {}, is_current=owner):
        await c.call_tool("echo", {})
    assert connected.calls == [("echo", {})]


@pytest.mark.asyncio
async def test_async_owner_never_scheduled(connected):
    invoked = []
    async def owner():
        invoked.append(True)
        return True
    c = connected.client
    with pytest.raises(ValueError, match="owner is no longer current"):
        with c.approval_scope(c.approval_binding(), "echo", {}, is_current=owner):
            pytest.fail("Async owner admitted")
    assert not invoked
