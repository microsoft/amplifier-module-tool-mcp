"""Finite, dependency-free MCP peer; only synthetic data and a test-owned trace."""

import base64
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
BOUNDARY_URI = "fixture://docs/unlisted/SKILL.md"
BOUNDARY_FILE = "fixture://docs/unlisted/payload"
SKILL_BYTES = 16 * 1024 * 1024
BOUNDARY_TEXT = "---\nname: unlisted\ndescription: Synthetic boundary fixture.\n---\n"
BAD_METADATA = [
    {"field": "resultType", "delete": True},
    {"field": "resultType", "value": "input_required"},
    {"field": "ttlMs", "delete": True},
    {"field": "ttlMs", "value": None},
    {"field": "ttlMs", "value": True},
    {"field": "ttlMs", "value": "100"},
    {"field": "ttlMs", "value": 1.0},
    {"field": "ttlMs", "value": 1.5},
    {"field": "cacheScope", "delete": True},
    {"field": "cacheScope", "value": None},
    {"field": "cacheScope", "value": True},
    {"field": "cacheScope", "value": "shared"},
    {"field": "_meta", "value": None},
    {"field": "_meta", "value": []},
]
# Exercise the shared validator's full type matrix once per transport, plus
# required-field checks on the other methods instead of a three-way product.
METADATA_CASES = [
    (method, mutation)
    for method in ("skills/list", "skills/get", "resources/read")
    for mutation in BAD_METADATA
    if method == "skills/get" or mutation.get("delete")
]


def boundary_content(mode):
    size = SKILL_BYTES - len(BOUNDARY_TEXT.encode())
    return b"\xff" * size if mode == "blob" else b"\x01" * size


def boundary_entry(mode):
    files = {
        BOUNDARY_URI: BOUNDARY_TEXT.encode(),
        BOUNDARY_FILE: boundary_content(mode),
        **{f"fixture://docs/unlisted/empty-{n}": b"" for n in range(510)},
    }
    return {
        "uri": BOUNDARY_URI,
        "frontmatter": {"name": "unlisted", "description": "Synthetic boundary fixture."},
        "resources": [
            {"uri": uri, "size": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}
            for uri, raw in files.items()
        ],
    }


def boundary_reply(method, params, mode):
    uri = params.get("uri")
    if method == "skills/list":
        return {"skills": []}  # Direct lookup is independent of enumeration/scheme.
    if method == "skills/get" and uri == BOUNDARY_URI:
        return {"skill": boundary_entry(mode)}
    if method == "resources/read":
        if uri == BOUNDARY_URI:
            return resource(uri, BOUNDARY_TEXT)
        if uri in {f"fixture://docs/unlisted/empty-{n}" for n in range(510)}:
            return resource(uri, "", "text/plain")
        if uri == BOUNDARY_FILE:
            raw = boundary_content(mode)
            content = {"uri": uri, "mimeType": "application/octet-stream"}
            content.update(
                {"blob": base64.b64encode(raw).decode()} if mode == "blob"
                else {"text": raw.decode()}
            )
            return {"contents": [content]}
    raise ValueError("unknown fixture resource or skill")


def check_metadata(params):
    meta = params["_meta"]
    assert meta["io.modelcontextprotocol/protocolVersion"] == VERSION
    info = meta["io.modelcontextprotocol/clientInfo"]
    assert info["name"] == "amplifier-module-tool-mcp"
    assert isinstance(info["version"], str) and info["version"]
    assert isinstance(meta[CLIENT_CAPS], dict)


def resource(uri, text, mime="text/markdown"):
    return {"contents": [{"uri": uri, "mimeType": mime, "text": text}]}


def reply(method, params, profile):
    if profile != "legacy":
        check_metadata(params)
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
        if profile not in {"modern", "boundary-text", "boundary-blob"} or SKILLS not in offered:
            raise ValueError("Skills unavailable or not declared by client")
        if profile.startswith("boundary-"):
            return boundary_reply(method, params, profile.removeprefix("boundary-"))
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
        if method in {"skills/get", "resources/read"}:
            raise ValueError("unknown fixture resource or skill")
    raise LookupError("unsupported fixture method")


def main():
    trace_path, profile = Path(sys.argv[1]), sys.argv[2]
    if profile not in {"modern", "no-skills", "no-resources", "legacy", "boundary-text", "boundary-blob"}:
        raise ValueError("unknown fixture profile")
    mutation = json.loads(sys.argv[3]) if len(sys.argv) > 3 else None
    backstop = threading.Timer(60, lambda: os._exit(2))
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
                if mutation and method == mutation.get("delay"):
                    threading.Event().wait(60)
                if "id" not in request:
                    continue
                response = {"jsonrpc": "2.0", "id": request["id"]}
                try:
                    result = reply(method, params, profile)
                    response["result"] = (
                        result if profile == "legacy" else {**COMPLETE, **result}
                    )
                    if mutation and method == mutation["method"]:
                        if mutation.get("delete"):
                            response["result"].pop(mutation["field"], None)
                        else:
                            response["result"][mutation["field"]] = mutation["value"]
                except (LookupError, ValueError) as exc:
                    code = -32601 if isinstance(exc, LookupError) else -32602
                    response["error"] = {"code": code, "message": str(exc)}
                wire = json.dumps(response)
                record(event="reply", rpc_method=method, wire_bytes=len(wire.encode()))
                print(wire, flush=True)
        finally:
            record(event="exit")
            backstop.cancel()


if __name__ == "__main__":
    main()
