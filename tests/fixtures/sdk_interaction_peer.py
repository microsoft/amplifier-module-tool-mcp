"""Installed SDK server counterpart: genuine modern MRTR, not a scripted reply."""
import os
import threading

from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver import Context

server = MCPServer("real-modern-interaction")
effects = 0


@server.tool(structured_output=False)
async def choose(ctx: Context) -> types.CallToolResult | types.InputRequiredResult:
    global effects
    if ctx.request_state is None:
        return types.InputRequiredResult(input_requests={"choice": types.ElicitRequest(
            params=types.ElicitRequestFormParams(message="Choose a value", requested_schema={
                "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}))},
            request_state="opaque-server-owned-state")
    assert ctx.request_state == "opaque-server-owned-state"
    response = ctx.input_responses["choice"]
    effects += 1
    return types.CallToolResult(content=[types.TextContent(type="text", text=f"{response.action}:{effects}")])


if __name__ == "__main__":
    timer = threading.Timer(45, lambda: os._exit(3))
    timer.daemon = True
    timer.start()
    server.run()
