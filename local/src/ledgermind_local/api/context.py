"""Public ContextView endpoint backed directly by the Core gateway."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from ledgermind_inference.retrieval_session import (
    CANDIDATE_POOL_LIMIT,
    QueryAspect,
    chunk_context_for_embedding,
    compose_rerank_query,
    load_recent_session_context,
    merge_candidate_pools,
    merge_candidate_pools_adaptive,
    merge_candidate_pools_quota,
    merge_injection_legends,
    split_query_aspects,
)
from ledgermind_protocol.object_facet import ValueSemanticSafety
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from ledgermind_local.config import RetrievalConfig
from ledgermind_local.core_gateway import (
    DomainRejectedError,
    RecordRetrievalOutcomeCommand,
    RetrieveContextCommand,
    RetrieveContextResult,
    TransientCoreError,
)
from ledgermind_local.inference.retrieval_reranker import (
    ApiReranker,
    Reranker,
    RerankView,
    pack_items_with_dependencies,
    rank_items_with_scores,
    rank_items_with_views,
)

from .http import build_request_id, error_payload, validate_json_request_headers

logger = logging.getLogger(__name__)


class ContextGateway(Protocol):
    """Core context boundary used by the public retrieval route."""

    def retrieve_context(
        self, request: RetrieveContextCommand
    ) -> RetrieveContextResult: ...

    def record_retrieval_outcome(
        self, command: RecordRetrievalOutcomeCommand
    ) -> None: ...


class QueryEmbedder(Protocol):
    def embed_query(self, memory_space_id: str, query: str) -> Sequence[float]: ...


class ContextRetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2, 4, 5] = 2
    memory_space_id: str = Field(min_length=1, max_length=200)
    query: str = Field(min_length=1, max_length=20_000)
    query_context: str | None = Field(default=None, min_length=1, max_length=4_000)
    request_time: str | None = Field(default=None, min_length=1, max_length=64)
    limit: int = Field(default=5, ge=1, le=50)
    query_embedding: list[float] | None = Field(
        default=None, min_length=1, max_length=8_192
    )
    object_query_embedding: list[float] | None = Field(
        default=None, min_length=1, max_length=8_192
    )
    embedding_model_id: str | None = Field(default=None, min_length=1, max_length=200)
    embedding_model_version: str | None = Field(
        default=None, min_length=1, max_length=200
    )
    project_id: str | None = Field(default=None, min_length=1, max_length=500)
    repository_id: str | None = Field(default=None, min_length=1, max_length=500)
    task_id: str | None = Field(default=None, min_length=1, max_length=500)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=500)
    query_language: str | None = Field(default=None, min_length=1, max_length=32)
    target_id: str | None = Field(default=None, min_length=1, max_length=200)
    target_alias: str | None = Field(default=None, min_length=1, max_length=200)
    related_object_ids: list[str] | None = None
    visible_value_ids: list[str] = Field(default_factory=list, max_length=4096)
    requested_facets: list[str] | None = None
    explanation_level: Literal["compact", "none"] = "compact"


class InjectionEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=200)
    retrieval_request_id: str = Field(min_length=1, max_length=200)
    memory_space_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=500)
    stage: Literal[
        "hook_returned_assumed_visible",
        "hook_returned_turn_scoped",
    ]
    value_ids: list[str] = Field(default_factory=list, max_length=100)


class ContextItemResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value_id: str
    primary_object_id: str
    object_name: str
    target_id: str | None = None
    target_name: str | None = None
    target_breadcrumb: list[str] = Field(default_factory=list, max_length=16)
    facet: str
    content: str
    scope_text: str | None = None
    content_language: str | None = None
    conditions: list[dict[str, str]] = Field(default_factory=list)
    relevance: float = Field(ge=0.0, le=1.0)
    last_observed_at: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    explanation: dict[str, object]
    semantic_safety: ValueSemanticSafety | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    requires_revalidation: StrictBool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_semantic_safety(self) -> ContextItemResponse:
        if (
            self.semantic_safety is not None
            and self.requires_revalidation
            != self.semantic_safety.requires_revalidation()
        ):
            raise ValueError(
                "requires_revalidation must match explicit safety metadata"
            )
        if self.semantic_safety is None and self.requires_revalidation is not None:
            raise ValueError("requires_revalidation needs explicit safety metadata")
        return self


class MemoryInjectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["facet_legend", "semantic_units"]
    semantic_contract_version: Literal["memory_semantics"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    text: str = Field(max_length=65_536)
    legend: list[str] = Field(default_factory=list, max_length=14)
    item_count: int = Field(ge=0, le=100)
    omitted_item_ids: list[str] = Field(
        default_factory=list, max_length=100, exclude_if=lambda value: not value
    )


class ContextViewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2, 4, 5] = 2
    items: list[ContextItemResponse]
    retrieval_request_id: str
    delivered_value_ids: list[str] = Field(default_factory=list)
    memory_injection: MemoryInjectionResponse | None = None
    selection_diagnostics: dict[str, object] | None = None

    @model_validator(mode="after")
    def validate_semantic_delivery(self) -> ContextViewResponse:
        if self.schema_version in {4, 5}:
            if any(item.semantic_safety is None for item in self.items):
                raise ValueError(
                    "semantic context requires safety metadata for every value"
                )
            if (
                self.memory_injection is None
                or self.memory_injection.format != "semantic_units"
                or self.memory_injection.semantic_contract_version != "memory_semantics"
            ):
                raise ValueError(
                    "semantic context requires its current memory injection"
                )
        return self


def create_context_router(
    require_token: Callable[..., str],
    context_gateway: ContextGateway | None,
    *,
    max_body_bytes: int,
    query_embedder: QueryEmbedder | None = None,
    reranker: Reranker | None = None,
    reranker_config: object | None = None,
    session_context_database_path: str | Path | None = None,
    retrieval_config: RetrievalConfig | None = None,
) -> APIRouter:
    retrieval_settings = retrieval_config or RetrievalConfig()
    router = APIRouter()

    @router.post("/context/injection-events", status_code=202)
    def injection_event(
        payload: InjectionEventRequest,
        request: Request,
        _token: str = Depends(require_token),
    ) -> dict[str, str]:
        validate_json_request_headers(request.headers, max_bytes=max_body_bytes)
        # This receipt has no mutation of Core knowledge or visibility state.
        # Replaying an event_id is therefore safe across restarts.
        logger.info(
            "host injection event stage=%s event_id=%s count=%d",
            payload.stage,
            payload.event_id,
            len(payload.value_ids),
        )
        return {"status": "accepted", "event_id": payload.event_id}

    @router.post("/context/retrieve", response_model=ContextViewResponse)
    def retrieve_context(
        payload: ContextRetrieveRequest,
        request: Request,
        response: Response,
        _token: str = Depends(require_token),
    ) -> ContextViewResponse:
        validate_json_request_headers(request.headers, max_bytes=max_body_bytes)
        if context_gateway is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=error_payload("core_unavailable", "Core gateway is unavailable"),
            )
        request_id = build_request_id(request.headers)
        response.headers["X-Request-ID"] = request_id
        effective_query = (
            payload.query
            if not payload.query_context
            else (
                f"{payload.query}\n\nCurrent task context supplied by host:\n{payload.query_context}"
            )
        )
        if len(effective_query) > 20_000:
            raise HTTPException(
                status_code=422, detail="query and task context exceed 20000 characters"
            )
        try:
            embedding_model_id = payload.embedding_model_id or "retrieval-embedder"
            embedding_model_version = payload.embedding_model_version or "1"

            def embed_query_fields(
                text: str,
            ) -> tuple[list[float], list[float] | None, str, str]:
                if query_embedder is None:
                    if payload.query_context or text != effective_query:
                        raise HTTPException(
                            status_code=422,
                            detail="task context requires server-side query embedding",
                        )
                    if payload.query_embedding is None:
                        raise TransientCoreError("embedding profile is unavailable")
                    return (
                        [float(component) for component in payload.query_embedding],
                        (
                            [
                                float(component)
                                for component in payload.object_query_embedding
                            ]
                            if payload.object_query_embedding is not None
                            else None
                        ),
                        embedding_model_id,
                        embedding_model_version,
                    )
                embed_with_metadata = getattr(
                    query_embedder, "embed_query_with_metadata", None
                )
                if callable(embed_with_metadata):
                    embedded, model_id, model_version = embed_with_metadata(
                        payload.memory_space_id, text
                    )
                    value_embedding = [float(component) for component in embedded]
                else:
                    value_embedding = [
                        float(component)
                        for component in query_embedder.embed_query(
                            payload.memory_space_id, text
                        )
                    ]
                    model_id, model_version = (
                        embedding_model_id,
                        embedding_model_version,
                    )
                object_embedding: list[float] | None = None
                embed_object_with_metadata = getattr(
                    query_embedder, "embed_object_query_with_metadata", None
                )
                if callable(embed_object_with_metadata):
                    object_embedded, object_model_id, object_model_version = (
                        embed_object_with_metadata(payload.memory_space_id, text)
                    )
                    if (object_model_id, object_model_version) != (
                        model_id,
                        model_version,
                    ):
                        raise TransientCoreError(
                            "value and object query embedding identities disagree"
                        )
                    object_embedding = [
                        float(component) for component in object_embedded
                    ]
                return value_embedding, object_embedding, model_id, model_version

            aspects: list[QueryAspect] = []
            if (
                reranker is not None
                and query_embedder is not None
                and retrieval_settings.multi_aspect_quota
            ):
                try:
                    aspects = split_query_aspects(
                        effective_query,
                        max_aspects=retrieval_settings.multi_aspect_max_aspects,
                    )
                except (TypeError, ValueError):
                    aspects = []
            aspect_embeddings: list[
                tuple[list[float], list[float] | None, str, str] | None
            ] = [None] * len(aspects)
            batch_embedding: (
                tuple[Sequence[float], Sequence[float] | None, str, str] | None
            ) = None
            if aspects and query_embedder is not None:
                embed_batch = getattr(
                    query_embedder, "embed_query_batch_with_metadata", None
                )
                if callable(embed_batch):
                    try:
                        batch = embed_batch(
                            payload.memory_space_id,
                            [
                                effective_query,
                                *(aspect.fragment for aspect in aspects),
                            ],
                        )
                    except (
                        HTTPException,
                        RuntimeError,
                        TransientCoreError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        logger.warning(
                            "query embedding batch skipped: %s",
                            type(exc).__name__,
                        )
                        batch = None
                    if batch is not None and len(batch) == 1 + len(aspects):
                        batch_embedding = batch[0]
                        aspect_embeddings = [
                            (
                                [float(component) for component in value],
                                (
                                    [float(component) for component in object_value]
                                    if object_value is not None
                                    else None
                                ),
                                model_id,
                                model_version,
                            )
                            for value, object_value, model_id, model_version in batch[
                                1:
                            ]
                        ]
            if batch_embedding is not None:
                (
                    query_embedding,
                    object_query_embedding,
                    embedding_model_id,
                    embedding_model_version,
                ) = batch_embedding
                query_embedding = [float(component) for component in query_embedding]
                object_query_embedding = (
                    [float(component) for component in object_query_embedding]
                    if object_query_embedding is not None
                    else None
                )
            else:
                (
                    query_embedding,
                    object_query_embedding,
                    embedding_model_id,
                    embedding_model_version,
                ) = embed_query_fields(effective_query)
            retrieve = getattr(context_gateway, "retrieve_context", None)
            if not callable(retrieve):
                raise TransientCoreError("Core retrieval is unavailable")

            requested_candidate_policy = (
                getattr(reranker_config, "candidate_policy", "semantic")
                if reranker is not None
                else "formula"
            )
            if requested_candidate_policy not in {"formula", "semantic"}:
                raise ValueError("candidate_policy must be formula or semantic")
            # Schema 2/3 do not admit the additive field. Keep the wire exact
            # and let Core run formula in that legacy mode.
            candidate_policy = (
                requested_candidate_policy
                if payload.schema_version in {4, 5}
                else "formula"
            )
            selection_mode = (
                "formula_topk_no_reranker"
                if reranker is None
                else "semantic_top32_reranked"
                if candidate_policy == "semantic"
                else "formula_top32_reranked"
            )

            def retrieve_command(
                *,
                text: str,
                value_embedding: Sequence[float],
                object_embedding: Sequence[float] | None,
                model_id: str,
                model_version: str,
                command_request_id: str,
                candidate_limit: int | None = None,
            ) -> Any:
                return retrieve(
                    RetrieveContextCommand(
                        request_id=command_request_id,
                        memory_space_id=payload.memory_space_id,
                        query_text=text,
                        query_embedding=tuple(value_embedding),
                        object_query_embedding=(
                            tuple(object_embedding)
                            if object_embedding is not None
                            else None
                        ),
                        embedding_model_id=model_id,
                        embedding_model_version=model_version,
                        request_time=payload.request_time,
                        # The public caller limit remains the old safety cap in
                        # Core-only mode. Reranking requires the Core-admitted pool.
                        # Aspect retrievals request only the slots the quota can use.
                        limit=(
                            candidate_limit
                            if candidate_limit is not None
                            else CANDIDATE_POOL_LIMIT
                            if reranker is not None
                            else payload.limit
                        ),
                        project_id=payload.project_id,
                        repository_id=payload.repository_id,
                        task_id=payload.task_id,
                        conversation_id=payload.conversation_id,
                        query_language=payload.query_language,
                        target_id=payload.target_id,
                        target_alias=payload.target_alias,
                        related_object_ids=tuple(payload.related_object_ids or ()),
                        visible_value_ids=tuple(payload.visible_value_ids),
                        requested_facets=tuple(payload.requested_facets or ()),
                        explanation_level=(
                            "compact"
                            if reranker is not None
                            else payload.explanation_level
                        ),
                        semantic_delivery=payload.schema_version in {4, 5},
                        scoped_dependencies=payload.schema_version == 5,
                        candidate_policy=candidate_policy,
                    )
                )

            result = retrieve_command(
                text=effective_query,
                value_embedding=query_embedding,
                object_embedding=object_query_embedding,
                model_id=embedding_model_id,
                model_version=embedding_model_version,
                command_request_id=request_id,
            )
            response_payload = _context_response(result.payload)
            core_diagnostics = (result.payload.get("retrieval_diagnostics") or {}).get(
                "pipeline"
            ) or {}
            suppressed_visible_count = int(
                core_diagnostics.get("suppressed_visible_count", 0)
            )
            response_payload["selection_diagnostics"] = {
                "stage": "service_selected",
                "suppressed_visible_count": suppressed_visible_count,
                "candidate_policy": candidate_policy,
                "selection_mode": selection_mode,
            }
            core_items = response_payload["items"]
            primary_core_scores: dict[str, float] = {
                str(item["value_id"]): float(item["relevance"])
                for item in core_items
                if isinstance(item, Mapping)
                and item.get("value_id")
                and isinstance(item.get("relevance"), (int, float))
                and not isinstance(item.get("relevance"), bool)
            }
            aspect_views: list[RerankView] = []
            aspect_query_count = 0
            aspect_candidate_count = 0
            if (
                reranker is not None
                and query_embedder is not None
                and retrieval_settings.multi_aspect_quota
                and core_items
                and aspects
            ):
                aspect_pools: list[list[dict[str, Any]]] = []
                aspect_core_scores: dict[int, dict[str, float]] = {}
                aspect_injections: list[Mapping[str, Any]] = []
                for index, aspect in enumerate(aspects):
                    try:
                        precomputed = aspect_embeddings[index]
                        if precomputed is not None:
                            (
                                aspect_value_embedding,
                                aspect_object_embedding,
                                aspect_model_id,
                                aspect_model_version,
                            ) = precomputed
                        else:
                            (
                                aspect_value_embedding,
                                aspect_object_embedding,
                                aspect_model_id,
                                aspect_model_version,
                            ) = embed_query_fields(aspect.fragment)
                        aspect_result = retrieve_command(
                            text=aspect.fragment,
                            value_embedding=aspect_value_embedding,
                            object_embedding=aspect_object_embedding,
                            model_id=aspect_model_id,
                            model_version=aspect_model_version,
                            command_request_id=f"{request_id}:aspect:{index}",
                            candidate_limit=max(
                                1,
                                retrieval_settings.multi_aspect_aspect_slots,
                            ),
                        )
                        aspect_payload = _context_response(aspect_result.payload)
                    except (
                        DomainRejectedError,
                        HTTPException,
                        RuntimeError,
                        TransientCoreError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        logger.warning(
                            "multi-aspect retrieval skipped: %s",
                            type(exc).__name__,
                        )
                        continue
                    aspect_query_count += 1
                    aspect_items = aspect_payload.get("items")
                    if isinstance(aspect_items, list) and aspect_items:
                        copied_aspect_items = [
                            dict(item)
                            for item in aspect_items
                            if isinstance(item, Mapping)
                        ]
                        aspect_pools.append(copied_aspect_items)
                        aspect_core_scores[index] = {
                            str(item["value_id"]): float(item["relevance"])
                            for item in copied_aspect_items
                            if item.get("value_id")
                            and isinstance(item.get("relevance"), (int, float))
                            and not isinstance(item.get("relevance"), bool)
                        }
                    aspect_injection = aspect_payload.get("memory_injection")
                    if isinstance(aspect_injection, Mapping):
                        aspect_injections.append(aspect_injection)
                if aspect_pools:
                    primary_ids = {str(item["value_id"]) for item in core_items}
                    core_items = merge_candidate_pools_quota(
                        core_items,
                        aspect_pools,
                        limit=max(
                            1,
                            retrieval_settings.multi_aspect_primary_slots
                            + retrieval_settings.multi_aspect_aspect_slots,
                        ),
                        primary_quota=retrieval_settings.multi_aspect_primary_slots,
                        aspect_quota=retrieval_settings.multi_aspect_aspect_slots,
                    )
                    aspect_candidate_count = sum(
                        1
                        for item in core_items
                        if str(item["value_id"]) not in primary_ids
                    )
                    response_payload["items"] = core_items
                    if aspect_injections:
                        response_payload["memory_injection"] = merge_injection_legends(
                            response_payload.get("memory_injection") or {},
                            aspect_injections,
                        )
                    aspect_views = [
                        RerankView(
                            name=f"aspect:{index}",
                            query=aspect.question,
                            core_scores=aspect_core_scores.get(index),
                        )
                        for index, aspect in enumerate(aspects)
                    ]
                    logger.info(
                        "multi-aspect quota aspects=%d candidates=%d",
                        len(aspect_views),
                        len(core_items),
                    )
            session_context = ""
            session_context_chunks = 0
            session_context_candidates = 0
            session_context_query_chars = 0
            session_context_query_truncated = False
            session_context_retrieval_skipped = False
            if (
                reranker is not None
                and query_embedder is not None
                and session_context_database_path is not None
                and core_items
            ):
                try:
                    session_context = load_recent_session_context(
                        session_context_database_path, payload.memory_space_id
                    )
                except (OSError, ValueError) as exc:
                    logger.warning(
                        "session context load skipped: %s", type(exc).__name__
                    )
                if session_context:
                    secondary_items: list[dict[str, Any]] = []
                    secondary_injections: list[Mapping[str, Any]] = []
                    chunks = chunk_context_for_embedding(session_context)
                    if (
                        aspect_views
                        and retrieval_settings.adaptive_merge
                        and len(core_items) >= CANDIDATE_POOL_LIMIT
                    ):
                        # Weighted RRF for a long query ranks every primary row
                        # above every session row (0.8 vs 0.2). With a full
                        # primary pool, chunk retrieval cannot change the
                        # candidate set; keep the session text for the context
                        # rerank view without paying for embedding and Core.
                        logger.info(
                            "session context candidate retrieval skipped: "
                            "full aspect candidate pool"
                        )
                        chunks = []
                        session_context_retrieval_skipped = True
                    if retrieval_settings.session_context_query_chars > 0:
                        limited_chunks: list[str] = []
                        for raw_chunk in chunks:
                            limited = _truncate_context_query(
                                raw_chunk,
                                retrieval_settings.session_context_query_chars,
                            )
                            if len(limited) != len(raw_chunk):
                                session_context_query_truncated = True
                            if limited:
                                limited_chunks.append(limited)
                        chunks = limited_chunks
                    session_context_query_chars = sum(len(chunk) for chunk in chunks)
                    for index, chunk in enumerate(chunks):
                        try:
                            (
                                chunk_value_embedding,
                                chunk_object_embedding,
                                chunk_model_id,
                                chunk_model_version,
                            ) = embed_query_fields(chunk)
                            if (chunk_model_id, chunk_model_version) != (
                                embedding_model_id,
                                embedding_model_version,
                            ):
                                raise TransientCoreError(
                                    "session context embedding identity disagrees"
                                )
                            chunk_result = retrieve_command(
                                text=chunk,
                                value_embedding=chunk_value_embedding,
                                object_embedding=chunk_object_embedding,
                                model_id=chunk_model_id,
                                model_version=chunk_model_version,
                                command_request_id=(f"{request_id}:session:{index}"),
                            )
                            chunk_payload = _context_response(chunk_result.payload)
                        except (
                            DomainRejectedError,
                            HTTPException,
                            RuntimeError,
                            TransientCoreError,
                            TypeError,
                            ValueError,
                        ) as exc:
                            logger.warning(
                                "session context retrieval skipped: %s",
                                type(exc).__name__,
                            )
                            continue
                        session_context_chunks += 1
                        chunk_items = chunk_payload.get("items")
                        if isinstance(chunk_items, list):
                            secondary_items.extend(
                                dict(item)
                                for item in chunk_items
                                if isinstance(item, Mapping)
                            )
                        chunk_injection = chunk_payload.get("memory_injection")
                        if isinstance(chunk_injection, Mapping):
                            secondary_injections.append(chunk_injection)
                    if secondary_items:
                        primary_item_count = len(core_items)
                        if retrieval_settings.adaptive_merge:
                            core_items = merge_candidate_pools_adaptive(
                                core_items,
                                secondary_items,
                                query=effective_query,
                            )
                        else:
                            core_items = merge_candidate_pools(
                                core_items, secondary_items
                            )
                        response_payload["items"] = core_items
                        session_context_candidates = (
                            len(core_items) - primary_item_count
                        )
                        primary_injection = response_payload.get("memory_injection")
                        if isinstance(primary_injection, Mapping):
                            response_payload["memory_injection"] = (
                                merge_injection_legends(
                                    primary_injection, secondary_injections
                                )
                            )
            core_items = _deduplicate_candidate_items(
                core_items, visible_value_ids=payload.visible_value_ids
            )
            response_payload["items"] = core_items
            if not core_items and isinstance(
                response_payload.get("memory_injection"), Mapping
            ):
                response_payload["memory_injection"] = {
                    **response_payload["memory_injection"],
                    "text": "",
                    "legend": [],
                    "item_count": 0,
                }
            candidate_ids = tuple(str(item["value_id"]) for item in core_items)
            if reranker is not None and core_items:
                original = response_payload.get("memory_injection") or {}
                started = time.monotonic()
                ranking: list[dict[str, Any]] = []
                rerank_query = (
                    compose_rerank_query(effective_query, session_context)
                    if session_context
                    else effective_query
                )
                (
                    ranked,
                    ranking,
                    selection_status,
                    fallback_reason,
                    rerank_views,
                    rerank_fallback,
                    packing_query,
                ) = _rerank_candidates(
                    core_items=core_items,
                    reranker=reranker,
                    effective_query=effective_query,
                    rerank_query=rerank_query,
                    has_session_context=bool(session_context),
                    dual_view=retrieval_settings.dual_view_rerank,
                    aspect_views=aspect_views,
                    primary_core_scores=primary_core_scores or None,
                )
                try:
                    counter = (
                        getattr(reranker, "count_tokens", None)
                        if selection_status == "reranked"
                        else None
                    )
                    counter = counter if callable(counter) else None
                    # Diagnostics are internal selection metadata, deliberately
                    # not copied into the public ContextView by _context_response.
                    pipeline = (result.payload.get("retrieval_diagnostics") or {}).get(
                        "pipeline"
                    ) or {}
                    rrf_ranking_scores = (
                        {
                            row["value_id"]: row["rrf_score"]
                            for row in ranking
                            if "rrf_score" in row
                        }
                        if selection_status == "reranked"
                        else None
                    )
                    effective_dependency_links = (
                        _explicit_semantic_dependency_links(ranked)
                        if (
                            selection_status == "reranked"
                            and payload.schema_version in {4, 5}
                        )
                        else pipeline.get("dependency_links")
                    )
                    selected, injection, tokens, packing = pack_items_with_dependencies(
                        ranked,
                        original,
                        payload.query_language,
                        soft_budget=int(getattr(reranker_config, "soft_budget", 4096)),
                        token_counter=counter,
                        dependency_links=effective_dependency_links,
                        max_items=int(getattr(reranker_config, "max_items", 32)),
                        selection_policy=(
                            getattr(reranker_config, "selection_policy", "adaptive_k")
                            if selection_status == "reranked"
                            else "hybrid"
                        ),
                        reranker_scores={
                            row["value_id"]: row["reranker_score"] for row in ranking
                        },
                        ranking_scores=rrf_ranking_scores or None,
                        adaptive_k_z=(
                            getattr(reranker_config, "adaptive_k_z", 0.25)
                            if selection_status == "reranked"
                            else None
                        ),
                        adaptive_k_high_guarantee=bool(
                            getattr(reranker_config, "adaptive_k_high_guarantee", False)
                        )
                        if selection_status == "reranked"
                        else False,
                        query=packing_query,
                    )
                    response_payload["items"] = selected
                    response_payload["memory_injection"] = injection
                    response_payload["selection_diagnostics"] = {
                        **packing,
                        "stage": "service_selected",
                        "suppressed_visible_count": suppressed_visible_count,
                        "status": selection_status,
                        "candidate_policy": candidate_policy,
                        "selection_mode": selection_mode,
                        "candidate_count": len(core_items),
                        "injected_count": len(selected),
                        "estimated_injection_tokens": tokens if counter else None,
                        "injection_size": tokens,
                        "injection_size_unit": "qwen3_tokens"
                        if counter
                        else "word_punctuation_units",
                        "host_agent_tokens": None,
                        "session_context_chars": len(session_context),
                        "session_context_chunks": session_context_chunks,
                        "session_context_candidates": session_context_candidates,
                        "session_context_retrieval_skipped": (
                            session_context_retrieval_skipped
                        ),
                        "session_context_query_chars": session_context_query_chars,
                        "session_context_query_truncated": (
                            session_context_query_truncated
                        ),
                        "merge_policy": (
                            "adaptive"
                            if retrieval_settings.adaptive_merge
                            else "interleave"
                        ),
                        "rerank_views": rerank_views,
                        "rerank_fallback": rerank_fallback,
                        "multi_aspect_quota": retrieval_settings.multi_aspect_quota,
                        "aspect_query_count": aspect_query_count,
                        "aspect_candidate_count": aspect_candidate_count,
                        "ranking": ranking,
                        "selected_value_ids": [
                            str(item["value_id"]) for item in selected
                        ],
                        "latency_ms": round((time.monotonic() - started) * 1000, 2),
                        "fallback_reason": fallback_reason,
                    }
                    response.headers["X-LedgerMind-Selection"] = selection_status
                    logger.info(
                        "retrieval selection mode=%s status=%s candidates=%d injected=%d tokens=%d",
                        selection_mode,
                        selection_status,
                        len(core_items),
                        len(selected),
                        tokens,
                    )
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    OSError,
                    RuntimeError,
                    TimeoutError,
                ) as exc:
                    # Do not leak the whole 32-item candidate pool when packing
                    # fails. The host can render the minimum set of intact items.
                    logger.warning(
                        "local injection fallback to Core: %s", type(exc).__name__
                    )
                    response_payload["items"] = ranked[: payload.limit]
                    response_payload["memory_injection"] = None
                    response.headers["X-LedgerMind-Selection"] = "core_fallback"
                    response_payload["selection_diagnostics"] = {
                        "status": "core_fallback",
                        "candidate_count": len(core_items),
                        "stage": "service_selected",
                        "suppressed_visible_count": suppressed_visible_count,
                        "candidate_policy": candidate_policy,
                        "selection_mode": selection_mode,
                        "injected_count": len(response_payload["items"]),
                        "estimated_injection_tokens": None,
                        "latency_ms": round((time.monotonic() - started) * 1000, 2),
                        "fallback_reason": type(exc).__name__,
                        "ranking": ranking,
                        "session_context_retrieval_skipped": (
                            session_context_retrieval_skipped
                        ),
                        "session_context_query_chars": session_context_query_chars,
                        "session_context_query_truncated": (
                            session_context_query_truncated
                        ),
                        "merge_policy": (
                            "adaptive"
                            if retrieval_settings.adaptive_merge
                            else "interleave"
                        ),
                        "rerank_views": rerank_views,
                        "rerank_fallback": rerank_fallback,
                        "multi_aspect_quota": retrieval_settings.multi_aspect_quota,
                        "aspect_query_count": aspect_query_count,
                        "aspect_candidate_count": aspect_candidate_count,
                        "injection_size_unit": "unknown",
                    }
            record_outcome = getattr(context_gateway, "record_retrieval_outcome", None)
            retrieval_request_id = response_payload["retrieval_request_id"]
            response_items = response_payload["items"]
            # Compatibility wire name: these IDs were selected by Local, not
            # independently confirmed as present in the host's model input.
            delivered_ids = tuple(str(item["value_id"]) for item in response_items)
            response_payload["delivered_value_ids"] = list(delivered_ids)
            # Reject malformed views before acknowledging a prepared outcome.
            validated_response = ContextViewResponse.model_validate(response_payload)
            enqueue_outcome = getattr(
                context_gateway, "enqueue_retrieval_outcome", None
            )
            if candidate_ids and (
                callable(enqueue_outcome) or callable(record_outcome)
            ):
                # Core's candidate set and the injected subset are distinct.
                outcome = RecordRetrievalOutcomeCommand(
                    request_id=request_id,
                    retrieval_request_id=retrieval_request_id,
                    candidate_value_ids=candidate_ids,
                    delivered_value_ids=delivered_ids,
                )
                if callable(enqueue_outcome):
                    enqueue_outcome(payload.memory_space_id, outcome)
                    usage_status = "queued"
                else:
                    record_outcome(outcome)
                    usage_status = "recorded"
                diagnostics = validated_response.selection_diagnostics or {}
                diagnostics.update(usage_status=usage_status, stage="service_selected")
                validated_response.selection_diagnostics = diagnostics
                response.headers["X-LedgerMind-Usage-Status"] = usage_status
            return validated_response
        except DomainRejectedError as exc:
            logger.warning("context retrieval rejected: %s", exc.code)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=error_payload(exc.code, exc.detail),
            ) from exc
        except TransientCoreError as exc:
            logger.warning("context retrieval Core unavailable: %s", str(exc)[:240])
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=error_payload("core_unavailable", str(exc)),
            ) from exc
        except ValueError as exc:
            logger.warning(
                "context retrieval response validation failed: %s", str(exc)[:240]
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=error_payload("validation_failed", str(exc)),
            ) from exc
        except RuntimeError as exc:
            logger.warning("context retrieval runtime failure: %s", str(exc)[:240])
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=error_payload("core_unavailable", str(exc)),
            ) from exc
        except Exception as exc:
            logger.exception(
                "context retrieval unexpected failure: %s", type(exc).__name__
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=error_payload(
                    "context_retrieval_failed", "context retrieval failed"
                ),
            ) from exc

    return router


__all__ = [
    "ContextGateway",
    "ContextItemResponse",
    "ContextRetrieveRequest",
    "ContextViewResponse",
    "MemoryInjectionResponse",
    "QueryEmbedder",
    "create_context_router",
]


def _candidate_projection_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
    conditions = tuple(
        sorted(
            str(condition.get("surface_text") or "").strip()
            for condition in (item.get("conditions") or ())
            if isinstance(condition, Mapping)
        )
    )
    return (
        str(item.get("primary_object_id") or item.get("object_name") or ""),
        str(item.get("target_id") or ""),
        str(item.get("facet") or ""),
        str(item.get("content") or "").strip(),
        conditions,
        item.get("valid_from"),
        item.get("valid_to"),
    )


def _deduplicate_candidate_items(
    items: Sequence[Mapping[str, Any]],
    *,
    visible_value_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    visible_id_set = {str(value_id) for value_id in visible_value_ids if value_id}
    seen_ids: set[str] = set()
    seen_projections: set[tuple[Any, ...]] = set()
    deduplicated: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        value_id = str(item.get("value_id") or "")
        if not value_id or value_id in visible_id_set or value_id in seen_ids:
            continue
        projection = _candidate_projection_key(item)
        if projection in seen_projections:
            continue
        seen_ids.add(value_id)
        seen_projections.add(projection)
        deduplicated.append(dict(item))
    return deduplicated


def _context_response(payload: dict[str, object]) -> dict[str, Any]:
    try:
        from ledgermind_protocol.object_facet import RetrievalResponse

        response = RetrievalResponse.model_validate(
            _normalize_legacy_context_payload(payload)
        )
    except (ImportError, TypeError, ValueError) as exc:
        raise ValueError(
            "Core retrieval response is not a strict object-facet response"
        ) from exc
    items = []
    for item in response.items:
        rendered = item.model_dump(mode="json")
        # ContextView intentionally exposes the value-level explanation but
        # keeps source event ids in Core-owned provenance storage.
        rendered.pop("source_event_ids", None)
        items.append(rendered)
    return {
        "schema_version": response.schema_version
        if response.schema_version in {4, 5}
        else 2,
        "retrieval_request_id": response.retrieval_request_id,
        "items": items,
        "memory_injection": (
            response.memory_injection.model_dump(mode="json")
            if response.memory_injection is not None
            else None
        ),
    }


def _normalize_legacy_context_payload(payload: dict[str, object]) -> dict[str, object]:
    """Keep the HTTP boundary compatible with older test/core adapters.

    Production Core responses already contain the full truthful score
    components. Older in-process adapters used a compact component map; it
    is expanded here only at the compatibility boundary and never written
    back to Core.
    """

    normalized = dict(payload)
    items = []
    for raw_item in payload.get("items", []):
        if not isinstance(raw_item, dict):
            items.append(raw_item)
            continue
        item = dict(raw_item)
        # ``source_kind`` is Core-owned provenance used by the durable audit
        # and retrieval internals.  It is intentionally not part of the
        # public ContextView contract, so remove it before validating the
        # strict RetrievalResponse boundary instead of letting a newer Core
        # response turn an otherwise valid retrieval into HTTP 503.
        item.pop("source_kind", None)
        # Old in-process adapters did not expose provenance. Keep that
        # adapter usable with an explicit compatibility marker; real Core
        # responses always carry source-owned event ids.
        if not item.get("source_event_ids"):
            item["source_event_ids"] = ["legacy:compat"]
        explanation = item.get("explanation")
        if isinstance(explanation, dict):
            explanation = dict(explanation)
            components = explanation.get("score_components")
            if isinstance(components, dict) and "semantic" in components:
                compact = components
                semantic = float(compact.get("semantic", 0.0))
                object_score = float(compact.get("object", 0.0))
                facet = float(compact.get("facet", 0.0))
                scope_time = float(compact.get("scope_time", 0.0))
                context = float(compact.get("context", 0.0))
                recency = float(compact.get("recency", 0.0))
                support = float(compact.get("support", 0.0))
                usage = float(compact.get("usage", 0.0))
                explanation["score_components"] = {
                    "semantic_similarity": semantic,
                    "semantic_similarity_raw": semantic,
                    "semantic_contribution": semantic,
                    "object_similarity": object_score,
                    "object_similarity_raw": object_score,
                    "object_card_cosine": object_score,
                    "lexical_object_match": object_score,
                    "object_contribution": object_score,
                    "facet_compatibility": facet,
                    "facet_contribution": facet,
                    "scope_time_compatibility": scope_time,
                    "scope_time_contribution": scope_time,
                    "context_compatibility": context,
                    "context_contribution": context,
                    "recency_component": recency,
                    "recency_contribution": recency,
                    "support_component": support,
                    "support_contribution": support,
                    "usage_component": usage,
                    "usage_contribution": usage,
                    "final_score": float(item.get("relevance", 0.0)),
                }
            item["explanation"] = explanation
        items.append(item)
    normalized["items"] = items
    return normalized


_RERANK_ERRORS = (
    ImportError,
    OSError,
    RuntimeError,
    TimeoutError,
    TypeError,
    ValueError,
)


def _explicit_semantic_dependency_links(
    items: Sequence[Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Collect explicit graph dependencies declared in ``semantic_safety``.

    In reranked semantic delivery (schema 4/5), same-object Constraint,
    Decision, and Procedure values are already in the candidate pool and scored
    by both bi-encoder and cross-encoder; only explicit
    ``semantic_safety.dependencies`` links should bypass ``adaptive_k``.
    """

    links: dict[str, list[str]] = {}
    for item in items:
        value_id = str(item.get("value_id") or "")
        safety = item.get("semantic_safety")
        if not value_id or not isinstance(safety, Mapping):
            continue
        deps = safety.get("dependencies")
        if not isinstance(deps, Sequence) or isinstance(deps, (str, bytes)):
            continue
        required_ids = [
            str(dep["required_value_id"])
            for dep in deps
            if isinstance(dep, Mapping) and dep.get("required_value_id")
        ]
        if required_ids:
            links[value_id] = required_ids
    return links


def _truncate_context_query(text: str, limit: int) -> str:
    """Cut a session-context retrieval query at a word boundary."""

    if limit < 1 or len(text) <= limit:
        return text
    cut = text[:limit]
    if cut.count("`") % 2:
        cut = cut[: cut.rfind("`")]
    boundary = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    if boundary <= 0:
        return ""
    return cut[:boundary].rstrip()


def _rerank_candidates(
    *,
    core_items: list[dict[str, Any]],
    reranker: Reranker,
    effective_query: str,
    rerank_query: str,
    has_session_context: bool,
    dual_view: bool,
    aspect_views: Sequence[RerankView] = (),
    primary_core_scores: Mapping[str, float] | None = None,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    str,
    str | None,
    list[str],
    str | None,
    str,
]:
    """Rank candidates, preferring dual-view and degrading one view at a time."""

    if aspect_views:
        views = [
            RerankView(
                name="task",
                query=effective_query,
                core_scores=primary_core_scores,
            ),
            *aspect_views,
        ]
        if dual_view and has_session_context:
            views.append(RerankView(name="context", query=rerank_query))
        try:
            ranked, ranking = rank_items_with_views(
                core_items,
                views,
                reranker,
                max_workers=(len(views) if isinstance(reranker, ApiReranker) else 1),
            )
            return (
                ranked,
                ranking,
                "reranked",
                None,
                [view.name for view in views],
                None,
                effective_query,
            )
        except _RERANK_ERRORS as exc:
            logger.warning(
                "multi-aspect rerank failed (%s); retrying single view",
                type(exc).__name__,
            )
            try:
                ranked, ranking = rank_items_with_scores(
                    effective_query, core_items, reranker
                )
                return (
                    ranked,
                    ranking,
                    "reranked",
                    None,
                    ["task"],
                    "aspect_views",
                    effective_query,
                )
            except _RERANK_ERRORS as fallback_exc:
                logger.warning(
                    "local reranker fallback to Core order: %s",
                    type(fallback_exc).__name__,
                )
                return (
                    core_items,
                    [],
                    "core_fallback",
                    type(fallback_exc).__name__,
                    [],
                    "core_order",
                    effective_query,
                )

    if dual_view and has_session_context:
        try:
            dual_views = [
                RerankView(
                    name="task",
                    query=effective_query,
                    core_scores=primary_core_scores,
                ),
                RerankView(name="context", query=rerank_query),
            ]
            ranked, ranking = rank_items_with_views(
                core_items,
                dual_views,
                reranker,
                max_workers=(
                    len(dual_views) if isinstance(reranker, ApiReranker) else 1
                ),
            )
            return (
                ranked,
                ranking,
                "reranked",
                None,
                ["task", "context"],
                None,
                rerank_query,
            )
        except _RERANK_ERRORS as exc:
            logger.warning(
                "dual-view rerank failed (%s); retrying context view",
                type(exc).__name__,
            )
        try:
            ranked, ranking = rank_items_with_scores(rerank_query, core_items, reranker)
            return (
                ranked,
                ranking,
                "reranked",
                None,
                ["context"],
                "context_view",
                rerank_query,
            )
        except _RERANK_ERRORS as exc:
            logger.warning(
                "context-view rerank failed (%s); retrying task view",
                type(exc).__name__,
            )
        try:
            ranked, ranking = rank_items_with_scores(
                effective_query, core_items, reranker
            )
            return (
                ranked,
                ranking,
                "reranked",
                None,
                ["task"],
                "task_view",
                effective_query,
            )
        except _RERANK_ERRORS as exc:
            logger.warning(
                "local reranker fallback to Core order: %s", type(exc).__name__
            )
            return (
                core_items,
                [],
                "core_fallback",
                type(exc).__name__,
                [],
                "core_order",
                rerank_query,
            )
    try:
        ranked, ranking = rank_items_with_scores(rerank_query, core_items, reranker)
        return (
            ranked,
            ranking,
            "reranked",
            None,
            ["context"] if has_session_context else [],
            None,
            rerank_query,
        )
    except _RERANK_ERRORS as exc:
        logger.warning("local reranker fallback to Core order: %s", type(exc).__name__)
        return (
            core_items,
            [],
            "core_fallback",
            type(exc).__name__,
            [],
            "core_order",
            rerank_query,
        )
