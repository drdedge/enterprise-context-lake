"""REST endpoints for BYO-Traces knowledge nugget ingestion, proposal, and steward triage."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from context_core.models import KnowledgeNuggetCreateInput, Principal
from context_core.nuggets import KnowledgeNuggetService

from context_api.routes import _current_principal, _get_ctx

router = APIRouter(prefix="/api/v1/knowledge/nuggets", tags=["knowledge-nuggets"])


def _nuggets_service(request: Request) -> KnowledgeNuggetService:
    return _get_ctx(request).nuggets


class NuggetTriageBody(BaseModel):
    action: Literal["approve", "reject", "archive"]
    comment: str = ""


@router.post("", status_code=201)
async def create_knowledge_nugget(
    body: KnowledgeNuggetCreateInput,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    svc = _nuggets_service(request)
    agent_id = request.headers.get("x-agent-id") or None
    run_id = request.headers.get("x-run-id") or None
    return await svc.create_nugget(
        body,
        principal,
        agent_id=agent_id,
        run_id=run_id,
        tool_or_endpoint="api.knowledge.nuggets.create",
    )


@router.get("")
async def list_knowledge_nuggets(
    request: Request,
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    skill_id: str | None = Query(default=None),
    knowledge_item_id: str | None = Query(default=None),
    source_platform: str | None = Query(default=None),
    wall_side: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    svc = _nuggets_service(request)
    return await svc.list_nuggets(
        principal,
        status=status,
        kind=kind,
        skill_id=skill_id,
        knowledge_item_id=knowledge_item_id,
        source_platform=source_platform,
        wall_side=wall_side,
        limit=limit,
    )


@router.get("/{nugget_id}")
async def get_knowledge_nugget(
    nugget_id: str,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    svc = _nuggets_service(request)
    return await svc.get_nugget(nugget_id, principal)


@router.post("/{nugget_id}/propose", status_code=201)
async def propose_knowledge_nugget(
    nugget_id: str,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    svc = _nuggets_service(request)
    agent_id = request.headers.get("x-agent-id") or None
    run_id = request.headers.get("x-run-id") or None
    return await svc.propose_for_nugget(
        nugget_id,
        principal,
        agent_id=agent_id,
        run_id=run_id,
    )


@router.post("/{nugget_id}/triage")
async def triage_knowledge_nugget(
    nugget_id: str,
    body: NuggetTriageBody,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    svc = ctx.nuggets
    res = await svc.triage(
        nugget_id,
        action=body.action,
        principal=principal,
        comment=body.comment,
    )
    cs_view = res.get("change_set")
    if isinstance(cs_view, dict) and cs_view.get("status") == "merged":
        ctx.bundle_cache.clear()
        ctx.events.publish(
            "epoch_updated",
            {"reason": "nugget_ratified", "data_epoch": res["data_epoch"]},
        )
    return res
