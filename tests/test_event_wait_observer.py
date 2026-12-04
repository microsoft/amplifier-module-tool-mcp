"""One-shot local matching over the shared, transport-free Events observer."""

import asyncio
import inspect
from copy import deepcopy

import pytest

from amplifier_module_tool_mcp import event_observer as observer
from amplifier_module_tool_mcp.event_observer import (
    EventSubscription,
    wait_for_occurrence,
)
from tests.test_event_observer import (
    Session,
    batch,
    descriptor,
    occurrence,
    page,
    protocol_error,
)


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


@pytest.fixture(autouse=True)
def no_delivery_or_storage(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("A wait must not emit hooks or use checkpoints")

    monkeypatch.setattr(observer, "_emit", forbidden)
    monkeypatch.setattr(observer, "_checkpoint_call", forbidden)


def event(event_id, **data):
    return occurrence(event_id, data={"subject": "private payload", **data})


def observed(event_id):
    return {
        "status": "observed",
        "eventId": event_id,
        "eventTimestamp": "2026-12-03T10:00:00Z",
        "untrusted": True,
    }


@pytest.mark.asyncio
async def test_first_match_is_minimal_and_only_approved_selection_is_polled(sub, delays):
    match = {"job": "approved-job", "state": "done"}
    session = Session([
        batch(cursor="now"),
        batch(
            event("other-job", job="other", state="done"),
            event("progress", job="approved-job", state="running"),
            event("first", **match),
            event("later", **match),
            cursor="private-cursor",
        ),
    ])
    assert await wait_for_occurrence(sub, session, match) == observed("first")
    assert delays == [1]
    assert [call["cursor"] for call in session.poll_calls] == [None, "now"]
    for call in session.poll_calls:
        assert call["name"] == sub.name
        assert call["arguments"] == {"folder": "inbox"}
        assert call["max_events"] == observer.MAX_EVENTS
        assert call["input_schema"] == descriptor()["inputSchema"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replayable", [False, True])
async def test_empty_match_means_next_occurrence_and_each_wait_starts_at_null(sub, replayable):
    polls = [batch(cursor="now")] if replayable else []
    polls.append(batch(event("next"), cursor="after" if replayable else None))
    session = Session(polls)
    assert await wait_for_occurrence(sub, session, {}) == observed("next")
    session.pages.append(page(descriptor()))
    session.polls.extend(deepcopy(polls))
    first_call_of_next_wait = len(session.poll_calls)
    assert await wait_for_occurrence(sub, session, {}) == observed("next")
    assert session.poll_calls[first_call_of_next_wait]["cursor"] is None
    assert list(inspect.signature(wait_for_occurrence).parameters) == [
        "sub", "session", "match",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("expected,wrong", [
    (True, 1), (False, 0), (1, True), (0, False),
    (1, 1.0), (1.0, 1), (1.0, True),
    ("1", 1), (None, ""), ("done", "DONE"),
    (True, "true"), ("x", ["x"]), ("x", {"value": "x"}),
])
async def test_match_requires_presence_and_exact_scalar_type_and_value(sub, expected, wrong):
    session = Session([
        batch(cursor="now"),
        batch(
            event("missing"),
            event("wrong", value=wrong),
            event("right", value=expected),
        ),
    ])
    assert await wait_for_occurrence(sub, session, {"value": expected}) == observed("right")


@pytest.mark.asyncio
async def test_match_is_literal_top_level_field_not_path_or_pattern(sub):
    session = Session([
        batch(
            event("nested", job={"state": "done"}, title="prefix suffix"),
            event("literal", **{"job.state": "done", "title": "prefix.*"}),
            cursor=None,
        ),
    ])
    assert await wait_for_occurrence(
        sub, session, {"job.state": "done", "title": "prefix.*"},
    ) == observed("literal")


@pytest.mark.asyncio
@pytest.mark.parametrize("match", [
    None, [], True, "state=done", {"state": []}, {"state": {}},
    {"state": object()}, {"state": float("nan")}, {"state": float("inf")},
    {"state": 2**53}, {"state": "\ud800"}, {1: "done"},
    {"state": "x" * (observer.MAX_ARGUMENT_BYTES + 1)},
])
async def test_invalid_match_is_bounded_and_rejected_before_discovery(sub, match):
    session = Session()
    assert await wait_for_occurrence(sub, session, match) == {
        "status": "error", "reason": "invalid_match",
    }
    assert not session.list_calls and not session.poll_calls


@pytest.mark.asyncio
async def test_caller_mutations_cannot_broaden_match_or_change_arguments(sub):
    match = {"state": "done"}

    def mutate(current):
        match.clear()
        sub.arguments["folder"] = "changed"
        current.latest_poll["arguments"]["folder"] = "changed by adapter"
        return batch(event("progress", state="running"), cursor=None)

    session = Session([mutate, batch(event("terminal", state="done"), cursor=None)])
    assert await wait_for_occurrence(sub, session, match) == observed("terminal")
    assert all(call["arguments"] == {"folder": "inbox"} for call in session.poll_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["fresh", ""])
@pytest.mark.parametrize("initial", [False, True])
async def test_gap_stops_before_matching_events_even_on_bootstrap(sub, cursor, initial, delays):
    polls = [] if initial else [batch(cursor="now")]
    polls.append(batch(event("must-not-match", state="done"), cursor=cursor, truncated=True))
    session = Session(polls)
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == {"status": "gap"}
    assert len(session.poll_calls) == len(polls)
    assert delays == ([] if initial else [1])


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_nonreplay_truncation_is_ignored(sub, missing):
    result = batch(event("next"), cursor=None, truncated=True)
    if missing:
        del result["cursor"]
    assert await wait_for_occurrence(sub, Session([result]), {}) == observed("next")


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["fresh", ""])
@pytest.mark.parametrize("events,has_more", [
    ([event("historical", state="done")], False),
    ([event("historical", state="done")], True),
    ([], True),
])
async def test_replayable_bootstrap_cannot_satisfy_wait(sub, cursor, events, has_more):
    session = Session([batch(*events, cursor=cursor, hasMore=has_more)])
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "error", "reason": "invalid_bootstrap",
    }
    assert len(session.poll_calls) == 1


@pytest.mark.asyncio
async def test_nonreplay_to_replay_transition_cannot_introduce_history(sub):
    session = Session([
        batch(event("progress", state="running"), cursor=None),
        batch(event("historical", state="done"), cursor="new-replay"),
    ])
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == {
        "status": "error", "reason": "invalid_bootstrap",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("same_batch", [False, True])
async def test_progress_id_cannot_be_reintroduced_as_terminal(sub, same_batch):
    progress = event("reused", state="running")
    terminal = event("reused", state="done")
    polls = [batch(cursor="now")]
    if same_batch:
        polls.append(batch(progress, terminal, cursor="one"))
    else:
        polls.extend([batch(progress, cursor="one"), batch(terminal, cursor="two")])
    polls.append(batch(event("new-id", state="done"), cursor="three"))
    assert await wait_for_occurrence(
        sub, Session(polls), {"state": "done"},
    ) == observed("new-id")


@pytest.mark.asyncio
async def test_wait_stops_instead_of_evicting_progress_ids(sub, monkeypatch):
    monkeypatch.setattr(observer, "MAX_DEDUP_IDS", 2)
    session = Session([
        batch(cursor="now"),
        batch(event("a", state="running"), event("b", state="running"), cursor="one"),
        batch(event("c", state="running"), cursor="two"),
        batch(event("a", state="done"), cursor="three"),
    ])
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == {
        "status": "error", "reason": "dedup_limit",
    }
    assert len(session.poll_calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("bad,reason", [
    (occurrence("bad", data={"subject": 1}), "invalid_payload"),
    (occurrence("bad", name="not-approved"), "invalid_occurrence"),
    (occurrence("bad", timestamp="not-a-timestamp"), "invalid_occurrence"),
    (occurrence("bad", cursor=True), "invalid_cursor"),
])
@pytest.mark.parametrize("gap", [False, True])
async def test_whole_batch_is_validated_before_match_or_gap(sub, bad, reason, gap):
    session = Session([
        batch(cursor="now"),
        batch(event("match", state="done"), bad, truncated=gap),
    ])
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == {
        "status": "error", "reason": reason,
    }


@pytest.mark.asyncio
async def test_invalid_changed_duplicate_is_not_skipped_by_validation(sub):
    session = Session([
        batch(cursor="now"),
        batch(event("same", state="running"), cursor="one"),
        batch(event("match", state="done"), occurrence("same", data={"subject": 1})),
    ])
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == {
        "status": "error", "reason": "invalid_payload",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("updates,reason", [
    ({"resultType": "input_required"}, "invalid_result"),
    ({"hasMore": 1}, "invalid_batch"),
    ({"truncated": 1}, "invalid_batch"),
    ({"cursor": True}, "invalid_cursor"),
    ({"nextPollMs": True}, "invalid_batch"),
    ({"events": [event("too-many")] * 51}, "invalid_batch"),
    ({"error": {"message": "PRIVATE"}}, "invalid_result"),
])
async def test_poll_validation_is_shared_and_fail_closed(sub, updates, reason):
    session = Session([batch(event("match"), **{"cursor": None, **updates})])
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "error", "reason": reason,
    }


@pytest.mark.asyncio
async def test_discovery_finishes_pagination_before_polling(sub):
    session = Session(
        [batch(event("match"), cursor=None)],
        pages=[page(nextCursor=""), page(descriptor())],
    )
    assert await wait_for_occurrence(sub, session, {}) == observed("match")
    assert session.list_calls == [None, ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("pages,reason", [
    ([page(descriptor(), nextCursor="more"), page(descriptor())], "duplicate_event_name"),
    ([page(nextCursor="a"), page(nextCursor="a")], "registry_cursor_cycle"),
    ([page(descriptor(delivery=[]))], "invalid_descriptor"),
    ([page(descriptor(inputSchema=False))], "invalid_arguments"),
    ([page(descriptor(payloadSchema={"$ref": "https://invalid.test"}))], "unsupported_schema"),
])
async def test_discovery_and_contract_rejections_do_not_poll(sub, pages, reason):
    session = Session(pages=pages)
    report = await wait_for_occurrence(sub, session, {})
    assert report["status"] == "error" and report["reason"] == reason
    assert not session.poll_calls


@pytest.mark.asyncio
async def test_header_mismatch_rediscovers_and_retries_same_cursor_with_new_schema(sub):
    revised = descriptor()
    revised["inputSchema"]["properties"]["folder"]["x-mcp-header"] = "NewFolder"
    session = Session(
        [
            batch(cursor="now"),
            protocol_error(-32020),
            batch(event("match", state="done"), cursor="after"),
        ],
        pages=[page(descriptor()), page(nextCursor=""), page(revised)],
    )
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == observed("match")
    assert session.list_calls == [None, None, ""]
    first, retry = session.poll_calls[1:]
    assert first["cursor"] == retry["cursor"] == "now"
    assert first["arguments"] == retry["arguments"] == {"folder": "inbox"}
    assert retry["input_schema"] == revised["inputSchema"]


@pytest.mark.asyncio
async def test_second_header_mismatch_is_not_retried(sub):
    session = Session(
        [protocol_error(-32020), protocol_error(-32020)],
        pages=[page(descriptor()), page(descriptor())],
    )
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "error", "reason": "protocol_error",
        "error": {"code": -32020, "message": "HeaderMismatch"},
    }
    assert len(session.poll_calls) == 2 and len(session.list_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("revised,reason,polls", [
    (descriptor(inputSchema=False), "invalid_arguments", 1),
    (descriptor(payloadSchema=False), "invalid_payload", 2),
    (descriptor(delivery=["push"]), "poll_not_supported", 1),
    (descriptor(name="removed"), "event_not_found", 1),
])
async def test_retry_revalidates_complete_contract(sub, revised, reason, polls):
    session = Session(
        [protocol_error(-32020), batch(event("match"), cursor=None)],
        pages=[page(descriptor()), page(revised)],
    )
    assert (await wait_for_occurrence(sub, session, {}))["reason"] == reason
    assert len(session.poll_calls) == polls


@pytest.mark.asyncio
async def test_delays_and_immediate_backlog_use_shared_policy(sub, delays):
    session = Session([
        batch(cursor="", nextPollMs=120_000),
        batch(event("progress", state="running"), cursor="one", hasMore=True, nextPollMs=99_999),
        batch(cursor="two", nextPollMs=0),
        batch(event("match", state="done"), cursor="three"),
    ])
    assert await wait_for_occurrence(sub, session, {"state": "done"}) == observed("match")
    assert delays == [120, 0, 1]
    assert [call["cursor"] for call in session.poll_calls] == [None, "", "one", "two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("polls,reason", [
    (
        [batch(cursor=None, hasMore=True)] * observer.MAX_NO_PROGRESS_POLLS,
        "poll_no_progress",
    ),
    (
        [batch(cursor="now"), batch(cursor="one", hasMore=True), batch(cursor="now", hasMore=True)],
        "poll_cursor_cycle",
    ),
])
async def test_backlog_progress_guards_are_shared(sub, polls, reason):
    assert await wait_for_occurrence(sub, Session(polls), {}) == {
        "status": "error", "reason": reason,
    }


@pytest.mark.asyncio
async def test_even_advancing_backlog_is_bounded(sub, monkeypatch):
    monkeypatch.setattr(observer, "MAX_BACKLOG_POLLS", 2)
    session = Session([
        batch(cursor="now"),
        *[batch(cursor=str(i), hasMore=True) for i in range(3)],
    ])
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "error", "reason": "backlog_limit",
    }
    assert len(session.poll_calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("code,status,message", [
    (-32024, "terminated", "Forbidden"),
    (-32023, "terminated", "NotFound"),
    (-32026, "terminated", "Unsupported"),
    (-32602, "error", "InvalidParams"),
    (-32025, "error", "ResourceExhausted"),
    (-32000, "error", "ProtocolError"),
    (2**40, "error", None),
])
async def test_safe_terminal_reports_have_no_remote_text_or_payload(sub, code, status, message):
    session = Session([protocol_error(code)])
    expected = {"status": status, "reason": "protocol_error"}
    if message:
        expected["error"] = {"code": code, "message": message}
    assert await wait_for_occurrence(sub, session, {}) == expected
    assert len(session.poll_calls) == 1 and len(session.list_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["list", "poll"])
async def test_adapter_errors_and_request_timeouts_are_sanitized(sub, monkeypatch, where):
    session = Session()

    async def fail(*args, **kwargs):
        raise RuntimeError("PRIVATE TRANSPORT DETAILS")

    monkeypatch.setattr(session, f"{where}_events", fail)
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "error", "reason": "request_failed",
    }

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    session = Session()
    monkeypatch.setattr(session, f"{where}_events", hang)
    monkeypatch.setattr(observer, "REQUEST_TIMEOUT_SECONDS", 0.001)
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "error", "reason": "request_timeout",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["entry", "list", "poll", "sleep", "validation", "return"])
async def test_current_authorization_is_checked_through_match_return(sub, monkeypatch, where):
    session = Session([batch(event("match"), cursor=None)])
    if where == "entry":
        session.stale = True
    elif where in {"list", "poll"}:
        def retire(current):
            current.stale = True
            return page(descriptor()) if where == "list" else batch(event("match"), cursor=None)
        if where == "list":
            session.pages = [retire]
        else:
            session.polls = [retire]
    elif where == "sleep":
        session.polls.insert(0, batch(cursor="now"))

        async def retire(seconds):
            session.stale = True
        monkeypatch.setattr(observer, "sleep", retire)
    elif where == "validation":
        original = observer._batch

        def retire(*args):
            result = original(*args)
            session.stale = True
            return result
        monkeypatch.setattr(observer, "_batch", retire)
    else:
        original = observer._run

        async def retire(*args, **kwargs):
            result = await original(*args, **kwargs)
            assert result == observed("match")
            session.stale = True
            return result
        monkeypatch.setattr(observer, "_run", retire)
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "terminated", "reason": "session_stale",
    }


@pytest.mark.asyncio
async def test_session_check_exception_is_sanitized(sub):
    session = Session()

    def fail():
        raise RuntimeError("PRIVATE AUTHORIZATION DETAILS")

    session.check = fail
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "terminated", "reason": "session_check_failed",
    }
    assert not session.list_calls


@pytest.mark.asyncio
async def test_failed_request_retirement_prevents_header_retry(sub):
    def retire(current):
        current.stale = True
        return protocol_error(-32020)

    session = Session([retire])
    assert await wait_for_occurrence(sub, session, {}) == {
        "status": "terminated", "reason": "session_stale",
    }
    assert len(session.list_calls) == len(session.poll_calls) == 1


@pytest.mark.asyncio
async def test_checks_surround_requests_and_delay(sub, monkeypatch):
    session = Session([batch(cursor="now"), batch(event("match"))])

    async def traced_sleep(seconds):
        session.trace.append("sleep")

    monkeypatch.setattr(observer, "sleep", traced_sleep)
    assert await wait_for_occurrence(sub, session, {}) == observed("match")
    for index, action in enumerate(session.trace):
        if action != "check":
            assert session.trace[index - 1] == session.trace[index + 1] == "check"
    assert session.trace[-1] == "check"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["check", "list", "poll", "sleep", "rediscovery"])
async def test_cancellation_propagates_without_delivery_or_retry(sub, monkeypatch, where):
    session = Session([batch(cursor="now")])

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    if where == "check":
        def cancel_check():
            raise asyncio.CancelledError
        session.check = cancel_check
    elif where in {"list", "poll"}:
        monkeypatch.setattr(session, f"{where}_events", cancel)
    elif where == "rediscovery":
        session.polls = [protocol_error(-32020)]
        session.pages.append(asyncio.CancelledError())
    else:
        monkeypatch.setattr(observer, "sleep", cancel)
    with pytest.raises(asyncio.CancelledError):
        await wait_for_occurrence(sub, session, {})
    assert len(session.poll_calls) <= 1