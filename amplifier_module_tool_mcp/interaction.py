"""Host-neutral, explicit MCP continuations. No browser, persistence or authority."""
from __future__ import annotations

import asyncio
import copy
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from mcp import types

from .results import bounded_result, wire
from .schema import validate


class UnsupportedInteraction(ValueError):
    """The selected host cannot handle this input mode; unrelated calls remain usable."""


class StaleContinuation(ValueError):
    """The continuation expired, changed owner or was already consumed."""


@dataclass(frozen=True)
class PendingInput:
    continuation_id: str
    invocation_id: str
    revision: int
    context: str
    input_requests: dict[str, types.InputRequest]
    expires_at: float
    supported: bool


InputHandler = Callable[[PendingInput, str, object], Awaitable[types.InputResponse | None]]


@dataclass(frozen=True)
class InteractionHandlers:
    form: InputHandler | None = None
    url: InputHandler | None = None

    def __post_init__(self):
        for handler in (self.form, self.url):
            if handler is not None and not callable(handler):
                raise TypeError("Interaction handlers must be callable")

    def capabilities(self):
        result = {}
        modes = {mode: {} for mode in ("form", "url") if getattr(self, mode) is not None}
        if modes:
            result["elicitation"] = modes
        return result

    def handler(self, request):
        if isinstance(request, types.ElicitRequest):
            return self.url if isinstance(request.params, types.ElicitRequestURLParams) else self.form
        return None


@dataclass(frozen=True)
class ProgressEvent:
    invocation_id: str
    context: str
    revision: int
    progress: float
    total: float | None
    message: str | None


@dataclass(frozen=True)
class InvocationResult:
    kind: Literal["complete", "input_required", "task"]
    invocation_id: str
    context: str
    revision: int
    result: dict | None = None
    pending: PendingInput | None = None
    task: object | None = None


@dataclass
class DispatchStatus:
    """Host-owned observation of handoff, not a server acknowledgement.

    False means this invocation was never handed to SDK send_request. True
    deliberately remains conservative when transport dispatch itself refuses.
    It says nothing about separate discovery/authentication traffic.
    """
    started: bool = False


@dataclass
class Invocation:
    method: str
    args: tuple
    context: str
    handlers: InteractionHandlers
    session: object
    binding: str
    epoch: int
    progress: object = None
    task_requested: bool = False
    invocation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    revision: int = 0
    active: bool = False
    last_progress: float | None = None
    progress_tasks: set = field(default_factory=set)
    request_state: str | None = None
    dispatch_status: DispatchStatus = field(default_factory=DispatchStatus)
    pending: PendingInput | None = None
    tool_definition: dict | None = None


def checked_context(context):
    if type(context) is not str or not context or len(context) > 1024:
        raise ValueError("A bounded host-owned invocation context is required")
    return context


async def checked_responses(requests, responses, max_bytes=1_000_000):
    """Validate exact round keys and the response *to that request*, not a union guess."""
    if type(responses) is not dict or set(responses) != set(requests):
        raise ValueError("Input responses must match this round's request identifiers exactly")
    bounded_result(wire(responses), max_bytes)
    result = {}
    for key, request in requests.items():
        value = wire(responses[key])
        if isinstance(request, types.ElicitRequest):
            response = types.ElicitResult.model_validate(value)
            if response.action != "accept":
                if response.content is not None:
                    raise ValueError("Declined/cancelled elicitation must not carry content")
            elif isinstance(request.params, types.ElicitRequestURLParams):
                if response.content is not None:
                    raise ValueError("URL acceptance is consent only, not form content or work completion")
            else:
                if response.content is None:
                    raise ValueError("Accepted form elicitation requires content")
                await validate(request.params.requested_schema, response.content)
        else:
            raise UnsupportedInteraction("Unsupported MCP input request; only form/URL elicitation is implemented")
        result[key] = response
    return result


def make_pending(invocation, result, ttl, max_bytes):
    bounded_result(result, max_bytes)
    requests = copy.deepcopy(result.input_requests or {})
    supported = all(invocation.handlers.handler(r) is not None for r in requests.values())
    pending = PendingInput(uuid.uuid4().hex, invocation.invocation_id, invocation.revision,
                           invocation.context, requests, time.time() + ttl, supported)
    invocation.request_state = result.request_state  # Opaque; never decode/normalize/print.
    invocation.pending = pending
    return InvocationResult("input_required", invocation.invocation_id, invocation.context,
                            invocation.revision, pending=pending)


def finite_timeout(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("Timeout must be a positive finite number")
    return value


async def validate_input(schema, content):
    """Bounded offline form validation. Does not include private input in errors."""
    try:
        await validate(schema, content)
    except Exception:
        raise ValueError("MCP input failed bounded schema validation") from None


class InteractionConnection:
    """Mixin over the single Connection session; continuations never auto-send."""

    @property
    def durable_source_binding(self):
        """Default fail-closed persistence identity, never a dispatch guard.

        A host with authenticated principal attestation may override this for
        durable task recovery. Live invocation/transport fences stay separate.
        """
        return self._interaction_binding()

    def _interaction_binding(self):
        from .approval_binding import digest
        return digest([self._approval_configuration(), self._authorization_context,
                       self.protocol_version, self._effective_environment, self._opened_cwd,
                       self._approval_http.authorization_state() if self._approval_http else None])

    def _check_invocation(self, invocation, context):
        if (invocation.context != checked_context(context)
                or invocation.session is not self.session
                or invocation.binding != self._interaction_binding()
                or self._retired or not self.is_connected):
            raise StaleContinuation("MCP continuation connection or owner changed")

    async def invoke_tool(self, name, arguments, *, context, handlers=None, progress=None,
                          task=False, timeout=60, dispatch_guard=None, dispatch_status=None):
        return await self.invoke("call_tool", name, arguments, context=context,
                                 handlers=handlers, progress=progress, task=task,
                                 timeout=timeout, dispatch_guard=dispatch_guard, dispatch_status=dispatch_status)

    async def invoke_resource(self, uri, **options):
        return await self.invoke("read_resource", uri, **options)

    async def invoke_prompt(self, name, arguments=None, **options):
        return await self.invoke("get_prompt", name, arguments or {}, **options)

    async def invoke(self, method, *args, context, handlers=None, progress=None,
                     task=False, timeout=60, dispatch_guard=None, dispatch_status=None):
        if dispatch_status is not None and (type(dispatch_status) is not DispatchStatus or dispatch_status.started):
            raise ValueError("Use a fresh DispatchStatus for each invocation")
        if method not in ("call_tool", "get_prompt", "read_resource"):
            raise ValueError("Interactive invocation supports tools, prompts and resources only")
        if task and method != "call_tool":
            raise UnsupportedInteraction("Tasks augmentation is defined only for tools/call")
        checked_context(context)
        finite_timeout(timeout)
        if handlers is None:
            handlers = self.interaction_handlers or InteractionHandlers()
        if not isinstance(handlers, InteractionHandlers):
            raise TypeError("Expected InteractionHandlers")
        if progress is not None and not callable(progress):
            raise TypeError("Progress handler must be callable")
        await asyncio.shield(self.ready)
        self._prune_continuations()
        if len(self._continuations) + len(self._interactive_active) >= 64:
            raise ValueError("Too many active MCP invocations")
        bounded_result(args, self.max_result_bytes)
        invocation = Invocation(method, copy.deepcopy(args), context, handlers, self.session,
                                self._interaction_binding(), self.catalog_epoch, progress, task)
        if dispatch_status is not None:
            invocation.dispatch_status = dispatch_status
        self._reserve_task(invocation)
        return await self._interaction_round(invocation, None, timeout, dispatch_guard)

    def _prune_continuations(self):
        for key, invocation in list(self._continuations.items()):
            if invocation.pending.expires_at <= time.time():
                del self._continuations[key]
                self._task_reservations.discard(invocation.invocation_id)

    def _pending_invocation(self, continuation_id, context):
        self._prune_continuations()
        invocation = self._continuations.get(continuation_id)
        if invocation is None:
            raise StaleContinuation("MCP continuation expired or already consumed")
        self._check_invocation(invocation, context)
        return invocation

    async def resume(self, continuation_id, input_responses, *, context, timeout=60,
                     dispatch_guard=None):
        finite_timeout(timeout)
        invocation = self._pending_invocation(continuation_id, context)
        if not invocation.pending.supported:
            raise UnsupportedInteraction("This host did not advertise support for the requested input")
        responses = await checked_responses(invocation.pending.input_requests, input_responses,
                                            self.max_result_bytes)
        # Validation can yield. Compare again before the one atomic consume.
        if self._pending_invocation(continuation_id, context) is not invocation:
            raise StaleContinuation("MCP continuation changed")
        self._reserve_task(invocation)
        del self._continuations[continuation_id]
        invocation.pending = None
        return await self._interaction_round(invocation, responses, timeout, dispatch_guard)

    def abandon(self, continuation_id, *, context):
        """Forget local input, without claiming server cancellation or rollback."""
        invocation = self._pending_invocation(continuation_id, context)
        del self._continuations[continuation_id]
        self._task_reservations.discard(invocation.invocation_id)

    async def resolve_inputs(self, pending, *, context):
        """Explicit host callback evaluation only. Does not resume or open URLs."""
        invocation = self._pending_invocation(pending.continuation_id, context)
        original = invocation.pending
        responses = {}
        for key, request in original.input_requests.items():
            handler = invocation.handlers.handler(request)
            if handler is None:
                raise UnsupportedInteraction("No handler for this MCP input request")
            value = await handler(copy.deepcopy(original), key, copy.deepcopy(request.params))
            self._pending_invocation(pending.continuation_id, context)
            if value is None:
                return None
            responses[key] = value
        validated = await checked_responses(original.input_requests, responses, self.max_result_bytes)
        self._pending_invocation(pending.continuation_id, context)
        return validated

    async def _interaction_round(self, invocation, responses, timeout, guard):
        def current():
            self._check_invocation(invocation, invocation.context)
            if guard:
                guard()
        invocation.revision += 1
        invocation.active = True
        invocation.last_progress = None
        self._interactive_active[invocation.invocation_id] = asyncio.current_task()
        revision = invocation.revision

        async def progress(value, total, message):
            if not invocation.active or revision != invocation.revision:
                return
            if (not math.isfinite(value) or value < 0 or
                    (total is not None and (not math.isfinite(total) or total < value)) or
                    (invocation.last_progress is not None and value <= invocation.last_progress)):
                return
            if message is not None and len(message) > 8192:
                return
            invocation.last_progress = value
            callback_task = asyncio.current_task()
            invocation.progress_tasks.add(callback_task)
            try:
                current()
                await invocation.progress(ProgressEvent(invocation.invocation_id, invocation.context,
                                                       revision, value, total, message))
            finally:
                invocation.progress_tasks.discard(callback_task)

        try:
            self._check_invocation(invocation, invocation.context)
            async with asyncio.timeout(timeout):
                result = await self._invoke(invocation.method, invocation.args,
                                            {"_invocation": invocation, "input_responses": responses,
                                             "request_state": invocation.request_state,
                                             "progress_callback": progress if invocation.progress else None},
                                            invocation.epoch, current)
            current()
            if isinstance(result, types.InputRequiredResult):
                if invocation.revision >= 20:
                    raise ValueError("MCP interaction exceeded the round limit")
                outcome = make_pending(invocation, result, 600, self.max_result_bytes)
                self._continuations[outcome.pending.continuation_id] = invocation
                return copy.deepcopy(outcome)
            from .tasks import CreateTaskResult
            if isinstance(result, CreateTaskResult):
                return self._capture_task(invocation, result)
            return InvocationResult("complete", invocation.invocation_id, invocation.context,
                                    invocation.revision, result=result)
        finally:
            if invocation.pending is None:
                self._task_reservations.discard(invocation.invocation_id)
            invocation.active = False
            self._interactive_active.pop(invocation.invocation_id, None)
            # Scheduled progress cannot leak into later rounds or outlive done.
            tasks = list(invocation.progress_tasks)
            for running in tasks:
                running.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
