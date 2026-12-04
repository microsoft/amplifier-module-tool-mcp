"""Transport-free tests of the Events observer, including real Core hook limits."""

import asyncio
from copy import deepcopy

import pytest
from amplifier_core import HookResult
from amplifier_core.hooks import HookRegistry

from amplifier_module_tool_mcp import event_observer as observer
from amplifier_module_tool_mcp.event_observer import EventSubscription, observe
from amplifier_module_tool_mcp.sdk_compat import MCPProtocolError


def descriptor(**updates):
    result = {
        "name": "mail.received",
        "delivery": ["poll"],
        "inputSchema": {
            "type": "object",
            "properties": {"folder": {"type": "string", "x-mcp-header": "Folder"}},
            "required": ["folder"],
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "properties": {"subject": {"type": "string"}},
            "required": ["subject"],
        },
        "description": "REMOTE DESCRIPTION MUST NOT ENTER ENVELOPES",
    }
    result.update(updates)
    return result


def page(*events, **updates):
    return {"resultType": "complete", "events": list(events), **updates}


def occurrence(event_id="e1", **updates):
    result = {
        "eventId": event_id,
        "name": "mail.received",
        "timestamp": "2026-12-03T10:00:00Z",
        "data": {"subject": "untrusted subject"},
    }
    result.update(updates)
    return result


def batch(*events, **updates):
    result = {
        "resultType": "complete",
        "events": list(events),
        "cursor": "fresh",
        "truncated": False,
        "hasMore": False,
        "nextPollMs": 1000,
    }
    result.update(updates)
    return result


def protocol_error(code=-32024):
    return MCPProtocolError(
        "REMOTE SUMMARY", code=code, message="REMOTE MESSAGE",
        data={"secret": "REMOTE DATA"}, explanation="REMOTE EXPLANATION",
    )


class Session:
    def __init__(self, polls=(), pages=None):
        self.pages = list(pages) if pages is not None else [page(descriptor())]
        self.polls = list(polls)
        self.list_calls = []
        self.poll_calls = []
        self.latest_poll = None
        self.stale = False
        self.trace = []

    def check(self):
        self.trace.append("check")
        if self.stale:
            raise ValueError("PRIVATE STALE SESSION DETAILS")

    def _take(self, script):
        value = script.pop(0)
        if callable(value):
            value = value(self)
        if isinstance(value, BaseException):
            raise value
        return deepcopy(value)

    async def list_events(self, cursor=None):
        self.list_calls.append(cursor)
        self.trace.append("list")
        return self._take(self.pages)

    async def poll_events(self, name, arguments, cursor, max_events, input_schema):
        self.latest_poll = {
            "name": name, "arguments": arguments, "cursor": cursor,
            "max_events": max_events, "input_schema": input_schema,
        }
        self.poll_calls.append(deepcopy(self.latest_poll))
        self.trace.append("poll")
        return self._take(self.polls) if self.polls else self._take([protocol_error()])


class Hooks:
    def __init__(self, session=None, results=()):
        self.events = []
        self.results = list(results)
        self.session = session

    async def emit(self, event, data):
        assert event == "mcp:event"
        self.events.append(deepcopy(data))
        if self.session:
            self.session.trace.append(data["kind"])
        result = self.results.pop(0) if self.results else True
        if callable(result):
            result = result(data)
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def occurrences(self):
        return [event for event in self.events if event["kind"] == "occurrence"]


class Checkpoint:
    def __init__(self, cursor="prior", session=None):
        self.cursor = cursor
        self.calls = []
        self.session = session
        self.fail = None

    async def load(self, key):
        self.calls.append(("load", key))
        if self.session:
            self.session.trace.append("load")
        if self.fail == "load":
            raise OSError("PRIVATE PATH")
        return self.cursor

    async def save(self, key, cursor):
        assert type(cursor) is str  # Never persist null, including idle batches.
        self.calls.append(("save", key, cursor))
        if self.session:
            self.session.trace.append("save")
        if self.fail == "save":
            raise OSError("PRIVATE PATH")
        self.cursor = cursor

    async def clear(self, key):
        self.calls.append(("clear", key))
        if self.session:
            self.session.trace.append("clear")
        if self.fail == "clear":
            raise OSError("PRIVATE PATH")
        self.cursor = None


@pytest.fixture
def sub():
    return EventSubscription("host-server", "mail.received", {"folder": "inbox"})


@pytest.fixture(autouse=True)
def delays(monkeypatch):
    recorded = []

    async def sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(observer, "sleep", sleep)
    return recorded


def test_subscription_defensive_copy_and_untrusted_envelope():
    arguments = {"folder": ["inbox"]}
    sub = EventSubscription("s", "e", arguments)
    arguments["folder"].append("later")
    assert sub.arguments == {"folder": ["inbox"]}
    assert "folder" not in repr(sub)
    assert sub.min_poll_ms == 1000
    assert sub.envelope("occurrence") == {
        "server": "s", "name": "e", "subscription_id": sub.subscription_id,
        "delivery": "poll", "kind": "occurrence", "untrusted": True,
    }
    assert sub.subscription_id != EventSubscription("s", "e", {}).subscription_id
    with pytest.raises(ValueError):
        sub.envelope("server_selected_kind")


@pytest.mark.parametrize("updates", [
    {"server": ""}, {"name": "x" * 257}, {"arguments": []},
    {"arguments": {"bad": object()}}, {"arguments": {"bad": float("nan")}},
    {"arguments": {"bad": "\ud800"}}, {"arguments": {"bad": 2**53}},
    {"min_poll_ms": True}, {"min_poll_ms": 0}, {"min_poll_ms": -1},
    {"min_poll_ms": 1.5}, {"min_poll_ms": 2**53},
])
def test_invalid_subscription_fails_locally(updates):
    kwargs = {"server": "s", "name": "e", "arguments": {}}
    kwargs.update(updates)
    with pytest.raises(ValueError, match="Invalid Events subscription"):
        EventSubscription(**kwargs)


@pytest.mark.asyncio
async def test_checkpoint_advances_only_after_entire_batch_handled(sub):
    session = Session([batch(occurrence(), occurrence("e2"), truncated=True)])
    hooks = Hooks(session)
    store = Checkpoint(session=session)
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="host-key")
    assert store.calls == [("load", "host-key"), ("save", "host-key", "fresh")]
    assert session.poll_calls[0]["cursor"] == "prior"
    assert session.poll_calls[1]["cursor"] == "fresh"
    actions = [item for item in session.trace if item != "check"]
    assert actions[:7] == ["list", "load", "poll", "gap", "occurrence", "occurrence", "save"]
    assert report["kind"] == "terminated" and report["error"]["code"] == -32024
    event = hooks.occurrences[0]
    assert event == {
        **sub.envelope("occurrence"),
        "eventId": "e1",
        "eventTimestamp": "2026-12-03T10:00:00Z",
        "payload": {"subject": "untrusted subject"},
    }
    assert event["eventTimestamp"] == "2026-12-03T10:00:00Z"
    assert event["untrusted"] is True
    assert "timestamp" not in event
    assert "REMOTE" not in repr(hooks.events)
    assert "arguments" not in event and "cursor" not in event
    for item in [report, *hooks.events]:
        if item["kind"] != "occurrence":
            assert not {"data", "payload"} & item.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("delay,floor,expected", [
    (0, 1000, 1), (50, 2500, 2.5), (120_000, 1000, 120),
    (observer.MAX_INTEGER, 1000, observer.MAX_INTEGER / 1000),
    (0, 120_000, 120),
])
async def test_ordinary_delay_floor_never_clamps_recommendation_down(delay, floor, expected, delays):
    sub = EventSubscription("s", "mail.received", {"folder": "inbox"}, floor)
    session = Session([batch(nextPollMs=delay)])
    await observe(sub, session, Hooks())
    assert delays == [expected]


@pytest.mark.asyncio
async def test_idle_and_empty_string_cursors_are_persisted_and_replayed(sub):
    store = Checkpoint("")
    session = Session([batch(cursor=""), batch(cursor="new")])
    await observe(sub, session, Hooks(), checkpoint=store, checkpoint_key="k")
    assert [call["cursor"] for call in session.poll_calls] == ["", "", "new"]
    assert store.calls == [("load", "k"), ("save", "k", ""), ("save", "k", "new")]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_nonreplay_clears_prior_checkpoint_and_ignores_truncation(sub, missing):
    result = batch(occurrence(), cursor=None, truncated=True)
    if missing:
        del result["cursor"]
    session, hooks, store = Session([result, batch(cursor=None)]), Hooks(), Checkpoint()
    await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert store.calls == [("load", "k"), ("clear", "k")]
    assert session.poll_calls[1]["cursor"] is None
    assert not [event for event in hooks.events if event["kind"] == "gap"]


@pytest.mark.asyncio
async def test_has_more_drains_immediately_ignoring_both_delays(sub, delays):
    session = Session([
        batch(cursor="one", hasMore=True, nextPollMs=observer.MAX_INTEGER),
        batch(cursor="two", hasMore=True, nextPollMs=0),
        batch(cursor="three", nextPollMs=5000),
    ])
    store = Checkpoint()
    await observe(sub, session, Hooks(), checkpoint=store, checkpoint_key="k")
    assert delays == [0, 0, 5]
    assert [call["cursor"] for call in session.poll_calls] == ["prior", "one", "two", "three"]
    assert store.cursor == "three"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_event,reason", [
    (occurrence("e2", data={"subject": 42}), "invalid_payload"),
    (occurrence("e2", name="other"), "invalid_occurrence"),
    (occurrence("e2", timestamp="2026-02-30T00:00:00Z"), "invalid_occurrence"),
    (occurrence("e2", timestamp="2026-12-03T00:00:00"), "invalid_occurrence"),
    (occurrence("e2", data=[]), "invalid_occurrence"),
    (occurrence("e2", eventId=""), "invalid_occurrence"),
    (occurrence("e2", _meta=[]), "invalid_occurrence"),
    (occurrence("e2", cursor=42), "invalid_cursor"),
])
async def test_invalid_later_occurrence_never_delivers_or_advances(sub, bad_event, reason):
    hooks, store = Hooks(), Checkpoint()
    report = await observe(
        sub, Session([batch(occurrence(), bad_event, truncated=True)]), hooks,
        checkpoint=store, checkpoint_key="k",
    )
    assert report["reason"] == reason
    assert not hooks.occurrences
    assert not [event for event in hooks.events if event["kind"] == "gap"]
    assert store.calls == [("load", "k")] and store.cursor == "prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("updates,reason", [
    ({"resultType": "input_required"}, "invalid_result"),
    ({"error": {"message": "REMOTE"}}, "invalid_result"),
    ({"events": {}}, "invalid_batch"),
    ({"events": [occurrence()] * 51}, "invalid_batch"),
    ({"hasMore": 1}, "invalid_batch"),
    ({"truncated": None}, "invalid_batch"),
    ({"nextPollMs": True}, "invalid_batch"),
    ({"nextPollMs": -1}, "invalid_batch"),
    ({"nextPollMs": 1.5}, "invalid_batch"),
    ({"cursor": 1}, "invalid_cursor"),
    ({"_meta": []}, "invalid_result"),
])
async def test_invalid_batch_is_fail_closed(sub, updates, reason):
    store, hooks = Checkpoint(), Hooks()
    report = await observe(
        sub, Session([batch(occurrence(), **updates)]), hooks,
        checkpoint=store, checkpoint_key="k",
    )
    assert report["reason"] == reason
    assert not hooks.occurrences and store.cursor == "prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("result,reason", [
    (False, "hook_denied"),
    (HookResult(action="deny", reason="PRIVATE"), "hook_denied"),
    ({"action": "deny", "reason": "PRIVATE"}, "hook_denied"),
    (HookResult(action="ask_user"), "hook_denied"),
    (RuntimeError("PRIVATE"), "hook_failed"),
    (None, "hook_unacknowledged"),
    (HookResult(action="continue"), "hook_unacknowledged"),
    ({"ack": True}, "hook_unacknowledged"),
])
async def test_delivery_failure_or_missing_ack_never_saves_partial_batch(sub, result, reason):
    store, hooks = Checkpoint(), Hooks(results=[True, result])
    report = await observe(
        sub, Session([batch(occurrence(), occurrence("e2"))]), hooks,
        checkpoint=store, checkpoint_key="k",
    )
    assert report["reason"] == reason
    assert len(hooks.occurrences) == 2  # First accepted; replay remains possible.
    assert store.calls == [("load", "k")] and store.cursor == "prior"
    assert "PRIVATE" not in repr(report)


@pytest.mark.asyncio
async def test_gap_handling_requires_ack_before_any_occurrence(sub):
    store, hooks = Checkpoint(), Hooks(results=[None])
    report = await observe(
        sub, Session([batch(occurrence(), truncated=True)]), hooks,
        checkpoint=store, checkpoint_key="k",
    )
    assert report["reason"] == "hook_unacknowledged"
    assert not hooks.occurrences and store.cursor == "prior"


@pytest.mark.asyncio
async def test_uncheckpointed_hooks_remain_best_effort(sub):
    hooks = Hooks(results=[HookResult(action="continue")])
    session = Session([batch(occurrence())])
    await observe(sub, session, hooks)
    assert session.poll_calls[1]["cursor"] == "fresh"
    assert len(hooks.occurrences) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["no_handler", "raise", "deny"])
async def test_real_core_continue_is_not_proof_of_delivery(sub, behavior):
    registry = HookRegistry()
    called = []

    async def sink(event, data):
        called.append(data["kind"])
        if behavior == "raise":
            raise RuntimeError("controlled failing sink")
        return HookResult(action="deny")

    if behavior != "no_handler":
        registry.register("mcp:event", sink, name="observer-test-sink")
    store = Checkpoint()
    report = await observe(
        sub, Session([batch(occurrence())]), registry,
        checkpoint=store, checkpoint_key="k",
    )
    assert report["reason"] == (
        "hook_denied" if behavior == "deny" else "hook_unacknowledged"
    )
    assert store.cursor == "prior"
    assert bool(called) is (behavior != "no_handler")


@pytest.mark.asyncio
async def test_explicit_host_receipt_can_wrap_real_core(sub):
    registry = HookRegistry()
    accepted = set()

    async def sink(event, data):
        if data["kind"] == "occurrence":
            # Stands for a durable host enqueue; not merely a continue result.
            accepted.add((data["subscription_id"], data["eventId"]))
        return HookResult()

    registry.register("mcp:event", sink, name="acknowledging-sink")

    class ReceiptHooks:
        async def emit(self, event, data):
            result = await registry.emit(event, data)
            if result.action in ("deny", "ask_user"):
                return result
            return (data["subscription_id"], data.get("eventId")) in accepted

    store = Checkpoint()
    await observe(
        sub, Session([batch(occurrence())]), ReceiptHooks(),
        checkpoint=store, checkpoint_key="k",
    )
    assert store.cursor == "fresh"


@pytest.mark.asyncio
async def test_mutating_hook_cannot_change_later_occurrence_or_terminal_report(sub):
    def mutate(data):
        data["payload"]["subject"] = "CHANGED BY HOOK"
        data["payload"]["data"]["steps"][0]["status"] = "CHANGED BY HOOK"
        data["payload"]["data"]["steps"].append({"status": "ADDED BY HOOK"})
        data["kind"] = "terminated"
        return True

    shared = {
        "subject": "original",
        "data": {"steps": [{"status": "original nested value"}]},
        "server": "untrusted-server",
        "kind": "terminated",
    }
    original = deepcopy(shared)
    raw = batch(occurrence(data=shared), occurrence("e2", data=shared))

    class RetainedSession(Session):
        async def poll_events(self, *args, **kwargs):
            if not self.poll_calls:
                await super().poll_events(*args, **kwargs)
                return raw  # Retain the exact adapter result for isolation checks.
            return await super().poll_events(*args, **kwargs)

    hooks = Hooks(results=[mutate])
    report = await observe(
        sub, RetainedSession([raw]), hooks,
    )
    assert len(hooks.occurrences) == 2
    for event in hooks.occurrences:
        assert event["payload"] == original
        assert "data" not in event
        assert event["server"] == sub.server and event["kind"] == "occurrence"
    assert raw["events"][0]["data"] is shared
    assert raw["events"][1]["data"] is shared
    assert report["kind"] == "terminated"
    assert not {"data", "payload"} & report.keys()
    assert shared == original


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["load", "save", "clear"])
async def test_checkpoint_failure_is_sanitized_without_retry(sub, method):
    store = Checkpoint()
    store.fail = method
    session = Session([batch(occurrence(), cursor=None if method == "clear" else "new")])
    report = await observe(sub, session, Hooks(), checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "checkpoint_failed"
    assert store.cursor == "prior"
    assert "PRIVATE" not in repr(report)
    assert len([call for call in store.calls if call[0] == method]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", 42])
async def test_checkpoint_requires_host_key(sub, key):
    session = Session()
    report = await observe(sub, session, Hooks(), checkpoint=Checkpoint(), checkpoint_key=key)
    assert report["reason"] == "invalid_checkpoint_config"
    assert not session.list_calls


@pytest.mark.asyncio
async def test_key_without_store_is_invalid(sub):
    report = await observe(sub, Session(), Hooks(), checkpoint_key="k")
    assert report["reason"] == "invalid_checkpoint_config"


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [42, False, "x" * 4097])
async def test_bad_loaded_cursor_is_never_polled(sub, cursor):
    session = Session()
    report = await observe(
        sub, session, Hooks(), checkpoint=Checkpoint(cursor), checkpoint_key="k",
    )
    assert report["reason"] == "invalid_cursor"
    assert not session.poll_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["entry", "list", "poll", "hook", "load", "sleep"])
async def test_stale_session_never_delivers_more_or_saves(sub, monkeypatch, where):
    session, hooks, store = Session([batch(occurrence(), occurrence("e2"))]), Hooks(), Checkpoint()

    def stale_list(current):
        current.stale = True
        return page(descriptor())

    def stale_poll(current):
        current.stale = True
        return batch(occurrence())

    def stale_hook(data):
        session.stale = True
        return True

    if where == "entry":
        session.stale = True
    elif where == "list":
        session.pages = [stale_list]
    elif where == "poll":
        session.polls = [stale_poll]
    elif where == "hook":
        hooks.results = [stale_hook]
    elif where == "load":
        async def load(key):
            session.stale = True
            return "prior"
        store.load = load
    elif where == "sleep":
        # Advance one idle batch, then retire during the scheduling await.
        session.polls = [batch()]
        async def sleep(seconds):
            session.stale = True
        monkeypatch.setattr(observer, "sleep", sleep)
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "session_stale"
    assert report["kind"] == "terminated"
    assert len(hooks.occurrences) == (1 if where == "hook" else 0)
    assert store.cursor == ("fresh" if where == "sleep" else "prior")
    assert not [event for event in hooks.events if event["kind"] == "terminated"]


@pytest.mark.asyncio
async def test_check_surrounds_every_request_delivery_and_store_await(sub):
    session = Session([batch(occurrence())])
    await observe(
        sub, session, Hooks(session), checkpoint=Checkpoint(session=session), checkpoint_key="k",
    )
    for index, item in enumerate(session.trace):
        if item != "check":
            assert session.trace[index - 1] == "check"
            assert session.trace[index + 1] == "check"


@pytest.mark.asyncio
async def test_stale_check_after_failed_request_prevents_rediscovery(sub):
    def fail_and_retire(session):
        session.stale = True
        return protocol_error(-32020)
    session = Session([fail_and_retire])
    report = await observe(sub, session, Hooks())
    assert report["reason"] == "session_stale"
    assert session.list_calls == [None]


@pytest.mark.asyncio
async def test_header_mismatch_rediscovery_revalidates_and_retries_same_position(sub):
    revised = descriptor()
    revised["inputSchema"]["properties"]["folder"]["x-mcp-header"] = "NewFolder"

    def corrupt_request_copy_and_fail(session):
        session.latest_poll["arguments"]["folder"] = "CHANGED"
        session.latest_poll["input_schema"]["properties"].clear()
        return protocol_error(-32020)

    session = Session(
        [corrupt_request_copy_and_fail, batch(occurrence())],
        pages=[page(descriptor()), page(revised)],
    )
    store = Checkpoint()
    await observe(sub, session, Hooks(), checkpoint=store, checkpoint_key="k")
    first, retry = session.poll_calls[:2]
    assert session.list_calls == [None, None]
    assert first["arguments"] == retry["arguments"] == {"folder": "inbox"}
    assert first["cursor"] == retry["cursor"] == "prior"
    assert first["input_schema"] == descriptor()["inputSchema"]
    assert retry["input_schema"] == revised["inputSchema"]
    assert retry["max_events"] == observer.MAX_EVENTS
    assert store.cursor == "fresh"


@pytest.mark.asyncio
async def test_second_header_mismatch_stops_without_another_retry(sub):
    session = Session(
        [protocol_error(-32020), protocol_error(-32020)],
        pages=[page(descriptor()), page(descriptor())],
    )
    store = Checkpoint()
    report = await observe(sub, session, Hooks(), checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "protocol_error" and report["error"]["code"] == -32020
    assert len(session.poll_calls) == 2 and len(session.list_calls) == 2
    assert store.cursor == "prior" and "REMOTE" not in repr(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("revised,reason", [
    (descriptor(inputSchema=False), "invalid_arguments"),
    (descriptor(delivery=["push"]), "poll_not_supported"),
    (descriptor(payloadSchema={"$ref": "https://invalid.test/schema"}), "unsupported_schema"),
    (descriptor(name="removed"), "event_not_found"),
])
async def test_header_retry_requires_full_contract_revalidation(sub, revised, reason):
    session = Session(
        [protocol_error(-32020)], pages=[page(descriptor()), page(revised)],
    )
    report = await observe(sub, session, Hooks())
    assert report["reason"] == reason and len(session.poll_calls) == 1


@pytest.mark.asyncio
async def test_header_retry_uses_new_payload_schema(sub):
    revised = descriptor(payloadSchema={"type": "object", "required": ["new_field"]})
    session = Session(
        [protocol_error(-32020), batch(occurrence())],
        pages=[page(descriptor()), page(revised)],
    )
    hooks, store = Hooks(), Checkpoint()
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "invalid_payload" and not hooks.occurrences
    assert store.cursor == "prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("code,kind", [
    (-32024, "terminated"), (-32023, "terminated"), (-32026, "terminated"),
    (-32602, "error"), (-32025, "error"), (-32603, "error"),
    (-32000, "error"), (2**40, "error"),
])
async def test_protocol_failures_stop_without_reconnect_or_text(sub, code, kind):
    session, hooks, store = Session([protocol_error(code)]), Hooks(), Checkpoint()
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["kind"] == kind
    assert not {"data", "payload"} & report.keys()
    assert all(not {"data", "payload"} & item.keys() for item in hooks.events)
    assert "REMOTE" not in repr(hooks.events)
    assert len(session.poll_calls) == 1 and len(session.list_calls) == 1
    assert store.cursor == "prior"
    if code == 2**40:
        assert "error" not in report


@pytest.mark.asyncio
async def test_paginated_registry_follows_empty_opaque_cursor(sub):
    session = Session(pages=[page(nextCursor=""), page(descriptor())])
    await observe(sub, session, Hooks())
    assert session.list_calls == [None, ""]
    assert len(session.poll_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pages,reason", [
    ([page(descriptor()), page()], None),
    ([page(nextCursor="a"), page(nextCursor="a")], "registry_cursor_cycle"),
    ([page(descriptor(), nextCursor="b"), page(descriptor())], "duplicate_event_name"),
    ([page(descriptor(delivery=[]))], "invalid_descriptor"),
    ([page(descriptor(delivery=["poll", "poll"]))], "invalid_descriptor"),
    ([page(descriptor(inputSchema=None))], "invalid_descriptor"),
    ([page(descriptor(description=42))], "invalid_descriptor"),
    ([page(descriptor(_meta=[]))], "invalid_descriptor"),
    ([page()], "event_not_found"),
    ([page(descriptor(delivery=["webhook"]))], "poll_not_supported"),
])
async def test_registry_validation(sub, pages, reason):
    session = Session(pages=pages)
    report = await observe(sub, session, Hooks())
    if reason:
        assert report["reason"] == reason and not session.poll_calls
    else:
        assert len(session.poll_calls) == 1


@pytest.mark.asyncio
async def test_registry_page_bound_stops_before_polling(sub, monkeypatch):
    monkeypatch.setattr(observer, "MAX_REGISTRY_PAGES", 2)
    session = Session(pages=[page(descriptor(), nextCursor="a"), page(nextCursor="b")])
    report = await observe(sub, session, Hooks())
    assert report["reason"] == "registry_page_limit"
    assert len(session.list_calls) == 2 and not session.poll_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [
    {"$ref": "#/properties/x"},
    {"$ref": "file:///etc/passwd"},
    {"$dynamicRef": "https://invalid.test/schema"},
    {"pattern": "(a+)+$"},
    {"allOf": [{"type": "object"}]},
    {"oneOf": [{"type": "object"}]},
    {"uniqueItems": True},
    {"format": "remote-custom-format"},
    {"$schema": "http://json-schema.org/draft-07/schema#"},
    {"customKeyword": True},
])
async def test_unsafe_or_unknown_schema_is_never_used(sub, schema):
    session = Session(pages=[page(descriptor(payloadSchema=schema))])
    report = await observe(sub, session, Hooks())
    assert report["reason"] == "unsupported_schema"
    assert not session.poll_calls


@pytest.mark.asyncio
async def test_supported_nested_schema_constraints(sub):
    schema = {
        "type": "object",
        "properties": {
            "subject": {"type": "string", "minLength": 1, "maxLength": 30},
            "tags": {"type": "array", "maxItems": 2, "items": {"enum": ["a", "b"]}},
            "at": {"type": "string", "format": "date-time"},
            "n": {"type": "integer", "minimum": 0, "exclusiveMaximum": 10},
            "extra": {"type": "object", "additionalProperties": {"const": True}},
        },
        "required": ["subject"], "additionalProperties": False,
    }
    payload = {"subject": "valid", "tags": ["a"], "at": "2026-12-03T00:00:00Z", "n": 3}
    session = Session(
        [batch(occurrence(data=payload)), batch(occurrence("e2", data={**payload, "n": 10}))],
        pages=[page(descriptor(payloadSchema=schema))],
    )
    store, hooks = Checkpoint(), Hooks()
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert len(hooks.occurrences) == 1 and report["reason"] == "invalid_payload"
    assert store.calls == [("load", "k"), ("save", "k", "fresh")]


@pytest.mark.asyncio
@pytest.mark.parametrize("schema,reason", [
    ({"type": "imaginary"}, "invalid_schema"),
    ({"enum": list(range(33))}, "schema_bounds"),
    ({"properties": {str(i): {} for i in range(65)}}, "schema_bounds"),
])
async def test_schema_shape_and_bounds(sub, schema, reason):
    session = Session(pages=[page(descriptor(payloadSchema=schema))])
    report = await observe(sub, session, Hooks())
    assert report["reason"] == reason and not session.poll_calls


@pytest.mark.asyncio
async def test_nested_schema_depth_bound(sub):
    schema = {}
    for _ in range(observer.MAX_SCHEMA_DEPTH + 1):
        schema = {"additionalProperties": schema}
    report = await observe(
        sub, Session(pages=[page(descriptor(payloadSchema=schema))]), Hooks(),
    )
    assert report["reason"] == "schema_bounds"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"subject": "x" * (observer.MAX_EVENT_BYTES + 1)},
    {"subject": float("inf")}, {"subject": "\ud800"},
    {"subject": 2**53}, {"subject": object()},
])
async def test_non_json_or_oversized_payload_never_advances(sub, payload):
    store, hooks = Checkpoint(), Hooks()
    report = await observe(
        sub, Session([batch(occurrence(data=payload))]), hooks,
        checkpoint=store, checkpoint_key="k",
    )
    assert report["reason"] in {"event_bounds", "response_bounds"}
    assert not hooks.occurrences and store.cursor == "prior"


@pytest.mark.asyncio
async def test_dedup_within_batch_and_subscription_is_bounded(sub, monkeypatch):
    monkeypatch.setattr(observer, "MAX_DEDUP_IDS", 2)
    session = Session([
        batch(occurrence("a"), occurrence("a"), occurrence("b"), cursor="1"),
        batch(occurrence("b"), occurrence("c"), cursor="2"),
        batch(occurrence("a"), cursor="3"),
    ])
    hooks = Hooks()
    await observe(sub, session, hooks)
    assert [event["eventId"] for event in hooks.occurrences] == ["a", "b", "c", "a"]
    other = EventSubscription(sub.server, sub.name, {"folder": "different"})
    other_hooks = Hooks()
    await observe(other, Session([batch(occurrence("a"))]), other_hooks)
    assert len(other_hooks.occurrences) == 1
    assert other_hooks.occurrences[0]["subscription_id"] != sub.subscription_id


@pytest.mark.asyncio
async def test_invalid_duplicate_payload_cannot_bypass_validation(sub):
    store, hooks = Checkpoint(), Hooks()
    session = Session([
        batch(occurrence(), cursor="1"),
        batch(occurrence(data={"subject": 42}), cursor="2"),
    ])
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "invalid_payload"
    assert len(hooks.occurrences) == 1 and store.cursor == "1"


@pytest.mark.asyncio
async def test_backlog_cursor_cycle_never_commits_cycle_batch(sub):
    session = Session([
        batch(occurrence("a"), cursor="1", hasMore=True),
        batch(occurrence("b"), cursor="2", hasMore=True),
        batch(occurrence("c"), cursor="1", hasMore=True),
    ])
    hooks, store = Hooks(), Checkpoint()
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "poll_cursor_cycle"
    assert store.cursor == "2"
    assert [event["eventId"] for event in hooks.occurrences] == ["a", "b"]


@pytest.mark.asyncio
async def test_null_cursor_no_progress_backlog_is_bounded(sub, delays):
    session = Session([batch(cursor=None, hasMore=True)] * 10)
    report = await observe(sub, session, Hooks())
    assert report["reason"] == "poll_no_progress"
    assert len(session.poll_calls) == observer.MAX_NO_PROGRESS_POLLS
    assert delays == [0] * (observer.MAX_NO_PROGRESS_POLLS - 1)


@pytest.mark.asyncio
async def test_even_progressing_backlog_is_bounded(sub, monkeypatch):
    monkeypatch.setattr(observer, "MAX_BACKLOG_POLLS", 2)
    session = Session([
        batch(occurrence(str(i)), cursor=str(i), hasMore=True) for i in range(3)
    ])
    store, hooks = Checkpoint(), Hooks()
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["reason"] == "backlog_limit"
    assert store.cursor == "1" and len(hooks.occurrences) == 2


@pytest.mark.asyncio
async def test_gap_can_reset_cursor_history_but_not_dedup(sub):
    session = Session([
        batch(occurrence(), cursor="1", hasMore=True),
        batch(occurrence(), cursor="1", hasMore=True, truncated=True),
        batch(cursor="2"),
    ])
    hooks = Hooks()
    await observe(sub, session, hooks)
    assert len(hooks.occurrences) == 1
    assert len([event for event in hooks.events if event["kind"] == "gap"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("where,reason", [
    ("request", "request_timeout"), ("hook", "hook_failed"), ("checkpoint", "checkpoint_failed"),
])
async def test_async_boundaries_are_timed_out_and_sanitized(sub, monkeypatch, where, reason):
    session, hooks, store = Session([batch(occurrence())]), Hooks(), Checkpoint()

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    if where == "request":
        monkeypatch.setattr(observer, "REQUEST_TIMEOUT_SECONDS", 0.001)
        session.poll_events = hang
    elif where == "hook":
        monkeypatch.setattr(observer, "HOOK_TIMEOUT_SECONDS", 0.001)
        hooks.emit = hang
    else:
        monkeypatch.setattr(observer, "CHECKPOINT_TIMEOUT_SECONDS", 0.001)
        store.save = hang
    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert report["reason"] == reason and store.cursor == "prior"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["list", "poll", "hook", "load", "save", "clear", "sleep"])
async def test_cancellation_propagates_without_retry_or_terminal_delivery(sub, monkeypatch, where):
    session = Session([batch(occurrence(), cursor=None if where == "clear" else "fresh")])
    hooks, store = Hooks(), Checkpoint()

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    if where == "list":
        session.list_events = cancel
    elif where == "poll":
        session.poll_events = cancel
    elif where == "hook":
        hooks.emit = cancel
    elif where in {"load", "save", "clear"}:
        monkeypatch.setattr(store, where, cancel)
    else:
        monkeypatch.setattr(observer, "sleep", cancel)
    with pytest.raises(asyncio.CancelledError):
        await observe(sub, session, hooks, checkpoint=store, checkpoint_key="k")
    assert not [event for event in hooks.events if event["kind"] in {"terminated", "error"}]
    assert store.cursor == ("fresh" if where == "sleep" else "prior")