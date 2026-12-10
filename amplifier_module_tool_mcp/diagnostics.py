"""Suppress credential-bearing SDK logs in the connection's task context."""

import logging
from contextvars import ContextVar

private_diagnostics = ContextVar("mcp_private_diagnostics", default=False)


class PrivateDiagnostics(logging.Filter):
    def filter(self, record):
        if private_diagnostics.get():
            record.msg = "MCP client diagnostic (connection details redacted)."
            record.args = ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def protect_diagnostics():
    names = {"mcp.client.auth.oauth2", "mcp.client.streamable_http", "httpx", "httpx2"}
    names.update(name for name in logging.Logger.manager.loggerDict
                 if name.startswith(("httpcore.", "httpcore2.", "mcp.client.")))
    for name in names:
        logger = logging.getLogger(name)
        if not any(isinstance(item, PrivateDiagnostics) for item in logger.filters):
            logger.addFilter(PrivateDiagnostics())