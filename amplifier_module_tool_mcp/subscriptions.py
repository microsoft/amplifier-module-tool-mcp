"""Bounded subscription consumers. SDK owns request IDs, framing and cancellation.

Only additional extension notification demultiplexing lives here. Receive-order
routing avoids losing a final notification to an independently scheduled callback.
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Literal

from mcp import types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from .interaction import checked_context, finite_timeout
from .results import bounded_result, wire
from .skills_transport import UnsupportedExtension
from .tasks import TASKS

_ROUTE = contextvars.ContextVar("mcp_subscription_route", default=None)
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"


class StreamResult(types.Result):
    result_type: Literal["complete"] = "complete"


class SubscriptionLost(ConnectionError):
    """Observation ended; re-open and refetch, never replay application mutations."""


@dataclass(frozen=True)
class SubscriptionOptions:
    tools_list_changed: bool = False
    resources_list_changed: bool = False
    prompts_list_changed: bool = False
    resource_subscriptions: tuple[str, ...] = ()
    task_handles: tuple[str, ...] = ()
    events_list_changed: bool = False


@dataclass(frozen=True)
class SubscriptionEvent:
    subscription_id: int | str
    context: str
    method: str
    params: dict


@dataclass(eq=False)
class StreamRoute:
    owner: object
    context: str
    kind: str
    filter: dict = field(default_factory=dict)
    callback: object = None
    guard: object = None
    request_id: int | str | None = None
    honored: dict | None = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False
    ended: bool = False
    error: Exception | None = None
    driver: asyncio.Task | None = None
    consumer: asyncio.Task | None = None
    heartbeat_ms: int | None = None
    last_seen: float = field(default_factory=time.monotonic)
    descriptor: dict | None = None
    cursor: str | None = None
    seen: dict = field(default_factory=dict)
    binding: str | None = None
    session: object = None
    request_params: dict | None = None

    def identity_current(self):
        if (self.owner._retired or not self.owner.is_connected or
                self.session is not self.owner.session or
                self.binding != self.owner._interaction_binding()):
            raise SubscriptionLost("Subscription connection or authorization changed")
        if self.guard:
            self.guard()

    def current(self):
        self.identity_current()
        if self.error is not None:
            raise self.error

    def fail(self, error):
        if self.error is None:
            self.error = error
        self.ready.set()
        for task in (self.driver, self.consumer):
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()

    def receive(self, message):
        """Synchronous bounded enqueue before the SDK receives the same frame."""
        if self.closed or self.ended or self.error is not None:
            return
        data = wire(message)
        if "method" not in data:  # Final result/error handled by SDK driver.
            return
        method, params = data["method"], data.get("params") or {}
        try:
            if not isinstance(message, types.JSONRPCNotification):
                raise ValueError("Expected a subscription notification")
            bounded_result(params, self.owner.max_result_bytes)
            self.current()
            if self.kind == "listen":
                if method == "notifications/subscriptions/acknowledged":
                    if self.honored is not None:
                        raise ValueError("Duplicate subscription acknowledgement")
                    honored = params.get("notifications")
                    if type(honored) is not dict:
                        raise ValueError("Missing subscription acknowledgement filter")
                    for key, value in honored.items():
                        requested = self.filter.get(key)
                        if key in ("taskIds", "resourceSubscriptions"):
                            if (type(value) is not list or not all(type(v) is str for v in value)
                                    or not isinstance(requested, list) or not set(value) <= set(requested)):
                                raise ValueError("Subscription acknowledged an unrequested item")
                        elif key not in ("toolsListChanged", "resourcesListChanged", "promptsListChanged", "eventsListChanged"):
                            raise ValueError("Unknown subscription acknowledgement filter")
                        elif type(value) is not bool or (value and requested is not True):
                            raise ValueError("Subscription acknowledged an unrequested filter")
                    self.honored = copy.deepcopy(honored)
                    self.ready.set()
                    return
                if self.honored is None:
                    raise ValueError("Notification preceded subscription acknowledgement")
                flags = {"notifications/tools/list_changed": "toolsListChanged",
                         "notifications/resources/list_changed": "resourcesListChanged",
                         "notifications/prompts/list_changed": "promptsListChanged",
                         "notifications/events/list_changed": "eventsListChanged"}
                if method in flags:
                    if self.honored.get(flags[method]) is not True:
                        raise ValueError("Unrequested change notification")
                elif method == "notifications/resources/updated":
                    if not self.honored.get("resourceSubscriptions"):
                        raise ValueError("Unrequested resource notification")
                elif method == "notifications/tasks":
                    if params.get("taskId") not in self.honored.get("taskIds", []):
                        raise ValueError("Unrequested task notification")
                else:
                    raise ValueError("Notification not allowed on this subscription")
            else:
                if method not in {"notifications/events/" + part for part in
                                  ("active", "event", "error", "heartbeat", "terminated")}:
                    raise ValueError("Non-event notification on Events stream")
                if method == "notifications/events/active":
                    if self.honored is not None and params.get("truncated") is not True:
                        raise ValueError("Subsequent Events active must signal a gap")
                    interval = params.get("heartbeatMs")
                    if type(interval) is not int or interval <= 0 or type(params.get("truncated")) is not bool:
                        raise ValueError("Malformed Events active frame")
                    self.heartbeat_ms = interval
                    self.honored = {}
                    self.ready.set()
                elif self.honored is None:
                    raise ValueError("Event preceded active confirmation")
                if "cursor" in params and params["cursor"] is not None and type(params["cursor"]) is not str:
                    raise ValueError("Malformed Events cursor")
                if method in ("notifications/events/error", "notifications/events/terminated"):
                    error = params.get("error")
                    if (type(error) is not dict or type(error.get("code")) is not int
                            or type(error.get("message")) is not str
                            or ("data" in error and type(error["data"]) is not dict)):
                        raise ValueError("Malformed Events error")
            self.last_seen = time.monotonic()
            self.queue.put_nowait(SubscriptionEvent(self.request_id, self.context, method, copy.deepcopy(params)))
        except (Exception, asyncio.CancelledError) as exc:
            self.fail(exc if isinstance(exc, Exception) else ValueError("Subscription owner is no longer current"))

    async def consume(self):
        try:
            while not self.closed:
                try:
                    event = self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    if self.ended:
                        return
                    try:
                        event = await asyncio.wait_for(self.queue.get(), .1)
                    except TimeoutError:
                        if (self.kind == "events" and self.heartbeat_ms and
                                time.monotonic() - self.last_seen > 3 * self.heartbeat_ms / 1000):
                            raise SubscriptionLost("Events stream missed its heartbeat deadline")
                        continue
                self.current()
                if event.method == "notifications/tasks":
                    for record in self.owner._tasks.values():
                        if record.handle.context == self.context and record.handle.task_id == event.params.get("taskId"):
                            async with record.lock:
                                self.current()
                                self.owner._task(record.handle.handle_id, self.context)
                                await self.owner._apply_task(record, {"resultType": "complete", **event.params},
                                                             dispatch_guard=self.current)
                identity = None
                if self.kind == "events":
                    from .events import checked_event
                    if event.method == "notifications/events/event":
                        await checked_event(event.params, self.descriptor)
                        identity = event.params["eventId"]
                        self.current()
                        if identity in self.seen:
                            self.cursor = event.params.get("cursor")
                            continue
                if event.method == "notifications/events/list_changed":
                    self.owner._events_catalog.clear()
                if self.callback:
                    self.current()
                    await self.callback(event)
                if self.closed:
                    return
                self.current()
                if identity is not None:
                    self.seen[identity] = None
                    if len(self.seen) > 2048:
                        self.seen.pop(next(iter(self.seen)))
                if self.kind == "events" and event.method.rsplit("/", 1)[-1] in ("active", "event", "heartbeat"):
                    self.cursor = event.params.get("cursor")  # Absent means null.
                if event.method == "notifications/events/terminated":
                    self.closed = True
                    if self.driver:
                        self.driver.cancel()
                    return
        except asyncio.CancelledError:
            if not self.closed:
                self.fail(SubscriptionLost("Subscription consumer was cancelled"))
            raise
        except Exception as exc:
            self.fail(exc)

    async def close(self):
        self.closed = True
        tasks = [t for t in (self.driver, self.consumer) if t and t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.owner._stream_routes.pop(self.request_id, None)
        if all(t is None or t.done() for t in (self.driver, self.consumer)):
            self.owner._owned_routes.discard(self)

    async def wait(self):
        if self.driver:
            await asyncio.gather(self.driver, return_exceptions=True)
        if self.consumer:
            await asyncio.gather(self.consumer, return_exceptions=True)
        if self.error:
            raise self.error


class SubscriptionConnection:
    def _route_outgoing(self, message):
        route = _ROUTE.get()
        rpc = message.message
        if route is not None and isinstance(rpc, types.JSONRPCRequest):
            if route.request_id is not None:
                raise ValueError("A subscription may dispatch only one request")
            route.request_id = rpc.id
            self._stream_routes[rpc.id] = route

    def _route_incoming(self, message, *, sender_context=None):
        rpc = getattr(message, "message", None)
        if rpc is None:
            return
        params = getattr(rpc, "params", None) or {}
        if not isinstance(params, dict):
            return
        meta = params.get("_meta") or {}
        if not isinstance(meta, dict):
            return
        identity = meta.get(SUBSCRIPTION_ID)
        if self.config.get("transport") == "streamable-http" and identity is not None:
            # SDK 2.3 context streams retain the originating POST's context.
            # No second SSE parser or private SDK patch: validate that preserved
            # route before trusting wire subscriptionId to select a consumer.
            origin = sender_context.get(_ROUTE) if sender_context is not None else None
            if origin is None or origin.owner is not self or origin.request_id != identity:
                if origin is not None and origin.owner is self:
                    origin.fail(ValueError("Notification belongs to a different HTTP subscription"))
                return
        if type(identity) in (int, str) and identity in self._stream_routes:
            self._stream_routes[identity].receive(rpc)

    async def _open_stream(self, request, route, *, capabilities=None, timeout=30):
        finite_timeout(timeout)
        await asyncio.shield(self.ready)
        if len(self._owned_routes) >= 32:
            raise ValueError("Too many MCP subscriptions")
        client = self.client
        route.binding, route.session = self._interaction_binding(), self.session
        route.current()
        self._owned_routes.add(route)  # Reserve before either task can yield.

        async def drive():
            from .connection import _SEND_GUARD, _REQUEST_CAPABILITIES
            route_token = send_token = profile_token = None
            try:
                if self.before_request:
                    await self.before_request(client, request.method, (), wire(request.params))
                route.current()
                route_token = _ROUTE.set(route)
                send_token = _SEND_GUARD.set(route.current)
                profile_token = _REQUEST_CAPABILITIES.set(capabilities or {})
                # None session timeout by construction: subscriptions outlive
                # ordinary RPC deadlines; ready and heartbeat have separate bounds.
                scope = (self._approval_http.request(
                    request, before_send=route.current)
                    if self._approval_http else nullcontext())
                with scope:
                    final = await client.session.send_request(request, StreamResult)
                if (wire(final).get("_meta") or {}).get(SUBSCRIPTION_ID) != route.request_id:
                    raise ValueError("Final subscription result omitted its identity")
                if not route.ready.is_set():
                    raise SubscriptionLost("Subscription closed before acknowledgement")
            except asyncio.CancelledError:
                if not route.closed and route.error is None:
                    route.fail(SubscriptionLost("Subscription interrupted"))
                raise
            except Exception as exc:
                route.fail(exc)
            finally:
                route.ended = True
                route.ready.set()
                self._stream_routes.pop(route.request_id, None)
                if route_token is not None:
                    _ROUTE.reset(route_token)
                    _SEND_GUARD.reset(send_token)
                    _REQUEST_CAPABILITIES.reset(profile_token)

        route.consumer = asyncio.create_task(route.consume())
        route.driver = asyncio.create_task(drive())
        def settled(_):
            if route.consumer.done() and route.driver.done():
                self._owned_routes.discard(route)
        route.consumer.add_done_callback(settled)
        route.driver.add_done_callback(settled)
        try:
            await asyncio.wait_for(route.ready.wait(), timeout)
            if route.error:
                raise route.error
            if route.honored is None:
                raise SubscriptionLost("Subscription has no acknowledgement")
            return route
        except BaseException:
            await route.close()
            raise

    async def subscribe(self, options, callback, *, context, timeout=30, dispatch_guard=None):
        checked_context(context)
        if not isinstance(options, SubscriptionOptions):
            raise TypeError("Expected SubscriptionOptions")
        await asyncio.shield(self.ready)
        if self.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            raise UnsupportedExtension("Modern subscriptions require 2026 protocol")
        caps = wire(self.client.server_capabilities)
        flags = {}
        for name in ("tools", "resources", "prompts"):
            if getattr(options, name + "_list_changed"):
                if not (caps.get(name) or {}).get("listChanged"):
                    raise UnsupportedExtension("Server lacks requested listChanged capability")
                flags[name + "ListChanged"] = True
        if options.resource_subscriptions:
            if not (caps.get("resources") or {}).get("subscribe"):
                raise UnsupportedExtension("Server lacks resource subscribe capability")
            flags["resourceSubscriptions"] = list(options.resource_subscriptions)
        if options.task_handles:
            flags["taskIds"] = [self._task(h, context).handle.task_id for h in options.task_handles]
        if options.events_list_changed:
            if not (caps.get("extensions", {}).get("io.modelcontextprotocol/events") or {}).get("listChanged"):
                raise UnsupportedExtension("Server lacks Events listChanged capability")
            flags["eventsListChanged"] = True
        route = StreamRoute(self, context, "listen", flags, callback, dispatch_guard)
        request = types.SubscriptionsListenRequest(params=types.SubscriptionsListenRequestParams(
            notifications=types.SubscriptionFilter.model_validate(flags)))
        return await self._open_stream(request, route, timeout=timeout,
                                       capabilities={"extensions": {TASKS: {}}} if options.task_handles else {})
