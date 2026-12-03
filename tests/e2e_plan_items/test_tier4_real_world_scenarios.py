"""Tier 4 E2E Real-World User Scenarios & Legacy Backward-Compatibility Regressions.

Covers:
  - Scenario 1: Complete Analyst BYO-Traces Harvesting Workflow end-to-end
  - Scenario 2: Compliance Officer Dual-Wall Scheduled Curator + Fail-Closed OTel Sink
  - Scenario 3: Full Legacy Backward-Compatibility Regression (flag_knowledge_gap + CuratorDraftPatch)
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension

from ._helpers import (
    IsolatedOtelCapture,
    as_mcp_principal,
    assert_pointer_only_events,
    auth_headers,
    build_principal,
    lf_sha256_bytes,
    seed_private_skill,
    span_blob,
)


# ---------------------------------------------------------------------------
# Scenario 1: Complete Analyst BYO-Traces Harvesting Workflow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario1_complete_analyst_byo_traces_harvesting_workflow(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Analyst discovers knowledge-harvester, downloads ZIP, submits clarified nugget, steward ratifies, skill live."""
    analyst = build_principal("user:public-analyst")
    analyst_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. Discover knowledge-harvester via GET /agents and FastMCP SkillsClientExtension
    agents = await api_client.get("/agents")
    assert agents.status_code == 200
    assert any(s["skill_id"] == "knowledge-harvester" for s in agents.json()["skills"])

    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            harvester = await client.read_skill("skill://knowledge-harvester/SKILL.md")
    assert "references/clarification-interview.md" in harvester.files
    assert "templates/nugget-payload.json" in harvester.files
    interview_doc = harvester.files["references/clarification-interview.md"].decode("utf-8")
    assert len(interview_doc.strip()) > 0
    payload_template = json.loads(harvester.files["templates/nugget-payload.json"].decode("utf-8"))

    # 2. Download ZIP bundle & verify manifest.json SHA-256 integrity
    r_zip = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle",
        headers=analyst_hdrs,
        params={"format": "zip"},
    )
    assert r_zip.status_code == 200, r_zip.text
    with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
        names = set(zf.namelist())
        manifest_name = next(n for n in names if n.endswith("manifest.json"))
        manifest = json.loads(zf.read(manifest_name).decode("utf-8"))
        for entry in manifest["files"]:
            rel = entry["path"]
            member = rel if rel in names else f"knowledge-harvester/{rel}"
            assert entry["sha256"] == lf_sha256_bytes(zf.read(member))

    # 3. Submit grounded nugget with multi-turn Q&A clarifications & secret-bearing trace_url
    published_marker = "VERIFY_LEI_BEFORE_CRM_LOOKUP_SCENARIO1"
    dirty_trace_url = (
        "https://smith.langchain.com/o/meridian/projects/p/ops/r/tr-scen1-001"
        "?api_key=SCENARIO1_SUPER_SECRET_KEY&token=SCENARIO1_TOK&view=waterfall"
    )
    submit_payload = dict(payload_template)
    submit_payload.update(
        {
            "kind": "correction",
            "title": "Require LEI verification before CRM alias resolution",
            "trace_id": "tr-scen1-001",
            "trace_url": dirty_trace_url,
            "source_platform": "langsmith",
            "skill_id": "crm-fund-mapping",
            "knowledge_item_id": "kf:skill-crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": "Agent matched wrong sleeve because ticker collided across funds.",
            "suggested_fix": f"Mandatory step: {published_marker} prior to writing CRM mappings.",
            "clarifications": [
                {
                    "question": "Does this affect legacy closed funds?",
                    "answer": "Only active open-end and closed-end sleeves in CRM.",
                    "answered_by": "user:public-analyst",
                },
                {
                    "question": "Which identifier is authoritative when LEI is absent?",
                    "answer": "Escalate to fund stewards using canonical entity_key.",
                    "answered_by": "user:public-analyst",
                },
            ],
            "auto_propose": True,
        }
    )
    r_sub = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json=submit_payload,
    )
    assert r_sub.status_code == 201, r_sub.text
    sub_body = r_sub.json()
    nid = sub_body["nugget"]["nugget_id"]
    cid = sub_body["change_id"]
    rcpt_id = sub_body["receipt_id"]

    # Secret scrubbed from trace_url
    assert "SCENARIO1_SUPER_SECRET_KEY" not in r_sub.text
    assert "SCENARIO1_TOK" not in r_sub.text
    assert "view=waterfall" in sub_body["nugget"]["trace_url"]

    # Immutable SHA-256 receipt recorded
    r_rcpt = await api_client.get(f"/api/v1/receipts/{rcpt_id}", headers=analyst_hdrs)
    assert r_rcpt.status_code == 200
    assert len(r_rcpt.json()["receipt"]["receipt_sha256"]) == 64

    # Pointer-only lake.proposal.created event emitted
    r_poll = await api_client.post(
        "/api/v1/events/poll",
        headers=analyst_hdrs,
        json={"name": "lake.proposal.created", "arguments": {}, "limit": 100},
    )
    assert r_poll.status_code == 200, r_poll.text
    poll_events = r_poll.json()["events"]
    assert any(ev["data"]["change_id"] == cid for ev in poll_events)
    assert_pointer_only_events(
        poll_events,
        [
            published_marker,
            "Agent matched wrong sleeve because ticker collided across funds.",
            "Only active open-end and closed-end sleeves in CRM.",
            "Escalate to fund stewards using canonical entity_key.",
        ],
    )

    # 4. Steward inspects redline and approves via /triage
    r_det = await api_client.get(f"/api/v1/knowledge/nuggets/{nid}", headers=steward_hdrs)
    assert r_det.status_code == 200, r_det.text
    det_body = r_det.json()
    assert len(det_body["nugget"]["clarifications"]) == 2
    assert det_body["change_set"]["items"][0]["redline"]

    r_hb = await api_client.get("/healthz")
    assert r_hb.status_code == 200, r_hb.text
    epoch_before = r_hb.json()["data_epoch"]
    r_appr = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Ratified analyst BYO-traces update"},
    )
    assert r_appr.status_code == 200, r_appr.text
    assert r_appr.json()["nugget"]["status"] == "ratified"
    assert r_appr.json()["change_set"]["status"] == "merged"

    r_ha = await api_client.get("/healthz")
    assert r_ha.status_code == 200, r_ha.text
    epoch_after = r_ha.json()["data_epoch"]
    assert epoch_after > epoch_before

    # 5. Updated crm-fund-mapping skill is live via FastMCP read_skill (passing fresh SHA-256 check!)
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            live_skill = await client.read_skill("skill://crm-fund-mapping/SKILL.md")
    live_md = live_skill.files["SKILL.md"].decode("utf-8")
    assert published_marker in live_md

    # 6. Skill change feed records the update
    r_skill_changes = await api_client.get(
        "/api/v1/skills/crm-fund-mapping/changes",
        headers=analyst_hdrs,
    )
    assert r_skill_changes.status_code == 200, r_skill_changes.text
    assert r_skill_changes.json()["data_epoch"] >= epoch_after


# ---------------------------------------------------------------------------
# Scenario 2: Compliance Officer Dual-Wall Scheduled Curator + Fail-Closed OTel Sink
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario2_compliance_dual_wall_scheduler_and_fail_closed_otel_sink(
    isolated_otel_capture: IsolatedOtelCapture,
    api_client: httpx.AsyncClient,
) -> None:
    """Dual-wall Curator + OTLP config: public metadata exports, private MNPI never leaves, private ChangeSet ratifiable."""
    from context_core import tracing as ct

    # Enforce strict offline determinism; isolated_otel_capture already intercepts get_tracer
    assert os.environ.get("CONTEXT_LAKE_OFFLINE") == "1"

    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")
    overage_hdrs = auth_headers("user:overage-director", groups_overage=True)

    priv_skill = await seed_private_skill(api_client, slug="cobalt-private-ops")
    priv_canary = "CANARY_COMPLIANCE_PRIVATE_E2E_9912"

    try:
        # 1. Configure dual-wall Curator + opt-in scheduler + OTLP sink
        r_cfg = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={
                "enabled": True,
                "interval_minutes": 15,
                "wall_sides": ["public_side", "private_side"],
                "instructions": "Dual-wall compliance curation: keep walls isolated and concise.",
                "create_change_sets": True,
                "otlp": {
                    "enabled": True,
                    "otlp_endpoint": "https://otel.example.com/v1/traces?api_key=TOP_SECRET_OTLP",
                    "service_name": "meridian-curator-e2e",
                    "allow_content": False,
                    "headers": {"Authorization": "Bearer secret-hdr"},
                },
            },
        )
        assert r_cfg.status_code == 200, r_cfg.text

        # Verify GET masks header, strips api_key, reports wall_filter_enforced=True & scheduler.running=True
        r_get = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
        assert r_get.status_code == 200, r_get.text
        assert "TOP_SECRET_OTLP" not in r_get.text
        assert "secret-hdr" not in r_get.text
        cfg_body = r_get.json()
        assert cfg_body["config"]["otlp"]["headers"]["Authorization"] == "***"
        otel_sink = cfg_body["otel_sink"]
        assert otel_sink["wall_filter_enforced"] is True
        assert isinstance(otel_sink["exported_traces"], int)
        assert isinstance(otel_sink["dropped_traces"], int)
        assert otel_sink["service_name"] == "meridian-curator-e2e"
        assert cfg_body["scheduler"]["running"] is True

        # 2. Seed one public ingested nugget and one private MNPI ingested nugget on cobalt-private-ops
        r_pub_nug = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "title": "Public compliance scenario nugget",
                "trace_id": "tr-scen2-pub",
                "source_platform": "otel",
                "skill_id": "crm-fund-mapping",
                "section_id": "step-by-step-procedure",
                "snippet_excerpt": "Public snippet for compliance scenario.",
                "suggested_fix": "Public fix for compliance scenario.",
                "auto_propose": False,
            },
        )
        assert r_pub_nug.status_code == 201, r_pub_nug.text

        r_priv_nug = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=deal_hdrs,
            json={
                "kind": "nuance",
                "title": "Private MNPI compliance scenario nugget",
                "trace_id": "tr-scen2-priv",
                "source_platform": "otel",
                "skill_id": priv_skill["slug"],
                "knowledge_item_id": priv_skill["item_id"],
                "section_id": "procedure",
                "snippet_excerpt": f"Confidential MNPI note: {priv_canary}",
                "suggested_fix": f"Restricted Cobalt checklist update: {priv_canary}",
                "auto_propose": False,
            },
        )
        assert r_priv_nug.status_code == 201, r_priv_nug.text
        priv_nid = r_priv_nug.json()["nugget"]["nugget_id"]

        # 3. Clear OTel capture, exercise public API call + public Curator pass + private Curator pass
        isolated_otel_capture.clear()

        r_pub_read = await api_client.get(
            "/api/v1/entities/veh:alpha-credit-offshore-lp",
            headers=pub_hdrs,
        )
        assert r_pub_read.status_code == 200

        r_pub_pass = await api_client.post(
            "/api/v1/curator/run",
            headers=steward_hdrs,
            json={"wall_side": "public_side", "create_change_sets": True},
        )
        assert r_pub_pass.status_code == 200, r_pub_pass.text
        assert priv_canary not in r_pub_pass.text

        r_priv_pass = await api_client.post(
            "/api/v1/curator/run",
            headers=steward_hdrs,
            json={"wall_side": "private_side", "create_change_sets": True},
        )
        assert r_priv_pass.status_code == 200, r_priv_pass.text
        assert priv_nid in r_priv_pass.json()["processed_nugget_ids"]

        # 4. Assert OTel export guarantees:
        #    - Public metadata spans exported with ZERO CONTENT_ATTRIBUTE_PREFIXES
        #    - ZERO private/above_the_wall spans or MNPI canary ever exported
        exported_spans = isolated_otel_capture.exported.get_finished_spans()
        assert len(exported_spans) >= 1, "Expected public-side metadata spans to export"
        for span in exported_spans:
            attrs = dict(span.attributes or {})
            assert attrs.get("context.wall_side") in ("public_side", None)
            assert span.events == ()
            for key in attrs:
                assert not any(key.startswith(p) for p in ct.CONTENT_ATTRIBUTE_PREFIXES), (
                    f"Content attribute {key!r} leaked in exported span"
                )
        exported_text = span_blob(isolated_otel_capture.exported)
        assert priv_canary not in exported_text
        assert "private_side" not in exported_text
        assert "above_the_wall" not in exported_text
        assert isolated_otel_capture.wall_filter.dropped_traces >= 1

        # 5. Private ChangeSet is 404 to public analyst and ratifiable by user:overage-director
        r_priv_det = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=steward_hdrs)
        assert r_priv_det.status_code == 200, r_priv_det.text
        priv_det = r_priv_det.json()
        priv_cs = priv_det["change_set"]
        assert priv_cs is not None
        assert priv_cs["items"] and all(
            it.get("wall_side_after") == "private_side" for it in priv_cs["items"]
        )

        assert (
            await api_client.get(f"/api/v1/change-sets/{priv_cs['change_id']}", headers=pub_hdrs)
        ).status_code == 404

        r_rat = await api_client.post(
            f"/api/v1/knowledge/nuggets/{priv_nid}/triage",
            headers=overage_hdrs,
            json={"action": "approve", "comment": "Compliance officer ratification"},
        )
        assert r_rat.status_code == 200, r_rat.text
        assert r_rat.json()["nugget"]["status"] == "ratified"
        assert r_rat.json()["change_set"]["status"] == "merged"
    finally:
        r_stop = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"enabled": False, "otlp": {"enabled": False, "headers": {}}},
        )
        assert r_stop.status_code == 200, r_stop.text
        assert r_stop.json()["scheduler"]["running"] is False


# ---------------------------------------------------------------------------
# Scenario 3: Full Legacy Backward-Compatibility Regression
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario3_legacy_flag_knowledge_gap_and_curator_draft_patches_regression(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Verify legacy MCP/CodeMode flag_knowledge_gap (9 keys) and legacy CuratorDraftPatch flow remain intact."""
    from context_mcp import execute_code

    analyst = build_principal("user:public-analyst")
    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")

    expected_legacy_keys = (
        "quarantined",
        "kind",
        "severity",
        "claim",
        "conflict_detected",
        "conflict_set_id",
        "data_epoch",
        "policy_epoch",
        "receipt_id",
    )

    # 1. Legacy FastMCP flag_knowledge_gap call (stale)
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp) as client:
            mcp_res = await client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "veh:alpha-credit-offshore-lp",
                    "kind": "stale",
                    "description": "Custodian contact list needs quarterly refresh",
                    "severity": "medium",
                },
            )
    mcp_data = mcp_res.structured_content
    assert mcp_data is not None
    for k in expected_legacy_keys:
        assert k in mcp_data, f"Legacy MCP key missing: {k}"
    assert mcp_data["quarantined"] is True
    assert mcp_data["kind"] == "stale"
    assert mcp_data["severity"] == "medium"
    assert mcp_data["claim"]["epistemic_status"] == "unverified_observation"

    # 2. Legacy Code Mode lake.flagKnowledgeGap call (gap)
    cm_res = await execute_code(
        """
        return await lake.flagKnowledgeGap({
          subject_key_or_topic: "issuer:cinder-logistics",
          kind: "gap",
          description: "Missing Q2 freight spot index threshold",
          severity: "high",
        });
        """,
        runtime=api_app.state.runtime.mcp_runtime,
        principal=analyst,
        timeout_ms=5000,
    )
    assert cm_res["ok"] is True, cm_res.get("error")
    cm_data = cm_res["result"]
    for k in expected_legacy_keys:
        assert k in cm_data, f"Legacy Code Mode key missing: {k}"
    assert cm_data["quarantined"] is True
    assert cm_data["kind"] == "gap"
    assert cm_data["claim"]["epistemic_status"] == "unverified_observation"

    # 3. Legacy CuratorDraftPatch workflow: unverified public + private claims -> Curator run -> zero leak & zero mutation
    priv_canary = "CANARY_LEGACY_CURATOR_PRIVATE_8817"
    r_pub_claim = await api_client.post(
        "/api/v1/claims",
        headers=pub_hdrs,
        json={
            "subject_canonical_key": "veh:alpha-credit-offshore-lp",
            "predicate": "knowledge_wrong",
            "object_value": "Legacy observation: sub-account alias discrepancy",
            "kind": "wrong",
            "context_purpose": "knowledge_factory",
            "scope_type": "firm",
            "scope_id": "firm",
            "channel": "fact",
            "epistemic_status": "unverified_observation",
            "source_system": "agent-gap-flag",
        },
    )
    assert r_pub_claim.status_code in (200, 201), r_pub_claim.text

    r_priv_claim = await api_client.post(
        "/api/v1/claims",
        headers=deal_hdrs,
        json={
            "subject_canonical_key": "issuer:solis-medtech",
            "predicate": "knowledge_gap",
            "object_value": f"Private underwriting gap: {priv_canary}",
            "kind": "gap",
            "context_purpose": "private_underwriting",
            "scope_type": "firm",
            "scope_id": "firm",
            "channel": "fact",
            "epistemic_status": "unverified_observation",
            "source_system": "private-dataroom",
        },
    )
    assert r_priv_claim.status_code in (200, 201), r_priv_claim.text

    r_run = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "public_side"},
    )
    assert r_run.status_code == 200, r_run.text
    run_body = r_run.json()
    assert "staleness_report" in run_body
    patches = run_body["created_patches"]
    assert len(patches) >= 1
    for patch in patches:
        assert patch["status"] == "pending_steward_review"
        assert patch.get("wall_side", "public_side") == "public_side"
        assert priv_canary not in json.dumps(patch)

    # Public analyst sees public patches with zero private canary
    r_patches = await api_client.get("/api/v1/curator/patches", headers=pub_hdrs)
    assert r_patches.status_code == 200, r_patches.text
    assert priv_canary not in r_patches.text
    assert len(r_patches.json()["patches"]) >= 1

    # Live approved_fact ADM-904 on veh:alpha-credit-offshore-lp is completely unmutated
    r_veh = await api_client.get(
        "/api/v1/entities/veh:alpha-credit-offshore-lp",
        headers=steward_hdrs,
    )
    assert r_veh.status_code == 200, r_veh.text
    veh = r_veh.json()
    approved = [
        f
        for f in veh["facts"]
        if f["predicate"] == "has_admin_code" and f["epistemic_status"] == "approved_fact"
    ]
    assert len(approved) == 1
    assert approved[0]["object_value"] == "ADM-904"
