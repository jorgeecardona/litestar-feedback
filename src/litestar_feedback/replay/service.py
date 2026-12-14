"""Replay rules: ingest with caps, playback from an offset, heatmaps, prune, user deletion.

``ReplayService`` works on one ``ReplayStore``, inside the unit of work that
``ReplayAdapter.store`` opened. It never commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import msgspec

from litestar_feedback.caller import Caller
from litestar_feedback.replay import events as rr
from litestar_feedback.replay.adapter import ChunkStore, ProtectedSessions, ReplayConfig
from litestar_feedback.replay.models import ReplayChunk, ReplayClick, ReplaySession
from litestar_feedback.replay.stores import ReplayStore


class ReplayError(Exception):
    """Base class of the errors the routes turn into HTTP responses."""


class SessionNotFound(ReplayError):
    """No session with that id for this caller (HTTP 404)."""


class SessionOwnedElsewhere(ReplayError):
    """The session id belongs to another scope or user (HTTP 409)."""


class TooLarge(ReplayError):
    """A chunk or session is over its cap (HTTP 413)."""


class BadChunk(ReplayError):
    """The events are not valid rrweb events (HTTP 422)."""


@dataclass(frozen=True, slots=True)
class Chunk:
    """One ingest request."""

    session_id: uuid.UUID
    seq: int
    events: Sequence[dict[str, Any]]
    entry_url: str | None = None
    viewport_w: int | None = None
    viewport_h: int | None = None
    user_agent: str | None = None


@dataclass(frozen=True, slots=True)
class IngestResult:
    """``appended`` stored the chunk. ``exists`` means this ``seq`` was already stored."""

    action: Literal["appended", "exists"]
    event_count: int


@dataclass(frozen=True, slots=True)
class Playback:
    """Events to load into an rrweb player, and where to seek.

    ``seek_to_ms`` is an rrweb timestamp, or None to play from the start.
    """

    session: ReplaySession
    events: list[dict[str, Any]]
    seek_to_ms: int | None


@dataclass(frozen=True, slots=True)
class HeatmapCell:
    """Clicks in one grid cell. ``column`` counts across the width, ``row`` down in pixels."""

    column: int
    row: int
    clicks: int


@dataclass(frozen=True, slots=True)
class Heatmap:
    """Clicks on one page path and viewport bucket, on a grid normalised to the width.

    A cell spans ``1 / columns`` of the viewport width and ``row_px`` pixels of height.
    """

    path: str
    viewport_bucket: int
    columns: int
    row_px: int
    total_clicks: int
    cells: list[HeatmapCell]


@dataclass(frozen=True, slots=True)
class HeatmapPage:
    """A page path and bucket that has clicks."""

    path: str
    viewport_bucket: int
    clicks: int


@dataclass(frozen=True, slots=True)
class PruneResult:
    """What ``prune`` found and did."""

    candidates: int
    deleted: int
    protected: int


_DELETE_BATCH = 500


def _ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


@dataclass(frozen=True, slots=True)
class ReplayService:
    """Reads and writes the replay records through one store."""

    store: ReplayStore
    config: ReplayConfig
    chunk_store: ChunkStore | None = None

    async def ingest(self, caller: Caller, chunk: Chunk) -> IngestResult:
        """Store one chunk.

        The first chunk of a session id creates the session for the caller. A later chunk
        from another scope or user is refused, so nobody can write into someone else's
        recording. A repeated ``seq`` stores nothing and returns ``exists``.
        """
        if not chunk.events:
            raise BadChunk("events is empty")
        if len(chunk.events) > self.config.max_chunk_events:
            raise TooLarge(f"a chunk may hold at most {self.config.max_chunk_events} events")
        try:
            rr.validate(chunk.events)
        except rr.InvalidEvent as exc:
            raise BadChunk(str(exc)) from exc
        body = msgspec.json.encode(chunk.events)
        if len(body) > self.config.max_chunk_bytes:
            raise TooLarge(f"a chunk may be at most {self.config.max_chunk_bytes} bytes")

        row = await self._session_for(caller, chunk)
        if await self.store.chunk_exists(row.id, chunk.seq):
            return IngestResult(action="exists", event_count=0)
        cap = self.config.max_session_bytes
        if cap > 0 and row.byte_count + len(body) > cap:
            raise TooLarge("this recording reached its size cap")

        facts = rr.facts(chunk.events, rr.PageState(row.current_path, row.viewport_w))
        blob_key: str | None = None
        if self.chunk_store is not None:
            blob_key = f"replay/{row.scope_id}/{row.id}/{chunk.seq}.json"
            await self.chunk_store.put(key=blob_key, data=body)
        now = self.config.clock()
        await self.store.add_chunk(
            ReplayChunk(
                id=uuid.uuid4(),
                session_id=row.id,
                scope_id=row.scope_id,
                seq=chunk.seq,
                first_ms=facts.first_ms,
                last_ms=facts.last_ms,
                snapshot_ms=facts.snapshot_ms,
                event_count=len(chunk.events),
                byte_size=len(body),
                events=None if blob_key else list(chunk.events),
                blob_key=blob_key,
                created_at=now,
            )
        )
        await self.store.add_clicks(
            [
                ReplayClick(
                    id=uuid.uuid4(),
                    session_id=row.id,
                    scope_id=row.scope_id,
                    path=click.path[:500],
                    viewport_bucket=self.config.bucket(click.viewport_w),
                    x_ratio=click.x_ratio,
                    y_px=click.y_px,
                    at=_ms_to_dt(click.at_ms),
                )
                for click in facts.clicks
            ]
        )
        await self.store.update_session(
            replace(
                row,
                active_ms=row.active_ms
                + rr.active_ms(facts.input_ms, previous_input_ms=row.last_input_ms),
                last_input_ms=(
                    max(row.last_input_ms or 0, facts.input_ms[-1])
                    if facts.input_ms
                    else row.last_input_ms
                ),
                event_count=row.event_count + len(chunk.events),
                chunk_count=row.chunk_count + 1,
                byte_count=row.byte_count + len(body),
                last_event_at=max(row.last_event_at, _ms_to_dt(facts.last_ms)),
                started_at=min(row.started_at, _ms_to_dt(facts.first_ms)),
                current_path=facts.end_state.path[:500] if facts.end_state.path else None,
                viewport_w=facts.end_state.viewport_w,
            )
        )
        return IngestResult(action="appended", event_count=len(chunk.events))

    async def _session_for(self, caller: Caller, chunk: Chunk) -> ReplaySession:
        row = await self.store.get_session(chunk.session_id, lock=True)
        if row is not None:
            if row.scope_id != caller.scope_id or row.user_id != caller.user_id:
                raise SessionOwnedElsewhere("this session id belongs to another user")
            return row
        now = self.config.clock()
        first = min(int(e["timestamp"]) for e in chunk.events)
        row = ReplaySession(
            id=chunk.session_id,
            scope_id=caller.scope_id,
            user_id=caller.user_id,
            started_at=_ms_to_dt(first),
            last_event_at=_ms_to_dt(first),
            entry_url=chunk.entry_url[:500] if chunk.entry_url else None,
            user_agent=chunk.user_agent[:500] if chunk.user_agent else None,
            current_path=rr.path_of(chunk.entry_url)[:500] if chunk.entry_url else None,
            viewport_w=chunk.viewport_w,
            viewport_h=chunk.viewport_h,
            event_count=0,
            chunk_count=0,
            byte_count=0,
            active_ms=0,
            last_input_ms=None,
            created_at=now,
        )
        await self.store.add_session(row)
        return row

    # -- reads ---------------------------------------------------------------------------

    async def list_sessions(
        self,
        *,
        scope_id: str | None = None,
        user_id: str | None = None,
        limit: int,
        offset: int = 0,
    ) -> list[ReplaySession]:
        """List sessions, newest first, optionally for one scope or user."""
        return await self.store.list_sessions(
            scope_id=scope_id, user_id=user_id, limit=limit, offset=offset
        )

    async def playback(self, session_id: uuid.UUID, *, offset_ms: int | None = None) -> Playback:
        """Return the events to play, starting near ``offset_ms`` after the session start.

        With an offset, loading starts at the last chunk with a full snapshot at or before
        the target, so the player rebuilds the page and seeks to the target.
        """
        row = await self.store.get_session(session_id)
        if row is None:
            raise SessionNotFound(f"replay session {session_id} not found")
        target: int | None = None
        start_seq: int | None = None
        if offset_ms is not None:
            first = await self.store.first_chunk_ms(row.id)
            if first is not None:
                target = first + max(0, offset_ms)
                start_seq = await self.store.last_snapshot_seq(row.id, at_or_before_ms=target)
        chunks = await self.store.list_chunks(row.id, from_seq=start_seq)
        events: list[dict[str, Any]] = []
        for chunk in chunks:
            events.extend(await self._events_of(chunk))
        if target is not None:
            events = [dict(e) for e in rr.play_from(events, target)]
        return Playback(session=row, events=events, seek_to_ms=target)

    async def _events_of(self, chunk: ReplayChunk) -> list[dict[str, Any]]:
        if chunk.events is not None:
            return chunk.events
        if chunk.blob_key is None or self.chunk_store is None:
            return []
        raw = await self.chunk_store.get(key=chunk.blob_key)
        return msgspec.json.decode(raw, type=list[dict[str, Any]])

    async def heatmap_pages(self, *, scope_id: str | None = None) -> list[HeatmapPage]:
        """List page paths and buckets that have clicks, most clicked first."""
        pages = await self.store.click_pages(scope_id=scope_id, limit=500)
        return [
            HeatmapPage(path=p.path, viewport_bucket=p.viewport_bucket, clicks=p.clicks)
            for p in pages
        ]

    async def heatmap(
        self, *, path: str, viewport_bucket: int, scope_id: str | None = None
    ) -> Heatmap:
        """Aggregate clicks on one path and bucket into the grid."""
        columns, row_px = self.config.heatmap_columns, self.config.heatmap_row_px
        counts: dict[tuple[int, int], int] = {}
        total = 0
        for click in await self.store.list_clicks(
            path=path, viewport_bucket=viewport_bucket, scope_id=scope_id
        ):
            cell = (min(columns - 1, int(click.x_ratio * columns)), click.y_px // row_px)
            counts[cell] = counts.get(cell, 0) + 1
            total += 1
        cells = [HeatmapCell(column=c, row=r, clicks=n) for (c, r), n in sorted(counts.items())]
        return Heatmap(
            path=path,
            viewport_bucket=viewport_bucket,
            columns=columns,
            row_px=row_px,
            total_clicks=total,
            cells=cells,
        )

    # -- deletion ------------------------------------------------------------------------

    async def delete_session(self, session_id: uuid.UUID) -> bool:
        """Delete one session with its chunks, blobs and clicks. Return False when missing."""
        if await self.store.get_session(session_id) is None:
            return False
        await self._delete([session_id])
        return True

    async def prune(
        self, *, retention_days: int, protected: ProtectedSessions | None = None
    ) -> PruneResult:
        """Delete sessions whose last event is older than ``retention_days``.

        Sessions in ``protected`` stay. ``retention_days <= 0`` deletes nothing.
        """
        if retention_days <= 0:
            return PruneResult(candidates=0, deleted=0, protected=0)
        cutoff = self.config.clock() - timedelta(days=retention_days)
        old = await self.store.session_ids_before(cutoff)
        keep = (await protected()) & old if protected and old else set[uuid.UUID]()
        doomed = sorted(old - keep)
        await self._delete(doomed)
        return PruneResult(candidates=len(old), deleted=len(doomed), protected=len(keep))

    async def delete_user(self, user_id: str, *, protected: ProtectedSessions | None = None) -> int:
        """Delete a user's sessions. Protected ones stay with ``user_id`` set to None.

        Return how many were deleted. Call it when the product deletes the user.
        """
        ids = await self.store.session_ids_of_user(user_id)
        keep = (await protected()) & ids if protected and ids else set[uuid.UUID]()
        doomed = sorted(ids - keep)
        await self._delete(doomed)
        if keep:
            await self.store.unlink_sessions(sorted(keep))
        return len(doomed)

    async def _delete(self, session_ids: Sequence[uuid.UUID]) -> None:
        for start in range(0, len(session_ids), _DELETE_BATCH):
            await self._delete_batch(session_ids[start : start + _DELETE_BATCH])

    async def _delete_batch(self, session_ids: Sequence[uuid.UUID]) -> None:
        if self.chunk_store is not None:
            for key in await self.store.blob_keys(session_ids):
                await self.chunk_store.delete(key=key)
        await self.store.delete_sessions(session_ids)
