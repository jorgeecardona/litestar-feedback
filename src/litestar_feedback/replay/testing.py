"""Conformance cases for a ``ReplayStore``.

Run every case of ``CASES`` against your own store. Each case gets an empty store, and the store
must behave as the cases say. A case raises ``AssertionError`` when it does not.

```python
import pytest

from litestar_feedback.replay.testing import CASES


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_store(case):
    async with open_empty_store() as store:  # your unit of work, on an empty database
        await case(store)
```
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from litestar_feedback.replay.models import ReplayChunk, ReplayClick, ReplaySession
from litestar_feedback.replay.stores import DuplicateChunk, ReplayStore

type Case = Callable[[ReplayStore], Awaitable[None]]
"""One check. It receives a store with nothing in it."""

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _check(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _session(
    *, scope_id: str = "scope-a", user_id: str | None = "user-a", started_at: datetime = T0
) -> ReplaySession:
    return ReplaySession(
        id=uuid.uuid4(),
        scope_id=scope_id,
        user_id=user_id,
        started_at=started_at,
        last_event_at=started_at,
        event_count=0,
        chunk_count=0,
        byte_count=0,
        active_ms=0,
        created_at=started_at,
    )


def _chunk(
    session: ReplaySession,
    seq: int,
    *,
    first_ms: int = 0,
    snapshot_ms: int | None = None,
    blob_key: str | None = None,
) -> ReplayChunk:
    return ReplayChunk(
        id=uuid.uuid4(),
        session_id=session.id,
        scope_id=session.scope_id,
        seq=seq,
        first_ms=first_ms,
        last_ms=first_ms + 10,
        snapshot_ms=snapshot_ms,
        event_count=1,
        byte_size=10,
        events=None if blob_key else [{"type": 4, "timestamp": first_ms}],
        blob_key=blob_key,
        created_at=T0,
    )


def _click(session: ReplaySession, *, path: str = "/", bucket: int = 1024) -> ReplayClick:
    return ReplayClick(
        id=uuid.uuid4(),
        session_id=session.id,
        scope_id=session.scope_id,
        path=path,
        viewport_bucket=bucket,
        x_ratio=0.5,
        y_px=10,
        at=T0,
    )


async def session_round_trip(store: ReplayStore) -> None:
    """A session is stored, read back, and replaced as a whole."""
    session = _session()
    _check(await store.get_session(session.id) is None, "an unknown session is None")
    await store.add_session(session)
    _check(await store.get_session(session.id) == session, "the stored session reads back")
    changed = replace(session, event_count=5, last_input_ms=99)
    await store.update_session(changed)
    _check(await store.get_session(session.id, lock=True) == changed, "update replaces the session")


async def chunk_seq_is_unique(store: ReplayStore) -> None:
    """A second chunk with the same session and seq is refused with ``DuplicateChunk``."""
    session = _session()
    await store.add_session(session)
    _check(not await store.chunk_exists(session.id, 0), "no chunk yet")
    await store.add_chunk(_chunk(session, 0))
    _check(await store.chunk_exists(session.id, 0), "the chunk exists")
    try:
        await store.add_chunk(_chunk(session, 0))
    except DuplicateChunk:
        return
    raise AssertionError("a repeated seq must raise DuplicateChunk")


async def chunks_come_back_in_seq_order(store: ReplayStore) -> None:
    """``list_chunks`` orders by ``seq`` and starts at ``from_seq`` when given."""
    session = _session()
    await store.add_session(session)
    for seq in (2, 0, 1):
        await store.add_chunk(_chunk(session, seq, first_ms=seq * 100))
    _check([c.seq for c in await store.list_chunks(session.id)] == [0, 1, 2], "seq order")
    _check(
        [c.seq for c in await store.list_chunks(session.id, from_seq=1)] == [1, 2],
        "from_seq is inclusive",
    )
    _check(await store.first_chunk_ms(session.id) == 0, "first_chunk_ms is the lowest")
    _check(await store.first_chunk_ms(uuid.uuid4()) is None, "no chunks gives None")


async def snapshot_lookup(store: ReplayStore) -> None:
    """``last_snapshot_seq`` returns the highest seq with a snapshot at or before the target."""
    session = _session()
    await store.add_session(session)
    await store.add_chunk(_chunk(session, 0, first_ms=0, snapshot_ms=1))
    await store.add_chunk(_chunk(session, 1, first_ms=100))
    await store.add_chunk(_chunk(session, 2, first_ms=200, snapshot_ms=201))
    _check(await store.last_snapshot_seq(session.id, at_or_before_ms=150) == 0, "before the 2nd")
    _check(await store.last_snapshot_seq(session.id, at_or_before_ms=201) == 2, "at the 2nd")
    _check(await store.last_snapshot_seq(session.id, at_or_before_ms=0) is None, "before all")


async def click_counts_and_filters(store: ReplayStore) -> None:
    """Clicks are counted per path and bucket, and filtered by scope."""
    a, b = _session(scope_id="scope-a"), _session(scope_id="scope-b")
    await store.add_session(a)
    await store.add_session(b)
    await store.add_clicks([_click(a), _click(a), _click(b), _click(a, path="/other", bucket=0)])
    pages = await store.click_pages(scope_id=None, limit=10)
    _check(
        (pages[0].path, pages[0].viewport_bucket, pages[0].clicks) == ("/", 1024, 3),
        "the most clicked page is first",
    )
    only_a = await store.click_pages(scope_id="scope-a", limit=10)
    _check({(p.path, p.clicks) for p in only_a} == {("/", 2), ("/other", 1)}, "scope filter")
    _check(len(await store.click_pages(scope_id=None, limit=1)) == 1, "limit applies")
    clicks = await store.list_clicks(path="/", viewport_bucket=1024, scope_id="scope-b")
    _check(len(clicks) == 1, "list_clicks filters by path, bucket and scope")


async def sessions_list_newest_first(store: ReplayStore) -> None:
    """``list_sessions`` orders by ``started_at`` newest first, filters and pages."""
    old = _session(started_at=T0)
    new = _session(started_at=T0 + timedelta(days=1), scope_id="scope-b", user_id="user-b")
    await store.add_session(old)
    await store.add_session(new)
    listed = await store.list_sessions(scope_id=None, user_id=None, limit=10, offset=0)
    _check([s.id for s in listed] == [new.id, old.id], "newest first")
    only_b = await store.list_sessions(scope_id="scope-b", user_id=None, limit=10, offset=0)
    _check([s.id for s in only_b] == [new.id], "scope filter")
    by_user = await store.list_sessions(scope_id=None, user_id="user-a", limit=10, offset=0)
    _check([s.id for s in by_user] == [old.id], "user filter")
    page = await store.list_sessions(scope_id=None, user_id=None, limit=1, offset=1)
    _check([s.id for s in page] == [old.id], "offset and limit")


async def age_and_user_queries(store: ReplayStore) -> None:
    """``session_ids_before`` is strictly before the cutoff; users are found by id."""
    old = _session(started_at=T0)
    new = _session(started_at=T0 + timedelta(days=10), user_id="user-b")
    await store.add_session(old)
    await store.add_session(new)
    cutoff = T0 + timedelta(days=10)
    _check(await store.session_ids_before(cutoff) == {old.id}, "strictly before the cutoff")
    _check(await store.session_ids_of_user("user-b") == {new.id}, "sessions of one user")
    _check(await store.session_ids_of_user("nobody") == set(), "unknown user")


async def delete_and_unlink(store: ReplayStore) -> None:
    """``delete_sessions`` removes chunks and clicks too; ``unlink_sessions`` clears the user."""
    gone, kept = _session(), _session()
    await store.add_session(gone)
    await store.add_session(kept)
    await store.add_chunk(_chunk(gone, 0, blob_key="blob/a"))
    await store.add_chunk(_chunk(kept, 0, blob_key="blob/b"))
    await store.add_clicks([_click(gone), _click(kept)])
    _check(await store.blob_keys([gone.id]) == ["blob/a"], "blob keys of one session")
    await store.delete_sessions([gone.id])
    _check(await store.get_session(gone.id) is None, "the session is deleted")
    _check(await store.list_chunks(gone.id) == [], "its chunks are deleted")
    _check(await store.blob_keys([gone.id]) == [], "its blob keys are gone")
    pages = await store.click_pages(scope_id=None, limit=10)
    _check(sum(p.clicks for p in pages) == 1, "its clicks are deleted, the other stays")
    await store.unlink_sessions([kept.id])
    survivor = await store.get_session(kept.id)
    _check(survivor is not None and survivor.user_id is None, "unlink clears user_id")
    _check(len(await store.list_chunks(kept.id)) == 1, "unlink keeps the chunks")


CASES: tuple[Case, ...] = (
    session_round_trip,
    chunk_seq_is_unique,
    chunks_come_back_in_seq_order,
    snapshot_lookup,
    click_counts_and_filters,
    sessions_list_newest_first,
    age_and_user_queries,
    delete_and_unlink,
)
"""Every conformance case, in the order they are documented."""
