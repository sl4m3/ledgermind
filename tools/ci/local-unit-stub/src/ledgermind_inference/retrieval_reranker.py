"""CI-only stub: reranking names needed at import time only."""

from __future__ import annotations

import re

from ._stub import Stub, stub_callable

TOKEN_RE = re.compile(r"\w+")
MODEL_ID = "ci-stub"
MODEL_REVISION = "ci-stub"

ApiReranker = Stub
QwenLocalReranker = Stub
QwenWorkerReranker = Stub
Reranker = Stub
RerankView = Stub

_worker_main = stub_callable
adaptive_k_cutoff = stub_callable
candidate_document = stub_callable
fuse_view_scores = stub_callable
pack_items = stub_callable
pack_items_with_dependencies = stub_callable
rank_items = stub_callable
rank_items_with_scores = stub_callable
rank_items_with_views = stub_callable
render_injection = stub_callable
render_item = stub_callable

__all__ = [
    "MODEL_ID",
    "MODEL_REVISION",
    "TOKEN_RE",
    "ApiReranker",
    "QwenLocalReranker",
    "QwenWorkerReranker",
    "RerankView",
    "Reranker",
    "_worker_main",
    "adaptive_k_cutoff",
    "candidate_document",
    "fuse_view_scores",
    "pack_items",
    "pack_items_with_dependencies",
    "rank_items",
    "rank_items_with_scores",
    "rank_items_with_views",
    "render_injection",
    "render_item",
]
