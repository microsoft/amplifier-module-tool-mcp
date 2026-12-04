"""Transport-independent, host-selected Events beta polling.

The host owns eligibility, authorization, transport/header validation, checkpoint
key scoping, and cancellation. This module never connects, reconnects, runs tools,
or interprets payloads as instructions. Requires jsonschema>=4.18.

Schemas use a bounded Draft 2020-12 subset: structural/scalar constraints,
enum/const and date-time. References (including local), regexes, combinators,
custom dialects and unknown keywords fail closed. Bounds are local policy.

Delivery is best-effort without a checkpoint. For checkpointed occurrences/gaps,
hooks.emit MUST return exactly True, explicitly acknowledging successful host
acceptance. A bare Core HookRegistry is NOT an acknowledgement: it can swallow
handler exceptions and return continue even with no handlers. Wrap it with a
host-owned sink/receipt check, never just translate continue to True. Deny,
ask_user, False, exceptions and missing acknowledgements never advance a batch.
This receipt acknowledges delivery only, not permission to take action.

Checkpoints are not transactional with delivery. Crashes/save failures can replay
accepted events; deduplication is bounded and local to one observe invocation.
The host store must serialize owners of a key and atomically guard writes if it
needs revocation during in-flight I/O; checks here cannot retract completed I/O.
"""

import asyncio
import json
import math
import re
from asyncio import sleep
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Any, Protocol, TypeVar
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import NoSuchResource

from .sdk_compat import MCP_ERROR_CLASS, MCPProtocolError

REQUEST_TIMEOUT_SECONDS = 30
HOOK_TIMEOUT_SECONDS = 30
CHECKPOINT_TIMEOUT_SECONDS = 30
MAX_REGISTRY_PAGES = 32
MAX_REGISTRY_EVENTS = 256
MAX_REGISTRY_BYTES = 2 * 1024 * 1024
MAX_PAGE_BYTES = 256 * 1024
MAX_BATCH_BYTES = 1024 * 1024
MAX_EVENT_BYTES = 64 * 1024
MAX_ARGUMENT_BYTES = 32 * 1024
MAX_SCHEMA_BYTES = 32 * 1024
MAX_SCHEMA_NODES = 128
MAX_SCHEMA_DEPTH = 12
MAX_JSON_NODES = 20_000
MAX_JSON_DEPTH = 20
MAX_EVENTS = 50
MAX_DEDUP_IDS = 1024
MAX_BACKLOG_POLLS = 128
MAX_NO_PROGRESS_POLLS = 3
MAX_CURSOR_BYTES = 4096
MAX_IDENTIFIER_BYTES = 256
MAX_INTEGER = 2**53 - 1

_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_KEYWORDS = {
    "$schema", "type", "properties", "required", "additionalProperties", "items",
    "minProperties", "maxProperties", "minItems", "maxItems", "minLength",
    "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "enum", "const", "format", "title", "description", "default", "examples",
    "deprecated", "readOnly", "writeOnly", "x-mcp-header",
}
_ERROR_NAMES = {
    -32700: "ParseError",
    -32600: "InvalidRequest",
    -32601: "MethodNotFound",
    -32602: "InvalidParams",
    -32603: "InternalError",
    -32020: "HeaderMismatch",
    -32023: "NotFound",
    -32024: "Forbidden",
    -32025: "ResourceExhausted",
    -32026: "Unsupported",
    -32027: "CallbackEndpointError",
}
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]{1,9})?(?:[Zz]|[+-][0-9]{2}:[0-5][0-9])"
)
_T = TypeVar("_T")


class EventSession(Protocol):
    """A pinned, already-authorized session, not an arbitrary-RPC client."""

    def check(self) -> None: ...

    async def list_events(self, cursor: str | None = None) -> dict: ...

    async def poll_events(
        self, name: str, arguments: dict, cursor: str | None,
        max_events: int, input_schema: dict | bool,
    ) -> dict: ...


class EventHooks(Protocol):
    async def emit(self, event: str, data: dict) -> Any: ...


class EventCheckpoint(Protocol):
    """Host-owned storage; key is already scoped to principal and subscription."""

    async def load(self, key: str) -> str | None: ...

    async def save(self, key: str, cursor: str) -> None: ...

    async def clear(self, key: str) -> None: ...


class _Stop(Exception):
    """Only local reasons and bounded numeric codes cross this boundary."""

    def __init__(self, reason: str, code: int | None = None, kind: str = "error"):
        super().__init__(reason)
        self.reason, self.code, self.kind = reason, code, kind


def _json_copy(value: Any, byte_limit: int, reason: str) -> Any:
    """Bound plain JSON before copying; never invoke custom serializers/repr."""
    nodes, size = 0, 0

    def visit(item: Any, depth: int) -> None:
        nonlocal nodes, size
        nodes += 1
        if depth > MAX_JSON_DEPTH or nodes > MAX_JSON_NODES:
            raise _Stop(reason)
        kind = type(item)
        if kind in (dict, list):
            if len(item) > MAX_JSON_NODES:
                raise _Stop(reason)
            size += 2 + max(0, len(item) - 1)
            if kind is dict:
                for key, child in item.items():
                    if type(key) is not str:
                        raise _Stop(reason)
                    visit(key, depth + 1)
                    size += 1
                    visit(child, depth + 1)
            else:
                for child in item:
                    visit(child, depth + 1)
        else:
            if kind not in (str, int, float, bool, type(None)):
                raise _Stop(reason)
            if kind is int and abs(item) > MAX_INTEGER:
                raise _Stop(reason)
            if kind is float and not math.isfinite(item):
                raise _Stop(reason)
            if kind is str and len(item) > byte_limit:
                raise _Stop(reason)
            try:
                size += len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
            except UnicodeError:
                raise _Stop(reason) from None
        if size > byte_limit:
            raise _Stop(reason)

    visit(value, 0)
    return json.loads(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _string(value: Any, limit: int, reason: str, *, empty: bool = False) -> str:
    if type(value) is not str or (not value and not empty) or len(value) > limit:
        raise _Stop(reason)
    try:
        if len(value.encode("utf-8")) > limit:
            raise _Stop(reason)
    except UnicodeError:
        raise _Stop(reason) from None
    return value


@dataclass(frozen=True)
class EventSubscription:
    """One explicit host-approved subscription; arguments never enter envelopes."""

    server: str
    name: str
    arguments: dict = field(repr=False)
    min_poll_ms: int = 1000
    subscription_id: str = field(default_factory=lambda: uuid4().hex, init=False)

    def __post_init__(self) -> None:
        try:
            _string(self.server, MAX_IDENTIFIER_BYTES, "invalid_subscription")
            _string(self.name, MAX_IDENTIFIER_BYTES, "invalid_subscription")
            if (
                type(self.arguments) is not dict
                or type(self.min_poll_ms) is not int
                or not 1 <= self.min_poll_ms <= MAX_INTEGER
            ):
                raise _Stop("invalid_subscription")
            object.__setattr__(
                self, "arguments",
                _json_copy(self.arguments, MAX_ARGUMENT_BYTES, "invalid_subscription"),
            )
        except _Stop:
            raise ValueError("Invalid Events subscription") from None

    def envelope(self, kind: str) -> dict:
        if kind not in {"occurrence", "gap", "terminated", "error"}:
            raise ValueError("Invalid Events envelope kind")
        return {
            "server": self.server,
            "name": self.name,
            "subscription_id": self.subscription_id,
            "delivery": "poll",
            "kind": kind,
            "untrusted": True,
        }


def _timestamp(value: Any) -> bool:
    # Bounded, timezone-bearing ISO 8601/RFC 3339 subset; no leap seconds.
    if type(value) is not str or len(value) > 64 or not _TIMESTAMP.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value.upper())
        return True
    except ValueError:
        return False


_FORMATS = FormatChecker(formats=())
_FORMATS.checks("date-time")(lambda value: type(value) is not str or _timestamp(value))


def _no_retrieval(uri: str) -> Any:
    raise NoSuchResource(ref=uri)


def _validator(schema: Any) -> Draft202012Validator:
    schema = _json_copy(schema, MAX_SCHEMA_BYTES, "schema_bounds")
    nodes = 0

    def inspect(part: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > MAX_SCHEMA_DEPTH or nodes > MAX_SCHEMA_NODES:
            raise _Stop("schema_bounds")
        if type(part) is bool:
            return
        if type(part) is not dict or part.keys() - _KEYWORDS:
            raise _Stop("unsupported_schema", -32026)
        if part.get("$schema", _DIALECT) not in (_DIALECT, _DIALECT + "#"):
            raise _Stop("unsupported_schema", -32026)
        if "format" in part and part["format"] != "date-time":
            raise _Stop("unsupported_schema", -32026)
        if "x-mcp-header" in part:
            # Transport-specific annotation rules remain the adapter's job.
            _string(part["x-mcp-header"], 128, "unsupported_schema")
        if "enum" in part and (
            type(part["enum"]) is not list or len(part["enum"]) > 32
        ):
            raise _Stop("schema_bounds")
        if "properties" in part:
            if type(part["properties"]) is not dict or len(part["properties"]) > 64:
                raise _Stop("schema_bounds")
            for child in part["properties"].values():
                inspect(child, depth + 1)
        for key in ("items", "additionalProperties"):
            if key in part:
                inspect(part[key], depth + 1)

    inspect(schema, 0)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise _Stop("invalid_schema", -32026) from None
    return Draft202012Validator(
        schema, registry=Registry(retrieve=_no_retrieval), format_checker=_FORMATS,
    )


def _check(session: EventSession) -> None:
    try:
        session.check()
    except ValueError:
        raise _Stop("session_stale", kind="terminated") from None
    except Exception:  # noqa: BLE001 - untrusted adapter error text must not escape.
        raise _Stop("session_check_failed", kind="terminated") from None


async def _await(
    session: EventSession, operation: Callable[[], Awaitable[_T]],
    timeout: float | None,
) -> _T:
    # Factories avoid leaking unawaited coroutines when a pre-check refuses.
    _check(session)
    try:
        async with asyncio.timeout(timeout):
            result = await operation()
    except asyncio.CancelledError:
        raise
    except Exception:
        _check(session)
        raise
    _check(session)
    return result


async def _request(
    session: EventSession, operation: Callable[[], Awaitable[dict]],
) -> dict:
    try:
        return await _await(session, operation, REQUEST_TIMEOUT_SECONDS)
    except _Stop:
        raise
    except (MCP_ERROR_CLASS, MCPProtocolError) as exc:
        code = exc.code if isinstance(exc, MCPProtocolError) else exc.error.code
        if type(code) is not int or not -(2**31) <= code < 2**31:
            code = None
        kind = "terminated" if code in {-32023, -32024, -32026} else "error"
        raise _Stop("protocol_error", code, kind) from None
    except TimeoutError:
        raise _Stop("request_timeout") from None
    except Exception:  # noqa: BLE001 - replace remote exception text at the hook boundary.
        raise _Stop("request_failed") from None


def _result(value: Any, limit: int) -> dict:
    value = _json_copy(value, limit, "response_bounds")
    if (
        type(value) is not dict or value.get("resultType") != "complete"
        or "error" in value
        or ("_meta" in value and type(value["_meta"]) is not dict)
    ):
        raise _Stop("invalid_result")
    return value


def _cursor(value: Any) -> str | None:
    return (
        None if value is None
        else _string(value, MAX_CURSOR_BYTES, "invalid_cursor", empty=True)
    )


async def browse_event_types(session: EventSession) -> list[dict]:
    """Return a bounded directory of *untrusted metadata*, never occurrences.

    Accept only a bound, negotiated session. Finish pagination and reject
    ambiguity before exposing any entries. Browsing never starts a poll.
    """
    cursor, total_bytes = None, 0
    cursors: set[str] = set()
    directory = {}
    for _ in range(MAX_REGISTRY_PAGES):
        page = _result(
            await _request(session, partial(session.list_events, cursor=cursor)),
            MAX_PAGE_BYTES,
        )
        total_bytes += len(
            json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if total_bytes > MAX_REGISTRY_BYTES:
            raise _Stop("registry_bounds")
        events = page.get("events")
        if type(events) is not list or len(events) + len(directory) > MAX_REGISTRY_EVENTS:
            raise _Stop("invalid_registry")
        for descriptor in events:
            if type(descriptor) is not dict:
                raise _Stop("invalid_descriptor")
            name = _string(
                descriptor.get("name"), MAX_IDENTIFIER_BYTES, "invalid_descriptor",
            )
            delivery = descriptor.get("delivery")
            if (
                type(delivery) is not list or not 1 <= len(delivery) <= 3
                or any(
                    type(mode) is not str or mode not in {"poll", "push", "webhook"}
                    for mode in delivery
                )
                or len(set(delivery)) != len(delivery)
                or any(
                    type(descriptor.get(key)) not in (dict, bool)
                    for key in ("inputSchema", "payloadSchema")
                )
                or ("description" in descriptor and type(descriptor["description"]) is not str)
                or ("_meta" in descriptor and type(descriptor["_meta"]) is not dict)
            ):
                raise _Stop("invalid_descriptor")
            if name in directory:
                raise _Stop("duplicate_event_name")
            directory[name] = {k: descriptor[k] for k in ("name", "delivery", "inputSchema", "payloadSchema")}
        cursor = _cursor(page.get("nextCursor"))
        if cursor is None:
            return list(directory.values())
        if cursor in cursors:
            raise _Stop("registry_cursor_cycle")
        cursors.add(cursor)
    raise _Stop("registry_page_limit")


async def _contract(
    subscription: EventSubscription, session: EventSession, arguments: dict,
) -> tuple[Draft202012Validator, Draft202012Validator]:
    directory = await browse_event_types(session)
    descriptor = next((d for d in directory if d["name"] == subscription.name), None)
    if descriptor is None:
        raise _Stop("event_not_found", -32023, "terminated")
    if "poll" not in descriptor["delivery"]:
        raise _Stop("poll_not_supported", -32026, "terminated")
    inputs = _validator(descriptor["inputSchema"])
    payloads = _validator(descriptor["payloadSchema"])
    if type(arguments) is not dict or not inputs.is_valid(arguments):
        raise _Stop("invalid_arguments", -32602)
    return inputs, payloads


def _batch(value: Any, name: str, validator: Draft202012Validator) -> dict:
    batch = _result(value, MAX_BATCH_BYTES)
    events = batch.get("events")
    if type(events) is not list or len(events) > MAX_EVENTS:
        raise _Stop("invalid_batch")
    if any(type(batch.get(key)) is not bool for key in ("truncated", "hasMore")):
        raise _Stop("invalid_batch")
    delay = batch.get("nextPollMs")
    if type(delay) is not int or not 0 <= delay <= MAX_INTEGER:
        raise _Stop("invalid_batch")
    batch["cursor"] = _cursor(batch.get("cursor"))
    for event in events:
        _json_copy(event, MAX_EVENT_BYTES, "event_bounds")
        if type(event) is not dict or event.get("name") != name:
            raise _Stop("invalid_occurrence")
        _string(event.get("eventId"), MAX_IDENTIFIER_BYTES, "invalid_occurrence")
        if not _timestamp(event.get("timestamp")) or type(event.get("data")) is not dict:
            raise _Stop("invalid_occurrence")
        if "_meta" in event and type(event["_meta"]) is not dict:
            raise _Stop("invalid_occurrence")
        if "cursor" in event:
            _cursor(event["cursor"])  # Never use occurrence cursors in poll mode.
        if not validator.is_valid(event["data"]):
            raise _Stop("invalid_payload")
    return batch


async def _emit(
    session: EventSession, hooks: EventHooks, envelope: dict, *, require_ack: bool = False,
) -> None:
    try:
        result = await _await(
            session, lambda: hooks.emit("mcp:event", deepcopy(envelope)),
            HOOK_TIMEOUT_SECONDS,
        )
        action = result.get("action") if type(result) is dict else getattr(result, "action", None)
        if action in ("deny", "ask_user") or result is False:
            raise _Stop("hook_denied")
        if require_ack and result is not True:
            raise _Stop("hook_unacknowledged")
    except _Stop:
        raise
    except Exception:  # noqa: BLE001 - a sink error can include private event data.
        raise _Stop("hook_failed") from None


async def _checkpoint_call(
    session: EventSession, operation: Callable[[], Awaitable[_T]],
) -> _T:
    try:
        return await _await(session, operation, CHECKPOINT_TIMEOUT_SECONDS)
    except _Stop:
        raise
    except Exception:  # noqa: BLE001 - a store exception may contain keys or cursors.
        raise _Stop("checkpoint_failed") from None


async def _run(
    sub: EventSubscription, session: EventSession,
    consume: Callable[[dict, list[dict]], Awaitable[dict | None]], *,
    checkpoint: EventCheckpoint | None = None, checkpoint_key: str | None = None,
    wait_from_now: bool = False,
) -> dict:
    """Shared bounded polling state machine; only the consumer delivers data."""
    _check(session)
    if (checkpoint is None) != (checkpoint_key is None):
        raise _Stop("invalid_checkpoint_config")
    if checkpoint is not None:
        _string(checkpoint_key, MAX_CURSOR_BYTES, "invalid_checkpoint_config")
    arguments = _json_copy(sub.arguments, MAX_ARGUMENT_BYTES, "invalid_arguments")
    inputs, payloads = await _contract(sub, session, arguments)
    cursor = None
    if checkpoint is not None:
        cursor = _cursor(await _checkpoint_call(
            session, lambda: checkpoint.load(checkpoint_key),
        ))
    seen: OrderedDict[str, None] = OrderedDict()
    backlog_cursors: set[str] = set()
    backlog_polls = no_progress = 0
    while True:
        for attempt in range(2):
            try:
                raw = await _request(session, partial(session.poll_events,
                    name=sub.name, arguments=deepcopy(arguments), cursor=cursor,
                    max_events=MAX_EVENTS, input_schema=deepcopy(inputs.schema),
                ))
                break
            except _Stop as stop:
                if stop.code != -32020 or attempt:
                    raise
                inputs, payloads = await _contract(sub, session, arguments)
        # Validate the ENTIRE batch, including duplicates, before any delivery.
        batch = _batch(raw, sub.name, payloads)
        fresh = batch["cursor"]
        if wait_from_now:
            if batch["truncated"] and fresh is not None:
                _check(session)
                return {"status": "gap"}
            # ext-events c77b8439: null -> now, not historical replay. A
            # replayable bootstrap must be empty, including after nonreplay.
            if cursor is None and fresh is not None and (
                batch["events"] or batch["hasMore"]
            ):
                raise _Stop("invalid_bootstrap")
        pending = {}
        for event in batch["events"]:
            if event["eventId"] not in seen:
                pending.setdefault(event["eventId"], event)
        if batch["hasMore"]:
            backlog_polls += 1
            if backlog_polls > MAX_BACKLOG_POLLS:
                raise _Stop("backlog_limit")
            if batch["truncated"] and fresh is not None:
                backlog_cursors.clear()
            else:
                if cursor is not None:
                    backlog_cursors.add(cursor)
                if fresh is not None and fresh in backlog_cursors:
                    raise _Stop("poll_cursor_cycle")
            no_progress = no_progress + 1 if fresh == cursor and not pending else 0
            if no_progress >= MAX_NO_PROGRESS_POLLS:
                raise _Stop("poll_no_progress")
        else:
            backlog_polls = no_progress = 0
            backlog_cursors.clear()
        result = await _await(
            session, partial(consume, batch, list(pending.values())), None,
        )
        if result is not None:
            return result
        _check(session)
        if checkpoint is not None:
            if fresh is not None:
                await _checkpoint_call(
                    session, partial(checkpoint.save, checkpoint_key, fresh),
                )
            elif cursor is not None:
                await _checkpoint_call(
                    session, lambda: checkpoint.clear(checkpoint_key),
                )
        cursor = fresh
        for event_id in pending:
            # A waiter must not forget progress IDs and later accept them as
            # terminal. Stop at the bound instead of evicting that evidence.
            if wait_from_now and len(seen) >= MAX_DEDUP_IDS:
                raise _Stop("dedup_limit")
            seen[event_id] = None
            if len(seen) > MAX_DEDUP_IDS:
                seen.popitem(last=False)
        # Yield between immediate backlog polls; no floor/recommendation here.
        # For ordinary polls there is deliberately NO downward delay clamp.
        delay = 0 if batch["hasMore"] else max(sub.min_poll_ms, batch["nextPollMs"])
        await _await(session, partial(sleep, delay / 1000), None)


def _failure(stop: _Stop) -> dict:
    report = {"reason": stop.reason}
    if stop.code is not None:
        report["error"] = {
            "code": stop.code,
            "message": _ERROR_NAMES.get(stop.code, "ProtocolError"),
        }
    return report


async def wait_for_occurrence(
    sub: EventSubscription, session: EventSession, match: dict,
) -> dict:
    """Wait from now for one validated occurrence, without hooks or storage.

    Match all top-level data fields by presence and exact scalar type/value
    (including distinct bool/int/float types). An empty match accepts the next
    occurrence of the approved name and arguments. No cursor or payload leaves
    this API. Replayable null-cursor bootstraps must be empty; gaps stop before
    any occurrence in that batch. Deduplication never evicts IDs during a wait:
    exceeding its bound stops rather than permitting changed duplicates.

    The host owns approval, the overall timeout and lifetime. Session checks
    consult current authorization around awaits and immediately before a match
    is returned. Cancellation propagates. Each invocation is new, not durable.
    """
    try:
        _check(session)
        match = _json_copy(match, MAX_ARGUMENT_BYTES, "invalid_match")
        if type(match) is not dict or any(
            type(value) not in (str, int, float, bool, type(None))
            for value in match.values()
        ):
            raise _Stop("invalid_match")

        async def select(batch: dict, events: list[dict]) -> dict | None:
            for event in events:
                data = event["data"]
                if all(
                    key in data and type(data[key]) is type(value) and data[key] == value
                    for key, value in match.items()
                ):
                    return {
                        "status": "observed",
                        "eventId": event["eventId"],
                        "eventTimestamp": event["timestamp"],
                        "untrusted": True,
                    }
            return None

        result = await _run(sub, session, select, wait_from_now=True)
        _check(session)
        return result
    except _Stop as stop:
        return {"status": stop.kind, **_failure(stop)}


async def observe(
    sub: EventSubscription, session: EventSession, hooks: EventHooks, *,
    checkpoint: EventCheckpoint | None = None, checkpoint_key: str | None = None,
) -> dict:
    """Poll until stopped and return a sanitized terminal report.

    Session methods return wire result dicts and raise MCPProtocolError (or SDK
    MCP errors). A HeaderMismatch rediscovery/revalidation retries that poll only
    once, preserving arguments/cursor. Other errors stop without reconnect.
    Checkpoint and its host-scoped key must be supplied together. Null cursors
    are never saved; a transition to nonreplay clears the prior checkpoint.
    Idle batches also advance. Terminal reports are best-effort, not retried;
    a stale session receives no further hook deliveries. Cancellation propagates.
    """
    try:
        async def deliver(batch: dict, events: list[dict]) -> None:
            if batch["truncated"] and batch["cursor"] is not None:
                await _emit(
                    session, hooks, {**sub.envelope("gap"), "truncated": True},
                    require_ack=checkpoint is not None,
                )
            for event in events:
                await _emit(session, hooks, {
                    **sub.envelope("occurrence"),
                    "eventId": event["eventId"],
                    # Core owns top-level timestamp (receipt time).
                    "eventTimestamp": event["timestamp"],
                    "payload": event["data"],
                }, require_ack=checkpoint is not None)

        return await _run(
            sub, session, deliver, checkpoint=checkpoint, checkpoint_key=checkpoint_key,
        )
    except _Stop as stop:
        report = {
            **sub.envelope(stop.kind), "state": "stopped", **_failure(stop),
        }
        try:
            await _emit(session, hooks, report)
        except _Stop:
            pass  # No retries or remote exception text from a failing sink.
        return report