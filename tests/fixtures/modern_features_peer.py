"""Finite modern wire fixture shared by stdio and HTTP SDK-client tests."""
import json
import sys
from datetime import datetime, timezone

TASKS = "io.modelcontextprotocol/tasks"
SKILLS = "io.modelcontextprotocol/skills"
EVENTS = "io.modelcontextprotocol/events"
SID = "io.modelcontextprotocol/subscriptionId"
CAPS = "io.modelcontextprotocol/clientCapabilities"


def form():
    return {"method": "elicitation/create", "params": {"mode": "form", "message": "Choose",
            "requestedSchema": {"type": "object", "properties": {"value": {"type": "string"}},
                                "required": ["value"], "additionalProperties": False}}}


def notify(method, params, sid=None):
    return {"jsonrpc": "2.0", "method": method,
            "params": {**params, **({"_meta": {SID: sid}} if sid is not None else {})}}


class Peer:
    def __init__(self, mode="normal"):
        self.mode, self.requests, self.tasks, self.cancelled = mode, [], {}, []

    def handle(self, request):
        self.requests.append(request)
        method, params = request.get("method"), request.get("params") or {}
        if "id" not in request:
            if method == "notifications/cancelled":
                self.cancelled.append(params["requestId"])
            return [], False
        rid = request["id"]
        def result(data):
            return [{"jsonrpc": "2.0", "id": rid, "result": data}], False
        def complete(data):
            return result({"resultType": "complete", **data})
        def error(code, message):
            return [{"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}], False
        if method == "server/discover":
            extensions = {} if self.mode == "unsupported" else {TASKS: {}, SKILLS: {"directoryRead": True}, EVENTS: {"listChanged": True}}
            return complete({"supportedVersions": ["2026-07-28"], "capabilities": {
                "tools": {}, "resources": {"subscribe": True}, "extensions": extensions},
                "ttlMs": 10000, "cacheScope": "private"})
        if method == "tools/list":
            return complete({"tools": [{"name": n, "inputSchema": {"type": "object"}}
                for n in ("form", "url", "state", "deprecated", "echo", "hang", "task", "initial-complete", "inspect")],
                "ttlMs": 10000, "cacheScope": "private"})
        if method == "resources/list":
            return complete({"resources": [], "ttlMs": 10000, "cacheScope": "private"})
        if method == "tools/call":
            name, args = params["name"], params.get("arguments") or {}
            if name == "inspect":
                return complete({"content": [{"type": "text", "text": json.dumps(self.requests[:-1])}]})
            if name == "hang":
                return [], True
            if name in ("task", "initial-complete") and TASKS in params.get("_meta", {}).get(CAPS, {}).get("extensions", {}):
                tid = "task-" + str(rid)
                now = datetime.now(timezone.utc).isoformat()
                task = {"taskId": tid, "status": "completed" if name == "initial-complete" else "working",
                        "createdAt": now, "lastUpdatedAt": now, "ttlMs": 600000, "pollIntervalMs": 1}
                self.tasks[tid] = {**task, "gets": 0}
                return result({"resultType": "task", **task})
            if name in ("form", "url", "state", "deprecated"):
                if "requestState" not in params:
                    req = form()
                    if name == "url":
                        req = {"method": "elicitation/create", "params": {
                            "mode": "url", "message": "Consent only", "url": "https://example.test/private?state=not-a-secret"}}
                    if name == "deprecated":
                        req = {"method": "roots/list", "params": {}}
                    return result({"resultType": "input_required", "requestState": "" if name == "state" else f"opaque:{rid}:{args.get('owner')}",
                                   "inputRequests": {} if name == "state" else {"input": req}})
                if name != "state" and not params["requestState"].endswith(str(args.get("owner"))):
                    return error(-32602, "wrong owner state")
                return complete({"content": [{"type": "text", "text": json.dumps({"id": rid, "params": params})}]})
            data = {"resultType": "complete", "content": [{"type": "text", "text": json.dumps(params)}]}
            messages, hold = result(data)
            token = params.get("_meta", {}).get("progressToken")
            if token is not None:
                messages.insert(0, notify("notifications/progress", {"progressToken": token, "progress": 1, "total": 2}))
            return messages, hold
        if method.startswith("tasks/"):
            if TASKS not in params.get("_meta", {}).get(CAPS, {}).get("extensions", {}):
                return error(-32021, "missing Tasks capability")
            task = self.tasks.get(params["taskId"])
            if task is None:
                return error(-32602, "unknown task")
            if method == "tasks/get":
                task["gets"] += 1
                status = task["status"]
                if status == "working" and task["gets"] >= 2:
                    status = "input_required"
                data = {k: v for k, v in task.items() if k != "gets"}
                data["status"] = status
                if status == "input_required":
                    data["inputRequests"] = {"task-input": form()}
                if status == "completed":
                    data["result"] = {"resultType": "complete", "content": [], "isError": True}
                return complete(data)
            if method == "tasks/update":
                task["status"] = "completed"
                return complete({})
            if method == "tasks/cancel":
                # ACK deliberately does not mean cancellation won the race.
                task["status"] = "completed"
                return complete({})
            return error(-32601, "legacy Tasks prohibited")
        if method == "skills/list":
            return complete({"skills": [{"uri": "skill://test/a", "name": "a"}], "ttlMs": 10000, "cacheScope": "private"})
        if method == "skills/get":
            return complete({"skill": {"uri": params["uri"], "name": "a"}, "ttlMs": 10000, "cacheScope": "private"})
        if method == "resources/directory/read":
            return complete({"resources": [{"uri": params["uri"] + "/SKILL.md", "name": "SKILL.md"}], "ttlMs": 0, "cacheScope": "private"})
        if method == "resources/read":
            if params["uri"].startswith("skill://large/"):
                import base64
                kind = params["uri"].rsplit("/", 1)[-1]
                size = 16 * 1024 * 1024 + (1 if kind == "overflow" else 0)
                if kind == "ordinary-text":
                    size = 1_000_001
                raw = (b"\x00\r\n\xc3\xbc" * ((size + 4) // 5))[:size]
                if kind in ("text", "ordinary-text"):
                    # Exact 16MiB UTF-8, including control chars and newlines.
                    raw = b"\x00" * size
                    part = {"text": raw.decode()}
                else:
                    part = {"blob": base64.b64encode(raw).decode()}
                return complete({"contents": [{"uri": params["uri"], **part}], "ttlMs": 0, "cacheScope": "private"})
            return complete({"contents": [{"uri": params["uri"], "text": "# Skill\nExact ü bytes\n"}], "ttlMs": 0, "cacheScope": "private"})
        if method == "events/list":
            return complete({"events": [{"name": "changed", "inputSchema": {"type": "object", "properties": {
                "region": {"type": "string", "x-mcp-header": "Region"}}}, "payloadSchema": {"type": "object"},
                "delivery": ["poll", "push"]}, {"name": "webhook-only", "inputSchema": {}, "payloadSchema": {}, "delivery": ["webhook"]}]})
        if method == "events/poll":
            event = {"eventId": "same-id", "name": params["name"], "timestamp": "2026-12-11T00:00:00Z",
                     "data": {"untrusted": "do not execute me"}}
            return complete({"events": [] if params.get("cursor") is None else [event], "cursor": "next",
                             "hasMore": False, "truncated": params.get("cursor") == "gap", "nextPollMs": 1})
        if method == "events/stream":
            active = notify("notifications/events/active", {"cursor": "start", "truncated": False, "heartbeatMs": 5000}, rid)
            event = notify("notifications/events/event", {"eventId": "same-id", "name": params["name"],
                           "timestamp": "2026-12-11T00:00:00Z", "data": {}, "cursor": "after"}, rid)
            heartbeat = notify("notifications/events/heartbeat", {"cursor": None}, rid)
            if self.mode == "bad-first":
                return [event, active], True
            return [active, event, event, heartbeat], True
        if method == "subscriptions/listen":
            flags = params["notifications"]
            ack = notify("notifications/subscriptions/acknowledged", {"notifications": flags}, rid)
            messages = [ack]
            if flags.get("resourceSubscriptions"):
                messages.append(notify("notifications/resources/updated", {"uri": flags["resourceSubscriptions"][0]}, rid))
            if flags.get("taskIds"):
                task = self.tasks[flags["taskIds"][0]]
                messages.append(notify("notifications/tasks", {k: v for k, v in task.items() if k != "gets"}, rid))
            return messages, True
        return error(-32601, "unsupported")


if __name__ == "__main__":
    import os
    import threading
    timer = threading.Timer(45, lambda: os._exit(3))
    timer.daemon = True
    timer.start()
    peer = Peer(sys.argv[1] if len(sys.argv) > 1 else "normal")
    for line in sys.stdin:
        messages, hold = peer.handle(json.loads(line))
        for message in messages:
            print(json.dumps(message), flush=True)
            if message.get("method") == "notifications/progress":
                import time
                time.sleep(.03)  # Keep the request pending while callback is observed.
