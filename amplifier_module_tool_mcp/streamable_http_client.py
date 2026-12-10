"""Streamable HTTP native adapter; all connection logic is shared."""

from .client import MCPClient


class MCPStreamableHTTPClient(MCPClient):
    def __init__(self, server_name, url, headers=None, *, redact_connection_details=False,
                 discovery="all", read_timeout_seconds=None):
        self._initialize(server_name, {"name": server_name, "transport": "streamable-http",
                         "url": url}, headers, discovery, read_timeout_seconds, False)
        self.redact_connection_details = redact_connection_details

    @property
    def health_status(self):
        return {**super().health_status, "transport": "streamable-http",
                "url": "[private endpoint]" if self.redact_connection_details else self.url}
