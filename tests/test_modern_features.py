"""Actual SDK framed stdio and Streamable HTTP paths for modern features."""
import asyncio
import base64
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import pytest
from mcp import types

from amplifier_module_tool_mcp import connection as engine
from amplifier_module_tool_mcp.connection import Connection
from amplifier_module_tool_mcp.interaction import InteractionHandlers, StaleContinuation, UnsupportedInteraction
from amplifier_module_tool_mcp.skills_transport import UnsupportedExtension
from amplifier_module_tool_mcp.subscriptions import SubscriptionOptions
from tests.fixtures.modern_features_peer import Peer, CAPS, TASKS

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(15)]


async def defer(*args):
    return None


class Stream(httpx2.AsyncByteStream):
    def __init__(self, frames, hold):
        self.frames, self.hold, self.closed = frames, hold, False

    async def __aiter__(self):
        for frame in self.frames:
            yield ("data: " + json.dumps(frame) + "\n\n").encode()
            await asyncio.sleep(.03 if frame.get("method") == "notifications/progress" else 0)
        if self.hold:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


@asynccontextmanager
async def connected(monkeypatch, transport, mode="normal"):
    requests, streams = [], []
    if transport == "http":
        peer = Peer(mode)
        original = httpx2.AsyncClient
        async def handle(request):
            requests.append(request)
            assert request.method == "POST"
            body = json.loads(request.content)
            messages, hold = peer.handle(body)
            if "id" not in body:
                return httpx2.Response(202)
            if hold or len(messages) > 1 or (mode == "sse" and body.get("method") == "resources/read"):
                stream = Stream(messages, hold)
                streams.append(stream)
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
            return httpx2.Response(200, json=messages[0])
        monkeypatch.setattr(engine.httpx2, "AsyncClient", lambda **kwargs: original(transport=httpx2.MockTransport(handle), **kwargs))
        config = {"name": "fixture", "transport": "streamable-http", "url": "https://fixture.test/mcp"}
    else:
        config = {"name": "fixture", "command": sys.executable,
                  "args": [str(Path(__file__).parent / "fixtures/modern_features_peer.py"), mode]}
    connection = Connection(config)
    try:
        await connection.ready
        await connection.all_tools()
        yield connection, requests
    finally:
        await connection.close()
        if transport == "http":
            monkeypatch.setattr(engine.httpx2, "AsyncClient", original)
        assert not connection._interactive_active and not connection._stream_routes
        assert all(stream.closed for stream in streams)


async def captured(c):
    result = await c.request("call_tool", "inspect", {})
    return json.loads(result["content"][0]["text"])


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_interleaved_forms_exact_state_new_ids_and_capabilities(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        handlers = InteractionHandlers(form=defer)
        a, b = await asyncio.gather(
            c.invoke_tool("form", {"owner": "a"}, context="a", handlers=handlers),
            c.invoke_tool("form", {"owner": "b"}, context="b", handlers=handlers))
        assert a.pending.supported and b.pending.supported
        with pytest.raises(StaleContinuation):
            await c.resume(a.pending.continuation_id, {}, context="b")
        with pytest.raises(ValueError):
            await c.resume(a.pending.continuation_id, {"input": {"action": "accept", "content": {"value": 2}}}, context="a")
        done = await c.resume(a.pending.continuation_id, {"input": {"action": "accept", "content": {"value": "yes"}}}, context="a")
        assert done.kind == "complete"
        with pytest.raises(StaleContinuation):
            await c.resume(a.pending.continuation_id, {}, context="a")
        done_b = await c.resume(b.pending.continuation_id, {"input": types.ElicitResult(action="decline")}, context="b")
        assert done_b.kind == "complete"
        requests = [r for r in await captured(c) if r["method"] == "tools/call"]
        assert len(requests) == 4 and len({r["id"] for r in requests}) == 4
        for request in requests:
            caps = request["params"]["_meta"][CAPS]
            assert caps.get("elicitation") == {"form": {}}
            assert "sampling" not in caps and "roots" not in caps and TASKS not in caps.get("extensions", {})
        resumed = [r for r in requests if "requestState" in r["params"]]
        assert {r["params"]["requestState"].split(":")[-1] for r in resumed} == {"a", "b"}


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_url_stateonly_unsupported_and_cancel_are_not_browser_or_replay(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, http):
        pending = await c.invoke_tool("url", {}, context="url", handlers=InteractionHandlers(url=defer))
        assert await c.resolve_inputs(pending.pending, context="url") is None
        with pytest.raises(ValueError):
            await c.resume(pending.pending.continuation_id, {"input": {"action": "accept", "content": {}}}, context="url")
        result = await c.resume(pending.pending.continuation_id, {"input": {"action": "cancel"}}, context="url")
        assert result.kind == "complete"
        state = await c.invoke_tool("state", {}, context="state")
        complete = await c.resume(state.pending.continuation_id, {}, context="state")
        assert json.loads(complete.result["content"][0]["text"])["params"]["requestState"] == ""
        bad = await c.invoke_tool("deprecated", {}, context="bad")
        assert not bad.pending.supported
        with pytest.raises(UnsupportedInteraction):
            await c.resume(bad.pending.continuation_id, {"input": {"roots": []}}, context="bad")
        assert (await c.invoke_tool("echo", {}, context="other")).kind == "complete"
        assert all(str(r.url) == "https://fixture.test/mcp" for r in http)


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_cancel_and_deadline_are_per_invocation_not_global(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        with pytest.raises(TimeoutError):
            await c.invoke_tool("hang", {}, context="hang", timeout=.15)
        assert c.is_connected
        assert (await c.invoke_tool("echo", {}, context="fine")).kind == "complete"
        progress = []
        async def on_progress(event):
            progress.append(event)
        await c.invoke_tool("echo", {}, context="progress", progress=on_progress)
        assert len(progress) == 1
        assert progress[0].context == "progress" and progress[0].revision == 1
        assert progress[0].progress == 1 and progress[0].total == 2
        calls = [r for r in await captured(c) if r["method"] == "tools/call" and r["params"]["name"] == "hang"]
        assert len(calls) == 1


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_modern_tasks_ack_not_terminal_context_and_headers(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, http):
        handlers = InteractionHandlers(form=defer)
        started = await c.invoke_tool("task", {}, context="task", task=True, handlers=handlers)
        assert started.kind == "task"
        handle = started.task
        assert handle.status == "working"
        with pytest.raises(StaleContinuation):
            await c.task_get(handle.handle_id, context="foreign")
        first = await c.task_get(handle.handle_id, context="task")
        second = await c.task_get(handle.handle_id, context="task")
        assert first.status == "working" and second.status == "input_required"
        ack = await c.task_update(handle.handle_id, {"task-input": {"action": "accept", "content": {"value": "ok"}}}, context="task")
        assert ack.status == "input_required" and ack.update_requested
        with pytest.raises(ValueError):
            await c.task_update(handle.handle_id, {"task-input": {"action": "decline"}}, context="task")
        final = await c.task_get(handle.handle_id, context="task")
        assert final.status == "completed" and final.detail["result"]["isError"] is True
        other = await c.invoke_tool("task", {}, context="cancel", task=True)
        ack = await c.task_cancel(other.task.handle_id, context="cancel")
        assert ack.status == "working" and ack.cancellation_requested
        assert (await c.task_get(other.task.handle_id, context="cancel")).status == "completed"
        immediate = await c.invoke_tool("initial-complete", {}, context="immediate", task=True)
        assert immediate.task.status == "completed"
        assert (await c.task_get(immediate.task.handle_id, context="immediate")).detail["result"]
        saved = c.export_task(handle.handle_id, context="task")
        restored = c.restore_task(saved, context="task", handlers=handlers)
        assert (await c.task_get(restored.handle_id, context="task")).status == "completed"
        for request in http:
            body = json.loads(request.content)
            if body.get("method", "").startswith("tasks/"):
                assert request.headers["mcp-name"] == body["params"]["taskId"]
        assert not any(r.get("method") in ("tasks/list", "tasks/result") for r in await captured(c))


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_skills_and_events_poll_push_demux_and_lifecycle(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, http):
        assert (await c.skills_list())["skills"][0]["uri"] == "skill://test/a"
        assert (await c.skills_get("skill://test/a"))["skill"]["uri"] == "skill://test/a"
        assert base64.b64decode((await c.skills_read_resource("skill://test/a/SKILL.md"))["contents"][0]["blob"]).endswith("ü bytes\n".encode())
        assert (await c.skills_directory_read("skill://test/a"))["resources"]
        await c.events_list()
        assert not (await c.events_poll("changed", {}, context="poll"))["events"]
        gap = await c.events_poll("changed", {}, context="poll", cursor="gap")
        assert gap["truncated"] and gap["events"]
        with pytest.raises(UnsupportedExtension):
            await c.events_poll("webhook-only", {}, context="no-receiver")
        events_a, events_b = [], []
        async def a(event): events_a.append(event)
        async def b(event): events_b.append(event)
        sa = await c.events_stream("changed", {"region": "eu"}, a, context="a")
        sb = await c.events_stream("changed", {"region": "us"}, b, context="b")
        for _ in range(200):
            if len(events_a) >= 3 and len(events_b) >= 3: break
            await asyncio.sleep(.01)
        assert [e.method for e in events_a] == ["notifications/events/active", "notifications/events/event", "notifications/events/heartbeat"]
        assert len(events_b) == 3 and sa.request_id != sb.request_id
        assert sa.cursor is None and sb.cursor is None
        await sa.close()
        assert not sb.driver.done()
        await sb.close()
        for request in http:
            body = json.loads(request.content)
            if body.get("method") == "events/stream":
                assert request.headers["mcp-name"] == "changed"
                assert request.headers["mcp-param-region"] == body["params"]["arguments"]["region"]


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_capability_absence_fallback_and_bad_stream_locality(monkeypatch, transport):
    async with connected(monkeypatch, transport, "unsupported") as (c, _):
        assert (await c.invoke_tool("task", {}, context="fallback", task=True)).kind == "complete"
        with pytest.raises(UnsupportedExtension): await c.skills_list()
        with pytest.raises(UnsupportedExtension): await c.events_list()
        methods = [r.get("method") for r in await captured(c)]
        assert not any(m.startswith(("events/", "skills/", "tasks/")) for m in methods)
    async with connected(monkeypatch, transport, "bad-first") as (c, _):
        await c.events_list()
        with pytest.raises(ValueError, match="preceded"):
            await c.events_stream("changed", {}, defer, context="bad")
        assert (await c.invoke_tool("echo", {}, context="still-alive")).kind == "complete"


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_resource_and_task_subscriptions(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        started = await c.invoke_tool("task", {}, context="owner", task=True)
        events = []
        async def observe(event): events.append(event)
        stream = await c.subscribe(SubscriptionOptions(resource_subscriptions=("res://one",), task_handles=(started.task.handle_id,)),
                                   observe, context="owner")
        for _ in range(200):
            if len(events) >= 2: break
            await asyncio.sleep(.01)
        assert {e.method for e in events} == {"notifications/resources/updated", "notifications/tasks"}
        assert stream.honored["taskIds"] == [started.task.task_id]
        await stream.close()
