"""Real SDK queue/serialization and finite HTTP transport, no network accounts."""

import asyncio
import base64
import inspect
import json
from contextlib import asynccontextmanager
from importlib.metadata import version
from types import SimpleNamespace
from unittest.mock import AsyncMock

import mcp.client.streamable_http as sdk_http
import pytest
import pytest_asyncio

from amplifier_module_tool_mcp import streamable_http_client as product
from amplifier_module_tool_mcp.approval_binding import ConnectionBinding
from amplifier_module_tool_mcp.client import ConnectionState, MCPClient
from amplifier_module_tool_mcp.sdk_compat import MCP_ERROR_CLASS, MCPProtocolError

pytestmark = [
    pytest.mark.timeout(10),
    pytest.mark.skipif(int(version("mcp").split(".")[0]) < 2, reason="modern SDK profile"),
]
EVENTS = "io.modelcontextprotocol/events"
PROTOCOL = "2026-07-28"
httpx = getattr(sdk_http, "httpx2", getattr(sdk_http, "httpx", None))
SCHEMA = {
    "type": "object",
    "properties": {
        "tenant": {"type": "string", "x-mcp-header": "Tenant"},
        "count": {"type": "integer", "x-mcp-header": "Count"},
        "enabled": {"type": "boolean", "x-mcp-header": "Enabled"},
        "nested": {
            "type": "object",
            "properties": {"region": {"type": "string", "x-mcp-header": "Region"}},
        },
    },
}


def descriptor(name="changed", schema=None):
    return {
        "name": name, "delivery": ["poll"],
        "inputSchema": SCHEMA if schema is None else schema,
        "payloadSchema": {"type": "object"},
    }


@pytest.fixture
def factory(monkeypatch):
    @asynccontextmanager
    async def opened(
        *, enabled=True, advertised=True, url="https://fixture.test/mcp",
        principal="Bearer static-one", setup=None, observed=None, initial_headers=None,
        legacy=False,
    ):
        state = SimpleNamespace(
            sent=[] if observed is None else observed,
            response_headers=initial_headers or {}, redirect=False, sse=False, error=None,
            catalog=[descriptor()], gate=None, callback=None, reply_id=None, sse_prefix="",
            oversize=False,
        )

        async def peer(request):
            assert request.method == "POST"
            body = json.loads(request.content)
            state.sent.append((request, body))
            method = body["method"]
            if state.callback is not None:
                state.callback(request, body)
            if state.gate is not None and method.startswith("events/"):
                state.gate[0].set()
                await state.gate[1].wait()
            if state.redirect:
                return httpx.Response(307, headers={"location": "/different"})
            if method == "server/discover":
                if legacy:
                    return httpx.Response(404, json={
                        "jsonrpc": "2.0", "id": body["id"],
                        "error": {"code": -32601, "message": "Legacy server"},
                    })
                result = {
                    "supportedVersions": [PROTOCOL],
                    "capabilities": {
                        "tools": {},
                        "extensions": {EVENTS: {}} if advertised else {},
                    },
                }
            elif method == "tools/list":
                result = {"tools": [{
                    "name": "ordinary", "inputSchema": SCHEMA,
                }]}
            elif method == "tools/call":
                result = {"content": [{"type": "text", "text": "ordinary"}]}
            elif method == "events/list":
                result = {"events": state.catalog, "nextCursor": "page-two"}
            elif method == "events/poll":
                result = {
                    "events": [], "cursor": "next", "truncated": False,
                    "hasMore": False, "nextPollMs": 1000,
                }
            else:
                raise AssertionError(method)
            result.update(resultType="complete", cacheScope="private", ttlMs=0)
            envelope = {"jsonrpc": "2.0", "id": body["id"], "result": result}
            if state.reply_id is not None:
                envelope["id"] = state.reply_id
            if state.error is not None:
                envelope.pop("result")
                envelope["error"] = state.error
                return httpx.Response(400, headers=state.response_headers, json=envelope)
            if state.sse and method.startswith("events/"):
                return httpx.Response(
                    200, content=f"{state.sse_prefix}data: {json.dumps(envelope)}\n\n".encode(),
                    headers={"content-type": "text/event-stream", **state.response_headers},
                )
            if state.oversize:
                class HugeBody(httpx.AsyncByteStream):
                    async def __aiter__(self):
                        for _ in range(65):
                            yield b"x" * (64 * 1024)
                return httpx.Response(
                    200, stream=HugeBody(), headers={"content-type": "application/json"},
                )
            if "content-encoding" in state.response_headers:
                class UnreadBody(httpx.AsyncByteStream):
                    async def __aiter__(self):
                        pytest.fail("compressed response must be rejected before decoding")
                        yield b""
                return httpx.Response(
                    200, stream=UnreadBody(),
                    headers={"content-type": "application/json", **state.response_headers},
                )
            return httpx.Response(200, headers=state.response_headers, json=envelope)

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(peer),
            headers={"authorization": principal}, timeout=2, follow_redirects=True,
        )
        if setup is not None:
            setup(http)
        monkeypatch.setattr(product, "create_mcp_http_client", lambda **kwargs: http)
        client = product.MCPStreamableHTTPClient(
            "fixture", url, headers={"authorization": principal},
            events_enabled=enabled, discovery="tools", read_timeout_seconds=2,
        )
        try:
            await client.connect()
            yield SimpleNamespace(client=client, http=http, state=state)
        finally:
            await client.disconnect()
    return opened


@pytest_asyncio.fixture
async def connected(factory):
    async with factory() as connection:
        yield connection


@pytest.mark.asyncio
async def test_negotiation_list_poll_and_core_use_same_guard(connected):
    c, state = connected.client, connected.state
    bound = c.bind_events()
    identity = bound.checkpoint_identity()
    assert len(identity) == 64
    assert "static-one" not in identity
    assert bound.check() is None
    page = await bound.list_events("page-one")
    assert page["events"] == state.catalog
    assert page["nextCursor"] == "page-two"
    assert state.sent[-1][1]["params"]["cursor"] == "page-one"
    assert "mcp-name" not in state.sent[-1][0].headers
    result = await bound.poll_events(
        "changed", {"tenant": "west", "count": -3, "enabled": False,
                    "nested": {"region": "eu"}}, None, 5, SCHEMA,
    )
    assert result["cursor"] == "next"
    request, body = state.sent[-1]
    assert request.headers["mcp-name"] == "changed"
    assert request.headers["mcp-param-tenant"] == "west"
    assert request.headers["mcp-param-count"] == "-3"
    assert request.headers["mcp-param-enabled"] == "false"
    assert request.headers["mcp-param-region"] == "eu"
    assert body["params"].get("cursor") is None
    assert body["params"]["maxEvents"] == 5
    with c.approval_scope(c.approval_binding(), "ordinary", {"tenant": "core"}):
        await c.call_tool("ordinary", {"tenant": "core"}, reconnect=False)
    assert state.sent[-1][0].headers["mcp-param-tenant"] == "core"
    for request, body in state.sent:
        assert str(request.url) == c.url
        assert request.headers["authorization"] == "Bearer static-one"
        assert request.headers["mcp-method"] == body["method"]
        assert request.headers["mcp-protocol-version"] == PROTOCOL
        assert body["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]["extensions"] == {EVENTS: {}}
    assert not c._events_http.pending
    assert bound.checkpoint_identity() == identity


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["世界", " padded ", "line1\nline2", "=?base64?literal?="])
async def test_name_and_parameter_base64_sentinels(connected, value):
    bound = connected.client.bind_events()
    await bound.poll_events(value, {"tenant": value}, "old", 1, SCHEMA)
    expected = "=?base64?" + base64.b64encode(value.encode()).decode() + "?="
    request, body = connected.state.sent[-1]
    assert request.headers["mcp-name"] == expected
    assert request.headers["mcp-param-tenant"] == expected
    assert body["params"]["arguments"]["tenant"] == value


@pytest.mark.asyncio
async def test_missing_null_and_maximum_safe_integer(connected):
    bound = connected.client.bind_events()
    await bound.poll_events("changed", {"tenant": None, "count": 2**53 - 1}, None, None, SCHEMA)
    request, body = connected.state.sent[-1]
    assert "mcp-param-tenant" not in request.headers
    assert "mcp-param-enabled" not in request.headers
    assert request.headers["mcp-param-count"] == str(2**53 - 1)
    assert body["params"]["arguments"] == {"tenant": None, "count": 2**53 - 1}
    assert "maxEvents" not in body["params"]


INVALID_SCHEMAS = [
    {"type": "object", "properties": {"v": {"type": "string", "x-mcp-header": bad}}}
    for bad in ("", "bad header", "bad\r\nheader", 42)
] + [
    {"type": "object", "properties": {"v": {"type": bad, "x-mcp-header": "V"}}}
    for bad in ("number", "object", ["string", "null"])
] + [
    {"properties": {
        "a": {"type": "string", "x-mcp-header": "Tenant"},
        "b": {"type": "string", "x-mcp-header": "tenant"},
    }},
    {"oneOf": [{"properties": {"v": {"type": "string", "x-mcp-header": "V"}}}]},
    {"properties": {"values": {"type": "array", "items": {
        "type": "string", "x-mcp-header": "V",
    }}}},
    {"$defs": {"value": {"type": "string", "x-mcp-header": "V"}}},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", INVALID_SCHEMAS)
async def test_invalid_annotations_excluded_and_never_polled(connected, schema, caplog):
    bound = connected.client.bind_events()
    connected.state.catalog = [descriptor(), descriptor("invalid", schema)]
    page = await bound.list_events()
    assert [event["name"] for event in page["events"]] == ["changed"]
    assert "invalid x-mcp-header" in caplog.text
    sent = len(connected.state.sent)
    with pytest.raises(ValueError):
        await bound.poll_events("invalid", {}, None, 1, schema)
    assert len(connected.state.sent) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"count": 2**53}, {"count": -(2**53)}, {"count": 1.0},
    {"count": True}, {"tenant": {}}, {"enabled": 1},
])
async def test_invalid_annotated_values_fail_before_send(connected, arguments):
    sent = len(connected.state.sent)
    with pytest.raises(ValueError):
        await connected.client.bind_events().poll_events("changed", arguments, None, 1, SCHEMA)
    assert len(connected.state.sent) == sent


@pytest.mark.asyncio
async def test_header_mismatch_is_structured_without_automatic_retry(connected):
    bound = connected.client.bind_events()
    connected.state.error = {
        "code": -32020, "message": "HeaderMismatch", "data": {"header": "Mcp-Param-Tenant"},
    }
    with pytest.raises(MCPProtocolError) as error:
        await bound.poll_events("changed", {"tenant": "west"}, "old", 1, SCHEMA)
    assert error.value.code == -32020
    assert error.value.data == {"header": "Mcp-Param-Tenant"}
    assert len([b for _, b in connected.state.sent if b["method"] == "events/poll"]) == 1
    connected.state.error = None
    assert (await bound.list_events())["events"]


@pytest.mark.asyncio
async def test_finite_sse_poll_response(connected):
    connected.state.sse = True
    assert (await connected.client.bind_events().poll_events(
        "changed", {}, None, 1, SCHEMA
    ))["cursor"] == "next"


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,advertised", [(False, True), (True, False)])
async def test_explicit_client_and_server_declarations_required(factory, enabled, advertised):
    async with factory(enabled=enabled, advertised=advertised) as connection:
        with pytest.raises(ValueError):
            connection.client.bind_events()
        assert not any(b["method"].startswith("events/") for _, b in connection.state.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://public.test/mcp", "http://192.168.1.1/mcp",
    "https://user:password@fixture.test/mcp", "https://fixture.test/mcp#fragment",
])
async def test_unsafe_endpoints_refused_before_discovery(factory, url):
    with pytest.raises(RuntimeError):
        async with factory(url=url):
            pytest.fail("must not connect")


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["http://127.0.0.1:444/mcp", "http://[::1]:444/mcp"])
async def test_numeric_loopback_http_supported(factory, url):
    async with factory(url=url) as connection:
        assert connection.client.bind_events().check() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["headers", "configuration", "cookies", "auth", "session", "retire"])
async def test_drift_poisoning_no_send_or_revival(connected, change):
    c, http = connected.client, connected.http
    bound = c.bind_events()
    before = len(connected.state.sent)
    if change == "headers":
        http.headers["authorization"] = "Bearer replacement"
    elif change == "configuration":
        c.headers["authorization"] = "Bearer replacement"
    elif change == "cookies":
        http.cookies.set("authority", "replacement")
    elif change == "auth":
        http.auth = httpx.BasicAuth("user", "password")
    elif change == "session":
        c.session = object()
    else:
        c.retire()
    with pytest.raises(ValueError):
        await bound.list_events()
    assert bound.checkpoint_identity() is None
    assert len(connected.state.sent) == before
    http.headers["authorization"] = "Bearer static-one"
    c.headers["authorization"] = "Bearer static-one"
    http.cookies.clear()
    http.auth = None
    with pytest.raises(ValueError):
        bound.check()


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {"set-cookie": "authority=new; Path=/"},
    {"mcp-session-id": "not-stateless"},
    {"content-encoding": "gzip"},
    {"content-length": str(4 * 1024 * 1024 + 1)},
])
async def test_response_authority_or_size_changes_drop_result(connected, headers):
    connected.state.response_headers = headers
    bound = connected.client.bind_events()
    with pytest.raises((ValueError, MCPProtocolError)):
        await bound.list_events()
    assert bound.checkpoint_identity() is None


@pytest.mark.asyncio
async def test_no_redirect_send(connected):
    connected.state.redirect = True
    bound = connected.client.bind_events()
    sent = len(connected.state.sent)
    with pytest.raises(ValueError):
        await bound.list_events()
    assert len(connected.state.sent) == sent + 1
    assert connected.state.sent[-1][0].url.path == "/mcp"


@pytest.mark.asyncio
async def test_inflight_retirement_drops_response(connected):
    entered, release = asyncio.Event(), asyncio.Event()
    connected.state.gate = entered, release
    bound = connected.client.bind_events()
    task = asyncio.create_task(bound.list_events())
    await entered.wait()
    connected.client.retire()
    release.set()
    with pytest.raises(ValueError):
        await task


@pytest.mark.asyncio
async def test_cancellation_retires_queued_authority(connected, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    original = sdk_http.StreamableHTTPTransport._handle_post_request

    async def delayed(self, ctx):
        if ctx.session_message.message.method == "events/poll":
            entered.set()
            await release.wait()
        return await original(self, ctx)

    monkeypatch.setattr(sdk_http.StreamableHTTPTransport, "_handle_post_request", delayed)
    bound = connected.client.bind_events()
    task = asyncio.create_task(bound.poll_events("changed", {}, None, 1, SCHEMA))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await bound.list_events()  # Proves the transport got past the cancelled RPC.
    assert not any(b["method"] == "events/poll" for _, b in connected.state.sent)
    assert not connected.client._events_http.pending


@pytest.mark.asyncio
async def test_checkpoint_identity_same_across_reconnect_but_principal_bound(factory):
    async with factory() as connection:
        old = connection.client.bind_events()
        first = old.checkpoint_identity()
    assert old.checkpoint_identity() is None
    async with factory() as connection:
        assert connection.client.bind_events().checkpoint_identity() == first
    async with factory(principal="Bearer static-two") as connection:
        assert connection.client.bind_events().checkpoint_identity() != first


def test_events_option_requires_boolean():
    with pytest.raises(ValueError):
        product.MCPStreamableHTTPClient("fixture", "https://fixture.test", events_enabled=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", [
    lambda http: setattr(http, "auth", httpx.BasicAuth("user", "password")),
    lambda http: http.cookies.set("authority", "ambient"),
    lambda http: http.headers.update({"cookie": "authority=ambient"}),
    lambda http: http.headers.update({"mcp-name": "ambient"}),
])
async def test_unsupported_initial_authority_refused_before_discovery(factory, setup):
    observed = []
    with pytest.raises(RuntimeError):
        async with factory(setup=setup, observed=observed):
            pytest.fail("unsupported initial authority")
    assert observed == []


@pytest.mark.asyncio
async def test_legacy_does_not_fallback_to_initialize(factory):
    observed = []
    with pytest.raises(RuntimeError):
        async with factory(legacy=True, observed=observed):
            pytest.fail("legacy connection")
    assert [b["method"] for _, b in observed] == ["server/discover"]


@pytest.mark.asyncio
async def test_discovery_cannot_acquire_new_authority(factory):
    observed = []
    with pytest.raises(RuntimeError):
        async with factory(
            observed=observed, initial_headers={"set-cookie": "new-principal=1"},
        ):
            pytest.fail("negotiation changed authority")
    assert [b["method"] for _, b in observed] == ["server/discover"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True])
async def test_response_id_cannot_settle_another_rpc(connected, sse):
    bound = connected.client.bind_events()
    connected.state.reply_id = 999
    connected.state.sse = sse
    with pytest.raises(ValueError):
        await bound.list_events()
    assert bound.checkpoint_identity() is None


@pytest.mark.asyncio
async def test_no_sse_resumption_authority(connected):
    bound = connected.client.bind_events()
    connected.state.sse = True
    connected.state.sse_prefix = "id: resumable\n"
    before = len(connected.state.sent)
    with pytest.raises(ValueError):
        await bound.list_events()
    assert len(connected.state.sent) == before + 1


@pytest.mark.asyncio
async def test_streaming_size_cap_without_content_length(connected):
    bound = connected.client.bind_events()
    connected.state.oversize = True
    with pytest.raises(ValueError):
        await bound.list_events()
    assert bound.checkpoint_identity() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["header", "body", "endpoint", "principal"])
async def test_final_send_rejects_post_queue_mutation(connected, monkeypatch, tamper):
    guard = connected.client._approval_http
    original = guard.hook

    async def changed_before_final_check(request):
        if request.headers.get("mcp-method") == "events/poll":
            if tamper == "header":
                request.headers["mcp-param-tenant"] = "different"
            elif tamper == "principal":
                request.headers["authorization"] = "Bearer different"
            elif tamper == "endpoint":
                request.url = httpx.URL("https://fixture.test/different")
            else:
                body = json.loads(request.content)
                body["params"]["arguments"]["tenant"] = "different"
                request._content = json.dumps(body).encode()
        await original(request)

    # The exact one request hook is still the guard. This bounded wrapper
    # forces a mutation after queue admission, before its real final check.
    guard.hook = changed_before_final_check
    connected.http.event_hooks["request"] = [guard.hook]
    bound = connected.client.bind_events()
    before = len(connected.state.sent)
    with pytest.raises(ValueError):
        await bound.poll_events("changed", {"tenant": "original"}, None, 1, SCHEMA)
    assert len(connected.state.sent) == before
    assert bound.checkpoint_identity() is None


@pytest.mark.asyncio
async def test_concurrent_polls_keep_exact_per_rpc_metadata(connected):
    bound = connected.client.bind_events()
    await asyncio.gather(*(
        bound.poll_events(f"changed-{i}", {"tenant": f"tenant-{i}"}, None, 1, SCHEMA)
        for i in range(6)
    ))
    polls = [(r, b) for r, b in connected.state.sent if b["method"] == "events/poll"]
    assert len(polls) == 6
    for request, body in polls:
        assert request.headers["mcp-name"] == body["params"]["name"]
        assert request.headers["mcp-param-tenant"] == body["params"]["arguments"]["tenant"]
    assert not connected.client._events_http.pending


@pytest.fixture
def stdio_binding():
    """Fake only SDK invocation; retain ordinary captured connection checks."""
    calls = []

    async def reply(request, *args, **kwargs):
        calls.append(request)
        return {"events": [descriptor()], "cursor": "next"}

    session = SimpleNamespace(
        send_request=AsyncMock(side_effect=reply),
        discover_result=SimpleNamespace(
            capabilities=SimpleNamespace(extensions={EVENTS: {}}),
        ),
    )
    client = MCPClient("fixture", "inert", [], events_enabled=True)
    client.session = session
    client._state = ConnectionState.CONNECTED
    client._protocol_version = PROTOCOL
    client._events_negotiated = True
    client._approval_connection = ConnectionBinding(
        client, session, client._approval_configuration(),
        {"transport": "stdio", "protocol": PROTOCOL, "command": "inert"},
    )
    return SimpleNamespace(client=client, bound=client.bind_events(), calls=calls)


@pytest_asyncio.fixture(params=["http", "stdio"])
async def bound_events(request, connected, stdio_binding):
    if request.param == "stdio":
        return stdio_binding
    return SimpleNamespace(
        client=connected.client, bound=connected.client.bind_events(),
        calls=connected.state.sent,
    )


def owner_predicate(state, failure):
    async def async_result():
        pytest.fail("An async owner predicate must never run")

    class Awaitable:
        def __await__(self):
            pytest.fail("An owner result must never be awaited")
            yield

    def is_current():
        if state["current"]:
            return True
        if failure == "raise":
            raise RuntimeError("private-owner-reason")
        if failure == "cancelled":
            raise asyncio.CancelledError("private-owner-reason")
        if failure == "async":
            state["result"] = async_result()
            return state["result"]
        if failure == "awaitable":
            return Awaitable()
        return {"false": False, "none": None, "truthy": 1}[failure]

    return is_current


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "false", "none", "truthy", "raise", "cancelled", "async", "awaitable",
])
async def test_owner_veto_is_exact_latched_and_binding_local(bound_events, failure):
    base = bound_events.bound
    state = {"current": True}
    guarded = base.with_guard(owner_predicate(state, failure))
    assert guarded is not base
    assert guarded.session is base.session
    assert guarded.checkpoint_identity() == base.checkpoint_identity()
    state["current"] = False
    before = len(bound_events.calls)
    with pytest.raises(ValueError, match="owner") as error:
        guarded.check()
    assert "private-owner-reason" not in str(error.value)
    if failure == "async":
        assert inspect.getcoroutinestate(state["result"]) == inspect.CORO_CLOSED
    state["current"] = True
    for operation in (
        guarded.list_events(),
        guarded.poll_events("changed", {}, None, 1, SCHEMA),
    ):
        with pytest.raises(ValueError, match="owner"):
            await operation
    with pytest.raises(ValueError):
        guarded.with_guard(lambda: True)
    assert len(bound_events.calls) == before
    # A fresh host decision may use the original ordinary binding.
    assert (await base.list_events())["events"]
    assert (await base.with_guard(lambda: True).poll_events(
        "changed", {}, None, 1, SCHEMA
    ))["cursor"] == "next"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["check", "list", "poll"])
async def test_guard_is_consulted_before_each_invocation(bound_events, operation):
    state = {"current": True}
    guarded = bound_events.bound.with_guard(lambda: state["current"])
    before = len(bound_events.calls)
    state["current"] = False
    with pytest.raises(ValueError, match="owner"):
        if operation == "check":
            guarded.check()
        elif operation == "list":
            await guarded.list_events()
        else:
            await guarded.poll_events("changed", {}, None, 1, SCHEMA)
    assert len(bound_events.calls) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, False, True, 1])
async def test_with_guard_requires_predicate_not_a_static_grant(bound_events, invalid):
    with pytest.raises(TypeError, match="callable"):
        bound_events.bound.with_guard(invalid)
    with pytest.raises(ValueError, match="owner"):
        bound_events.bound.with_guard(lambda: False)
    assert bound_events.bound.check() is None


@pytest.mark.asyncio
async def test_nested_guards_only_narrow_and_share_ancestor_revocation(bound_events):
    base = bound_events.bound
    state = {"parent": True, "child": True}
    parent = base.with_guard(lambda: state["parent"])
    child = parent.with_guard(lambda: state["child"])
    sibling = parent.with_guard(lambda: True)
    assert child is not parent
    assert child.session is parent.session is base.session
    assert (await child.list_events())["events"]
    state["child"] = False
    with pytest.raises(ValueError):
        await child.list_events()
    assert (await parent.list_events())["events"]
    state["parent"] = False
    # A True descendant cannot replace/erase its ancestor's narrower grant.
    with pytest.raises(ValueError):
        await sibling.poll_events("changed", {}, None, 1, SCHEMA)
    state.update(parent=True, child=True)
    for binding in (parent, child, sibling):
        with pytest.raises(ValueError):
            binding.with_guard(lambda: True)
    assert (await base.list_events())["events"]


@pytest.mark.asyncio
async def test_with_guard_never_recaptures_a_replacement_session(bound_events):
    base = bound_events.bound
    guarded = base.with_guard(lambda: True)
    original = base.session
    bound_events.client.session = SimpleNamespace()
    for binding in (base, guarded):
        assert binding.session is original
        with pytest.raises(ValueError):
            binding.with_guard(lambda: True)
        with pytest.raises(ValueError):
            await binding.list_events()


@pytest.mark.asyncio
async def test_http_guard_keeps_original_session_even_if_profile_is_reassigned(connected):
    c = connected.client
    base = c.bind_events()
    original = base.session
    guarded = base.with_guard(lambda: True)
    replacement = SimpleNamespace(
        protocol_version=original.protocol_version,
        discover_result=original.discover_result,
    )
    try:
        c.session = c._events_http.session = replacement
        c._events_http.check()  # Equal discovery/configuration is not session identity.
        for binding in (base, guarded):
            with pytest.raises(ValueError):
                binding.with_guard(lambda: True)
            assert binding.session is original
    finally:
        c.session = c._events_http.session = original


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["queue", "before_auth"])
async def test_owner_revocation_before_queue_or_auth_never_reaches_http(
    connected, monkeypatch, stage,
):
    c = connected.client
    state = {"current": True}
    base = c.bind_events()
    guarded = base.with_guard(lambda: state["current"])
    guard = c._approval_http
    http_send = AsyncMock(wraps=connected.http.send)
    monkeypatch.setattr(connected.http, "send", http_send)
    if stage == "queue":
        original = guard.queued

        def revoke(message):
            if message.message.method == "events/poll":
                state["current"] = False
            return original(message)

        monkeypatch.setattr(guard, "queued", revoke)
    else:
        original = guard.transport.send

        async def revoke(request, **kwargs):
            if request.headers.get("mcp-method") == "events/poll":
                state["current"] = False
            return await original(request, **kwargs)

        monkeypatch.setattr(guard.transport, "send", revoke)
    before = len(connected.state.sent)
    with pytest.raises(ValueError):
        await guarded.poll_events("changed", {}, None, 1, SCHEMA)
    assert len(connected.state.sent) == before
    http_send.assert_not_awaited()  # No auth flow or underlying HTTP admission.
    assert c._events_http.active
    assert not c._events_http.pending
    with c.approval_scope(c.approval_binding(), "ordinary", {}):
        await c.call_tool("ordinary", {}, reconnect=False)
    assert (await base.list_events())["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["list", "poll"])
@pytest.mark.parametrize("failure", ["false", "raise", "cancelled", "async"])
async def test_owner_veto_at_final_send_after_queue_and_auth(
    connected, monkeypatch, method, failure,
):
    c = connected.client
    base = c.bind_events()
    state = {"current": True}
    guarded = base.with_guard(owner_predicate(state, failure))
    guard = c._approval_http
    entered, release = asyncio.Event(), asyncio.Event()
    original = guard.hook

    async def delayed_final_hook(request):
        if request.headers.get("mcp-method") == f"events/{method}":
            entered.set()
            await release.wait()
        await original(request)

    guard.hook = delayed_final_hook
    connected.http.event_hooks["request"] = [guard.hook]
    before = len(connected.state.sent)
    operation = (
        guarded.list_events() if method == "list" else
        guarded.poll_events("changed", {"tenant": "original"}, None, 1, SCHEMA)
    )
    task = asyncio.create_task(operation)
    await asyncio.wait_for(entered.wait(), 2)
    assert c._events_http.pending
    assert not task.done() and not task.cancelling()
    state["current"] = False
    release.set()
    with pytest.raises(ValueError, match="owner") as error:
        await asyncio.wait_for(task, 2)
    assert "private-owner-reason" not in str(error.value)
    assert len(connected.state.sent) == before  # Fake peer saw zero revoked sends.
    assert c._events_http.active
    assert not c._events_http.pending
    assert not guard.pending
    state["current"] = True
    with pytest.raises(ValueError):
        guarded.check()
    with c.approval_scope(c.approval_binding(), "ordinary", {}):
        await c.call_tool("ordinary", {}, reconnect=False)
    assert (await base.list_events())["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_error", [False, True])
async def test_inflight_owner_revocation_drops_http_result_or_error(connected, peer_error):
    state = {"current": True}
    base = connected.client.bind_events()
    guarded = base.with_guard(lambda: state["current"])
    entered, release = asyncio.Event(), asyncio.Event()
    connected.state.gate = entered, release
    connected.state.catalog = [descriptor("private-response")]
    if peer_error:
        connected.state.error = {"code": -32020, "message": "private-response"}
    before = len(connected.state.sent)
    task = asyncio.create_task(guarded.list_events())
    await asyncio.wait_for(entered.wait(), 2)
    state["current"] = False
    release.set()
    with pytest.raises(ValueError, match="owner") as error:
        await asyncio.wait_for(task, 2)
    assert "private-response" not in str(error.value)
    assert len(connected.state.sent) == before + 1  # Already sent, not retracted.
    assert connected.client._events_http.active
    assert not connected.client._events_http.pending
    connected.state.gate = None
    connected.state.error = None
    assert (await base.list_events())["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True])
async def test_owner_revocation_while_buffering_drops_http_bytes(connected, monkeypatch, sse):
    state = {"current": True}
    base = connected.client.bind_events()
    guarded = base.with_guard(lambda: state["current"])
    connected.state.sse = sse
    entered, release = asyncio.Event(), asyncio.Event()
    original = httpx.Response.aiter_bytes
    responses = []

    async def delayed_body(response, *args, **kwargs):
        async for chunk in original(response, *args, **kwargs):
            if response.request.headers.get("mcp-method") == "events/list":
                responses.append(response)
                entered.set()
                await release.wait()
            yield chunk

    monkeypatch.setattr(httpx.Response, "aiter_bytes", delayed_body)
    task = asyncio.create_task(guarded.list_events())
    await asyncio.wait_for(entered.wait(), 2)
    state["current"] = False
    release.set()
    with pytest.raises(ValueError, match="owner"):
        await asyncio.wait_for(task, 2)
    assert responses and all(response.is_closed for response in responses)
    assert connected.client._events_http.active
    assert not connected.client._events_http.pending
    assert (await base.list_events())["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("validation_error", [False, True])
async def test_http_owner_revocation_after_sdk_result_is_not_reported(
    connected, monkeypatch, validation_error,
):
    state = {"current": True}
    base = connected.client.bind_events()
    guarded = base.with_guard(lambda: state["current"])
    original = base.session.send_request

    async def revoke_after_result(*args, **kwargs):
        result = await original(*args, **kwargs)
        state["current"] = False
        if validation_error:
            raise ValueError("private-response")
        return result

    monkeypatch.setattr(base.session, "send_request", revoke_after_result)
    before = len(connected.state.sent)
    with pytest.raises(ValueError, match="owner") as error:
        await guarded.poll_events("changed", {}, None, 1, SCHEMA)
    assert "private-response" not in str(error.value)
    assert len(connected.state.sent) == before + 1  # Admitted while current.
    assert base.check() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_error", [False, True, "validation"])
async def test_stdio_owner_revocation_during_sdk_wait_drops_result_or_error(
    stdio_binding, peer_error,
):
    base = stdio_binding.bound
    state = {"current": True}
    guarded = base.with_guard(lambda: state["current"])
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        if peer_error == "validation":
            raise ValueError("private-response")
        if peer_error:
            raise MCP_ERROR_CLASS(-32000, "private-response")
        return {"events": [{"private-response": True}]}

    base.session.send_request.side_effect = delayed
    task = asyncio.create_task(guarded.list_events())
    await asyncio.wait_for(entered.wait(), 2)
    state["current"] = False
    release.set()
    with pytest.raises(ValueError, match="owner") as error:
        await asyncio.wait_for(task, 2)
    assert "private-response" not in str(error.value)
    base.session.send_request.assert_awaited_once()  # Stdio admission already happened.
    assert base.check() is None