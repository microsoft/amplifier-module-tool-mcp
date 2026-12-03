"""Streamable HTTP transport MCP client.

Protocol version handling (which MCP spec revision is negotiated during
the handshake) is delegated entirely to the underlying `mcp` SDK; this
module does not pin or assume a specific spec version.
"""

import asyncio
import logging
from contextlib import nullcontext
from typing import Any, Literal

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from amplifier_module_tool_mcp.discovery import (
    discover_prompts,
    discover_resources,
    discover_tools,
)
from amplifier_module_tool_mcp.reconnection import (
    CircuitBreaker,
    ReconnectionConfig,
    ReconnectionStrategy,
)
from amplifier_module_tool_mcp.sdk_compat import (
    MCP_ERROR_CLASS,
    MCPProtocolError,
    MRTRNotSupportedError,
    build_client_info,
    describe_mcp_error,
    extract_root_cause,
    is_modern_protocol_version,
    is_mrtr_unsupported_error,
    negotiate,
    supports_log_level_kwarg,
)

from .approval_binding import bind, check
from .client_options import (
    configuration_options,
    require_same_session,
    session_timeout_kwargs,
    validate_options,
)
from .http_approval import ApprovalSendStream, HTTPApprovalGuard

logger = logging.getLogger(__name__)

# Hard timeout (seconds) for the initial MCP handshake.
# Guards against servers that accept TCP connections but never respond,
# which would otherwise cause connect() to block indefinitely.
CONNECTION_TIMEOUT = 30.0


class MCPStreamableHTTPClient:
    """
    MCP client using Streamable HTTP transport.

    This is the HTTP transport that replaces HTTP+SSE in newer MCP
    specifications. It uses a single endpoint for both POST and GET
    requests with optional SSE streaming. Protocol version negotiation
    is handled entirely by the underlying `mcp` SDK.
    """

    def __init__(
        self,
        server_name: str,
        url: str,
        headers: dict[str, str] | None = None,
        reconnection_config: ReconnectionConfig | None = None,
        *,
        redact_connection_details: bool = False,
        discovery: Literal["all", "tools"] = "all",
        read_timeout_seconds: float | None = None,
        offer_skills: bool = False,
    ):
        """
        Initialize Streamable HTTP MCP client.

        Args:
            server_name: Unique name for this server
            url: HTTP endpoint URL
            headers: Optional HTTP headers
            reconnection_config: Reconnection configuration
            redact_connection_details: Hide transient transport details in diagnostics
            discovery: Discover all capabilities (default), or only paginated tools
            read_timeout_seconds: Optional positive SDK session read timeout
            offer_skills: Host-admitted opt-in to the static-principal Skills profile
        """
        validate_options(discovery, read_timeout_seconds)
        if type(offer_skills) is not bool:
            raise ValueError("MCP offer_skills must be a boolean")
        self.offer_skills = offer_skills
        self._skills = None
        self._skills_negotiated = False
        self.discovery = discovery
        self.read_timeout_seconds = read_timeout_seconds
        self.server_name = server_name
        self.url = url
        self.headers = headers or {}
        self.redact_connection_details = redact_connection_details
        self.session: ClientSession | None = None
        self.tools: list[dict[str, Any]] = []
        self.resources: list[dict[str, Any]] = []
        self.prompts: list[dict[str, Any]] = []
        self._connected = False

        # Negotiated protocol version (e.g. "2026-07-28", or a legacy
        # handshake version like "2025-03-26"). None until connect() has
        # run at least once. See `protocol_version` property.
        self._protocol_version: str | None = None

        # Desired log level, cached for the *next* ClientSession
        # construction. `logging/setLevel` was removed in 2026-07-28; on a
        # modern-negotiated session, log level can only be set at
        # ClientSession construction time (see `set_logging_level`).
        self._log_level: str | None = None

        # Background task for connection lifecycle
        self._connection_task: asyncio.Task | None = None
        self._ready_event = asyncio.Event()
        self._shutdown_event = asyncio.Event()
        # BaseException so we can store CancelledError if the task is cancelled
        self._connection_error: BaseException | None = None

        # Reconnection and health management
        self._reconnection_strategy = ReconnectionStrategy(reconnection_config)
        self._circuit_breaker = CircuitBreaker()
        self._connection_attempts = 0
        self._last_error: Exception | None = None
        self._retired = False
        self._approval_http = None

    def _approval_configuration(self):
        configuration = {"server": self.server_name, "url": self.url, "headers": self.headers}
        options = configuration_options(self.discovery, self.read_timeout_seconds)
        if options:
            configuration["client_options"] = options
        return configuration

    def approval_binding(self):
        if self._approval_http is None:
            raise ValueError("The HTTP connection has no send authorization guard")
        return self._approval_http.describe()

    def approval_scope(self, expected, tool_name, arguments, *, is_current=None):
        return bind(self, expected, tool_name, arguments, is_current=is_current)

    @property
    def is_connected(self) -> bool:
        """Check if client is connected."""
        return self._connected

    @property
    def protocol_version(self) -> str | None:
        """Negotiated MCP protocol version (e.g. "2026-07-28"), or None before connect()."""
        return self._protocol_version

    @property
    def health_status(self) -> dict[str, Any]:
        """Get health status of the connection."""
        return {
            "server_name": self.server_name,
            "transport": "streamable-http",
            "url": self._diagnostic_url,
            "is_connected": self.is_connected,
            "circuit_breaker_state": self._circuit_breaker.state,
            "connection_attempts": self._connection_attempts,
            "tools_discovered": len(self.tools),
            "resources_discovered": len(self.resources),
            "prompts_discovered": len(self.prompts),
            "last_error": (
                self._error_detail(self._last_error) if self._last_error else None
            ),
        }

    @property
    def _diagnostic_url(self) -> str:
        return "[private endpoint]" if self.redact_connection_details else self.url

    def _error_detail(self, error: BaseException) -> str:
        return type(error).__name__ if self.redact_connection_details else str(error)

    def _error_cause(self, error: BaseException) -> BaseException | None:
        return None if self.redact_connection_details else error

    def retire(self) -> None:
        """Permanently refuse future use; the owner still joins disconnect()."""
        self._retired = True

    def _require_active(self) -> None:
        if self._retired:
            raise RuntimeError(f"MCP connection '{self.server_name}' has been retired")

    async def _connection_task_impl(self) -> None:
        """Background task that owns the connection lifecycle.

        This task enters all context managers, stays alive until shutdown signal,
        then exits all contexts properly in the same task context.

        Error-handling notes
        --------------------
        * Uses ``except BaseException`` (not ``except Exception``) so that
          ``asyncio.CancelledError`` — which inherits from ``BaseException``,
          not ``Exception``, since Python 3.8 — is always caught.  Without
          this, a cancellation would bypass the ``_ready_event.set()`` call
          and leave ``connect()`` blocked forever.

        * Calls ``extract_root_cause()`` on the caught exception to unwrap
          ``ExceptionGroup`` values produced by anyio's TaskGroup.  This
          surfaces the real failure (e.g. "HTTP 502 Bad Gateway") instead of
          the opaque "unhandled errors in a TaskGroup (1 sub-exception)"
          message that previously appeared in logs.
        """
        try:
            # Use the current (non-deprecated) streamable_http_client API.
            # create_mcp_http_client applies MCP-recommended timeouts and
            # follow_redirects=True; custom headers are passed in here.
            async with create_mcp_http_client(
                headers=self.headers if self.headers else None
            ) as http_client:
                guard = HTTPApprovalGuard(self, http_client)
                self._approval_http = guard
                skills_options = {}
                if self.offer_skills:
                    from .http_skills import HTTPSkillsObserver
                    from .skills_provider import session_options

                    skills_options = session_options(True)
                    if skills_options:
                        guard.skills = HTTPSkillsObserver.attach(self, http_client, guard)
                    if guard.skills is None:
                        skills_options = {}
                async with streamable_http_client(
                    self.url, http_client=guard.transport
                ) as conn:
                    # Tolerate 2-tuple or 3-tuple unpacking.  The MCP SDK has
                    # historically returned ``(read, write)`` and now returns
                    # ``(read, write, get_session_id)``.  Callers downstream
                    # of this module pin different SDK versions, so we accept
                    # either shape rather than crashing on a TypeError.
                    if len(conn) == 3:
                        read, write, get_session_id = conn
                        self._get_session_id = get_session_id
                    elif len(conn) == 2:
                        read, write = conn
                        self._get_session_id = None
                    else:
                        raise RuntimeError(
                            f"Unexpected streamable_http_client return shape: "
                            f"{len(conn)}-tuple (expected 2 or 3)"
                        )

                    # Build ClientSession kwargs. `client_info` identifies
                    # this module (rather than the SDK's own "mcp/0.1.0"
                    # placeholder) to the server on both SDK majors.
                    # `log_level` is only accepted by mcp>=2.0 -- pass it
                    # only when supported and a level has been requested via
                    # a prior set_logging_level() call.
                    session_kwargs: dict[str, Any] = {
                        "client_info": build_client_info(),
                        **session_timeout_kwargs(self.read_timeout_seconds),
                        **skills_options,
                    }
                    if self._log_level is not None and supports_log_level_kwarg():
                        session_kwargs["log_level"] = self._log_level

                    async with ClientSession(read, ApprovalSendStream(write, guard), **session_kwargs) as session:
                        # Negotiate protocol version. On mcp>=2.0 this drives
                        # the full modern stateless handshake (server/discover
                        # + automatic legacy fallback); on mcp<2.0 (no
                        # negotiate_auto) it falls back to the legacy
                        # initialize() and logs that degradation once.
                        self._protocol_version = await negotiate(
                            session, server_name=self.server_name
                        )

                        self.session = session
                        guard.session = session
                        if guard.skills is not None:
                            from .skills_provider import BoundSkills, negotiated

                            self._skills_negotiated = negotiated(session, skills_options)
                            if self._skills_negotiated and guard.skills.adopt(session):
                                self._skills = BoundSkills(
                                    session, guard.skills.current, self.read_timeout_seconds,
                                    scope=guard.skills.call,
                                )
                                guard.skills.bound = self._skills
                            if self._skills is None:
                                guard.skills.close()
                                guard.skills = None
                        await self._discover_capabilities()
                        if guard.skills is not None and not guard.skills.static_current():
                            self._skills = None
                            guard.skills.close()
                            guard.skills = None
                        self._connected = True
                        self._circuit_breaker.record_success()
                        self._last_error = None
                        self._ready_event.set()

                        logger.info(
                            f"Connected to Streamable HTTP MCP server '{self.server_name}' "
                            f"at {self._diagnostic_url} (protocol {self._protocol_version or 'unknown'}) - "
                            f"discovered {len(self.tools)} tools, "
                            f"{len(self.resources)} resources, {len(self.prompts)} prompts"
                        )

                        # Stay alive until shutdown signal
                        await self._shutdown_event.wait()

                        logger.debug(
                            f"Shutting down connection to '{self.server_name}'"
                        )
                        # Exiting contexts here cleans up properly in THIS task

        except BaseException as e:
            # Unwrap anyio ExceptionGroup → real transport error for readable logs.
            root_cause = extract_root_cause(e)

            self._connection_error = root_cause
            self._connected = False

            # Only store as _last_error / record circuit-breaker failure for
            # genuine transport errors, not for external task cancellation.
            if not isinstance(e, asyncio.CancelledError):
                self._last_error = (
                    root_cause if isinstance(root_cause, Exception) else None
                )
                self._circuit_breaker.record_failure()

            # Always unblock connect() so it never hangs.
            self._ready_event.set()

            if isinstance(e, asyncio.CancelledError):
                logger.debug(f"Connection task for '{self.server_name}' was cancelled")
            else:
                logger.error(
                    f"Failed to connect to Streamable HTTP MCP server "
                    f"'{self.server_name}': {self._error_detail(root_cause)}"
                )

        finally:
            # Clear state
            if self._approval_http is not None and self._approval_http.skills is not None:
                self._approval_http.skills.close()
            self._skills = None
            self._skills_negotiated = False
            self.session = None
            self._approval_http = None
            self._connected = False
            logger.debug(f"Connection task for '{self.server_name}' completed")

    async def connect(self) -> None:
        """Connect to Streamable HTTP MCP server (starts background task)."""
        self._require_active()
        if self._connection_task is not None:
            return  # Already connected

        # Check circuit breaker
        if self._circuit_breaker.is_open():
            logger.warning(
                f"Circuit breaker is OPEN for '{self.server_name}' - blocking connection attempt"
            )
            raise RuntimeError(
                f"Circuit breaker is OPEN for server '{self.server_name}'"
            )

        self._connection_attempts += 1

        # Reset coordination
        self._ready_event.clear()
        self._shutdown_event.clear()
        self._connection_error = None

        # Start background task
        self._connection_task = asyncio.create_task(
            self._connection_task_impl(),
            name=f"mcp-http-{self.server_name}",
        )

        # The readiness waiter has no transport ownership and need not survive
        # cancellation. The separate connection task must be cancelled/joined.
        try:
            await asyncio.wait_for(
                self._ready_event.wait(),
                timeout=CONNECTION_TIMEOUT,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            self._connection_task.cancel()
            await asyncio.gather(self._connection_task, return_exceptions=True)
            self._connection_task = None
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise RuntimeError(
                f"Streamable HTTP MCP server '{self.server_name}' did not respond "
                f"within {CONNECTION_TIMEOUT:.0f}s (timed out connecting to {self._diagnostic_url})"
            )

        # Check for startup errors
        if self._connection_error:
            await self._connection_task
            self._connection_task = None
            raise RuntimeError(
                "Streamable HTTP MCP server connection failed: "
                f"{self._error_detail(self._connection_error)}"
            )
        self._require_active()

    async def _discover_capabilities(self) -> None:
        """Discover tools, resources, and prompts from server.

        Delegates to `amplifier_module_tool_mcp.discovery`, which follows
        pagination cursors to completion (a server returning `nextCursor`
        is no longer silently truncated) and is shared verbatim with
        `MCPClient` (stdio transport) so both transports stay in lockstep.
        """
        if not self.session:
            return

        # Only a negotiated modern Skills peer may be extension-only. Preserve
        # mandatory ordinary tool discovery on all default/legacy paths.
        caps = self.session.server_capabilities if self._skills_negotiated else None
        self.tools = (
            [] if caps is not None and caps.tools is None
            else await discover_tools(self.session)
        )
        if self.discovery == "tools":
            self.resources, self.prompts = [], []
            return
        self.resources = await discover_resources(
            self.session, server_name=self.server_name
        )
        self.prompts = (
            [] if caps is not None and caps.prompts is None
            else await discover_prompts(self.session, server_name=self.server_name)
        )

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any], *, reconnect: bool = True
    ) -> Any:
        """Call a tool; reconnect=False admits only the current connected session."""
        self._require_active()
        if type(reconnect) is not bool:
            raise ValueError("MCP reconnect must be a boolean")
        session = self.session
        check(self, tool_name, arguments)
        if not reconnect:
            require_same_session(self, session)
        elif not self._connected or not self.session:
            await self.connect()

        approval = check(self, tool_name, arguments, consume=True)
        if not reconnect:
            require_same_session(self, session)
        scope = (self._approval_http.call(tool_name, arguments, approval)
                 if self._approval_http is not None else nullcontext())
        try:
            with scope:
                result = await self.session.call_tool(tool_name, arguments=arguments)
            self._circuit_breaker.record_success()
            return result

        except MCP_ERROR_CLASS as e:
            # A well-formed JSON-RPC protocol error -- the server understood
            # the request and rejected it with a real error code. Preserve
            # code/message/data/explanation via MCPProtocolError so callers
            # (wrapper.py) can distinguish this from a transport failure.
            self._circuit_breaker.record_failure()
            self._last_error = e
            info = describe_mcp_error(e)
            logger.error(
                f"Tool call failed for '{tool_name}' on '{self.server_name}': "
                f"MCP error {info['code']} -- {info['explanation']}"
            )
            raise MCPProtocolError(
                f"Tool execution failed: {info['message']}",
                code=info["code"],
                message=info["message"],
                data=info["data"],
                explanation=info["explanation"],
            ) from e

        except Exception as e:
            self._circuit_breaker.record_failure()
            self._last_error = e

            if is_mrtr_unsupported_error(e):
                # The SDK's own message here ("pass allow_input_required=True
                # ... retry call_tool(..., input_responses=...)") is not
                # actionable by this caller -- this module exposes no such
                # parameters. Replace it with an honest statement of what
                # actually happened rather than an instruction the caller
                # cannot follow.
                message = (
                    f"MCP server '{self.server_name}' requires interactive "
                    f"input (MRTR / InputRequiredResult) to complete tool "
                    f"'{tool_name}'. This module does not yet support the "
                    f"multi-round-trip input protocol -- the call cannot be "
                    f"completed."
                )
                logger.error(message)
                raise MRTRNotSupportedError(message) from self._error_cause(e)

            logger.error(
                f"Tool call failed for '{tool_name}' on '{self.server_name}': "
                f"{self._error_detail(e)}"
            )
            raise RuntimeError(
                f"Tool execution failed: {self._error_detail(e)}"
            ) from self._error_cause(e)

    async def read_resource(self, uri: str) -> Any:
        """Read a resource from the MCP server."""
        self._require_active()
        if not self._connected or not self.session:
            await self.connect()

        try:
            result = await self.session.read_resource(uri=uri)
            self._circuit_breaker.record_success()
            return result

        except MCP_ERROR_CLASS as e:
            self._circuit_breaker.record_failure()
            self._last_error = e
            info = describe_mcp_error(e)
            logger.error(
                f"Resource read failed for '{uri}' on '{self.server_name}': "
                f"MCP error {info['code']} -- {info['explanation']}"
            )
            raise MCPProtocolError(
                f"Resource read failed: {info['message']}",
                code=info["code"],
                message=info["message"],
                data=info["data"],
                explanation=info["explanation"],
            ) from e

        except Exception as e:
            self._circuit_breaker.record_failure()
            self._last_error = e
            logger.error(
                f"Resource read failed for '{uri}' on '{self.server_name}': "
                f"{self._error_detail(e)}"
            )
            raise RuntimeError(
                f"Resource read failed: {self._error_detail(e)}"
            ) from self._error_cause(e)

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        """Get a prompt from the MCP server."""
        self._require_active()
        if not self._connected or not self.session:
            await self.connect()

        try:
            result = await self.session.get_prompt(name=name, arguments=arguments or {})
            self._circuit_breaker.record_success()
            return result

        except MCP_ERROR_CLASS as e:
            self._circuit_breaker.record_failure()
            self._last_error = e
            info = describe_mcp_error(e)
            logger.error(
                f"Get prompt failed for '{name}' on '{self.server_name}': "
                f"MCP error {info['code']} -- {info['explanation']}"
            )
            raise MCPProtocolError(
                f"Get prompt failed: {info['message']}",
                code=info["code"],
                message=info["message"],
                data=info["data"],
                explanation=info["explanation"],
            ) from e

        except Exception as e:
            self._circuit_breaker.record_failure()
            self._last_error = e
            logger.error(
                f"Get prompt failed for '{name}' on '{self.server_name}': "
                f"{self._error_detail(e)}"
            )
            raise RuntimeError(
                f"Get prompt failed: {self._error_detail(e)}"
            ) from self._error_cause(e)

    async def set_logging_level(self, level: str) -> None:
        """Set the logging level for the MCP server.

        `logging/setLevel` was removed from the protocol in 2026-07-28; log
        level is now negotiated once per session (via `_meta` on every
        request, driven by `ClientSession(log_level=...)`), not set via a
        standalone RPC.

        On a legacy-negotiated session, the old RPC is still correct and is
        sent as before. On a modern-negotiated session, the requested level
        is cached for the *next* connection (passed to `ClientSession` at
        construction) and this raises rather than silently no-op-ing or
        sending a method the server has every right to reject.
        """
        self._require_active()
        if is_modern_protocol_version(self._protocol_version):
            self._log_level = level
            logger.info(
                f"Cached log level '{level}' for server '{self.server_name}' -- "
                f"will apply on the next connection via ClientSession(log_level=...)."
            )
            raise RuntimeError(
                f"Cannot change logging level on an active modern-protocol "
                f"({self._protocol_version}) session for '{self.server_name}': "
                f"'logging/setLevel' was removed in 2026-07-28. The requested "
                f"level {level!r} has been cached and will take effect on the "
                f"next reconnect. To apply it now, call disconnect() then "
                f"connect() again."
            )

        if not self._connected or not self.session:
            await self.connect()

        try:
            await self.session.set_logging_level(level=level)
            logger.info(
                f"Set logging level to '{level}' for server '{self.server_name}'"
            )

        except Exception as e:
            logger.error(f"Failed to set logging level: {self._error_detail(e)}")
            if self.redact_connection_details:
                raise RuntimeError(
                    f"Failed to set logging level: {self._error_detail(e)}"
                ) from None
            raise

    async def disconnect(self) -> None:
        """Disconnect from Streamable HTTP MCP server (stops background task cleanly)."""
        if self._connection_task is None:
            return

        # Signal shutdown
        self._shutdown_event.set()

        # Wait for clean exit
        try:
            await self._connection_task
        except Exception as e:
            logger.warning(
                f"Error during {self.server_name} shutdown: {self._error_detail(e)}"
            )
        finally:
            self._connection_task = None
            logger.info(
                f"Disconnected from Streamable HTTP MCP server '{self.server_name}'"
            )

    def get_tools(self) -> list[dict[str, Any]]:
        """Get the list of discovered tools."""
        return self.tools

    def get_resources(self) -> list[dict[str, Any]]:
        """Get the list of discovered resources."""
        return self.resources

    def get_prompts(self) -> list[dict[str, Any]]:
        """Get the list of discovered prompts."""
        return self.prompts
