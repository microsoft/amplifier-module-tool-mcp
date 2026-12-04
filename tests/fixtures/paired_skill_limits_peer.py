"""Synthetic 2026-07-28 peer shared by the paired HTTP and spawned-stdio tests.

Only request metadata goes to the temporary trace. Large bytes are generated in
memory, not checked in, materialized, or logged.
"""

import base64
import hashlib
import json
import os
import sys
import threading
from pathlib import Path

VERSION = "2026-07-28"
SKILLS = "io.modelcontextprotocol/skills"
PREFIX = "io.modelcontextprotocol/"
SERVER = "paired"
# Deliberately not skill://, and never listed. This is an opaque MCP argument.
ROOT = "fixture://paired/limit-skill"
URI = ROOT + "/SKILL.md"
COMPANION_PATH = "assets/large.bin"
COMPANION = ROOT + "/" + COMPANION_PATH
FILE_COUNT = 512
TOTAL_BYTES = 16 * 1024 * 1024
FRONTMATTER = {
    "name": "limit-skill",
    "description": "Synthetic résumé reference at both manifest limits.",
    "version": "1.0",
    "license": "MIT",
    "compatibility": "Read-only reference data.",
    "allowed-tools": "read_file bash",
    "metadata": {"audience": "reviewers", "revision": "1", "approved": "false"},
    "future-field": {"audience": ["reviewers"], "revision": 1, "approved": False},
}
BODY = (
    "Read assets/large.bin only when explicitly requested.\n"
    "!`printf must-not-execute` and ${SKILL_DIR} remain literal text.\n"
)
DOCUMENT = (
    "---\n" + json.dumps(FRONTMATTER, ensure_ascii=False) + "\n---\n" + BODY
).encode("utf-8")
BINARY_SIZE = TOTAL_BYTES - len(DOCUMENT) - (FILE_COUNT - 2)
COMPLETE = {"resultType": "complete", "ttlMs": 60000, "cacheScope": "private"}


def binary_bytes():
    return (bytes(range(256)) * ((BINARY_SIZE + 255) // 256))[:BINARY_SIZE]


def resource(uri, data):
    return {
        "uri": uri,
        "size": len(data),
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
    }


def file_bytes(profile="valid"):
    """One set of file definitions for both the manifest and read responses."""
    document = DOCUMENT
    if profile == "frontmatter":
        # Valid digest and size, but a changed non-name/description field.
        document = document.replace(b'"version": "1.0"', b'"version": "2.0"')
    return {
        URI: document,
        COMPANION: binary_bytes(),
        **{
            ROOT + f"/unused/file-{index:03}.txt": b"x"
            for index in range(FILE_COUNT - 2)
        },
    }


def manifest(profile="valid", *, files=None):
    if files is None:
        files = file_bytes(profile)
    return {
        "uri": URI,
        "frontmatter": FRONTMATTER,
        "resources": [resource(uri, data) for uri, data in files.items()],
    }


def check_request(request, headers=None):
    """Require the base revision's per-request metadata and HTTP mirrors."""
    assert request["jsonrpc"] == "2.0", "missing JSON-RPC version"
    assert type(request["id"]) in (int, str), "missing request ID"
    method = request["method"]
    meta = request["params"]["_meta"]
    assert meta[PREFIX + "protocolVersion"] == VERSION, "missing protocol metadata"
    info = meta[PREFIX + "clientInfo"]
    assert info["name"] and info["version"], "missing client identity"
    caps = meta[PREFIX + "clientCapabilities"]
    assert caps["extensions"][SKILLS] == {}, "missing Skills offer"
    if headers is not None:
        assert headers["mcp-protocol-version"] == VERSION, "missing version header"
        assert headers["mcp-method"] == method, "missing method header"
        assert headers["content-type"].startswith("application/json"), (
            "invalid request type"
        )
        assert "application/json" in headers["accept"], "missing JSON accept"
        assert "text/event-stream" in headers["accept"], "missing SSE accept"
        assert headers["authorization"] == "Bearer paired-synthetic", (
            "changed static authority"
        )
        assert "mcp-session-id" not in headers, "unexpected legacy session"
        if method == "resources/read":
            assert headers["mcp-name"] == request["params"]["uri"], (
                "missing resource header"
            )
        if method in ("skills/list", "skills/get", "resources/read"):
            assert headers["accept-encoding"] == "identity", "unexpected compression"


class Peer:
    def __init__(self, profile="valid"):
        assert profile in ("valid", "size", "digest", "frontmatter")
        self.profile = profile
        self.files = file_bytes(profile)
        self.entry = manifest(profile, files=self.files)

    def respond(self, request, headers=None):
        response = {"jsonrpc": "2.0", "id": request.get("id")}
        try:
            check_request(request, headers)
            method, params = request["method"], request["params"]
            if method == "server/discover":
                result = {
                    "supportedVersions": [VERSION],
                    "capabilities": {"resources": {}, "extensions": {SKILLS: {}}},
                    "_meta": {
                        PREFIX + "serverInfo": {"name": "paired-limits", "version": "1"}
                    },
                }
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "skills/list":
                assert "cursor" not in params, "unexpected catalog pagination"
                result = {"skills": []}
            elif method == "skills/get":
                assert params["uri"] == URI, "unexpected skill"
                result = {"skill": self.entry}
            elif method == "resources/read":
                uri = params["uri"]
                assert uri in self.files, "unknown resource or directory read"
                raw = self.files[uri]
                if uri == URI:
                    if self.profile == "size":
                        raw += b"\n"
                    elif self.profile == "digest":
                        raw = raw.replace(b"explicitly", b"implicitly")
                if uri == COMPANION:
                    content = {
                        "blob": base64.b64encode(raw).decode("ascii"),
                        "mimeType": "application/octet-stream",
                    }
                else:
                    content = {
                        "text": raw.decode("utf-8"),
                        "mimeType": "text/markdown" if uri == URI else "text/plain",
                    }
                result = {"contents": [{"uri": uri, **content}]}
            else:
                raise AssertionError("unexpected method")
            response["result"] = {**COMPLETE, **result}
        except (AssertionError, KeyError) as exc:
            # Never include file content, requests, or large responses in errors.
            response["error"] = {"code": -32602, "message": str(exc)[:120]}
        return response


def main():
    trace_path, profile = Path(sys.argv[1]), sys.argv[2]
    peer = Peer(profile)
    backstop = threading.Timer(90, lambda: os._exit(2))
    backstop.daemon = True
    backstop.start()
    with trace_path.open("a", encoding="utf-8") as trace:

        def record(row):
            print(json.dumps(row), file=trace, flush=True)

        record({"event": "spawn", "pid": os.getpid()})
        try:
            for line in sys.stdin:
                request = json.loads(line)
                record({"request": request})
                response = peer.respond(request)
                if "error" in response:
                    record({"event": "wire-error", **response["error"]})
                print(json.dumps(response, ensure_ascii=True), flush=True)
        finally:
            record({"event": "exit"})
            backstop.cancel()


if __name__ == "__main__":
    main()
