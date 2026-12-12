"""Shared SDK-backed connection. Host policy is injected; calls are never replayed."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import os
import inspect
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace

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
from .interaction import InteractionConnection, InteractionHandlers
from .skills_transport import SkillsConnection
from .tasks import TasksConnection, TasksExtension, CreateTaskResult, TASKS
from .subscriptions import SubscriptionConnection
from .events import EventsConnection

_TOOL_RESULT = TypeAdapter(types.CallToolResult | types.InputRequiredResult)
_TASK_TOOL_RESULT = TypeAdapter(types.CallToolResult | types.InputRequiredResult | CreateTaskResult)
_SEND_GUARD = contextvars.ContextVar("mcp_dispatch_guard", default=None)
_REQUEST_CAPABILITIES = contextvars.ContextVar("mcp_request_capabilities", default=None)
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
            self.owner._route_incoming(value, sender_context=getattr(self.stream, "last_context", None))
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
    def __init__(self, stream, owner=None):
        self.stream, self.owner = stream, owner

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
        if self.owner:
            if self.owner.config.get("transport", "stdio") == "stdio":
                await self.owner._resource_dispatch(message.message)
                if guard and getattr(message.message, "id", None) is not None:
                    guard()
            self.owner._route_outgoing(message)
            message = self.owner._event_headers(message)
        await self.stream.send(self._capabilities(message))

    def send_nowait(self, message):
        guard = _SEND_GUARD.get()
        if guard and getattr(message.message, "id", None) is not None:
            guard()
        if self.owner:
            if (self.owner.resource_guard is not None and
                    getattr(message.message, "method", None) in ("resources/read", "resources/directory/read")):
                raise ValueError("Resource authorization requires asynchronous dispatch")
            self.owner._route_outgoing(message)
            message = self.owner._event_headers(message)
        self.stream.send_nowait(self._capabilities(message))

    @staticmethod
    def _capabilities(message):
        # SDK 2.3 stamps a connection-wide snapshot. The transport adapter
        # narrows only this typed outgoing request, never shared session state.
        # SDK still owns IDs, framing, protocol/version/name headers and parsing.
        profile = _REQUEST_CAPABILITIES.get()
        rpc = message.message
        if profile is None or not isinstance(rpc, types.JSONRPCRequest):
            return message
        params = copy.deepcopy(rpc.params or {})
        meta = params.get("_meta", {})
        key = "io.modelcontextprotocol/clientCapabilities"
        if key not in meta:  # Legacy negotiated wire: no modern metadata.
            return message
        caps = dict(meta[key])
        for name in ("elicitation", "sampling", "roots"):
            caps.pop(name, None)
        extensions = dict(caps.get("extensions") or {})
        extensions.pop(TASKS, None)
        extensions.update(profile.get("extensions") or {})
        caps.pop("extensions", None)
        if extensions:
            caps["extensions"] = extensions
        caps.update({k: v for k, v in profile.items() if k != "extensions"})
        meta[key] = caps
        return replace(message, message=rpc.model_copy(update={"params": params}))


class Connection(InteractionConnection, SkillsConnection, TasksConnection, SubscriptionConnection, EventsConnection):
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
                 max_result_bytes=1_000_000, interaction_handlers=None, resource_guard=None):
        self.config, self.secrets = copy.deepcopy(config), dict(secrets or {})
        self.changed, self.auth = changed, auth
        self.handshake_timeout = handshake_timeout
        self.extensions = tuple(extensions)
        self.request_hooks, self.response_hooks = tuple(request_hooks), tuple(response_hooks)
        self.before_request, self.incoming_guard = before_request, incoming_guard
        self.catalog_ttl, self.inherit_environment = catalog_ttl, inherit_environment
        self.max_result_bytes = max_result_bytes
        if interaction_handlers is not None and not isinstance(interaction_handlers, InteractionHandlers):
            raise TypeError("Expected InteractionHandlers")
        self.interaction_handlers = interaction_handlers
        self.resource_guard = resource_guard
        self._continuations, self._interactive_active = {}, {}
        self._tasks = {}
        self._task_reservations = set()
        self._stream_routes = {}
        self._owned_routes = set()
        self._events_catalog, self._event_pollers = {}, set()
        self._observed_skills = {}
        self._skill_history = {}
        self._skill_history_bytes = 0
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
        self._opened_cwd = None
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

    @property
    def source_binding(self):
        if self._retired or not self.is_connected:
            raise ConnectionClosed("MCP source is disconnected")
        return self._interaction_binding()

    async def _resource_dispatch(self, rpc):
        if self.resource_guard is None or getattr(rpc, "method", None) not in ("resources/read", "resources/directory/read"):
            return
        binding, session = self.source_binding, self.session
        uri = (getattr(rpc, "params", None) or {}).get("uri")
        if not isinstance(uri, str):
            raise ValueError("Resource request omitted URI")
        recheck = await self.resource_guard(self.server_name, uri)
        if recheck is not None:
            if not callable(recheck):
                raise ValueError("Resource guard must return a recheck callable or None")
            checked = recheck()
            if inspect.isawaitable(checked):
                if inspect.iscoroutine(checked):
                    checked.close()
                raise ValueError("Resource recheck must be synchronous")
        if binding != self.source_binding or session is not self.session:
            raise ValueError("Resource authorization changed during dispatch")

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
        self._events_catalog.clear()
        self._observed_skills.clear()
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
                    self.url, http_client=self._approval_http.transport,
                    max_sse_event_size=104_857_600))
                read, write = streams[:2]
                self._get_session_id = streams[2] if len(streams) == 3 else None
                write = ApprovalSendStream(write, self._approval_http)
            elif transport == "stdio":
                # SDK's small platform allowlist preserves executable lookup and
                # HOME while excluding unrelated ambient tokens/secrets.
                env = (dict(os.environ) if self.inherit_environment
                       else get_default_environment())
                # Keep the host's immutable-runtime policy without inheriting
                # unrelated credentials. Explicit configuration still wins.
                if "PYTHONDONTWRITEBYTECODE" in os.environ:
                    env["PYTHONDONTWRITEBYTECODE"] = os.environ["PYTHONDONTWRITEBYTECODE"]
                env |= self.secrets
                self._effective_environment = env
                self._opened_cwd = self.config.get("cwd") or os.getcwd()
                errlog = stack.enter_context(open(os.devnull, "w"))
                read, write = await stack.enter_async_context(stdio_client(
                    StdioServerParameters(command=self.config["command"],
                                          args=self.config.get("args", []), env=env,
                                          cwd=self.config.get("cwd")), errlog=errlog))
            else:
                raise ValueError("Use stdio or streamable-http transport")
            yield _ReadStream(read, self), _SendStream(write, self)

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
                        self._transport(), extensions=(*self.extensions, TasksExtension()),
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
            for route in list(self._owned_routes):
                await route.close()
            for poller in list(self._event_pollers):
                await poller.close()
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

    async def _extension_request(self, request, adapter, *, timeout=30, dispatch_guard=None,
                                 capabilities=None, progress_callback=None, result_projector=None):
        from .interaction import finite_timeout
        finite_timeout(timeout)
        await asyncio.shield(self.ready)
        client = self.client
        binding = self._interaction_binding()
        def current():
            self._check_dispatch(client, None, dispatch_guard)
            if self._interaction_binding() != binding:
                raise ValueError("MCP request identity changed")
        current()
        token = _SEND_GUARD.set(current)
        profile = _REQUEST_CAPABILITIES.set(capabilities or {})
        self._observations += int(dispatch_guard is not None)
        try:
            async with asyncio.timeout(timeout):
                if self.before_request:
                    await self.before_request(client, request.method, (), wire(request.params))
                current()
                scope = (self._approval_http.request(request, before_send=current)
                         if self._approval_http else nullcontext())
                with scope:
                    value = await client.session.send_request(request, adapter, progress_callback=progress_callback)
            current()
            if result_projector is not None:
                projected = await asyncio.to_thread(result_projector, value)
                current()
                return projected
            return bounded_result(value, self.max_result_bytes)
        finally:
            self._observations -= int(dispatch_guard is not None)
            _SEND_GUARD.reset(token)
            _REQUEST_CAPABILITIES.reset(profile)

    async def _invoke(self, method, args, kwargs, epoch, guard):
        client = self.client
        epoch = self.catalog_epoch if epoch is None else epoch
        if method not in _METHODS:
            raise ValueError("Unsupported MCP request method")
        self._check_dispatch(client, epoch, None)
        self._observations += int(guard is not None)
        token = private_diagnostics.set(True)
        send_token = None
        invocation = kwargs.get("_invocation")
        profile_token = _REQUEST_CAPABILITIES.set(
            {**invocation.handlers.capabilities(),
             **({"extensions": {TASKS: {}}} if invocation.task_requested and self.tasks_supported else {})}
            if invocation else {})
        try:
            if self.before_request:
                await self.before_request(client, method, args, kwargs)
            if method == "call_tool":
                name = args[0] if args else kwargs["name"]
                arguments = args[1] if len(args) > 1 else kwargs.get("arguments", {})
                tool = self._tools.get(name)
                if tool is None:
                    raise CatalogChanged("Discover this MCP tool before invoking it")
                if invocation:
                    if invocation.tool_definition is None:
                        invocation.tool_definition = copy.deepcopy(tool)
                    elif invocation.tool_definition != tool:
                        raise CatalogChanged("MCP continuation tool contract changed")
                await validate(tool["inputSchema"], arguments)
                if time.monotonic() >= self.catalog_deadline or self.auth or self.request_hooks:
                    # Revalidate expired/uncacheable discovery for this call, not
                    # the operation. Changed schemas are never silently adopted.
                    original_catalog = copy.deepcopy(self._tools)
                    refreshed = await self._all("tools", refresh=True)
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
                scope = (self._approval_http.call(name, arguments, approval, before_send=before_send,
                                                  continuation=invocation is not None)
                         if self._approval_http else nullcontext())
                # Public low-level SDK API: stamps protocol/parameter headers and
                # validates protocol shape, without Client.call_tool's relist/resend
                # or session.call_tool's unbounded output-schema validation.
                with scope:
                    if invocation:
                        invocation.dispatch_status.started = True
                    result = await client.session.send_request(
                        types.CallToolRequest(params=types.CallToolRequestParams(
                            name=name, arguments=arguments, _meta=kwargs.get("meta"),
                            input_responses=kwargs.get("input_responses"),
                            request_state=kwargs.get("request_state"))),
                        _TASK_TOOL_RESULT if invocation and invocation.task_requested and self.tasks_supported else _TOOL_RESULT,
                        request_read_timeout_seconds=kwargs.get("read_timeout_seconds"),
                        progress_callback=kwargs.get("progress_callback"))
                if isinstance(result, types.InputRequiredResult):
                    if invocation:
                        return result
                    raise InputRequired("MCP requires interactive input; this host has no handler")
                if isinstance(result, CreateTaskResult):
                    return result
                data = bounded_result(result, self.max_result_bytes)
                if not result.is_error and tool.get("outputSchema") is not None:
                    if "structuredContent" not in data:
                        raise ValueError("MCP tool omitted required structuredContent")
                    await validate(tool["outputSchema"], data["structuredContent"])
                return data
            self._check_dispatch(client, epoch, guard)
            send_token = _SEND_GUARD.set(lambda: self._check_dispatch(client, epoch, guard))
            if invocation and method in ("get_prompt", "read_resource"):
                if method == "get_prompt":
                    request = types.GetPromptRequest(params=types.GetPromptRequestParams(
                        name=args[0], arguments=args[1] if len(args) > 1 else None,
                        input_responses=kwargs.get("input_responses"),
                        request_state=kwargs.get("request_state")))
                    adapter = TypeAdapter(types.GetPromptResult | types.InputRequiredResult)
                else:
                    request = types.ReadResourceRequest(params=types.ReadResourceRequestParams(
                        uri=args[0], input_responses=kwargs.get("input_responses"),
                        request_state=kwargs.get("request_state")))
                    adapter = TypeAdapter(types.ReadResourceResult | types.InputRequiredResult)
                scope = (self._approval_http.request(request, before_send=lambda: self._check_dispatch(client, epoch, guard))
                         if self._approval_http else nullcontext())
                with scope:
                    invocation.dispatch_status.started = True
                    result = await client.session.send_request(
                        request, adapter, progress_callback=kwargs.get("progress_callback"))
                if isinstance(result, types.InputRequiredResult):
                    return result
            elif method.startswith("list_"):
                cursor = kwargs.get("cursor")
                result = await getattr(client.session, method)(
                    params=types.PaginatedRequestParams(cursor=cursor) if cursor is not None else None)
            else:
                result = await getattr(client.session, method)(*args, **kwargs)
            return bounded_result(result, self.max_result_bytes)
        finally:
            _REQUEST_CAPABILITIES.reset(profile_token)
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
                   refresh=False):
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
                async with asyncio.timeout(30):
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
        for poller in list(self._event_pollers):
            await poller.close()
        for route in list(self._owned_routes):
            await route.close()
        self._continuations.clear()
        active = [t for t in self._interactive_active.values() if t is not asyncio.current_task()]
        for t in active:
            t.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        self._task_reservations.clear()
        if not self.task.done():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)