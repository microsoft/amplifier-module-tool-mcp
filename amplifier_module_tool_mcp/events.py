"""Official Events Beta poll/push consumers. Payloads are observations, not actions.

modelcontextprotocol/ext-events@20c68d9b, specification/beta/events/events.mdx.
Webhook reception is deliberately unsupported; no receiver capability advertised.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime
from typing import Literal

from mcp import types
from mcp.shared.inbound import find_invalid_x_mcp_header, x_mcp_header_map, mcp_param_headers
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field

from .interaction import checked_context
from .schema import validate, validate_schema
from .results import wire
from .skills_transport import UnsupportedExtension
from .subscriptions import StreamRoute, SubscriptionLost

EVENTS = "io.modelcontextprotocol/events"


class EventList(types.Request[types.PaginatedRequestParams | None, Literal["events/list"]]):
    method: Literal["events/list"] = "events/list"


class EventParams(types.RequestParams):
    name: str = Field(min_length=1, max_length=8192)
    arguments: dict
    cursor: str | None = None
    max_age_ms: int | None = Field(default=None, ge=0)


class PollParams(EventParams):
    max_events: int | None = Field(default=None, ge=1, le=500)


class StreamParams(EventParams):
    heartbeat_ms: int | None = Field(default=None, ge=1)


class EventPoll(types.Request[PollParams, Literal["events/poll"]]):
    method: Literal["events/poll"] = "events/poll"
    name_param = "name"


class EventStream(types.Request[StreamParams, Literal["events/stream"]]):
    method: Literal["events/stream"] = "events/stream"
    name_param = "name"


class ListResult(types.Result):
    result_type: Literal["complete"] = "complete"
    events: list[dict]
    next_cursor: str | None = None


class PollResult(types.Result):
    result_type: Literal["complete"] = "complete"
    events: list[dict]
    cursor: str | None = None
    truncated: bool
    has_more: bool
    next_poll_ms: int = Field(ge=0)


async def checked_event(event, descriptor):
    if (type(event.get("eventId")) is not str or not event["eventId"]
            or event.get("name") != descriptor["name"]
            or type(event.get("data")) is not dict):
        raise ValueError("Malformed event occurrence")
    timestamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("Event timestamp requires timezone")
    await validate(descriptor["payloadSchema"], event["data"])


class EventPoller:
    """One independent subscription's cursor/dedup state; no background model work."""
    def __init__(self, owner, name, arguments, context, callback, guard, floor_ms):
        self.owner, self.name, self.arguments = owner, name, copy.deepcopy(arguments)
        self.context, self.callback, self.guard = context, callback, guard
        self.floor_ms, self.cursor, self.seen = floor_ms, None, {}
        self.task = None
        self.closed = False
        self.binding, self.session = owner._interaction_binding(), owner.session

    def current(self):
        if (self.closed or self.owner._retired or not self.owner.is_connected or
                self.binding != self.owner._interaction_binding() or self.session is not self.owner.session):
            raise SubscriptionLost("Events poll subscription identity changed")
        if self.guard:
            self.guard()

    async def run(self):
        immediate_repolls = 0
        while not self.closed:
            result = await self.owner.events_poll(self.name, self.arguments, cursor=self.cursor,
                                                  context=self.context, dispatch_guard=self.current)
            fresh = []
            batch_seen = set()
            for event in result["events"]:
                if event["eventId"] not in self.seen and event["eventId"] not in batch_seen:
                    fresh.append(event)
                    batch_seen.add(event["eventId"])
            # Expose empty batches/gaps and the safe cursor too, not only events.
            has_fresh = bool(fresh)
            self.current()
            await self.callback({**result, "events": fresh})
            self.current()
            for event in fresh:
                self.seen[event["eventId"]] = None
                if len(self.seen) > 2048:
                    self.seen.pop(next(iter(self.seen)))
            self.cursor = result["cursor"]
            # Opaque cursor changes cannot prove progress, and repeats need not
            # indicate failure. Pace empty/duplicate-only replies; periodically
            # yield even for useful backlogs so fresh IDs cannot evade the floor.
            # 32 is a local scheduling budget, not a protocol page/event limit.
            if result["hasMore"] and has_fresh and self.cursor is not None and immediate_repolls < 32:
                immediate_repolls += 1
                delay = 0
            else:
                immediate_repolls = 0
                delay = max(self.floor_ms, result["nextPollMs"]) / 1000
            await asyncio.sleep(delay)

    async def close(self):
        self.closed = True
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.task is None or self.task.done():
            self.owner._event_pollers.discard(self)

    async def wait(self):
        if self.task:
            await self.task


class EventsConnection:
    @property
    def events_supported(self):
        caps = wire(self.client.server_capabilities) if self.client else {}
        return (self.protocol_version in MODERN_PROTOCOL_VERSIONS
                and type((caps.get("extensions") or {}).get(EVENTS)) is dict)

    def _require_events(self):
        if not self.events_supported:
            raise UnsupportedExtension("Server does not advertise the modern Events extension")

    async def events_list(self, *, cursor=None, timeout=30, dispatch_guard=None):
        self._require_events()
        result = await self._extension_request(EventList(params=types.PaginatedRequestParams(cursor=cursor)),
                                               ListResult, timeout=timeout, dispatch_guard=dispatch_guard)
        usable = []
        for event in result["events"]:
            if (type(event.get("name")) is not str or not event["name"]
                    or not isinstance(event.get("delivery"), list) or not event["delivery"]
                    or not set(event["delivery"]) <= {"poll", "push", "webhook"}):
                raise ValueError("Malformed event descriptor")
            validate_schema(event["inputSchema"])
            validate_schema(event["payloadSchema"])
            if find_invalid_x_mcp_header(event["inputSchema"]) is not None:
                continue
            usable.append(event)
            self._events_catalog[event["name"]] = (copy.deepcopy(event), self._interaction_binding())
        return {**result, "events": usable}

    async def _event_descriptor(self, name, arguments, mode):
        self._require_events()
        cached = self._events_catalog.get(name)
        if cached is None or cached[1] != self._interaction_binding():
            raise ValueError("Discover this Events descriptor before subscribing")
        descriptor = cached[0]
        if mode not in descriptor["delivery"]:
            raise UnsupportedExtension(f"Event does not support {mode}; webhook receivers are not implemented")
        await validate(descriptor["inputSchema"], arguments)
        if cached != self._events_catalog.get(name) or cached[1] != self._interaction_binding():
            raise ValueError("Events descriptor changed during validation")
        return descriptor

    def _event_headers(self, message):
        rpc = message.message
        if not isinstance(rpc, types.JSONRPCRequest) or rpc.method not in {"events/poll", "events/stream"}:
            return message
        from dataclasses import replace
        from mcp.shared.message import ClientMessageMetadata
        name = (rpc.params or {}).get("name")
        cached = self._events_catalog.get(name)
        if cached is None or cached[1] != self._interaction_binding():
            raise ValueError("Events descriptor changed before send")
        headers = mcp_param_headers(x_mcp_header_map(cached[0]["inputSchema"]), rpc.params["arguments"])
        metadata = message.metadata or ClientMessageMetadata()
        return replace(message, metadata=replace(metadata, headers={**(metadata.headers or {}), **headers}))

    async def events_poll(self, name, arguments, *, context, cursor=None, max_age_ms=None,
                          max_events=None, timeout=30, dispatch_guard=None):
        checked_context(context)
        binding, session = self._interaction_binding(), self.session
        def current():
            if binding != self._interaction_binding() or session is not self.session:
                raise SubscriptionLost("Events poll identity changed")
            if dispatch_guard:
                dispatch_guard()
        descriptor = await self._event_descriptor(name, arguments, "poll")
        request = EventPoll(params=PollParams(name=name, arguments=arguments, cursor=cursor,
                                             max_age_ms=max_age_ms, max_events=max_events))
        result = await self._extension_request(request, PollResult, timeout=timeout, dispatch_guard=current)
        result.setdefault("cursor", None)
        if cursor is None and result["events"]:
            raise ValueError("Events bootstrap unexpectedly returned historical occurrences")
        if max_events is not None and len(result["events"]) > max_events:
            raise ValueError("Events poll exceeded requested limit")
        for event in result["events"]:
            await checked_event(event, descriptor)
        current()
        return result

    async def events_stream(self, name, arguments, callback, *, context, cursor=None,
                            max_age_ms=None, heartbeat_ms=None, timeout=30, dispatch_guard=None):
        checked_context(context)
        descriptor = await self._event_descriptor(name, arguments, "push")
        route = StreamRoute(self, context, "events", callback=callback, guard=dispatch_guard,
                            descriptor=copy.deepcopy(descriptor), cursor=cursor)
        request = EventStream(params=StreamParams(name=name, arguments=arguments, cursor=cursor,
                                                  max_age_ms=max_age_ms, heartbeat_ms=heartbeat_ms))
        route.request_params = copy.deepcopy({"name": name, "arguments": arguments})
        return await self._open_stream(request, route, timeout=timeout)

    async def events_reconnect(self, stream, name, arguments, callback, *, context, **options):
        if stream.owner is not self or stream.context != context or stream.kind != "events":
            raise ValueError("Foreign Events stream")
        if stream.request_params != {"name": name, "arguments": arguments} or "cursor" in options:
            raise ValueError("Events reconnect must preserve its logical subscription")
        stream.identity_current()
        guard = options.pop("dispatch_guard", None)
        if guard is not None and guard is not stream.guard:
            raise ValueError("Events reconnect preserves the original dispatch guard")
        cursor = stream.cursor
        await stream.close()
        # Explicit new observation request, never a replay of an application effect.
        descriptor = await self._event_descriptor(name, arguments, "push")
        request = EventStream(params=StreamParams(name=name, arguments=arguments, cursor=cursor,
            max_age_ms=options.pop("max_age_ms", None), heartbeat_ms=options.pop("heartbeat_ms", None)))
        stream.identity_current()
        route = StreamRoute(self, context, "events", callback=callback, guard=stream.guard,
            descriptor=copy.deepcopy(descriptor), cursor=cursor, seen=copy.deepcopy(stream.seen),
            request_params=copy.deepcopy(stream.request_params))
        return await self._open_stream(request, route, **options)

    async def events_watch_poll(self, name, arguments, callback, *, context, floor_ms=1000,
                                dispatch_guard=None):
        checked_context(context)
        await self._event_descriptor(name, arguments, "poll")
        if type(floor_ms) is not int or floor_ms < 1 or len(self._event_pollers) >= 32:
            raise ValueError("Invalid poll floor or subscription capacity")
        poller = EventPoller(self, name, arguments, context, callback, dispatch_guard, floor_ms)
        self._event_pollers.add(poller)
        poller.task = asyncio.create_task(poller.run())
        poller.task.add_done_callback(lambda _: self._event_pollers.discard(poller))
        return poller
