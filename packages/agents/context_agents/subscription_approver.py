"""Bounded Subscription Approval Agent (ADR-010 / SEP-3415).

Subscribes to `lake.proposal.created` (`record_types=["skill_subscription"]`) using SEP-3415
opaque cursor polling and/or live `EventLogPort` hooks, evaluates every proposed skill context
subscription against explicit policy bounds (`SubscriptionApprovalBounds`), and:
- Auto-approves strictly in-bounds public-side requests under its dedicated least-privilege
  service principal (`agent:subscription-approver`, `wall_side=public_side`, group
  `subscription-approval-agents`).
- Escalates (leaves `status="proposed"` for human stewards) any out-of-bounds request (e.g.
  private-side/MNPI targets, destructive deletes, broad wildcard `claim_slice`, restricted ACL
  groups, over-cap subscriptions, missing rationale, or mixed multi-type change sets) with a
  structured per-check audit trail.
"""

from __future__ import annotations

import os
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from context_core.compression import format_utc, utc_now
from context_core.events import EVENT_PROPOSAL_CREATED, LakeEventEnvelope
from context_core.models import Principal, WallSide
from context_core.skill_context import normalize_skill_slug
from context_core.versioning import ChangeSet

APPROVAL_AGENT_GROUP = "subscription-approval-agents"

DEFAULT_PUBLIC_READ_ACL_ALLOWLIST: tuple[str, ...] = (
    "firm-all",
    "public-research",
    "reporting-readers",
    "ir-rp-team",
    "product-team",
)


def make_approval_agent_principal() -> Principal:
    """Build the least-privilege service Principal for the Bounded Subscription Approval Agent.

    Critically:
    - `wall_side=WallSide.public_side`: `PolicyPort` physically hides all `private_side` / MNPI
      records and events from this agent.
    - NOT a member of `fund-stewards` or `compliance-oversight`: cannot approve claims, entities,
      vocabulary edits, wall crossings, or private-side subscriptions even if compromised.
    """
    return Principal(
        user_id="agent:subscription-approver",
        display_name="Bounded Subscription Approval Agent",
        email="subscription-approver@agents.meridian.local",
        roles=frozenset({"subscription_approver_agent"}),
        groups=frozenset({*DEFAULT_PUBLIC_READ_ACL_ALLOWLIST, APPROVAL_AGENT_GROUP}),
        wall_side=WallSide.public_side,
        actor_mode="service",
        channel_mode="direct",
    )


class SubscriptionApprovalBounds(BaseModel):
    """Explicit policy bounds evaluated before auto-approving a `skill_subscription` proposal."""

    allowed_wall_sides: list[WallSide] = Field(default_factory=lambda: [WallSide.public_side])
    require_within_skill_wall: bool = True
    allowed_ops: list[Literal["upsert", "delete"]] = Field(default_factory=lambda: ["upsert"])
    allowed_target_types: list[
        Literal["entity", "knowledge_item", "topic", "wiki_page", "claim_slice"]
    ] = Field(default_factory=lambda: ["entity", "knowledge_item", "topic", "wiki_page"])
    disallow_wildcard_targets: bool = True
    allowed_read_acl_groups: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PUBLIC_READ_ACL_ALLOWLIST)
    )
    max_active_subscriptions_per_skill: int = Field(default=12, ge=1, le=100)
    max_items_per_change_set: int = Field(default=1, ge=1, le=10)
    require_non_empty_rationale: bool = True
    allowed_sources: list[str] = Field(
        default_factory=lambda: ["skill", "agent", "api", "ui", "harness"]
    )
    auto_approve_on_event: bool = False

    @field_validator("allowed_wall_sides")
    @classmethod
    def _enforce_public_side_only(cls, value: list[WallSide]) -> list[WallSide]:
        # Hard ADR-003 MNPI barrier: automated agent may NEVER auto-approve private_side or above_the_wall
        for ws in value:
            if ws != WallSide.public_side:
                raise ValueError(
                    "Information barrier: Bounded Subscription Approval Agent is restricted to public_side only"
                )
        return value or [WallSide.public_side]

    @field_validator("allowed_read_acl_groups")
    @classmethod
    def _forbid_mnpi_groups(cls, value: list[str]) -> list[str]:
        forbidden_prefixes = ("mnpi-", "private-credit", "custodian-legal", "compliance-")
        for grp in value:
            low = grp.strip().lower()
            if any(low.startswith(pref) for pref in forbidden_prefixes):
                raise ValueError(
                    f"Restricted/MNPI group '{grp}' cannot be added to automated approval bounds"
                )
        return list(dict.fromkeys(g.strip() for g in value if g and g.strip()))


class SubscriptionApprovalBoundsPatch(BaseModel):
    """Partial steward-controlled update to `SubscriptionApprovalBounds`."""

    require_within_skill_wall: bool | None = None
    allowed_ops: list[Literal["upsert", "delete"]] | None = None
    allowed_target_types: list[
        Literal["entity", "knowledge_item", "topic", "wiki_page", "claim_slice"]
    ] | None = None
    disallow_wildcard_targets: bool | None = None
    allowed_read_acl_groups: list[str] | None = None
    max_active_subscriptions_per_skill: int | None = Field(default=None, ge=1, le=100)
    max_items_per_change_set: int | None = Field(default=None, ge=1, le=10)
    require_non_empty_rationale: bool | None = None
    allowed_sources: list[str] | None = None
    auto_approve_on_event: bool | None = None


class BoundCheckResult(BaseModel):
    """Result of evaluating a single policy bound on a proposed subscription change set."""

    rule: str
    passed: bool
    detail: str


class SubscriptionApprovalDecision(BaseModel):
    """Auditable decision record emitted by the Bounded Subscription Approval Agent."""

    decision_id: str = Field(default_factory=lambda: f"sdec-{uuid.uuid4().hex[:10]}")
    change_id: str
    skill_id: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    op: str | None = None
    wall_side: str | None = None
    decision: Literal["approved", "escalated", "dry_run_would_approve", "skipped"]
    summary: str
    checks: list[BoundCheckResult] = Field(default_factory=list)
    decided_at: str = Field(default_factory=lambda: format_utc(utc_now()) or "")
    dry_run: bool = False
    event_id: str | None = None


class BoundedSubscriptionApprovalAgent:
    """Event-driven bounded agent that evaluates & auto-approves in-bounds skill subscription proposals."""

    def __init__(
        self,
        *,
        get_skills: Callable[[], Any],
        get_versions: Callable[[], Any],
        bounds: SubscriptionApprovalBounds | None = None,
        agent_principal: Principal | None = None,
        max_audit: int = 200,
    ) -> None:
        self._get_skills = get_skills
        self._get_versions = get_versions
        env_auto = (os.environ.get("LAKE_AUTO_APPROVE_SKILL_SUBSCRIPTIONS") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._bounds = bounds or SubscriptionApprovalBounds(auto_approve_on_event=env_auto)
        self._principal = agent_principal or make_approval_agent_principal()
        self._cursor: str | None = None
        self._audit: deque[SubscriptionApprovalDecision] = deque(maxlen=max_audit)

    @property
    def principal(self) -> Principal:
        return self._principal

    @property
    def bounds(self) -> SubscriptionApprovalBounds:
        return self._bounds

    @property
    def cursor(self) -> str | None:
        return self._cursor

    def update_bounds(self, patch: SubscriptionApprovalBoundsPatch) -> SubscriptionApprovalBounds:
        merged = self._bounds.model_dump()
        for k, v in patch.model_dump(exclude_none=True).items():
            merged[k] = v
        self._bounds = SubscriptionApprovalBounds.model_validate(merged)
        return self._bounds

    def status(self) -> dict[str, Any]:
        return {
            "agent_id": self._principal.user_id,
            "display_name": self._principal.display_name,
            "wall_side": self._principal.wall_side.value,
            "groups": sorted(self._principal.groups),
            "cursor": self._cursor,
            "bounds": self._bounds.model_dump(mode="json"),
            "recent_decisions": [d.model_dump(mode="json") for d in reversed(self._audit)],
            "decision_count": len(self._audit),
        }

    # ------------------------------------------------------------------
    # Deterministic Policy Bound Evaluation (Authoritative Server Data)
    # ------------------------------------------------------------------

    async def evaluate_change_set(
        self, cs: ChangeSet
    ) -> tuple[bool, list[BoundCheckResult], dict[str, Any]]:
        """Evaluate every configured policy bound against the authoritative `ChangeSet` and live store."""
        skills = self._get_skills()
        versions = self._get_versions()
        b = self._bounds
        checks: list[BoundCheckResult] = []
        meta: dict[str, Any] = {
            "skill_id": None,
            "target_type": None,
            "target_id": None,
            "op": None,
            "wall_side": None,
        }

        # 1. Pure skill_subscription change set within max_items_per_change_set
        only_subs = bool(cs.items) and all(it.record_type == "skill_subscription" for it in cs.items)
        within_item_cap = len(cs.items) <= b.max_items_per_change_set
        checks.append(
            BoundCheckResult(
                rule="single_record_type_skill_subscription",
                passed=only_subs and within_item_cap,
                detail=(
                    f"{len(cs.items)} skill_subscription item(s) (limit {b.max_items_per_change_set})"
                    if only_subs and within_item_cap
                    else f"Expected <= {b.max_items_per_change_set} pure skill_subscription item(s)"
                ),
            )
        )

        # 2. Delegated approval rule must explicitly opt in (fail-closed intersection on ChangeSet)
        can_approve, why, _ = versions._can_approve(self._principal, cs)
        delegated_ok = APPROVAL_AGENT_GROUP in (cs.delegated_approver_groups or []) and can_approve
        checks.append(
            BoundCheckResult(
                rule="delegated_rule_authorized",
                passed=delegated_ok,
                detail=(
                    "Rule explicitly delegates approval to subscription-approval-agents"
                    if delegated_ok
                    else (why or "Change set rule does not delegate approval to bounded agent")
                ),
            )
        )

        # 3. Change source allowed
        src_ok = cs.source in b.allowed_sources
        checks.append(
            BoundCheckResult(
                rule="source_allowed",
                passed=src_ok,
                detail=f"source='{cs.source}' {'in' if src_ok else 'not in'} allowed_sources",
            )
        )

        if not cs.items:
            return False, checks, meta

        # Evaluate every item (typically 1)
        item = cs.items[0]
        rec = item.after or item.before or item.payload or {}
        skill_id = normalize_skill_slug(str(rec.get("skill_id") or ""))
        target_type = str(rec.get("target_type") or "")
        target_id = str(rec.get("target_id") or "")
        wall_raw = str(item.wall_side_after or item.wall_side_before or rec.get("wall_side") or "public_side")
        acl_groups = list(item.read_acl_after or rec.get("read_acl_groups") or [])
        if item.op == "upsert":
            rationale = str(rec.get("rationale") or "").strip()
        else:
            raw_reason = str(cs.reason or "").strip()
            rationale = "" if raw_reason.startswith("Remove subscription ") else raw_reason

        meta.update(
            {
                "skill_id": skill_id or None,
                "target_type": target_type or None,
                "target_id": target_id or None,
                "op": item.op,
                "wall_side": wall_raw,
            }
        )

        # 4. Operation allowed (e.g. upsert only; deletes escalate to human stewards)
        op_ok = all(it.op in b.allowed_ops for it in cs.items)
        checks.append(
            BoundCheckResult(
                rule="op_allowed",
                passed=op_ok,
                detail=f"op='{item.op}' {'allowed' if op_ok else 'requires human steward review'}",
            )
        )

        # 5. Wall side strictly public_side
        try:
            eff_wall = WallSide(wall_raw)
        except Exception:
            eff_wall = WallSide.private_side
        wall_ok = eff_wall in b.allowed_wall_sides and eff_wall == WallSide.public_side
        checks.append(
            BoundCheckResult(
                rule="wall_side_public",
                passed=wall_ok,
                detail=f"wall_side='{eff_wall.value}' (bounded to public_side)",
            )
        )

        # 6. Skill exists on public_side and target wall matches skill wall
        resolved_skill = await skills.resolve_skill(skill_id, self._principal) if skill_id else None
        within_wall = (
            resolved_skill is not None
            and resolved_skill.wall_side == WallSide.public_side
            and (not b.require_within_skill_wall or eff_wall == resolved_skill.wall_side)
        )
        checks.append(
            BoundCheckResult(
                rule="within_skill_wall",
                passed=within_wall,
                detail=(
                    f"Skill '{skill_id}' verified on {resolved_skill.wall_side.value}"
                    if within_wall and resolved_skill is not None
                    else f"Skill '{skill_id}' unavailable or crosses skill wall boundary"
                ),
            )
        )

        # 7. Target type allowed
        tt_ok = target_type in b.allowed_target_types
        checks.append(
            BoundCheckResult(
                rule="target_type_allowed",
                passed=tt_ok,
                detail=f"target_type='{target_type}' {'allowed' if tt_ok else 'escalated to human steward'}",
            )
        )

        # 8. Wildcard targets disallowed
        wild_ok = not (b.disallow_wildcard_targets and target_id.strip() == "*")
        checks.append(
            BoundCheckResult(
                rule="no_wildcard_target",
                passed=wild_ok,
                detail=(
                    f"target_id='{target_id}' is explicitly scoped"
                    if wild_ok
                    else "Wildcard target '*' requires human steward sign-off"
                ),
            )
        )

        # 9. Read ACL groups strictly within public allowlist
        allowed_acl_set = set(b.allowed_read_acl_groups)
        extra_groups = sorted(set(acl_groups) - allowed_acl_set)
        acl_ok = bool(acl_groups) and not extra_groups
        checks.append(
            BoundCheckResult(
                rule="acl_within_bounds",
                passed=acl_ok,
                detail=(
                    f"read_acl_groups={acl_groups} within public allowlist"
                    if acl_ok
                    else f"Restricted/unallowlisted read ACL groups: {extra_groups or '(empty)'}"
                ),
            )
        )

        # 10. Active subscription cap per skill (prevents unbounded context bloat)
        active_subs = await skills.store.list_skill_subscriptions(
            principal=None, skill_id=skill_id, active_only=True
        )
        is_update_existing = any(s.subscription_id == item.record_id for s in active_subs)
        cap_ok = is_update_existing or len(active_subs) < b.max_active_subscriptions_per_skill
        checks.append(
            BoundCheckResult(
                rule="subscription_cap",
                passed=cap_ok,
                detail=f"{len(active_subs)}/{b.max_active_subscriptions_per_skill} active subscriptions on '{skill_id}'",
            )
        )

        # 11. Rationale present
        rat_ok = (not b.require_non_empty_rationale) or bool(rationale)
        checks.append(
            BoundCheckResult(
                rule="rationale_present",
                passed=rat_ok,
                detail="Rationale provided" if rat_ok else "Missing rationale (escalated for steward review)",
            )
        )

        all_passed = all(c.passed for c in checks)
        return all_passed, checks, meta

    async def process_change_set(
        self,
        change_id: str,
        *,
        dry_run: bool = False,
        event_id: str | None = None,
    ) -> SubscriptionApprovalDecision:
        """Evaluate one proposal and approve (if in bounds & not dry_run) or escalate to stewards."""
        skills = self._get_skills()
        versions = self._get_versions()
        try:
            cs = versions.get(change_id, self._principal)
        except Exception:
            dec = SubscriptionApprovalDecision(
                change_id=change_id,
                decision="skipped",
                summary="Proposal not visible to public_side bounded agent (MNPI or missing)",
                dry_run=dry_run,
                event_id=event_id,
            )
            self._audit.append(dec)
            return dec

        if cs.status != "proposed":
            dec = SubscriptionApprovalDecision(
                change_id=change_id,
                decision="skipped",
                summary=f"Already {cs.status}",
                dry_run=dry_run,
                event_id=event_id,
            )
            self._audit.append(dec)
            return dec

        passed, checks, meta = await self.evaluate_change_set(cs)
        if not passed:
            failed_rules = [c.rule for c in checks if not c.passed]
            dec = SubscriptionApprovalDecision(
                change_id=cs.change_id,
                skill_id=meta["skill_id"],
                target_type=meta["target_type"],
                target_id=meta["target_id"],
                op=meta["op"],
                wall_side=meta["wall_side"],
                decision="escalated",
                summary=f"Escalated to human steward (failed: {', '.join(failed_rules)})",
                checks=checks,
                dry_run=dry_run,
                event_id=event_id,
            )
            self._audit.append(dec)
            return dec

        if dry_run:
            dec = SubscriptionApprovalDecision(
                change_id=cs.change_id,
                skill_id=meta["skill_id"],
                target_type=meta["target_type"],
                target_id=meta["target_id"],
                op=meta["op"],
                wall_side=meta["wall_side"],
                decision="dry_run_would_approve",
                summary="Dry run: all policy bounds satisfied; would auto-approve",
                checks=checks,
                dry_run=True,
                event_id=event_id,
            )
            self._audit.append(dec)
            return dec

        comment = (
            f"Auto-approved by {self._principal.user_id} within policy bounds "
            f"(public_side, within_skill_wall, op={meta['op']}, target={meta['target_type']}:{meta['target_id']})"
        )
        merged = await versions.approve(cs.change_id, self._principal, comment=comment)
        if merged.status == "merged" and meta["skill_id"]:
            item = merged.items[0]
            rec = item.after or item.before or {}
            await skills.notify_skill_change(
                skill_ids=[meta["skill_id"]],
                change_kind="subscription_changed",
                target_type=str(meta["target_type"] or "skill_subscription"),
                target_id=str(meta["target_id"] or item.record_id or ""),
                wall_side=WallSide.public_side,
                read_acl_groups=list(rec.get("read_acl_groups") or ["firm-all"]),
                resources_list_changed=True,
                mutation_id=f"{merged.change_id}:0:skill_subscription",
            )

        dec = SubscriptionApprovalDecision(
            change_id=merged.change_id,
            skill_id=meta["skill_id"],
            target_type=meta["target_type"],
            target_id=meta["target_id"],
            op=meta["op"],
            wall_side=meta["wall_side"],
            decision="approved",
            summary="Auto-approved within policy bounds and merged",
            checks=checks,
            dry_run=False,
            event_id=event_id,
        )
        self._audit.append(dec)
        return dec

    async def run_once(
        self,
        *,
        dry_run: bool = False,
        reset_cursor: bool = False,
        include_open_backlog: bool = True,
    ) -> dict[str, Any]:
        """Poll `lake.proposal.created` (`record_types=["skill_subscription"]`) and evaluate proposals."""
        skills = self._get_skills()
        versions = self._get_versions()

        poll_res = await skills.poll_events(
            EVENT_PROPOSAL_CREATED,
            self._principal,
            arguments={"record_types": ["skill_subscription"]},
            cursor=None if reset_cursor else self._cursor,
            limit=100,
        )
        if not dry_run:
            self._cursor = poll_res.cursor

        candidates: list[tuple[str, str | None]] = []
        seen_ids: set[str] = set()
        for occ in poll_res.events:
            cid = str(occ.data.get("change_id") or "")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                candidates.append((cid, occ.eventId))

        # Backfill open public-side skill_subscription proposals when requested or on truncation
        if include_open_backlog or poll_res.truncated or reset_cursor:
            open_cs = versions.list_visible(
                self._principal, statuses=["proposed"], include_implicit=False, limit=200
            )
            for cs in open_cs:
                if cs.change_id in seen_ids:
                    continue
                if any(it.record_type == "skill_subscription" for it in cs.items):
                    seen_ids.add(cs.change_id)
                    candidates.append((cs.change_id, None))

        decisions: list[SubscriptionApprovalDecision] = []
        for cid, ev_id in candidates:
            dec = await self.process_change_set(cid, dry_run=dry_run, event_id=ev_id)
            decisions.append(dec)

        return {
            "agent_id": self._principal.user_id,
            "dry_run": dry_run,
            "events_polled": poll_res.count,
            "truncated": poll_res.truncated,
            "cursor": self._cursor or poll_res.cursor,
            "evaluated": len(decisions),
            "approved": sum(1 for d in decisions if d.decision == "approved"),
            "would_approve": sum(1 for d in decisions if d.decision == "dry_run_would_approve"),
            "escalated": sum(1 for d in decisions if d.decision == "escalated"),
            "skipped": sum(1 for d in decisions if d.decision == "skipped"),
            "decisions": [d.model_dump(mode="json") for d in decisions],
        }

    async def on_lake_event(self, envelope: LakeEventEnvelope) -> None:
        """Optional live event hook on `SkillContextService.register_event_hook`."""
        if not self._bounds.auto_approve_on_event:
            return
        if envelope.name != EVENT_PROPOSAL_CREATED:
            return
        if envelope.wall_side != WallSide.public_side:
            return
        rtypes = envelope.payload.get("record_types") or []
        if "skill_subscription" not in rtypes:
            return
        change_id = str(envelope.payload.get("change_id") or "")
        if not change_id:
            return
        await self.process_change_set(change_id, dry_run=False, event_id=envelope.event_id)
