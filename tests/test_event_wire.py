"""Real wire -> canonical module mount -> real Amplifier Core status hook.

Pinned Events contract:
https://github.com/modelcontextprotocol/ext-events/blob/
c77b84395eff0ae32f53b0516c2214fe276ed050/specification/beta/events/events.mdx

Neither client, transport, coordinator, nor hook registry is mocked. The peer is
an independent stdlib subprocess/loopback endpoint, not a spike or SDK server.
No model is mounted, no agent runs, and no tool/resource/prompt reads are made.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from amplifier_core import HookResult, ModuleCoordinator

from amplifier_module_tool_mcp import mount

pytest.importorskip(
    "mcp.client.client",
    reason="This wire peer requires the modern 2026-07-28 SDK negotiation API",
)

_FIXTURE = Path(__file__).parent / "fixtures" / "event_peer.py"
_SPEC = importlib.util.spec_from_file_location("public_event_wire_peer", _FIXTURE)
_PEER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_PEER)
EXTENSION = _PEER.EXTENSION
EVENT_NAME = _PEER.EVENT_NAME

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(20)]


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """Do not discover any real host/project MCP configuration or write its logs."""
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.delenv("AMPLIFIER_MCP_VERBOSE", raising=False)
    monkeypatch.chdir(project)


class Peer:
    def __init__(self, root, transport):
        self.transport = transport
        self.control = root / "peer-control.json"
        self.audit = root / "peer-wire.jsonl"
        self.settings = {"mode": "flow", "extension": True}
        self.configure()
        self.peer = _PEER.EventPeer(self.control, self.audit)
        if transport == "http":
            self.server = {
                "type": "http",
                "url": self.peer.start_http(),
                "headers": {"X-Public-Principal": "principal-1"},
            }
        else:
            self.server = {
                "type": "stdio",
                "command": sys.executable,
                "args": [
                    str(_FIXTURE),
                    "--control",
                    str(self.control),
                    "--audit",
                    str(self.audit),
                ],
            }

    def configure(self, **updates):
        self.settings.update(updates)
        # Atomic publication prevents the subprocess/thread seeing partial JSON.
        staging = self.control.with_suffix(".tmp")
        staging.write_text(json.dumps(self.settings))
        staging.replace(self.control)

    def rows(self):
        if not self.audit.exists():
            return []
        lines = self.audit.read_text().splitlines(keepends=True)
        # Only fully flushed records are evidence; concurrent last writes can
        # be observed between read and flush.
        return [json.loads(line) for line in lines if line.endswith("\n")]

    def calls(self, method):
        return [row for row in self.rows() if row["request"]["method"] == method]

    def config(self, *, subscriptions=True, checkpoint=False):
        config = {
            "servers": {"docs": copy.deepcopy(self.server)},
            "visibility": {"enabled": False},
        }
        if subscriptions:
            config["event_subscriptions"] = [
                {
                    "server": "docs",
                    "name": EVENT_NAME,
                    "arguments": {"workspace": "demo"},
                    "min_poll_ms": 100,
                }
            ]
            if checkpoint:
                config["event_subscriptions"][0]["checkpoint_scope"] = "principal-1"
        return config


@pytest.fixture(params=["stdio", "http"])
def peer(tmp_path, request):
    value = Peer(tmp_path, request.param)
    try:
        yield value
    finally:
        value.peer.close()


async def eventually(predicate, description, timeout=4):
    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.01)
    except TimeoutError:
        pytest.fail(description)
    assert predicate(), description


class StatusView:
    """Host-owned projection; event data never becomes instructions or a turn."""

    def __init__(self, timeline=None, *, acknowledgement=True, fail=False, deny=False):
        self.events = []
        self.status = {}
        self.timeline = timeline if timeline is not None else []
        self.entered = asyncio.Event()
        self.release = None
        self.forbidden = []
        self.acknowledgement = acknowledgement
        self.fail = fail
        self.deny = deny

    async def handle(self, event, data):
        assert event == "mcp:event"
        payload = copy.deepcopy(data)
        if data.get("kind") == "occurrence":
            self.entered.set()
            if self.release is not None:
                await self.release.wait()
            if self.fail:
                raise RuntimeError("synthetic-public-handler-failure")
            if self.deny:
                return HookResult(
                    action="deny", reason="Host did not accept this event"
                )
        self.events.append(payload)
        self.status[data["subscription_id"]] = payload
        self.timeline.append(("handled", payload))
        # Core can swallow handler errors. Only the host handler's explicit
        # receipt, produced AFTER successful projection, acknowledges delivery.
        if self.acknowledgement:
            return HookResult(action="modify", data={**data, "mcp_event_handled": True})
        return HookResult(action="continue")

    async def forbid_work(self, event, data):
        self.forbidden.append(event)
        return HookResult(action="deny", reason="Events must not start work")

    def attach(self, coordinator):
        coordinator.hooks.register("mcp:event", self.handle, name="public-status-view")
        for event in ("provider:request", "tool:pre", "execution:start"):
            coordinator.hooks.register(event, self.forbid_work, name=f"forbid-{event}")


class TrustedCheckpoints:
    """The exact same async host object is registered on fresh coordinators."""

    def __init__(self, timeline=None):
        self.values = {}
        self.operations = []
        self.timeline = timeline if timeline is not None else []

    async def load(self, key):
        self.operations.append(("load", key))
        return self.values.get(key)

    async def save(self, key, cursor: str):
        assert isinstance(cursor, str)
        self.values[key] = cursor
        self.operations.append(("save", key, cursor))
        self.timeline.append(("saved", cursor))

    async def clear(self, key):
        self.values.pop(key, None)
        self.operations.append(("clear", key))


@asynccontextmanager
async def mounted(peer, *, config=None, store=None, view=None):
    coordinator = ModuleCoordinator()
    view = view or StatusView()
    view.attach(coordinator)
    if store is not None:
        coordinator.register_capability("mcp.event_checkpoints", store)
        assert coordinator.get_capability("mcp.event_checkpoints") is store
    cleanup = await mount(
        coordinator,
        config if config is not None else peer.config(checkpoint=store is not None),
    )
    try:
        # A best-effort configured-server startup failure must not masquerade
        # as successful negative Events coverage.
        assert "mcp_docs_read_status" in coordinator.get("tools")
        yield coordinator, view
    finally:
        await cleanup()
        count = len(peer.rows())
        await asyncio.sleep(0.25)  # More than two configured poll-floor intervals.
        assert len(peer.rows()) == count, "Wire traffic continued after mount cleanup"
        assert not view.forbidden, "An event triggered model/tool execution"
        assert_no_reads(peer)


def assert_no_reads(peer):
    forbidden = {
        "tools/call",
        "resources/read",
        "prompts/get",
        "events/stream",
        "events/subscribe",
        "events/unsubscribe",
        "subscriptions/listen",
        "initialize",
        "notifications/initialized",
        "HTTP/GET",
        "HTTP/DELETE",
    }
    assert not forbidden.intersection(row["request"]["method"] for row in peer.rows())


def assert_modern_wire(peer):
    rows = [row for row in peer.rows() if "id" in row["request"]]
    assert rows and rows[0]["request"]["method"] == "server/discover"
    for row in rows:
        request = row["request"]
        meta = request.get("params", {}).get("_meta", {})
        assert meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
        capabilities = meta["io.modelcontextprotocol/clientCapabilities"]
        assert capabilities["extensions"][EXTENSION] == {}
        if peer.transport == "http":
            headers = row["headers"]
            assert headers["mcp-method"] == request["method"]
            assert headers["mcp-protocol-version"] == "2026-07-28"
            assert "mcp-session-id" not in headers
            if request["method"] == "events/poll":
                assert headers["mcp-name"] == EVENT_NAME
                assert (
                    headers["mcp-param-workspace"]
                    == request["params"]["arguments"]["workspace"]
                )
            elif request["method"] == "events/list":
                assert "mcp-name" not in headers
                assert not any(k.startswith("mcp-param-") for k in headers)


def assert_hook_identity(view):
    assert view.events
    ids = {event["subscription_id"] for event in view.events}
    assert len(ids) == 1
    assert next(iter(ids)) and next(iter(ids)) != "untrusted-subscription"
    for event in view.events:
        assert event["server"] == "docs"
        assert event["name"] == EVENT_NAME
        assert event["kind"] in {"occurrence", "gap", "terminated", "error"}
        assert event["delivery"] == "poll"
        assert event["untrusted"] is True
        if event["kind"] == "occurrence":
            assert "payload" in event and "data" not in event
        else:
            assert not {"data", "payload"} & event.keys()


async def test_wire_occurrence_gap_termination_and_status_only(peer):
    async with mounted(peer) as (_, view):
        await eventually(
            lambda: any(e["kind"] == "terminated" for e in view.events),
            "Forbidden poll must terminate the subscription",
        )
        assert_hook_identity(view)
        assert [e["kind"] for e in view.events] == ["occurrence", "gap", "terminated"]
        event = view.events[0]
        assert event["untrusted"] is True
        assert event["eventId"] == "evt-first"
        assert event["eventTimestamp"] == _PEER.EVENT_TIME
        # Compare with the exact JSON submitted to stdout / the HTTP response
        # body, not a fresh reconstruction from the fixture's factory.
        submitted = [
            occurrence
            for call in peer.calls("events/poll")
            for occurrence in json.loads(call["response"]).get("result", {}).get("events", [])
        ]
        assert len(submitted) == 1
        occurrence = submitted[0]
        assert set(occurrence) == {"eventId", "name", "timestamp", "data"}
        assert event["payload"] == occurrence["data"]
        assert event["eventId"] == occurrence["eventId"]
        assert event["eventTimestamp"] == occurrence["timestamp"]
        assert event["payload"]["data"] == {
            "steps": [{"status": "nested-public-value"}]
        }
        for key in ("server", "name", "subscription_id", "kind"):
            assert event["payload"][key] != event[key], "Payload spoofed hook provenance"
        assert set(event) == {
            "server", "name", "subscription_id", "kind", "delivery", "untrusted",
            "eventId", "eventTimestamp", "payload", "timestamp",
        }
        assert event["timestamp"] != event["eventTimestamp"], (
            "Upstream overwrote Core receipt time"
        )
        assert view.status[event["subscription_id"]]["kind"] == "terminated"
        list_calls = peer.calls("events/list")
        assert [c["request"].get("params", {}).get("cursor") for c in list_calls] == [
            None,
            "event-page-2",
        ]
        polls = peer.calls("events/poll")
        assert [c["request"]["params"].get("cursor") for c in polls] == [
            None,
            "c0",
            "c1",
            "c-gap",
        ]
        assert all(
            c["request"]["params"]["arguments"] == {"workspace": "demo"} for c in polls
        )
        assert all(c["request"]["params"]["name"] == EVENT_NAME for c in polls)
        # nextPollMs=1 is adversarial; only hasMore bypasses the configured floor.
        assert polls[1]["at"] - polls[0]["at"] >= 0.08
        assert polls[3]["at"] - polls[2]["at"] >= 0.08
        count = len(polls)
        await asyncio.sleep(0.25)
        assert len(peer.calls("events/poll")) == count, "Terminated loop retried"
        assert_modern_wire(peer)


async def test_finite_http_sse_poll_to_status_view(tmp_path):
    peer = Peer(tmp_path, "http")
    peer.configure(sse=True)
    try:
        async with mounted(peer) as (_, view):
            await eventually(lambda: len(view.events) == 3, "No complete SSE poll flow")
            assert [e["kind"] for e in view.events] == ["occurrence", "gap", "terminated"]
            assert view.events[0]["payload"]["status"] == "passed"
            assert_modern_wire(peer)
            assert not peer.calls("events/stream")
    finally:
        peer.peer.close()


@pytest.mark.parametrize("reason", ["default", "no-extension", "push-only", "webhook-only"])
async def test_events_are_opt_in_negotiated_and_poll_only(peer, reason):
    peer.configure(
        extension=reason != "no-extension",
        delivery=[reason.removesuffix("-only")] if reason.endswith("-only") else ["poll"],
    )
    async with mounted(peer, config=peer.config(subscriptions=reason != "default")):
        await asyncio.sleep(0.25)
        assert peer.calls("server/discover")
        discover = peer.calls("server/discover")[0]["request"]
        caps = discover["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
        if reason == "default":
            assert EXTENSION not in (caps.get("extensions") or {})
        else:
            assert caps["extensions"][EXTENSION] == {}
        if reason in ("default", "no-extension"):
            assert not [
                r for r in peer.rows() if r["request"]["method"].startswith("events/")
            ]
        else:
            assert len(peer.calls("events/list")) == 2
        assert not peer.calls("events/poll")
        assert_no_reads(peer)


async def test_real_restart_uses_host_checkpoint_and_recovers_missed_event(peer):
    peer.configure(mode="restart")
    timeline = []
    store = TrustedCheckpoints(timeline)
    first_view = StatusView(timeline)
    async with mounted(peer, store=store, view=first_view) as (first, _):
        await eventually(
            lambda: "c-quiet" in store.values.values(), "Quiet cursor not saved"
        )
        assert_hook_identity(first_view)
        assert [e["eventId"] for e in first_view.events] == ["evt-first"]
        handled = next(i for i, e in enumerate(timeline) if e[0] == "handled")
        saved = timeline.index(("saved", "c1"))
        assert handled < saved, "Cursor was committed before hook handling completed"
        assert ("saved", "c-quiet") in timeline, "Quiet watermark did not advance"
    boundary = len(peer.rows())
    peer.configure(phase="missed")
    async with mounted(peer, store=store) as (second, second_view):
        assert second is not first
        assert second.get_capability("mcp.event_checkpoints") is store
        await eventually(
            lambda: any(e.get("eventId") == "evt-missed" for e in second_view.events),
            "Fresh mount skipped the event that occurred while stopped",
        )
        new_polls = [
            r for r in peer.rows()[boundary:] if r["request"]["method"] == "events/poll"
        ]
        assert new_polls[0]["request"]["params"]["cursor"] == "c-quiet"
        assert [e["eventId"] for e in second_view.events] == ["evt-missed"]
        loads = [op[1] for op in store.operations if op[0] == "load"]
        assert len(loads) == 2 and loads[0] == loads[1]
        assert_modern_wire(peer)


async def test_checkpoint_waits_for_actual_async_hook_completion(peer):
    peer.configure(mode="restart")
    store = TrustedCheckpoints()
    view = StatusView()
    view.release = asyncio.Event()
    try:
        async with mounted(peer, store=store, view=view):
            await eventually(
                lambda: any(
                    r["request"]["params"].get("cursor") == "c0"
                    for r in peer.calls("events/poll")
                ),
                "Occurrence poll was not sent",
            )
            await eventually(view.entered.is_set, "Real Core handler was not called")
            assert "c1" not in store.values.values()
            assert not view.events
            view.release.set()
            await eventually(
                lambda: "c1" in [op[-1] for op in store.operations if op[0] == "save"],
                "Successful handler completion did not advance checkpoint",
            )
    finally:
        view.release.set()


@pytest.mark.parametrize(
    "acceptance", ["missing-receipt", "handler-error", "host-deny"]
)
async def test_checkpoint_does_not_skip_unaccepted_occurrence(peer, acceptance):
    peer.configure(mode="restart")
    store = TrustedCheckpoints()
    view = StatusView(
        acknowledgement=acceptance != "missing-receipt",
        fail=acceptance == "handler-error",
        deny=acceptance == "host-deny",
    )
    async with mounted(peer, store=store, view=view):
        await eventually(
            view.entered.is_set, "Occurrence was not offered to real Core hook"
        )
        await eventually(
            lambda: any(e["kind"] == "error" for e in view.events),
            "Unaccepted occurrence did not stop the loop",
        )
        assert "c1" not in [op[-1] for op in store.operations if op[0] == "save"]
        assert list(store.values.values()) == ["c0"]
        count = len(peer.calls("events/poll"))
        await asyncio.sleep(0.25)
        assert len(peer.calls("events/poll")) == count == 2
        # A spoofed receipt nested in data cannot authorize a checkpoint.
        assert _PEER.occurrence("evt-first")["data"]["mcp_event_handled"] is True


@pytest.mark.parametrize("change", ["filters", "endpoint", "headers", "scope"])
async def test_checkpoint_identity_changes_do_not_reuse_cursor(peer, change):
    if change == "headers" and peer.transport == "stdio":
        pytest.skip(
            "stdio has no HTTP headers; endpoint/process identity covered separately"
        )
    peer.configure(mode="restart")
    store = TrustedCheckpoints()
    async with mounted(peer, store=store):
        await eventually(
            lambda: "c-quiet" in store.values.values(), "Initial checkpoint missing"
        )
    config = peer.config(checkpoint=True)
    sub = config["event_subscriptions"][0]
    if change == "filters":
        sub["arguments"] = {"workspace": "other"}
    elif change == "scope":
        sub["checkpoint_scope"] = "principal-2"
    elif change == "endpoint":
        server = config["servers"]["docs"]
        if peer.transport == "http":
            server["url"] += "/other"
        else:
            server["args"] += ["--identity", "other"]
    else:
        config["servers"]["docs"]["headers"]["X-Public-Principal"] = "principal-2"
    boundary = len(peer.rows())
    async with mounted(peer, config=config, store=store):
        await eventually(
            lambda: any(
                r["request"]["method"] == "events/poll" for r in peer.rows()[boundary:]
            ),
            "New identity did not start polling",
        )
        polls = [
            r for r in peer.rows()[boundary:] if r["request"]["method"] == "events/poll"
        ]
        assert polls[0]["request"]["params"].get("cursor") is None
        loads = [op[1] for op in store.operations if op[0] == "load"]
        assert len(loads) == 2 and loads[0] != loads[1]


async def test_persistence_requires_explicit_host_principal_scope(peer):
    peer.configure(mode="restart")
    store = TrustedCheckpoints()
    config = peer.config()
    async with mounted(peer, config=config, store=store) as (_, view):
        await eventually(
            lambda: any(e["kind"] == "occurrence" for e in view.events),
            "In-memory subscription did not run",
        )
        assert view.events[0]["eventId"] == "evt-first"
        assert store.operations == [], (
            "Unscoped principal used durable checkpoint storage"
        )


async def test_authorization_rejection_stops_without_reads(peer):
    peer.configure(mode="rpc-reject")
    async with mounted(peer) as (_, view):
        await eventually(
            lambda: any(e["kind"] == "terminated" for e in view.events),
            "Authorization rejection was not exposed as termination",
        )
        assert_hook_identity(view)
        count = len(peer.calls("events/poll"))
        await asyncio.sleep(0.25)
        assert len(peer.calls("events/poll")) == count
        assert_no_reads(peer)


async def test_malformed_poll_reports_error_without_reads(peer):
    peer.configure(mode="invalid-batch")
    async with mounted(peer) as (_, view):
        await eventually(
            lambda: any(e["kind"] == "error" for e in view.events),
            "Malformed poll batch was not exposed as a safe error",
        )
        assert_hook_identity(view)
        assert [e["kind"] for e in view.events] == ["error"]
        assert "Not an event array" not in json.dumps(view.events)
        assert len(peer.calls("events/poll")) == 2


async def test_http_auth_cookie_drift_is_not_silently_adopted(peer):
    if peer.transport != "http":
        pytest.skip("Cookie drift is an HTTP transport boundary")
    peer.configure(mode="auth-drift")
    async with mounted(peer) as (_, view):
        await eventually(
            lambda: bool(peer.calls("events/poll")),
            "Initial authorized poll did not reach peer",
        )
        await asyncio.sleep(0.25)
        assert len(peer.calls("events/poll")) == 1
        assert not any(
            "public-drift" in r["headers"].get("cookie", "") for r in peer.rows()
        )
        assert not any(e["kind"] == "occurrence" for e in view.events)
        assert any(e["kind"] in ("error", "terminated") for e in view.events), (
            "Auth drift was refused on wire but silently stopped without a terminal mcp:event"
        )


async def test_http_401_is_terminal_without_unauthorized_retries(peer):
    if peer.transport != "http":
        pytest.skip("HTTP rejection is transport-specific")
    peer.configure(mode="http-reject")
    async with mounted(peer) as (_, view):
        await eventually(
            lambda: any(e["kind"] in ("error", "terminated") for e in view.events),
            "HTTP authorization rejection was not exposed",
        )
        count = len(peer.calls("events/poll"))
        await asyncio.sleep(0.25)
        assert count == len(peer.calls("events/poll")) == 1


async def test_core_hook_failure_acknowledgement_boundary(record_property):
    """Report Core's actual error behavior; do not claim transactional delivery."""
    coordinator = ModuleCoordinator()
    entered = []

    async def failing_handler(event, data):
        entered.append(event)
        raise RuntimeError("synthetic-public-handler-failure")

    coordinator.hooks.register("mcp:event", failing_handler, name="failing-public-view")
    try:
        result = await coordinator.hooks.emit("mcp:event", {"kind": "occurrence"})
    except RuntimeError:
        record_property("core_hook_errors_swallowed", False)
    else:
        record_property("core_hook_errors_swallowed", True)
        record_property(
            "checkpoint_acknowledgement_limit",
            "Core returns normally on handler failure; emitter completion is not durable host acceptance.",
        )
        assert result is not None
    assert entered == ["mcp:event"]
