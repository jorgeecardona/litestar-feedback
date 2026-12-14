"""A small app wired with ``ReplayPlugin``, and optionally ``SupportPlugin`` next to it.

With both, the replay prune keeps every recording a live support issue points to, through
``referenced_replay_sessions``. Sign-in is the ``X-User`` header from ``examples.support_app``.

```bash
uv run litestar --app examples.replay_app:app run
```
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from litestar import Litestar, Request
from litestar.plugins import PluginProtocol

from examples.support_app import caller_from_header
from litestar_feedback.caller import Caller
from litestar_feedback.replay import InMemoryReplayStore, ReplayAdapter, ReplayConfig, ReplayPlugin
from litestar_feedback.support import (
    InMemorySupportStore,
    SupportAdapter,
    SupportConfig,
    SupportPlugin,
    referenced_replay_sessions,
)


@dataclass
class MemoryChunkStore:
    """A ``ChunkStore`` that keeps chunk bodies in a dict."""

    blobs: dict[str, bytes] = field(default_factory=dict[str, bytes])

    async def put(self, *, key: str, data: bytes) -> None:
        """Keep ``data`` under ``key``."""
        self.blobs[key] = data

    async def get(self, *, key: str) -> bytes:
        """Return the bytes under ``key``."""
        return self.blobs[key]

    async def delete(self, *, key: str) -> None:
        """Forget ``key``."""
        self.blobs.pop(key, None)


async def consent_from_header(caller: Caller, request: Request[Any, Any, Any]) -> bool:
    """Treat ``X-Replay-Consent: no`` as a refusal. A product reads its consent record."""
    return request.headers.get("x-replay-consent", "yes") != "no"


def make_app(
    *,
    config: ReplayConfig | None = None,
    chunk_store: MemoryChunkStore | None = None,
    with_support: bool = False,
) -> Litestar:
    """Build the app on in-memory stores. A product passes stores on its own database."""
    replay_store = InMemoryReplayStore()
    support_store = InMemorySupportStore()

    async def protected_sessions() -> set[uuid.UUID]:
        # Replay does not know the support store, so the host closes over its own.
        return await referenced_replay_sessions(support_store)

    replay = ReplayPlugin(
        adapter=ReplayAdapter(
            caller=caller_from_header,
            store=replay_store.open,
            chunk_store=chunk_store,
            consent=consent_from_header,
            protected_sessions=protected_sessions if with_support else None,
        ),
        config=config or ReplayConfig(),
    )
    plugins: list[PluginProtocol] = [replay]
    if with_support:
        support = SupportAdapter(caller=caller_from_header, store=support_store.open)
        plugins.append(SupportPlugin(adapter=support, config=SupportConfig(rate_limit_count=0)))
    return Litestar(plugins=plugins)


app = make_app(with_support=True)
