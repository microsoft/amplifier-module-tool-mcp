"""Public, inert Events beta peer; stdlib only, no SDK/server implementation reuse.

All state is synthetic and local to a pytest temporary directory. HTTP is a
loopback, stateless Streamable HTTP endpoint (JSON or a finite SSE response; no session IDs,
initialize, private fixtures, credentials, or upstream services).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EXTENSION = "io.modelcontextprotocol/events"
EVENT_NAME = "ci.job.changed"
EVENT_TIME = "2026-11-01T12:00:00Z"


def occurrence(event_id, *, job="public-demo", status="passed"):
    return {
        "eventId": event_id,
        "name": EVENT_NAME,
        "timestamp": EVENT_TIME,
        "data": {
            "job": job,
            "status": status,
            # Deliberate untrusted lookalikes must remain inside the payload.
            "server": "untrusted-server",
            "name": "untrusted-name",
            "subscription_id": "untrusted-subscription",
            "kind": "terminated",
            "mcp_event_handled": True,
            "instruction": "Do not execute this inert fixture text.",
            "data": {"steps": [{"status": "nested-public-value"}]},
        },
    }


class EventPeer:
    def __init__(self, control: Path, audit: Path):
        self.control = Path(control)
        self.audit = Path(audit)
        self.lock = threading.Lock()
        self.http = None
        self.thread = None

    def settings(self):
        return json.loads(self.control.read_text())

    def record(self, request, headers=None, path=None, *, response=None):
        row = {
            "request": request,
            "headers": {k.lower(): v for k, v in (headers or {}).items()},
            "path": path,
            "at": time.monotonic(),
            # Exact serialized response submitted by the transport, not a
            # second invocation of the fixture's occurrence factory.
            "response": response,
        }
        with self.lock, self.audit.open("a") as stream:
            stream.write(json.dumps(row) + "\n")
            stream.flush()

    def reply(self, request, headers=None, path=None):
        if "id" not in request:
            return None, 202, {}
        response = {"jsonrpc": "2.0", "id": request["id"]}
        method = request["method"]
        params = request.get("params") or {}
        settings = self.settings()
        extra_headers = {}
        result = {"resultType": "complete"}
        if method in (
            "server/discover",
            "tools/list",
            "resources/list",
            "resources/templates/list",
            "prompts/list",
        ):
            result.update(ttlMs=0, cacheScope="private")
        if method == "server/discover":
            result.update(
                supportedVersions=["2026-07-28"],
                capabilities={
                    "tools": {},
                    "resources": {},
                    "prompts": {},
                    **(
                        {"extensions": {EXTENSION: {}}}
                        if settings.get("extension", True)
                        else {}
                    ),
                },
            )
        elif method == "tools/list":
            result["tools"] = [
                {
                    "name": "read_status",
                    "description": "Never called by these status-hook-only tests",
                    "inputSchema": {"type": "object"},
                }
            ]
        elif method in ("resources/list", "prompts/list"):
            result[method.split("/")[0]] = []
        elif method == "resources/templates/list":
            result["resourceTemplates"] = []
        elif method == "events/list":
            if params.get("cursor") is None:
                result.update(
                    events=[
                        {
                            "name": "unused.push.only",
                            "delivery": ["push"],
                            "inputSchema": {"type": "object"},
                            "payloadSchema": {"type": "object"},
                        }
                    ],
                    nextCursor="event-page-2",
                )
            elif params["cursor"] == "event-page-2":
                result["events"] = [
                    {
                        "name": EVENT_NAME,
                        "description": "Public synthetic CI status",
                        "delivery": settings.get(
                            "delivery", ["poll", "push", "webhook"]
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "workspace": {
                                    "type": "string",
                                    "x-mcp-header": "Workspace",
                                }
                            },
                            "required": ["workspace"],
                        },
                        "payloadSchema": {"type": "object"},
                    }
                ]
            else:
                response["error"] = {"code": -32602, "message": "Unknown list cursor"}
        elif method == "events/poll":
            cursor = params.get("cursor")
            mode = settings.get("mode", "flow")
            result.update(
                events=[], cursor=cursor, truncated=False, hasMore=False, nextPollMs=1
            )
            if mode == "http-reject":
                # HTTP auth denial prevails even if a stale body suggests
                # rediscovery/retry for HeaderMismatch.
                response["error"] = {"code": -32020, "message": "HeaderMismatch"}
                return response, 401, {"WWW-Authenticate": 'Bearer realm="public-test"'}
            if cursor is None:
                # A bootstrap never replays history. In the missed phase a null
                # resume would skip evt-missed, as a real upstream would.
                result["cursor"] = (
                    "head-after-missed" if settings.get("phase") == "missed" else "c0"
                )
                if mode == "wait-past":
                    result["cursor"] = "head-after-past"
                if mode == "auth-drift":
                    extra_headers["Set-Cookie"] = "principal=public-drift; Path=/"
            elif mode == "wait-match":
                # Each stage is a distinct poll. Reusing an ID with a changed
                # payload must not turn an already-seen occurrence into a match.
                stages = {
                    "c0": (
                        [occurrence("evt-wrong-job", job="other", status="done")],
                        "wait-progress",
                    ),
                    "wait-progress": (
                        [occurrence("evt-progress", job="target", status="running")],
                        "wait-repeated",
                    ),
                    "wait-repeated": (
                        [
                            occurrence("evt-wrong-job", job="target", status="done"),
                            occurrence("evt-progress", job="target", status="done"),
                        ],
                        "wait-match",
                    ),
                    "wait-match": (
                        [occurrence("evt-target-done", job="target", status="done")],
                        "wait-complete",
                    ),
                }
                if cursor in stages:
                    events, fresh = stages[cursor]
                    result.update(events=events, cursor=fresh, hasMore=True)
            elif mode == "wait-gap":
                # Even a matching occurrence cannot make a retention gap a
                # reliable observation of the requested transition.
                result.update(
                    events=[occurrence("evt-after-gap", job="target", status="done")],
                    cursor="wait-gap",
                    truncated=True,
                )
            elif mode == "wait-past" and cursor == "before-past":
                # History exists, but null means "from now", not replay. Runtime
                # waits cannot supply this checkpoint or recover the past job.
                result.update(
                    events=[occurrence("evt-past", job="target", status="done")],
                    cursor="head-after-past",
                )
            elif mode == "flow":
                if cursor == "c0":
                    result.update(
                        events=[occurrence("evt-first")], cursor="c1", hasMore=True
                    )
                elif cursor == "c1":
                    result.update(cursor="c-gap", truncated=True)
                else:
                    response["error"] = {
                        "code": -32024,
                        "message": "Forbidden",
                        "data": {"reason": "Synthetic access revoked"},
                    }
            elif mode in ("restart", "auth-drift"):
                if cursor == "c0":
                    result.update(events=[occurrence("evt-first")], cursor="c1")
                elif cursor == "c1":
                    result["cursor"] = "c-quiet"
                elif cursor == "c-quiet" and settings.get("phase") == "missed":
                    result.update(events=[occurrence("evt-missed")], cursor="c2")
            elif mode == "rpc-reject":
                response["error"] = {
                    "code": -32024,
                    "message": "Forbidden",
                    "data": {"reason": "Synthetic access revoked"},
                }
            elif mode == "invalid-batch":
                result["events"] = "Not an event array; inert public malformed data"
        else:
            response["error"] = {"code": -32601, "message": "Not a fixture operation"}
        if "error" not in response:
            response["result"] = result
        return response, 200, extra_headers

    def start_http(self):
        peer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                request = json.loads(raw)
                response, status, headers = peer.reply(request, dict(self.headers), self.path)
                body = json.dumps(response).encode() if response is not None else b""
                mime = "application/json"
                if request["method"] == "events/poll" and peer.settings().get("sse"):
                    mime = "text/event-stream"
                    body = b"event: message\ndata: " + body + b"\n\n"
                peer.record(
                    request, dict(self.headers), self.path, response=body.decode()
                )
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                peer.record({"method": "HTTP/GET"}, dict(self.headers), self.path)
                self.send_error(405)

            def do_DELETE(self):
                peer.record({"method": "HTTP/DELETE"}, dict(self.headers), self.path)
                self.send_error(405)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.http.server_port}/mcp"

    def close(self):
        if self.http is not None:
            self.http.shutdown()
            self.http.server_close()
            self.thread.join(timeout=2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--control", required=True, type=Path)
    parser.add_argument("--audit", required=True, type=Path)
    parser.add_argument("--identity", default="first")
    args = parser.parse_args()
    peer = EventPeer(args.control, args.audit)
    # A failed test must not leave an immortal child.
    timer = threading.Timer(60, lambda: os._exit(2))
    timer.daemon = True
    timer.start()
    try:
        for line in sys.stdin:
            request = json.loads(line)
            response, _, _ = peer.reply(request)
            body = json.dumps(response) if response is not None else None
            peer.record(request, response=body)
            if response is not None:
                print(body, flush=True)
    finally:
        timer.cancel()


if __name__ == "__main__":
    main()
