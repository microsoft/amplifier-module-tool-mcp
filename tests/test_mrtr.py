"""Unsupported interactive input stays an explicit call error, never a replay."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp import types
from amplifier_module_tool_mcp.connection import Connection, InputRequired


@pytest.mark.asyncio
async def test_input_required_typed_failure_does_not_invent_continuation():
    c = Connection.__new__(Connection)
    session = SimpleNamespace(send_request=AsyncMock(return_value=types.InputRequiredResult(
        result_type="input_required", input_requests={}, request_state="opaque")))
    c.client = SimpleNamespace(session=session)
    c.task = asyncio.current_task()
    c.failure, c._retired = None, False
    c.catalog_epoch, c.catalog_deadline = 0, float("inf")
    c._tools = {"test": {"inputSchema": {}}}
    c._observations = 0
    c.before_request = c._approval_http = c.auth = None
    c.request_hooks = ()
    c._catalog_zero_ttl = False
    with pytest.raises(InputRequired, match="no handler"):
        await c._invoke("call_tool", ("test", {}), {}, 0, None)
    session.send_request.assert_awaited_once()
    assert c.is_connected
