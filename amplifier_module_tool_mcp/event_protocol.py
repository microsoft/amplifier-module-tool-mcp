"""Events negotiation and stdio RPCs on one already-open SDK session."""

from __future__ import annotations

from inspect import signature
from typing import TYPE_CHECKING, Any

from mcp import ClientSession, types
from pydantic import TypeAdapter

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


class StdioEventSession:
    """Only list and poll; no tool, reconnect, or general RPC capability."""

    def __init__(self, client: MCPClient):
        self.client = client
        self.session = client.session
        if self.session is None or not client._events_negotiated:
            raise ValueError("Events was not negotiated")
        self.discovery = self.session.discover_result
        self.binding = client.approval_binding()
        self.check()

    def check(self) -> None:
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
        result = await self.session.send_request(
            types.Request[dict, str](method=method, params=params),
            _RESULT,
            request_read_timeout_seconds=min(30, self.client.read_timeout_seconds or 30),
        )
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