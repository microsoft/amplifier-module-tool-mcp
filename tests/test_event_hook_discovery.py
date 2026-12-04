"""Public contribution discovery, not remote Events directory discovery.

These tests use the installed Core coordinator and its maintained collection
API. The optional integration imports the actual hooks-logging consumer; put
its source checkout on PYTHONPATH if it is not installed. Only that integration
starts the existing inert stdio peer. Wire qualification lives in
test_event_wire.py, not in fabricated calls to hooks.emit().
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import socket
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from amplifier_core import HookResult, ModuleCoordinator

from amplifier_module_tool_mcp import mount

CHANNEL = "observability.events"
DECLARATION = ["mcp:event"]
pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(20)]


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """Neither real host configuration nor project configuration is consulted."""
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AMPLIFIER_MCP_CONFIG", raising=False)
    monkeypatch.delenv("AMPLIFIER_MCP_VERBOSE", raising=False)
    monkeypatch.chdir(project)
    return home, project


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append("network")
        pytest.fail("Local hook discovery must not contact a network endpoint")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    yield
    assert attempts == []


@pytest.fixture
def no_processes(monkeypatch):
    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append("spawn")
        pytest.fail("Declaring local hook names must not spawn a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    for name in ("posix_spawn", "posix_spawnp"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, forbidden)
    yield
    assert attempts == []


async def assert_contributions(coordinator, expected):
    """Keep contribution boundaries/multiplicity without assuming callback order."""
    actual = await coordinator.collect_contributions(CHANNEL)
    assert Counter(json.dumps(item, sort_keys=True) for item in actual) == Counter(
        json.dumps(item, sort_keys=True) for item in expected
    )


@pytest.mark.parametrize(
    "config",
    [None, {}, {"servers": {}, "event_subscriptions": [], "event_wait_servers": []}],
    ids=["default", "empty", "explicitly-unselected"],
)
async def test_declaration_needs_no_server_subscription_or_wait(
    config, no_processes, isolated_host, monkeypatch
):
    coordinator = ModuleCoordinator()
    effects = []

    def forbidden(*args, **kwargs):
        effects.append("hook")
        pytest.fail("An empty mount must neither register nor emit a hook")

    # These are public methods on the real registry, not coordinator internals.
    monkeypatch.setattr(type(coordinator.hooks), "register", forbidden)
    monkeypatch.setattr(type(coordinator.hooks), "emit", forbidden)
    tasks_before = asyncio.all_tasks()
    await assert_contributions(coordinator, [])
    cleanup = await mount(coordinator, config)
    try:
        await assert_contributions(coordinator, [DECLARATION])
        assert not coordinator.get("tools")
        await asyncio.sleep(0)  # Let any accidentally scheduled work run.
        assert asyncio.all_tasks() == tasks_before
    finally:
        await cleanup()
    await assert_contributions(coordinator, [])
    assert effects == []
    home, project = isolated_host
    assert list(home.rglob("*")) == [], "Empty mount created host logs/state"
    assert list(project.rglob("*")) == [], "Empty mount created project logs/state"


async def test_unrelated_and_overlapping_contributors_survive_cleanup(no_processes):
    coordinator = ModuleCoordinator()
    other_events = ["other:started", "mcp:event"]
    coordinator.register_contributor(CHANNEL, "other-list", lambda: other_events)
    coordinator.register_contributor(CHANNEL, "other-string", lambda: "mcp:event")
    coordinator.register_contributor(CHANNEL, "other-identical", lambda: ["mcp:event"])
    baseline = copy.deepcopy([other_events, "mcp:event", ["mcp:event"]])
    await assert_contributions(coordinator, baseline)
    cleanup = await mount(coordinator)
    try:
        await assert_contributions(coordinator, [*baseline, DECLARATION])
    finally:
        await cleanup()
    await cleanup()
    await assert_contributions(coordinator, baseline)
    assert other_events == baseline[0]
    # Cleanup must not remove another contributor merely because names overlap.
    other_events.append("other:later")
    baseline[0].append("other:later")
    await assert_contributions(coordinator, baseline)


async def test_declarations_are_coordinator_local(no_processes):
    first, second, untouched = (ModuleCoordinator() for _ in range(3))
    first_cleanup = await mount(first)
    second_cleanup = None
    try:
        await assert_contributions(first, [DECLARATION])
        await assert_contributions(second, [])
        second_cleanup = await mount(second)
        await first_cleanup()
        await assert_contributions(first, [])
        await assert_contributions(second, [DECLARATION])
        await assert_contributions(untouched, [])
    finally:
        await first_cleanup()
        if second_cleanup is not None:
            await second_cleanup()
    await assert_contributions(second, [])
    await assert_contributions(untouched, [])


@pytest.mark.parametrize("first_to_clean", [0, 1])
async def test_simultaneous_mounts_last_owner_and_stale_cleanup(
    no_processes, first_to_clean
):
    coordinator = ModuleCoordinator()
    cleanups = await asyncio.gather(mount(coordinator), mount(coordinator))
    try:
        await assert_contributions(coordinator, [DECLARATION])
        await cleanups[first_to_clean]()
        await cleanups[first_to_clean]()
        await assert_contributions(coordinator, [DECLARATION])
        await cleanups[1 - first_to_clean]()
        # None is filtered by Core; an inactive callback returning [] would
        # incorrectly leave an empty contribution here.
        await assert_contributions(coordinator, [])
        for _ in range(3):
            current_cleanup = await mount(coordinator)
            try:
                for old_cleanup in cleanups:
                    await old_cleanup()
                await assert_contributions(coordinator, [DECLARATION])
            finally:
                await current_cleanup()
            cleanups.append(current_cleanup)
            await assert_contributions(coordinator, [])
    finally:
        for cleanup in cleanups:
            await cleanup()


@pytest.mark.parametrize("live_owner", [False, True], ids=["alone", "with-live-mount"])
@pytest.mark.parametrize("failure", ["config", "startup"])
async def test_failed_mount_releases_only_its_claim_and_can_remount(
    no_processes, live_owner, failure
):
    coordinator = ModuleCoordinator()
    coordinator.register_contributor(CHANNEL, "other", lambda: ["other:event"])
    baseline = [["other:event"]]
    keeper = await mount(coordinator) if live_owner else None
    expected = [*baseline, *([DECLARATION] if live_owner else [])]
    try:
        if failure == "config":
            config = {"event_subscriptions": None}
            message = "event_subscriptions"
        else:
            # Public host input fails inside manager.start, after declaration.
            coordinator.register_capability("mcp.ephemeral_servers", ["invalid-map"])
            config = None
            message = "named configuration map"
        with pytest.raises(ValueError, match=message):
            await mount(coordinator, config)
        await assert_contributions(coordinator, expected)
        cleanup = await mount(coordinator)
        try:
            await assert_contributions(coordinator, [*baseline, DECLARATION])
        finally:
            await cleanup()
        await cleanup()
        await assert_contributions(coordinator, expected)
    finally:
        if keeper is not None:
            await keeper()
    await assert_contributions(coordinator, baseline)


class DiscoveredConsumer:
    """An independent consumer: collect local names, then register by name."""

    async def mount(self, coordinator):
        names = []
        for contribution in await coordinator.collect_contributions(CHANNEL):
            names.extend(
                [contribution] if isinstance(contribution, str) else contribution
            )
        self.names = list(dict.fromkeys(names))
        for name in self.names:
            coordinator.hooks.register(name, self.handle, name="discovered-consumer")

    async def handle(self, event, data):
        return HookResult(action="continue")


async def test_separate_consumer_collects_then_registers_local_hook(
    no_processes, monkeypatch
):
    coordinator = ModuleCoordinator()
    cleanup = await mount(coordinator)
    registrations = []
    register = type(coordinator.hooks).register

    def record_registration(registry, event, handler, **kwargs):
        registrations.append((event, kwargs["name"]))
        return register(registry, event, handler, **kwargs)

    monkeypatch.setattr(type(coordinator.hooks), "register", record_registration)
    try:
        consumer = DiscoveredConsumer()
        await consumer.mount(coordinator)
        assert consumer.names == ["mcp:event"]
        assert registrations == [("mcp:event", "discovered-consumer")]
    finally:
        await cleanup()


@pytest.mark.parametrize("auto_discover", [True, False], ids=["discover", "disabled"])
async def test_actual_hooks_logging_consumes_declaration_and_nested_event(
    tmp_path, auto_discover, record_property
):
    logging_module = pytest.importorskip(
        "amplifier_module_hooks_logging",
        reason="Install maintained hooks-logging or put its checkout on PYTHONPATH",
    )
    # A full SDK 1.x run may already have collected and skipped test_event_wire.
    pytest.importorskip("mcp.client.client", reason="Modern Events negotiation is required")
    # Reuse the real peer, not a copied emitter or copied logging consumer.
    from tests.test_event_wire import Peer, eventually

    record_property("hooks_logging_source", str(Path(logging_module.__file__).resolve()))
    coordinator = ModuleCoordinator()
    coordinator.hooks.set_default_fields(session_id="discovery-consumer")
    log_path = tmp_path / "consumer.jsonl"
    await logging_module.mount(
        coordinator,
        {"session_log_template": str(log_path), "auto_discover": auto_discover},
    )
    empty_cleanup = await mount(coordinator)
    peer = None
    active_cleanup = None
    received = []

    async def receive(event, data):
        received.append(copy.deepcopy(data))
        return HookResult(action="continue")

    try:
        await assert_contributions(coordinator, [DECLARATION])
        # The maintained consumer discovers before any remote server exists.
        await logging_module.on_session_ready(coordinator)
        assert not log_path.exists()
        coordinator.hooks.register(
            "mcp:event", receive, priority=200, name="logging-delivery-witness"
        )
        peer = Peer(tmp_path, "stdio")
        active_cleanup = await mount(coordinator, peer.config())
        assert "mcp_docs_read_status" in coordinator.get("tools"), "Peer did not mount"
        await eventually(
            lambda: any(item["kind"] == "terminated" for item in received),
            "Real module did not deliver the complete peer flow",
        )
        await active_cleanup()
        active_cleanup = None
        await assert_contributions(coordinator, [DECLARATION])
        if not auto_discover:
            assert not log_path.exists(), "Disabled discovery still logged module events"
            return
        records = [json.loads(line) for line in log_path.read_text().splitlines()]
        assert len(records) == len(received) == 3
        assert all(record["event"] == "mcp:event" for record in records)
        assert [record["data"]["kind"] for record in records] == [
            "occurrence", "gap", "terminated"
        ]
        occurrence = records[0]["data"]
        assert occurrence["eventId"] == received[0]["eventId"] == "evt-first"
        assert "data" not in occurrence
        assert occurrence["payload"] == received[0]["payload"]
        assert occurrence["payload"]["data"] == {
            "steps": [{"status": "nested-public-value"}]
        }
        assert occurrence["server"] == "docs"
        assert occurrence["payload"]["server"] == "untrusted-server"
        assert records[0]["session_id"] == "discovery-consumer"
        assert records[0]["ts"] != occurrence["eventTimestamp"]
    finally:
        if active_cleanup is not None:
            await active_cleanup()
        await empty_cleanup()
        if peer is not None:
            peer.peer.close()
        await assert_contributions(coordinator, [])
