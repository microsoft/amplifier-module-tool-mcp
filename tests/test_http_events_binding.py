"""Real SDK queue/serialization and finite HTTP transport, no network accounts."""

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from importlib.metadata import version
from types import SimpleNamespace

import mcp.client.streamable_http as sdk_http
import pytest
import pytest_asyncio

from amplifier_module_tool_mcp import streamable_http_client as product
from amplifier_module_tool_mcp.sdk_compat import MCPProtocolError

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