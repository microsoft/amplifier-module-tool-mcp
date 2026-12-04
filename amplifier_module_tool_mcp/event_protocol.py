"""Events negotiation and stdio RPCs on one already-open SDK session."""

from __future__ import annotations

from copy import copy
from inspect import signature
from typing import TYPE_CHECKING, Any

from mcp import ClientSession, types
from pydantic import TypeAdapter

from .approval_binding import require_current
from .sdk_compat import is_modern_protocol_version

if TYPE_CHECKING:
    from .client import MCPClient

EVENTS = "io.modelcontextprotocol/events"
_RESULT = TypeAdapter(dict[str, Any])


def event_session_options(enabled: bool) -> dict:
    """Do not change the session constructor or wire behavior on SDK 1.x."""
    if enabled and "extensions" in signature(ClientSession).parameters:
        return {"extensions": {EVENTS: {}}}
    return {}


def declares_events(session: ClientSession, version: str | None) -> bool:
    if not is_modern_protocol_version(version) or session.discover_result is None:
        return False
    extensions = session.discover_result.capabilities.extensions or {}
    settings = extensions.get(EVENTS)
    return isinstance(settings, dict) and type(settings.get("listChanged", False)) is bool


class _EventGuard:
    """A latched, binding-local veto; never connection-wide authority."""

    def __init__(self, is_current, parent):
        if not callable(is_current):
            raise TypeError("The Events owner check must be callable")
        self.is_current, self.parent, self.active = is_current, parent, True

    def check(self):
        if not self.active:
            raise ValueError("The Events owner is no longer current")
        try:
            if self.parent is not None:
                self.parent.check()
            require_current(self)
        except ValueError:
            self.active = False
            raise ValueError("The Events owner is no longer current") from None


class _GuardedEvents:
    _guard = None

    def with_guard(self, is_current):
        """Narrow this exact binding with a synchronous, nonblocking owner veto.

        Only exact True admits a call. Failure, exceptions and async results
        permanently expire this grant and its descendants, not the connection.
        The host must keep the predicate side-effect-free. No request already
        sent can be retracted.
        """
        self.check()
        guard = _EventGuard(is_current, self._guard)
        # Do not call the constructor: it could capture a replacement session
        # or fresh approval facts instead of preserving the original binding.
        restricted = copy(self)
        restricted._guard = guard
        restricted.check()
        return restricted

    def _check_guard(self):
        if self._guard is not None:
            self._guard.check()


class StdioEventSession(_GuardedEvents):
    """Only list and poll; no tool, reconnect, or general RPC capability.

    Owner vetoes are checked at SDK invocation and after results/errors. Unlike
    HTTP, stdio cannot stop bytes already accepted into the SDK's pipe queue.
    """

    def __init__(self, client: MCPClient):
        self.client = client
        self.session = client.session
        if self.session is None or not client._events_negotiated:
            raise ValueError("Events was not negotiated")
        self.discovery = self.session.discover_result
        self.binding = client.approval_binding()
        self.check()

    def check(self) -> None:
        self._check_guard()
        if (
            self.client.session is not self.session
            or self.client._shutdown_event.is_set()
            or self.session.discover_result is not self.discovery
            or not declares_events(self.session, self.client.protocol_version)
            or self.client.approval_binding() != self.binding
        ):
            raise ValueError("Events connection changed")

    def checkpoint_identity(self) -> str:
        self.check()
        # Hash of the *spawned* command, args, full effective environment,
        # working directory and protocol, never just the configured alias.
        return self.binding["key"]

    async def _request(self, method: str, params: dict) -> dict:
        self.check()
        try:
            result = await self.session.send_request(
                types.Request[dict, str](method=method, params=params),
                _RESULT,
                request_read_timeout_seconds=min(30, self.client.read_timeout_seconds or 30),
            )
        except Exception:
            # SDK validation errors can contain peer bytes too. Preserve the
            # ordinary unguarded error path, but never report a revoked result.
            self._check_guard()
            raise
        self.check()
        return result

    async def list_events(self, cursor: str | None = None) -> dict:
        return await self._request("events/list", {} if cursor is None else {"cursor": cursor})

    async def poll_events(
        self, name: str, arguments: dict, cursor: str | None, max_events: int, input_schema
    ) -> dict:
        # x-mcp-header applies only to Streamable HTTP.
        return await self._request(
            "events/poll",
            {"name": name, "arguments": arguments, "cursor": cursor, "maxEvents": max_events},
        )