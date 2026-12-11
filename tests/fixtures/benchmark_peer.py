"""Inert modern stdio peer: synthetic values only, no filesystem/network effects."""
import json
import sys

SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
calls = 0
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method, params = request["method"], request.get("params") or {}
    if method == "server/discover":
        result = {"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}},
                  "cacheScope": "private", "ttlMs": 3600000}
    elif method == "tools/list":
        result = {"tools": [
            {"name": "input_only", "inputSchema": SCHEMA},
            {"name": "input_output", "inputSchema": SCHEMA, "outputSchema": SCHEMA},
            {"name": "invalid_output", "inputSchema": SCHEMA, "outputSchema": SCHEMA},
            {"name": "slow_output", "inputSchema": SCHEMA, "outputSchema": {
                "type": "object", "properties": {"value": {"type": "string", "pattern": "^(a+)+$"}}}},
            {"name": "image", "inputSchema": SCHEMA},
        ], "cacheScope": "private", "ttlMs": 3600000}
    elif method == "tools/call":
        calls += 1
        name = params["name"]
        value = params["arguments"]["value"]
        result = {"content": [{"type": "text", "text": value}],
                  "structuredContent": {"value": None if name == "invalid_output" else value},
                  "_meta": {"calls": calls}}
        if name == "slow_output":
            result["structuredContent"]["value"] = "a" * 40 + "!"
        if name == "image":
            result["content"] = [{"type": "image", "mimeType": "image/png", "data": PNG}]
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                          "error": {"code": -32601, "message": "unsupported"}}), flush=True)
        continue
    result["resultType"] = "complete"
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)