"""Caller-bound MCP & Code Mode primitives for skill subscriptions, context pulls, and governed pushes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from context_core.exceptions import NotFoundError
from context_core.models import Principal, SkillSubscriptionInput, WallSide
from context_core.skill_context import (
    SkillPushClaimInput,
    SkillPushInput,
    SkillPushKnowledgeInput,
)

from context_mcp.runtime import LakeRuntime
from context_mcp.security import validate_safe_uri
from context_mcp.skill_provider import get_skill_service


async def tool_pull_skill_context(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    skill_id: str,
    since_epoch: int | None = None,
    channel: str | None = None,
    release: int | None = None,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    include_skill_md: bool = True,
) -> dict[str, Any]:
    """Pull all caller-authorized context subscribed/pinned to a skill in one call."""
    svc = get_skill_service(runtime)
    try:
        res = await svc.pull_skill_context(
            skill_id,
            principal,
            since_epoch=since_epoch,
            channel=channel,
            release=release,
            as_of=as_of,
            recorded_as_of=recorded_as_of,
            include_skill_md=include_skill_md,
            tool_or_endpoint="mcp.pull_skill_context",
        )
        res["found"] = True
        return res
    except NotFoundError:
        epochs = await runtime.store.get_epochs()
        return {
            "found": False,
            "error": {"code": "not_found", "message": "Skill not found"},
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
        }


async def tool_list_skill_subscriptions(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    skill_id: str,
    include_inactive: bool = False,
) -> dict[str, Any]:
    """List a skill's authorized context subscriptions and pending subscription proposals."""
    svc = get_skill_service(runtime)
    try:
        res = await svc.list_subscriptions(
            skill_id, principal, include_inactive=include_inactive
        )
        res["found"] = True
        return res
    except NotFoundError:
        return {
            "found": False,
            "error": {"code": "not_found", "message": "Skill not found"},
            "subscriptions": [],
            "pending_proposals": [],
        }


async def tool_subscribe_skill_context(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    skill_id: str,
    target_type: str,
    target_id: str,
    label: str = "",
    context_purpose: str | None = None,
    predicates: list[str] | None = None,
    section_ids: list[str] | None = None,
    facets: dict[str, Any] | None = None,
    include_subtopics: bool = True,
    pin_mode: str = "live",
    channel: str | None = None,
    pinned_release: int | None = None,
    pinned_version_no: int | None = None,
    priority: int = 100,
    rationale: str = "",
    subscription_id: str | None = None,
    source: str = "skill",
    run_id: str | None = None,
) -> dict[str, Any]:
    """Pin or propose a context subscription for a skill (stewards auto-approve; skills queue for approval)."""
    svc = get_skill_service(runtime)
    inp = SkillSubscriptionInput(
        subscription_id=subscription_id,
        target_type=target_type,  # type: ignore[arg-type]
        target_id=target_id,
        label=label,
        context_purpose=context_purpose,
        predicates=list(predicates or []),
        section_ids=list(section_ids or []),
        facets=dict(facets or {}),
        include_subtopics=include_subtopics,
        pin_mode=pin_mode,  # type: ignore[arg-type]
        channel=channel,  # type: ignore[arg-type]
        pinned_release=pinned_release,
        pinned_version_no=pinned_version_no,
        priority=priority,
        rationale=rationale,
    )
    return await svc.subscribe(
        skill_id,
        inp,
        principal,
        source=source,
        run_id=run_id,
    )


async def tool_unsubscribe_skill_context(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    skill_id: str,
    subscription_id: str,
    rationale: str = "",
    source: str = "skill",
    run_id: str | None = None,
) -> dict[str, Any]:
    """Remove or propose removing a skill context subscription."""
    svc = get_skill_service(runtime)
    return await svc.unsubscribe(
        skill_id,
        subscription_id,
        principal,
        rationale=rationale,
        source=source,
        run_id=run_id,
    )


async def tool_skill_push(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    skill_id: str,
    title: str = "",
    rationale: str = "",
    run_id: str | None = None,
    claims: list[dict[str, Any]] | None = None,
    knowledge_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Push observations, claims, or knowledge notes from a skill run through ADR-007 governance."""
    svc = get_skill_service(runtime)
    claim_inputs: list[SkillPushClaimInput] = []
    for raw in claims or []:
        c_dict = dict(raw)
        if c_dict.get("evidence_uri"):
            c_dict["evidence_uri"] = validate_safe_uri(
                str(c_dict["evidence_uri"]), field_name="evidence_uri"
            )
        claim_inputs.append(SkillPushClaimInput.model_validate(c_dict))

    ki_inputs: list[SkillPushKnowledgeInput] = []
    for raw in knowledge_items or []:
        k_dict = dict(raw)
        if isinstance(k_dict.get("wall_side"), str):
            k_dict["wall_side"] = WallSide(k_dict["wall_side"])
        ki_inputs.append(SkillPushKnowledgeInput.model_validate(k_dict))

    push_in = SkillPushInput(
        title=title,
        rationale=rationale,
        run_id=run_id,
        claims=claim_inputs,
        knowledge_items=ki_inputs,
    )
    return await svc.push_from_skill(skill_id, push_in, principal, source="skill")


async def read_skill_context_resource(
    runtime: LakeRuntime, principal: Principal, skill_id: str
) -> dict[str, Any]:
    """Read FastMCP resource `context://skills/{skill_id}/context` with zero existence leakage."""
    return await tool_pull_skill_context(
        runtime,
        principal,
        skill_id=skill_id,
        include_skill_md=True,
    )
