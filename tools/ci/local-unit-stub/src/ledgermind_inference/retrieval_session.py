"""CI-only stub: retrieval-session helpers (no context assembly is done)."""

from __future__ import annotations

from ._stub import Stub, stub_callable

CANDIDATE_POOL_LIMIT = 32

QueryAspect = Stub

chunk_context_for_embedding = stub_callable
compose_rerank_query = stub_callable
load_recent_session_context = stub_callable
merge_candidate_pools = stub_callable
merge_candidate_pools_adaptive = stub_callable
merge_candidate_pools_quota = stub_callable
merge_injection_legends = stub_callable
split_query_aspects = stub_callable

__all__ = [
    "CANDIDATE_POOL_LIMIT",
    "QueryAspect",
    "chunk_context_for_embedding",
    "compose_rerank_query",
    "load_recent_session_context",
    "merge_candidate_pools",
    "merge_candidate_pools_adaptive",
    "merge_candidate_pools_quota",
    "merge_injection_legends",
    "split_query_aspects",
]
