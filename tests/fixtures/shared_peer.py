"""Finite inert modern MCP peer for shared-client contract tests."""
import json
import os
import sys
import threading

timer = threading.Timer(25, lambda: os._exit(2))
timer.daemon = True
timer.start()
mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
count = 0
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    params = request.get("params") or {}
    response = {"jsonrpc": "2.0", "id": request["id"]}
    if method == "server/discover":
        result = {"supportedVersions": ["2026-07-28"],
                  "capabilities": {"resources": {}, **({} if mode == "resources" else {"tools": {}})},
                  "instructions": "Fixture instructions", "ttlMs": 10000}
    elif method == "tools/list":
        schema = {"type": "object", "properties": {"value": {"type": ["string", "null"]}}}
        result = {"tools": [{"name": name, "inputSchema": schema, "_meta": {"ui": {"resourceUri": "ui://fixture"}},
                             **({"outputSchema": {"type": "null"}} if name == "null" else {})}
                            for name in ("echo", "null", "fail", "hang", "interrupt")],
                  "ttlMs": 0 if mode == "ttl0" else 10000}
    elif method == "resources/list":
        result = {"resources": [{"name": "skill", "uri": "file:///skill", "mimeType": "text/plain"}]}
    elif method == "resources/read":
        result = {"contents": [{"uri": params["uri"], "text": "skill text"}]}
    elif method == "tools/call":
        count += 1
        name = params["name"]
        if name == "hang":
            continue
        if name == "fail":
            response["error"] = {"code": -32602, "message": "fixture rejection"}
            print(json.dumps(response), flush=True)
            continue
        result = {"content": [{"type": "text", "text": json.dumps({"count": count, "args": params["arguments"]})}],
                  "_meta": {"fixture": True}}
        if name == "null":
            result["structuredContent"] = None
    else:
        response["error"] = {"code": -32601, "message": "unsupported"}
        print(json.dumps(response), flush=True)
        continue
    result["resultType"] = "complete"
    if method != "tools/call":
        result.setdefault("ttlMs", 10000)
        result["cacheScope"] = "private"
    response["result"] = result
    print(json.dumps(response), flush=True)