"""Module-to-module access to Skills on an admitted, negotiated MCP session."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from inspect import signature
from typing import TYPE_CHECKING, Any

from mcp import ClientSession, types
from pydantic import TypeAdapter

from .sdk_compat import is_modern_protocol_version

if TYPE_CHECKING:
    from .client import MCPClient
    from .streamable_http_client import MCPStreamableHTTPClient

CHANNEL = "mcp.skills.providers"
SKILLS = "io.modelcontextprotocol/skills"
_RESULT = TypeAdapter(dict[str, Any])
# Metadata pages remain bounded independently of file content. A resources/read
# may contain an entire 16 MiB skill: JSON escapes cost up to six wire bytes per
# raw UTF-8 byte (more than base64's 4/3), plus room for the result envelope.
MAX_METADATA_JSON_BYTES = 4 * 1024 * 1024
MAX_READ_JSON_BYTES = 6 * 16 * 1024 * 1024 + MAX_METADATA_JSON_BYTES


def result_byte_limit(method: str) -> int:
    return MAX_READ_JSON_BYTES if method == "resources/read" else MAX_METADATA_JSON_BYTES


def _validate_result(result: dict, method: str) -> None:
    if (
        result.get("resultType") != "complete"
        or type(result.get("ttlMs")) is not int
        or result["ttlMs"] < 0
        or result.get("cacheScope") not in ("public", "private")
        or ("_meta" in result and type(result["_meta"]) is not dict)
    ):
        raise ValueError("MCP Skills request did not return complete cache metadata")
    if method == "skills/list" and "nextCursor" in result and type(result["nextCursor"]) is not str:
        raise ValueError("MCP Skills request returned an invalid cursor")
    # Read wire bytes are already bounded by the transport. Do not serialize a
    # potentially 96 MiB escaped result a second time merely to count it.
    if method == "resources/read":
        return
    # Metadata-only stdio bounds are post-parse canonical JSON sizes, not RSS.
    size = 0
    for chunk in json.JSONEncoder(ensure_ascii=True).iterencode(result):
        size += len(chunk.encode("utf-8"))
        if size > result_byte_limit(method):
            raise ValueError("MCP Skills result exceeds the supported envelope size")


def session_options(enabled: bool) -> dict:
    if enabled and "extensions" in signature(ClientSession).parameters:
        return {"extensions": {SKILLS: {}}}
    return {}


def negotiated(session: ClientSession, options: dict) -> bool:
    if not options or not is_modern_protocol_version(session.protocol_version):
        return False
    caps = session.server_capabilities
    declarations = getattr(caps, "extensions", None)
    return (
        getattr(caps, "resources", None) is not None
        and isinstance(declarations, dict)
        and isinstance(declarations.get(SKILLS), dict)
    )


class BoundSkills:
    """No reconnect, retry, URL fetching, or generic RPC on the public interface."""

    def __init__(
        self,
        session: ClientSession,
        current: Callable[[], bool],
        timeout: float | None,
        scope: Callable[[], AbstractContextManager] = nullcontext,
    ):
        self.__session = session
        self.__check = current
        self.__scope = scope
        self.__timeout = min(timeout or 30.0, 30.0)

    def _current(self) -> bool:
        if self.__session is not None:
            try:
                current = self.__check() is True
            except (ValueError, TypeError, AttributeError):
                current = False
            if current:
                return True
            self._revoke()
        return False

    def _revoke(self) -> None:
        # A retired handle retained by a cache should not retain the transport,
        # process environment or authentication state through bound methods.
        self.__session = self.__scope = self.__check = None

    async def __send(self, request: Any) -> dict:
        if not self._current():
            raise ValueError("MCP Skills connection is no longer current")
        try:
            with self.__scope():
                result = await self.__session.send_request(
                    request, _RESULT, request_read_timeout_seconds=self.__timeout
                )
        except Exception:  # noqa: BLE001 -- sanitize peer/SDK diagnostics, not cancellation.
            # Neither a peer error nor an SDK exception is safe to return: both
            # can carry private content. Cancellation must still propagate.
            result = None
        if not self._current():
            raise ValueError("MCP Skills connection changed during the request")
        if not isinstance(result, dict) or result.get("resultType") != "complete":
            raise ValueError("MCP Skills request did not return a complete result")
        _validate_result(result, request.method)
        return result

    async def list_page(self, cursor: str | None = None) -> dict:
        if cursor is not None and not isinstance(cursor, str):
            raise ValueError("Expected a string cursor")
        params = {} if cursor is None else {"cursor": cursor}
        return await self.__send(
            types.Request[dict, str](method="skills/list", params=params)
        )

    async def get(self, uri: str) -> dict:
        if not isinstance(uri, str) or not uri:
            raise ValueError("Expected an MCP skill URI")
        return await self.__send(
            types.Request[dict, str](method="skills/get", params={"uri": uri})
        )

    async def read(self, uri: str) -> dict:
        if not isinstance(uri, str) or not uri:
            raise ValueError("Expected an MCP resource URI")
        return await self.__send(
            types.ReadResourceRequest(params=types.ReadResourceRequestParams(uri=uri))
        )


class SkillsProvider:
    def __init__(self, clients: dict[str, MCPClient | MCPStreamableHTTPClient]):
        # Live handles belong to the clients, not to a cached provider snapshot:
        # ordinary reconnects may negotiate a *new* handle for the same label.
        self.__clients = dict(clients)

    def servers(self) -> list[str]:
        return sorted(name for name in self.__clients if self.__live(name) is not None)

    def __live(self, label: str) -> BoundSkills | None:
        handle = getattr(self.__clients.get(label), "_skills", None)
        return handle if isinstance(handle, BoundSkills) and handle._current() else None

    def bind(self, label: str) -> BoundSkills:
        handle = self.__live(label)
        if handle is None:
            raise ValueError("MCP Skills server is unavailable")
        return handle

    def _close(self) -> None:
        for client in self.__clients.values():
            handle = getattr(client, "_skills", None)
            if isinstance(handle, BoundSkills):
                handle._revoke()
        self.__clients.clear()