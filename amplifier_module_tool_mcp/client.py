"""Native Amplifier adapter over the shared MCP connection (stdio)."""

import asyncio
import copy
from enum import Enum
from pathlib import Path

from mcp import types
from mcp.shared.exceptions import MCPError

from .connection import CatalogChanged, Connection, ConnectionClosed
from .native_features import NativeFeatures


class ConnectionState(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"
    ERROR = "error"


class MCPClient(NativeFeatures):
    """Existing native client API; transport/protocol ownership lives in Connection.

    Arbitrary retry and circuit-breaker helpers were removed. Failed calls never
    replay, and ordinary protocol/validation errors do not disable the connection.
    """

    def __init__(self, server_name, command, args, env=None, *, verbose_servers=False,
                 server_log_dir=None, redact_connection_details=False, cwd=None,
                 inherit_environment=True, discovery="all", read_timeout_seconds=None,
                 interaction_handlers=None, interaction_context="native", resource_guard=None):
        if cwd is not None and not Path(cwd).is_absolute():
            raise ValueError("MCP cwd must be an absolute path")
        if type(inherit_environment) is not bool:
            raise ValueError("MCP inherit_environment must be a boolean")
        self._initialize(server_name, {"name": server_name, "transport": "stdio",
                         "command": command, "args": list(args), "cwd": str(cwd) if cwd else None},
                         env, discovery, read_timeout_seconds, inherit_environment)
        self.redact_connection_details = redact_connection_details
        self.interaction_handlers = interaction_handlers
        self.interaction_context = interaction_context
        self.resource_guard = resource_guard
        # Legacy logging options remain accepted, but the shared transport sends
        # child stderr to devnull. Host diagnostics must not expose credentials.

    def _initialize(self, name, config, secrets, discovery, timeout, inherit):
        import math
        if discovery not in ("all", "tools"):
            raise ValueError("MCP discovery must be 'all' or 'tools'")
        if timeout is not None and (type(timeout) not in (int, float)
                                    or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("MCP read timeout must be a positive finite number")
        self.server_name, self.config = name, config
        self.secrets = dict(secrets or {})
        self.discovery, self.read_timeout_seconds = discovery, timeout
        self.inherit_environment = inherit
        self._connection = None
        self._connect_lock = asyncio.Lock()
        self._retired = False
        self.tools, self.resources, self.prompts = [], [], []
        self._tool_definitions = {}
        self._catalog_epoch = 0
        self.interaction_handlers = None
        self.interaction_context = "native"
        self.resource_guard = None

    @property
    def command(self):
        return self.config.get("command")

    @property
    def args(self):
        return self.config.get("args", [])

    @property
    def env(self):
        return self.secrets

    @property
    def cwd(self):
        return self.config.get("cwd")

    @property
    def url(self):
        return self.config.get("url")

    @property
    def headers(self):
        return self.secrets

    @property
    def session(self):
        return self._connection.session if self._connection else None

    @property
    def is_connected(self):
        return bool(self._connection and self._connection.is_connected)

    @property
    def state(self):
        return ConnectionState.CONNECTED if self.is_connected else ConnectionState.DISCONNECTED

    @property
    def protocol_version(self):
        return self._connection.protocol_version if self._connection else None

    @property
    def health_status(self):
        return {"server_name": self.server_name, "state": self.state.value,
                "is_connected": self.is_connected, "tools_discovered": len(self.tools),
                "resources_discovered": len(self.resources), "prompts_discovered": len(self.prompts)}

    def retire(self):
        self._retired = True
        if self._connection:
            self._connection.retire()

    async def connect(self):
        if self._retired:
            raise ConnectionClosed("MCP connection has been retired")
        async with self._connect_lock:
            if self.is_connected:
                return
            if self._connection is not None:
                raise ConnectionClosed("MCP connection closed; disconnect before reconnecting explicitly")
            connection = Connection(self.config, self.secrets,
                                    inherit_environment=self.inherit_environment,
                                    interaction_handlers=self.interaction_handlers,
                                    resource_guard=self.resource_guard)
            self._connection = connection
            try:
                await asyncio.shield(connection.ready)
                self.tools = [dict(t, input_schema=t["inputSchema"])
                              for t in await connection.all_tools()]
                self._tool_definitions = {t["name"]: copy.deepcopy(t) for t in self.tools}
                self._catalog_epoch = connection.catalog_epoch
                if self.discovery == "all":
                    self.resources = [dict(r, mime_type=r.get("mimeType"))
                                      for r in await connection.all_resources()]
                    self.prompts = await connection.all_prompts()
            except BaseException as exc:
                await connection.close()
                self._connection = None
                if self.redact_connection_details and isinstance(exc, Exception):
                    raise RuntimeError(f"MCP connection failed ({type(exc).__name__})") from None
                raise

    async def disconnect(self):
        connection, self._connection = self._connection, None
        if connection:
            await connection.close()

    def approval_binding(self):
        if not self._connection:
            raise ValueError("MCP connection has no approval binding")
        self._require_configuration()
        return self._connection.approval_binding()

    def approval_scope(self, expected, tool_name, arguments, *, is_current=None):
        if not self._connection:
            raise ValueError("MCP connection has no approval binding")
        if is_current is not None and not callable(is_current):
            raise ValueError("The MCP invocation owner check must be callable")
        def current():
            self._require_configuration()
            return is_current() if is_current else True
        return self._connection.approval_scope(expected, tool_name, arguments, is_current=current)

    def _require_configuration(self):
        if (self._connection.config != self.config or self._connection.secrets != self.secrets
                or self._connection.inherit_environment != self.inherit_environment):
            raise ValueError("The MCP configuration is no longer current")

    async def _request(self, method, *args, reconnect=True):
        if self._retired:
            raise ConnectionClosed("MCP connection has been retired")
        if self._connection is None and reconnect:
            await self.connect()
        if not self.is_connected:
            raise ConnectionClosed("MCP connection changed before invocation")
        self._require_configuration()
        try:
            if self._catalog_epoch != self._connection.catalog_epoch:
                await self.refresh_catalog()
            return await self._connection.request(method, *args,
                                                  timeout=self.read_timeout_seconds or 60,
                                                  expected_epoch=self._catalog_epoch)
        except MCPError:
            # Structured server errors remain evidence, not transport diagnostics.
            raise
        except (CatalogChanged, ConnectionClosed):
            raise
        except Exception as exc:
            if self.redact_connection_details:
                raise RuntimeError(f"MCP invocation failed ({type(exc).__name__})") from None
            raise

    async def refresh_catalog(self):
        """Refresh unchanged mounted definitions without reconnecting.

        Changed definitions require the host to remount its tools; no schema is
        silently substituted beneath an existing wrapper or approval.
        """
        if not self.is_connected:
            raise ConnectionClosed("MCP connection is closed")
        connection = self._connection
        epoch = connection.catalog_epoch
        tools = [dict(t, input_schema=t["inputSchema"])
                 for t in await connection.all_tools(refresh=True)]
        resources, prompts = [], []
        if self.discovery == "all":
            resources = [dict(r, mime_type=r.get("mimeType"))
                         for r in await connection.all_resources(refresh=True)]
            prompts = await connection.all_prompts(refresh=True)
        if (tools != self.tools or resources != self.resources or prompts != self.prompts
                or epoch != connection.catalog_epoch):
            raise CatalogChanged("MCP definitions changed; remount the native module to review new schemas")
        self._catalog_epoch = epoch

    async def call_tool(self, tool_name, arguments, *, reconnect=True):
        if type(reconnect) is not bool:
            raise ValueError("MCP reconnect must be a boolean")
        if self.interaction_handlers is not None:
            if self._connection is None and reconnect:
                await self.connect()
            result = await self._native_interaction("invoke_tool", tool_name, arguments)
        else:
            result = await self._request("call_tool", tool_name, arguments, reconnect=reconnect)
        return types.CallToolResult.model_validate(result)

    async def read_resource(self, uri):
        if self.interaction_handlers is not None:
            if self._connection is None:
                await self.connect()
            return types.ReadResourceResult.model_validate(await self._native_interaction("invoke_resource", uri))
        return types.ReadResourceResult.model_validate(await self._request("read_resource", uri))

    async def get_prompt(self, name, arguments=None):
        if self.interaction_handlers is not None:
            if self._connection is None:
                await self.connect()
            return types.GetPromptResult.model_validate(await self._native_interaction("invoke_prompt", name, arguments or {}))
        return types.GetPromptResult.model_validate(await self._request("get_prompt", name, arguments or {}))

    def get_tools(self):
        return copy.deepcopy(self.tools)

    def get_resources(self):
        return copy.deepcopy(self.resources)

    def get_prompts(self):
        return copy.deepcopy(self.prompts)
