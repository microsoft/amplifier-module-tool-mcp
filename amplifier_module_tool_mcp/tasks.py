"""Published 2026-07-28 Tasks extension over SDK requests (not legacy Tasks).

Schema: modelcontextprotocol/ext-tasks@09781e83, schema/2026-07-28/schema.ts.
No scheduler, automatic mutation retry or cancellation-on-disconnect.
"""
from __future__ import annotations

import asyncio
import copy
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from mcp import types
from mcp.client.extension import ClientExtension, ResultClaim
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field, StrictInt, model_validator

from .interaction import InvocationResult, StaleContinuation, checked_context, checked_responses
from .results import bounded_result, wire
from .skills_transport import UnsupportedExtension

TASKS = "io.modelcontextprotocol/tasks"
TERMINAL = {"completed", "failed", "cancelled"}
Status = Literal["working", "input_required", "completed", "failed", "cancelled"]


class TaskFields(types.Result):
    task_id: str = Field(min_length=1, max_length=8192)
    status: Status
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: StrictInt | None = Field(ge=0)
    poll_interval_ms: StrictInt | None = Field(default=None, ge=0)

    @model_validator(mode="before")
    @classmethod
    def no_legacy(cls, value):
        if isinstance(value, dict) and any(k in value for k in ("task", "ttl", "pollInterval")):
            raise ValueError("Legacy task envelope is unsupported")
        return value

    @model_validator(mode="after")
    def dates(self):
        for value in (self.created_at, self.last_updated_at):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("Task timestamps require a timezone")
        return self


class CreateTaskResult(TaskFields):
    result_type: Literal["task"]


class DetailedTask(TaskFields):
    input_requests: dict[str, types.InputRequest] | None = None
    result: dict | None = None
    error: types.ErrorData | None = None

    @model_validator(mode="after")
    def details(self):
        if self.status == "input_required" and self.input_requests is None:
            raise ValueError("input_required task needs outstanding inputRequests")
        if self.status == "completed" and self.result is None:
            raise ValueError("completed task needs original result")
        if self.status == "failed" and self.error is None:
            raise ValueError("failed task needs JSON-RPC error")
        if ((self.input_requests is not None and self.status != "input_required")
                or (self.result is not None and self.status != "completed")
                or (self.error is not None and self.status != "failed")):
            raise ValueError("Task detail contradicts its status")
        if self.result is not None and self.result.get("resultType", "complete") != "complete":
            raise ValueError("Completed task must contain a terminal tool result")
        return self


class GetTaskResult(DetailedTask):
    result_type: Literal["complete"] = "complete"


class TaskAck(types.Result):
    result_type: Literal["complete"] = "complete"

    @model_validator(mode="before")
    @classmethod
    def empty_ack(cls, value):
        if isinstance(value, dict) and any(k in value for k in ("task", "taskId", "status", "result", "inputRequests")):
            raise ValueError("Task acknowledgement is not a task snapshot")
        return value


class TaskParams(types.RequestParams):
    task_id: str = Field(min_length=1, max_length=8192)


class UpdateParams(TaskParams):
    input_responses: dict[str, types.InputResponse]


class GetTask(types.Request[TaskParams, Literal["tasks/get"]]):
    method: Literal["tasks/get"] = "tasks/get"
    name_param = "taskId"


class UpdateTask(types.Request[UpdateParams, Literal["tasks/update"]]):
    method: Literal["tasks/update"] = "tasks/update"
    name_param = "taskId"


class CancelTask(types.Request[TaskParams, Literal["tasks/cancel"]]):
    method: Literal["tasks/cancel"] = "tasks/cancel"
    name_param = "taskId"


class TasksExtension(ClientExtension):
    identifier = TASKS

    def claims(self):
        async def explicit_only(result, context):
            raise RuntimeError("Use Connection task handles; no implicit task polling")
        return [ResultClaim(result_type="task", model=CreateTaskResult, resolve=explicit_only)]


@dataclass(frozen=True)
class TaskHandle:
    handle_id: str
    context: str
    task_id: str
    namespace: str
    revision: int
    status: str
    expires_at: float | None
    poll_interval_ms: int | None
    cancellation_requested: bool = False
    update_requested: bool = False
    outcome_unknown: bool = False
    detail: dict | None = None


@dataclass
class _Task:
    handle: TaskHandle
    invocation: object
    binding: str
    inputs: dict = field(default_factory=dict)
    submitted: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_poll: float = 0


def expiration(task):
    return (datetime.fromisoformat(task.created_at.replace("Z", "+00:00")).timestamp()
            + task.ttl_ms / 1000) if task.ttl_ms is not None else None


class TasksConnection:
    def _prune_tasks(self):
        # Local retention only: never cancel or restart server-owned work.
        now = time.time()
        for key, record in list(self._tasks.items()):
            if (record.handle.expires_at is not None and record.handle.expires_at <= now
                    and not record.lock.locked()):
                del self._tasks[key]
        terminal = [key for key, record in self._tasks.items()
                    if record.handle.status in TERMINAL and not record.lock.locked()]
        for key in terminal[:-32]:
            del self._tasks[key]

    def _task_capacity(self):
        self._prune_continuations()
        self._prune_tasks()
        # Retain bounded final readback, but retire the oldest terminal records
        # when active/pending invocations need space. Never evict live work.
        for key, record in list(self._tasks.items()):
            if len(self._tasks) + len(self._task_reservations) < 128:
                break
            if record.handle.status in TERMINAL and not record.lock.locked():
                del self._tasks[key]
        if len(self._tasks) + len(self._task_reservations) >= 128:
            raise ValueError("MCP task handle limit reached before dispatch")

    def _reserve_task(self, invocation):
        if invocation.task_requested and invocation.invocation_id not in self._task_reservations:
            self._task_capacity()
            self._task_reservations.add(invocation.invocation_id)

    @property
    def tasks_supported(self):
        caps = wire(self.client.server_capabilities) if self.client else {}
        return (self.protocol_version in MODERN_PROTOCOL_VERSIONS
                and type((caps.get("extensions") or {}).get(TASKS)) is dict)

    def _capture_task(self, invocation, raw):
        self._check_invocation(invocation, invocation.context)
        if not invocation.task_requested or not self.tasks_supported:
            raise UnsupportedExtension("Unrequested or unsupported task result")
        task = CreateTaskResult.model_validate(raw)
        if invocation.invocation_id not in self._task_reservations:
            raise ValueError("MCP task result has no reserved handle capacity")
        namespace = self.durable_source_binding
        if any(t.handle.namespace == namespace and t.handle.task_id == task.task_id for t in self._tasks.values()):
            raise ValueError("Server reused an existing task identifier")
        handle = TaskHandle(uuid.uuid4().hex, invocation.context, task.task_id, namespace,
                            1, task.status, expiration(task), task.poll_interval_ms)
        self._tasks[handle.handle_id] = _Task(handle, invocation, invocation.binding)
        return InvocationResult("task", invocation.invocation_id, invocation.context,
                                invocation.revision, task=handle)

    def _task(self, handle_id, context):
        record = self._tasks.get(handle_id)
        if (record is None or record.handle.context != checked_context(context)
                or record.binding != self._interaction_binding()
                or not self.is_connected or self._retired):
            raise StaleContinuation("Task handle belongs to a different context or server identity")
        if record.handle.expires_at is not None and record.handle.expires_at <= time.time():
            raise StaleContinuation("Task handle expired; work was not restarted")
        if not self.tasks_supported:
            raise UnsupportedExtension("Modern Tasks not supported by this connection")
        return record

    async def _apply_task(self, record, data, *, dispatch_guard=None):
        from dataclasses import replace
        from .schema import validate
        task = GetTaskResult.model_validate(data)
        old = record.handle
        self._task(old.handle_id, old.context)
        if task.task_id != old.task_id:
            raise ValueError("Server returned a different task identifier")
        if old.status in TERMINAL and task.status != old.status:
            raise ValueError("Terminal task changed status")
        for key, request in (task.input_requests or {}).items():
            if key in record.inputs and wire(record.inputs[key]) != wire(request):
                raise ValueError("Task reused an input identifier for a different request")
        if task.status == "completed":
            result = types.CallToolResult.model_validate(task.result)
            if record.invocation.tool_definition is None:
                raise ValueError("Missing original task output contract")
            schema = record.invocation.tool_definition.get("outputSchema")
            if not result.is_error and schema is not None:
                if "structuredContent" not in task.result:
                    raise ValueError("Completed task omitted structuredContent")
                await validate(schema, task.result["structuredContent"])
        self._task(old.handle_id, old.context)
        if dispatch_guard:
            dispatch_guard()
        record.inputs.update(task.input_requests or {})
        record.handle = replace(old, revision=old.revision + 1, status=task.status,
                                expires_at=expiration(task), poll_interval_ms=task.poll_interval_ms,
                                detail=bounded_result(data, self.max_result_bytes), outcome_unknown=False)
        record.next_poll = time.monotonic() + (task.poll_interval_ms or 0) / 1000
        return copy.deepcopy(record.handle)

    def _task_guard(self, record, guard):
        def current():
            if self._task(record.handle.handle_id, record.handle.context) is not record:
                raise StaleContinuation("Task record changed")
            if guard:
                guard()
        return current

    async def task_get(self, handle_id, *, context, timeout=30, dispatch_guard=None):
        record = self._task(handle_id, context)
        async with record.lock:
            self._task(handle_id, context)
            data = await self._extension_request(GetTask(params=TaskParams(task_id=record.handle.task_id)),
                                                 GetTaskResult, timeout=timeout, dispatch_guard=self._task_guard(record, dispatch_guard),
                                                 capabilities={"extensions": {TASKS: {}}})
            return await self._apply_task(record, data, dispatch_guard=dispatch_guard)

    async def task_update(self, handle_id, input_responses, *, context, timeout=30, dispatch_guard=None):
        from dataclasses import replace
        record = self._task(handle_id, context)
        async with record.lock:
            self._task(handle_id, context)
            detail = record.handle.detail or {}
            pending = detail.get("inputRequests", {}) if record.handle.status == "input_required" else {}
            if (not input_responses or not set(input_responses) <= set(pending)
                    or set(input_responses) & record.submitted):
                raise ValueError("Task responses must be unsubmitted outstanding input identifiers")
            selected = {k: record.inputs[k] for k in input_responses}
            if any(record.invocation.handlers.handler(r) is None for r in selected.values()):
                raise UnsupportedExtension("This host cannot handle the task's requested input")
            responses = await checked_responses(selected, input_responses, self.max_result_bytes)
            self._task(handle_id, context)
            record.submitted.update(responses)  # Never auto resend after an uncertain write.
            record.handle = replace(record.handle, update_requested=True)
            try:
                await self._extension_request(UpdateTask(params=UpdateParams(
                    task_id=record.handle.task_id, input_responses=responses)), TaskAck, timeout=timeout,
                    dispatch_guard=self._task_guard(record, dispatch_guard),
                    capabilities={**record.invocation.handlers.capabilities(), "extensions": {TASKS: {}}})
            except BaseException:
                record.handle = replace(record.handle, outcome_unknown=True)
                raise
            return copy.deepcopy(record.handle)  # ACK is not status transition.

    async def task_cancel(self, handle_id, *, context, timeout=30, dispatch_guard=None):
        from dataclasses import replace
        record = self._task(handle_id, context)
        async with record.lock:
            self._task(handle_id, context)
            if record.handle.cancellation_requested:
                raise ValueError("Cancellation already requested; inspect task_get instead of replaying")
            if record.handle.status in TERMINAL:
                return copy.deepcopy(record.handle)
            record.handle = replace(record.handle, cancellation_requested=True)
            try:
                await self._extension_request(CancelTask(params=TaskParams(task_id=record.handle.task_id)),
                    TaskAck, timeout=timeout, dispatch_guard=self._task_guard(record, dispatch_guard),
                    capabilities={"extensions": {TASKS: {}}})
            except BaseException:
                record.handle = replace(record.handle, outcome_unknown=True)
                raise
            return copy.deepcopy(record.handle)

    def known_tasks(self, *, context):
        checked_context(context)
        self._prune_tasks()
        binding = self.source_binding
        return [copy.deepcopy(t.handle) for t in self._tasks.values()
                if t.handle.context == context and t.binding == binding
                and (t.handle.expires_at is None or t.handle.expires_at > time.time())]

    def export_task(self, handle_id, *, context):
        """Host-owned private persistence; no credentials or global task enumeration."""
        record = self._task(handle_id, context)
        return {"version": 1, "namespace": record.handle.namespace, "context": context,
                "taskId": record.handle.task_id, "expiresAt": record.handle.expires_at,
                "status": record.handle.status, "tool": record.invocation.args[0],
                "arguments": copy.deepcopy(record.invocation.args[1]),
                "toolDefinition": copy.deepcopy(record.invocation.tool_definition),
                "submitted": sorted(record.submitted),
                "outcomeUnknown": record.handle.outcome_unknown,
                "cancellationRequested": record.handle.cancellation_requested}

    def restore_task(self, saved, *, context, handlers=None):
        """Explicit same-identity recovery. Only subsequent task_get reads the server."""
        from .interaction import Invocation, InteractionHandlers
        from dataclasses import replace
        saved = bounded_result(saved, self.max_result_bytes)
        if (saved.get("version") != 1 or saved.get("namespace") != self.durable_source_binding
                or saved.get("context") != checked_context(context)):
            raise StaleContinuation("Persisted task identity changed")
        if saved.get("expiresAt") is not None and saved["expiresAt"] <= time.time():
            raise StaleContinuation("Persisted task expired")
        if not self.tasks_supported:
            raise UnsupportedExtension("Modern Tasks not supported")
        for record in self._tasks.values():
            if record.handle.namespace == saved["namespace"] and record.handle.task_id == saved["taskId"]:
                if (record.handle.context != context or record.invocation.args !=
                        (saved["tool"], saved["arguments"]) or
                        record.invocation.tool_definition != saved.get("toolDefinition")):
                    raise StaleContinuation("Persisted task contract changed")
                if record.lock.locked():
                    raise StaleContinuation("Task recovery must wait for its current operation to settle")
                record.submitted.update(saved.get("submitted", []))
                # Explicit recovery rebinds only the retained task read/control
                # handle. It never revives an old tool invocation/continuation.
                record.binding = self._interaction_binding()
                record.handle = replace(record.handle,
                    cancellation_requested=record.handle.cancellation_requested or saved.get("cancellationRequested", False),
                    outcome_unknown=record.handle.outcome_unknown or saved.get("outcomeUnknown", False))
                return copy.deepcopy(record.handle)
        self._task_capacity()
        if not isinstance(saved.get("toolDefinition"), dict):
            raise ValueError("Persisted task omitted its original tool contract")
        invocation = Invocation("call_tool", (saved["tool"], saved["arguments"]), context,
                                handlers or self.interaction_handlers or InteractionHandlers(),
                                self.session, self._interaction_binding(), self.catalog_epoch,
                                task_requested=True, tool_definition=copy.deepcopy(saved["toolDefinition"]))
        handle = TaskHandle(uuid.uuid4().hex, context, saved["taskId"], saved["namespace"], 1,
                            saved["status"], saved["expiresAt"], None,
                            cancellation_requested=saved.get("cancellationRequested", False),
                            outcome_unknown=True)
        self._tasks[handle.handle_id] = _Task(handle, invocation, self._interaction_binding(),
                                             submitted=set(saved.get("submitted", [])))
        return handle
