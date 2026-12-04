"""One approved tool call waits on one already-bound Events connection."""

from __future__ import annotations

import asyncio
import json
from contextvars import copy_context

from amplifier_core import ToolResult

from .event_observer import EventSubscription, wait_for_occurrence

MAX_WAITS = 4
MAX_SECONDS = 300


def _failure(reason: str) -> ToolResult:
    return ToolResult(success=False, error={"message": reason})


class EventWaitTool:
    name = "mcp_event_wait"
    description = (
        "With one-time host approval, wait from now for one occurrence of a named "
        "MCP event. Sends arguments to the server; match tests top-level payload "
        "fields locally. An observation is not proof that a job finished. "
        "Timeout, gaps or cancellation do not stop or change the remote job."
    )

    def __init__(self, coordinator, sessions: dict):
        self._coordinator = coordinator
        self._sessions = dict(sessions)
        self._active: set[asyncio.Task] = set()
        self._closed = False

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object", "additionalProperties": False,
            "required": ["server", "name", "arguments"],
            "properties": {
                "server": {"type": "string", "enum": sorted(self._sessions)},
                "name": {"type": "string", "minLength": 1, "maxLength": 256},
                "arguments": {"type": "object", "description": "Exact Events subscription arguments for this server."},
                "match": {
                    "type": "object", "maxProperties": 8,
                    "additionalProperties": {"type": ["string", "integer", "boolean", "null"]},
                    "description": "Optional AND of exact top-level data fields. Not a server-side filter.",
                },
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_SECONDS, "default": 60},
            },
        }

    async def execute(self, input: dict) -> ToolResult:
        if self._closed or len(self._active) >= MAX_WAITS:
            return _failure("Wait tool closed or at capacity")
        try:
            if type(input) is not dict or input.keys() - self.input_schema["properties"].keys():
                raise ValueError
            sub = EventSubscription(input["server"], input["name"], input["arguments"])
            bound = self._sessions[sub.server]
            seconds = input.get("timeout_seconds", 60)
            if type(seconds) is not int or not 1 <= seconds <= MAX_SECONDS:
                raise ValueError
            match = input.get("match", {})
            if type(match) is not dict or len(match) > 8 or any(
                type(k) is not str or not 0 < len(k) <= 128
                or type(v) not in (str, int, bool, type(None))
                or (type(v) is str and len(v) > 512)
                or (type(v) is int and abs(v) > 2**53 - 1)
                for k, v in match.items()
            ):
                raise ValueError
            match = match.copy()  # scalars only; sub already copied its arguments
            selection = json.dumps(
                {"server": sub.server, "name": sub.name, "arguments": sub.arguments,
                 "match": match, "timeout_seconds": seconds},
                ensure_ascii=True, sort_keys=True, allow_nan=False,
            )
            if len(selection) > 4096:
                raise ValueError  # refuse rather than truncate what the host approves
        except (TypeError, KeyError, ValueError):
            return _failure("Invalid wait selection or unavailable server")

        approval = self._coordinator.approval_system
        if approval is None:
            return _failure("No host approval system for an Events wait")
        # A transport worker can have a different task-local activation.
        # Evaluate host fencing in the originating call's captured context,
        # never the worker's context or a later host acquisition.
        coordinator = self._coordinator
        activation = coordinator.get_capability("live.activation")
        origin = copy_context() if activation is not None else None

        def owner_current():
            return coordinator.get_capability("live.activation") is activation and (
                activation is None or origin.run(lambda: activation.current_valid is True)
            )

        # Pin the approval channel before yielding to another execution.
        # Only cancel this wait on unmount, not the caller's parent execution.
        deadline = asyncio.get_running_loop().time() + seconds
        task = asyncio.create_task(self._run(bound, sub, match, seconds, selection, approval, deadline, owner_current))
        self._active.add(task)
        try:
            return await task
        finally:
            self._active.discard(task)

    async def _run(self, bound, sub, match, seconds, selection, approval, deadline, owner_current) -> ToolResult:
        coordinator = self._coordinator
        loop = asyncio.get_running_loop()
        owner = asyncio.current_task()
        budget = asyncio.timeout_at(deadline)

        def current() -> bool:
            return (
                not self._closed and not owner.cancelling()
                and not coordinator.cancellation.is_cancelled
                and coordinator.approval_system is approval
                and loop.time() < deadline and owner_current()
            )

        try:
            bound.check()
            if not current():
                return _failure("Wait no longer authorized")
            async with budget:
                # No implicit 'continue': the host must explicitly allow this
                # immutable selection before we list a directory or poll.
                answer = await approval.request_approval(
                    prompt="Allow the Events directory lookup and bounded poll wait below? "
                           "The server receives 'name' and 'arguments'; 'match' filters locally.\n" + selection,
                    options=["allow", "deny"], timeout=seconds, default="deny",
                )
                if type(answer) is not str or answer != "allow" or not current():
                    return _failure("Wait not approved or no longer current")
                session = bound.with_guard(current)
                outcome = await wait_for_occurrence(sub, session, match)
                session.check()  # never release stale observation bytes
                if outcome["status"] in {"observed", "gap"}:
                    return ToolResult(success=True, output=outcome)
                return ToolResult(success=False, output=outcome, error={"message": "Observation stopped"})
        except TimeoutError:
            if budget.expired():
                return ToolResult(success=True, output={"status": "timeout"})
            return _failure("Approval or observation unavailable")
        except Exception:  # noqa: BLE001 - an approval/adapter error may include credentials or event data.
            return _failure("Wait unavailable, refused or no longer current")

    def retire(self):
        self._closed = True
        for task in self._active:
            task.cancel()

    async def stop(self):
        self.retire()
        await asyncio.gather(*self._active, return_exceptions=True)