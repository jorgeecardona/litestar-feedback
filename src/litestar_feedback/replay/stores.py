"""What the host provides for storage: ``ReplayStore``, and an in-memory one for tests.

The package ships no tables and no migrations. Implement ``ReplayStore`` on your own database,
and run ``litestar_feedback.replay.testing.CASES`` against your implementation.

``ReplayAdapter.store`` opens one unit of work per request. Every method below runs inside it.
The unit of work commits when the block ends and rolls back when it raises.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol

from litestar_feedback.caller import Caller
from litestar_feedback.replay.models import (
    PageClicks,
    ReplayChunk,
    ReplayClick,
    ReplaySession,
)


class DuplicateChunk(Exception):
    """``add_chunk`` found a chunk with the same ``session_id`` and ``seq``."""


class ReplayStore(Protocol):
    """Reads and writes replay records. Each method is atomic inside the unit of work."""

    async def get_session(
        self, session_id: uuid.UUID, *, lock: bool = False
    ) -> ReplaySession | None:
        """Return the session, or None.

        With ``lock`` the store keeps the row locked until the unit of work ends, so two
        ingest requests for one session run one after the other. A database does this with
        ``SELECT ... FOR UPDATE``.
        """
        ...

    async def add_session(self, session: ReplaySession) -> None:
        """Insert the session."""
        ...

    async def update_session(self, session: ReplaySession) -> None:
        """Replace the stored session with the same ``id`` by this one."""
        ...

    async def list_sessions(
        self, *, scope_id: str | None, user_id: str | None, limit: int, offset: int
    ) -> list[ReplaySession]:
        """List sessions by ``started_at`` newest first, then ``id``. None means no filter."""
        ...

    async def chunk_exists(self, session_id: uuid.UUID, seq: int) -> bool:
        """Return True when the session already has a chunk with that ``seq``."""
        ...

    async def add_chunk(self, chunk: ReplayChunk) -> None:
        """Insert the chunk. Raise ``DuplicateChunk`` when its ``session_id`` and ``seq`` exist."""
        ...

    async def add_clicks(self, clicks: Sequence[ReplayClick]) -> None:
        """Insert the clicks."""
        ...

    async def list_chunks(
        self, session_id: uuid.UUID, *, from_seq: int | None = None
    ) -> list[ReplayChunk]:
        """Return the session's chunks in ``seq`` order, from ``from_seq`` on when given."""
        ...

    async def first_chunk_ms(self, session_id: uuid.UUID) -> int | None:
        """Return the lowest ``first_ms`` of the session's chunks, or None without chunks."""
        ...

    async def last_snapshot_seq(self, session_id: uuid.UUID, *, at_or_before_ms: int) -> int | None:
        """Return the highest ``seq`` whose ``snapshot_ms`` is set and at or before the target."""
        ...

    async def click_pages(self, *, scope_id: str | None, limit: int) -> list[PageClicks]:
        """Count clicks per path and viewport bucket, most clicks first. None means every scope."""
        ...

    async def list_clicks(
        self, *, path: str, viewport_bucket: int, scope_id: str | None
    ) -> list[ReplayClick]:
        """Return the clicks of one path and bucket. None means every scope."""
        ...

    async def session_ids_before(self, cutoff: datetime) -> set[uuid.UUID]:
        """Return the ids of sessions whose ``last_event_at`` is before ``cutoff``."""
        ...

    async def session_ids_of_user(self, user_id: str) -> set[uuid.UUID]:
        """Return the ids of the sessions that belong to ``user_id``."""
        ...

    async def blob_keys(self, session_ids: Sequence[uuid.UUID]) -> list[str]:
        """Return the ``blob_key`` of every chunk that has one, for those sessions."""
        ...

    async def delete_sessions(self, session_ids: Sequence[uuid.UUID]) -> None:
        """Delete those sessions with their chunks and clicks. Do not rely on ON DELETE CASCADE."""
        ...

    async def unlink_sessions(self, session_ids: Sequence[uuid.UUID]) -> None:
        """Set ``user_id`` to None on those sessions."""
        ...


ReplayStoreOpener = Callable[[Caller], AbstractAsyncContextManager[ReplayStore]]
"""Open the store for one request, as a unit of work that commits on exit.

The plugin passes the ``Caller`` so the host can prepare its connection for it, for example
``SET LOCAL app.tenant_id`` for row-level security, or a connection that bypasses row-level
security when ``caller.is_operator`` is true. An exception inside the block must roll back.
"""


@dataclass(slots=True)
class InMemoryReplayStore:
    """A ``ReplayStore`` that keeps records in dicts. For tests and examples.

    ``open`` is a ``ReplayStoreOpener``: one unit of work at a time, restored on an exception.
    It enforces the same rules as a database: one chunk per ``seq``, deletes that remove the
    chunks and clicks of a session.
    """

    sessions: dict[uuid.UUID, ReplaySession] = field(default_factory=dict[uuid.UUID, ReplaySession])
    chunks: dict[uuid.UUID, ReplayChunk] = field(default_factory=dict[uuid.UUID, ReplayChunk])
    clicks: dict[uuid.UUID, ReplayClick] = field(default_factory=dict[uuid.UUID, ReplayClick])
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @asynccontextmanager
    async def open(self, caller: Caller) -> AsyncGenerator[ReplayStore]:
        """Run one unit of work. Undo its writes when the block raises."""
        async with self._lock:
            saved = (dict(self.sessions), dict(self.chunks), dict(self.clicks))
            try:
                yield self
            except BaseException:
                self.sessions, self.chunks, self.clicks = saved
                raise

    async def get_session(
        self,
        session_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> ReplaySession | None:
        # The unit of work already holds the only lock there is.
        return self.sessions.get(session_id)

    async def add_session(self, session: ReplaySession) -> None:
        self.sessions[session.id] = session

    async def update_session(self, session: ReplaySession) -> None:
        self.sessions[session.id] = session

    async def list_sessions(
        self, *, scope_id: str | None, user_id: str | None, limit: int, offset: int
    ) -> list[ReplaySession]:
        rows = [
            s
            for s in self.sessions.values()
            if (scope_id is None or s.scope_id == scope_id)
            and (user_id is None or s.user_id == user_id)
        ]
        rows.sort(key=lambda s: s.id)
        rows.sort(key=lambda s: s.started_at, reverse=True)
        return rows[offset : offset + limit]

    async def chunk_exists(self, session_id: uuid.UUID, seq: int) -> bool:
        return any(c.session_id == session_id and c.seq == seq for c in self.chunks.values())

    async def add_chunk(self, chunk: ReplayChunk) -> None:
        if await self.chunk_exists(chunk.session_id, chunk.seq):
            raise DuplicateChunk(f"session {chunk.session_id} already has seq {chunk.seq}")
        self.chunks[chunk.id] = chunk

    async def add_clicks(self, clicks: Sequence[ReplayClick]) -> None:
        for click in clicks:
            self.clicks[click.id] = click

    async def list_chunks(
        self, session_id: uuid.UUID, *, from_seq: int | None = None
    ) -> list[ReplayChunk]:
        rows = [
            c
            for c in self.chunks.values()
            if c.session_id == session_id and (from_seq is None or c.seq >= from_seq)
        ]
        return sorted(rows, key=lambda c: c.seq)

    async def first_chunk_ms(self, session_id: uuid.UUID) -> int | None:
        return min(
            (c.first_ms for c in self.chunks.values() if c.session_id == session_id), default=None
        )

    async def last_snapshot_seq(self, session_id: uuid.UUID, *, at_or_before_ms: int) -> int | None:
        return max(
            (
                c.seq
                for c in self.chunks.values()
                if c.session_id == session_id
                and c.snapshot_ms is not None
                and c.snapshot_ms <= at_or_before_ms
            ),
            default=None,
        )

    async def click_pages(self, *, scope_id: str | None, limit: int) -> list[PageClicks]:
        counts: dict[tuple[str, int], int] = {}
        for click in self.clicks.values():
            if scope_id is None or click.scope_id == scope_id:
                key = (click.path, click.viewport_bucket)
                counts[key] = counts.get(key, 0) + 1
        ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return [PageClicks(path=p, viewport_bucket=b, clicks=n) for (p, b), n in ordered[:limit]]

    async def list_clicks(
        self, *, path: str, viewport_bucket: int, scope_id: str | None
    ) -> list[ReplayClick]:
        return [
            c
            for c in self.clicks.values()
            if c.path == path
            and c.viewport_bucket == viewport_bucket
            and (scope_id is None or c.scope_id == scope_id)
        ]

    async def session_ids_before(self, cutoff: datetime) -> set[uuid.UUID]:
        return {s.id for s in self.sessions.values() if s.last_event_at < cutoff}

    async def session_ids_of_user(self, user_id: str) -> set[uuid.UUID]:
        return {s.id for s in self.sessions.values() if s.user_id == user_id}

    async def blob_keys(self, session_ids: Sequence[uuid.UUID]) -> list[str]:
        wanted = set(session_ids)
        return [
            c.blob_key
            for c in self.chunks.values()
            if c.session_id in wanted and c.blob_key is not None
        ]

    async def delete_sessions(self, session_ids: Sequence[uuid.UUID]) -> None:
        doomed = set(session_ids)
        self.clicks = {k: v for k, v in self.clicks.items() if v.session_id not in doomed}
        self.chunks = {k: v for k, v in self.chunks.items() if v.session_id not in doomed}
        self.sessions = {k: v for k, v in self.sessions.items() if k not in doomed}

    async def unlink_sessions(self, session_ids: Sequence[uuid.UUID]) -> None:
        for session_id in session_ids:
            session = self.sessions.get(session_id)
            if session is not None:
                self.sessions[session_id] = replace(session, user_id=None)
