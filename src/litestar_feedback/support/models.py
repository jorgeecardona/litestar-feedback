"""The support records: ``Issue``, ``IssueEvent`` and ``IssueAttachment``.

They are frozen dataclasses. The package has no tables: your ``SupportStore`` reads and writes
them on your own database. ``SupportService`` never changes a record. It calls a store method,
and a later read returns the new record.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class IssueStatus(StrEnum):
    """Where an issue is in its life. See ``ALLOWED_TRANSITIONS`` in ``service``."""

    OPEN = "open"
    WAITING_CUSTOMER = "waiting_customer"
    RESOLVED = "resolved"
    CLOSED = "closed"


class IssueKind(StrEnum):
    """What the issue is about. The operator sets it after triage; the widget may leave it empty."""

    BUG = "bug"
    FEATURE_REQUEST = "feature_request"
    QUESTION = "question"
    IDEA = "idea"


class Side(StrEnum):
    """Who wrote an event."""

    CUSTOMER = "customer"
    OPERATOR = "operator"


class EventType(StrEnum):
    """What an event records."""

    OPENED = "opened"
    COMMENT = "comment"
    STATUS_CHANGE = "status_change"


@dataclass(frozen=True, slots=True, kw_only=True)
class Issue:
    """One customer issue: the header of a thread.

    Never write ``status`` directly. ``SupportService.set_status`` checks the transition and
    writes the ``status_change`` event. ``scope_id`` and ``user_id`` are text so that UUID and
    integer keys both fit. ``follows_id`` is the closed issue this one continues.
    """

    id: uuid.UUID
    scope_id: str
    user_id: str | None = None
    kind: str | None = None
    title: str | None = None
    body: str
    source: str
    status: str
    context: Mapping[str, Any] | None = None
    dedupe_key: str | None = None
    register_ref: str | None = None
    follows_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class IssueEvent:
    """One item in a thread: the opening message, a comment, or a status change.

    ``seq`` numbers the events of one issue from 1. It orders the thread even when two events
    share a timestamp, and ``last_seen_event_id`` checks compare against the highest ``seq``.

    ``internal`` events are operator notes. Customer routes never return them.
    """

    id: uuid.UUID
    issue_id: uuid.UUID
    seq: int
    author_side: str
    event_type: str
    actor: str
    body: str | None = None
    internal: bool = False
    notified_at: datetime | None = None
    notify_skipped_reason: str | None = None
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class IssueAttachment:
    """An uploaded image, staged until an event claims it.

    The bytes live in the host's object store under ``object_key``. ``event_id`` is None while
    the upload is staged. ``scope_id`` and ``user_id`` record the uploader, so only they can
    attach it.
    """

    id: uuid.UUID
    scope_id: str
    user_id: str | None = None
    issue_id: uuid.UUID | None = None
    event_id: uuid.UUID | None = None
    object_key: str
    mime_type: str
    size_bytes: int
    created_at: datetime
