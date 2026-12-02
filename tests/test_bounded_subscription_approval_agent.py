"""End-to-end tests for Bounded Subscription Approval Agent (ADR-010 / SEP-3415)."""

from __future__ import annotations

from typing import Any

import pytest

from context_agents.subscription_approver import (
    SubscriptionApprovalBounds,
    make_approval_agent_principal,
)
from context_core.exceptions import AuthorizationError
from context_core.models import WallSide

from conftest import mock_headers

STEWARD = mock_headers("user:fund-steward")
PUBLIC_ANALYST = mock_headers("user:public-analyst")
PRIVATE_DEAL = mock_headers("user:private-deal-team")


@pytest.mark.asyncio
async def test_bounded_agent_dry_run_then_auto_approves_in_bounds_proposal(api_client: Any) -> None:
    # 1. Skill requests an in-bounds public-side knowledge_item chunk subscription
    skill_headers = mock_headers(
        "user:public-analyst",
        extra={"X-Change-Source": "skill", "X-Agent-Id": "skill:crm-fund-mapping", "X-Run-Id": "run-ba-1"},
    )
    r_req = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=skill_headers,
        json={
            "subscription_id": "sub-crm-bounded-ok",
            "target_type": "knowledge_item",
            "target_id": "kf:dag-live-admin-nav",
            "section_ids": ["live-query-contract"],
            "rationale": "CRM skill needs public NAV query contract for LP onboarding Q&A",
        },
    )
    assert r_req.status_code == 202
    change_id = r_req.json()["change_id"]

    # Non-steward cannot run the approval agent or change its bounds
    r_forbid = await api_client.post(
        "/api/v1/skills/approval-agent/run",
        headers=PUBLIC_ANALYST,
        json={"dry_run": True},
    )
    assert r_forbid.status_code == 403

    # 2. Steward dry-run evaluates proposal without merging it
    r_dry = await api_client.post(
        "/api/v1/skills/approval-agent/run",
        headers=STEWARD,
        json={"dry_run": True},
    )
    assert r_dry.status_code == 200
    dry_body = r_dry.json()
    assert dry_body["dry_run"] is True
    assert dry_body["approved"] == 0
    assert dry_body["would_approve"] >= 1
    dec_dry = next(d for d in dry_body["decisions"] if d["change_id"] == change_id)
    assert dec_dry["decision"] == "dry_run_would_approve"
    assert all(c["passed"] for c in dec_dry["checks"])

    # Still pending after dry run
    r_props = await api_client.get("/api/v1/skills/proposals?skill_id=crm-fund-mapping", headers=STEWARD)
    assert r_props.status_code == 200
    assert any(p["change_id"] == change_id for p in r_props.json()["proposals"])

    # 3. Steward live sweep auto-approves within bounds and activates subscription
    r_live = await api_client.post(
        "/api/v1/skills/approval-agent/run",
        headers=STEWARD,
        json={"dry_run": False},
    )
    assert r_live.status_code == 200
    live_body = r_live.json()
    assert live_body["approved"] >= 1
    assert live_body["cursor"].startswith("evt:")
    dec_live = next(d for d in live_body["decisions"] if d["change_id"] == change_id)
    assert dec_live["decision"] == "approved"
    assert dec_live["skill_id"] == "crm-fund-mapping"

    # Subscription is now live in pull_skill_context and recorded as approved by agent:subscription-approver
    r_pull = await api_client.get("/api/v1/skills/crm-fund-mapping/context", headers=PUBLIC_ANALYST)
    assert r_pull.status_code == 200
    assert any(it["subscription_id"] == "sub-crm-bounded-ok" for it in r_pull.json()["items"])

    r_cs = await api_client.get(f"/api/v1/change-sets/{change_id}", headers=STEWARD)
    assert r_cs.status_code == 200
    cs_data = r_cs.json()["change_set"]
    assert cs_data["status"] == "merged"
    assert cs_data["merged_by"] == "agent:subscription-approver"


@pytest.mark.asyncio
async def test_bounded_agent_escalates_out_of_bounds_proposals(api_client: Any) -> None:
    skill_headers = mock_headers(
        "user:public-analyst",
        extra={"X-Change-Source": "skill", "X-Agent-Id": "skill:crm-fund-mapping"},
    )

    # A. Out-of-bounds: wildcard claim_slice (`target_id="*"`)
    r_wild = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=skill_headers,
        json={
            "subscription_id": "sub-crm-wildcard-escalate",
            "target_type": "claim_slice",
            "target_id": "*",
            "rationale": "Want every claim in the firm",
        },
    )
    assert r_wild.status_code == 202
    wild_cid = r_wild.json()["change_id"]

    # B. Out-of-bounds: missing rationale
    r_norat = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=skill_headers,
        json={
            "subscription_id": "sub-crm-no-rationale",
            "target_type": "topic",
            "target_id": "client-commercial",
            "rationale": "",
        },
    )
    assert r_norat.status_code == 202
    norat_cid = r_norat.json()["change_id"]

    # C. Out-of-bounds: destructive DELETE (unsubscribe request by non-steward)
    # First steward pins a subscription so non-steward can propose removing it
    r_pin = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=STEWARD,
        json={
            "subscription_id": "sub-crm-protected-pin",
            "target_type": "topic",
            "target_id": "client-commercial",
            "rationale": "Steward baseline pin",
        },
    )
    assert r_pin.status_code == 201

    r_del_req = await api_client.delete(
        "/api/v1/skills/crm-fund-mapping/subscriptions/sub-crm-protected-pin?rationale=Try+auto+delete",
        headers=skill_headers,
    )
    assert r_del_req.status_code == 202
    del_cid = r_del_req.json()["change_id"]

    # Run bounded agent sweep -> ALL THREE must be escalated, ZERO auto-approved
    r_sweep = await api_client.post(
        "/api/v1/skills/approval-agent/run",
        headers=STEWARD,
        json={"dry_run": False},
    )
    assert r_sweep.status_code == 200
    sweep = r_sweep.json()
    by_cid = {d["change_id"]: d for d in sweep["decisions"]}

    assert by_cid[wild_cid]["decision"] == "escalated"
    wild_failed = {c["rule"] for c in by_cid[wild_cid]["checks"] if not c["passed"]}
    assert {"target_type_allowed", "no_wildcard_target"} <= wild_failed

    assert by_cid[norat_cid]["decision"] == "escalated"
    norat_failed = {c["rule"] for c in by_cid[norat_cid]["checks"] if not c["passed"]}
    assert "rationale_present" in norat_failed

    assert by_cid[del_cid]["decision"] == "escalated"
    del_failed = {c["rule"] for c in by_cid[del_cid]["checks"] if not c["passed"]}
    assert "op_allowed" in del_failed

    # All three remain pending for human steward review
    for cid in (wild_cid, norat_cid, del_cid):
        r_cs = await api_client.get(f"/api/v1/change-sets/{cid}", headers=STEWARD)
        assert r_cs.json()["change_set"]["status"] == "proposed"


@pytest.mark.asyncio
async def test_live_auto_approve_on_event_and_mnpi_privilege_isolation(api_client: Any, api_app: Any) -> None:
    # Enable live event-driven auto-approval via steward PUT /bounds
    r_cfg = await api_client.put(
        "/api/v1/skills/approval-agent/bounds",
        headers=STEWARD,
        json={"auto_approve_on_event": True},
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["bounds"]["auto_approve_on_event"] is True

    skill_headers = mock_headers(
        "user:public-analyst",
        extra={"X-Change-Source": "skill", "X-Agent-Id": "skill:gips-portfolio-reporting"},
    )
    # Submitting an in-bounds public subscription now wakes on_lake_event and merges immediately
    r_req = await api_client.post(
        "/api/v1/skills/gips-portfolio-reporting/subscriptions",
        headers=skill_headers,
        json={
            "subscription_id": "sub-gips-auto-live",
            "target_type": "entity",
            "target_id": "veh:alpha-credit-offshore-lp",
            "rationale": "Auto-approved live event test for GIPS composite reporting",
        },
    )
    assert r_req.status_code == 202
    cid = r_req.json()["change_id"]

    # Confirm the live hook auto-approved and merged it!
    r_cs = await api_client.get(f"/api/v1/change-sets/{cid}", headers=STEWARD)
    assert r_cs.status_code == 200
    assert r_cs.json()["change_set"]["status"] == "merged"
    assert r_cs.json()["change_set"]["merged_by"] == "agent:subscription-approver"

    # Confirm agent status exposes audit trail
    r_status = await api_client.get("/api/v1/skills/approval-agent", headers=PUBLIC_ANALYST)
    assert r_status.status_code == 200
    status = r_status.json()
    assert status["agent_id"] == "agent:subscription-approver"
    assert status["wall_side"] == "public_side"
    assert any(d["change_id"] == cid and d["decision"] == "approved" for d in status["recent_decisions"])

    # Hard MNPI/privilege isolation: agent CANNOT approve a privileged claim push even directly
    r_push = await api_client.post(
        "/api/v1/skills/gips-portfolio-reporting/push",
        headers=skill_headers,
        json={
            "title": "Attempt privileged fact push",
            "claims": [
                {
                    "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                    "predicate": "has_gips_composite_status",
                    "object_value": "Verified",
                    "epistemic_status": "approved_fact",
                }
            ],
        },
    )
    assert r_push.status_code == 202
    claim_cid = r_push.json()["change_id"]

    versions = api_app.state.runtime.registry.versions
    with pytest.raises(AuthorizationError):
        await versions.approve(claim_cid, make_approval_agent_principal(), "Must fail closed")

    # Bounds model itself rejects private_side or MNPI groups at validation time
    with pytest.raises(Exception):
        SubscriptionApprovalBounds(allowed_wall_sides=[WallSide.private_side])
    with pytest.raises(Exception):
        SubscriptionApprovalBounds(allowed_read_acl_groups=["firm-all", "mnpi-project-cobalt"])
