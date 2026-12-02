"""REST endpoints for skill context subscriptions, one-call pulls, change polling, and governed push (ADR-010)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from context_agents.subscription_approver import (
    BoundedSubscriptionApprovalAgent,
    SubscriptionApprovalBoundsPatch,
)
from context_core.events import describe_event_catalog
from context_core.exceptions import AuthorizationError, NotFoundError
from context_core.models import Principal, SkillSubscriptionInput
from context_core.skill_context import SkillContextService, SkillPushInput

from context_api.routes import _current_principal, _get_ctx, _wants_markdown

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])
events_router = APIRouter(prefix="/api/v1/events", tags=["events"])


def _skill_service(request: Request) -> SkillContextService:
    ctx = _get_ctx(request)
    return ctx.skills


def _approval_agent(request: Request) -> BoundedSubscriptionApprovalAgent:
    ctx = _get_ctx(request)
    return ctx.subscription_approver


def _require_steward(principal: Principal) -> None:
    if principal.revoked:
        raise AuthorizationError("Principal is revoked")
    if not (
        principal.groups.intersection({"fund-stewards", "compliance-oversight"})
        or principal.roles.intersection({"fund_steward", "compliance_reviewer", "managing_director"})
    ):
        raise AuthorizationError("Steward role is required to operate or configure the approval agent")


def _change_source(request: Request, default: str = "api") -> str:
    src = (request.headers.get("x-change-source") or "").strip().lower()
    if src in ("ui", "api", "harness", "agent", "skill", "upload", "import"):
        return src
    return default


class ApprovalAgentRunBody(BaseModel):
    """Parameters for triggering a bounded approval sweep."""

    dry_run: bool = False
    reset_cursor: bool = False
    include_open_backlog: bool = True


@router.get("")
async def list_skills(
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """List caller-authorized skills with subscription counts and FastMCP 4.2 URIs."""
    svc = _skill_service(request)
    skills = await svc.list_skills(principal)
    out: list[dict[str, Any]] = []
    for sk in skills:
        subs = await svc.list_subscriptions(sk.slug, principal)
        out.append(
            {
                "skill_id": sk.slug,
                "display_name": sk.display_name,
                "description": sk.description,
                "wall_side": sk.wall_side.value,
                "include_tools": list((sk.item.metadata if sk.item else {}).get("include_tools", [])),
                "subscription_count": len(subs["subscriptions"]),
                "pending_proposal_count": len(subs["pending_proposals"]),
                "resource_uris": subs["resource_uris"],
            }
        )
    return {"skills": out, "total": len(out)}


@router.get("/proposals")
async def list_all_skill_subscription_proposals(
    request: Request,
    skill_id: str | None = Query(default=None),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """List all pending `skill_subscription` change-set proposals visible to the caller."""
    ctx = _get_ctx(request)
    vc = getattr(ctx.registry, "versions", None)
    if vc is None:
        return {"proposals": [], "total": 0}
    raw_list = vc.list_visible(principal, statuses=["proposed"], include_implicit=False, limit=200)
    out: list[dict[str, Any]] = []
    for cs in raw_list:
        sub_items = [it for it in cs.items if it.record_type == "skill_subscription"]
        if not sub_items:
            continue
        first_rec = sub_items[0].after or sub_items[0].before or sub_items[0].payload or {}
        rec_skill = str(first_rec.get("skill_id") or "")
        if skill_id and rec_skill.lower() != skill_id.strip().lower():
            continue
        view = vc.view(cs, principal)
        view["skill_id"] = rec_skill or None
        view["target_type"] = first_rec.get("target_type")
        view["target_id"] = first_rec.get("target_id")
        view["op"] = sub_items[0].op
        view["wall_side"] = sub_items[0].wall_side_after or sub_items[0].wall_side_before or first_rec.get("wall_side")
        out.append(view)
    return {"proposals": out, "total": len(out)}


@router.get("/approval-agent")
async def get_approval_agent_status(
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Inspect Bounded Subscription Approval Agent identity, policy bounds, cursor, and recent decisions."""
    del principal
    return _approval_agent(request).status()


@router.post("/approval-agent/run")
async def run_approval_agent_sweep(
    body: ApprovalAgentRunBody,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Run a bounded approval sweep over `lake.proposal.created` (`record_types=['skill_subscription']`)."""
    _require_steward(principal)
    agent = _approval_agent(request)
    res = await agent.run_once(
        dry_run=body.dry_run,
        reset_cursor=body.reset_cursor,
        include_open_backlog=body.include_open_backlog,
    )
    if res.get("approved", 0) > 0:
        _get_ctx(request).bundle_cache.clear()
    return res


@router.put("/approval-agent/bounds")
async def update_approval_agent_bounds(
    body: SubscriptionApprovalBoundsPatch,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Update bounded policy thresholds (public_side-only barrier remains strictly enforced)."""
    _require_steward(principal)
    agent = _approval_agent(request)
    updated = agent.update_bounds(body)
    return {"bounds": updated.model_dump(mode="json"), "agent_id": agent.principal.user_id}


@router.get("/{skill_id}")
async def get_skill_detail(
    skill_id: str,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Read an authorized skill procedure, active subscriptions, and pending subscription proposals."""
    svc = _skill_service(request)
    sk = await svc.resolve_skill(skill_id, principal)
    if sk is None:
        raise NotFoundError(f"Skill not found: {skill_id}")
    subs = await svc.list_subscriptions(sk.slug, principal)
    return {
        "skill_id": sk.slug,
        "display_name": sk.display_name,
        "description": sk.description,
        "wall_side": sk.wall_side.value,
        "include_tools": list((sk.item.metadata if sk.item else {}).get("include_tools", [])),
        "body_markdown": sk.item.body_markdown if sk.item is not None else "",
        "metadata": dict(sk.item.metadata) if sk.item is not None else {},
        "resource_uris": subs["resource_uris"],
        "subscriptions": subs["subscriptions"],
        "pending_proposals": subs["pending_proposals"],
    }


@router.get("/{skill_id}/context", response_model=None)
async def pull_skill_context_endpoint(
    skill_id: str,
    request: Request,
    since_epoch: int | None = Query(default=None),
    channel: Literal["dev", "staging", "production"] | None = Query(default=None),
    release: int | None = Query(default=None),
    as_of: str | None = Query(default=None),
    recorded_as_of: str | None = Query(default=None),
    include_skill_md: bool = Query(default=True),
    format: Literal["json", "markdown"] | None = Query(default=None),
    principal: Principal = Depends(_current_principal),
) -> Any:
    """One-call pull of all caller-authorized context subscribed or pinned to a skill."""
    svc = _skill_service(request)
    pack = await svc.pull_skill_context(
        skill_id,
        principal,
        since_epoch=since_epoch,
        channel=channel,
        release=release,
        as_of=as_of,
        recorded_as_of=recorded_as_of,
        include_skill_md=include_skill_md,
        tool_or_endpoint="api.skills.pull_context",
    )
    if format == "markdown" or (format is None and _wants_markdown(request)):
        return PlainTextResponse(content=pack["markdown"], media_type="text/markdown; charset=utf-8")
    return pack


@router.get("/{skill_id}/changes")
async def poll_skill_changes_endpoint(
    skill_id: str,
    request: Request,
    since_epoch: int | None = Query(default=None),
    since_cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Stateless SEP-3415-aligned opaque-cursor/epoch change feed for a skill's subscribed context."""
    svc = _skill_service(request)
    sk = await svc.resolve_skill(skill_id, principal)
    if sk is None:
        raise NotFoundError(f"Skill not found: {skill_id}")
    epochs = await _get_ctx(request).registry.store.get_epochs()
    feed = svc.list_skill_changes(
        sk.slug,
        principal,
        since_epoch=since_epoch,
        since_cursor=since_cursor,
        limit=limit,
    )
    feed["data_epoch"] = epochs.data_epoch
    feed["policy_epoch"] = epochs.policy_epoch
    return feed


@router.get("/{skill_id}/subscriptions")
async def list_skill_subscriptions_endpoint(
    skill_id: str,
    request: Request,
    include_inactive: bool = Query(default=False),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """List active subscriptions and pending proposals for a skill."""
    svc = _skill_service(request)
    return await svc.list_subscriptions(skill_id, principal, include_inactive=include_inactive)


@router.post("/{skill_id}/subscriptions", response_model=None)
async def subscribe_skill_context_endpoint(
    skill_id: str,
    body: SkillSubscriptionInput,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> JSONResponse:
    """Pin/subscribe a context target to a skill (201 if steward/auto-approved; 202 if queued for review)."""
    svc = _skill_service(request)
    source = _change_source(request, default="api")
    agent_id = request.headers.get("x-agent-id")
    run_id = request.headers.get("x-run-id")
    res = await svc.subscribe(
        skill_id,
        body,
        principal,
        source=source,
        agent_id=agent_id,
        run_id=run_id,
    )
    status_code = 202 if res.get("pending_approval") else 201
    return JSONResponse(status_code=status_code, content=res)


@router.delete("/{skill_id}/subscriptions/{subscription_id}", response_model=None)
async def unsubscribe_skill_context_endpoint(
    skill_id: str,
    subscription_id: str,
    request: Request,
    rationale: str = Query(default=""),
    principal: Principal = Depends(_current_principal),
) -> JSONResponse:
    """Remove or propose removing a skill context subscription (200 if merged; 202 if queued for review)."""
    svc = _skill_service(request)
    source = _change_source(request, default="api")
    agent_id = request.headers.get("x-agent-id")
    run_id = request.headers.get("x-run-id")
    res = await svc.unsubscribe(
        skill_id,
        subscription_id,
        principal,
        rationale=rationale,
        source=source,
        agent_id=agent_id,
        run_id=run_id,
    )
    status_code = 202 if res.get("pending_approval") else 200
    return JSONResponse(status_code=status_code, content=res)


@router.post("/{skill_id}/push", response_model=None)
async def push_from_skill_endpoint(
    skill_id: str,
    body: SkillPushInput,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> JSONResponse:
    """Push observations, claims, or knowledge items from a skill through ADR-007 governance."""
    svc = _skill_service(request)
    source = _change_source(request, default="skill")
    res = await svc.push_from_skill(skill_id, body, principal, source=source)
    status_code = 202 if res.get("pending_approval") else 201
    return JSONResponse(status_code=status_code, content=res)


# ---------------------------------------------------------------------------
# SEP-3415-Aligned Event Catalog & Cursor Polling (`/api/v1/events/catalog`, `/api/v1/events/poll`)
# ---------------------------------------------------------------------------


class EventPollBody(BaseModel):
    """SEP-3415 `events/poll` request payload."""

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    cursor: str | int | None = None
    since_epoch: int | None = None
    limit: int = Field(default=100, ge=1, le=500)


@events_router.get("/catalog")
async def get_event_catalog(
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Return canonical lake event types matching SEP-3415 `events/list` schema."""
    del request, principal
    return {
        "extension": "io.modelcontextprotocol/events",
        "events": describe_event_catalog(include_webhooks=False),
    }


@events_router.post("/poll")
async def poll_events_endpoint(
    body: EventPollBody,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Stateless, ACL-filtered SEP-3415 `events/poll` over canonical lake event types."""
    svc = _skill_service(request)
    res = await svc.poll_events(
        body.name,
        principal,
        arguments=body.arguments,
        cursor=body.cursor,
        since_epoch=body.since_epoch,
        limit=body.limit,
    )
    return res.model_dump(mode="json")
