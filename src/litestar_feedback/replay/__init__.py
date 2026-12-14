"""Session replay for Litestar: chunked rrweb ingest, playback from an offset, click heatmaps.

The browser recorder is not part of this package. See the README for the ingest API.
"""

from litestar_feedback.caller import Caller, CallerResolver
from litestar_feedback.replay.adapter import (
    ChunkStore,
    ConsentCheck,
    ProtectedSessions,
    ReplayAdapter,
    ReplayConfig,
)
from litestar_feedback.replay.models import PageClicks, ReplayChunk, ReplayClick, ReplaySession
from litestar_feedback.replay.plugin import ReplayPlugin
from litestar_feedback.replay.service import (
    Heatmap,
    HeatmapCell,
    HeatmapPage,
    Playback,
    PruneResult,
    ReplayService,
)
from litestar_feedback.replay.stores import (
    DuplicateChunk,
    InMemoryReplayStore,
    ReplayStore,
    ReplayStoreOpener,
)

__all__ = [
    "Caller",
    "CallerResolver",
    "ChunkStore",
    "ConsentCheck",
    "DuplicateChunk",
    "Heatmap",
    "HeatmapCell",
    "HeatmapPage",
    "InMemoryReplayStore",
    "PageClicks",
    "Playback",
    "ProtectedSessions",
    "PruneResult",
    "ReplayAdapter",
    "ReplayChunk",
    "ReplayClick",
    "ReplayConfig",
    "ReplayPlugin",
    "ReplayService",
    "ReplaySession",
    "ReplayStore",
    "ReplayStoreOpener",
]
