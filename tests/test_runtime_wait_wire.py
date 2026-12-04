"""Mounted Core wait tool -> real public stdio and loopback HTTP Events peer.

No product functions, clients, coordinator, or transports are mocked. The only
authority is a synthetic host approval object; peer data is never authority.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from contextlib import suppress
from contextvars import ContextVar

import pytest
from amplifier_core import ModuleCoordinator, ToolResult

from amplifier_module_tool_mcp import mount

# Match test_event_wire's modern SDK module check, not a negotiation symbol
# that moved between SDKs. Skip before loading helpers: SDK 1.x collection may
# have already cached a partially initialized test_event_wire after its skip.
pytest.importorskip("mcp.client.client", reason="Modern Events negotiation is required")

# Module-qualified fixture reuse avoids importing `peer` into a namespace
# whose test functions also use a fixture argument named `peer` (Ruff F811).
# Loading after the SDK gate also avoids a late import statement (E402).
_wire = importlib.import_module("tests.test_event_wire")
EVENT_NAME = _wire.EVENT_NAME
EXTENSION = _wire.EXTENSION
StatusView = _wire.StatusView
assert_modern_wire = _wire.assert_modern_wire
assert_no_reads = _wire.assert_no_reads
eventually = _wire.eventually
isolated_host = _wire.isolated_host
mounted = _wire.mounted
peer = _wire.peer

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(20)]


def wait_config(peer):
    config = peer.config(subscriptions=False)
    config["event_wait_servers"] = ["docs"]
    assert "event_subscriptions" not in config
    return config


def selection(**updates):
    return {
        "server": "docs",
        "name": EVENT_NAME,
        "arguments": {"workspace": "demo"},
        "match": {"job": "target", "status": "done"},
        "timeout_seconds": 8,
        **updates,
    }


def event_calls(peer):
    return [r for r in peer.rows() if r["request"]["method"].startswith("events/")]


def wait_tool(coordinator):
    tool = coordinator.get("tools", "mcp_event_wait")
    assert tool is not None, "Opted-in host mount did not provide mcp_event_wait"
    assert tool.name == "mcp_event_wait"
    return tool


def assert_sanitized(result):
    assert isinstance(result, ToolResult)

    def inspect(value):
        if isinstance(value, dict):
            assert not {"data", "cursor", "events", "raw_data", "payload"} & value.keys()
            for child in value.values():
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(result.output)
    text = json.dumps(result.model_dump())
    assert "Do not execute this inert fixture text" not in text
    assert "untrusted-server" not in text
    assert "Not an event array" not in text
    assert "Synthetic access revoked" not in text


def assert_status(result, status):
    assert_sanitized(result)
    assert result.success is True
    assert result.output["status"] == status
    if status != "observed":
        assert "eventId" not in result.output
        assert "eventTimestamp" not in result.output


def assert_observation_only(peer):
    assert_no_reads(peer)
    assert not {
        "tasks/cancel",
        "tasks/get",
        "tasks/result",
        "tasks/list",
    }.intersection(row["request"]["method"] for row in peer.rows())


class TrustedApproval:
    """Exact coordinator-owned object, not a capability or serialized grant."""

    def __init__(self, peer, decision="allow", *, blocked=False):
        self.peer = peer
        self.decision = decision
        self.calls = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not blocked:
            self.release.set()

    async def request_approval(self, prompt, options, timeout, default):
        self.calls.append(
            {
                "prompt": prompt,
                "options": options,
                "timeout": timeout,
                "default": default,
                "at": time.monotonic(),
                "events_before_prompt": len(event_calls(self.peer)),
            }
        )
        self.entered.set()
        await self.release.wait()
        return self.decision


async def join_cancelled_or_refused(task):
    """Cancellation is allowed to propagate; a normal result must refuse."""
    try:
        result = await asyncio.wait_for(task, timeout=4)
    except asyncio.CancelledError:
        return
    assert_sanitized(result)
    assert result.success is False


async def assert_quiet(peer, duration=1.1):
    # Exceed the ordinary 1-second poll floor, not just one scheduler turn.
    count = len(peer.rows())
    await asyncio.sleep(duration)
    assert len(peer.rows()) == count, "Retired wait continued network activity"
    assert_observation_only(peer)


async def test_runtime_wait_is_absent_by_default_and_mount_never_lists_or_polls(peer):
    async with mounted(peer, config=peer.config(subscriptions=False)) as (coordinator, _):
        assert coordinator.get("tools", "mcp_event_wait") is None
        await asyncio.sleep(0.05)
        assert not event_calls(peer)


async def test_opted_in_mount_only_negotiates_without_events_rpcs(peer):
    async with mounted(peer, config=wait_config(peer)) as (coordinator, view):
        wait_tool(coordinator)
        coordinator.approval_system = TrustedApproval(peer)
        await asyncio.sleep(0.05)
        assert not event_calls(peer)
        assert not view.events
        discover = peer.calls("server/discover")[0]["request"]
        meta = discover["params"]["_meta"]
        assert meta["io.modelcontextprotocol/clientCapabilities"]["extensions"][EXTENSION] == {}
        assert_observation_only(peer)


async def test_exact_consent_precedes_events_then_ignores_wrong_progress_and_repeated_ids(peer):
    peer.configure(mode="wait-match")
    approval = TrustedApproval(peer, blocked=True)
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = approval
        task = asyncio.create_task(wait_tool(coordinator).execute(selection()))
        try:
            await eventually(approval.entered.is_set, "Exact host approval was not requested")
            assert not event_calls(peer), "Events RPC escaped before exact consent"
            assert not task.done()
            assert len(approval.calls) == 1
            call = approval.calls[0]
            prompt = json.dumps(call["prompt"], sort_keys=True)
            for token in (
                "docs", EVENT_NAME, "workspace", "demo", "job", "target", "status", "done", "8",
            ):
                assert token in prompt, f"Approval omitted exact selection field {token}"
            assert "deadline" in prompt.lower() or "timeout" in prompt.lower()
            assert call["events_before_prompt"] == 0
            approval.release.set()
            result = await asyncio.wait_for(task, timeout=10)
            assert_status(result, "observed")
            assert result.output["eventId"] == "evt-target-done"
            assert result.output["eventTimestamp"] == "2026-11-01T12:00:00Z"
            polls = peer.calls("events/poll")
            assert [p["request"]["params"].get("cursor") for p in polls] == [
                None, "c0", "wait-progress", "wait-repeated", "wait-match",
            ]
            assert all(p["at"] >= call["at"] for p in event_calls(peer))
            assert all(p["request"]["params"]["arguments"] == {"workspace": "demo"} for p in polls)
            assert all(p["request"]["params"]["name"] == EVENT_NAME for p in polls)
            assert len(peer.calls("events/list")) == 2
            assert_modern_wire(peer)
            await assert_quiet(peer)
        finally:
            approval.release.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def test_match_is_optional_and_first_fresh_occurrence_can_be_observed(peer):
    peer.configure(mode="wait-match")
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        request = selection()
        del request["match"]
        result = await wait_tool(coordinator).execute(request)
        assert_status(result, "observed")
        assert result.output["eventId"] == "evt-wrong-job"
        assert len(peer.calls("events/poll")) == 2
        assert_modern_wire(peer)
        assert_observation_only(peer)


@pytest.mark.parametrize("authority", ["deny", "absent"])
async def test_denial_or_absent_host_authority_sends_no_events_request(peer, authority):
    approval = TrustedApproval(peer, decision="deny")
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = approval if authority == "deny" else None
        result = await wait_tool(coordinator).execute(selection())
        assert_sanitized(result)
        assert result.success is False
        assert len(approval.calls) == (1 if authority == "deny" else 0)
        assert not event_calls(peer)
        await assert_quiet(peer)


@pytest.mark.parametrize("invalid", ["name", "arguments", "push-only", "webhook-only"])
async def test_nonadvertised_name_bad_arguments_or_delivery_rejected_before_poll(peer, invalid):
    peer.configure(delivery=[invalid.removesuffix("-only")] if invalid.endswith("-only") else ["poll"])
    request = selection()
    if invalid == "name":
        request["name"] = "ci.not.advertised"
    elif invalid == "arguments":
        request["arguments"] = {"workspace": 17}
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        result = await wait_tool(coordinator).execute(request)
        assert_sanitized(result)
        assert result.success is False
        assert len(peer.calls("events/list")) == 2
        assert not peer.calls("events/poll")
        assert_observation_only(peer)


async def test_unselected_server_is_rejected_without_events_rpc(peer):
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        result = await wait_tool(coordinator).execute(selection(server="not-host-selected"))
        assert_sanitized(result)
        assert result.success is False
        assert not event_calls(peer)


@pytest.mark.parametrize("mode", ["rpc-reject", "invalid-batch"])
async def test_remote_refusal_or_malformed_result_is_failure_not_remote_job_success(peer, mode):
    peer.configure(mode=mode)
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        result = await wait_tool(coordinator).execute(selection())
        assert_sanitized(result)
        assert result.success is False
        assert len(peer.calls("events/poll")) == 2
        await assert_quiet(peer)


@pytest.mark.parametrize(
    "invalid",
    [
        {"match": ["not", "an", "object"]},
        {"arguments": ["not", "an", "object"]},
        {"timeout_seconds": 0},
        {"cursor": "before-past"},
    ],
    ids=["malformed-match", "malformed-arguments", "invalid-deadline", "replay-cursor"],
)
async def test_malformed_selection_and_replay_cursor_refuse_without_events_rpc(peer, invalid):
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        result = await wait_tool(coordinator).execute(selection(**invalid))
        assert_sanitized(result)
        assert result.success is False
        assert not event_calls(peer)


@pytest.mark.parametrize("mode", ["http-reject", "auth-drift"])
async def test_http_auth_denial_or_principal_cookie_drift_never_retries(peer, mode):
    if peer.transport != "http":
        pytest.skip("HTTP rejection and cookie identity are HTTP-only boundaries")
    peer.configure(mode=mode)
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        result = await wait_tool(coordinator).execute(selection())
        assert_sanitized(result)
        assert result.success is False
        assert len(peer.calls("events/poll")) == 1
        assert len(peer.calls("events/list")) == 2
        assert not any("public-drift" in r["headers"].get("cookie", "") for r in peer.rows())
        await assert_quiet(peer)


async def test_no_negotiated_events_omits_wait_tool_but_keeps_ordinary_tool(peer):
    peer.configure(extension=False)
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        assert coordinator.get("tools", "mcp_event_wait") is None
        ordinary = coordinator.get("tools", "mcp_docs_read_status")
        assert ordinary is not None
        assert ordinary.name == "mcp_docs_read_status"
        assert ordinary.input_schema == {"type": "object"}
        assert callable(ordinary.execute)
        assert ordinary.client.get_tools()[0]["name"] == "read_status"
        # Exercise the live ordinary connection too, not just its mount cache.
        listed = await ordinary.client.session.list_tools()
        assert [tool.name for tool in listed.tools] == ["read_status"]
        assert len(peer.calls("tools/list")) == 2
        await asyncio.sleep(0.05)
        assert not event_calls(peer)
        assert_observation_only(peer)


async def test_gap_even_with_matching_data_is_not_successful_job_observation(peer):
    peer.configure(mode="wait-gap")
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        result = await wait_tool(coordinator).execute(selection())
        assert_status(result, "gap")
        assert len(peer.calls("events/poll")) == 2
        await assert_quiet(peer)


async def test_past_completed_job_is_not_replayed_by_initial_null_poll_and_times_out(peer):
    peer.configure(mode="wait-past")
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = TrustedApproval(peer)
        started = time.monotonic()
        task = asyncio.create_task(wait_tool(coordinator).execute(selection(timeout_seconds=2)))
        try:
            await eventually(lambda: bool(peer.calls("events/poll")), "Wait did not bootstrap")
            assert peer.calls("events/poll")[0]["request"]["params"].get("cursor") is None
            assert not task.done(), "Null bootstrap instantly claimed a historical job"
            result = await asyncio.wait_for(task, timeout=4)
            assert_status(result, "timeout")
            assert time.monotonic() - started >= 1.8, "Deadline was not actually awaited"
            polls = peer.calls("events/poll")
            assert len(polls) >= 2
            assert all(p["request"]["params"].get("cursor") == "head-after-past" for p in polls[1:])
            assert_modern_wire(peer)
            await assert_quiet(peer)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.parametrize("change", ["revoke", "replace-approval", "replace-principal"])
async def test_host_revocation_or_replaced_identity_stops_existing_wait_without_more_polls(peer, change):
    peer.configure(mode="wait-quiet")
    approval = TrustedApproval(peer)
    replacement = TrustedApproval(peer)
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = approval
        task = asyncio.create_task(wait_tool(coordinator).execute(selection()))
        try:
            await eventually(lambda: bool(peer.calls("events/poll")), "Wait did not bootstrap")
            assert not task.done()
            if change == "revoke":
                coordinator.approval_system = None
            elif change == "replace-approval":
                coordinator.approval_system = replacement
            else:
                # The actual public mounted client's configured principal is
                # replaced, never a fake session/check implementation.
                client = coordinator.get("tools", "mcp_docs_read_status").client
                if peer.transport == "http":
                    client.headers["X-Public-Principal"] = "principal-2"
                else:
                    client.env["PUBLIC_TEST_PRINCIPAL"] = "principal-2"
            count = len(event_calls(peer))
            await join_cancelled_or_refused(task)
            assert len(event_calls(peer)) == count
            assert len(peer.calls("events/poll")) == 1
            assert len(approval.calls) == 1
            assert not replacement.calls, "Old consent migrated to a replacement authority"
            await assert_quiet(peer)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.parametrize("boundary", ["approval", "poll"])
async def test_replaced_live_owner_cannot_authorize_more_polls(peer, boundary):
    # Live's task-local fence is *not* the peer principal or approval channel.
    # The HTTP worker predates this tool call and has no task-local owner.
    task_owner = ContextVar("fixture_wait_owner", default=None)

    class Fence:
        active = object()

        @property
        def current_valid(self):
            return task_owner.get() is self.active

    peer.configure(mode="wait-quiet")
    approval = TrustedApproval(peer, blocked=boundary == "approval")
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = approval
        fence = Fence()
        coordinator.register_capability("live.activation", fence)
        caller = task_owner.set(fence.active)
        task = asyncio.create_task(wait_tool(coordinator).execute(selection()))
        task_owner.reset(caller)
        try:
            if boundary == "approval":
                await eventually(approval.entered.is_set, "Owner did not reach approval")
            else:
                await eventually(lambda: bool(peer.calls("events/poll")), "Originating owner was not used")
            count = len(event_calls(peer))
            fence.active = object()  # Same capability, new execution.
            approval.release.set()
            await join_cancelled_or_refused(task)
            assert len(event_calls(peer)) == count
            assert len(peer.calls("events/poll")) == (0 if boundary == "approval" else 1)
            await assert_quiet(peer)
        finally:
            approval.release.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.parametrize("boundary", ["approval", "poll"])
async def test_asyncio_cancellation_never_becomes_remote_task_cancellation(peer, boundary):
    peer.configure(mode="wait-quiet")
    approval = TrustedApproval(peer, blocked=boundary == "approval")
    async with mounted(peer, config=wait_config(peer)) as (coordinator, _):
        coordinator.approval_system = approval
        task = asyncio.create_task(wait_tool(coordinator).execute(selection()))
        try:
            if boundary == "approval":
                await eventually(approval.entered.is_set, "Approval was not entered")
            else:
                await eventually(lambda: bool(peer.calls("events/poll")), "Wait did not bootstrap")
            task.cancel()
            await join_cancelled_or_refused(task)
            approval.release.set()
            assert len(peer.calls("events/poll")) == (0 if boundary == "approval" else 1)
            await assert_quiet(peer)
        finally:
            approval.release.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def test_cleanup_joins_wait_and_retained_tool_cannot_reopen_or_poll(peer):
    peer.configure(mode="wait-quiet")
    approval = TrustedApproval(peer)
    coordinator = ModuleCoordinator(approval_system=approval)
    view = StatusView()
    view.attach(coordinator)
    cleanup = await mount(coordinator, wait_config(peer))
    task = None
    cleaned = False
    try:
        assert coordinator.get("tools", "mcp_docs_read_status") is not None
        tool = wait_tool(coordinator)
        task = asyncio.create_task(tool.execute(selection()))
        await eventually(lambda: bool(peer.calls("events/poll")), "Wait did not bootstrap")
        await cleanup()
        cleaned = True
        await join_cancelled_or_refused(task)
        boundary = len(peer.rows())
        result = await tool.execute(selection())
        assert_sanitized(result)
        assert result.success is False
        assert len(peer.rows()) == boundary, "Retained tool reopened its retired client"
        assert len(peer.calls("events/poll")) == 1
        assert not view.forbidden
        await assert_quiet(peer)
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if not cleaned:
            await cleanup()