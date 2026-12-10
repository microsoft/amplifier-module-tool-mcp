"""Shared SDK-backed connection. Host policy is injected; calls are never replayed."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass

import anyio
import httpx2
from mcp import Client, StdioServerParameters, types
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from pydantic import TypeAdapter

from .approval_binding import ConnectionBinding, bind, check, digest, require_current
from .diagnostics import private_diagnostics, protect_diagnostics
from .http_approval import ApprovalSendStream, HTTPApprovalGuard
from .results import bounded_result, wire
from .schema import validate, validate_schema

_TOOL_RESULT = TypeAdapter(types.CallToolResult | types.InputRequiredResult)
_SEND_GUARD = contextvars.ContextVar("mcp_dispatch_guard", default=None)
_METHODS = {
    "list_tools", "list_resources", "list_resource_templates", "list_prompts",
    "read_resource", "get_prompt", "call_tool", "complete",
}


class ConnectionClosed(ConnectionError):
    """Connection lost; any previously dispatched operation remains unreplayed."""


class InputRequired(RuntimeError):
    """The server requested input for which the host has no handler."""


class CatalogChanged(ValueError):
    """Discovery or host review must be refreshed before dispatch."""


@dataclass
class _Request:
    method: str
    args: tuple
    kwargs: dict
    future: asyncio.Future
    epoch: int | None
    guard: object
    context: contextvars.Context
    started: bool = False


class _ReadStream:
    def __init__(self, stream, owner):
        self.stream, self.owner = stream, owner

    def __getattr__(self, name):
        return getattr(self.stream, name)

    async def __aenter__(self):
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.stream.__aexit__(*args)

    async def receive(self):
        try:
            value = await self.stream.receive()
            if self.owner.incoming_guard:
                self.owner.incoming_guard(getattr(value, "message", value))
            return value
        except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError):
            self.owner.failure = ConnectionClosed("MCP transport closed; work was not replayed")
            self.owner.task.cancel()
            raise

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None


class _SendStream:
    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    async def __aenter__(self):
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.stream.__aexit__(*args)

    async def send(self, message):
        guard = _SEND_GUARD.get()
        if guard and getattr(message.message, "id", None) is not None:
            guard()
        await self.stream.send(message)

    def send_nowait(self, message):
        guard = _SEND_GUARD.get()
        if guard and getattr(message.message, "id", None) is not None:
            guard()
        self.stream.send_nowait(message)


class Connection:
    """Start one owned connection; await ``ready`` before requests.

    ``changed(connection, event)`` is async; events are ``catalog``/``closed``.
    ``before_request(client, method, args, kwargs)`` is async host policy.
    ``incoming_guard(raw_sdk_message)`` and ``dispatch_guard()`` are synchronous
    vetoes, not authority grants. HTTP hooks use the ordinary HTTPX async API.
    Configuration/secrets are copied. No credential storage or browser UI lives here.
    """

    def __init__(self, config, secrets=None, changed=None, auth=None, handshake_timeout=30,
                 *, extensions=(), request_hooks=(), response_hooks=(), before_request=None,
                 incoming_guard=None, catalog_ttl=300, inherit_environment=False,
                 max_result_bytes=1_000_000):
        self.config, self.secrets = copy.deepcopy(config), dict(secrets or {})
        self.changed, self.auth = changed, auth
        self.handshake_timeout = handshake_timeout
        self.extensions = tuple(extensions)
        self.request_hooks, self.response_hooks = tuple(request_hooks), tuple(response_hooks)
        self.before_request, self.incoming_guard = before_request, incoming_guard
        self.catalog_ttl, self.inherit_environment = catalog_ttl, inherit_environment
        self.max_result_bytes = max_result_bytes
        self.server_name = config.get("name", config.get("id", "mcp"))
        self.url = config.get("url")
        self.queue = asyncio.Queue(maxsize=64)
        self.ready = asyncio.get_running_loop().create_future()
        self.failure = self.client = None
        self.catalog_epoch = 0
        self.catalog_deadline = 0
        self._catalog = {}
        self._tools = {}
        self._catalog_lock = asyncio.Lock()
        self._observations = 0
        self._catalog_zero_ttl = False
        self._effective_environment = None
        self._authorization_context = None
        self._retired = False
        self._approval_http = self._approval_connection = None
        self._protocol_version = None
        self._get_session_id = None
        self.task = asyncio.create_task(self._run(), name=f"mcp-{self.server_name}")

    @property
    def observation_active(self):
        return self._observations > 0

    @property
    def session(self):
        return self.client.session if self.client is not None else None

    @property
    def is_connected(self):
        return self.client is not None and not self.task.done() and self.failure is None

    @property
    def protocol_version(self):
        return self._protocol_version

    def _approval_configuration(self):
        return {"config": self.config, "secrets": self.secrets,
                "inherit_environment": self.inherit_environment}

    def approval_binding(self):
        if self._approval_http:
            return self._approval_http.describe()
        if self._approval_connection:
            return self._approval_connection.describe(self._approval_configuration())
        raise ValueError("The MCP connection has no captured approval binding")

    def approval_scope(self, expected, tool_name, arguments, *, is_current=None):
        return bind(self, expected, tool_name, arguments, is_current=is_current)

    def retire(self):
        self._retired = True

    async def _catalog_changed(self):
        self.catalog_epoch += 1
        self._catalog.clear()
        self.catalog_deadline = 0
        if self.changed:
            await self.changed(self, "catalog")

    async def _message(self, message):
        data = wire(message) if hasattr(message, "model_dump") else {}
        if data.get("method") in {
            "notifications/tools/list_changed", "notifications/resources/list_changed",
            "notifications/prompts/list_changed",
        }:
            await self._catalog_changed()
        if isinstance(message, Exception):
            self.failure = message

    async def _observe_authorization(self, request):
        if str(request.url) != self.url:
            return
        context = digest([request.headers.get("authorization"), request.headers.get("cookie")])
        if self._authorization_context is not None and context != self._authorization_context:
            if self._catalog:
                await self._catalog_changed()
        self._authorization_context = context

    @asynccontextmanager
    async def _transport(self):
        async with AsyncExitStack() as stack:
            transport = self.config.get("transport", "stdio")
            if transport == "streamable-http":
                http = await stack.enter_async_context(httpx2.AsyncClient(
                    headers=self.secrets, auth=self.auth, trust_env=False,
                    timeout=httpx2.Timeout(30, read=None), follow_redirects=False,
                    event_hooks={"request": list(self.request_hooks),
                                 "response": list(self.response_hooks)}))
                self._approval_http = HTTPApprovalGuard(self, http)
                streams = await stack.enter_async_context(streamable_http_client(
                    self.url, http_client=self._approval_http.transport))
                read, write = streams[:2]
                self._get_session_id = streams[2] if len(streams) == 3 else None
                write = ApprovalSendStream(write, self._approval_http)
            elif transport == "stdio":
                # SDK's small platform allowlist preserves executable lookup and
                # HOME while excluding unrelated ambient tokens/secrets.
                env = (dict(os.environ) if self.inherit_environment
                       else get_default_environment()) | self.secrets
                self._effective_environment = env
                errlog = stack.enter_context(open(os.devnull, "w"))
                read, write = await stack.enter_async_context(stdio_client(
                    StdioServerParameters(command=self.config["command"],
                                          args=self.config.get("args", []), env=env,
                                          cwd=self.config.get("cwd")), errlog=errlog))
            else:
                raise ValueError("Use stdio or streamable-http transport")
            yield _ReadStream(read, self), _SendStream(write)

    async def _listen(self):
        from mcp.client.subscriptions import ListenNotSupportedError
        try:
            capabilities = wire(self.client.server_capabilities)
            flags = {key + "_list_changed": True for key in ("tools", "resources", "prompts")
                     if (capabilities.get(key) or {}).get("listChanged")}
            if not flags:
                return
            async with self.client.listen(**flags) as events:
                async for _ in events:
                    pass  # SDK tees notifications to _message.
            await self._catalog_changed()
        except ListenNotSupportedError:
            pass
        except Exception:
            await self._catalog_changed()

    async def _run(self):
        listener = current = operation = None
        protect_diagnostics()
        scope = private_diagnostics.set(True)
        try:
            async with AsyncExitStack() as stack:
                # Timeout the handshake, not the lifetime of the SDK cancel scope.
                async with asyncio.timeout(self.handshake_timeout):
                    client = await stack.enter_async_context(Client(
                        self._transport(), extensions=self.extensions,
                        message_handler=self._message, cache=None))
                self.client = client
                self._protocol_version = client.protocol_version
                if self._approval_http:
                    self._approval_http.session = client.session
                self._approval_connection = ConnectionBinding(
                    self, client.session, self._approval_configuration(),
                    {**self._approval_configuration(), "protocol": self.protocol_version,
                     "environment": self._effective_environment,
                     "cwd": self.config.get("cwd") or os.getcwd()})
                self.ready.set_result(bounded_result({
                    "protocolVersion": client.protocol_version,
                    "serverInfo": wire(client.server_info),
                    "capabilities": wire(client.server_capabilities),
                    "instructions": client.instructions or "",
                }, self.max_result_bytes))
                listener = asyncio.create_task(self._listen())
                while True:
                    current = await self.queue.get()
                    if current.future.cancelled():
                        continue
                    current.started = True
                    operation = asyncio.create_task(
                        self._invoke(current.method, current.args, current.kwargs,
                                     current.epoch, current.guard),
                        context=current.context)
                    try:
                        result = await operation
                        if not current.future.done():
                            current.future.set_result(result)
                    except Exception as exc:
                        if not current.future.done():
                            current.future.set_exception(exc)
                        if isinstance(exc, MCPError) and exc.code in {
                            types.CONNECTION_CLOSED, types.REQUEST_TIMEOUT,
                        }:
                            self.failure = exc
                            return
                    finally:
                        operation = None
                    current = None
        except BaseException as exc:
            self.failure = self.failure or exc
            if not self.ready.done():
                self.ready.set_exception(exc if isinstance(exc, Exception) else
                                         ConnectionClosed("MCP connection cancelled"))
        finally:
            if operation:
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
            if listener:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
            self.client = None
            self._approval_http = self._approval_connection = None
            pending = [current] if current else []
            while not self.queue.empty():
                pending.append(self.queue.get_nowait())
            for entry in pending:
                if not entry.future.done():
                    entry.future.set_exception(ConnectionClosed("MCP connection closed; work was not replayed"))
            if self.changed:
                await self.changed(self, "closed")
            private_diagnostics.reset(scope)

    def _check_dispatch(self, client, epoch, guard):
        if self._retired or not self.is_connected or client is not self.client:
            raise ConnectionClosed("MCP connection closed; work was not replayed")
        if epoch is not None and epoch != self.catalog_epoch:
            raise CatalogChanged("MCP catalog changed before dispatch")
        if guard:
            guard()

    async def _invoke(self, method, args, kwargs, epoch, guard):
        client = self.client
        if method not in _METHODS:
            raise ValueError("Unsupported MCP request method")
        self._check_dispatch(client, epoch, None)
        self._observations += int(guard is not None)
        token = private_diagnostics.set(True)
        send_token = None
        try:
            if self.before_request:
                await self.before_request(client, method, args, kwargs)
            if method == "call_tool":
                name = args[0] if args else kwargs["name"]
                arguments = args[1] if len(args) > 1 else kwargs.get("arguments", {})
                tool = self._tools.get(name)
                if tool is None:
                    raise CatalogChanged("Discover this MCP tool before invoking it")
                await validate(tool["inputSchema"], arguments)
                if time.monotonic() >= self.catalog_deadline or self.auth or self.request_hooks:
                    # Revalidate expired/uncacheable discovery for this call, not
                    # the operation. Changed schemas are never silently adopted.
                    original_catalog = copy.deepcopy(self._tools)
                    refreshed = await self._all("tools", refresh=True, _direct=True)
                    if {t["name"]: t for t in refreshed} != original_catalog:
                        await self._catalog_changed()
                        raise CatalogChanged("MCP tool definition changed; review discovery again")
                check(self, name, arguments)
                self._check_dispatch(client, epoch, guard)
                approval = check(self, name, arguments, consume=True)
                def before_send():
                    self._check_dispatch(client, epoch, guard)
                    if not self._catalog_zero_ttl and time.monotonic() >= self.catalog_deadline:
                        raise CatalogChanged("MCP catalog expired before dispatch")
                    if approval:
                        require_current(approval)
                        if self.approval_binding() != approval.binding:
                            raise ValueError("MCP approval changed before send")
                send_token = _SEND_GUARD.set(before_send)
                scope = (self._approval_http.call(name, arguments, approval)
                         if self._approval_http else nullcontext())
                if self._approval_http:
                    scope = self._approval_http.call(name, arguments, approval, before_send=before_send)
                # Public low-level SDK API: stamps protocol/parameter headers and
                # validates protocol shape, without Client.call_tool's relist/resend
                # or session.call_tool's unbounded output-schema validation.
                with scope:
                    result = await client.session.send_request(
                        types.CallToolRequest(params=types.CallToolRequestParams(
                            name=name, arguments=arguments, _meta=kwargs.get("meta"))),
                        _TOOL_RESULT,
                        request_read_timeout_seconds=kwargs.get("read_timeout_seconds"))
                if isinstance(result, types.InputRequiredResult):
                    raise InputRequired("MCP requires interactive input; this host has no handler")
                data = bounded_result(result, self.max_result_bytes)
                if not result.is_error and tool.get("outputSchema") is not None:
                    if "structuredContent" not in data:
                        raise ValueError("MCP tool omitted required structuredContent")
                    await validate(tool["outputSchema"], data["structuredContent"])
                return data
            self._check_dispatch(client, epoch, guard)
            send_token = _SEND_GUARD.set(lambda: self._check_dispatch(client, epoch, guard))
            if method.startswith("list_"):
                cursor = kwargs.get("cursor")
                result = await getattr(client.session, method)(
                    params=types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None)
            else:
                result = await getattr(client.session, method)(*args, **kwargs)
            return bounded_result(result, self.max_result_bytes)
        finally:
            if send_token is not None:
                _SEND_GUARD.reset(send_token)
            private_diagnostics.reset(token)
            self._observations -= int(guard is not None)

    async def request(self, method, *args, timeout=60, expected_epoch=None,
                      dispatch_guard=None, **kwargs):
        if self._retired or self.task.done() or self.failure:
            raise ConnectionClosed("MCP connection closed; reconnect explicitly")
        future = asyncio.get_running_loop().create_future()
        request = _Request(method, copy.deepcopy(args), copy.deepcopy(kwargs), future,
                           expected_epoch, dispatch_guard, contextvars.copy_context())
        try:
            self.queue.put_nowait(request)
        except asyncio.QueueFull:
            raise ValueError("MCP request queue is full") from None
        try:
            return await asyncio.wait_for(future, timeout)
        except (TimeoutError, asyncio.CancelledError):
            # A queued cancellation never reached the SDK; an active cancellation
            # closes the transport rather than risking reuse of unknown state.
            if request.started:
                await self.close()
            raise

    async def interrupt(self, name, arguments, *, timeout=30, expected_epoch=None,
                        dispatch_guard=None):
        """Explicit same-session concurrent call. The host authorizes its name."""
        try:
            async with asyncio.timeout(timeout):
                return await self._invoke("call_tool", (name, copy.deepcopy(arguments)), {},
                                          expected_epoch, dispatch_guard)
        except (TimeoutError, asyncio.CancelledError):
            await self.close()
            raise

    async def _all(self, kind, *, max_pages=20, max_items=500, max_bytes=1_000_000,
                   refresh=False, _direct=False):
        await asyncio.shield(self.ready)
        if wire(self.client.server_capabilities).get(kind) is None:
            if kind == "tools":
                self.catalog_deadline = float("inf")
            return []
        async with self._catalog_lock:
            cached = self._catalog.get(kind)
            if not refresh and not self.auth and not self.request_hooks and cached and time.monotonic() < cached[0]:
                return bounded_result(cached[1], max_bytes)
            epoch, items, seen, cursor = self.catalog_epoch, [], set(), None
            deadline = float("inf")
            for _ in range(max_pages):
                # Discovery can run while an invocation waits for catalog refresh;
                # never enqueue behind that invocation while holding this lock.
                page = await self._invoke("list_" + kind, (), {"cursor": cursor}, epoch, None)
                items.extend(page[kind])
                if len(items) > max_items:
                    raise ValueError("MCP catalog has too many items")
                bounded_result(items, max_bytes)
                ttl = page.get("ttlMs")
                if ttl is not None:
                    if type(ttl) not in (int, float) or ttl < 0:
                        raise ValueError("Invalid MCP catalog ttlMs")
                    deadline = min(deadline, time.monotonic() + ttl / 1000)
                else:
                    deadline = min(deadline, time.monotonic() + self.catalog_ttl)
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or cursor in seen:
                    raise ValueError("MCP catalog returned an invalid or repeated cursor")
                seen.add(cursor)
            else:
                raise ValueError("MCP catalog exceeded page limit")
            if epoch != self.catalog_epoch:
                raise CatalogChanged("MCP catalog changed during discovery")
            identity = "uri" if kind == "resources" else "name"
            names = [item.get(identity) for item in items]
            if any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
                raise ValueError("MCP catalog contains duplicate or invalid names")
            if kind == "tools":
                for item in items:
                    validate_schema(item["inputSchema"])
                    if item.get("outputSchema") is not None:
                        validate_schema(item["outputSchema"])
                self._tools = {item["name"]: copy.deepcopy(item) for item in items}
                self.catalog_deadline = deadline
                self._catalog_zero_ttl = deadline <= time.monotonic()
            self._catalog[kind] = (deadline, copy.deepcopy(items))
            return items

    async def all_tools(self, **limits):
        return await self._all("tools", **limits)

    async def all_resources(self, **limits):
        return await self._all("resources", **limits)

    async def all_prompts(self, **limits):
        return await self._all("prompts", **limits)

    async def close(self):
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)