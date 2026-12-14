"""What the host provides for storage: ``SupportStore``, and an in-memory one for tests.

The package ships no tables and no migrations. Implement ``SupportStore`` on your own database,
and run ``litestar_feedback.support.testing.CASES`` against your implementation.

``SupportAdapter.store`` opens one unit of work per request. Every method below runs inside it.
The unit of work commits when the block ends and rolls back when it raises. The service relies on
that rollback: it can raise ``AttachmentRejected`` after it wrote an issue and an event.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

from litestar_feedback.caller import Caller
from litestar_feedback.support.models import (
    EventType,
    Issue,
    IssueAttachment,
    IssueEvent,
    IssueStatus,
    Side,
)


class DedupeConflict(Exception):
    """``add_issue`` found a live issue with the same ``scope_id`` and ``dedupe_key``."""


@dataclass(frozen=True, slots=True, kw_only=True)
class NewEvent:
    """An event to append. The store assigns ``seq``.

    With ``touch`` true the store also sets the issue's ``updated_at`` to ``created_at``. A kind
    note passes ``touch=False``: triage must not restart the 14-day timers.
    """

    id: uuid.UUID
    issue_id: uuid.UUID
    author_side: str
    event_type: str
    actor: str
    body: str | None = None
    internal: bool = False
    notify_skipped_reason: str | None = None
    created_at: datetime
    touch: bool = True


class SupportStore(Protocol):
    """Reads and writes support records. Each method is atomic inside the unit of work."""

    async def get_issue(self, issue_id: uuid.UUID) -> Issue | None:
        """Return the issue, or None."""
        ...

    async def find_live_issue(self, *, scope_id: str, dedupe_key: str) -> Issue | None:
        """Return the issue of that scope and ``dedupe_key`` whose status is not ``closed``."""
        ...

    async def list_issues(
        self, *, scope_id: str | None, status: str | None, limit: int, offset: int
    ) -> list[Issue]:
        """List issues by ``updated_at`` newest first, then ``id``. None means every scope."""
        ...

    async def due_issues(
        self, *, scope_id: str | None, waiting_before: datetime, resolved_before: datetime
    ) -> list[Issue]:
        """Return ``waiting_customer`` issues updated at or before ``waiting_before``.

        Also return ``resolved`` issues updated at or before ``resolved_before``.
        """
        ...

    async def list_events(self, issue_id: uuid.UUID, *, include_internal: bool) -> list[IssueEvent]:
        """Return the issue's events in ``seq`` order, without internal ones unless asked."""
        ...

    async def newest_event_id(
        self, issue_id: uuid.UUID, *, include_internal: bool
    ) -> uuid.UUID | None:
        """Return the id of the event with the highest ``seq`` that the reader can see."""
        ...

    async def unread_issue_ids(self, issue_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Return the ids whose newest public event was written by the operator."""
        ...

    async def customer_message_times(self, *, actor: str, since: datetime) -> list[datetime]:
        """Return when ``actor`` last wrote a customer message, oldest first.

        Count ``opened`` and ``comment`` events by the customer side created after ``since``.
        Skip events whose ``notify_skipped_reason`` is ``seeded``.
        """
        ...

    async def list_attachments(self, event_ids: Sequence[uuid.UUID]) -> list[IssueAttachment]:
        """Return the attachments of those events, oldest ``created_at`` first."""
        ...

    async def list_staged(self, *, before: datetime) -> list[IssueAttachment]:
        """Return the attachments no event claimed that were created before ``before``."""
        ...

    async def list_user_attachments(self, user_id: str) -> list[IssueAttachment]:
        """Return every attachment that ``user_id`` uploaded."""
        ...

    async def live_issue_contexts(self) -> list[Mapping[str, Any]]:
        """Return the ``context`` of every issue that is not ``closed`` and has one."""
        ...

    async def add_issue(self, issue: Issue) -> None:
        """Insert the issue. Raise ``DedupeConflict`` when a live issue has its ``dedupe_key``."""
        ...

    async def append_event(self, event: NewEvent) -> IssueEvent:
        """Insert the event with the next ``seq`` of its issue, and return it.

        The store picks ``seq`` itself. Two concurrent appends must not get the same number.
        """
        ...

    async def set_status(self, issue_id: uuid.UUID, status: str) -> None:
        """Set the issue's status."""
        ...

    async def set_kind(self, issue_id: uuid.UUID, kind: str | None) -> None:
        """Set the issue's kind."""
        ...

    async def set_register_ref(self, issue_id: uuid.UUID, register_ref: str | None) -> None:
        """Set the issue's register reference."""
        ...

    async def set_notification(
        self, event_id: uuid.UUID, *, notified_at: datetime | None, skipped_reason: str | None
    ) -> None:
        """Set the mail outcome of an event."""
        ...

    async def add_attachment(self, attachment: IssueAttachment) -> None:
        """Insert a staged attachment."""
        ...

    async def claim_attachments(
        self,
        ids: Sequence[uuid.UUID],
        *,
        scope_id: str,
        user_id: str | None,
        issue_id: uuid.UUID,
        event_id: uuid.UUID,
    ) -> int:
        """Attach the staged uploads in ``ids`` to the event, and return how many it claimed.

        Claim an attachment only if it has that ``scope_id``, that ``user_id`` (None matches
        None) and no event yet. One statement, so two requests cannot claim the same upload.
        """
        ...

    async def delete_attachments(self, ids: Sequence[uuid.UUID]) -> None:
        """Delete the attachment records."""
        ...

    async def unlink_user(self, user_id: str) -> None:
        """Set ``user_id`` to None on every issue of that user."""
        ...


SupportStoreOpener = Callable[[Caller], AbstractAsyncContextManager[SupportStore]]
"""Open the store for one request, as a unit of work that commits on exit.

The plugin passes the ``Caller`` so the host can prepare its connection for it, for example
``SET LOCAL app.tenant_id`` for row-level security, or a connection that bypasses row-level
security when ``caller.is_operator`` is true. An exception inside the block must roll back.
"""


@dataclass(slots=True)
class InMemorySupportStore:
    """A ``SupportStore`` that keeps records in dicts. For tests and examples.

    ``open`` is a ``SupportStoreOpener``: one unit of work at a time, restored on an exception.
    It enforces the same rules as a database: one live issue per ``dedupe_key``, one ``seq`` per
    event, claims that cannot be taken twice.
    """

    issues: dict[uuid.UUID, Issue] = field(default_factory=dict[uuid.UUID, Issue])
    events: dict[uuid.UUID, IssueEvent] = field(default_factory=dict[uuid.UUID, IssueEvent])
    attachments: dict[uuid.UUID, IssueAttachment] = field(
        default_factory=dict[uuid.UUID, IssueAttachment]
    )
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @asynccontextmanager
    async def open(self, caller: Caller) -> AsyncGenerator[SupportStore]:
        """Run one unit of work. Undo its writes when the block raises."""
        async with self._lock:
            saved = (dict(self.issues), dict(self.events), dict(self.attachments))
            try:
                yield self
            except BaseException:
                self.issues, self.events, self.attachments = saved
                raise

    async def get_issue(self, issue_id: uuid.UUID) -> Issue | None:
        return self.issues.get(issue_id)

    async def find_live_issue(self, *, scope_id: str, dedupe_key: str) -> Issue | None:
        return next(
            (
                i
                for i in self.issues.values()
                if i.scope_id == scope_id
                and i.dedupe_key == dedupe_key
                and i.status != IssueStatus.CLOSED.value
            ),
            None,
        )

    async def list_issues(
        self, *, scope_id: str | None, status: str | None, limit: int, offset: int
    ) -> list[Issue]:
        rows = [
            i
            for i in self.issues.values()
            if (scope_id is None or i.scope_id == scope_id)
            and (status is None or i.status == status)
        ]
        rows.sort(key=lambda i: i.id)
        rows.sort(key=lambda i: i.updated_at, reverse=True)
        return rows[offset : offset + limit]

    async def due_issues(
        self, *, scope_id: str | None, waiting_before: datetime, resolved_before: datetime
    ) -> list[Issue]:
        return [
            i
            for i in self.issues.values()
            if (scope_id is None or i.scope_id == scope_id)
            and (
                (i.status == IssueStatus.WAITING_CUSTOMER.value and i.updated_at <= waiting_before)
                or (i.status == IssueStatus.RESOLVED.value and i.updated_at <= resolved_before)
            )
        ]

    async def list_events(self, issue_id: uuid.UUID, *, include_internal: bool) -> list[IssueEvent]:
        rows = [
            e
            for e in self.events.values()
            if e.issue_id == issue_id and (include_internal or not e.internal)
        ]
        return sorted(rows, key=lambda e: e.seq)

    async def newest_event_id(
        self, issue_id: uuid.UUID, *, include_internal: bool
    ) -> uuid.UUID | None:
        rows = await self.list_events(issue_id, include_internal=include_internal)
        return rows[-1].id if rows else None

    async def unread_issue_ids(self, issue_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        unread: set[uuid.UUID] = set()
        for issue_id in issue_ids:
            public = await self.list_events(issue_id, include_internal=False)
            if public and public[-1].author_side == Side.OPERATOR.value:
                unread.add(issue_id)
        return unread

    async def customer_message_times(self, *, actor: str, since: datetime) -> list[datetime]:
        kinds = {EventType.OPENED.value, EventType.COMMENT.value}
        times = [
            e.created_at
            for e in self.events.values()
            if e.actor == actor
            and e.author_side == Side.CUSTOMER.value
            and e.event_type in kinds
            and e.notify_skipped_reason != "seeded"
            and e.created_at > since
        ]
        return sorted(times)

    async def list_attachments(self, event_ids: Sequence[uuid.UUID]) -> list[IssueAttachment]:
        wanted = set(event_ids)
        rows = [a for a in self.attachments.values() if a.event_id in wanted]
        return sorted(rows, key=lambda a: a.created_at)

    async def list_staged(self, *, before: datetime) -> list[IssueAttachment]:
        return [
            a for a in self.attachments.values() if a.event_id is None and a.created_at < before
        ]

    async def list_user_attachments(self, user_id: str) -> list[IssueAttachment]:
        return [a for a in self.attachments.values() if a.user_id == user_id]

    async def live_issue_contexts(self) -> list[Mapping[str, Any]]:
        return [
            i.context
            for i in self.issues.values()
            if i.status != IssueStatus.CLOSED.value and i.context is not None
        ]

    async def add_issue(self, issue: Issue) -> None:
        if issue.dedupe_key is not None and (
            await self.find_live_issue(scope_id=issue.scope_id, dedupe_key=issue.dedupe_key)
        ):
            raise DedupeConflict(issue.dedupe_key)
        self.issues[issue.id] = issue

    async def append_event(self, event: NewEvent) -> IssueEvent:
        last = max((e.seq for e in self.events.values() if e.issue_id == event.issue_id), default=0)
        row = IssueEvent(
            id=event.id,
            issue_id=event.issue_id,
            seq=last + 1,
            author_side=event.author_side,
            event_type=event.event_type,
            actor=event.actor,
            body=event.body,
            internal=event.internal,
            notify_skipped_reason=event.notify_skipped_reason,
            created_at=event.created_at,
        )
        self.events[row.id] = row
        if event.touch:
            self.issues[event.issue_id] = replace(
                self.issues[event.issue_id], updated_at=event.created_at
            )
        return row

    async def set_status(self, issue_id: uuid.UUID, status: str) -> None:
        self.issues[issue_id] = replace(self.issues[issue_id], status=status)

    async def set_kind(self, issue_id: uuid.UUID, kind: str | None) -> None:
        self.issues[issue_id] = replace(self.issues[issue_id], kind=kind)

    async def set_register_ref(self, issue_id: uuid.UUID, register_ref: str | None) -> None:
        self.issues[issue_id] = replace(self.issues[issue_id], register_ref=register_ref)

    async def set_notification(
        self, event_id: uuid.UUID, *, notified_at: datetime | None, skipped_reason: str | None
    ) -> None:
        self.events[event_id] = replace(
            self.events[event_id], notified_at=notified_at, notify_skipped_reason=skipped_reason
        )

    async def add_attachment(self, attachment: IssueAttachment) -> None:
        self.attachments[attachment.id] = attachment

    async def claim_attachments(
        self,
        ids: Sequence[uuid.UUID],
        *,
        scope_id: str,
        user_id: str | None,
        issue_id: uuid.UUID,
        event_id: uuid.UUID,
    ) -> int:
        claimed = 0
        for attachment_id in ids:
            row = self.attachments.get(attachment_id)
            if (
                row is not None
                and row.scope_id == scope_id
                and row.user_id == user_id
                and row.event_id is None
            ):
                self.attachments[attachment_id] = replace(row, event_id=event_id, issue_id=issue_id)
                claimed += 1
        return claimed

    async def delete_attachments(self, ids: Sequence[uuid.UUID]) -> None:
        for attachment_id in ids:
            self.attachments.pop(attachment_id, None)

    async def unlink_user(self, user_id: str) -> None:
        for issue_id, issue in list(self.issues.items()):
            if issue.user_id == user_id:
                self.issues[issue_id] = replace(issue, user_id=None)
