"""The replay records: ``ReplaySession``, ``ReplayChunk``, ``ReplayClick`` and ``PageClicks``.

They are frozen dataclasses. The package has no tables: your ``ReplayStore`` reads and writes
them on your own database. ``ReplayService`` never changes a record. It builds a changed copy
and hands it to the store.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplaySession:
    """One recording: one page load of the app, with an id the browser picks.

    ``byte_count`` is the JSON size of every stored chunk, so the session cap needs no sum.
    ``current_path`` and ``viewport_w`` carry the page state from one chunk to the next, for
    click extraction. ``active_ms`` adds up gaps of 60 s or less between user inputs.
    """

    id: uuid.UUID
    scope_id: str
    user_id: str | None = None
    started_at: datetime
    last_event_at: datetime
    entry_url: str | None = None
    user_agent: str | None = None
    current_path: str | None = None
    viewport_w: int | None = None
    viewport_h: int | None = None
    event_count: int
    chunk_count: int
    byte_count: int
    active_ms: int
    last_input_ms: int | None = None
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplayChunk:
    """One batch of rrweb events, numbered by the browser with ``seq``.

    Exactly one of ``events`` (kept by the store) and ``blob_key`` (kept in a ``ChunkStore``)
    is set. ``first_ms``, ``last_ms`` and ``snapshot_ms`` are rrweb timestamps. Playback from an
    offset starts at the last chunk whose ``snapshot_ms`` is at or before the target.
    """

    id: uuid.UUID
    session_id: uuid.UUID
    scope_id: str
    seq: int
    first_ms: int
    last_ms: int
    snapshot_ms: int | None = None
    event_count: int
    byte_size: int
    events: list[dict[str, Any]] | None = None
    blob_key: str | None = None
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplayClick:
    """One click, kept for heatmaps. Deleted with its session."""

    id: uuid.UUID
    session_id: uuid.UUID
    scope_id: str
    path: str
    viewport_bucket: int
    x_ratio: float
    y_px: int
    at: datetime


@dataclass(frozen=True, slots=True)
class PageClicks:
    """How many clicks one page path and viewport bucket have."""

    path: str
    viewport_bucket: int
    clicks: int
