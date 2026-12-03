"""Finite, dependency-free MCP peer; only synthetic data and a test-owned trace."""

import hashlib
import json
import os
import sys
import threading
from pathlib import Path

VERSION = "2026-07-28"
SKILLS = "io.modelcontextprotocol/skills"
CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
URI = "skill://docs/review/SKILL.md"
REFERENCE = "skill://docs/review/references/checklist.md"
TEXT = "---\nname: review\ndescription: Review a sample document.\n---\nRead references/checklist.md.\n"
FILES = {URI: TEXT, REFERENCE: "Check the résumé date.\n"}
ENTRY = {
    "uri": URI,
    "frontmatter": {"name": "review", "description": "Review a sample document."},
    "resources": [
        {
            "uri": uri,
            "size": len(text.encode("utf-8")),
            "digest": "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest(),
        }
        for uri, text in FILES.items()
    ],
}
ORDINARY_URI = "fixture://docs/ordinary"
TOOL = {
    "name": "echo",
    "description": "Return a synthetic message",
    "inputSchema": {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
    },
}
RESOURCE = {
    "uri": ORDINARY_URI,
    "name": "ordinary",
    "mimeType": "text/plain",
    "description": "A normal resource, not a skill",
}
PROMPT = {
    "name": "greet",
    "description": "A normal prompt",
    "arguments": [{"name": "who", "required": True}],
}
LISTS = {
    "tools/list": {"tools": [TOOL]},
    "resources/list": {"resources": [RESOURCE]},
    "resources/templates/list": {"resourceTemplates": []},
    "prompts/list": {"prompts": [PROMPT]},
}
COMPLETE = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}


def resource(uri, text, mime="text/markdown"):
    return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}


def reply(method, params, profile):
    capabilities = {"tools": {}, "prompts": {}}
    if profile != "no-resources":
        capabilities["resources"] = {}
    if profile != "no-skills":
        capabilities["extensions"] = {SKILLS: {}}
    if method == "server/discover" and profile != "legacy":
        return {"supportedVersions": [VERSION], "capabilities": capabilities}
    if method == "initialize" and profile == "legacy":
        return {
            "protocolVersion": params["protocolVersion"],
            "capabilities": capabilities,
            "serverInfo": {"name": "registered-skills-fixture", "version": "1"},
        }
    if method in {"server/discover", "initialize"}:
        raise LookupError("unsupported handshake")
    meta = params.get("_meta", {})
    version = meta.get("io.modelcontextprotocol/protocolVersion")
    if profile != "legacy" and version != VERSION:
        raise ValueError("modern request missing negotiated version")
    if method == "resources/list" and profile == "no-resources":
        raise LookupError("resources unavailable")
    if method in LISTS:
        return LISTS[method]
    if method == "tools/call" and params.get("name") == "echo":
        content = {"type": "text", "text": params["arguments"]["message"]}
        return {"content": [content], "isError": False}
    if method == "prompts/get" and params.get("name") == "greet":
        content = {"type": "text", "text": "Hello " + params["arguments"]["who"]}
        return {"messages": [{"role": "user", "content": content}]}
    uri = params.get("uri")
    if method == "resources/read" and uri == ORDINARY_URI:
        return resource(uri, "ordinary resource", "text/plain")
    if method in {"skills/list", "skills/get", "resources/read"}:
        offered = meta.get(CLIENT_CAPS, {}).get("extensions", {})
        if profile != "modern" or SKILLS not in offered:
            raise ValueError("Skills unavailable or not declared by client")
        if method == "skills/list":
            pages = {
                None: {"skills": [], "nextCursor": "page-two"},
                "page-two": {"skills": [ENTRY]},
            }
            if params.get("cursor") in pages:
                return pages[params.get("cursor")]
        if method == "skills/get" and uri == URI:
            return {"skill": ENTRY}
        if method == "resources/read" and uri in FILES:
            return resource(uri, FILES[uri])
    raise LookupError("unsupported fixture method")


def main():
    trace_path, profile = Path(sys.argv[1]), sys.argv[2]
    if profile not in {"modern", "no-skills", "no-resources", "legacy"}:
        raise ValueError("unknown fixture profile")
    backstop = threading.Timer(20, lambda: os._exit(2))
    backstop.daemon = True
    backstop.start()
    # Append mode exposes extra spawns; record no full params or response data.
    with trace_path.open("a", encoding="utf-8") as trace:

        def record(**row):
            print(json.dumps(row), file=trace, flush=True)

        record(event="spawn", pid=os.getpid())
        try:
            for line in sys.stdin:
                request = json.loads(line)
                method, params = request["method"], request.get("params", {})
                caps = params.get("_meta", {}).get(CLIENT_CAPS)
                row = {
                    "method": method,
                    "cursor": params.get("cursor"),
                    "uri": params.get("uri"),
                }
                if caps is not None:
                    row["offer"] = caps.get("extensions", {}).get(SKILLS)
                record(**row)
                if "id" not in request:
                    continue
                response = {"jsonrpc": "2.0", "id": request["id"]}
                try:
                    result = reply(method, params, profile)
                    response["result"] = (
                        result if profile == "legacy" else {**COMPLETE, **result}
                    )
                except (LookupError, ValueError) as exc:
                    code = -32601 if isinstance(exc, LookupError) else -32602
                    response["error"] = {"code": code, "message": str(exc)}
                print(json.dumps(response), flush=True)
        finally:
            record(event="exit")
            backstop.cancel()


if __name__ == "__main__":
    main()
