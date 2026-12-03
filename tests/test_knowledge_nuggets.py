"""M1 Comprehensive Tests: BYO-Traces Knowledge Nuggets, Surgical Section Patching,
ADR-007 Redlines, MNPI Security Invariants, and Upgraded MCP/Code Mode flag_knowledge_gap.
"""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from conftest import build_principal_from_fixture, mock_headers
from context_core.compression import lf_sha256_text
from context_core.exceptions import NotFoundError, ValidationError
from context_core.model_boundary import external_model_allowed
from context_core.models import (
    CuratorConfigPatch,
    CuratorDraftPatch,
    KnowledgeNugget,
    NuggetClarification,
    WallSide,
)
from context_core.nuggets import (
    patch_markdown_section,
    validate_trace_url,
)
from context_mcp.codemode import execute_code, search_sdk
from context_mcp.primitives import tool_flag_knowledge_gap
from context_mcp.runtime import LakeRuntime
from context_mcp.server import create_primitive_mcp_server


# ---------------------------------------------------------------------------
# 1. Domain Models, CuratorConfigPatch, Model Boundary & Surgical Patching
# ---------------------------------------------------------------------------


def test_curator_config_patch_flat_and_null_clearing() -> None:
    p_null = CuratorConfigPatch.model_validate({"otlp_endpoint": None})
    assert "otlp" in p_null.model_fields_set
    assert p_null.otlp is not None
    assert "otlp_endpoint" in p_null.otlp.model_fields_set
    assert p_null.otlp.otlp_endpoint is None

    p_flat = CuratorConfigPatch.model_validate(
        {
            "interval_minutes": 30,
            "wall_sides": ["public_side", "public_side"],
            "otlp_enabled": True,
            "otlp_endpoint": "https://otel.example.com/v1/traces",
            "allow_content": False,
        }
    )
    assert p_flat.wall_sides == [WallSide.public_side]
    assert p_flat.otlp is not None
    assert p_flat.otlp.enabled is True
    assert p_flat.otlp.otlp_endpoint == "https://otel.example.com/v1/traces"

    with pytest.raises(Exception):
        CuratorConfigPatch.model_validate({"interval_minutes": 0})
    with pytest.raises(Exception):
        CuratorConfigPatch.model_validate({"interval_minutes": 10081})
    with pytest.raises(Exception):
        CuratorConfigPatch.model_validate({"wall_sides": []})


def test_model_boundary_handles_nuggets_and_curator_patches_fail_closed() -> None:
    pub_nug = KnowledgeNugget(
        nugget_id="nug-mb-1",
        snippet_excerpt="a",
        suggested_fix="b",
        wall_side=WallSide.public_side,
    )
    priv_nug = KnowledgeNugget(
        nugget_id="nug-mb-2",
        snippet_excerpt="a",
        suggested_fix="b",
        wall_side=WallSide.private_side,
    )
    above_nug = KnowledgeNugget(
        nugget_id="nug-mb-3",
        snippet_excerpt="a",
        suggested_fix="b",
        wall_side=WallSide.above_the_wall,
    )
    pub_patch = CuratorDraftPatch(
        patch_id="p-1",
        target_id="kf:x",
        title="Public patch",
        wall_side=WallSide.public_side,
    )
    priv_patch = CuratorDraftPatch(
        patch_id="p-2",
        target_id="kf:y",
        title="Private patch",
        wall_side=WallSide.private_side,
    )

    assert external_model_allowed([pub_nug, pub_patch]) is True
    assert external_model_allowed([pub_nug, priv_nug]) is False
    assert external_model_allowed([above_nug]) is False
    assert external_model_allowed([priv_patch]) is False
    assert external_model_allowed([object()]) is False


def test_trace_url_ssrf_and_secret_scrubbing() -> None:
    clean = validate_trace_url(
        "https://smith.langchain.com/o/org/r/123?api_key=SK_SECRET&token=TOK_1&client_secret=CS_2&x-amz-signature=AWS_3&sig=SIG_4&tab=run"
    )
    assert clean == "https://smith.langchain.com/o/org/r/123?tab=run"
    for secret in ("SK_SECRET", "TOK_1", "CS_2", "AWS_3", "SIG_4"):
        assert secret not in (clean or "")

    for bad_url in (
        "http://localhost:8000/admin",
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://service.corp.internal/trace",
        "http://printer.local/trace",
        "http://2130706433/admin",
        "http://0x7f000001/admin",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "//evil.example.com/trace",
        "relative/path/trace",
        "s3://bucket/trace.json",
    ):
        with pytest.raises(ValidationError):
            validate_trace_url(bad_url)


def test_surgical_markdown_section_patching_edge_cases() -> None:
    base_md = (
        "# Skill Guide\r\n\r\n"
        "## Purpose\r\n\r\nOriginal purpose.\r\n\r\n"
        "## Procedure\r\n\r\nStep 1.\r\n\r\n"
        "### Nested Substep\r\n\r\nSubstep detail.\r\n\r\n"
        "## Appendix\r\n\r\nAppendix notes.\r\n"
    )
    nug = KnowledgeNugget(
        nugget_id="nug-patch-001",
        kind="correction",
        title="Verify composite crosswalk",
        trace_id="tr_42",
        trace_url="https://smith.langchain.com/r/tr_42",
        source_platform="langsmith",
        snippet_excerpt="Legacy admin code used",
        suggested_fix="Always check active composite crosswalk first.",
        clarifications=[
            NuggetClarification(
                question="All feeders?",
                answer="Yes, Cayman and Ireland.",
                answered_by="user:public-analyst",
            )
        ],
    )

    # 1. Exact section match with nested child heading preserves sibling ## Appendix & normalizes CRLF
    patched, sec_id = patch_markdown_section(base_md, section_id="procedure", nugget=nug)
    assert "\r" not in patched
    assert patched.endswith("\n")
    assert sec_id == "procedure"
    assert patched.index("### Nested Substep") < patched.index("<!-- nugget:nug-patch-001 -->")
    assert patched.index("<!-- /nugget:nug-patch-001 -->") < patched.index("## Appendix")
    assert "All feeders?" in patched and "Cayman and Ireland." in patched

    # 2. Idempotent re-application updates block in-place without duplication
    nug_v2 = nug.model_copy(update={"suggested_fix": "Updated composite crosswalk rule."})
    patched2, _ = patch_markdown_section(patched, section_id="procedure", nugget=nug_v2)
    assert patched2.count("<!-- nugget:nug-patch-001 -->") == 1
    assert "Updated composite crosswalk rule." in patched2
    assert "Always check active composite crosswalk first." not in patched2
    assert lf_sha256_text(patched2) == lf_sha256_text(patched2.replace("\n", "\r\n"))

    # 3. Unmatched section_id appends clean ## Edge Cases
    patched_new_sec, sec_new = patch_markdown_section(base_md, section_id="edge-cases", nugget=nug)
    assert sec_new == "edge-cases"
    assert "## Edge Cases\n\n<!-- nugget:nug-patch-001 -->" in patched_new_sec

    # 4. Missing section_id appends ## Curated Updates and reuses it for subsequent nuggets
    patched_default, sec_def = patch_markdown_section(base_md, section_id=None, nugget=nug)
    assert sec_def == "curated-updates"
    assert "## Curated Updates\n\n<!-- nugget:nug-patch-001 -->" in patched_default
    nug_second = nug.model_copy(update={"nugget_id": "nug-patch-002", "suggested_fix": "Second note."})
    patched_default2, _ = patch_markdown_section(patched_default, section_id=None, nugget=nug_second)
    assert patched_default2.count("## Curated Updates") == 1
    assert "<!-- nugget:nug-patch-002 -->" in patched_default2


# ---------------------------------------------------------------------------
# 2. REST API Lifecycle, Redlines, Triage, ChangeSet Sync & Skill Notifications
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nugget_rest_lifecycle_redline_triage_and_skill_notifications(api_client) -> None:
    pub_hdrs = mock_headers("user:public-analyst")
    steward_hdrs = mock_headers("user:fund-steward")

    # 1. POST /api/v1/knowledge/nuggets with auto_propose=True targeting crm-fund-mapping
    create_resp = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers={**pub_hdrs, "X-Agent-Id": "claude-code-harness", "X-Run-Id": "run_abc_1"},
        json={
            "kind": "correction",
            "title": "Crosswalk offshore feeder codes",
            "trace_id": "tr_ls_777",
            "trace_url": "https://smith.langchain.com/r/tr_ls_777?api_key=SECRET_KEY_777&view=tree",
            "source_platform": "langsmith",
            "skill_id": "crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": "Agent mapped offshore LP using deprecated admin code.",
            "suggested_fix": "Always verify custodian admin code against the active composite crosswalk first.",
            "clarifications": [
                {
                    "question": "Does this cover Cayman and Ireland feeders?",
                    "answer": "Yes, both jurisdictions effective Q1 2026.",
                }
            ],
            "tags": ["crm", "crosswalk"],
            "auto_propose": True,
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    nug = created["nugget"]
    cs = created["change_set"]
    assert nug["status"] == "proposed"
    assert nug["skill_id"] == "crm-fund-mapping"
    assert nug["knowledge_item_id"] == "kf:skill-crm-fund-mapping"
    assert nug["agent_id"] == "claude-code-harness"
    assert nug["run_id"] == "run_abc_1"
    assert "SECRET_KEY_777" not in (nug["trace_url"] or "")
    assert "view=tree" in (nug["trace_url"] or "")
    assert cs is not None
    assert cs["status"] == "proposed"
    assert cs["source"] == "nugget"
    assert "nugget-proposal" in cs["rule_ids"]
    assert created["change_id"] == cs["change_id"]
    assert created["receipt_id"]
    # Verify SHA-256 receipt is recorded and retrievable
    rcpt_resp = await api_client.get(f"/api/v1/receipts/{created['receipt_id']}", headers=pub_hdrs)
    assert rcpt_resp.status_code == 200
    assert rcpt_resp.json()["receipt"]["receipt_sha256"]

    # Verify pointer-only lake.proposal.created event was emitted (no raw snippet/fix on wire!)
    poll_resp = await api_client.post(
        "/api/v1/events/poll",
        headers=pub_hdrs,
        json={"name": "lake.proposal.created", "limit": 50},
    )
    assert poll_resp.status_code == 200
    proposal_events = [
        ev for ev in poll_resp.json()["events"] if ev["data"].get("change_id") == cs["change_id"]
    ]
    assert len(proposal_events) == 1
    assert "deprecated admin code" not in str(proposal_events[0])
    assert "SECRET_KEY_777" not in str(proposal_events[0])

    # 2. GET /api/v1/knowledge/nuggets/{id} includes word-level redline on ChangeSet
    detail_resp = await api_client.get(f"/api/v1/knowledge/nuggets/{nug['nugget_id']}", headers=steward_hdrs)
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["change_set"]["items"][0]["redline"] is not None
    redline_ops = {seg["op"] for seg in detail["change_set"]["items"][0]["redline"]}
    assert "insert" in redline_ops and "equal" in redline_ops

    # 3. Non-steward calling /triage gets 403
    non_stew_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nug['nugget_id']}/triage",
        headers=pub_hdrs,
        json={"action": "approve", "comment": "trying to approve"},
    )
    assert non_stew_triage.status_code == 403

    # 4. Steward ratifies via /triage -> merges ChangeSet, updates SKILL.md, bumps data_epoch, notifies skill
    health_before = (await api_client.get("/api/v1/health")).json()
    triage_resp = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nug['nugget_id']}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Verified crosswalk policy"},
    )
    assert triage_resp.status_code == 200, triage_resp.text
    triaged = triage_resp.json()
    assert triaged["nugget"]["status"] == "ratified"
    assert triaged["change_set"]["status"] == "merged"
    assert triaged["data_epoch"] > health_before["data_epoch"]

    # Confirm skill markdown actually updated with surgical section patch
    sk_bundle = (await api_client.get("/api/v1/skills/crm-fund-mapping/bundle", headers=pub_hdrs)).json()
    assert "Always verify custodian admin code against the active composite crosswalk first." in sk_bundle["skill_md"]
    assert "SECRET_KEY_777" not in sk_bundle["skill_md"]

    # Confirm lake.skill_context.changed event fired for crm-fund-mapping
    sk_events = (
        await api_client.post(
            "/api/v1/events/poll",
            headers=pub_hdrs,
            json={"name": "lake.skill_context.changed", "limit": 50},
        )
    ).json()["events"]
    assert any(ev["data"].get("skill_id") == "crm-fund-mapping" for ev in sk_events)

    # 5. Steward submitting their own public_side nugget STILL lands in proposed (not auto-merged),
    # cannot self-approve (403 dual-control), and an independent peer steward ratifies it (200)
    stew_create = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "section_id": "edge-cases",
            "snippet_excerpt": "Steward observed consultant mandate naming convention.",
            "suggested_fix": "Document consultant mandate naming under Edge Cases.",
            "auto_propose": True,
        },
    )
    assert stew_create.status_code == 201
    stew_nug = stew_create.json()["nugget"]
    assert stew_nug["status"] == "proposed"
    assert stew_create.json()["change_set"]["status"] == "proposed"
    stew_self_ratify = await api_client.post(
        f"/api/v1/knowledge/nuggets/{stew_nug['nugget_id']}/triage",
        headers=steward_hdrs,
        json={"action": "approve"},
    )
    assert stew_self_ratify.status_code == 403, stew_self_ratify.text
    peer_hdrs = mock_headers("user:overage-director", groups_overage=True)
    peer_ratify = await api_client.post(
        f"/api/v1/knowledge/nuggets/{stew_nug['nugget_id']}/triage",
        headers=peer_hdrs,
        json={"action": "approve"},
    )
    assert peer_ratify.status_code == 200, peer_ratify.text
    assert peer_ratify.json()["nugget"]["status"] == "ratified"


@pytest.mark.asyncio
async def test_nugget_manual_propose_archive_and_direct_changeset_sync(api_client) -> None:
    pub_hdrs = mock_headers("user:public-analyst")
    steward_hdrs = mock_headers("user:fund-steward")

    # 1. Create with auto_propose=False -> status=ingested, then explicit POST /propose -> 201
    r1 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "schema_drift",
            "title": "NAV field renamed in warehouse",
            "snippet_excerpt": "Column nav_usd renamed to composite_nav_usd",
            "suggested_fix": "Query composite_nav_usd for GIPS reporting.",
            "auto_propose": False,
        },
    )
    assert r1.status_code == 201
    assert r1.json()["nugget"]["status"] == "ingested"
    assert r1.json()["change_set"] is None
    nid1 = r1.json()["nugget"]["nugget_id"]

    prop_resp = await api_client.post(f"/api/v1/knowledge/nuggets/{nid1}/propose", headers=pub_hdrs)
    assert prop_resp.status_code == 201
    cid1 = prop_resp.json()["change_id"]
    assert prop_resp.json()["nugget"]["status"] == "proposed"

    # Idempotent second /propose returns the same ChangeSet
    prop_again = await api_client.post(f"/api/v1/knowledge/nuggets/{nid1}/propose", headers=pub_hdrs)
    assert prop_again.status_code == 201
    assert prop_again.json()["change_id"] == cid1

    # Approve DIRECTLY via /api/v1/change-sets/{cid}/approve -> syncs nugget status to ratified!
    direct_approve = await api_client.post(
        f"/api/v1/change-sets/{cid1}/approve",
        headers=steward_hdrs,
        json={"comment": "Approved in ChangeSet review"},
    )
    assert direct_approve.status_code == 200
    assert direct_approve.json()["change_set"]["status"] == "merged"
    nug1_after = (await api_client.get(f"/api/v1/knowledge/nuggets/{nid1}", headers=pub_hdrs)).json()
    assert nug1_after["nugget"]["status"] == "ratified"

    # 2. Direct /api/v1/change-sets/{cid}/reject ALSO syncs linked nugget status to rejected!
    r2 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "conflict",
            "snippet_excerpt": "Disputed fee schedule",
            "suggested_fix": "Use 125bps management fee",
            "auto_propose": True,
        },
    )
    assert r2.status_code == 201
    nid2 = r2.json()["nugget"]["nugget_id"]
    cid2 = r2.json()["change_id"]
    direct_reject = await api_client.post(
        f"/api/v1/change-sets/{cid2}/reject",
        headers=steward_hdrs,
        json={"comment": "Superseded by amended side letter"},
    )
    assert direct_reject.status_code == 200
    nug2_after = (await api_client.get(f"/api/v1/knowledge/nuggets/{nid2}", headers=pub_hdrs)).json()
    assert nug2_after["nugget"]["status"] == "rejected"

    # 3. Steward archive via /triage rejects open ChangeSet and archives nugget
    r3 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "workflow_pattern",
            "snippet_excerpt": "Temporary quarter-end checklist note",
            "suggested_fix": "Archive after Q1 close",
            "auto_propose": True,
        },
    )
    nid3 = r3.json()["nugget"]["nugget_id"]
    arch = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid3}/triage",
        headers=steward_hdrs,
        json={"action": "archive", "comment": "No longer needed"},
    )
    assert arch.status_code == 200
    assert arch.json()["nugget"]["status"] == "archived"
    assert arch.json()["change_set"]["status"] == "rejected"


# ---------------------------------------------------------------------------
# 3. Security & MNPI Invariants: Zero Leakage, Wall Downgrade, Dual Control,
#    ACL Escalation Prevention & above_the_wall Envelope Precedence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nugget_mnpi_zero_leakage_dual_control_and_above_the_wall_envelope(api_client) -> None:
    pub_hdrs = mock_headers("user:public-analyst")
    deal_hdrs = mock_headers("user:private-deal-team")
    steward_hdrs = mock_headers("user:fund-steward")
    director_hdrs = mock_headers("user:overage-director", groups_overage=True)
    revoked_hdrs = mock_headers("user:revoked-analyst")

    # 1. Revoked principal -> 401
    rev_resp = await api_client.get("/api/v1/knowledge/nuggets", headers=revoked_hdrs)
    assert rev_resp.status_code == 401

    # 2. Zero existence leakage: public analyst targeting private_side entity -> uniform 404
    leak_target = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": "Probe private project",
            "suggested_fix": "Should return 404",
        },
    )
    missing_target = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:does-not-exist-999",
            "snippet_excerpt": "Probe missing project",
            "suggested_fix": "Should return 404",
        },
    )
    assert leak_target.status_code == 404
    assert missing_target.status_code == 404

    # 3. Wall downgrade rejected with 403
    downgrade_resp = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "entity_key": "proj:project-cobalt-lme",
            "wall_side": "public_side",
            "snippet_excerpt": "Attempting wall downgrade",
            "suggested_fix": "Must be blocked with 403",
        },
    )
    assert downgrade_resp.status_code == 403

    # 4. Non-steward attempting to widen read_acl_groups or hijack write_acl_groups -> 403
    widen_read = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "entity_key": "issuer:solis-medtech",
            "read_acl_groups": ["firm-all"],
            "snippet_excerpt": "Trying to broaden Solis ACL",
            "suggested_fix": "Blocked",
        },
    )
    assert widen_read.status_code == 403

    hijack_write = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "write_acl_groups": ["public-research"],
            "snippet_excerpt": "Trying to self-grant write_acl_groups",
            "suggested_fix": "Blocked",
        },
    )
    assert hijack_write.status_code == 403

    # 5. Private-side nugget targeting issuer:solis-medtech (private-credit-deal-team only)
    solis_create = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "entity_key": "issuer:solis-medtech",
            "snippet_excerpt": "CANARY_SOLIS_NUGGET_7721",
            "suggested_fix": "Track Solis springing maturity trigger.",
            "auto_propose": True,
        },
    )
    assert solis_create.status_code == 201, solis_create.text
    solis_nid = solis_create.json()["nugget"]["nugget_id"]
    assert solis_create.json()["nugget"]["wall_side"] == "private_side"
    assert "nugget-proposal-restricted" in solis_create.json()["change_set"]["rule_ids"]
    assert solis_create.json()["change_set"]["allow_self_approval"] is False

    # Public analyst cannot see it in GET detail, list, or post-ACL counts_by_status
    assert (await api_client.get(f"/api/v1/knowledge/nuggets/{solis_nid}", headers=pub_hdrs)).status_code == 404
    pub_list = (await api_client.get("/api/v1/knowledge/nuggets", headers=pub_hdrs)).json()
    assert not any(n["nugget_id"] == solis_nid for n in pub_list["nuggets"])
    assert sum(pub_list["counts_by_status"].values()) == pub_list["total"]
    assert "CANARY_SOLIS_NUGGET_7721" not in str(pub_list)

    # Fund steward (NOT in private-credit-deal-team) gets 404 on GET and /triage (zero existence leakage)
    assert (await api_client.get(f"/api/v1/knowledge/nuggets/{solis_nid}", headers=steward_hdrs)).status_code == 404
    assert (
        await api_client.post(
            f"/api/v1/knowledge/nuggets/{solis_nid}/triage",
            headers=steward_hdrs,
            json={"action": "approve"},
        )
    ).status_code == 404

    # 6. Private-side DUAL CONTROL: steward submitting private_side nugget CANNOT self-approve;
    # distinct steward CAN approve!
    cobalt_create = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=director_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": "Cobalt LME amendment draft.",
            "suggested_fix": "Update Cobalt LME waterfall summary.",
            "auto_propose": True,
        },
    )
    assert cobalt_create.status_code == 201, cobalt_create.text
    cobalt_nid = cobalt_create.json()["nugget"]["nugget_id"]
    assert cobalt_create.json()["nugget"]["wall_side"] == "private_side"
    assert cobalt_create.json()["change_set"]["allow_self_approval"] is False
    assert "nugget-proposal-restricted" in cobalt_create.json()["change_set"]["rule_ids"]

    # Director cannot self-approve their own private_side nugget -> 403
    self_approve = await api_client.post(
        f"/api/v1/knowledge/nuggets/{cobalt_nid}/triage",
        headers=director_hdrs,
        json={"action": "approve"},
    )
    assert self_approve.status_code == 403

    # Distinct steward (user:fund-steward has compliance-oversight + fund-stewards) CAN approve!
    distinct_approve = await api_client.post(
        f"/api/v1/knowledge/nuggets/{cobalt_nid}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Independent steward sign-off"},
    )
    assert distinct_approve.status_code == 200, distinct_approve.text
    assert distinct_approve.json()["nugget"]["status"] == "ratified"
    assert distinct_approve.json()["change_set"]["status"] == "merged"

    # 7. above_the_wall envelope precedence in versioning_routes.py:
    # Proposing an above_the_wall ChangeSet emits lake.proposal.created visible ONLY to above_the_wall
    above_cs_resp = await api_client.post(
        "/api/v1/change-sets",
        headers={**director_hdrs, "X-Change-Source": "nugget"},
        json={
            "title": "Above-the-wall compliance policy",
            "reason": "Compliance oversight test",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": "kf:above-wall-compliance-note",
                    "payload": {
                        "item_id": "kf:above-wall-compliance-note",
                        "knowledge_kind": "domain_knowledge",
                        "display_name": "Above Wall Policy",
                        "slug": "above-wall-compliance-note",
                        "source_path": "knowledge/domain_knowledge/above-wall-compliance-note.md",
                        "body_markdown": "# Above Wall\n\nRestricted.\n",
                        "wall_side": "above_the_wall",
                        "read_acl_groups": ["compliance-oversight"],
                        "write_acl_groups": ["compliance-oversight"],
                    },
                }
            ],
        },
    )
    assert above_cs_resp.status_code == 201, above_cs_resp.text
    above_cid = above_cs_resp.json()["change_set"]["change_id"]
    assert above_cs_resp.json()["change_set"]["status"] == "proposed"

    # Hidden from both public_side and private_side callers polling /api/v1/events/poll!
    pub_evs = (
        await api_client.post(
            "/api/v1/events/poll",
            headers=pub_hdrs,
            json={"name": "lake.proposal.created", "limit": 100},
        )
    ).json()["events"]
    deal_evs = (
        await api_client.post(
            "/api/v1/events/poll",
            headers=deal_hdrs,
            json={"name": "lake.proposal.created", "limit": 100},
        )
    ).json()["events"]
    stew_evs = (
        await api_client.post(
            "/api/v1/events/poll",
            headers=steward_hdrs,
            json={"name": "lake.proposal.created", "limit": 100},
        )
    ).json()["events"]
    assert not any(ev["data"].get("change_id") == above_cid for ev in pub_evs)
    assert not any(ev["data"].get("change_id") == above_cid for ev in deal_evs)
    matched_above = [ev for ev in stew_evs if ev["data"].get("change_id") == above_cid]
    assert len(matched_above) == 1
    assert matched_above[0]["data"]["scope_summary"]["wall_side"] == "above_the_wall"


# ---------------------------------------------------------------------------
# 4. MCP flag_knowledge_gap & Code Mode flagKnowledgeGap (Legacy + Nugget)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_and_codemode_flag_knowledge_gap_backward_compat_and_nuggets(api_app) -> None:
    ctx = api_app.state.runtime
    pub = build_principal_from_fixture("user:public-analyst")

    # 1. FastMCP direct client bound to public-analyst
    ctx.mcp_runtime.default_principal = pub
    mcp = create_primitive_mcp_server(ctx.mcp_runtime)

    async with Client(mcp) as client:
        # 1a. Legacy 5-arg call preserves exact 9-key quarantined claim path
        legacy_res = await client.call_tool(
            "flag_knowledge_gap",
            {
                "subject_key_or_topic": "veh:alpha-credit-offshore-lp",
                "kind": "stale",
                "description": "Custodian side letter addendum references ADM-904X",
                "severity": "high",
                "suggested_source": "https://docs.example.com/feed?token=LEGACY_SECRET_1",
            },
        )
        legacy_data = legacy_res.structured_content
        assert set(legacy_data.keys()) == {
            "quarantined",
            "kind",
            "severity",
            "claim",
            "conflict_detected",
            "conflict_set_id",
            "data_epoch",
            "policy_epoch",
            "receipt_id",
        }
        assert legacy_data["quarantined"] is True
        assert legacy_data["kind"] == "stale"
        assert legacy_data["claim"] is not None
        assert "LEGACY_SECRET_1" not in str(legacy_data["claim"]["provenance"].get("evidence_uri"))

        # 1b. BYO-Traces nugget call with subject_key_or_topic omitted + clarifications
        nug_res = await client.call_tool(
            "flag_knowledge_gap",
            {
                "kind": "correction",
                "trace_id": "tr_mcp_100",
                "trace_url": "https://smith.langchain.com/r/tr_mcp_100?api_key=MCP_SECRET_42&tab=io",
                "source_platform": "langsmith",
                "skill_id": "crm-fund-mapping",
                "section_id": "step-by-step-procedure",
                "snippet_excerpt": "Wrong fund mapping in CRM flow.",
                "suggested_fix": "Verify fund_family canonical key before Salesforce upsert.",
                "clarifications": [
                    {
                        "question": "Applies to co-invest vehicles?",
                        "answer": "Only commingled fund families.",
                    }
                ],
                "auto_propose": True,
            },
        )
        nug_data = nug_res.structured_content
        # Preserves all 9 legacy keys
        for legacy_k in (
            "quarantined",
            "kind",
            "severity",
            "claim",
            "conflict_detected",
            "conflict_set_id",
            "data_epoch",
            "policy_epoch",
            "receipt_id",
        ):
            assert legacy_k in nug_data
        assert nug_data["claim"] is None
        assert nug_data["nugget_id"].startswith("nug-")
        assert nug_data["change_set_id"] is not None
        assert nug_data["status"] == "proposed"
        assert "MCP_SECRET_42" not in (nug_data["nugget"]["trace_url"] or "")
        assert nug_data["nugget_id"] in nug_res.content[0].text

        # 1c. Legacy kind + BYO-Traces fields auto-maps to NuggetKind
        mapped_res = await client.call_tool(
            "flag_knowledge_gap",
            {
                "kind": "stale",
                "trace_id": "tr_mcp_101",
                "skill_id": "crm-fund-mapping",
                "snippet_excerpt": "Old table name referenced",
                "suggested_fix": "Use new crosswalk view",
                "auto_propose": False,
            },
        )
        assert mapped_res.structured_content["kind"] == "schema_drift"
        assert mapped_res.structured_content["status"] == "ingested"

        # 1d. SSRF rejection on trace_url (without echoing secret)
        with pytest.raises(ToolError) as ssrf_err:
            await client.call_tool(
                "flag_knowledge_gap",
                {
                    "kind": "correction",
                    "trace_url": "http://169.254.169.254/latest/meta-data/?token=AWS_META_SECRET_99",
                    "snippet_excerpt": "x",
                    "suggested_fix": "y",
                },
            )
        assert "blocked" in str(ssrf_err.value).lower()
        assert "AWS_META_SECRET_99" not in str(ssrf_err.value)

        # 1e. Zero existence leakage on private entity key -> not_found (404)
        with pytest.raises(ToolError) as leak_err:
            await client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "proj:project-cobalt-lme",
                    "kind": "correction",
                    "snippet_excerpt": "Probe private entity",
                    "suggested_fix": "Must 404",
                },
            )
        assert "not found" in str(leak_err.value).lower()

        # 1f. Invalid clarifications -> validation_error (422)
        with pytest.raises(ToolError) as bad_clar:
            await client.call_tool(
                "flag_knowledge_gap",
                {
                    "kind": "nuance",
                    "snippet_excerpt": "x",
                    "suggested_fix": "y",
                    "clarifications": [{"question": "Only question, empty answer", "answer": "   "}],
                },
            )
        assert "clarification" in str(bad_clar.value).lower()

    # 2. Code Mode search_sdk + execute_code (both flagKnowledgeGap and flag_knowledge_gap alias)
    sdk_hits = search_sdk("nugget trace clarifications", principal=pub, policy=ctx.registry.policy)
    assert any(m["name"] == "flagKnowledgeGap" for m in sdk_hits["methods"])

    cm_nug = await execute_code(
        """
        return await lake.flagKnowledgeGap({
            kind: "workflow_pattern",
            trace_id: "tr_cm_202",
            trace_url: "https://cloud.langfuse.com/trace/tr_cm_202?sig=CM_SECRET_88",
            source_platform: "langfuse",
            skill_id: "crm-fund-mapping",
            section_id: "purpose-binding-scope",
            snippet_excerpt: "Repeated dual-role check pattern",
            suggested_fix: "Check acts_as_lp_client before scheduling LP review.",
            clarifications: [{ question: "Required for prospects too?", answer: "Yes." }],
            auto_propose: true
        });
        """,
        runtime=ctx.mcp_runtime,
        principal=pub,
    )
    assert cm_nug["ok"] is True, cm_nug
    assert cm_nug["result"]["nugget_id"].startswith("nug-")
    assert cm_nug["result"]["change_set_id"] is not None
    assert "CM_SECRET_88" not in (cm_nug["result"]["nugget"]["trace_url"] or "")

    cm_legacy = await execute_code(
        """
        return await lake.flag_knowledge_gap({
            subject_key_or_topic: "veh:alpha-credit-offshore-lp",
            kind: "gap",
            description: "Legacy code mode gap report",
            severity: "low"
        });
        """,
        runtime=ctx.mcp_runtime,
        principal=pub,
    )
    assert cm_legacy["ok"] is True, cm_legacy
    assert cm_legacy["result"]["claim"] is not None
    assert "nugget_id" not in cm_legacy["result"]

    cm_leak = await execute_code(
        """
        try {
            await lake.flagKnowledgeGap({
                subject_key_or_topic: "proj:project-cobalt-lme",
                kind: "correction",
                snippet_excerpt: "Probe",
                suggested_fix: "Should fail"
            });
            return { leaked: true };
        } catch (err) {
            return { leaked: false, code: err.code || String(err) };
        }
        """,
        runtime=ctx.mcp_runtime,
        principal=pub,
    )
    assert cm_leak["ok"] is True
    assert cm_leak["result"]["leaked"] is False
    assert cm_leak["result"]["code"] == "not_found"

    # 3. Bare LakeRuntime fallback (without pre-wired extra["nuggets"])
    bare_runtime = LakeRuntime(
        get_store=lambda: ctx.registry.store,
        get_retrieval=lambda: ctx.registry.retrieval,
        get_policy=lambda: ctx.registry.policy,
        get_graph=lambda: ctx.registry.graph,
        extra={},
    )
    bare_res = await tool_flag_knowledge_gap(
        bare_runtime,
        pub,
        kind="nuance",
        snippet_excerpt="Fallback service check",
        suggested_fix="Lazily constructed KnowledgeNuggetService persists nugget",
        auto_propose=False,
    )
    assert bare_res["nugget_id"].startswith("nug-")
    assert bare_res["status"] == "ingested"
    assert await ctx.registry.store.get_knowledge_nugget(bare_res["nugget_id"], principal=pub) is not None

    # 4. Discovery endpoints document /api/v1/knowledge/nuggets under Boundmark branding
    from context_api.discovery import build_agents_manifest, render_llms_txt

    llms = render_llms_txt([])
    assert "/api/v1/knowledge/nuggets" in llms
    assert "# Boundmark — Governed Knowledge Twin for AI Agents" in llms
    manifest = build_agents_manifest([])
    assert manifest["nuggets_endpoint"] == "/api/v1/knowledge/nuggets"
    assert manifest["name"] == "Boundmark"
    assert manifest["tagline"] == "Governed Knowledge Twin for AI Agents"


# ---------------------------------------------------------------------------
# 5. Iteration 2 Security, Governance, Reliability & Functional Regressions
# ---------------------------------------------------------------------------


def test_trace_url_hardened_ssrf_and_userinfo_scrubbing() -> None:
    # Userinfo stripped cleanly both WITH and WITHOUT query string (and with custom port)
    assert (
        validate_trace_url(
            "https://user:pass@smith.langchain.com/r/1?token=SECRET&api_key=K&x-amz-signature=S&client_secret=CS&run=keep"
        )
        == "https://smith.langchain.com/r/1?run=keep"
    )
    assert (
        validate_trace_url("https://user:pass@smith.langchain.com/r/1")
        == "https://smith.langchain.com/r/1"
    )
    assert (
        validate_trace_url("https://user:pass@smith.langchain.com:8443/r/1")
        == "https://smith.langchain.com:8443/r/1"
    )
    assert (
        validate_trace_url("https://useronly@cloud.langfuse.com/trace/42")
        == "https://cloud.langfuse.com/trace/42"
    )

    # Alternate BSD-style IPv4, trailing-dot FQDNs, CGNAT, invalid octal, IPv6-mapped
    for bad_url in (
        "http://0177.0.0.1/t",
        "http://0177.0.0.01/t",
        "http://0x7f.0.0.1/t",
        "http://127.1/t",
        "http://127.0.1/t",
        "http://2130706433/t",
        "http://0x7f000001/t",
        "http://0/t",
        "http://08.0.0.1/t",
        "http://localhost./t",
        "http://sub.localhost/t",
        "http://metadata./t",
        "http://metadata.google.internal./t",
        "http://collector.internal./t",
        "http://service.local./t",
        "http://100.64.0.1/t",
        "http://[::ffff:100.64.0.1]/t",
        "http://[::ffff:127.0.0.1]/t",
        "http://[::1]/t",
    ):
        with pytest.raises(ValidationError):
            validate_trace_url(bad_url)


def test_patch_markdown_section_reversed_markers_no_crash() -> None:
    nug = KnowledgeNugget(
        nugget_id="nug-corner-1",
        title="Corner Title",
        snippet_excerpt="Excerpt",
        suggested_fix="Graceful fallback fix",
    )

    # 1. Reversed markers with unmatched section_id -> Pass-2 idempotent & preserves ## Procedure
    malformed = "# Doc\n\n<!-- /nugget:nug-corner-1 -->\nmiddle\n<!-- nugget:nug-corner-1 -->\n"
    patched, sec_id = patch_markdown_section(malformed, section_id="procedure", nugget=nug)
    patched2, sec_id2 = patch_markdown_section(patched, section_id="procedure", nugget=nug)
    assert "\r" not in patched and "\r" not in patched2
    assert patched.endswith("\n")
    assert sec_id == "procedure" and sec_id2 == "procedure"
    assert patched == patched2
    assert "Graceful fallback fix" in patched2
    assert "## Procedure" in patched2
    assert "middle" in patched2

    # 2. Reversed markers before matching ## Procedure (CRLF input) -> Pass-2 idempotent & zero deletion
    md_rev = (
        "# Doc\r\n\r\n<!-- /nugget:nug-corner-1 -->\r\nmiddle text\r\n<!-- nugget:nug-corner-1 -->"
        "\r\n\r\n## Procedure\r\n\r\nOriginal critical step.\r\n"
    )
    rev1, _ = patch_markdown_section(md_rev, section_id="procedure", nugget=nug)
    rev2, _ = patch_markdown_section(rev1, section_id="procedure", nugget=nug)
    assert "\r" not in rev1 and "\r" not in rev2
    assert rev1 == rev2
    assert "## Procedure" in rev2
    assert "Original critical step." in rev2
    assert "middle text" in rev2

    # 3. Reversed markers with section_id=None -> Pass-2 idempotent & preserves ## Curated Updates
    none1, none_sec1 = patch_markdown_section(malformed, section_id=None, nugget=nug)
    none2, none_sec2 = patch_markdown_section(none1, section_id=None, nugget=nug)
    assert none_sec1 == "curated-updates" and none_sec2 == "curated-updates"
    assert none1 == none2
    assert "## Curated Updates" in none2

    # 4. Orphan start-only marker before target section -> Pass-2 idempotent & zero deletion
    md_orphan = "# Doc\n\n<!-- nugget:nug-corner-1 -->\n\n## Procedure\n\nKeep this critical step!\n"
    orp1, _ = patch_markdown_section(md_orphan, section_id="procedure", nugget=nug)
    orp2, _ = patch_markdown_section(orp1, section_id="procedure", nugget=nug)
    assert orp1 == orp2
    assert "## Procedure" in orp2
    assert "Keep this critical step!" in orp2
    assert "Graceful fallback fix" in orp2

    # 5. Nested / double-start markers -> replaces only innermost pair, preserves intervening text
    md_nested = (
        "# Doc\n\n<!-- nugget:nug-corner-1 -->\nImportant text between\n"
        "<!-- nugget:nug-corner-1 -->\nOld inner\n<!-- /nugget:nug-corner-1 -->\n"
    )
    nest1, _ = patch_markdown_section(md_nested, section_id="procedure", nugget=nug)
    nest2, _ = patch_markdown_section(nest1, section_id="procedure", nugget=nug)
    assert nest1 == nest2
    assert "Important text between" in nest2
    assert "Old inner" not in nest2
    assert "Graceful fallback fix" in nest2


@pytest.mark.asyncio
async def test_nugget_narrowed_acl_no_changeset_leak_disjoint_compartment_and_firm_all_guard(
    api_client, api_app
) -> None:
    deal_hdrs = mock_headers("user:private-deal-team")
    steward_hdrs = mock_headers("user:fund-steward")

    # 1A. Multi-target (public skill + Solis restricted entity): ChangeSet MUST inherit narrowed ACL!
    r1a = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "entity_key": "issuer:solis-medtech",
            "snippet_excerpt": "CANARY_SOLIS_REDLINE_LEAK_999",
            "suggested_fix": "SOLIS_CONFIDENTIAL_DEAL_TERM_999",
            "auto_propose": True,
        },
    )
    assert r1a.status_code == 201, r1a.text
    assert r1a.json()["nugget"]["wall_side"] == "private_side"
    assert r1a.json()["nugget"]["read_acl_groups"] == ["private-credit-deal-team"]
    nid1a = r1a.json()["nugget"]["nugget_id"]
    cid1a = r1a.json()["change_id"]
    assert cid1a is not None
    # user:fund-steward (in firm-all, NOT in private-credit-deal-team) MUST get 404 on BOTH!
    assert (await api_client.get(f"/api/v1/knowledge/nuggets/{nid1a}", headers=steward_hdrs)).status_code == 404
    cs1a_resp = await api_client.get(f"/api/v1/change-sets/{cid1a}", headers=steward_hdrs)
    assert cs1a_resp.status_code == 404
    assert "SOLIS_CONFIDENTIAL_DEAL_TERM_999" not in cs1a_resp.text

    # 1B. Caller-narrowed (public skill + wall_side=private_side + read_acl_groups=[private-credit-deal-team])
    r1b = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "wall_side": "private_side",
            "read_acl_groups": ["private-credit-deal-team"],
            "snippet_excerpt": "CANARY_NARROW_ACL_888",
            "suggested_fix": "NARROW_ACL_SECRET_888",
            "auto_propose": True,
        },
    )
    assert r1b.status_code == 201, r1b.text
    nid1b = r1b.json()["nugget"]["nugget_id"]
    cid1b = r1b.json()["change_id"]
    assert (await api_client.get(f"/api/v1/knowledge/nuggets/{nid1b}", headers=steward_hdrs)).status_code == 404
    cs1b_resp = await api_client.get(f"/api/v1/change-sets/{cid1b}", headers=steward_hdrs)
    assert cs1b_resp.status_code == 404
    assert "NARROW_ACL_SECRET_888" not in cs1b_resp.text

    # 2. Dual-target disjoint ACL compartments (Cobalt KI + Solis entity) MUST fail closed with 403!
    from context_core.models import KnowledgeItem

    cobalt_memo = KnowledgeItem(
        item_id="kf:private-cobalt-memo",
        knowledge_kind="domain_knowledge",
        display_name="Private Cobalt Memo",
        slug="private-cobalt-memo",
        source_path="knowledge/domain_knowledge/private-cobalt-memo.md",
        body_markdown="# Cobalt Memo\n\n## Notes\n\nConfidential.\n",
        wall_side=WallSide.private_side,
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
        write_acl_groups=["fund-stewards", "compliance-oversight"],
        content_sha256=lf_sha256_text("# Cobalt Memo\n\n## Notes\n\nConfidential.\n"),
    )
    await api_app.state.runtime.registry.store.upsert_knowledge_item(cobalt_memo)

    r_disjoint = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "knowledge_item_id": "kf:private-cobalt-memo",
            "entity_key": "issuer:solis-medtech",
            "snippet_excerpt": "MIXED_SOLIS_AND_COBALT_CANARY",
            "suggested_fix": "MIXED_SOLIS_FIX",
            "auto_propose": False,
        },
    )
    assert r_disjoint.status_code == 403

    # 3A. Non-steward explicitly passing read_acl_groups=["firm-all"] on restricted targeted nugget -> 403!
    r_firm_all = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "wall_side": "private_side",
            "read_acl_groups": ["firm-all"],
            "snippet_excerpt": "Attempt firm-all on restricted targeted nugget",
            "suggested_fix": "Must be blocked",
            "auto_propose": False,
        },
    )
    assert r_firm_all.status_code == 403

    # 3B. Upgrading public_side/firm-all target to private_side with read_acl_groups omitted
    # narrows default read_acl_groups to caller's non-firm-all groups!
    r_upgrade_default = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "wall_side": "private_side",
            "snippet_excerpt": "Upgraded wall without explicit ACL",
            "suggested_fix": "Default ACL must drop firm-all",
            "auto_propose": True,
        },
    )
    assert r_upgrade_default.status_code == 201, r_upgrade_default.text
    eff_acls = r_upgrade_default.json()["nugget"]["read_acl_groups"]
    assert "firm-all" not in eff_acls
    expected_deal_groups = set(build_principal_from_fixture("user:private-deal-team").groups) - {
        "firm-all"
    }
    assert set(eff_acls) == expected_deal_groups

    # 3C. Private caller with ONLY "firm-all" group fails closed with AuthorizationError
    from context_core.exceptions import AuthorizationError
    from context_core.models import KnowledgeNuggetCreateInput, Principal

    only_firm_all = Principal(
        user_id="user:private-no-compartment",
        email="private-no-compartment@example.com",
        display_name="Private Without Compartment",
        wall_side=WallSide.private_side,
        groups=frozenset({"firm-all"}),
        roles=frozenset({"analyst"}),
    )
    with pytest.raises(AuthorizationError):
        await api_app.state.runtime.nuggets.create_nugget(
            KnowledgeNuggetCreateInput(
                kind="nuance",
                skill_id="crm-fund-mapping",
                wall_side=WallSide.private_side,
                snippet_excerpt="No compartment",
                suggested_fix="Must fail closed",
                auto_propose=False,
            ),
            only_firm_all,
        )


@pytest.mark.asyncio
async def test_nugget_restricted_dual_control_blocks_direct_and_laundered_self_approval(
    api_client,
) -> None:
    deal_hdrs = mock_headers("user:private-deal-team")
    steward_hdrs = mock_headers("user:fund-steward")
    director_hdrs = mock_headers("user:overage-director", groups_overage=True)

    # Bypass 3A: steward creates restricted nugget with auto_propose=False -> direct /triage approve MUST 403!
    r_3a = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": "Direct self-ratify attempt",
            "suggested_fix": "Must require independent steward",
            "auto_propose": False,
        },
    )
    assert r_3a.status_code == 201, r_3a.text
    nid_3a = r_3a.json()["nugget"]["nugget_id"]
    assert r_3a.json()["change_id"] is None

    self_3a = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_3a}/triage",
        headers=steward_hdrs,
        json={"action": "approve"},
    )
    assert self_3a.status_code == 403

    # Independent steward CAN ratify
    other_3a = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_3a}/triage",
        headers=director_hdrs,
        json={"action": "approve", "comment": "Independent approval"},
    )
    assert other_3a.status_code == 200
    assert other_3a.json()["nugget"]["status"] == "ratified"

    # Bypass 3A (above_the_wall): steward creates ATW nugget with auto_propose=False -> self /triage approve MUST 403!
    r_atw_3a = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "nuance",
            "wall_side": "above_the_wall",
            "snippet_excerpt": "ATW self-ratify attempt",
            "suggested_fix": "Must require second steward",
            "auto_propose": False,
        },
    )
    assert r_atw_3a.status_code == 201, r_atw_3a.text
    nid_atw_3a = r_atw_3a.json()["nugget"]["nugget_id"]
    assert (
        await api_client.post(
            f"/api/v1/knowledge/nuggets/{nid_atw_3a}/triage",
            headers=steward_hdrs,
            json={"action": "approve"},
        )
    ).status_code == 403

    # Bypass 3B: author-laundering via /propose (non-steward proposes steward's auto_propose=False nugget)
    r_3b = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": "Laundered propose attempt",
            "suggested_fix": "Must still enforce dual-control on submitter",
            "auto_propose": False,
        },
    )
    assert r_3b.status_code == 201, r_3b.text
    nid_3b = r_3b.json()["nugget"]["nugget_id"]

    # Non-steward calls /propose -> ChangeSet.author_id becomes user:private-deal-team
    prop_3b = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_3b}/propose",
        headers=deal_hdrs,
    )
    assert prop_3b.status_code == 201, prop_3b.text
    cid_3b = prop_3b.json()["change_id"]
    assert prop_3b.json()["change_set"]["author_id"] == "user:private-deal-team"

    # Original submitter CANNOT self-approve via /triage -> 403!
    launder_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_3b}/triage",
        headers=steward_hdrs,
        json={"action": "approve"},
    )
    assert launder_triage.status_code == 403

    # Original submitter CANNOT self-approve via direct /api/v1/change-sets/{cid}/approve -> 403!
    launder_direct = await api_client.post(
        f"/api/v1/change-sets/{cid_3b}/approve",
        headers=steward_hdrs,
        json={"comment": "Attempting direct self-approve"},
    )
    assert launder_direct.status_code == 403

    # Independent steward CAN approve via direct /api/v1/change-sets/{cid}/approve -> 200 merged & ratified!
    indep_direct = await api_client.post(
        f"/api/v1/change-sets/{cid_3b}/approve",
        headers=director_hdrs,
        json={"comment": "Independent dual-control sign-off"},
    )
    assert indep_direct.status_code == 200, indep_direct.text
    assert indep_direct.json()["change_set"]["status"] == "merged"
    nug_3b_after = (
        await api_client.get(f"/api/v1/knowledge/nuggets/{nid_3b}", headers=director_hdrs)
    ).json()
    assert nug_3b_after["nugget"]["status"] == "ratified"


@pytest.mark.asyncio
async def test_untargeted_nugget_opaque_id_no_wire_prose_leak_and_rest_mcp_ssrf_userinfo_parity(
    api_client, api_app, tmp_path
) -> None:
    steward_hdrs = mock_headers("user:fund-steward")
    pub_hdrs = mock_headers("user:public-analyst")

    # 1. Fix 6: Untargeted above_the_wall nugget with no explicit title emits opaque target_id (zero prose!)
    r_atw = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "correction",
            "wall_side": "above_the_wall",
            "snippet_excerpt": "SECRET_ATW_SNIPPET_PROSE_5544",
            "suggested_fix": "SECRET_ATW_SUGGESTED_FIX_PROSE_5544",
            "auto_propose": True,
        },
    )
    assert r_atw.status_code == 201, r_atw.text
    atw_nid = r_atw.json()["nugget"]["nugget_id"]
    atw_cid = r_atw.json()["change_id"]
    expected_tid = f"kf:nugget-{atw_nid.removeprefix('nug-')}"

    stew_evs = (
        await api_client.post(
            "/api/v1/events/poll",
            headers=steward_hdrs,
            json={"name": "lake.proposal.created", "limit": 100},
        )
    ).json()["events"]
    matched = [ev for ev in stew_evs if ev["data"].get("change_id") == atw_cid]
    assert len(matched) == 1
    assert matched[0]["data"]["scope_summary"]["target_id"] == expected_tid
    wire_str = str(matched[0]).lower()
    assert "secret_atw" not in wire_str
    assert "secret-atw" not in wire_str
    assert "suggested-fix" not in wire_str

    # 2. Fix 5: REST & MCP reject alternate-IP/trailing-dot/CGNAT SSRF and scrub userinfo credentials
    for bad_url in ("http://0177.0.0.1/t", "http://localhost./t", "http://100.64.0.1/t"):
        r_bad = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "trace_url": bad_url,
                "snippet_excerpt": "x",
                "suggested_fix": "y",
                "auto_propose": False,
            },
        )
        assert r_bad.status_code in (400, 422), (bad_url, r_bad.status_code, r_bad.text)

    r_ui = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "trace_url": "https://alice:topsecret@smith.langchain.com/r/99",
            "snippet_excerpt": "x",
            "suggested_fix": "y",
            "auto_propose": False,
        },
    )
    assert r_ui.status_code == 201, r_ui.text
    assert r_ui.json()["nugget"]["trace_url"] == "https://smith.langchain.com/r/99"
    assert "topsecret" not in r_ui.text

    # MCP parity (SSRF + userinfo scrubbing + Fix 8 kf:/skill: fallthrough + Code Mode auto_propose=null)
    ctx = api_app.state.runtime
    pub = build_principal_from_fixture("user:public-analyst")

    for bad_url in ("http://0177.0.0.1/t", "http://localhost./t", "http://100.64.0.1/t"):
        with pytest.raises(ValidationError) as exc_info:
            await tool_flag_knowledge_gap(
                ctx.mcp_runtime,
                pub,
                kind="correction",
                trace_url=bad_url,
                snippet_excerpt="x",
                suggested_fix="y",
                auto_propose=False,
            )
        assert exc_info.value.code == "ssrf_blocked"

    mcp_ui = await tool_flag_knowledge_gap(
        ctx.mcp_runtime,
        pub,
        kind="correction",
        trace_url="https://bob:mcpsecret@smith.langchain.com/r/100",
        snippet_excerpt="x",
        suggested_fix="y",
        auto_propose=False,
    )
    assert mcp_ui["nugget"]["trace_url"] == "https://smith.langchain.com/r/100"
    assert "mcpsecret" not in str(mcp_ui)

    # Case-insensitive HTTP/HTTPS scheme promotion from suggested_source to trace_url
    mcp_upper_src = await tool_flag_knowledge_gap(
        ctx.mcp_runtime,
        pub,
        kind="correction",
        suggested_source="HTTPS://alice:uppersec@smith.langchain.com/r/101?client_secret=CS_U&run=ok",
        snippet_excerpt="x",
        suggested_fix="y",
        auto_propose=False,
    )
    assert mcp_upper_src["nugget"]["trace_url"] == "https://smith.langchain.com/r/101?run=ok"
    assert "uppersec" not in str(mcp_upper_src)
    assert "CS_U" not in str(mcp_upper_src)

    # 2F: Legacy kind="gap" with octal loopback suggested_source rejected (direct + Code Mode)
    with pytest.raises(ValidationError) as legacy_ssrf_exc:
        await tool_flag_knowledge_gap(
            ctx.mcp_runtime,
            pub,
            kind="gap",
            description="Legacy SSRF octal 0177",
            suggested_source="HTTP://0177.0.0.1/t",
        )
    assert legacy_ssrf_exc.value.code == "ssrf_blocked"

    cm_legacy_ssrf = await execute_code(
        """
        return await lake.flagKnowledgeGap({
            kind: "gap",
            description: "Code Mode legacy SSRF octal 0177",
            suggested_source: "HTTP://0177.0.0.1/t"
        });
        """,
        runtime=ctx.mcp_runtime,
        principal=pub,
    )
    assert cm_legacy_ssrf["ok"] is False, cm_legacy_ssrf
    assert cm_legacy_ssrf["error"]["code"] == "ssrf_blocked"

    # 2G: Legacy kind="gap" strips BOTH user:pass@ userinfo AND token=S from HTTP(S) suggested_source
    legacy_ui = await tool_flag_knowledge_gap(
        ctx.mcp_runtime,
        pub,
        kind="gap",
        description="Legacy userinfo and secret query scrub",
        suggested_source="HTTPS://user:pass@smith.langchain.com/r/1?token=S&run=ok",
    )
    assert legacy_ui["claim"]["provenance"]["evidence_uri"] == "https://smith.langchain.com/r/1?run=ok"
    assert "user:pass" not in str(legacy_ui)
    assert "token=S" not in str(legacy_ui)

    # 2H: Dual-field nugget with valid trace_url AND malicious suggested_source must reject (no short-circuit)
    with pytest.raises(ValidationError) as dual_ssrf_exc:
        await tool_flag_knowledge_gap(
            ctx.mcp_runtime,
            pub,
            kind="correction",
            description="Dual-field SSRF check",
            trace_url="https://smith.langchain.com/r/valid",
            suggested_source="HTTP://0177.0.0.1/t",
            auto_propose=False,
        )
    assert dual_ssrf_exc.value.code == "ssrf_blocked"

    # Non-HTTP(S) suggested_source values remain accepted identically on legacy kind="gap"
    for non_http_src in (
        "s3://lake-bucket/evidence/report.pdf",
        "context://entities/veh:alpha-credit-offshore-lp",
        "docs/guide.md",
    ):
        non_http_res = await tool_flag_knowledge_gap(
            ctx.mcp_runtime,
            pub,
            kind="gap",
            description=f"Non-HTTP source {non_http_src}",
            suggested_source=non_http_src,
        )
        assert non_http_res["claim"]["provenance"]["evidence_uri"] == non_http_src

    # Fix 8a: Simultaneous subject_key_or_topic="kf:..." + knowledge_item_id="kf:..."
    mcp_kf = await tool_flag_knowledge_gap(
        ctx.mcp_runtime,
        pub,
        subject_key_or_topic="kf:skill-crm-fund-mapping",
        knowledge_item_id="kf:skill-crm-fund-mapping",
        kind="correction",
        snippet_excerpt="Excerpt kf",
        suggested_fix="Fix kf",
        auto_propose=False,
    )
    assert mcp_kf["nugget"]["knowledge_item_id"] == "kf:skill-crm-fund-mapping"
    assert mcp_kf["nugget"]["entity_key"] is None

    # Fix 8b: Simultaneous subject_key_or_topic="skill:..." + skill_id="..."
    mcp_sk = await tool_flag_knowledge_gap(
        ctx.mcp_runtime,
        pub,
        subject_key_or_topic="skill:crm-fund-mapping",
        skill_id="crm-fund-mapping",
        kind="nuance",
        snippet_excerpt="Excerpt skill",
        suggested_fix="Fix skill",
        auto_propose=False,
    )
    assert mcp_sk["nugget"]["skill_id"] == "crm-fund-mapping"
    assert mcp_sk["nugget"]["entity_key"] is None

    # Fix 8c: Code Mode explicit auto_propose: null defaults to True (creates ChangeSet)
    cm_null = await execute_code(
        """
        return await lake.flagKnowledgeGap({
            kind: "nuance",
            skill_id: "crm-fund-mapping",
            snippet_excerpt: "Explicit null auto_propose",
            suggested_fix: "Should default to auto_propose=true",
            auto_propose: null
        });
        """,
        runtime=ctx.mcp_runtime,
        principal=pub,
    )
    assert cm_null["ok"] is True, cm_null
    assert cm_null["result"]["status"] == "proposed"
    assert cm_null["result"]["change_set_id"] is not None

    # Direct store parity: neither SQLite nor OKF persists user:pass@ on upsert_knowledge_nugget
    from context_adapters.okf_store import OkfMarkdownVaultStore
    from context_adapters.sqlite_store import SqliteBitemporalStore

    sqlite_st = SqliteBitemporalStore(tmp_path / "ui_parity.db")
    okf_st = OkfMarkdownVaultStore(tmp_path / "ui_parity_vault")
    try:
        raw_nug = KnowledgeNugget(
            nugget_id="nug-ui-store-1",
            title="Direct store userinfo scrub",
            trace_url="https://carol:dbpass@smith.langchain.com/r/7?client_secret=CS_9&view=1",
            snippet_excerpt="e",
            suggested_fix="f",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
        )
        s_saved = await sqlite_st.upsert_knowledge_nugget(raw_nug)
        o_saved = await okf_st.upsert_knowledge_nugget(raw_nug)
        assert s_saved.trace_url == "https://smith.langchain.com/r/7?view=1"
        assert o_saved.trace_url == "https://smith.langchain.com/r/7?view=1"
        nug_md = (tmp_path / "ui_parity_vault" / "nuggets" / "nug-ui-store-1.md").read_text(
            encoding="utf-8"
        )
        assert "dbpass" not in nug_md
        assert "CS_9" not in nug_md
    finally:
        await sqlite_st.close()
        await okf_st.close()

