"""MCP Client wrapper for connecting to and communicating with MCP servers."""

import asyncio
import copy
import logging
import os
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS, stdio_client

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

from .approval_binding import ConnectionBinding, bind, check
from .client_options import (
    configuration_options,
    require_same_session,
    session_timeout_kwargs,
    validate_options,
)
from .skills_provider import BoundSkills, negotiated, session_options

logger = logging.getLogger(__name__)


class ConnectionState(Enum):
    """Connection state enumeration."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"
    ERROR = "error"


class MCPClient:
    """
    MCP client that manages connection to a single MCP server.

    Handles:
    - Server process lifecycle (start/stop)
    - Tool discovery via list_tools
    - Tool execution via call_tool
    - Reconnection with exponential backoff
    - Circuit breaker for failing servers
    - Health monitoring

    The client maintains an active connection by managing the async context
    managers for the stdio transport and session.
    """

    def __init__(
        self,
        server_name: str,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        reconnection_config: ReconnectionConfig | None = None,
        verbose_servers: bool = False,
        server_log_dir: Path | None = None,
        *,
        redact_connection_details: bool = False,
        cwd: str | Path | None = None,
        inherit_environment: bool = True,
        discovery: Literal["all", "tools"] = "all",
        read_timeout_seconds: float | None = None,
        offer_skills: bool = False,
    ):
        """
        Initialize MCP client.

        Args:
            server_name: Unique name for this server
            command: Command to execute (e.g., "npx", "python")
            args: Arguments for the command
            env: Optional environment variables
            reconnection_config: Reconnection configuration (uses defaults if None)
            verbose_servers: Whether to show server stderr output (default: False)
            server_log_dir: Directory for server logs when suppressed (default: ~/.amplifier/logs/mcp-servers/)
            redact_connection_details: Hide transient transport details in diagnostics
            cwd: Optional absolute child working directory, copied at construction
            inherit_environment: Merge parent values; False blanks SDK default values
            discovery: Discover all capabilities (default), or only paginated tools
            read_timeout_seconds: Optional positive SDK session read timeout
            offer_skills: Offer Skills on this host-admitted connection
        """
        validate_options(discovery, read_timeout_seconds)
        if type(inherit_environment) is not bool:
            raise ValueError("MCP inherit_environment must be a boolean")
        if type(offer_skills) is not bool:
            raise ValueError("MCP offer_skills must be a boolean")
        if cwd is not None and not Path(cwd).is_absolute():
            raise ValueError("MCP cwd must be an absolute path")
        self.cwd = str(cwd) if cwd is not None else None
        self.inherit_environment = inherit_environment
        self.discovery = discovery
        self.read_timeout_seconds = read_timeout_seconds
        self._offer_skills = offer_skills
        self._skills: BoundSkills | None = None
        self.server_name = server_name
        self.command = command
        self.args = args
        self.env = (env or {}) if inherit_environment else dict(env or {})
        self.redact_connection_details = redact_connection_details
        self.session: ClientSession | None = None
        self._approval_connection: ConnectionBinding | None = None
        self.tools: list[dict[str, Any]] = []
        self.resources: list[dict[str, Any]] = []
        self.prompts: list[dict[str, Any]] = []
        self._state = ConnectionState.DISCONNECTED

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
        self._connection_error: BaseException | None = None

        # Reconnection and health management
        self._reconnection_strategy = ReconnectionStrategy(reconnection_config)
        self._circuit_breaker = CircuitBreaker()
        self._connection_attempts = 0
        self._last_error: Exception | None = None
        self._retired = False

        # Server output control
        self.verbose_servers = verbose_servers
        self.server_log_dir = (
            server_log_dir or Path("~/.amplifier/logs/mcp-servers/").expanduser()
        )
        self._server_log_file = None

    @property
    def state(self) -> ConnectionState:
        """Get current connection state."""
        return self._state

    @property
    def is_connected(self) -> bool:
        """Check if client is connected."""
        return self._state == ConnectionState.CONNECTED

    @property
    def protocol_version(self) -> str | None:
        """Negotiated MCP protocol version (e.g. "2026-07-28"), or None before connect()."""
        return self._protocol_version

    @property
    def health_status(self) -> dict[str, Any]:
        """
        Get health status of the connection.

        Returns:
            Dictionary with health information
        """
        return {
            "server_name": self.server_name,
            "state": self._state.value,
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

    def _approval_configuration(self):
        configuration = {"server": self.server_name, "command": self.command,
                         "arguments": self.args, "environment": self.env}
        options = configuration_options(self.discovery, self.read_timeout_seconds)
        if self.cwd is not None:
            options["cwd"] = self.cwd
        if not self.inherit_environment:
            options["inherit_environment"] = False
        if options:
            configuration["client_options"] = options
        return configuration

    def approval_binding(self):
        if self._approval_connection is None:
            raise ValueError("The MCP connection has no captured approval binding")
        return self._approval_connection.describe(self._approval_configuration())

    def approval_scope(self, expected, tool_name, arguments, *, is_current=None):
        return bind(self, expected, tool_name, arguments, is_current=is_current)

    async def _connection_task_impl(self) -> None:
        """Background task that owns the connection lifecycle.

        This task enters all context managers, stays alive until shutdown signal,
        then exits all contexts properly in the same task context.
        """
        try:
            # Create server parameters with inherited environment
            configuration = copy.deepcopy(self._approval_configuration())
            if not self.inherit_environment:
                # The SDK overlays its public default environment on spawn.
                # Blank missing default keys so no parent values can leak in.
                merged_env = dict.fromkeys(DEFAULT_INHERITED_ENV_VARS, "") | self.env
            elif self.env:
                # Inherit all parent env vars, then override with server config
                merged_env = {**os.environ, **self.env}
            else:
                # Just use parent environment
                merged_env = os.environ.copy()

            server_params = StdioServerParameters(
                command=self.command,
                args=self.args,
                env=merged_env,
                cwd=self.cwd if self.cwd is not None else os.getcwd(),
            )

            # Open log file if needed
            log_file = None
            if not self.verbose_servers:
                self.server_log_dir.mkdir(parents=True, exist_ok=True)
                log_file_path = self.server_log_dir / f"{self.server_name}.log"
                log_file = open(log_file_path, "a", encoding="utf-8")
                logger.debug(
                    f"Server '{self.server_name}' output redirected to: {log_file_path}"
                )
            else:
                logger.debug(
                    f"Server '{self.server_name}' output will appear in console"
                )

            try:
                skills_options = session_options(self._offer_skills)
                transport = stdio_client
                has_skills = False
                transport_options = {}
                if skills_options:
                    from .stdio_skills import available, skills_stdio_client

                    if available():
                        transport = skills_stdio_client
                        transport_options["eligible"] = lambda: has_skills
                    else:
                        skills_options = {}
                # Enter stdio_client context - stays in THIS task
                async with transport(server_params, errlog=log_file, **transport_options) as (
                    read,
                    write,
                ):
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

                    # Enter ClientSession context - stays in THIS task
                    async with ClientSession(read, write, **session_kwargs) as session:
                        # Negotiate protocol version. On mcp>=2.0 this drives
                        # the full modern stateless handshake (server/discover
                        # + automatic legacy fallback); on mcp<2.0 (no
                        # negotiate_auto) it falls back to the legacy
                        # initialize() and logs that degradation once.
                        self._protocol_version = await negotiate(
                            session, server_name=self.server_name
                        )

                        # Store session and signal ready
                        self.session = session
                        has_skills = negotiated(session, skills_options)
                        await self._discover_capabilities(skills_peer=has_skills)
                        self._state = ConnectionState.CONNECTED
                        self._approval_connection = ConnectionBinding(self, session, configuration, {
                            "transport": "stdio", "server": self.server_name,
                            "command": server_params.command, "arguments": server_params.args,
                            "environment": server_params.env, "cwd": server_params.cwd,
                            "protocol": self._protocol_version,
                            **({"client_options": configuration["client_options"]}
                               if "client_options" in configuration else {}),
                        })
                        if has_skills:
                            binding = self._approval_connection

                            def current() -> bool:
                                # Reuse the existing captured spawn/config check.
                                binding.describe(self._approval_configuration())
                                return (not self._shutdown_event.is_set()
                                        and session.protocol_version == binding.protocol)

                            self._skills = BoundSkills(session, current, self.read_timeout_seconds)
                        self._circuit_breaker.record_success()
                        self._last_error = None
                        self._ready_event.set()

                        logger.info(
                            f"Connected to MCP server '{self.server_name}' "
                            f"(protocol {self._protocol_version or 'unknown'}) - "
                            f"discovered {len(self.tools)} tools, {len(self.resources)} resources, "
                            f"{len(self.prompts)} prompts"
                        )

                        # Stay alive until shutdown signal
                        await self._shutdown_event.wait()

                        logger.debug(
                            f"Shutting down connection to '{self.server_name}'"
                        )
                        # Exiting contexts here cleans up properly in THIS task
            finally:
                if log_file:
                    log_file.close()

        except BaseException as e:
            # Use ``except BaseException`` (not ``except Exception``) so that
            # ``asyncio.CancelledError`` -- which inherits from
            # ``BaseException``, not ``Exception``, since Python 3.8 -- is
            # always caught.  Without this, a cancellation during
            # ``session.initialize()`` or ``_discover_capabilities()`` would
            # bypass the ``_ready_event.set()`` call and leave ``connect()``
            # blocked forever (mirrors the fix in streamable_http_client.py).
            #
            # Unwrap anyio ExceptionGroup -> real transport error, matching
            # the streamable_http_client.py transport (both paths must be
            # consistent about surfacing the real root cause).
            root_cause = extract_root_cause(e)

            self._connection_error = root_cause
            self._state = ConnectionState.ERROR

            # Only record as _last_error / circuit-breaker failure for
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
                # Include log file location in error message if suppressed
                error_msg = (
                    f"Failed to connect to MCP server '{self.server_name}': "
                    f"{self._error_detail(root_cause)}"
                )
                if not self.verbose_servers:
                    log_file_path = self.server_log_dir / f"{self.server_name}.log"
                    error_msg += f"\nServer logs available at: {log_file_path}"
                logger.error(error_msg)

        finally:
            # Clear state
            if self._skills is not None:
                self._skills._revoke()
            self._skills = None
            self.session = None
            self._approval_connection = None
            self._state = ConnectionState.DISCONNECTED
            logger.debug(f"Connection task for '{self.server_name}' completed")

    async def connect(self) -> None:
        """Connect to MCP server (starts background task)."""
        self._require_active()
        if self._connection_task is not None:
            return  # Already connected

        # Check circuit breaker
        if self._circuit_breaker.is_open():
            logger.warning(
                f"Circuit breaker is OPEN for '{self.server_name}' - blocking connection attempt"
            )
            raise RuntimeError(
                f"Circuit breaker is OPEN for server '{self.server_name}' - too many recent failures"
            )

        self._state = ConnectionState.CONNECTING
        self._connection_attempts += 1

        # Reset coordination
        self._ready_event.clear()
        self._shutdown_event.clear()
        self._connection_error = None

        # Start background task
        self._connection_task = asyncio.create_task(
            self._connection_task_impl(), name=f"mcp-{self.server_name}"
        )

        # Cancellation before readiness still owns the connection task. Join its
        # transport cleanup before returning control to the mounting caller.
        try:
            await self._ready_event.wait()
        except asyncio.CancelledError:
            self._connection_task.cancel()
            await asyncio.gather(self._connection_task, return_exceptions=True)
            self._connection_task = None
            raise

        # Check for startup errors
        if self._connection_error:
            await self._connection_task
            self._connection_task = None
            # self._connection_error is already the unwrapped root cause (see
            # _connection_task_impl), so this message is self-describing
            # instead of surfacing the opaque anyio "unhandled errors in a
            # TaskGroup (1 sub-exception)" wrapper.
            root_cause = self._connection_error
            detail = self._error_detail(root_cause)
            if not self.redact_connection_details:
                detail = f"{type(root_cause).__name__}: {detail}"
            raise RuntimeError(
                f"MCP server connection failed: {detail}"
            ) from self._error_cause(root_cause)
        self._require_active()

    async def connect_with_retry(self) -> None:
        """Connect with automatic retry on failure."""
        self._require_active()

        async def _connect() -> None:
            await self.connect()

        await self._reconnection_strategy.execute_with_retry(
            _connect, f"connect to {self.server_name}"
        )

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any], *, reconnect: bool = True
    ) -> Any:
        """
        Call a tool on the MCP server.

        Args:
            tool_name: Name of the tool to call
            arguments: Arguments to pass to the tool
            reconnect: False requires the current session without reconnecting

        Returns:
            Tool execution result
        """
        self._require_active()
        if type(reconnect) is not bool:
            raise ValueError("MCP reconnect must be a boolean")
        session = self.session
        check(self, tool_name, arguments)
        if not reconnect:
            require_same_session(self, session)
        elif not self.is_connected or not self.session:
            await self.connect()

        check(self, tool_name, arguments, consume=True)
        if not reconnect:
            require_same_session(self, session)
        try:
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

    async def call_tool_with_retry(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        """
        Call a tool with automatic retry on failure.

        Args:
            tool_name: Name of the tool to call
            arguments: Arguments to pass to the tool

        Returns:
            Tool execution result
        """
        self._require_active()

        async def _call() -> Any:
            return await self.call_tool(tool_name, arguments)

        return await self._reconnection_strategy.execute_with_retry(
            _call, f"call tool {tool_name} on {self.server_name}"
        )

    async def _discover_capabilities(self, *, skills_peer: bool = False) -> None:
        """Discover tools, resources, and prompts from server.

        Delegates to `amplifier_module_tool_mcp.discovery`, which follows
        pagination cursors to completion (a server returning `nextCursor`
        is no longer silently truncated) and is shared verbatim with
        `MCPStreamableHTTPClient` so both transports stay in lockstep.
        """
        if not self.session:
            return

        # A Skills + Resources server need not implement tools or prompts.
        caps = self.session.server_capabilities if skills_peer else None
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

    async def read_resource(self, uri: str) -> Any:
        """Read a resource from the MCP server."""
        self._require_active()
        if not self.is_connected or not self.session:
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
        if not self.is_connected or not self.session:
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

        if not self.is_connected or not self.session:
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
        """Disconnect from MCP server (stops background task cleanly)."""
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
            logger.info(f"Disconnected from MCP server '{self.server_name}'")

    async def reset_circuit_breaker(self) -> None:
        """Reset the circuit breaker (useful for manual recovery)."""
        self._circuit_breaker.reset()
        logger.info(f"Circuit breaker reset for '{self.server_name}'")

    def get_tools(self) -> list[dict[str, Any]]:
        """Get the list of discovered tools."""
        return self.tools

    def get_resources(self) -> list[dict[str, Any]]:
        """Get the list of discovered resources."""
        return self.resources

    def get_prompts(self) -> list[dict[str, Any]]:
        """Get the list of discovered prompts."""
        return self.prompts
