<h1 align="center">litestar-feedback</h1>

<p align="center"><strong>Add a customer support inbox and session replay to a Litestar app, on a database you control.</strong></p>

<p align="center">
  <a href="https://pypi.org/project/litestar-feedback/"><img alt="PyPI" src="https://img.shields.io/pypi/v/litestar-feedback?style=flat-square"></a>
  <a href="https://pypi.org/project/litestar-feedback/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/litestar-feedback?style=flat-square"></a>
  <a href="https://gitlab.com/cardona-oss/litestar-feedback/-/pipelines"><img alt="Pipeline" src="https://img.shields.io/gitlab/pipeline-status/cardona-oss%2Flitestar-feedback?branch=main&style=flat-square"></a>
  <a href="https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
</p>

<p align="center">
  <a href="https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/README.md#support-inbox">Support inbox</a> ·
  <a href="https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/README.md#session-replay">Session replay</a> ·
  <a href="https://gitlab.com/cardona-oss/litestar-feedback/-/tree/main/examples">Examples</a> ·
  <a href="https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/CHANGELOG.md">Changelog</a>
</p>

---

## Overview

`SupportPlugin` stores customer issues with a reply thread and gives operators an inbox.
`ReplayPlugin` stores rrweb recordings, returns them for playback from a chosen moment, and
builds click heatmaps. Each plugin works alone.

Use it when you want a support inbox or session replay that lives in your own database and
runs inside your own API, not as an external service.

The package has no tables and no migrations. You implement one protocol, `SupportStore` or
`ReplayStore`, on your own tables. Your own Alembic keeps them.

Status: alpha.

## Install

```bash
pip install litestar-feedback
```

Replay needs no extra dependency. The `replay` extra exists and is empty.

Requires Python 3.12+ and Litestar 2.23+. It does not import SQLAlchemy.

## Quickstart

Add `SupportPlugin` to a Litestar app. This example keeps issues in memory, so it runs as it
is. A real app passes a store on its own database (see [Your store](#your-store)):

```python
from litestar import Litestar
from litestar.testing import TestClient

from litestar_feedback.support import (
    Caller,
    InMemorySupportStore,
    SupportAdapter,
    SupportConfig,
    SupportPlugin,
)

memory = InMemorySupportStore()


async def caller(request):  # replace with your sign-in
    return Caller(scope_id="tenant-1", user_id="user-1", actor="user@example.com")


app = Litestar(
    plugins=[
        SupportPlugin(
            adapter=SupportAdapter(caller=caller, store=memory.open),
            config=SupportConfig(path="/v1"),
        )
    ],
)

with TestClient(app) as client:
    created = client.post("/v1/issues", json={"body": "The export button does nothing."})
    print(created.status_code, created.json()["status"])
```

```text
201 open
```

A longer version with attachments and a mailer is
[examples/support_app.py](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/examples/support_app.py).

## Support inbox

`SupportPlugin` adds routes under `/issues` and `/admin/issues`. It reads and writes the records
`Issue`, `IssueEvent` and `IssueAttachment` through your `SupportStore`.

### Wire it

1. Write a function that turns a request into a `Caller`.
2. Write a function that opens your store for that caller.
3. Add the plugin.

```python
from contextlib import asynccontextmanager

from litestar import Litestar, Request
from litestar.exceptions import NotAuthorizedException

from litestar_feedback.support import Caller, SupportAdapter, SupportConfig, SupportPlugin

from myapp.support_store import PostgresSupportStore, sessions  # your own store, see below


async def caller(request: Request) -> Caller:
    user = request.user  # however your app signs users in
    if user is None:
        raise NotAuthorizedException()
    return Caller(
        scope_id=str(user.tenant_id),
        user_id=str(user.id),
        actor=user.email,
        is_operator=user.is_staff,
    )


@asynccontextmanager
async def open_store(caller: Caller):
    async with sessions.begin() as session:  # one transaction per request
        if not caller.is_operator:
            await session.execute(set_tenant(caller.scope_id))  # row-level security
        yield PostgresSupportStore(session)


app = Litestar(
    plugins=[
        SupportPlugin(
            adapter=SupportAdapter(caller=caller, store=open_store),
            config=SupportConfig(path="/v1"),
        )
    ]
)
```

A runnable version is [examples/support_app.py](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/examples/support_app.py).

### Rules

- Statuses `open`, `waiting_customer`, `resolved`, `closed`. A move not allowed is 409.
- `closed` is final. A customer comment on a closed issue opens a new issue whose `follows_id` is
  the closed one. The answer is the new issue's first event, so its `issue_id` is the new issue.
  An operator comment on a closed issue is 409 with `code: "issue_closed"`.
- A customer comment reopens a `waiting_customer` or `resolved` issue.
- A `waiting_customer` or `resolved` issue moves on after 14 days with no activity.
- Internal notes (`internal: true`) never reach customer routes, and never make a customer's
  `last_seen_event_id` stale.
- The operator sets `kind` after triage. The change is written as an internal note.
- A public operator reply calls your mailer after the transaction commits. A rolled back reply
  sends no mail. The event records `notified_at` or the reason it was skipped (`pending` until
  the mailer answers).
- Customer messages are rate limited per actor (20 per hour by default). Over the limit is 429.
- Images are uploaded first, then attached by id. No store configured means 503.
- An error from these rules (404, 409, 422, 429, 503) has `status_code`, `detail` and a stable
  `code`, for example `issue_closed` or `stale_thread`. Litestar's own 400, 401 and 403 have no
  `code`.

### Adapter

| Field | Type | What it does |
|---|---|---|
| `caller` | `async (Request) -> Caller` | Who is calling. Raise `NotAuthorizedException` for nobody. |
| `store` | `(Caller) -> async context manager of SupportStore` | One unit of work per request. Commit on exit, roll back on error. Set row-level security here. |
| `mailer` | `Mailer` or None | `async send_reply(ReplyNotice) -> bool`. False means the customer has no address. |
| `storage` | `AttachmentStore` or None | `async put`, `delete`, `presign_get`. None makes uploads return 503. |

`Caller` has `scope_id: str`, `user_id: str | None`, `actor: str`, `is_operator: bool`. The ids
are strings so UUID and integer keys fit the same columns.

`SupportConfig` holds `path`, the two timers, the rate limit, upload limits, `system_actor`,
`list_limit` and `clock`. Defaults: 14 days for each timer, 20 messages per hour, 4 MiB per
upload.

### Routes

| Method | Path | Who |
|---|---|---|
| POST | `/issues` | customer |
| GET | `/issues` | customer |
| GET | `/issues/{id}` | customer |
| POST | `/issues/{id}/comments` | customer |
| POST | `/issues/{id}/resolve` | customer |
| POST | `/issue-attachments` | customer |
| GET | `/admin/issues` | operator |
| GET | `/admin/issues/{id}` | operator |
| POST | `/admin/issues/{id}/comments` | operator |
| POST | `/admin/issues/{id}/status` | operator |
| POST | `/admin/issues/{id}/kind` | operator |

### Your store

`SupportStore` is a protocol with 22 methods, each one query or one write. The service
holds the rules (status moves, timers, rate limit). The store only reads and writes records.
The methods and their rules are in the docstrings of
[stores.py](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/src/litestar_feedback/support/stores.py).

Four rules the service relies on:

- The unit of work rolls back when the block raises. The service can raise after it wrote.
- `append_event` assigns `seq` itself. Two concurrent appends must not share a number.
- `add_issue` raises `DedupeConflict` for a second live issue with the same `dedupe_key`.
- `claim_attachments` claims in one statement, so two requests cannot claim the same upload.

Check your store with the shipped cases. They take an opener on empty tables:

```python
import pytest

from litestar_feedback.support.testing import CASES, RACE_CASES


@pytest.mark.parametrize("case", [*CASES, *RACE_CASES], ids=lambda c: c.__name__)
async def test_my_store(case, empty_opener):
    await case(empty_opener)
```

The race cases open several units of work at once, so each one needs its own connection.

Your tables, your migrations. For a SQLAlchemy starting point, read the 0.2.2 release of this
package: `litestar_feedback/support/service.py` holds the queries, and `models.py` the columns.

### Jobs to schedule

The plugin applies timers when an issue is read. A scheduler can also apply them. Build a
`SupportService` on a store and call the method:

```python
from litestar_feedback.support import SupportConfig, SupportService

config = SupportConfig(path="/v1")  # the same config the plugin got


async def sweep() -> int:
    async with open_store(system_caller) as store:  # system_caller is an operator Caller
        service = SupportService(store=store, config=config, storage=storage)
        return await service.sweep_timers()
```

`storage` is your `AttachmentStore`. `reap_staged` and `forget_user` delete files from it.

- `sweep_timers()`: apply due timers to every issue.
- `reap_staged()`: delete uploads no message claimed within 24 hours.
- `forget_user(user_id)`: delete a user's screenshots and unlink their issues.
- `import_issue(...)`: insert a historical issue with `notify_skipped_reason='seeded'`.

### Contract test

The package ships a black-box contract test of the support routes as a pytest plugin.

1. Define five fixtures in `tests/conftest.py`: `client`, `customer_headers`,
   `operator_headers`, `other_tenant_headers`, `seeded_issue`.
2. Add `tests/test_support_contract.py`:

```python
from litestar_feedback.support.contract import SupportContract


class TestSupportContract(SupportContract):
    pass
```

Set the rate limit high in the app under test. Every contract test posts as one customer.

## Session replay

`ReplayPlugin` stores rrweb events in chunks, one recording per page load. The browser recorder
is not part of this package: run rrweb in the browser and post its events to the ingest route.

- A session id belongs to the first caller that writes to it. Another scope or user gets 409.
- A repeated `seq` is ignored (`"action": "exists"`), so the browser can retry safely.
- Caps: 1 MiB per chunk, 5,000 events per chunk, 20 MiB per session. Over a cap is 413.
- Playback with `offset_ms` loads from the last full snapshot before that moment.
- Clicks are kept per page path and viewport width bucket, for heatmaps.
- `prune` deletes old recordings. `delete_user` deletes a user's recordings.
- Recordings in the adapter's `protected_sessions` survive both.

### Ingest API

`POST /replay/ingest`, signed in as the user being recorded:

```json
{
  "session_id": "7c0e4b7e-2f1a-4c55-9a51-0d6c1f3f6a10",
  "seq": 0,
  "events": [{"type": 4, "timestamp": 1767225600000, "data": {"href": "https://app.example/orders", "width": 1280, "height": 800}}],
  "entry_url": "https://app.example/orders",
  "viewport_w": 1280,
  "viewport_h": 800
}
```

1. Pick a new `session_id` (UUID) on every page load.
2. Buffer rrweb events. Send them every 10 seconds or 400 events, with `seq` counting from 0.
3. On 5xx, retry the same body. On 4xx, drop the batch.
4. To link a support issue, put `replay_session_id` and `replay_offset_ms` (milliseconds since
   the first event) in the issue's `context`.

The answer is `{"action": "appended" | "exists", "event_count": n}`. 403 means no consent.

### Wire it

```python
from litestar_feedback.replay import ReplayAdapter, ReplayConfig, ReplayPlugin
from litestar_feedback.support import referenced_replay_sessions


async def live_issue_sessions() -> set[UUID]:
    """Sessions that live support issues point to. Replay does not know the support store."""
    async with open_support_store(system_caller) as store:
        return await referenced_replay_sessions(store)


replay = ReplayPlugin(
    adapter=ReplayAdapter(
        caller=caller,  # same function as for SupportPlugin
        store=open_replay_store,  # your ReplayStore, see "Your store" below
        consent=has_analytics_consent,  # async (Caller, Request) -> bool
        protected_sessions=live_issue_sessions,  # only if SupportPlugin is installed
    ),
    config=ReplayConfig(path="/v1", retention_days=30),
)
app = Litestar(plugins=[replay])
```

Run the jobs from your scheduler. `system_caller` is an operator `Caller`:

```python
result = await replay.prune(system_caller)  # PruneResult(candidates, deleted, protected)
deleted = await replay.delete_user(system_caller, str(user.id))
```

A runnable version is [examples/replay_app.py](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/examples/replay_app.py).

### Adapter

| Field | Type | What it does |
|---|---|---|
| `caller` | `async (Request) -> Caller` | Who is calling. Operators can play back and see heatmaps. |
| `store` | `(Caller) -> async context manager of ReplayStore` | One unit of work per request. |
| `chunk_store` | `ChunkStore` or None | `async put`, `get`, `delete`. None keeps chunk bodies in your `ReplayStore`. |
| `consent` | `async (Caller, Request) -> bool` or None | False answers 403 and stores nothing. |
| `protected_sessions` | `async () -> set[UUID]` or None | Recordings that prune and user deletion keep. |

`ReplayConfig` holds `path`, `retention_days` (`prune` deletes recordings whose last event is older; 0 keeps all), the three caps, `viewport_buckets` (default `0, 640, 1024, 1440`),
the heatmap grid size, `list_limit` and `clock`.

### Routes

| Method | Path | Who |
|---|---|---|
| POST | `/replay/ingest` | the recorded user |
| GET | `/admin/replay/sessions` | operator |
| GET | `/admin/replay/sessions/{id}?offset_ms=` | operator |
| DELETE | `/admin/replay/sessions/{id}` | operator |
| GET | `/admin/replay/heatmaps` | operator |
| GET | `/admin/replay/heatmap?path=&viewport_bucket=` | operator |

A heatmap is a grid: 20 columns across the viewport width, rows of 50 pixels. Click `y` is in
viewport pixels, not page pixels: rrweb reports clicks relative to the viewport.

### Your store

`ReplayStore` is a protocol in
[replay/stores.py](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/src/litestar_feedback/replay/stores.py).
It has the same shape as `SupportStore`: one unit of work per request, one query or write per
method. `add_chunk` raises `DuplicateChunk` for a repeated `(session_id, seq)`.
`litestar_feedback.replay.testing.CASES` checks your implementation, and `InMemoryReplayStore`
is there for tests.

## Why litestar-feedback

A hosted support or replay service keeps customer messages and recordings on its servers. This
library runs inside your API and writes to your own database. Attachments go to the object store
you pass, and reply notices go through the mailer you pass.

Use a hosted service when you want a ready inbox UI. This library has routes and store protocols,
and no UI.

## Key features

- `SupportPlugin`: customer support inbox with reply thread, rate limiting, image attachments
  and 14-day timers (`waiting_customer` becomes `resolved`, `resolved` becomes `closed`).
- `ReplayPlugin`: rrweb session replay and click heatmaps, stored as chunks in your database.
- Both plugins read and write through a store protocol that you implement. No tables, no migrations, no SQLAlchemy dependency, no external service.
- Contract test for the support routes: inherit `SupportContract` and add five fixtures.
- `InMemorySupportStore`, `InMemoryReplayStore` and shipped store cases (`testing.CASES`).
- Each plugin works without the other.

## Limits

- No prebuilt inbox or replay viewer UI.
- Status is alpha: the API can change between releases.
- For high recording volume, pass a `ChunkStore` (your wrapper around S3 or another blob store)
  so your tables hold only keys.
- You write the store. Expect about 300 lines of queries for the support inbox on SQLAlchemy.
- Tenant separation is a `scope_id` filter in the customer routes. Operator routes read across
  all scopes. Row-level security is optional: you add the policies and set the tenant in
  `store`.

## Links

- Repository: <https://gitlab.com/cardona-oss/litestar-feedback>
- PyPI: <https://pypi.org/project/litestar-feedback/>
- Examples: [examples/](https://gitlab.com/cardona-oss/litestar-feedback/-/tree/main/examples)
- Changelog: [CHANGELOG.md](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/CHANGELOG.md)

## Contributing

```bash
uv sync
make install-hooks
```

Then `make check` runs lint, format-check, typecheck and tests (the tests run against the
example apps in `examples/`).

## License

MIT © Jorge Cardona. See [LICENSE](https://gitlab.com/cardona-oss/litestar-feedback/-/blob/main/LICENSE).
