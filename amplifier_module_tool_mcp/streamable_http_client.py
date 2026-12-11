"""Streamable HTTP native adapter; all connection logic is shared."""

from .client import MCPClient


class MCPStreamableHTTPClient(MCPClient):
    def __init__(self, server_name, url, headers=None, *, redact_connection_details=False,
                 discovery="all", read_timeout_seconds=None, interaction_handlers=None,
                 interaction_context="native", resource_guard=None):
        self._initialize(server_name, {"name": server_name, "transport": "streamable-http",
                         "url": url}, headers, discovery, read_timeout_seconds, False)
        self.redact_connection_details = redact_connection_details
        self.interaction_handlers = interaction_handlers
        self.interaction_context = interaction_context
        self.resource_guard = resource_guard

    @property
    def health_status(self):
        return {**super().health_status, "transport": "streamable-http",
                "url": "[private endpoint]" if self.redact_connection_details else self.url}
