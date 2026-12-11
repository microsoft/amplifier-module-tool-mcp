"""Negative controls for the new request/lifetime boundaries, with real SDK I/O."""
import asyncio
import copy
import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx2
import pytest
from mcp import types
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

from amplifier_module_tool_mcp.connection import _ReadStream
from amplifier_module_tool_mcp.interaction import InteractionHandlers, StaleContinuation, UnsupportedInteraction
from amplifier_module_tool_mcp.subscriptions import StreamRoute, SubscriptionOptions, SubscriptionLost
from amplifier_module_tool_mcp.tasks import CreateTaskResult, GetTaskResult, TaskAck
from tests.fixtures.modern_features_peer import Peer, notify, SID
from tests.test_modern_features import connected, captured, defer

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(20)]


def task_fields():
    now = datetime.now(timezone.utc).isoformat()
    return dict(taskId="id", status="working", createdAt=now, lastUpdatedAt=now, ttlMs=None)


@pytest.mark.parametrize("value,model", [
    ({"task": {"taskId": "old", "status": "cancelled"}}, TaskAck),
    (task_fields(), CreateTaskResult),
    ({**task_fields(), "ttlMs": True}, GetTaskResult),
    ({**task_fields(), "result": {"content": []}}, GetTaskResult),
    ({**task_fields(), "status": "completed", "result": {"resultType": "input_required"}}, GetTaskResult),
])
async def test_tasks_reject_legacy_and_contradictory_wire(value, model):
    with pytest.raises(ValidationError): model.model_validate(value)


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_identity_change_during_policy_never_sends_resumed_or_task_request(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        result = await c.invoke_tool("form", {}, context="one", handlers=InteractionHandlers(form=defer))
        task = await c.invoke_tool("task", {}, context="task", task=True)
        previous = c._authorization_context
        async def switch(*args): c._authorization_context = "another-account"
        c.before_request = switch
        with pytest.raises(StaleContinuation):
            await c.resume(result.pending.continuation_id, {"input": {"action": "decline"}}, context="one")
        c._authorization_context = previous
        with pytest.raises(StaleContinuation): await c.task_cancel(task.task.handle_id, context="task")
        c.before_request = None
        c._authorization_context = previous
        sent = await captured(c)
        assert not any(r["method"] == "tasks/cancel" for r in sent)
        assert len([r for r in sent if r["method"] == "tools/call" and r["params"]["name"] == "form"]) == 1
        assert (await c.invoke_tool("echo", {}, context="unrelated")).kind == "complete"


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_restore_is_canonical_not_new_mutation_permission(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        task = (await c.invoke_tool("task", {}, context="task", task=True)).task
        saved = c.export_task(task.handle_id, context="task")
        restored = c.restore_task(saved, context="task")
        assert restored.handle_id == task.handle_id
        await c.task_cancel(task.handle_id, context="task")
        stale = c.restore_task(saved, context="task")
        assert stale.cancellation_requested
        with pytest.raises(ValueError, match="already"):
            await c.task_cancel(stale.handle_id, context="task")
        assert len([r for r in await captured(c) if r["method"] == "tasks/cancel"]) == 1
        for method, args in ((c.invoke_resource, ("res://a",)), (c.invoke_prompt, ("a",))):
            with pytest.raises(UnsupportedInteraction): await method(*args, context="no-task", task=True)


async def test_task_completion_uses_original_contract(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        c._tools["task"]["outputSchema"] = {"type": "object", "required": ["original"]}
        task = (await c.invoke_tool("task", {}, context="task", task=True)).task
        c._tools["task"].pop("outputSchema")
        record = c._tasks[task.handle_id]
        raw = {**task_fields(), "taskId": task.task_id, "status": "completed",
               "result": {"resultType": "complete", "content": [], "structuredContent": {}}}
        with pytest.raises(ValueError): await c._apply_task(record, raw)
        assert record.handle.status == "working"
        raw["result"]["structuredContent"] = {"original": True}
        assert (await c._apply_task(record, raw)).status == "completed"


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_task_capacity_reserved_before_send_and_expiry_reclaims_it(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        task = (await c.invoke_tool("task", {}, context="task", task=True)).task
        original = c._tasks[task.handle_id]
        # Fill the bounded owner with synthetic still-live records, not 127
        # redundant remote effects. The attempted overflow uses real SDK I/O.
        for i in range(127):
            handle = replace(task, handle_id=f"retained-{i}", task_id=f"remote-{i}")
            c._tasks[handle.handle_id] = replace(original, handle=handle, lock=asyncio.Lock())
        calls = len([r for r in await captured(c) if r["method"] == "tools/call" and r["params"]["name"] == "task"])
        with pytest.raises(ValueError, match="before dispatch"):
            await c.invoke_tool("task", {}, context="task", task=True)
        assert len([r for r in await captured(c) if r["method"] == "tools/call" and r["params"]["name"] == "task"]) == calls
        c._tasks["retained-0"].handle = replace(c._tasks["retained-0"].handle, expires_at=0)
        assert len(c.known_tasks(context="task")) == 127
        current = await c.invoke_tool("task", {}, context="task", task=True)
        assert current.kind == "task" and not c._task_reservations
        assert len(c._tasks) == 128
        # A known terminal receipt is replaceable capacity, never live eviction.
        c._tasks["retained-1"].handle = replace(c._tasks["retained-1"].handle, status="completed")
        assert (await c.invoke_tool("task", {}, context="task", task=True)).kind == "task"
        assert "retained-1" not in c._tasks and len(c._tasks) == 128


async def test_task_reservations_cover_concurrent_and_pending_rounds(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        c._task_reservations.update(f"held-{i}" for i in range(127))
        entered, release = asyncio.Event(), asyncio.Event()
        async def before(*_):
            entered.set()
            await release.wait()
        c.before_request = before
        first = asyncio.create_task(c.invoke_tool("task", {}, context="one", task=True))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert len(c._task_reservations) == 128
            with pytest.raises(ValueError, match="before dispatch"):
                await c.invoke_tool("task", {}, context="two", task=True)
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            c.before_request = None
        assert len(c._task_reservations) == 127
        c._task_reservations.clear()
        pending = await c.invoke_tool("form", {}, context="three", task=True, handlers=InteractionHandlers(form=defer))
        assert pending.kind == "input_required" and len(c._task_reservations) == 1
        c.abandon(pending.pending.continuation_id, context="three")
        assert not c._task_reservations


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_invocation_dispatch_observation_distinguishes_local_refusal(monkeypatch, transport):
    from amplifier_module_tool_mcp.interaction import DispatchStatus
    from amplifier_module_tool_mcp.schema import SchemaValidationError
    async with connected(monkeypatch, transport) as (c, _):
        c._tools["echo"]["inputSchema"] = {"type": "object", "required": ["needed"]}
        refused = DispatchStatus()
        with pytest.raises(SchemaValidationError):
            await c.invoke_tool("echo", {"private": "do not disclose"}, context="bad", dispatch_status=refused)
        assert refused.started is False
        assert not [r for r in await captured(c) if r["method"] == "tools/call" and r["params"]["name"] == "echo"]
        c._tools["echo"]["inputSchema"] = {"type": "object"}
        sent = DispatchStatus()
        assert (await c.invoke_tool("echo", {}, context="good", dispatch_status=sent)).kind == "complete"
        assert sent.started is True
        # A post-dispatch output validation failure must not say not_sent.
        c._tools["echo"]["outputSchema"] = {"type": "object", "required": ["unavailable"]}
        failed = DispatchStatus()
        with pytest.raises(ValueError):
            await c.invoke_tool("echo", {}, context="output", dispatch_status=failed)
        assert failed.started is True


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_host_verified_task_namespace_allows_explicit_recovery_not_live_replay(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        namespace = ["host-attested-A"]
        monkeypatch.setattr(type(c), "durable_source_binding", property(lambda _: namespace[0]))
        task = (await c.invoke_tool("task", {}, context="task", task=True)).task
        saved = c.export_task(task.handle_id, context="task")
        if transport == "http":
            # Match the actual observed header state: an invented context alone
            # must (correctly) fail the final HTTP guard on the next request.
            http = c._approval_http.http
            http.headers["Authorization"] = "Bearer synthetic-refreshed-A"
            await c._observe_authorization(http.build_request("POST", c.url, json={}))
        else:
            c._authorization_context = "refreshed-token-A"
        with pytest.raises(StaleContinuation):
            await c.task_get(task.handle_id, context="task")
        restored = c.restore_task(saved, context="task")
        assert restored.handle_id == task.handle_id
        await c.task_get(restored.handle_id, context="task")
        sent = await captured(c)
        assert len([r for r in sent if r["method"] == "tools/call" and r["params"]["name"] == "task"]) == 1
        assert len([r for r in sent if r["method"] == "tasks/get"]) == 1
        namespace[0] = "host-attested-B"
        with pytest.raises(StaleContinuation):
            c.restore_task(saved, context="task")

async def test_events_reconnect_preserves_dedup_identity_guard(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        got, ready = [], asyncio.Event()
        async def observe(e):
            got.append(e)
            if e.method.endswith("/heartbeat"): ready.set()
        current = True
        def guard():
            if not current: raise ValueError("revoked")
        first = await c.events_stream("changed", {}, observe, context="a", dispatch_guard=guard)
        await asyncio.wait_for(ready.wait(), 3)
        with pytest.raises(ValueError): await c.events_reconnect(first, "changed", {"region": "different"}, observe, context="a")
        ready.clear()
        second = await c.events_reconnect(first, "changed", {}, observe, context="a")
        await asyncio.wait_for(ready.wait(), 3)
        assert len([e for e in got if e.method.endswith("/event")]) == 1
        assert first.request_id != second.request_id
        current = False
        with pytest.raises(ValueError, match="revoked"):
            await c.events_reconnect(second, "changed", {}, observe, context="a")
        await second.close()


async def test_http_cross_stream_spoof_not_delivered_to_sibling(monkeypatch):
    original = Peer.handle
    ids = []
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "events/stream":
            ids.append(request["id"])
            if len(ids) == 2:
                frames[1]["params"]["_meta"][SID] = ids[0]
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        seen = []
        async def observe(e): seen.append(e)
        one = await c.events_stream("changed", {}, observe, context="one")
        async with asyncio.timeout(3):
            while not any(e.method.endswith("/heartbeat") for e in seen):
                await asyncio.sleep(.01)
        before = len(seen)
        try:
            two = await c.events_stream("changed", {}, defer, context="two")
        except ValueError:
            two = None
        if two:
            with pytest.raises(ValueError): await two.wait()
        assert len(seen) == before and not one.driver.done()


async def test_parent_close_joins_consumer_after_final_response(monkeypatch):
    original = Peer.handle
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "events/stream":
            return frames + [{"jsonrpc": "2.0", "id": request["id"], "result":
                {"resultType": "complete", "_meta": {SID: request["id"]}}}], False
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        entered = asyncio.Event()
        async def block(e):
            entered.set()
            await asyncio.Event().wait()
        route = await c.events_stream("changed", {}, block, context="close")
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(asyncio.shield(route.driver), 2)
        assert route in c._owned_routes
        await c.close()
        assert route.consumer.done() and not c._owned_routes


async def test_concurrent_stream_capacity_reserves_before_dispatch(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        results = await asyncio.gather(*(c.events_stream("changed", {}, defer, context=str(i)) for i in range(33)), return_exceptions=True)
        assert sum(isinstance(r, ValueError) for r in results) == 1
        assert len(c._owned_routes) == 32
        assert len([r for r in await captured(c) if r["method"] == "events/stream"]) == 32


async def test_incoming_veto_precedes_routing_and_exception_frames_preserved(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        value = SessionMessage(types.JSONRPCNotification.model_validate(notify("notifications/events/active", {}, 5)))
        class Input:
            async def receive(self): return value
        seen = []
        c._route_incoming = lambda *a, **kw: seen.append(a)
        def refuse(message): raise ValueError("owner veto")
        c.incoming_guard = refuse
        with pytest.raises(ValueError, match="owner veto"): await _ReadStream(Input(), c).receive()
        assert not seen
        c.incoming_guard = None
        value = ValueError("original SDK parse failure")
        assert await _ReadStream(Input(), c).receive() is value


@pytest.mark.parametrize("bad", [
    notify("notifications/events/error", {"error": {"code": True, "message": []}}),
    notify("notifications/events/terminated", {"error": {"code": 1}}),
    {"jsonrpc": "2.0", "id": 1, "method": "notifications/events/active", "params": {"heartbeatMs": 1, "truncated": False}},
])
async def test_bad_events_frames_fail_only_stream(monkeypatch, bad):
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        route = await c.events_stream("changed", {}, defer, context="bad")
        model = types.JSONRPCRequest if "id" in bad else types.JSONRPCNotification
        route.receive(model.model_validate(bad))
        with pytest.raises(ValueError): await route.wait()
        assert (await c.invoke_tool("echo", {}, context="good")).kind == "complete"


@pytest.mark.parametrize("change", ["body", "url", "header", "auth"])
async def test_task_exact_final_http_wire(monkeypatch, change):
    from mcp.shared.exceptions import MCPError
    async with connected(monkeypatch, "http") as (c, sent):
        task = (await c.invoke_tool("task", {}, context="task", task=True)).task
        guard = c._approval_http
        async def alter(request):
            payload = json.loads(request.content)
            if payload.get("method") != "tasks/cancel":
                return
            if change == "body":
                payload["params"]["taskId"] = "foreign"
                request._content = json.dumps(payload).encode()
                request.stream = httpx2.ByteStream(request._content)
            elif change == "url":
                request.url = httpx2.URL("https://elsewhere.invalid/mcp")
            elif change == "header":
                request.headers["mcp-name"] = "foreign"
            else:
                request.headers["authorization"] = "Bearer different-account"
        guard.http.event_hooks["request"].insert(0, alter)
        with pytest.raises(MCPError):
            await c.task_cancel(task.handle_id, context="task")
        assert not any(json.loads(r.content).get("method") == "tasks/cancel" for r in sent)
        guard.http.event_hooks["request"].remove(alter)
        if change == "auth":
            # An observed credential change invalidates discovery; refresh
            # explicitly under the restored account, never replay the cancel.
            await c.all_tools(refresh=True)
        assert (await c.invoke_tool("echo", {}, context="unrelated")).kind == "complete"


async def test_withdrawn_extension_is_not_ordinary_http(monkeypatch):
    from amplifier_module_tool_mcp.tasks import CancelTask, TaskParams
    async with connected(monkeypatch, "http") as (c, sent):
        guard = c._approval_http
        request = CancelTask(params=TaskParams(task_id="never"))
        payload = {"jsonrpc": "2.0", "id": 20000, "method": "tasks/cancel", "params": {"taskId": "never"}}
        message = SessionMessage(types.JSONRPCRequest.model_validate(payload))
        with guard.request(request, before_send=lambda: None):
            guard.queued(message)
        assert 20000 not in guard.pending
        response = await guard.transport.send(guard.http.build_request("POST", c.url, json=payload))
        assert response.json()["error"]["code"] == -32010
        assert not any(json.loads(r.content).get("id") == 20000 for r in sent)


async def test_interactive_http_auth_cannot_replay(monkeypatch):
    from mcp.shared.exceptions import MCPError
    class Repeat(httpx2.Auth):
        async def async_auth_flow(self, request):
            yield request
            yield request
    async with connected(monkeypatch, "http") as (c, sent):
        c._approval_http.http.auth = Repeat()
        with pytest.raises(MCPError):
            await c.invoke_tool("echo", {}, context="once")
        assert len([r for r in sent if json.loads(r.content).get("method") == "tools/call"]) == 1
        c._approval_http.http.auth = None
        assert (await c.invoke_tool("echo", {}, context="after")).kind == "complete"


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_dynamic_resource_guard_is_final_and_per_rpc(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        guards = []
        async def gate(server, uri):
            guards.append((server, uri))
            if uri.endswith("/deny"):
                raise ValueError("No resource permission")
        c.resource_guard = gate
        await c.skills_read_resource("skill://allowed")
        assert guards == [("fixture", "skill://allowed")]
        with pytest.raises(Exception):
            await c.skills_read_resource("skill://denied/deny")
        assert not any(r["method"] == "resources/read" and r["params"]["uri"].endswith("/deny") for r in await captured(c))
        assert (await c.invoke_tool("echo", {}, context="other")).kind == "complete"


async def test_observed_manifest_history_is_bounded_and_same_identity(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        first = (await c.skills_get("skill://test/a"))["skill"]
        assert c.observed_skill_versions("skill://test/a")[0]["entry"] == first
        original = Peer.handle
        def changed(peer, request):
            frames, hold = original(peer, request)
            if request.get("method") == "skills/get":
                frames[0]["result"]["skill"]["name"] = "changed"
            return frames, hold
        monkeypatch.setattr(Peer, "handle", changed)
        await c._catalog_changed()
        await c.skills_get("skill://test/a")
        assert [v["entry"]["name"] for v in c.observed_skill_versions("skill://test/a")] == ["a", "changed"]
        c._authorization_context = "foreign-account"
        assert not c.observed_skill_versions("skill://test/a")


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_subscription_account_read_is_not_captured_as_listen(monkeypatch, transport):
    async with connected(monkeypatch, transport) as (c, _):
        checks = []
        async def before(client, method, args, kwargs):
            if method == "subscriptions/listen":
                checks.append(await client.read_resource("account://identity"))
        c.before_request = before
        route = await c.subscribe(SubscriptionOptions(resource_subscriptions=("res://one",)), defer, context="verified")
        assert len(checks) == 1 and route.request_id is not None
        sent = await captured(c)
        account = [r for r in sent if r["method"] == "resources/read" and r["params"]["uri"] == "account://identity"]
        assert len(account) == 1 and account[0]["id"] != route.request_id
        await route.close()


async def test_events_heartbeat_loss_recoverable_error_and_null_cursor(monkeypatch):
    original = Peer.handle
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "events/poll":
            frames[0]["result"].pop("cursor")
        if request.get("method") == "events/stream":
            frames[0]["params"]["heartbeatMs"] = 20
            frames[0]["params"].pop("cursor")
            frames.insert(1, notify("notifications/events/error",
                {"error": {"code": -32023, "message": "recoverable"}}, request["id"]))
            frames[-1]["params"].pop("cursor")
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        assert (await c.events_poll("changed", {}, context="null"))["cursor"] is None
        seen, ready = [], asyncio.Event()
        async def observe(e):
            seen.append(e)
            if e.method.endswith("/heartbeat"): ready.set()
        route = await c.events_stream("changed", {}, observe, context="heartbeat")
        await asyncio.wait_for(ready.wait(), 3)
        assert any(e.method.endswith("/error") for e in seen)
        assert any(e.method.endswith("/event") for e in seen) and route.cursor is None
        with pytest.raises(SubscriptionLost, match="heartbeat"):
            await asyncio.wait_for(route.wait(), 3)
        assert (await c.invoke_tool("echo", {}, context="good")).kind == "complete"


async def test_task_partial_update_stale_ack_and_terminal_states(monkeypatch):
    original = Peer.handle
    mode = {"status": "input_required"}
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "tasks/get":
            from tests.fixtures.modern_features_peer import form
            result = frames[0]["result"]
            result.pop("result", None)
            result.pop("inputRequests", None)
            result["status"] = mode["status"]
            if mode["status"] == "input_required":
                result["inputRequests"] = {"one": form(), "two": form()}
            elif mode["status"] == "failed":
                result["error"] = {"code": -32602, "message": "rejected"}
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        task = (await c.invoke_tool("task", {}, context="partial", task=True,
                                   handlers=InteractionHandlers(form=defer))).task
        await c.task_get(task.handle_id, context="partial")
        ack = await c.task_update(task.handle_id, {"one": {"action": "decline"}}, context="partial")
        assert ack.status == "input_required"
        stale = await c.task_get(task.handle_id, context="partial")
        assert set(stale.detail["inputRequests"]) == {"one", "two"}
        with pytest.raises(ValueError):
            await c.task_update(task.handle_id, {"one": {"action": "cancel"}}, context="partial")
        await c.task_update(task.handle_id, {"two": {"action": "cancel"}}, context="partial")
        mode["status"] = "failed"
        assert (await c.task_get(task.handle_id, context="partial")).status == "failed"
        other = (await c.invoke_tool("task", {}, context="cancelled", task=True)).task
        mode["status"] = "cancelled"
        assert (await c.task_get(other.handle_id, context="cancelled")).status == "cancelled"
        expiry = replace(c._tasks[other.handle_id].handle, expires_at=1)
        c._tasks[other.handle_id].handle = expiry
        with pytest.raises(StaleContinuation, match="expired"):
            await c.task_get(other.handle_id, context="cancelled")


async def test_failed_stream_stops_queued_delivery_and_cursor_commit(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        entered, release = asyncio.Event(), asyncio.Event()
        observed = []
        async def slow(event):
            observed.append(event)
            entered.set()
            await release.wait()
        route = await c.events_stream("changed", {}, slow, context="failure")
        await asyncio.wait_for(entered.wait(), 2)
        route.fail(ValueError("terminal stream failure"))
        release.set()
        with pytest.raises(ValueError, match="terminal"):
            await route.wait()
        assert len(observed) == 1 and route.cursor is None and not route.seen
        assert route not in c._owned_routes


async def test_gap_active_continues_same_stream(monkeypatch):
    original = Peer.handle
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "events/stream":
            gap = copy.deepcopy(frames[0])
            gap["params"].update(truncated=True, cursor="gap-position", heartbeatMs=7000)
            event = copy.deepcopy(frames[1])
            event["params"].update(eventId="after-gap", cursor="new-position")
            frames = frames[:2] + [gap, event, frames[-1]]
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        observed, done = [], asyncio.Event()
        async def observe(e):
            observed.append(e)
            if e.method.endswith("/heartbeat"): done.set()
        route = await c.events_stream("changed", {}, observe, context="gap")
        await asyncio.wait_for(done.wait(), 3)
        assert len(observed) == 5 and observed[2].params["truncated"]
        assert route.heartbeat_ms == 7000 and not route.driver.done()


async def test_self_closed_callback_still_owned_until_it_returns(monkeypatch):
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        allow, closed = asyncio.Event(), asyncio.Event()
        route = None
        async def observe(e):
            await allow.wait()
            await route.close()
            closed.set()
            await asyncio.Event().wait()
        route = await c.events_stream("changed", {}, observe, context="self-close")
        allow.set()
        await asyncio.wait_for(closed.wait(), 2)
        assert route in c._owned_routes and not route.consumer.done()
        await c.close()
        assert route.consumer.done() and not c._owned_routes


async def test_reconnect_keeps_flat_guard_and_no_old_route_reference(monkeypatch):
    import weakref
    import gc
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        def guard(): pass
        route = await c.events_stream("changed", {}, defer, context="repeat", dispatch_guard=guard)
        refs = []
        for _ in range(5):
            refs.append(weakref.ref(route))
            route = await c.events_reconnect(route, "changed", {}, defer, context="repeat")
            assert route.guard is guard
        await asyncio.sleep(0)
        gc.collect()
        assert all(ref() is None for ref in refs)


async def test_task_notification_guard_rechecked_before_commit(monkeypatch):
    from amplifier_module_tool_mcp import schema
    async with connected(monkeypatch, "http") as (c, _):
        c._tools["task"]["outputSchema"] = {"type": "object"}
        task = (await c.invoke_tool("task", {}, context="task", task=True)).task
        record = c._tasks[task.handle_id]
        allowed = True
        def guard():
            if not allowed: raise ValueError("revoked")
        async def validate(*args):
            nonlocal allowed
            allowed = False
        monkeypatch.setattr(schema, "validate", validate)
        raw = {**task_fields(), "taskId": task.task_id, "status": "completed",
               "result": {"resultType": "complete", "content": [], "structuredContent": {}}}
        with pytest.raises(ValueError, match="revoked"):
            await c._apply_task(record, raw, dispatch_guard=guard)
        assert record.handle.status == "working" and record.handle.revision == 1


@pytest.mark.parametrize("result", [
    {"resultType": "input_required", "requestState": "unsupported"},
    {"resultType": "complete"},
])
async def test_stream_final_result_is_complete_and_correlated(monkeypatch, result):
    original = Peer.handle
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "events/stream":
            frames += [{"jsonrpc": "2.0", "id": request["id"], "result": result}]
            hold = False
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        try:
            route = await c.events_stream("changed", {}, defer, context="bad-final")
        except ValueError:
            return
        with pytest.raises(ValueError): await route.wait()


async def test_poll_batch_dedup_and_failure_releases_capacity(monkeypatch):
    original = Peer.handle
    def handle(peer, request):
        frames, hold = original(peer, request)
        if request.get("method") == "events/poll" and request["params"].get("cursor"):
            frames[0]["result"]["events"] *= 2
        return frames, hold
    monkeypatch.setattr(Peer, "handle", handle)
    async with connected(monkeypatch, "http") as (c, _):
        await c.events_list()
        batches = []
        async def callback(batch):
            batches.append(batch)
            if batch["events"]: raise ValueError("consumer declined")
        poller = await c.events_watch_poll("changed", {}, callback, context="poll", floor_ms=1)
        with pytest.raises(ValueError, match="declined"): await poller.wait()
        await asyncio.sleep(0)
        assert len(batches[-1]["events"]) == 1 and poller not in c._event_pollers
        assert not poller.seen and poller.cursor == "next"


@pytest.mark.parametrize("change", ["header", "cookie", "async-recheck"])
async def test_resource_authorization_await_cannot_change_identity(monkeypatch, change):
    async with connected(monkeypatch, "http") as (c, sent):
        async def permission(server, uri):
            if change == "header":
                c._approval_http.http.headers["authorization"] = "Bearer changed"
            elif change == "cookie":
                c._approval_http.http.cookies.set("account", "changed")
            else:
                async def invalid_recheck():
                    raise ValueError("revoked")
                return invalid_recheck
        c.resource_guard = permission
        with pytest.raises(Exception):
            await c.skills_read_resource("skill://not-sent")
        assert not any(json.loads(r.content).get("method") == "resources/read" for r in sent)


async def test_source_binding_includes_opened_stdio_environment(monkeypatch):
    async with connected(monkeypatch, "stdio") as (c, _):
        task = (await c.invoke_tool("task", {}, context="identity", task=True)).task
        saved = c.export_task(task.handle_id, context="identity")
        before = c.source_binding
        c._effective_environment = {**c._effective_environment, "SYNTHETIC_ACCOUNT": "different"}
        assert before != c.source_binding
        with pytest.raises(StaleContinuation): c.restore_task(saved, context="identity")


async def test_resolve_inputs_rechecks_after_schema_validation(monkeypatch):
    from amplifier_module_tool_mcp import interaction
    async with connected(monkeypatch, "http") as (c, _):
        async def accept(*args):
            return {"action": "accept", "content": {"value": "ok"}}
        result = await c.invoke_tool("form", {}, context="resolve", handlers=InteractionHandlers(form=accept))
        async def validate(*args):
            c.abandon(result.pending.continuation_id, context="resolve")
        monkeypatch.setattr(interaction, "validate", validate)
        with pytest.raises(StaleContinuation):
            await c.resolve_inputs(result.pending, context="resolve")
