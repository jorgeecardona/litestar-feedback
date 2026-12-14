# AGENTS.md

Guidance for agents working in this repo. Humans: read README.md.

## Overview

`litestar-feedback` ships Litestar plugins. Each plugin lives in its own subpackage and never
imports another plugin:

- `src/litestar_feedback/support/`: `SupportPlugin`, the customer support inbox. Records `Issue`,
  `IssueEvent`, `IssueAttachment`; routes under `/issues` and `/admin/issues`. The host
  implements `SupportStore` (`stores.py`) on its own tables.
- `src/litestar_feedback/replay/`: `ReplayPlugin`, rrweb session replay and click heatmaps.
  `events.py` holds the pure rrweb parsing.
- `src/litestar_feedback/caller.py`: shared by both plugins.

## Build

1. Install moon and uv, pinned in `.prototools`:

   ```bash
   proto install
   ```

2. Install the dependencies:

   ```bash
   uv sync
   ```

3. Install the git hooks, once after cloning:

   ```bash
   make install-hooks
   ```

## Test

```bash
make check
```

- The suite runs the shipped contract (`support/contract.py`) against `examples/support_app.py`,
  and the store cases (`support/testing.py`, `replay/testing.py`) against the in-memory stores.
- Replay tests run against `examples/replay_app.py`. Plugin jobs (`prune`, `delete_user`) run
  through `client.blocking_portal.call(...)`, on the app's event loop.
- Rule tests use `FakeClock` from `tests/conftest.py` to move time. Never sleep.
- Litestar deprecation warnings are errors (`filterwarnings` in `pyproject.toml`).

## Release

- CI runs one job: `moon run :ci`, or `moon run :release` on `main`.
- `:release` publishes to PyPI through OIDC Trusted Publishing when `RELEASE_ENABLED=1` and
  `__version__` is not on PyPI yet.

## Style

- ruff, line length 100. pyright strict on `src`, `tests`, `examples`.
- Frozen dataclasses for data. msgspec structs for HTTP bodies.
- No SQLAlchemy in `src`. The package ships protocols and in-memory stores, never tables or
  migrations (Jorge, 2026-12-13). The host writes its own store.
- Route parameters use explicit markers (`FromPath`, `JSONBody`, `NamedDependency`).
- Plugins subclass `litestar.plugins.InitPlugin`.

## Gotchas

- `IssueEvent.seq` orders a thread. Never order by `created_at`: two events can share it. The
  store assigns `seq`, so two concurrent appends never share one.
- Status moves only through `SupportService.set_status` or `comment`.
- Records are frozen. After a write, read the record again. `SupportService.thread` does.
- A store method is atomic and the unit of work rolls back on an exception. The service relies
  on it: `AttachmentRejected` is raised after the issue and event were written.
- `last_seen_event_id` is compared with the newest event the caller's side can see. Customers
  never see internal notes, so those are skipped for them.
- Reply mail goes out after the commit: `SupportService` queues notices in `outbox`, and the
  route calls `SupportRuntime.deliver` after its store block. Never call the mailer inside a
  unit of work.
- `updated_at` drives the 14-day timers. An event that is not activity (the kind note) passes
  `touch=False` to `_append`.
- `scope_id` and `user_id` are text so integer keys fit. Hosts pass `str(id)`.
- Replay never imports support. Support hands its replay references over through
  `ReplayAdapter.protected_sessions`.
- A change to a `SupportStore` or `ReplayStore` method changes `testing.CASES` too. Hosts run
  those cases against their own store.

## Do not

- Add `Co-Authored-By` lines to commits.
- Change the CI/CD variable `RELEASE_ENABLED` without Jorge's instruction. It is `1` today, so a
  push to `main` with a new `__version__` publishes to PyPI. Unset, `scripts/release` publishes
  nothing.
