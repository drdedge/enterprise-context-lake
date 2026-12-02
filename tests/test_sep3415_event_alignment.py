"""End-to-end tests for SEP-3415 Event Alignment, Durable EventLogPort & Webhook Guardrails (ADR-010)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from context_adapters.event_log import SqliteEventLog
from context_core.events import (
    EVENT_CONFLICT_OPENED,
    EVENT_PROPOSAL_CREATED,
    EVENT_SKILL_CONTEXT_CHANGED,
    LakeEventEnvelope,
    SkillContextChangedPayload,
    format_cursor,
    make_event_id,
    parse_cursor,
)
from context_core.exceptions import AuthorizationError, ValidationError
from context_core.models import WallSide
from context_mcp.events_adapter import maybe_mount_mcp_events, validate_webhook_target
from context_mcp.server import create_primitive_mcp_server

from conftest import mock_headers

STEWARD = mock_headers("user:fund-steward")
PUBLIC_ANALYST = mock_headers("user:public-analyst")
PRIVATE_DEAL = mock_headers("user:private-deal-team")


# ---------------------------------------------------------------------------
# 1. Durable SqliteEventLog Restart Parity & Exact `truncated` Detection
# ---------------------------------------------------------------------------


def test_sqlite_event_log_persists_across_restarts_and_tracks_truncation(tmp_path: Path) -> None:
    log_path = tmp_path / "lake.events.sqlite3"
    log = SqliteEventLog(log_path, max_events=3)

    seqs: list[int] = []
    for i in range(5):
        payload = SkillContextChangedPayload(
            skill_id="cashflow-wire-reconciliation",
            change_kind="claim_written",
            target_type="entity",
            target_id=f"fund:test-{i}",
            data_epoch=i + 1,
            resource_uris=["context://skills/cashflow-wire-reconciliation/context"],
        ).model_dump(mode="json")
        stored = log.append(
            LakeEventEnvelope(
                event_id=make_event_id("skill_context", f"mut-{i}"),
                name=EVENT_SKILL_CONTEXT_CHANGED,
                data_epoch=i + 1,
                payload=payload,
            )
        )
        seqs.append(stored.seq)

    assert seqs == [1, 2, 3, 4, 5]
    assert log.latest_seq() == 5
    assert log.min_seq() == 3  # 1 and 2 evicted
    log.close()

    # Reopen from disk — cursors and eviction watermark must survive restart
    reopened = SqliteEventLog(log_path, max_events=3)
    try:
        assert reopened.latest_seq() == 5
        assert reopened.min_seq() == 3

        # Cursor predating evicted seq=2 -> truncated=True
        rows_old, latest_old, trunc_old = reopened.query_since(since_seq=1)
        assert trunc_old is True
        assert latest_old == 5
        assert [r.seq for r in rows_old] == [3, 4, 5]

        # Cursor at seq=3 (retained) -> truncated=False
        rows_ok, latest_ok, trunc_ok = reopened.query_since(since_seq=3)
        assert trunc_ok is False
        assert latest_ok == 5
        assert [r.seq for r in rows_ok] == [4, 5]

        # Cursor ahead of server (e.g. caller points at reset server) -> truncated=True
        rows_future, latest_future, trunc_future = reopened.query_since(since_seq=999)
        assert trunc_future is True
        assert latest_future == 5
        assert [r.seq for r in rows_future] == [3, 4, 5]

        # Opaque cursor round-trip
        cur = format_cursor(5, epoch=12)
        assert cur == "evt:12:5"
        assert parse_cursor(cur) == 5
        assert parse_cursor("5") == 5
        assert parse_cursor(5) == 5
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# 2. Event Catalog + 3 Canonical Event Types (`proposal`, `skill_context`, `conflict`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sep3415_catalog_and_three_canonical_event_types(api_client: Any) -> None:
    # A. Catalog matches SEP-3415 events/list shape (webhooks off by default)
    r_cat = await api_client.get("/api/v1/events/catalog", headers=PUBLIC_ANALYST)
    assert r_cat.status_code == 200
    cat = r_cat.json()
    assert cat["extension"] == "io.modelcontextprotocol/events"
    by_name = {e["name"]: e for e in cat["events"]}
    assert set(by_name) == {
        EVENT_SKILL_CONTEXT_CHANGED,
        EVENT_PROPOSAL_CREATED,
        EVENT_CONFLICT_OPENED,
    }
    for ev_def in by_name.values():
        assert ev_def["delivery"] == ["poll", "push"]
        assert "properties" in ev_def["inputSchema"]
        assert "properties" in ev_def["payloadSchema"]

    # Establish initial cursor on proposal stream
    r_init = await api_client.post(
        "/api/v1/events/poll",
        headers=STEWARD,
        json={"name": EVENT_PROPOSAL_CREATED, "arguments": {"record_types": ["skill_subscription"]}},
    )
    assert r_init.status_code == 200
    prop_cursor = r_init.json()["cursor"]
    assert prop_cursor.startswith("evt:")
    assert r_init.json()["truncated"] is False

    # B. Skill requests a subscription -> emits `lake.proposal.created` for bounded approval agents
    skill_headers = mock_headers(
        "user:public-analyst",
        extra={"X-Change-Source": "skill", "X-Agent-Id": "skill:crm-fund-mapping", "X-Run-Id": "run-ev-1"},
    )
    r_req = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=skill_headers,
        json={
            "subscription_id": "sub-crm-sep3415-test",
            "target_type": "knowledge_item",
            "target_id": "kf:dag-live-admin-nav",
            "section_ids": ["live-query-contract"],
            "rationale": "Sensitive free-form text that must not ride on wire events",
        },
    )
    assert r_req.status_code == 202
    change_id = r_req.json()["change_id"]

    r_prop_poll = await api_client.post(
        "/api/v1/events/poll",
        headers=STEWARD,
        json={
            "name": EVENT_PROPOSAL_CREATED,
            "arguments": {"record_types": ["skill_subscription"], "skill_id": "crm-fund-mapping"},
            "cursor": prop_cursor,
        },
    )
    assert r_prop_poll.status_code == 200
    prop_feed = r_prop_poll.json()
    assert prop_feed["count"] == 1
    assert prop_feed["truncated"] is False
    occ = prop_feed["events"][0]
    assert occ["eventId"] == make_event_id("proposal", change_id)
    assert occ["name"] == EVENT_PROPOSAL_CREATED
    assert occ["cursor"].startswith("evt:")
    assert occ["data"]["change_id"] == change_id
    assert occ["data"]["skill_id"] == "crm-fund-mapping"
    assert occ["data"]["approvers"] == ["steward"]
    assert occ["data"]["scope_summary"]["within_skill_wall"] is True
    # Pointer-only guardrail: no raw rationale / no ACL metadata on wire
    assert "rationale" not in occ["data"]
    assert "read_acl_groups" not in occ["data"]
    assert "Sensitive free-form" not in str(occ)

    # Re-polling from the returned cursor returns 0 events
    r_prop_empty = await api_client.post(
        "/api/v1/events/poll",
        headers=STEWARD,
        json={
            "name": EVENT_PROPOSAL_CREATED,
            "arguments": {"record_types": ["skill_subscription"]},
            "cursor": prop_feed["cursor"],
        },
    )
    assert r_prop_empty.status_code == 200
    assert r_prop_empty.json()["count"] == 0
    assert r_prop_empty.json()["nextPollMs"] == 5000

    # C. Steward approves proposal -> emits `lake.skill_context.changed` with opaque cursor
    r_sk_init = await api_client.get("/api/v1/skills/crm-fund-mapping/changes", headers=PUBLIC_ANALYST)
    assert r_sk_init.status_code == 200
    sk_cursor = r_sk_init.json()["cursor"]
    assert sk_cursor.startswith("evt:")

    r_app = await api_client.post(
        f"/api/v1/change-sets/{change_id}/approve",
        headers=STEWARD,
        json={"comment": "Auto-bounded check passed"},
    )
    assert r_app.status_code == 200

    r_sk_after = await api_client.get(
        f"/api/v1/skills/crm-fund-mapping/changes?since_cursor={sk_cursor}",
        headers=PUBLIC_ANALYST,
    )
    assert r_sk_after.status_code == 200
    sk_feed = r_sk_after.json()
    assert sk_feed["count"] >= 1
    assert sk_feed["truncated"] is False
    ev0 = sk_feed["events"][0]
    assert ev0["change_kind"] == "subscription_changed"
    assert ev0["eventId"].startswith("evt_skill_context_")
    assert "wall_side" not in ev0
    assert "read_acl_groups" not in ev0
    assert "summary" not in ev0

    # D. Competing claim write -> emits `lake.conflict.opened` with affected_skills
    r_conf_init = await api_client.post(
        "/api/v1/events/poll",
        headers=STEWARD,
        json={"name": EVENT_CONFLICT_OPENED, "arguments": {"entity_key": "veh:alpha-credit-offshore-lp"}},
    )
    assert r_conf_init.status_code == 200
    conf_cursor = r_conf_init.json()["cursor"]

    r_claim1 = await api_client.post(
        "/api/v1/claims",
        headers=STEWARD,
        json={
            "subject_canonical_key": "veh:alpha-credit-offshore-lp",
            "predicate": "has_settlement_cutoff",
            "object_value": "14:00 EST",
            "context_purpose": "wire_settlement",
            "epistemic_status": "approved_fact",
            "source_system": "admin_portal",
        },
    )
    assert r_claim1.status_code in (200, 201)

    r_claim = await api_client.post(
        "/api/v1/claims",
        headers=STEWARD,
        json={
            "subject_canonical_key": "veh:alpha-credit-offshore-lp",
            "predicate": "has_settlement_cutoff",
            "object_value": "16:00 EST",
            "context_purpose": "wire_settlement",
            "epistemic_status": "approved_fact",
            "source_system": "wire_ops_feed",
        },
    )
    assert r_claim.status_code in (200, 201)
    claim_body = r_claim.json()
    assert claim_body["conflict_detected"] is True
    assert claim_body["conflict_set_id"]

    r_conf_poll = await api_client.post(
        "/api/v1/events/poll",
        headers=STEWARD,
        json={
            "name": EVENT_CONFLICT_OPENED,
            "arguments": {"entity_key": "veh:alpha-credit-offshore-lp"},
            "cursor": conf_cursor,
        },
    )
    assert r_conf_poll.status_code == 200
    conf_feed = r_conf_poll.json()
    assert conf_feed["count"] == 1
    c_occ = conf_feed["events"][0]
    assert c_occ["eventId"] == make_event_id("conflict", claim_body["conflict_set_id"])
    assert c_occ["data"]["conflict_set_id"] == claim_body["conflict_set_id"]
    assert c_occ["data"]["predicate"] == "has_settlement_cutoff"
    assert "cashflow-wire-reconciliation" in c_occ["data"]["affected_skills"]
    # Claim value must NEVER ride on the wire payload
    assert "16:00 EST" not in str(c_occ)


# ---------------------------------------------------------------------------
# 3. Deterministic Deduplication Across Overlapping Skills + MNPI Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_mutation_event_id_dedup_and_mnpi_event_isolation(api_client: Any) -> None:
    # Pin same public entity to two different skills so one mutation notifies both
    r_pin = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=STEWARD,
        json={
            "subscription_id": "sub-crm-alpha-shared-watch",
            "target_type": "entity",
            "target_id": "veh:alpha-credit-offshore-lp",
            "rationale": "Watch alpha offshore for shared dedup test",
        },
    )
    assert r_pin.status_code == 201

    r_cur = await api_client.post(
        "/api/v1/events/poll",
        headers=PUBLIC_ANALYST,
        json={"name": EVENT_SKILL_CONTEXT_CHANGED},
    )
    cur0 = r_cur.json()["cursor"]

    # Write a public observation on veh:alpha-credit-offshore-lp (watched by cashflow + crm)
    r_w = await api_client.post(
        "/api/v1/claims",
        headers=STEWARD,
        json={
            "subject_canonical_key": "veh:alpha-credit-offshore-lp",
            "predicate": "has_reporting_note",
            "object_value": "Q4 statement verified",
            "context_purpose": "reporting",
            "epistemic_status": "approved_fact",
            "source_system": "ops",
        },
    )
    assert r_w.status_code in (200, 201)

    r_cf = await api_client.post(
        "/api/v1/events/poll",
        headers=PUBLIC_ANALYST,
        json={
            "name": EVENT_SKILL_CONTEXT_CHANGED,
            "arguments": {"skill_id": "cashflow-wire-reconciliation"},
            "cursor": cur0,
        },
    )
    r_crm = await api_client.post(
        "/api/v1/events/poll",
        headers=PUBLIC_ANALYST,
        json={
            "name": EVENT_SKILL_CONTEXT_CHANGED,
            "arguments": {"skill_id": "crm-fund-mapping"},
            "cursor": cur0,
        },
    )
    assert r_cf.json()["count"] == 1
    assert r_crm.json()["count"] == 1
    # Per SEP-3415: one upstream mutation yields the identical eventId on both subscriptions
    assert r_cf.json()["events"][0]["eventId"] == r_crm.json()["events"][0]["eventId"]

    # Now private deal team pins private_side Project Cobalt -> zero leakage to public_side pollers
    r_pub_cur = await api_client.post(
        "/api/v1/events/poll",
        headers=PUBLIC_ANALYST,
        json={"name": EVENT_SKILL_CONTEXT_CHANGED},
    )
    pub_cur = r_pub_cur.json()["cursor"]

    r_priv_pin = await api_client.post(
        "/api/v1/skills/cashflow-wire-reconciliation/subscriptions",
        headers=PRIVATE_DEAL,
        json={
            "subscription_id": "sub-cashflow-cobalt-ev-iso",
            "target_type": "entity",
            "target_id": "proj:project-cobalt-lme",
            "rationale": "MNPI isolated subscription",
        },
    )
    assert r_priv_pin.status_code == 201

    r_priv_poll = await api_client.post(
        "/api/v1/events/poll",
        headers=PRIVATE_DEAL,
        json={
            "name": EVENT_SKILL_CONTEXT_CHANGED,
            "arguments": {"skill_id": "cashflow-wire-reconciliation"},
            "cursor": pub_cur,
        },
    )
    assert r_priv_poll.status_code == 200
    assert any(e["data"]["target_id"] == "proj:project-cobalt-lme" for e in r_priv_poll.json()["events"])

    # Public analyst must see ZERO events from the private_side mutation
    r_pub_after = await api_client.post(
        "/api/v1/events/poll",
        headers=PUBLIC_ANALYST,
        json={
            "name": EVENT_SKILL_CONTEXT_CHANGED,
            "arguments": {"skill_id": "cashflow-wire-reconciliation"},
            "cursor": pub_cur,
        },
    )
    assert r_pub_after.status_code == 200
    assert r_pub_after.json()["count"] == 0
    assert "cobalt" not in str(r_pub_after.json()).lower()


# ---------------------------------------------------------------------------
# 4. MNPI / SSRF Webhook Guardrails & Feature-Flagged FastMCP Adapter
# ---------------------------------------------------------------------------


def test_webhook_guardrails_and_feature_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # Private-side MNPI webhooks are strictly forbidden even for allowlisted hosts
    with pytest.raises(AuthorizationError):
        validate_webhook_target(
            "https://hooks.internal.meridian.example/events",
            allowlisted_hosts=["hooks.internal.meridian.example"],
            wall_side=WallSide.private_side,
        )

    # Non-HTTPS rejected
    with pytest.raises(ValidationError):
        validate_webhook_target(
            "http://hooks.internal.meridian.example/events",
            allowlisted_hosts=["hooks.internal.meridian.example"],
        )

    # SSRF loopback / metadata endpoints rejected
    with pytest.raises(Exception):
        validate_webhook_target(
            "https://127.0.0.1/events",
            allowlisted_hosts=["127.0.0.1"],
        )
    with pytest.raises(Exception):
        validate_webhook_target(
            "https://169.254.169.254/latest/meta-data",
            allowlisted_hosts=["169.254.169.254"],
        )

    # Empty allowlist disables webhooks (fail closed)
    with pytest.raises(AuthorizationError):
        validate_webhook_target("https://hooks.internal.meridian.example/events", allowlisted_hosts=[])

    # Non-allowlisted host rejected
    with pytest.raises(AuthorizationError):
        validate_webhook_target(
            "https://evil.example.com/events",
            allowlisted_hosts=["hooks.internal.meridian.example"],
        )

    # Explicitly allowlisted public_side HTTPS host passes
    ok = validate_webhook_target(
        "https://hooks.internal.meridian.example/events",
        allowlisted_hosts=["hooks.internal.meridian.example"],
        wall_side=WallSide.public_side,
    )
    assert ok == "https://hooks.internal.meridian.example/events"

    # Feature flag defaults to disabled; opt-in degrades cleanly if fastmcp-events isn't installed
    monkeypatch.delenv("LAKE_ENABLE_MCP_EVENTS", raising=False)
    res_off = maybe_mount_mcp_events(mcp=object(), runtime=None)  # type: ignore[arg-type]
    assert res_off["mounted"] is False
    assert res_off["reason"] == "disabled_by_default"
    assert res_off["webhooks_enabled"] is False
