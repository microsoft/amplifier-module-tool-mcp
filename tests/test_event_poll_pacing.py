"""Deterministic owner-loop pacing; wire validation remains in the wire suites."""
import asyncio
import copy

import pytest

import amplifier_module_tool_mcp.events as events


def occurrence(index):
    return {"eventId": str(index), "name": "changed",
            "timestamp": "2026-12-11T00:00:00Z", "data": {}}


def batch(values=(), cursor="a", more=True, next_ms=0, gap=False):
    return {"resultType": "complete", "events": [occurrence(i) for i in values],
            "cursor": cursor, "hasMore": more, "nextPollMs": next_ms, "truncated": gap}


class Clock:
    """Replace this module's asyncio reference, never global SDK scheduling."""
    def __init__(self, limit):
        self.limit = limit
        self.delays = []
        self.parked = asyncio.Event()

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        self.delays.append(delay)
        if len(self.delays) == self.limit:
            self.parked.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)


class Owner:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.session = object()
        self.is_connected = True
        self._retired = False
        self._event_pollers = set()

    def _interaction_binding(self):
        return "source"

    async def events_poll(self, name, arguments, *, cursor, context, dispatch_guard):
        dispatch_guard()
        self.requests.append(cursor)
        return copy.deepcopy(next(self.responses))


async def run_pages(monkeypatch, responses, *, floor=1000):
    owner = Owner(responses)
    captured = []
    clock = Clock(len(responses))
    monkeypatch.setattr(events, "asyncio", clock)

    async def callback(value):
        captured.append(value)

    poller = events.EventPoller(owner, "changed", {}, {}, callback, None, floor)
    owner._event_pollers.add(poller)
    poller.task = asyncio.create_task(poller.run())
    try:
        await asyncio.wait_for(clock.parked.wait(), 2)
        assert not poller.task.done()
    finally:
        await poller.close()
    assert poller.task.cancelled()
    assert not owner._event_pollers
    assert len(owner.requests) == len(responses)
    return owner, poller, captured, clock.delays


@pytest.mark.asyncio
async def test_empty_duplicate_null_and_empty_string_watermarks(monkeypatch):
    owner, poller, captured, delays = await run_pages(monkeypatch, [
        batch(cursor=""), batch([1, 1], cursor=""),
        batch([1], cursor="opaque:\u03b2 /==", gap=True),
        batch(cursor=None), batch(cursor=None),
    ])
    assert owner.requests == [None, "", "", "opaque:\u03b2 /==", None]
    assert [len(p["events"]) for p in captured] == [0, 1, 0, 0, 0]
    assert captured[2]["truncated"] is True
    assert delays == [1, 0, 1, 1, 1]
    assert poller.cursor is None
    assert poller.seen == {"1": None}


@pytest.mark.asyncio
async def test_empty_opaque_cycle_is_paced_not_failed(monkeypatch):
    owner, poller, captured, delays = await run_pages(monkeypatch, [
        batch(cursor=cursor) for cursor in ["a", "b", "a", "b", "a"]
    ])
    assert owner.requests == [None, "a", "b", "a", "b"]
    assert delays == [1] * 5
    assert len(captured) == 5
    assert poller.cursor == "a"


@pytest.mark.asyncio
@pytest.mark.parametrize("change_cursor", [False, True])
async def test_fresh_backlog_has_bounded_immediate_drain_without_termination(monkeypatch, change_cursor):
    pages = [batch(more=False)] + [
        batch([i], cursor=str(i) if change_cursor else "a") for i in range(34)
    ]
    owner, poller, captured, delays = await run_pages(monkeypatch, pages)
    assert delays == [1] + [0] * 32 + [1, 0]
    assert [v["events"][0]["eventId"] for v in captured[1:]] == [str(i) for i in range(34)]
    assert len(poller.seen) == 34
    if not change_cursor:
        assert owner.requests == [None] + ["a"] * 34


@pytest.mark.asyncio
async def test_healthy_drain_and_positive_custom_floor(monkeypatch):
    _, _, captured, delays = await run_pages(monkeypatch, [
        batch(more=False), batch([1], cursor="b", next_ms=60000),
        batch([1, 2], cursor="c", next_ms=60000),
        batch([3], cursor="d", more=False, next_ms=2500),
        batch(cursor="d", more=False),
    ], floor=25)
    assert delays == [.025, 0, 0, 2.5, .025]
    assert [len(p["events"]) for p in captured] == [0, 1, 1, 1, 0]


@pytest.mark.asyncio
async def test_duplicate_only_new_cursors_do_not_evade_pacing(monkeypatch):
    _, _, captured, delays = await run_pages(monkeypatch, [
        batch(more=False), batch([1]), batch([1], cursor="b"),
        batch([1], cursor="c", next_ms=2500),
    ])
    assert delays == [1, 0, 1, 2.5]
    assert [len(p["events"]) for p in captured] == [0, 1, 0, 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["callback", "guard"])
async def test_failed_delivery_never_commits_watermark_or_dedup(monkeypatch, failure):
    owner = Owner([batch([1], cursor="uncommitted")])
    clock = Clock(1)
    monkeypatch.setattr(events, "asyncio", clock)
    guard_valid = True

    def guard():
        if not guard_valid:
            raise RuntimeError("stale guard")

    async def callback(value):
        nonlocal guard_valid
        if failure == "callback":
            raise RuntimeError("callback failed")
        guard_valid = False

    poller = events.EventPoller(owner, "changed", {}, {}, callback, guard, 1000)
    poller.cursor = "accepted"
    poller.task = asyncio.create_task(poller.run())
    with pytest.raises(RuntimeError):
        await poller.wait()
    assert poller.cursor == "accepted"
    assert poller.seen == {}
    assert clock.delays == []
    assert owner.requests == ["accepted"]
    await poller.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["request", "callback"])
async def test_cancellation_during_await_never_repolls_or_commits(phase):
    owner = Owner([batch([1], cursor="uncommitted")])
    blocked = asyncio.Event()

    async def callback(value):
        blocked.set()
        await asyncio.Event().wait()

    if phase == "request":
        async def request(*args, **kwargs):
            owner.requests.append(kwargs["cursor"])
            blocked.set()
            await asyncio.Event().wait()
        owner.events_poll = request
    poller = events.EventPoller(owner, "changed", {}, {}, callback, None, 1000)
    poller.cursor = "accepted"
    poller.task = asyncio.create_task(poller.run())
    await asyncio.wait_for(blocked.wait(), 2)
    await poller.close()
    assert poller.task.cancelled()
    assert poller.cursor == "accepted"
    assert poller.seen == {}
    assert owner.requests == ["accepted"]
