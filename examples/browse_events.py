"""Print one trusted server's Events directory, without subscribing or polling."""

import argparse
import asyncio
import json
import re

from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.config import MCPConfig
from amplifier_module_tool_mcp.event_observer import browse_event_types
from amplifier_module_tool_mcp.streamable_http_client import MCPStreamableHTTPClient


async def browse(name: str) -> list[dict]:
    # Use the module's host-owned config loader, not an arbitrary project file,
    # URL found in metadata, or endpoint supplied by the model.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name):
        raise ValueError("Use a simple reviewed server alias")
    definition = MCPConfig().load_servers().get(name)
    if definition is None:
        raise ValueError("Name is not in trusted MCP server configuration")
    options = {"events_enabled": True, "discovery": "tools", "redact_connection_details": True}
    expand = MCPConfig.substitute_env_vars
    transport = definition.get("type", "http" if "url" in definition else "stdio")
    if transport in ("http", "streamable-http", "streamable_http", "streamablehttp"):
        if definition.keys() - {"type", "url", "headers"}:
            raise ValueError("Unsupported HTTP configuration; browse the existing host client instead")
        client = MCPStreamableHTTPClient(
            name, definition["url"],
            {k: expand(v) for k, v in definition.get("headers", {}).items()}, **options,
        )
    elif transport == "stdio":
        if definition.keys() - {"type", "command", "args", "env"}:
            raise ValueError("Unsupported stdio configuration; browse the existing host client instead")
        client = MCPClient(
            name, definition["command"], definition.get("args", []),
            {k: expand(v) for k, v in definition.get("env", {}).items()}, **options,
        )
    else:
        raise ValueError("Unsupported MCP transport")
    try:
        await client.connect()
        return await browse_event_types(client.bind_events())
    finally:
        await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", help="one reviewed server name in host MCP configuration")
    # Escape control characters; display metadata as data, never execute it.
    print(json.dumps(asyncio.run(browse(parser.parse_args().server)), indent=2, ensure_ascii=True))