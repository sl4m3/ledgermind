"""Public recall endpoint: a thin route in front of Core's recall.

The request goes to Core as the client sent it and Core's answer goes back as
it is. Fields, limits, ranking and rendering are Core's; there is nothing to
change here when they change.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from ledgermind_local.core_gateway import DomainRejectedError
from ledgermind_local.recall import RecallGateway, RecallModels, run_recall

from .http import build_request_id, error_payload, validate_json_request_headers

logger = logging.getLogger(__name__)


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


def _failure(status_code: int, code: str, detail: str) -> HTTPException:
    logger.warning("context retrieval failed: code=%s detail=%s", code, detail[:240])
    return HTTPException(status_code=status_code, detail=error_payload(code, detail))


def create_context_router(
    require_token: Callable[..., str],
    core_gateway: RecallGateway | None,
    *,
    max_body_bytes: int,
    models: RecallModels,
) -> APIRouter:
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

    @router.post("/context/retrieve")
    def retrieve_context(
        payload: dict[str, Any],
        request: Request,
        response: Response,
        _token: str = Depends(require_token),
    ) -> dict[str, Any]:
        validate_json_request_headers(request.headers, max_bytes=max_body_bytes)
        if core_gateway is None:
            raise _failure(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "core_unavailable",
                "Core gateway is unavailable",
            )
        request_id = build_request_id(request.headers)
        response.headers["X-Request-ID"] = request_id
        started = time.monotonic()
        try:
            answer = run_recall(core_gateway, models, payload, request_id=request_id)
        except DomainRejectedError as exc:
            raise _failure(
                status.HTTP_422_UNPROCESSABLE_ENTITY, exc.code, exc.detail
            ) from exc
        except RuntimeError as exc:
            raise _failure(
                status.HTTP_503_SERVICE_UNAVAILABLE, "core_unavailable", str(exc)
            ) from exc
        except Exception as exc:
            logger.exception("context retrieval failed unexpectedly")
            raise _failure(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "context_retrieval_failed",
                "context retrieval failed",
            ) from exc
        if answer["status"] == "unavailable":
            raise _failure(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "core_unavailable",
                answer["reason"],
            )
        context: dict[str, Any] = answer["context"]
        # Only the host sees how long Core and the models took together.
        diagnostics = context.setdefault("selection_diagnostics", {})
        diagnostics["latency_ms"] = round((time.monotonic() - started) * 1000, 2)
        return context

    return router


__all__ = ["InjectionEventRequest", "create_context_router"]
