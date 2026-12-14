"""Conformance cases for a ``SupportStore``. Run them against your own store.

Each case takes a ``SupportStoreOpener`` on an empty database and checks one rule the service
relies on. The module does not import pytest, so any runner can call it.

```python
import pytest

from litestar_feedback.support.testing import CASES, RACE_CASES


@pytest.mark.parametrize("case", [*CASES, *RACE_CASES], ids=lambda c: c.__name__)
async def test_my_store(case, fresh_opener):
    await case(fresh_opener)
```

``fresh_opener`` must return an opener on empty tables for every case. The race cases open
several units of work at once, so the opener must give each one its own connection.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from litestar_feedback.caller import Caller
from litestar_feedback.support.models import (
    EventType,
    Issue,
    IssueAttachment,
    IssueStatus,
    Side,
)
from litestar_feedback.support.stores import DedupeConflict, NewEvent, SupportStoreOpener

type Case = Callable[[SupportStoreOpener], Awaitable[None]]

CALLER = Caller(scope_id="tenant-a", user_id="user-a", actor="customer@a.test")
OPERATOR = Caller(scope_id="tenant-a", user_id="user-op", actor="op@a.test", is_operator=True)
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _issue(
    *,
    scope_id: str = "tenant-a",
    status: IssueStatus = IssueStatus.OPEN,
    dedupe_key: str | None = None,
    at: datetime = T0,
    user_id: str | None = "user-a",
    context: dict[str, str] | None = None,
) -> Issue:
    return Issue(
        id=uuid.uuid4(),
        scope_id=scope_id,
        user_id=user_id,
        body="body",
        source="widget",
        status=status.value,
        dedupe_key=dedupe_key,
        context=context,
        created_at=at,
        updated_at=at,
    )


def _event(
    issue: Issue,
    *,
    side: Side = Side.CUSTOMER,
    event_type: EventType = EventType.COMMENT,
    actor: str = "customer@a.test",
    internal: bool = False,
    skipped: str | None = None,
    at: datetime = T0,
    touch: bool = True,
) -> NewEvent:
    return NewEvent(
        id=uuid.uuid4(),
        issue_id=issue.id,
        author_side=side.value,
        event_type=event_type.value,
        actor=actor,
        body="text",
        internal=internal,
        notify_skipped_reason=skipped,
        created_at=at,
        touch=touch,
    )


def _attachment(*, scope_id: str = "tenant-a", user_id: str | None = "user-a") -> IssueAttachment:
    return IssueAttachment(
        id=uuid.uuid4(),
        scope_id=scope_id,
        user_id=user_id,
        object_key=f"k/{uuid.uuid4()}",
        mime_type="image/png",
        size_bytes=3,
        created_at=T0,
    )


async def issue_round_trip(opener: SupportStoreOpener) -> None:
    """An added issue comes back equal. An unknown id returns None."""
    issue = _issue(context={"replay_session_id": "x"})
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        assert await store.get_issue(issue.id) == issue
        assert await store.get_issue(uuid.uuid4()) is None


async def dedupe_allows_one_live_issue(opener: SupportStoreOpener) -> None:
    """A second live issue with the same key raises. A closed one does not count."""
    closed = _issue(dedupe_key="k", status=IssueStatus.CLOSED)
    live = _issue(dedupe_key="k")
    async with opener(CALLER) as store:
        await store.add_issue(closed)
        await store.add_issue(live)
        found = await store.find_live_issue(scope_id="tenant-a", dedupe_key="k")
        assert found is not None
        assert found.id == live.id
        assert await store.find_live_issue(scope_id="tenant-b", dedupe_key="k") is None
    other_scope = _issue(scope_id="tenant-b", dedupe_key="k")
    async with opener(CALLER) as store:
        await store.add_issue(other_scope)
    try:
        async with opener(CALLER) as store:
            await store.add_issue(_issue(dedupe_key="k"))
    except DedupeConflict:
        return
    msg = "a second live issue with the same dedupe_key was accepted"
    raise AssertionError(msg)


async def events_get_sequential_seq(opener: SupportStoreOpener) -> None:
    """``seq`` counts from 1 per issue. ``touch`` moves ``updated_at``, ``touch=False`` does not."""
    a, b = _issue(), _issue()
    later = T0 + timedelta(hours=1)
    async with opener(CALLER) as store:
        await store.add_issue(a)
        await store.add_issue(b)
        first = await store.append_event(_event(a, at=later))
        second = await store.append_event(_event(a, at=later + timedelta(hours=1), touch=False))
        other = await store.append_event(_event(b))
        assert (first.seq, second.seq, other.seq) == (1, 2, 1)
        reloaded = await store.get_issue(a.id)
        assert reloaded is not None
        assert reloaded.updated_at == later


async def events_hide_internal_and_follow_seq(opener: SupportStoreOpener) -> None:
    """Internal events show only when asked. The newest event id follows ``seq``."""
    issue = _issue()
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        public = await store.append_event(_event(issue))
        note = await store.append_event(_event(issue, side=Side.OPERATOR, internal=True))
        assert [e.id for e in await store.list_events(issue.id, include_internal=False)] == [
            public.id
        ]
        both = await store.list_events(issue.id, include_internal=True)
        assert [e.id for e in both] == [public.id, note.id]
        assert await store.newest_event_id(issue.id, include_internal=False) == public.id
        assert await store.newest_event_id(issue.id, include_internal=True) == note.id
        assert await store.newest_event_id(uuid.uuid4(), include_internal=True) is None


async def list_issues_filters_and_orders(opener: SupportStoreOpener) -> None:
    """Newest ``updated_at`` first, filtered by scope and status, with paging."""
    old = _issue(at=T0)
    new = _issue(at=T0 + timedelta(days=1))
    done = _issue(at=T0 + timedelta(days=2), status=IssueStatus.RESOLVED)
    foreign = _issue(scope_id="tenant-b", at=T0 + timedelta(days=3))
    async with opener(CALLER) as store:
        for issue in (old, new, done, foreign):
            await store.add_issue(issue)
        every = await store.list_issues(scope_id=None, status=None, limit=10, offset=0)
        assert [i.id for i in every] == [foreign.id, done.id, new.id, old.id]
        mine = await store.list_issues(scope_id="tenant-a", status=None, limit=10, offset=0)
        assert [i.id for i in mine] == [done.id, new.id, old.id]
        resolved = await store.list_issues(scope_id=None, status="resolved", limit=10, offset=0)
        assert [i.id for i in resolved] == [done.id]
        page = await store.list_issues(scope_id=None, status=None, limit=2, offset=1)
        assert [i.id for i in page] == [done.id, new.id]


async def due_issues_use_both_cutoffs(opener: SupportStoreOpener) -> None:
    """Waiting issues use the first cutoff and resolved issues the second. Open ones never."""
    waiting = _issue(status=IssueStatus.WAITING_CUSTOMER, at=T0)
    resolved = _issue(status=IssueStatus.RESOLVED, at=T0)
    fresh = _issue(status=IssueStatus.WAITING_CUSTOMER, at=T0 + timedelta(days=20))
    open_issue = _issue(at=T0)
    cutoff = T0 + timedelta(days=14)
    async with opener(CALLER) as store:
        for issue in (waiting, resolved, fresh, open_issue):
            await store.add_issue(issue)
        due = await store.due_issues(scope_id=None, waiting_before=cutoff, resolved_before=cutoff)
        assert {i.id for i in due} == {waiting.id, resolved.id}
        early = T0 - timedelta(days=1)
        only_waiting = await store.due_issues(
            scope_id=None, waiting_before=cutoff, resolved_before=early
        )
        assert {i.id for i in only_waiting} == {waiting.id}
        assert (
            await store.due_issues(
                scope_id="tenant-b", waiting_before=cutoff, resolved_before=cutoff
            )
            == []
        )


async def unread_follows_newest_public_event(opener: SupportStoreOpener) -> None:
    """An issue is unread when its newest public event is the operator's."""
    replied, answered, noted = _issue(), _issue(), _issue()
    async with opener(CALLER) as store:
        for issue in (replied, answered, noted):
            await store.add_issue(issue)
        await store.append_event(_event(replied, side=Side.OPERATOR))
        await store.append_event(_event(answered, side=Side.OPERATOR))
        await store.append_event(_event(answered, side=Side.CUSTOMER))
        await store.append_event(_event(noted, side=Side.CUSTOMER))
        await store.append_event(_event(noted, side=Side.OPERATOR, internal=True))
        unread = await store.unread_issue_ids([replied.id, answered.id, noted.id])
        assert unread == {replied.id}
        assert await store.unread_issue_ids([]) == set()


async def message_times_skip_seeded_and_operators(opener: SupportStoreOpener) -> None:
    """Rate limit input: customer opened and comment events of one actor, newest after ``since``."""
    issue = _issue()
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        await store.append_event(_event(issue, at=T0 + timedelta(minutes=1)))
        await store.append_event(
            _event(issue, event_type=EventType.OPENED, at=T0 + timedelta(minutes=2))
        )
        await store.append_event(_event(issue, skipped="seeded", at=T0 + timedelta(minutes=3)))
        await store.append_event(_event(issue, side=Side.OPERATOR, at=T0 + timedelta(minutes=4)))
        await store.append_event(
            _event(issue, event_type=EventType.STATUS_CHANGE, at=T0 + timedelta(minutes=5))
        )
        await store.append_event(_event(issue, actor="other", at=T0 + timedelta(minutes=6)))
        times = await store.customer_message_times(actor="customer@a.test", since=T0)
        assert times == [T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)]
        later = await store.customer_message_times(
            actor="customer@a.test", since=T0 + timedelta(minutes=1)
        )
        assert later == [T0 + timedelta(minutes=2)]


async def claim_takes_each_upload_once(opener: SupportStoreOpener) -> None:
    """A claim needs the uploader's scope and user, and an unclaimed upload."""
    issue = _issue()
    mine, theirs, anonymous = (
        _attachment(),
        _attachment(user_id="user-b"),
        _attachment(user_id=None),
    )
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        event = await store.append_event(_event(issue))
        for row in (mine, theirs, anonymous):
            await store.add_attachment(row)
        claimed = await store.claim_attachments(
            [mine.id, theirs.id],
            scope_id="tenant-a",
            user_id="user-a",
            issue_id=issue.id,
            event_id=event.id,
        )
        assert claimed == 1
        again = await store.claim_attachments(
            [mine.id], scope_id="tenant-a", user_id="user-a", issue_id=issue.id, event_id=event.id
        )
        assert again == 0
        by_none = await store.claim_attachments(
            [anonymous.id], scope_id="tenant-a", user_id=None, issue_id=issue.id, event_id=event.id
        )
        assert by_none == 1
        rows = await store.list_attachments([event.id])
        assert {r.id for r in rows} == {mine.id, anonymous.id}
        assert all(r.issue_id == issue.id for r in rows)


async def staged_and_user_attachments(opener: SupportStoreOpener) -> None:
    """Staged means unclaimed and older than the cutoff. Deleting removes the records."""
    issue = _issue()
    stale, bound, other = _attachment(), _attachment(), _attachment(user_id="user-b")
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        event = await store.append_event(_event(issue))
        for row in (stale, bound, other):
            await store.add_attachment(row)
        await store.claim_attachments(
            [bound.id], scope_id="tenant-a", user_id="user-a", issue_id=issue.id, event_id=event.id
        )
        staged = await store.list_staged(before=T0 + timedelta(hours=1))
        assert {r.id for r in staged} == {stale.id, other.id}
        assert await store.list_staged(before=T0) == []
        mine = await store.list_user_attachments("user-a")
        assert {r.id for r in mine} == {stale.id, bound.id}
        await store.delete_attachments([stale.id, bound.id])
        assert await store.list_user_attachments("user-a") == []
        await store.delete_attachments([stale.id])


async def setters_change_one_field(opener: SupportStoreOpener) -> None:
    """Status, kind, register ref and mail outcome are stored as given."""
    issue = _issue()
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        event = await store.append_event(_event(issue))
        await store.set_status(issue.id, "resolved")
        await store.set_kind(issue.id, "bug")
        await store.set_register_ref(issue.id, "ref-1")
        sent = T0 + timedelta(minutes=5)
        await store.set_notification(event.id, notified_at=sent, skipped_reason=None)
        reloaded = await store.get_issue(issue.id)
        assert reloaded is not None
        assert (reloaded.status, reloaded.kind, reloaded.register_ref) == (
            "resolved",
            "bug",
            "ref-1",
        )
        assert reloaded.body == issue.body
        [stored] = await store.list_events(issue.id, include_internal=True)
        assert (stored.notified_at, stored.notify_skipped_reason) == (sent, None)
        await store.set_notification(event.id, notified_at=None, skipped_reason="send_failed")
        [stored] = await store.list_events(issue.id, include_internal=True)
        assert (stored.notified_at, stored.notify_skipped_reason) == (None, "send_failed")


async def unlink_user_keeps_issues(opener: SupportStoreOpener) -> None:
    """Unlinking sets ``user_id`` to None on that user's issues and touches no other."""
    mine, theirs = _issue(), _issue(user_id="user-b")
    async with opener(CALLER) as store:
        await store.add_issue(mine)
        await store.add_issue(theirs)
        await store.unlink_user("user-a")
        a = await store.get_issue(mine.id)
        b = await store.get_issue(theirs.id)
        assert a is not None
        assert b is not None
        assert (a.user_id, b.user_id) == (None, "user-b")


async def live_contexts_skip_closed(opener: SupportStoreOpener) -> None:
    """Only issues that are not closed and have a context are returned."""
    live = _issue(context={"replay_session_id": "a"})
    closed = _issue(status=IssueStatus.CLOSED, context={"replay_session_id": "b"})
    bare = _issue()
    async with opener(CALLER) as store:
        for issue in (live, closed, bare):
            await store.add_issue(issue)
        assert list(await store.live_issue_contexts()) == [{"replay_session_id": "a"}]


async def rolled_back_unit_leaves_nothing(opener: SupportStoreOpener) -> None:
    """An exception inside the block undoes every write of that unit."""
    kept, lost = _issue(), _issue()
    async with opener(CALLER) as store:
        await store.add_issue(kept)
    try:
        async with opener(CALLER) as store:
            await store.add_issue(lost)
            await store.append_event(_event(lost))
            msg = "boom"
            raise RuntimeError(msg)
    except RuntimeError:
        pass
    async with opener(CALLER) as store:
        assert await store.get_issue(kept.id) is not None
        assert await store.get_issue(lost.id) is None
        assert await store.list_events(lost.id, include_internal=True) == []


CASES: tuple[Case, ...] = (
    issue_round_trip,
    dedupe_allows_one_live_issue,
    events_get_sequential_seq,
    events_hide_internal_and_follow_seq,
    list_issues_filters_and_orders,
    due_issues_use_both_cutoffs,
    unread_follows_newest_public_event,
    message_times_skip_seeded_and_operators,
    claim_takes_each_upload_once,
    staged_and_user_attachments,
    setters_change_one_field,
    unlink_user_keeps_issues,
    live_contexts_skip_closed,
    rolled_back_unit_leaves_nothing,
)
"""Rules that one unit of work can check. Run each on an empty database."""


async def concurrent_appends_get_distinct_seq(opener: SupportStoreOpener) -> None:
    """Ten units append to one issue at once. Their ``seq`` values are 1 to 10, none repeated."""
    issue = _issue()
    async with opener(CALLER) as store:
        await store.add_issue(issue)

    async def append() -> int:
        async with opener(OPERATOR) as store:
            return (await store.append_event(_event(issue))).seq

    seqs = await asyncio.gather(*(append() for _ in range(10)))
    assert sorted(seqs) == list(range(1, 11))


async def concurrent_claims_have_one_winner(opener: SupportStoreOpener) -> None:
    """Five units claim the same upload at once. Exactly one gets it."""
    issue = _issue()
    row = _attachment()
    async with opener(CALLER) as store:
        await store.add_issue(issue)
        await store.add_attachment(row)
        events = [await store.append_event(_event(issue)) for _ in range(5)]

    async def claim(event_id: uuid.UUID) -> int:
        async with opener(CALLER) as store:
            return await store.claim_attachments(
                [row.id],
                scope_id="tenant-a",
                user_id="user-a",
                issue_id=issue.id,
                event_id=event_id,
            )

    claimed = await asyncio.gather(*(claim(e.id) for e in events))
    assert sorted(claimed) == [0, 0, 0, 0, 1]


async def concurrent_dedupe_has_one_winner(opener: SupportStoreOpener) -> None:
    """Five units add an issue with the same key at once. One succeeds, the rest conflict."""

    async def add() -> bool:
        try:
            async with opener(CALLER) as store:
                await store.add_issue(_issue(dedupe_key="same"))
        except DedupeConflict:
            return False
        return True

    results = await asyncio.gather(*(add() for _ in range(5)))
    assert results.count(True) == 1


RACE_CASES: tuple[Case, ...] = (
    concurrent_appends_get_distinct_seq,
    concurrent_claims_have_one_winner,
    concurrent_dedupe_has_one_winner,
)
"""Rules that need several units of work at once. The opener must give each its own connection."""
