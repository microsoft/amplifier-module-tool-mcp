"""HTTP Skills: real SDK/loopback HTTP and finite forced-race regressions."""

import asyncio
import base64
import gzip
import hashlib
import json
from contextlib import asynccontextmanager
from importlib.metadata import version
from types import SimpleNamespace

import mcp.client.streamable_http as sdk_http
import pytest
from mcp.client.streamable_http import StreamableHTTPTransport

from amplifier_module_tool_mcp import streamable_http_client as product
from amplifier_module_tool_mcp.http_skills import (
    MAX_HTTP_JSON_BYTES,
    HTTPSkillsObserver,
)
from amplifier_module_tool_mcp.skills_provider import SKILLS

from .fixtures.stdio_skills import (
    BOUNDARY_FILE,
    BOUNDARY_TEXT,
    BOUNDARY_URI,
    METADATA_CASES,
    SKILL_BYTES,
    boundary_content,
    boundary_reply,
    check_metadata,
)

MODERN = int(version("mcp").split(".")[0]) >= 2
httpx = sdk_http.httpx2 if MODERN else sdk_http.httpx
modern_only = pytest.mark.skipif(not MODERN, reason="Skills needs SDK extensions")
pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(10)]
URI = "skill://demo/SKILL.md"
TEXT = "---\nname: demo\ndescription: Synthetic demo.\n---\n# Demo"
ENDPOINT = "https://skills.test/mcp?tenant=one"


def check_http_request(body, headers):
    check_metadata(body["params"])
    assert headers["mcp-method"] == body["method"]
    assert headers["mcp-protocol-version"] == "2026-07-28"
    assert {"application/json", "text/event-stream"} <= {
        value.strip() for value in headers["accept"].split(",")
    }
    if body["method"] in ("resources/read", "tools/call", "prompts/get"):
        value = headers["mcp-name"]
        if value.startswith("=?base64?") and value.endswith("?="):
            value = base64.b64decode(value[9:-2], validate=True).decode()
        key = "uri" if body["method"] == "resources/read" else "name"
        assert value == body["params"][key]
    else:
        assert "mcp-name" not in headers


def skill_entry():
    return {
        "uri": URI,
        "frontmatter": {"name": "demo", "description": "Synthetic demo."},
        "resources": [{
            "uri": URI, "size": len(TEXT.encode()),
            "digest": "sha256:" + hashlib.sha256(TEXT.encode()).hexdigest(),
        }],
    }


def envelope(body, *, legacy=False, extension_only=False, declarations=None):
    method = body.get("method")
    if "id" not in body:
        return None
    if method == "server/discover" and legacy:
        return {
            "jsonrpc": "2.0", "id": body["id"],
            "error": {"code": -32601, "message": "Use initialize"},
        }
    if extension_only and method in ("tools/list", "prompts/list"):
        return {
            "jsonrpc": "2.0", "id": body["id"],
            "error": {"code": -32601, "message": "Undeclared core capability"},
        }
    caps = {
        "resources": {},
        "extensions": {SKILLS: {}} if declarations is None else declarations,
    }
    if not extension_only:
        caps.update(tools={}, prompts={})
    if method == "server/discover":
        result = {"supportedVersions": ["2026-07-28"], "capabilities": caps}
    elif method == "initialize":
        result = {
            "protocolVersion": body["params"]["protocolVersion"],
            "capabilities": caps, "serverInfo": {"name": "fixture", "version": "1"},
        }
    elif method in ("tools/list", "resources/list", "prompts/list"):
        result = {method.split("/")[0]: []}
    elif method == "skills/list":
        result = {"skills": [skill_entry()], "nextCursor": "next"}
    elif method == "skills/get":
        result = {"skill": skill_entry()}
    elif method == "resources/read":
        result = {"contents": [{"uri": body["params"]["uri"], "mimeType": "text/markdown", "text": TEXT}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "ordinary"}], "isError": False}
    else:
        raise AssertionError(f"Unexpected method {method}")
    if not legacy:
        result.update(resultType="complete", cacheScope="private", ttlMs=0)
    return {"jsonrpc": "2.0", "id": body["id"], "result": result}


def advertised(body):
    params = body.get("params", {})
    caps = params.get("_meta", {}).get("io.modelcontextprotocol/clientCapabilities", {})
    return caps.get("extensions", {})


@pytest.fixture
def connection(monkeypatch):
    observers = []
    original_init = HTTPSkillsObserver.__init__

    def record_init(observer, *args):
        observers.append(observer)
        original_init(observer, *args)

    monkeypatch.setattr(HTTPSkillsObserver, "__init__", record_init)

    @asynccontextmanager
    async def connect(
        *, offer=True, endpoint=ENDPOINT, legacy=False, extension_only=False,
        declarations=None, setup=None, change_method=None, change=None,
        discovery="all", headers=None,
    ):
        state = SimpleNamespace(calls=[], change_method=change_method, change=change)
        state.observers = observers
        configured_headers = {"authorization": "Bearer static-fixture", **(headers or {})}

        async def peer(request):
            if request.method != "POST":
                return httpx.Response(405)
            body = json.loads(request.content)
            if not legacy and MODERN and "_meta" in body.get("params", {}):
                check_http_request(body, request.headers)
            state.calls.append((str(request.url), body, dict(request.headers)))
            response = envelope(
                body, legacy=legacy, extension_only=extension_only,
                declarations=declarations,
            )
            if response is None:
                return httpx.Response(202)
            headers = {}
            if body["method"] == state.change_method:
                if state.change == "redirect" and request.url.path == "/mcp":
                    return httpx.Response(307, headers={"location": "/target?tenant=one"})
                if state.change == "cookie":
                    headers["set-cookie"] = "principal=changed; Path=/"
                elif state.change == "session":
                    headers["mcp-session-id"] = "dynamic-session"
                elif state.change == "challenge":
                    headers["www-authenticate"] = 'Bearer realm="private"'
                elif state.change == "sse":
                    return httpx.Response(
                        200, headers={"content-type": "text/event-stream"},
                        content=f"data: {json.dumps(response)}\n\n".encode(),
                    )
                elif callable(state.change):
                    replacement = await state.change(request, response)
                    if replacement is not None:
                        return replacement
            return httpx.Response(200, json=response, headers=headers)

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(peer), timeout=2, follow_redirects=True,
            headers=configured_headers,
        )
        state.http = http
        if setup is not None:
            setup(http)
        state.initial_response_hooks = list(http.event_hooks["response"])
        factories = []

        def factory(**kwargs):
            factories.append(kwargs)
            return http

        monkeypatch.setattr(product, "create_mcp_http_client", factory)
        client = product.MCPStreamableHTTPClient(
            "fixture", endpoint, headers=configured_headers,
            offer_skills=offer, read_timeout_seconds=2, discovery=discovery,
        )
        state.client = client
        try:
            await asyncio.wait_for(client.connect(), 3)
            yield state
        finally:
            await asyncio.wait_for(client.disconnect(), 3)
            assert client._skills is None
            assert client.session is None
            assert len(factories) == 1  # No extra connection for Skills.
    return connect


@asynccontextmanager
async def real_connection(discovery="all", responder=None):
    calls, writers = [], set()
    wire_sizes = []
    failures = []

    async def serve(reader, writer):
        writers.add(writer)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("latin1").split("\r\n")
                headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
                body = json.loads(await reader.readexactly(int(headers["Content-Length"])))
                headers = {k.lower(): v for k, v in headers.items()}
                check_http_request(body, headers)
                calls.append((lines[0], body, headers))
                response = envelope(body, extension_only=True)
                if responder is not None:
                    responder(body, response)
                reply = json.dumps(response).encode()
                wire_sizes.append((body["method"], len(reply)))
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(reply)}\r\n\r\n".encode() + reply
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:  # noqa: BLE001 -- surface server-task failures in the test.
            failures.append(exc)
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = product.MCPStreamableHTTPClient(
        "local", f"http://127.0.0.1:{port}/mcp?tenant=one",
        headers={"Authorization": "Bearer static-fixture"}, offer_skills=True,
        read_timeout_seconds=30, discovery=discovery,
    )
    try:
        await client.connect()
        yield client, calls, wire_sizes
    finally:
        await client.disconnect()
        server.close()
        await server.wait_closed()
        for writer in list(writers):
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in list(writers)))
    assert not failures


@modern_only
@pytest.mark.parametrize("discovery", ["all", "tools"])
async def test_real_loopback_extension_only_happy_path(discovery):
    async with real_connection(discovery) as (client, calls, _):
        assert client.tools == client.prompts == []
        handle = client._skills
        assert handle is not None and handle._current()
        assert (await handle.list_page())["skills"][0]["uri"] == URI
        assert (await handle.list_page("next"))["nextCursor"] == "next"
        assert (await handle.get(URI))["skill"] == skill_entry()
        assert (await handle.read(URI))["contents"][0]["text"] == TEXT
        assert not client._approval_http.skills.pending
        assert client.approval_binding()["httpSendAuthorization"] == 1
        expected = ["server/discover"]
        if discovery == "all":
            expected.append("resources/list")
        assert [body["method"] for _, body, _ in calls] == expected + [
            "skills/list", "skills/list", "skills/get", "resources/read",
        ]
        assert calls[-3][1]["params"]["cursor"] == "next"
        assert all(advertised(body) == {SKILLS: {}} for _, body, _ in calls)
        assert all(headers["authorization"] == "Bearer static-fixture" for _, _, headers in calls)
        assert all(line == "POST /mcp?tenant=one HTTP/1.1" for line, _, _ in calls)
    assert client._skills is None
    assert not handle._current()


@modern_only
@pytest.mark.timeout(60)
@pytest.mark.parametrize("mode", ["text", "blob"])
async def test_real_http_full_16mib_512_file_unlisted_skill(mode):
    """Real socket + SDK, including worst-case six-byte JSON text escapes."""
    def respond(body, response):
        if body["method"] in ("skills/list", "skills/get", "resources/read"):
            response["result"] = {
                "resultType": "complete", "ttlMs": 0, "cacheScope": "private",
                **boundary_reply(body["method"], body["params"], mode),
            }

    async with real_connection(responder=respond) as (client, calls, wire_sizes):
        handle = client._skills
        assert (await handle.list_page())["skills"] == []
        entry = (await handle.get(BOUNDARY_URI))["skill"]
        assert len(entry["resources"]) == 512
        assert sum(item["size"] for item in entry["resources"]) == SKILL_BYTES
        assert (await handle.read(BOUNDARY_URI))["contents"][0]["text"] == BOUNDARY_TEXT
        result = await handle.read(BOUNDARY_FILE)
        content = result["contents"][0]
        raw = (
            base64.b64decode(content["blob"], validate=True) if mode == "blob"
            else content["text"].encode()
        )
        expected = next(item for item in entry["resources"] if item["uri"] == BOUNDARY_FILE)
        assert len(raw) == expected["size"] == len(boundary_content(mode))
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == expected["digest"]
        assert wire_sizes[-1][1] > len(raw) * (6 if mode == "text" else 4 / 3)
        assert (await handle.read("fixture://docs/unlisted/empty-509"))["contents"][0]["text"] == ""
        assert handle._current() and not client._approval_http.skills.pending
        assert all("mcp-session-id" not in headers for _, _, headers in calls)
        assert all(headers["accept-encoding"] == "identity" for _, _, headers in calls[-4:])


@modern_only
@pytest.mark.parametrize("method,mutation", METADATA_CASES)
async def test_http_requires_complete_typed_cache_metadata(connection, method, mutation):
    async def replace(request, response):
        if mutation.get("delete"):
            response["result"].pop(mutation["field"], None)
        else:
            response["result"][mutation["field"]] = mutation["value"]
        return httpx.Response(200, json=response)

    async with connection(change_method=method, change=replace) as state:
        handle = state.client._skills
        invoke = {
            "skills/list": handle.list_page,
            "skills/get": lambda: handle.get(URI),
            "resources/read": lambda: handle.read(URI),
        }[method]
        with pytest.raises(ValueError, match="MCP Skills"):
            await invoke()
        assert handle._current()
        await state.client.call_tool("ordinary", {})


@modern_only
async def test_real_http_read_name_header_encodes_non_ascii_uri():
    uri = "fixture://docs/résumé/SKILL.md"
    async with real_connection() as (client, calls, _):
        assert (await client._skills.read(uri))["contents"][0]["uri"] == uri
        assert calls[-1][2]["mcp-name"] == (
            "=?base64?" + base64.b64encode(uri.encode()).decode() + "?="
        )


@modern_only
async def test_http_read_wire_ceiling_is_finite_before_sdk_dispatch(connection):
    from amplifier_module_tool_mcp.skills_provider import MAX_READ_JSON_BYTES

    class Oversized(httpx.AsyncByteStream):
        yielded = 0
        closed = False

        async def __aiter__(self):
            while self.yielded <= MAX_READ_JSON_BYTES:
                self.yielded += 64 * 1024
                yield b" " * (64 * 1024)

        async def aclose(self):
            self.closed = True

    stream = Oversized()

    async def replace(request, response):
        return httpx.Response(
            200, headers={"content-type": "application/json"}, stream=stream,
        )

    async with connection(change_method="resources/read", change=replace) as state:
        with pytest.raises(ValueError, match="MCP Skills"):
            await state.client._skills.read(URI)
        assert stream.closed
        assert stream.yielded == MAX_READ_JSON_BYTES + 64 * 1024
        assert not state.client._skills._current()
        await state.client.call_tool("ordinary", {})


async def test_default_and_legacy_paths_keep_ordinary_discovery(connection):
    for offer, legacy in [(False, False), (True, True)]:
        async with connection(offer=offer, legacy=legacy or not MODERN) as state:
            assert state.client._skills is None
            assert state.client._approval_http.skills is None
            assert state.http.event_hooks["response"] == state.initial_response_hooks
            if not MODERN or not offer:
                assert not state.observers
            methods = [body["method"] for _, body, _ in state.calls]
            assert {"tools/list", "resources/list", "prompts/list"} <= set(methods)
            if not offer:
                assert all(SKILLS not in advertised(body) for _, body, _ in state.calls)
            await state.client.call_tool("ordinary", {})


@modern_only
async def test_server_without_skills_keeps_discovery(connection):
    async with connection(declarations={}) as state:
        assert state.client._skills is None
        assert state.client._approval_http.skills is None
        assert state.http.event_hooks["response"] == []
        assert "tools/list" in [body["method"] for _, body, _ in state.calls]


@modern_only
async def test_cached_adoption_without_observed_discover_does_not_offer(connection, monkeypatch):
    from mcp import types

    async def adopt_only(session, **kwargs):
        raw = envelope({"id": 0, "method": "server/discover"})["result"]
        session.adopt(types.DiscoverResult.model_validate(raw))
        return session.protocol_version

    monkeypatch.setattr(product, "negotiate", adopt_only)
    async with connection() as state:
        assert state.client._skills is None
        assert state.client._approval_http.skills is None
        assert "server/discover" not in [body["method"] for _, body, _ in state.calls]
        await state.client.call_tool("ordinary", {})


class DynamicAuth(httpx.Auth):
    def auth_flow(self, request):
        request.headers["authorization"] = "Bearer dynamic"
        yield request


@modern_only
@pytest.mark.parametrize("mode", [
    "cleartext", "localhost", "userinfo", "auth", "cookies", "cookie-header",
    "request-hook", "response-hook", "params", "session-header",
])
async def test_static_prerequisites_decline_without_restricting_ordinary(connection, mode):
    async def hook(message):
        pass

    endpoint = {
        "cleartext": "http://skills.test/mcp",
        "localhost": "http://localhost/mcp",
        "userinfo": "https://user:password@skills.test/mcp",
    }.get(mode, ENDPOINT)

    def setup(http):
        if mode == "auth":
            http.auth = DynamicAuth()
        elif mode == "cookies":
            http.cookies.set("authority", "initial")
        elif mode == "cookie-header":
            http.headers["cookie"] = "authority=initial"
        elif mode == "session-header":
            http.headers["mcp-session-id"] = "initial"
        elif mode == "request-hook":
            http.event_hooks["request"].append(hook)
        elif mode == "response-hook":
            http.event_hooks["response"].append(hook)
        elif mode == "params":
            http.params = {"tenant": "other"}

    async with connection(endpoint=endpoint, setup=setup) as state:
        assert state.client._skills is None
        assert not state.observers
        assert state.client._approval_http.skills is None
        assert state.http.event_hooks["response"] == state.initial_response_hooks
        assert all(SKILLS not in advertised(body) for _, body, _ in state.calls)
        await state.client.call_tool("ordinary", {})


@modern_only
@pytest.mark.parametrize("method", ["server/discover", "resources/list"])
@pytest.mark.parametrize("change", ["redirect", "cookie", "session", "challenge", "sse"])
@pytest.mark.parametrize("extension_only", [False, True])
async def test_observe_negotiation_and_discovery_without_restricting_them(
    connection, method, change, extension_only,
):
    async with connection(
        change_method=method, change=change, extension_only=extension_only,
    ) as state:
        assert state.client._skills is None
        assert state.client._approval_http.skills is None
        assert state.http.event_hooks["response"] == []
        assert (await state.client.read_resource(URI)).contents[0].text == TEXT
        if extension_only:
            assert not any(
                body["method"] in ("tools/list", "prompts/list")
                for _, body, _ in state.calls
            )
        if change == "redirect":
            assert any("/target" in url for url, _, _ in state.calls)


@modern_only
@pytest.mark.parametrize("method", ["skills/list", "skills/get", "resources/read"])
@pytest.mark.parametrize("change", ["redirect", "cookie", "session", "challenge", "sse"])
async def test_unsupported_skills_response_refuses_only_skills(connection, method, change):
    async with connection(change_method=method, change=change) as state:
        handle = state.client._skills
        invoke = {
            "skills/list": handle.list_page,
            "skills/get": lambda: handle.get(URI),
            "resources/read": lambda: handle.read(URI),
        }[method]
        with pytest.raises(ValueError, match="MCP Skills"):
            await invoke()
        assert not handle._current()
        assert not state.client._approval_http.skills.pending
        if change == "redirect":
            assert not any("/target" in url for url, _, _ in state.calls)
        await state.client.call_tool("ordinary", {})


@modern_only
async def test_ordinary_cookie_response_invalidates_but_does_not_block_io(connection):
    async with connection(change_method="resources/read", change="cookie") as state:
        handle = state.client._skills
        result = await state.client.read_resource(URI)
        assert result.contents[0].text == TEXT
        assert not handle._current()
        state.http.cookies.clear()
        assert not handle._current()  # Restoring values cannot revive authority.
        await state.client.call_tool("ordinary", {})


@modern_only
@pytest.mark.parametrize("drift", [
    "headers", "cookies", "auth", "endpoint", "session", "protocol", "offer",
    "handle-revoked", "handle-replaced",
])
async def test_in_flight_queue_drift_never_dispatches_skills(connection, monkeypatch, drift):
    entered, release = asyncio.Event(), asyncio.Event()
    original = StreamableHTTPTransport._handle_post_request

    async def paused(self, ctx):
        if ctx.session_message.message.method == "skills/get":
            entered.set()
            await release.wait()
        return await original(self, ctx)

    monkeypatch.setattr(StreamableHTTPTransport, "_handle_post_request", paused)
    async with connection() as state:
        client, handle = state.client, state.client._skills
        old_session, old_protocol = client.session, client._protocol_version
        task = asyncio.create_task(handle.get(URI))
        await asyncio.wait_for(entered.wait(), 2)
        assert client._approval_http.skills.pending
        if drift == "headers":
            state.http.headers["authorization"] = "Bearer changed"
        elif drift == "cookies":
            state.http.cookies.set("authority", "changed")
        elif drift == "auth":
            state.http.auth = DynamicAuth()
        elif drift == "endpoint":
            client.url = "https://other.test/mcp"
        elif drift == "session":
            client.session = object()
        elif drift == "protocol":
            client._protocol_version = "changed"
        elif drift == "offer":
            client.offer_skills = False
        elif drift == "handle-revoked":
            handle._revoke()
        else:
            client._skills = object()
        release.set()
        with pytest.raises(ValueError, match="MCP Skills"):
            await asyncio.wait_for(task, 2)
        assert "skills/get" not in [body["method"] for _, body, _ in state.calls]
        assert not client._approval_http.skills.pending
        client.session, client._protocol_version = old_session, old_protocol
        await client.call_tool("ordinary", {})


@modern_only
@pytest.mark.parametrize("change", ["header", "body", "url"])
async def test_actual_final_send_is_checked_not_just_session_identity(connection, change):
    async with connection() as state:
        guard = state.client._approval_http
        original = guard.hook

        async def mutate_at_final_hook(request):
            if json.loads(request.content).get("method") == "skills/get":
                if change == "header":
                    request.headers["authorization"] = "Bearer changed"
                elif change == "body":
                    body = json.loads(request.content)
                    body["params"]["uri"] = "skill://other/SKILL.md"
                    request._content = json.dumps(body).encode()
                else:
                    request.url = httpx.URL("https://other.test/mcp")
            await original(request)

        # Replace, do not append: this is still the one final guard hook.
        guard.hook = mutate_at_final_hook
        state.http.event_hooks["request"] = [guard.hook]
        with pytest.raises(ValueError, match="MCP Skills"):
            await state.client._skills.get(URI)
        assert "skills/get" not in [body["method"] for _, body, _ in state.calls]
        await state.client.call_tool("ordinary", {})


@modern_only
@pytest.mark.parametrize("error", [False, True])
async def test_in_flight_response_drift_discards_success_and_error(connection, error):
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(request, response):
        entered.set()
        await release.wait()
        if error:
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": response["id"],
                "error": {"code": -32000, "message": "private-response-secret"},
            })

    async with connection(change_method="skills/get", change=delayed) as state:
        handle = state.client._skills
        task = asyncio.create_task(handle.get(URI))
        await asyncio.wait_for(entered.wait(), 2)
        state.http.headers["authorization"] = "Bearer private-drift-secret"
        release.set()
        with pytest.raises(ValueError, match="MCP Skills") as failure:
            await asyncio.wait_for(task, 2)
        assert "private-" not in str(failure.value)
        assert not handle._current()
        await state.client.call_tool("ordinary", {})


@modern_only
async def test_body_wait_and_concurrent_ordinary_authority_change(connection):
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await release.wait()
            yield self.body

    async def stream_body(request, response):
        stream = DelayedBody()
        stream.body = json.dumps(response).encode()
        return httpx.Response(
            200, headers={"content-type": "application/json"}, stream=stream,
        )

    async with connection(change_method="skills/get", change=stream_body) as state:
        handle = state.client._skills
        task = asyncio.create_task(handle.get(URI))
        await asyncio.wait_for(entered.wait(), 2)
        # The Skills headers already passed; authority changes while its body waits.
        state.change_method, state.change = "resources/read", "cookie"
        assert (await state.client.read_resource(URI)).contents[0].text == TEXT
        state.http.cookies.clear()
        release.set()
        with pytest.raises(ValueError, match="MCP Skills"):
            await asyncio.wait_for(task, 2)
        assert not handle._current()
        assert not state.client._approval_http.skills.pending


@modern_only
async def test_concurrent_skills_and_ordinary_reads_remain_separate(connection):
    async with connection() as state:
        handle = state.client._skills
        results = await asyncio.gather(
            handle.get(URI), handle.read(URI), state.client.read_resource(URI),
        )
        assert results[0]["skill"]["uri"] == URI
        assert results[1]["contents"][0]["text"] == TEXT
        assert results[2].contents[0].text == TEXT
        assert handle._current()
        assert not state.client._approval_http.skills.pending


@modern_only
@pytest.mark.parametrize("method", ["skills/get", "resources/read"])
async def test_cancellation_withdraws_queued_send(connection, monkeypatch, method):
    entered, release = asyncio.Event(), asyncio.Event()
    original = StreamableHTTPTransport._handle_post_request

    async def paused(self, ctx):
        if ctx.session_message.message.method == method:
            entered.set()
            await release.wait()
        return await original(self, ctx)

    monkeypatch.setattr(StreamableHTTPTransport, "_handle_post_request", paused)
    async with connection() as state:
        handle = state.client._skills
        invoke = handle.get if method == "skills/get" else handle.read
        task = asyncio.create_task(invoke(URI))
        await asyncio.wait_for(entered.wait(), 2)
        observer = state.client._approval_http.skills
        request_id = next(iter(observer.pending))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not observer.pending
        assert request_id in observer.withdrawn
        release.set()
        await state.client.call_tool("ordinary", {})
        # Model a late dispatch of the already-withdrawn queue item, including
        # a resource read whose method alone cannot distinguish it from normal I/O.
        request = state.http.build_request(
            "POST", ENDPOINT, json={
                "jsonrpc": "2.0", "id": request_id, "method": method,
                "params": {"uri": URI},
            },
        )
        response = await state.client._approval_http.transport.send(request)
        assert response.extensions["mcp.local_approval_refusal"]
        assert method not in [body["method"] for _, body, _ in state.calls]
        # A new ordinary read is not confused with the withdrawn Skills read.
        assert (await state.client.read_resource(URI)).contents[0].text == TEXT


@modern_only
async def test_configured_static_cookie_is_bound_and_set_cookie_still_disqualifies(connection):
    async with connection(headers={"Cookie": "tenant=one; authority=static"}) as state:
        handle = state.client._skills
        assert (await handle.get(URI))["skill"]["uri"] == URI
        assert state.calls[-1][2]["cookie"] == "tenant=one; authority=static"
        state.http.headers["cookie"] = "tenant=other"
        assert not handle._current()
        state.http.headers["cookie"] = "tenant=one; authority=static"
        assert not handle._current()
        await state.client.call_tool("ordinary", {})
    async with connection(
        headers={"Cookie": "tenant=one"}, change_method="skills/get", change="cookie",
    ) as state:
        with pytest.raises(ValueError, match="MCP Skills"):
            await state.client._skills.get(URI)
        await state.client.call_tool("ordinary", {})


class ChunkedBody(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body, self.yielded, self.closed = body, 0, False

    async def __aiter__(self):
        for start in range(0, len(self.body), 64 * 1024):
            chunk = self.body[start:start + 64 * 1024]
            self.yielded += len(chunk)
            yield chunk

    async def aclose(self):
        self.closed = True


@modern_only
@pytest.mark.parametrize("mode", [
    "exact", "over", "lying-small", "lying-large", "compressed",
    "wrong-id", "wrong-id-type", "wrong-error-id", "malformed", "body-drift",
])
async def test_only_bounded_correlated_current_skills_reaches_sdk(connection, monkeypatch, mode):
    delivered, source = [], {}
    original = StreamableHTTPTransport._handle_json_response

    async def record_dispatch(self, response, *args, **kwargs):
        delivered.append(json.loads(await response.aread()))
        return await original(self, response, *args, **kwargs)

    monkeypatch.setattr(StreamableHTTPTransport, "_handle_json_response", record_dispatch)

    async def replacement(request, response):
        response["result"]["private-marker"] = True
        if mode in ("wrong-id", "wrong-error-id"):
            response["id"] += 1
        elif mode == "wrong-id-type":
            response["id"] = str(response["id"])
        if mode == "wrong-error-id":
            response.pop("result")
            response["error"] = {"code": -32000, "message": "private-marker"}
        raw = json.dumps(response).encode()
        headers = {"content-type": "application/json"}
        if mode in ("exact", "over", "lying-small"):
            raw += b" " * (MAX_HTTP_JSON_BYTES - len(raw))
            if mode != "exact":
                raw += b" " * (128 * 1024)
        if mode == "lying-small":
            headers["content-length"] = "10"
        elif mode == "lying-large":
            headers["content-length"] = str(MAX_HTTP_JSON_BYTES + 1)
        elif mode == "compressed":
            raw = gzip.compress(raw)
            headers["content-encoding"] = "gzip"
        elif mode == "malformed":
            raw = b'{"private-marker":'
        stream = ChunkedBody(raw)
        if mode == "body-drift":
            class DriftingBody(ChunkedBody):
                async def __aiter__(self):
                    yield self.body
                    state.client.retire()
            stream = DriftingBody(raw)
        source["stream"] = stream
        return httpx.Response(200, headers=headers, stream=stream)

    async with connection(change_method="skills/get", change=replacement) as state:
        original_encoding = state.http.headers["accept-encoding"]
        handle = state.client._skills
        if mode in ("exact", "lying-large"):
            assert (await handle.get(URI))["private-marker"]
            assert any("private-marker" in item.get("result", {}) for item in delivered)
            assert handle._current()
        else:
            with pytest.raises(ValueError, match="MCP Skills") as failure:
                await asyncio.wait_for(handle.get(URI), 2)
            assert "private-marker" not in str(failure.value)
            assert all("private-marker" not in json.dumps(item) for item in delivered)
            assert not handle._current()
        stream = source["stream"]
        assert stream.closed
        if mode in ("over", "lying-small"):
            assert stream.yielded <= MAX_HTTP_JSON_BYTES + 64 * 1024
        elif mode == "compressed":
            assert stream.yielded == 0
        assert not state.client._approval_http.skills.pending
        assert state.calls[-1][2]["accept-encoding"] == "identity"
        assert state.http.headers["accept-encoding"] == original_encoding
        if mode != "body-drift":
            await state.client.call_tool("ordinary", {})
            assert state.calls[-1][2]["accept-encoding"] == original_encoding


@modern_only
@pytest.mark.parametrize("compressed", [False, True])
async def test_ordinary_response_stays_same_unconsumed_and_uncapped(connection, compressed):
    source = {}

    async def replacement(request, response):
        raw = json.dumps(response).encode() + b" " * MAX_HTTP_JSON_BYTES
        headers = {"content-type": "application/json"}
        if compressed:
            raw = gzip.compress(raw)
            headers["content-encoding"] = "gzip"
        source["stream"] = ChunkedBody(raw)
        source["response"] = httpx.Response(200, headers=headers, stream=source["stream"])
        return source["response"]

    async with connection(change_method="resources/read", change=replacement) as state:
        request = state.http.build_request("POST", ENDPOINT, json={
            "jsonrpc": "2.0", "id": "ordinary", "method": "resources/read",
            "params": {"uri": URI},
        })
        response = await state.client._approval_http.transport.send(request, stream=True)
        assert response is source["response"]
        assert not response.is_stream_consumed
        assert source["stream"].yielded == 0
        assert len(await response.aread()) > MAX_HTTP_JSON_BYTES
        assert state.calls[-1][2]["accept-encoding"] == state.http.headers["accept-encoding"]
        assert state.client._skills._current()
        await response.aclose()