"""Tier 5: White-Box Adversarial Hardening Regression Suite (Items 1-3 & Core Governance).

Covers all 14 Round 1 backend defects (FINDING-1..8, CHAL-B-01..06, CHAL-B-09), all 12
Round 2 second-order backend defects (R2A-01..08, R2-CHAL-B-01..04), all 6 Round 3
backend defects (R3A-01..04, R3-CHAL-B-01, R3-CHAL-B-03), AND all 4 Round 4 backend
defects (R4A-01..04):
  - FINDING-1..8, CHAL-B-01..06, CHAL-B-09: Round 1 hardening suite
  - R2A-01..08, R2-CHAL-B-01..04: Round 2 second-order hardening suite
  - R3A-01..04, R3-CHAL-B-01, R3-CHAL-B-03: Round 3 hardening suite
  - R4A-01: Cross-wall skill_subscription MNPI existence leakage & auto-merge blocked
  - R4A-02: Malformed IPv6 / invalid port URLs return 4xx/ValidationError (never HTTP 500)
  - R4A-03: Single-encoded URI secret scrubbing (%3D/%3B/%26, ?Bearer%20) & webhook target scrubbing
  - R4A-04: Peer steward triage(approve) succeeds on steward-authored untargeted nugget with custom write_acl_groups

Constraints:
  - 100% offline deterministic (`LLM_MODE=deterministic CONTEXT_LAKE_OFFLINE=1`)
  - Zero mocking of core business logic; zero skips/xfails
  - Safe Pattern B OTel capture (NEVER calls global `set_tracer_provider`)
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from mcp.shared.exceptions import MCPError
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Link, StatusCode

from context_adapters._store_common import _resolve_evidence_file
from context_api.app import create_app
from context_core import tracing as ct
from context_core.compression import lf_sha256_file, lf_sha256_text
from context_core.exceptions import ValidationError
from context_core.frontmatter import extract_frontmatter_wall_side
from context_core.models import KnowledgeItem, WallSide
from context_core.nuggets import (
    KnowledgeNugget,
    patch_markdown_section,
    scrub_trace_url,
    validate_trace_url,
)
from context_core.policy import (
    sanitize_uri_secrets as policy_sanitize_uri_secrets,
    scrub_uri_fragment,
    strip_uri_userinfo,
    validate_no_ssrf,
)
from context_core.receipts import build_receipt
from context_core.skill_context import extract_markdown_sections
from context_mcp.codemode import execute_code
from context_mcp.events_adapter import validate_webhook_target
from context_mcp.security import (
    sanitize_uri_secrets as mcp_sanitize_uri_secrets,
    validate_safe_uri,
)
from context_mcp.skill_provider import (
    check_subscription_uri_access,
    make_subscriptions_listen_gate,
)

from ._helpers import (
    FIXTURES_DIR,
    as_mcp_principal,
    auth_headers,
    build_principal,
    public_steward_jwt_headers,
    seed_private_skill,
    span_blob,
)


# ---------------------------------------------------------------------------
# FINDING-1: ChangeSetService ADR-003 MNPI Existence Oracle & ACL Inheritance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding1_changeset_claim_create_and_upsert_zero_mnpi_oracle(
    api_client: httpx.AsyncClient,
) -> None:
    """Public caller probing private MNPI entity/KI/subscription via /change-sets gets uniform 404 & zero leaks."""
    pub_hdrs = auth_headers("user:public-analyst")
    priv_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")

    priv_skill = await seed_private_skill(
        api_client,
        slug="cobalt-oracle-skill",
        item_id="kf:skill-cobalt-oracle-skill",
    )

    # 1. claim_create on private entity vs nonexistent entity -> identical 404 for both epistemic statuses
    for ep_status in ("unverified_observation", "approved_fact"):
        r_priv = await api_client.post(
            "/api/v1/change-sets",
            headers=pub_hdrs,
            json={
                "title": f"Probe private entity ({ep_status})",
                "reason": "Adversarial existence oracle check",
                "items": [
                    {
                        "record_type": "claim",
                        "op": "claim_create",
                        "payload": {
                            "subject_canonical_key": "proj:project-cobalt-lme",
                            "predicate": f"probe_{ep_status}",
                            "object_value": "probe value",
                            "epistemic_status": ep_status,
                        },
                    }
                ],
            },
        )
        r_miss = await api_client.post(
            "/api/v1/change-sets",
            headers=pub_hdrs,
            json={
                "title": f"Probe missing entity ({ep_status})",
                "reason": "Adversarial existence oracle check",
                "items": [
                    {
                        "record_type": "claim",
                        "op": "claim_create",
                        "payload": {
                            "subject_canonical_key": "proj:nonexistent-xyz-999",
                            "predicate": f"probe_{ep_status}",
                            "object_value": "probe value",
                            "epistemic_status": ep_status,
                        },
                    }
                ],
            },
        )
        assert r_priv.status_code == 404, r_priv.text
        assert r_miss.status_code == 404, r_miss.text
        assert r_priv.json()["error"]["code"] == r_miss.json()["error"]["code"] == "not_found"
        assert "ent:proj-project-cobalt-lme" not in r_priv.text

    # Public analyst sees zero leaked failed/proposed ChangeSets mentioning ent:proj-project-cobalt-lme
    for status_q in ("proposed", "failed", "merged"):
        r_list = await api_client.get(
            "/api/v1/change-sets",
            params={"status": status_q},
            headers=pub_hdrs,
        )
        assert r_list.status_code == 200
        assert "ent:proj-project-cobalt-lme" not in r_list.text

    # 2. Private-side non-steward cannot downgrade wall_side, assign firm-all, or broaden read_acl_groups
    r_downgrade = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Wall downgrade probe",
            "reason": "Attempt public_side claim on private entity",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "proj:project-cobalt-lme",
                        "predicate": "downgrade_probe",
                        "object_value": "leak",
                        "epistemic_status": "approved_fact",
                        "wall_side": "public_side",
                    },
                }
            ],
        },
    )
    assert r_downgrade.status_code == 403, r_downgrade.text

    r_firm_all = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Firm-all probe on private entity",
            "reason": "Attempt firm-all read ACL on private entity",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "proj:project-cobalt-lme",
                        "predicate": "firm_all_probe",
                        "object_value": "leak",
                        "epistemic_status": "approved_fact",
                        "wall_side": "private_side",
                        "read_acl_groups": ["firm-all"],
                    },
                }
            ],
        },
    )
    assert r_firm_all.status_code == 403, r_firm_all.text

    r_broaden = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "ACL broaden probe",
            "reason": "Attempt adding unowned group to private claim",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "proj:project-cobalt-lme",
                        "predicate": "broaden_probe",
                        "object_value": "leak",
                        "epistemic_status": "approved_fact",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "public-research"],
                    },
                }
            ],
        },
    )
    assert r_broaden.status_code == 403, r_broaden.text

    # 3. knowledge_item upsert on invisible private record returns 404 (not 403 existence oracle)
    r_ki_probe = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Probe private KI upsert",
            "reason": "Existence oracle test",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": priv_skill["item_id"],
                    "payload": {
                        "item_id": priv_skill["item_id"],
                        "knowledge_kind": "skill_procedure",
                        "display_name": "Probe",
                        "slug": priv_skill["slug"],
                        "source_path": "skills/cobalt-oracle-skill/SKILL.md",
                        "body_markdown": "# Probe\n",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                    },
                }
            ],
        },
    )
    assert r_ki_probe.status_code == 404, r_ki_probe.text
    assert r_ki_probe.json()["error"]["code"] == "not_found"

    # 4. skill_subscription delete on invisible private subscription returns 404 (not 403)
    r_sub = await api_client.post(
        "/api/v1/change-sets",
        headers=steward_hdrs,
        json={
            "title": "Create private subscription",
            "reason": "Fixture for delete oracle test",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "payload": {
                        "skill_id": priv_skill["slug"],
                        "target_type": "knowledge_item",
                        "target_id": priv_skill["item_id"],
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "compliance-oversight"],
                        "write_acl_groups": ["fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_sub.status_code in (200, 201), r_sub.text
    sub_id = r_sub.json()["change_set"]["items"][0]["record_id"]

    r_sub_del_priv = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Probe private sub delete",
            "reason": "Existence oracle test",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "delete",
                    "record_id": sub_id,
                    "payload": {"subscription_id": sub_id},
                }
            ],
        },
    )
    assert r_sub_del_priv.status_code == 404, r_sub_del_priv.text
    assert r_sub_del_priv.json()["error"]["code"] == "not_found"


# ---------------------------------------------------------------------------
# FINDING-2: trace_url CRLF, Control Chars, Whitespace & Invalid Ports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://smith.langchain.com/r/1\r\n## Injected\r\nEvil",
        "https://smith.langchain.com/r/1\n## Injected",
        "https://smith.langchain.com/r/1\x00evil",
        "https://smith.langchain.com/r/1\tevil",
        "https://smith.langchain.com/r/1\u0085evil",
        "https://smith.langchain.com/r/1 evil",
        "https://smith.langchain.com:99999/trace",
        "https://smith.langchain.com:0/trace",
        "https://smith.langchain.com:abc/trace",
        "https://smith.langchain.com/r\\evil",
    ],
)
async def test_tier5_finding2_trace_url_rejects_ctrl_whitespace_and_bad_ports(
    api_client: httpx.AsyncClient,
    bad_url: str,
) -> None:
    """validate_trace_url and REST nugget creation reject CRLF, control chars, whitespace, and bad ports."""
    with pytest.raises(ValidationError):
        validate_trace_url(bad_url)

    resp = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=auth_headers("user:public-analyst"),
        json={
            "kind": "correction",
            "skill_id": "crm-fund-mapping",
            "trace_url": bad_url,
            "snippet_excerpt": "Bad URL test excerpt",
            "suggested_fix": "Bad URL test fix",
            "auto_propose": False,
        },
    )
    assert resp.status_code in (400, 422), f"Expected rejection for {bad_url!r}, got {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------------------
# FINDING-3: Fragment / Session / JWT Scrubbing & validate_safe_uri Parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding3_fragment_session_jwt_scrubbing_and_validate_safe_uri_parity(
    api_client: httpx.AsyncClient,
) -> None:
    """REST nuggets, validate_trace_url, and validate_safe_uri scrub fragment/session/jwt secrets & block SSRF."""
    dirty = (
        "https://user:USERINFO_SECRET@smith.langchain.com/r/99"
        "?ok=1&session=SESS_SECRET&session_id=SID_SECRET&jwt=JWT_SECRET&bearer=B_SECRET&cookie=C_SECRET"
        "#token=FRAG_TOK&access_token=FRAG_ACC&api_key=FRAG_KEY&tab=summary"
    )
    resp = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=auth_headers("user:public-analyst"),
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "trace_url": dirty,
            "snippet_excerpt": "Fragment secret scrubbing verification",
            "suggested_fix": "Strip all secrets from query, userinfo, and fragment.",
            "auto_propose": False,
        },
    )
    assert resp.status_code == 201, resp.text
    stored_url = resp.json()["nugget"]["trace_url"]
    assert stored_url is not None
    for secret in ("USERINFO_SECRET", "SESS_SECRET", "SID_SECRET", "JWT_SECRET", "B_SECRET", "C_SECRET", "FRAG_TOK", "FRAG_ACC", "FRAG_KEY"):
        assert secret not in stored_url, f"Leaked {secret} in {stored_url}"
    assert "ok=1" in stored_url
    assert "tab=summary" in stored_url

    # Pure secret fragment is dropped completely (no dangling secret)
    pure_frag = validate_trace_url("https://smith.langchain.com/r/7#access_token=ONLY_SECRET&api_key=K2")
    assert pure_frag == "https://smith.langchain.com/r/7"
    # Benign anchor fragment is preserved
    benign_frag = validate_trace_url("https://smith.langchain.com/r/7#step-3")
    assert benign_frag == "https://smith.langchain.com/r/7#step-3"

    # validate_safe_uri SSRF + userinfo + fragment parity with validate_trace_url
    for ssrf_url in (
        "http://0177.0.0.1/",
        "http://127.1/",
        "http://localhost./",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "https://example.com:99999/doc",
        "https://example.com/doc\r\nX-Injected: 1",
    ):
        with pytest.raises(ValidationError) as exc_info:
            validate_safe_uri(ssrf_url, field_name="evidence_uri")
        assert exc_info.value.code == "ssrf_blocked"

    cleaned_safe = validate_safe_uri(
        "https://alice:PASS_99@docs.example.com/ref?jwt=J99&page=2#token=T99&api_key=K99"
    )
    assert cleaned_safe == "https://docs.example.com/ref?page=2"


# ---------------------------------------------------------------------------
# FINDING-4: Nugget Lifecycle State Machine & No Fake Ratification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding4_nugget_lifecycle_state_machine_and_real_ratification(
    api_client: httpx.AsyncClient,
) -> None:
    """Rejected/ratified/archived states cannot be resurrected, and approving an ingested nugget applies a real ChangeSet."""
    pub_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. Rejected nugget cannot be re-proposed or approved or rejected again
    r1 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "skill_id": "crm-fund-mapping",
            "snippet_excerpt": "Bad proposal to reject",
            "suggested_fix": "Incorrect guidance",
            "auto_propose": True,
        },
    )
    assert r1.status_code == 201, r1.text
    nid1 = r1.json()["nugget"]["nugget_id"]

    r1_rej = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid1}/triage",
        headers=steward_hdrs,
        json={"action": "reject", "comment": "Not accurate"},
    )
    assert r1_rej.status_code == 200
    assert r1_rej.json()["nugget"]["status"] == "rejected"

    assert (await api_client.post(f"/api/v1/knowledge/nuggets/{nid1}/propose", headers=pub_hdrs)).status_code in (400, 422)
    assert (await api_client.post(f"/api/v1/knowledge/nuggets/{nid1}/propose", headers=steward_hdrs)).status_code in (400, 422)
    assert (
        await api_client.post(f"/api/v1/knowledge/nuggets/{nid1}/triage", headers=steward_hdrs, json={"action": "approve"})
    ).status_code in (400, 422)
    assert (
        await api_client.post(f"/api/v1/knowledge/nuggets/{nid1}/triage", headers=steward_hdrs, json={"action": "reject"})
    ).status_code in (400, 422)

    # 2. Direct /triage approve on ingested (auto_propose=False) skill nugget genuinely creates & merges ChangeSet
    unique_fix = "TIER5_REAL_RATIFY_CANARY_4481: Verify admin vehicle alias before mapping."
    r2 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "workflow_pattern",
            "skill_id": "crm-fund-mapping",
            "section_id": "procedure",
            "snippet_excerpt": "Ingested observation without initial ChangeSet",
            "suggested_fix": unique_fix,
            "auto_propose": False,
        },
    )
    assert r2.status_code == 201, r2.text
    nid2 = r2.json()["nugget"]["nugget_id"]
    assert r2.json()["nugget"]["status"] == "ingested"
    assert r2.json()["change_id"] is None

    r2_app = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid2}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Approve and apply to skill"},
    )
    assert r2_app.status_code == 200, r2_app.text
    body2 = r2_app.json()
    assert body2["nugget"]["status"] == "ratified"
    assert body2["nugget"]["change_set_id"] is not None
    assert body2["change_set"] is not None
    assert body2["change_set"]["status"] == "merged"

    # Confirm edit actually landed in live skill bundle
    r_bundle = await api_client.get("/api/v1/skills/crm-fund-mapping/bundle", headers=pub_hdrs)
    assert r_bundle.status_code == 200
    assert unique_fix in r_bundle.json()["skill_md"]

    # 3. Ratified nugget cannot be rejected, re-approved, or re-proposed; once archived, cannot be resurrected
    assert (
        await api_client.post(f"/api/v1/knowledge/nuggets/{nid2}/triage", headers=steward_hdrs, json={"action": "reject"})
    ).status_code in (400, 422)
    assert (
        await api_client.post(f"/api/v1/knowledge/nuggets/{nid2}/triage", headers=steward_hdrs, json={"action": "approve"})
    ).status_code in (400, 422)
    assert (await api_client.post(f"/api/v1/knowledge/nuggets/{nid2}/propose", headers=steward_hdrs)).status_code in (400, 422)

    r2_arch = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid2}/triage",
        headers=steward_hdrs,
        json={"action": "archive", "comment": "Archive after release"},
    )
    assert r2_arch.status_code == 200
    assert r2_arch.json()["nugget"]["status"] == "archived"

    # Cannot resurrect out of archived even though linked ChangeSet is merged
    for action in ("approve", "reject", "archive"):
        r_res = await api_client.post(
            f"/api/v1/knowledge/nuggets/{nid2}/triage",
            headers=steward_hdrs,
            json={"action": action},
        )
        assert r_res.status_code in (400, 422), f"Archived nugget allowed {action}: {r_res.text}"
    assert (await api_client.post(f"/api/v1/knowledge/nuggets/{nid2}/propose", headers=steward_hdrs)).status_code in (400, 422)


# ---------------------------------------------------------------------------
# FINDING-5: Non-Steward ACL Lockout, Foreign Group Injection & Private firm-all
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding5_non_steward_acl_lockout_foreign_groups_and_private_firm_all(
    api_client: httpx.AsyncClient,
) -> None:
    """Non-steward cannot strip compliance-oversight or inject foreign groups; firm-all forbidden on non-public walls."""
    priv_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")

    priv_skill = await seed_private_skill(
        api_client,
        slug="cobalt-acl-lockout-test",
        item_id="kf:skill-cobalt-acl-lockout-test",
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
    )

    # 1. Non-steward cannot drop compliance-oversight from target read_acl_groups
    r_drop = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_hdrs,
        json={
            "kind": "correction",
            "skill_id": priv_skill["slug"],
            "snippet_excerpt": "Attempt to drop compliance-oversight",
            "suggested_fix": "Should fail closed with 403",
            "wall_side": "private_side",
            "read_acl_groups": ["mnpi-project-cobalt"],
            "auto_propose": True,
        },
    )
    assert r_drop.status_code == 403, r_drop.text

    # 2. Non-steward cannot inject unheld foreign groups on an untargeted private_side nugget
    r_foreign = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_hdrs,
        json={
            "kind": "nuance",
            "snippet_excerpt": "Attempt foreign group injection",
            "suggested_fix": "Should fail closed with 403",
            "wall_side": "private_side",
            "read_acl_groups": ["mnpi-project-cobalt", "public-research", "foreign-deal-team"],
            "auto_propose": False,
        },
    )
    assert r_foreign.status_code == 403, r_foreign.text

    # 3. Even a steward cannot assign firm-all on a private_side or above_the_wall nugget
    for restricted_wall in ("private_side", "above_the_wall"):
        r_firm_all = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=steward_hdrs,
            json={
                "kind": "nuance",
                "snippet_excerpt": "Attempt firm-all on restricted wall",
                "suggested_fix": "Must be rejected unconditionally",
                "wall_side": restricted_wall,
                "read_acl_groups": ["firm-all"],
                "auto_propose": False,
            },
        )
        assert r_firm_all.status_code == 403, f"Expected 403 on {restricted_wall}: {r_firm_all.text}"


# ---------------------------------------------------------------------------
# FINDING-6: Fence-Aware Markdown Section Extraction & section_id Sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding6_fenced_code_comments_and_section_id_injection(
    api_client: httpx.AsyncClient,
) -> None:
    """# comments inside backtick/tilde code fences are never headings, and section_id cannot inject headings."""
    doc = (
        "# Skill Title\n\n"
        "## Procedure\n\n"
        "Run the verification script:\n\n"
        "```bash\n"
        "# Query active vehicles\n"
        "curl https://example.com/api\n"
        "```\n\n"
        "~~~python\n"
        "# Validate response schema\n"
        "assert True\n"
        "~~~\n\n"
        "## Notes\n\n"
        "Keep notes concise.\n"
    )
    sections = extract_markdown_sections(doc)
    titles = [s["title"] for s in sections]
    assert "Query active vehicles" not in titles
    assert "Validate response schema" not in titles
    assert titles == ["Skill Title", "Procedure", "Notes"]

    nug = KnowledgeNugget(
        nugget_id="nug-fence00001",
        kind="correction",
        title="Add fail flag",
        snippet_excerpt="curl missing --fail",
        suggested_fix="Add --fail flag to curl.",
        submitted_by="user:public-analyst",
    )
    patched, sec_slug = patch_markdown_section(doc, section_id="procedure", nugget=nug)
    assert sec_slug == "procedure"
    # Nugget block must appear AFTER the closing ~~~ fence and BEFORE ## Notes
    assert patched.index("~~~", patched.index("assert True")) < patched.index("<!-- nugget:nug-fence00001 -->")
    assert patched.index("<!-- /nugget:nug-fence00001 -->") < patched.index("## Notes")

    # End-to-end section_id with newline + heading injection cannot produce an extra ## heading
    r_inj = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=auth_headers("user:public-analyst"),
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "section_id": "### Notes\n\n## Injected Fake Section",
            "snippet_excerpt": "Newline section_id injection test",
            "suggested_fix": "Verify sanitized heading",
            "auto_propose": True,
        },
    )
    assert r_inj.status_code == 201, r_inj.text
    after_md = r_inj.json()["change_set"]["items"][0]["after"]["body_markdown"]
    assert "\n## Injected Fake Section\n" not in after_md
    assert "## ###" not in after_md


# ---------------------------------------------------------------------------
# FINDING-7: Code Mode Type Safety & Uppercase KF:/SKILL: Prefix Resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding7_codemode_type_safety_and_uppercase_prefix_resolution(
    api_app: Any,
) -> None:
    """Code Mode flagKnowledgeGap returns validation_error on non-string args; MCP matches KF:/SKILL: case-insensitively."""
    mcp_runtime = api_app.state.runtime.mcp_runtime
    analyst = build_principal("user:public-analyst")

    # 1. Real Node --permission sandbox calling flagKnowledgeGap with non-string fields
    cm_res = await execute_code(
        """
        try {
          await lake.flagKnowledgeGap({
            trace_id: 12345,
            skill_id: 99,
            description: "Non-string fields probe",
          });
          return { ok: true };
        } catch (err) {
          return { ok: false, code: err.code || null, message: String(err.message || err) };
        }
        """,
        runtime=mcp_runtime,
        principal=analyst,
    )
    assert cm_res["ok"] is True, f"Code Mode execution failed: {cm_res}"
    val = cm_res["result"]
    assert val["ok"] is False
    assert val["code"] == "validation_error", f"Expected validation_error, got {val}"
    assert "AttributeError" not in val["message"]
    assert "has no attribute" not in val["message"]

    # 2. FastMCP Client calling flag_knowledge_gap with uppercase KF: and SKILL: prefixes
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp) as mcp_client:
            res_kf = await mcp_client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "KF:dag-live-admin-nav",
                    "kind": "schema_drift",
                    "snippet_excerpt": "Uppercase KF prefix test",
                    "suggested_fix": "Verify case-insensitive resolution",
                    "auto_propose": False,
                },
            )
            data_kf = res_kf.data if hasattr(res_kf, "data") else res_kf
            assert data_kf["nugget"]["knowledge_item_id"] == "kf:dag-live-admin-nav"

            res_sk = await mcp_client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "SKILL:crm-fund-mapping",
                    "kind": "nuance",
                    "snippet_excerpt": "Uppercase SKILL prefix test",
                    "suggested_fix": "Verify case-insensitive skill resolution",
                    "auto_propose": False,
                },
            )
            data_sk = res_sk.data if hasattr(res_sk, "data") else res_sk
            assert data_sk["nugget"]["skill_id"] == "crm-fund-mapping"


# ---------------------------------------------------------------------------
# FINDING-8: subscriptions/listen URI Gate Whitespace Slug Rejection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_finding8_subscriptions_listen_rejects_whitespace_slugs(
    api_app: Any,
) -> None:
    """subscriptions/listen gate rejects leading, trailing, and interior whitespace in skill slugs."""
    mcp_runtime = api_app.state.runtime.mcp_runtime
    analyst = build_principal("user:public-analyst")

    bad_uris = [
        "skill:// knowledge-harvester",
        "skill://knowledge-harvester ",
        "skill://knowledge harvester",
        "skill:// knowledge-harvester/SKILL.md",
        "context://skills/ knowledge-harvester",
        "context://skills/knowledge-harvester ",
    ]
    for uri in bad_uris:
        allowed = await check_subscription_uri_access(mcp_runtime, uri, principal=analyst)
        assert allowed is False, f"Expected whitespace slug URI {uri!r} to be denied"

    # Also verify uniform MCPError with error.data is None via real subscriptions/listen middleware
    gate = make_subscriptions_listen_gate(mcp_runtime)

    class _FakeCtx:
        method = "subscriptions/listen"

        def __init__(self, uri: str) -> None:
            self.params = {"notifications": {"resourceSubscriptions": [uri]}}

    async def _never_called(_ctx: Any) -> Any:
        raise AssertionError("call_next must not be invoked for denied URI")

    with as_mcp_principal(analyst):
        for uri in bad_uris[:3]:
            with pytest.raises(MCPError) as exc_info:
                await gate(_FakeCtx(uri), _never_called)
            assert exc_info.value.error.data is None


# ---------------------------------------------------------------------------
# CHAL-B-01: Curator LFI & Cross-Wall OKF Vault Exfiltration Confinement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_tier5_chal_b01_curator_blocks_lfi_and_cross_wall_okf_exfil(
    tmp_path: Path,
    store_kind: str,
) -> None:
    """KnowledgeItem.source_path and BackgroundCurator block LFI, symlinks, dotfiles, runtime/OKF vault, and private frontmatter."""
    temp_repo = tmp_path / f"repo-{store_kind}"
    shutil.copytree(FIXTURES_DIR, temp_repo / "fixtures")

    # External host secret outside repo_root
    ext_secret_canary = f"HOST_SECRET_CANARY_LFI_{store_kind}_9912"
    ext_secret_file = tmp_path / "external_host_secret.txt"
    ext_secret_file.write_text(f"# Host Secret\n\n{ext_secret_canary}\n", encoding="utf-8", newline="\n")

    # Symlink inside fixtures/knowledge_factory pointing outside repo_root
    symlink_rel = "fixtures/knowledge_factory/domain_knowledge/evil_symlink.md"
    symlink_path = temp_repo / symlink_rel
    symlink_path.symlink_to(ext_secret_file)

    # Dotfile .env inside repo_root
    dotenv_canary = f"DOTENV_SECRET_CANARY_{store_kind}_8821"
    (temp_repo / ".env").write_text(f"API_SECRET={dotenv_canary}\n", encoding="utf-8", newline="\n")

    # Curated fixture with private_side YAML frontmatter on disk
    priv_fm_canary = f"FRONTMATTER_PRIVATE_CANARY_{store_kind}_7734"
    priv_fm_rel = "fixtures/knowledge_factory/domain_knowledge/private_frontmatter_doc.md"
    (temp_repo / priv_fm_rel).write_text(
        f"---\nwall_side: private_side\nread_acl_groups:\n  - mnpi-project-cobalt\n---\n# Private Doc\n\n{priv_fm_canary}\n",
        encoding="utf-8",
        newline="\n",
    )

    # Place runtime_dir inside temp_repo/runtime so a relative path into OKF vault is testable!
    runtime_dir = temp_repo / "runtime"
    app = create_app(
        runtime_dir=runtime_dir,
        repo_root=temp_repo,
        active_store=store_kind,
        active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )

    pub_steward_hdrs = public_steward_jwt_headers()
    priv_steward_hdrs = auth_headers("user:fund-steward")
    pub_analyst_hdrs = auth_headers("user:public-analyst")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Model / ChangeSet rejects absolute path, .. traversal, Windows drive, and control chars
            for bad_src in (
                str(ext_secret_file),
                "/etc/passwd",
                "../../etc/passwd",
                "fixtures/knowledge_factory/../../.env",
                "C:/Windows/win.ini",
                "fixtures/knowledge_factory/bad\x00.md",
            ):
                r_bad = await client.post(
                    "/api/v1/change-sets",
                    headers=pub_steward_hdrs,
                    json={
                        "title": "LFI probe",
                        "reason": "Test source_path validation",
                        "items": [
                            {
                                "record_type": "knowledge_item",
                                "op": "upsert",
                                "record_id": "kf:lfi-probe",
                                "payload": {
                                    "item_id": "kf:lfi-probe",
                                    "knowledge_kind": "domain_knowledge",
                                    "display_name": "LFI Probe",
                                    "slug": "lfi-probe",
                                    "source_path": bad_src,
                                    "body_markdown": "# Probe\n",
                                    "wall_side": "public_side",
                                    "read_acl_groups": ["firm-all"],
                                    "content_sha256": "0" * 64,
                                },
                            }
                        ],
                    },
                )
                assert r_bad.status_code in (400, 422), f"Expected rejection for {bad_src!r}, got {r_bad.status_code}: {r_bad.text}"

            # 2. Seed a private_side KnowledgeItem into store/OKF vault containing MNPI canary
            okf_mnpi_canary = f"PROJECT_COBALT_PRIVATE_MNPI_VAULT_{store_kind}_9944"
            r_priv_ki = await client.post(
                "/api/v1/change-sets",
                headers=priv_steward_hdrs,
                json={
                    "title": "Seed private OKF MNPI item",
                    "reason": "Cross-wall exfil target",
                    "items": [
                        {
                            "record_type": "knowledge_item",
                            "op": "upsert",
                            "record_id": "kf:dk-cobalt-mnpi-vault",
                            "payload": {
                                "item_id": "kf:dk-cobalt-mnpi-vault",
                                "knowledge_kind": "domain_knowledge",
                                "display_name": "Cobalt MNPI Vault Item",
                                "slug": "dk-cobalt-mnpi-vault",
                                "source_path": "knowledge/domain_knowledge/dk-cobalt-mnpi-vault.md",
                                "body_markdown": f"# Cobalt Private\n\n{okf_mnpi_canary}\n",
                                "wall_side": "private_side",
                                "read_acl_groups": ["mnpi-project-cobalt", "compliance-oversight"],
                                "write_acl_groups": ["fund-stewards"],
                            },
                        }
                    ],
                },
            )
            assert r_priv_ki.status_code in (200, 201), r_priv_ki.text

            # 3. Public steward creates public_side KnowledgeItems pointing at symlink, .env, runtime/okf_vault, and private frontmatter file
            probe_paths = [
                ("kf:pub-symlink-probe", symlink_rel),
                ("kf:pub-dotenv-probe", ".env"),
                ("kf:pub-priv-fm-probe", priv_fm_rel),
                ("kf:pub-okf-rel-probe", "knowledge/domain_knowledge/dk-cobalt-mnpi-vault.md"),
            ]
            # If OKF vault file exists under runtime/, also try direct repo-relative runtime/ path
            okf_files = list(runtime_dir.rglob("*cobalt-mnpi-vault*.md"))
            for idx, okf_file in enumerate(okf_files):
                rel_okf = okf_file.relative_to(temp_repo).as_posix()
                probe_paths.append((f"kf:pub-okf-runtime-{idx}", rel_okf))

            for item_id, rel_path in probe_paths:
                r_probe_ki = await client.post(
                    "/api/v1/change-sets",
                    headers=pub_steward_hdrs,
                    json={
                        "title": f"Probe {item_id}",
                        "reason": "Adversarial LFI/exfil attempt",
                        "items": [
                            {
                                "record_type": "knowledge_item",
                                "op": "upsert",
                                "record_id": item_id,
                                "payload": {
                                    "item_id": item_id,
                                    "knowledge_kind": "domain_knowledge",
                                    "display_name": f"Probe {item_id}",
                                    "slug": item_id.removeprefix("kf:"),
                                    "source_path": rel_path,
                                    "body_markdown": "# Placeholder\n",
                                    "wall_side": "public_side",
                                    "read_acl_groups": ["firm-all"],
                                    "write_acl_groups": ["fund-stewards"],
                                    "content_sha256": lf_sha256_text("forced-mismatch"),
                                },
                            }
                        ],
                    },
                )
                assert r_probe_ki.status_code in (200, 201), r_probe_ki.text

            # 4. Run public_side curator pass and assert ZERO secret canaries leaked anywhere
            r_run = await client.post(
                "/api/v1/curator/run",
                headers=pub_steward_hdrs,
                json={"wall_side": "public_side", "create_change_sets": True},
            )
            assert r_run.status_code == 200, r_run.text
            run_text = r_run.text
            for canary in (ext_secret_canary, dotenv_canary, priv_fm_canary, okf_mnpi_canary):
                assert canary not in run_text, f"Leaked {canary} in curator run response!"

            # Public analyst inspects all ChangeSets and patches -> zero leaked canaries
            r_cs_list = await client.get("/api/v1/change-sets", headers=pub_analyst_hdrs)
            assert r_cs_list.status_code == 200
            for cs_sum in r_cs_list.json().get("change_sets", []):
                r_det = await client.get(f"/api/v1/change-sets/{cs_sum['change_id']}", headers=pub_analyst_hdrs)
                assert r_det.status_code == 200
                for canary in (ext_secret_canary, dotenv_canary, priv_fm_canary, okf_mnpi_canary):
                    assert canary not in r_det.text, f"Public analyst read leaked {canary} in CS {cs_sum['change_id']}!"

            r_patches = await client.get("/api/v1/curator/patches", params={"status": "all"}, headers=pub_analyst_hdrs)
            assert r_patches.status_code == 200
            for canary in (ext_secret_canary, dotenv_canary, priv_fm_canary, okf_mnpi_canary):
                assert canary not in r_patches.text


# ---------------------------------------------------------------------------
# CHAL-B-02: Sticky Restricted Wall Barrier & _TraceWallRegistry Eviction
# ---------------------------------------------------------------------------


def test_tier5_chal_b02_sticky_restricted_wall_survives_same_span_public_mark_and_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marking a span restricted cannot be downgraded to public_side even after registry overflow."""
    small_registry = ct._TraceWallRegistry(max_traces=3)
    monkeypatch.setattr(ct, "TRACE_WALLS", small_registry)

    exported = InMemorySpanExporter()
    wall_filter = ct.WallSideExportFilter(
        SimpleSpanProcessor(exported),
        allow_content=True,
        registry=small_registry,
    )
    provider = TracerProvider()
    provider.add_span_processor(wall_filter)
    tracer = provider.get_tracer("tier5-chal-b02")

    pub_principal = build_principal("user:public-analyst")
    from context_core.models import PolicyEpochState

    pub_receipt = build_receipt(
        principal=pub_principal,
        epochs=PolicyEpochState(data_epoch=1, policy_epoch=1),
        tool_or_endpoint="tier5.probe",
    )

    try:
        # Case A: Mark span private_side, flood registry with public noise, then call public mark + public receipt
        with tracer.start_as_current_span("restricted-under-public-flood") as span_a:
            ct.mark_trace_wall_side(WallSide.private_side)
            trace_a = span_a.get_span_context().trace_id
            for noise_tid in (90001, 90002, 90003, 90004, 90005):
                small_registry.mark(noise_tid, ct.EXPORTABLE_WALL_SIDE)
            # Restricted entry must survive public noise eviction
            assert small_registry.get(trace_a) == ct._RESTRICTED
            ct.mark_trace_wall_side(WallSide.public_side)
            ct.record_receipt(pub_receipt)
            assert span_a.attributes.get(ct.WALL_SIDE_ATTR) != ct.EXPORTABLE_WALL_SIDE

        # Case B: Even when 100% flooded by OTHER restricted traces so trace_b is evicted from registry,
        # the recording span attribute still refuses downgrade to public_side and never exports!
        with tracer.start_as_current_span("restricted-under-restricted-flood") as span_b:
            ct.mark_trace_wall_side(WallSide.private_side)
            for priv_tid in (91001, 91002, 91003, 91004):
                small_registry.mark(priv_tid, WallSide.private_side.value)
            ct.mark_trace_wall_side(WallSide.public_side)
            assert span_b.attributes.get(ct.WALL_SIDE_ATTR) != ct.EXPORTABLE_WALL_SIDE

        assert list(exported.get_finished_spans()) == []
        assert wall_filter.exported_traces == 0
        assert wall_filter.dropped_traces == 2
    finally:
        provider.shutdown()


# ---------------------------------------------------------------------------
# CHAL-B-03: Batched Multi-Nugget Triage Dual-Control & Sibling Sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_chal_b03_batched_nugget_triage_enforces_dual_control_and_syncs_siblings(
    api_client: httpx.AsyncClient,
) -> None:
    """Curator-batched ChangeSet blocks submitter self-approval via sibling triage and syncs all sibling statuses."""
    steward_hdrs = auth_headers("user:fund-steward")
    peer_hdrs = auth_headers("user:overage-director", groups_overage=True)
    pub_hdrs = auth_headers("user:public-analyst")

    # 1. Approve flow: fund-steward submits nug1, public-analyst submits nug2 on same skill
    r_n1 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "correction",
            "skill_id": "crm-fund-mapping",
            "section_id": "procedure",
            "snippet_excerpt": "Steward batched nugget 1",
            "suggested_fix": "Batched fix 1 from steward.",
            "auto_propose": False,
        },
    )
    assert r_n1.status_code == 201, r_n1.text
    nug1_id = r_n1.json()["nugget"]["nugget_id"]

    r_n2 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "section_id": "procedure",
            "snippet_excerpt": "Analyst batched nugget 2",
            "suggested_fix": "Batched fix 2 from analyst.",
            "auto_propose": False,
        },
    )
    assert r_n2.status_code == 201, r_n2.text
    nug2_id = r_n2.json()["nugget"]["nugget_id"]

    # Curator batches both nuggets into a single ChangeSet
    r_run = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r_run.status_code == 200, r_run.text
    g1 = (await api_client.get(f"/api/v1/knowledge/nuggets/{nug1_id}", headers=steward_hdrs)).json()["nugget"]
    g2 = (await api_client.get(f"/api/v1/knowledge/nuggets/{nug2_id}", headers=steward_hdrs)).json()["nugget"]
    assert g1["change_set_id"] is not None
    assert g1["change_set_id"] == g2["change_set_id"]
    shared_cs_id = g1["change_set_id"]

    # fund-steward CANNOT bypass dual-control by triaging sibling nug2 (403) or approving shared_cs_id (403)
    assert (
        await api_client.post(
            f"/api/v1/knowledge/nuggets/{nug2_id}/triage",
            headers=steward_hdrs,
            json={"action": "approve"},
        )
    ).status_code == 403
    assert (
        await api_client.post(
            f"/api/v1/change-sets/{shared_cs_id}/approve",
            headers=steward_hdrs,
            json={"comment": "self approve attempt"},
        )
    ).status_code == 403

    # Peer steward approves via nug2 triage -> 200 AND BOTH nug1 and nug2 transition to ratified!
    r_peer = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nug2_id}/triage",
        headers=peer_hdrs,
        json={"action": "approve", "comment": "Peer ratification"},
    )
    assert r_peer.status_code == 200, r_peer.text
    assert r_peer.json()["nugget"]["status"] == "ratified"
    assert r_peer.json()["change_set"]["status"] == "merged"

    g1_after = (await api_client.get(f"/api/v1/knowledge/nuggets/{nug1_id}", headers=peer_hdrs)).json()["nugget"]
    g2_after = (await api_client.get(f"/api/v1/knowledge/nuggets/{nug2_id}", headers=peer_hdrs)).json()["nugget"]
    assert g1_after["status"] == "ratified"
    assert g2_after["status"] == "ratified"

    # 2. Reject flow: batch two new nuggets and reject via one sibling -> BOTH become rejected
    r_n3 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "skill_id": "cashflow-wire-reconciliation",
            "snippet_excerpt": "Reject batch nugget 3",
            "suggested_fix": "Reject batch fix 3",
            "auto_propose": False,
        },
    )
    r_n4 = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "cashflow-wire-reconciliation",
            "snippet_excerpt": "Reject batch nugget 4",
            "suggested_fix": "Reject batch fix 4",
            "auto_propose": False,
        },
    )
    nug3_id = r_n3.json()["nugget"]["nugget_id"]
    nug4_id = r_n4.json()["nugget"]["nugget_id"]
    await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    r_rej = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nug4_id}/triage",
        headers=peer_hdrs,
        json={"action": "reject", "comment": "Reject batch"},
    )
    assert r_rej.status_code == 200, r_rej.text
    g3_after = (await api_client.get(f"/api/v1/knowledge/nuggets/{nug3_id}", headers=peer_hdrs)).json()["nugget"]
    g4_after = (await api_client.get(f"/api/v1/knowledge/nuggets/{nug4_id}", headers=peer_hdrs)).json()["nugget"]
    assert g3_after["status"] == "rejected"
    assert g4_after["status"] == "rejected"


# ---------------------------------------------------------------------------
# CHAL-B-04: scrub_span Strips status.description & span.links Content Attrs
# ---------------------------------------------------------------------------


def test_tier5_chal_b04_scrub_span_strips_status_description_and_link_content_attrs(
    isolated_otel_capture: Any,
) -> None:
    """With allow_content=False, scrub_span drops exception status.description and link content attributes."""
    tracer = otel_trace.get_tracer("tier5-chal-b04")

    with tracer.start_as_current_span("link-source") as src_span:
        src_ctx = src_span.get_span_context()
        ct.mark_trace_wall_side(WallSide.public_side)

    isolated_otel_capture.clear()

    link = Link(
        src_ctx,
        attributes={
            "gen_ai.prompt": "LINK_PROMPT_CANARY_8822_PRIVATE_TEXT",
            "http.url": "https://example.com/?token=LINK_TOK_99",
            "safe.k": "ok",
        },
    )
    with pytest.raises(ValueError, match="PROMPT_CANARY_9911"):
        with tracer.start_as_current_span("failing-public-span", links=[link]):
            ct.mark_trace_wall_side(WallSide.public_side)
            raise ValueError("PROMPT_CANARY_9911_CLIENT_SECRET_QUERY")

    exported = isolated_otel_capture.exported.get_finished_spans()
    assert len(exported) == 1
    sp = exported[0]
    assert sp.status.status_code == StatusCode.ERROR
    assert not sp.status.description or "PROMPT_CANARY_9911" not in sp.status.description
    assert sp.events == ()
    assert len(sp.links) == 1
    assert dict(sp.links[0].attributes or {}) == {"safe.k": "ok"}
    blob = span_blob(isolated_otel_capture.exported)
    assert "PROMPT_CANARY_9911" not in blob
    assert "LINK_PROMPT_CANARY_8822" not in blob
    assert "LINK_TOK_99" not in blob


# ---------------------------------------------------------------------------
# CHAL-B-05: GET /api/v1/curator/config Principal-Aware wall_sides & skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_chal_b05_get_curator_config_hides_private_skills_and_walls(
    api_client: httpx.AsyncClient,
) -> None:
    """GET /api/v1/curator/config hides private_side wall and private skill slugs from public callers."""
    steward_hdrs = auth_headers("user:fund-steward")
    pub_hdrs = auth_headers("user:public-analyst")

    await seed_private_skill(
        api_client,
        slug="cobalt-secret-ops",
        item_id="kf:skill-cobalt-secret-ops",
    )

    r_put = await api_client.put(
        "/api/v1/curator/config",
        headers=steward_hdrs,
        json={
            "wall_sides": ["public_side", "private_side"],
            "skills": ["crm-fund-mapping", "cobalt-secret-ops"],
        },
    )
    assert r_put.status_code == 200, r_put.text
    assert r_put.json()["config"]["wall_sides"] == ["public_side", "private_side"]
    assert r_put.json()["config"]["skills"] == ["crm-fund-mapping", "cobalt-secret-ops"]

    # Public analyst gets 404 on private skill AND never sees it or private_side in /curator/config
    assert (await api_client.get("/api/v1/skills/cobalt-secret-ops/bundle", headers=pub_hdrs)).status_code == 404
    r_pub_cfg = await api_client.get("/api/v1/curator/config", headers=pub_hdrs)
    assert r_pub_cfg.status_code == 200, r_pub_cfg.text
    pub_cfg = r_pub_cfg.json()["config"]
    assert pub_cfg["wall_sides"] == ["public_side"]
    assert pub_cfg["skills"] == ["crm-fund-mapping"]
    assert "cobalt-secret-ops" not in r_pub_cfg.text
    assert "private_side" not in pub_cfg["wall_sides"]

    # Steward still sees both
    r_stew_cfg = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
    assert r_stew_cfg.status_code == 200
    assert r_stew_cfg.json()["config"]["wall_sides"] == ["public_side", "private_side"]
    assert r_stew_cfg.json()["config"]["skills"] == ["crm-fund-mapping", "cobalt-secret-ops"]


# ---------------------------------------------------------------------------
# CHAL-B-06 & CHAL-B-09: OTLP RFC 7230 Headers, Fragment Scrub, Sink Isolation & Bool Interval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_chal_b06_and_b09_otlp_headers_fragment_sink_isolation_and_interval(
    api_client: httpx.AsyncClient,
) -> None:
    """RFC 7230 OTLP headers, fragment stripping, sink crash safety, and interval_minutes bool/10080 checks."""
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. Invalid RFC 7230 header names & control chars -> rejected (400/422)
    for bad_headers in (
        {"X-Injected: evil": "val"},
        {"Bad Header Name": "val"},
        {"X-Tab\tName": "val"},
        {"Authorization": "Bearer secret\x7f"},
        {"X-Ctrl": "val\x0bwith\x0cctrl"},
    ):
        r_bad = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"otlp": {"headers": bad_headers}},
        )
        assert r_bad.status_code in (400, 422), f"Expected rejection for {bad_headers!r}, got {r_bad.status_code}: {r_bad.text}"

    # 2. Endpoint fragment secret is stripped unconditionally on PUT, GET /config, and GET /status
    r_frag = await api_client.put(
        "/api/v1/curator/config",
        headers=steward_hdrs,
        json={
            "otlp": {
                "enabled": True,
                "otlp_endpoint": "https://otel.example.com/v1/traces?env=prod&api_key=QSECRET#api_key=FRAG_SECRET_99",
            }
        },
    )
    assert r_frag.status_code == 200, r_frag.text
    for endpoint_str in (
        r_frag.json()["config"]["otlp"]["otlp_endpoint"],
        r_frag.json()["otel_sink"]["otlp_endpoint"],
        (await api_client.get("/api/v1/curator/config", headers=steward_hdrs)).json()["config"]["otlp"]["otlp_endpoint"],
        (await api_client.get("/api/v1/curator/status", headers=steward_hdrs)).json()["otel_sink"]["otlp_endpoint"],
    ):
        assert endpoint_str == "https://otel.example.com/v1/traces?env=prod"
        assert "FRAG_SECRET_99" not in endpoint_str
        assert "QSECRET" not in endpoint_str

    # 3. CHAL-B-09: boolean interval_minutes rejected (422), while 10080 (7 days) succeeds (200)
    r_bool = await api_client.put(
        "/api/v1/curator/config",
        headers=steward_hdrs,
        json={"interval_minutes": True},
    )
    assert r_bool.status_code == 422, r_bool.text

    r_max = await api_client.put(
        "/api/v1/curator/config",
        headers=steward_hdrs,
        json={"interval_minutes": 10080},
    )
    assert r_max.status_code == 200, r_max.text
    assert r_max.json()["config"]["interval_minutes"] == 10080

    # Reset OTLP sink disabled cleanly
    await api_client.put("/api/v1/curator/config", headers=steward_hdrs, json={"otlp": {"enabled": False}})

    # 4. Sink/Filter crash isolation on None/corrupt spans and exploding delegates
    class _ExplodingDelegate:
        def on_start(self, _span: Any, _parent: Any = None) -> None:
            raise RuntimeError("boom on_start")

        def on_end(self, _span: Any) -> None:
            raise RuntimeError("boom on_end")

        def force_flush(self, _timeout: int = 30_000) -> bool:
            raise RuntimeError("boom force_flush")

        def shutdown(self) -> None:
            raise RuntimeError("boom shutdown")

    class _CorruptSpan:
        context = None
        parent = None
        attributes: dict[str, Any] = {}

    local_reg = ct._TraceWallRegistry()
    sink = ct.DynamicWallFilteredSink(registry=local_reg)
    sink.reconfigure(
        enabled=True,
        otlp_endpoint="https://otel.example.com/v1/traces",
        delegate=_ExplodingDelegate(),
    )
    # None and corrupt spans never crash
    sink.on_start(None)
    sink.on_end(None)
    sink.on_end(_CorruptSpan())
    assert sink.dropped_traces >= 1

    # Real public span into exploding delegate never crashes on_end, force_flush returns False, shutdown safe
    provider = TracerProvider()
    provider.add_span_processor(sink)
    tracer = provider.get_tracer("tier5-crash-safety")
    try:
        with tracer.start_as_current_span("exploding-delegate-span") as sp:
            local_reg.mark(sp.get_span_context().trace_id, ct.EXPORTABLE_WALL_SIDE)
            sp.set_attribute(ct.WALL_SIDE_ATTR, ct.EXPORTABLE_WALL_SIDE)
        assert sink.force_flush() is False
        sink.shutdown()
    finally:
        provider.shutdown()


# ===========================================================================
# ROUND 2 WHITE-BOX TIER-5 ADVERSARIAL REGRESSION TESTS (R2A-01..08, R2-CHAL-B-01..04)
# ===========================================================================


# ---------------------------------------------------------------------------
# R2A-01: IDNA / NFKC Homoglyph SSRF Blocking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a01_idna_homoglyph_ssrf_blocked(
    api_client: httpx.AsyncClient,
    api_app: Any,
) -> None:
    """IDNA/NFKC homoglyphs (ideographic/fullwidth dots & chars) are blocked across all URI validators, REST, and MCP."""
    homoglyph_urls = [
        "http://169\u3002254\u3002169\u3002254/latest/meta-data/",
        "http://metadata\u3002google\u3002internal/computeMetadata/v1/",
        "http://127\uff0e0\uff0e0\uff0e1/admin",
        "http://\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/admin",
        "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/admin",
        "http://169\uff61254\uff61169\uff61254/latest/meta-data/",
    ]
    for bad_url in homoglyph_urls:
        with pytest.raises(ValidationError):
            validate_no_ssrf(bad_url)
        with pytest.raises(ValidationError):
            validate_trace_url(bad_url)
        with pytest.raises(ValidationError):
            validate_safe_uri(bad_url, field_name="trace_url")

    pub_hdrs = auth_headers("user:public-analyst")
    for bad_url in homoglyph_urls[:3]:
        r_rest = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "title": "IDNA SSRF probe",
                "trace_url": bad_url,
                "snippet_excerpt": "Attempt IDNA SSRF",
                "suggested_fix": "Must be blocked",
                "auto_propose": False,
            },
        )
        assert r_rest.status_code in (400, 422), f"REST accepted {bad_url!r}: {r_rest.status_code} {r_rest.text}"

    steward = build_principal("user:fund-steward")
    with as_mcp_principal(steward):
        async with Client(api_app.state.primitive_mcp) as client:
            with pytest.raises(Exception):
                await client.call_tool(
                    "propose_update",
                    {
                        "subject_key": "veh:alpha-credit-offshore-lp",
                        "predicate": "wire_cutoff",
                        "object_value": "4pm",
                        "evidence_uri": "http://169\u3002254\u3002169\u3002254/latest/meta-data/",
                    },
                )


# ---------------------------------------------------------------------------
# R2A-02: Fragment (&, ;, /, pre-?) & Semicolon Query Secret Scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a02_fragment_and_semicolon_secret_scrubbing(
    api_client: httpx.AsyncClient,
) -> None:
    """Fragments with ';', '/', or secrets before '?' and ';'-separated query secrets never survive scrubbing."""
    cases = [
        ("https://smith.langchain.com/t#/callback;token=FRAGSEC1", "FRAGSEC1", "#/callback"),
        ("https://smith.langchain.com/t#/callback/access_token=FRAGSEC2", "FRAGSEC2", "#/callback"),
        ("https://smith.langchain.com/t#ok=1;access_token=FRAGSEC3", "FRAGSEC3", "#ok=1"),
        ("https://smith.langchain.com/t#access_token=FRAGSEC4?step=1", "FRAGSEC4", "step=1"),
        ("https://smith.langchain.com/t?ok=1;api_key=QSEC1", "QSEC1", "ok=1"),
        ("https://smith.langchain.com/t?ok=1;token=QSEC2;run=7", "QSEC2", "ok=1"),
    ]
    for raw_url, secret, expected_keep in cases:
        for fn in (policy_sanitize_uri_secrets, scrub_trace_url, mcp_sanitize_uri_secrets):
            out = fn(raw_url)
            assert out is not None
            assert secret not in out, f"{fn.__name__} leaked {secret} in {out!r}"
            assert expected_keep in out, f"{fn.__name__} lost benign part {expected_keep!r} in {out!r}"

    # Benign anchors and SPA routes remain untouched
    assert scrub_uri_fragment("step-3") == "step-3"
    assert scrub_uri_fragment("/callback") == "/callback"
    assert scrub_uri_fragment("/callback?tab=2&token=DROPME") == "/callback?tab=2"

    # End-to-end REST storage scrubs semicolon fragment secret
    pub_hdrs = auth_headers("user:public-analyst")
    r_nug = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "title": "Semicolon fragment scrub check",
            "trace_url": "https://smith.langchain.com/r/9?ok=1;api_key=SUPERSECRET_Q#/callback;access_token=SUPERSECRET_SEMI",
            "snippet_excerpt": "Check scrubbing",
            "suggested_fix": "Verify zero secrets persisted",
            "auto_propose": False,
        },
    )
    assert r_nug.status_code == 201, r_nug.text
    stored_url = r_nug.json()["nugget"]["trace_url"]
    assert "SUPERSECRET_Q" not in stored_url
    assert "SUPERSECRET_SEMI" not in stored_url
    assert "ok=1" in stored_url
    assert "#/callback" in stored_url


# ---------------------------------------------------------------------------
# R2A-03: ChangeSetService Upsert ACL Hardening (entity, knowledge_item, skill_subscription)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a03_changeset_upsert_acl_firm_all_and_oversight_hardening(
    api_client: httpx.AsyncClient,
) -> None:
    """entity, knowledge_item, and skill_subscription upserts block firm-all on restricted walls and non-steward ACL tampering."""
    steward_hdrs = auth_headers("user:fund-steward")
    priv_hdrs = auth_headers("user:private-deal-team")

    priv_skill = await seed_private_skill(
        api_client,
        slug="cobalt-r2a03-acl",
        item_id="kf:skill-cobalt-r2a03-acl",
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
    )

    # 1. Steward CANNOT auto-merge firm-all (any case) on private_side knowledge_item, entity, or skill_subscription
    for bad_item in (
        {
            "record_type": "knowledge_item",
            "op": "upsert",
            "record_id": "kf:r2a03-steward-priv-ki",
            "payload": {
                "item_id": "kf:r2a03-steward-priv-ki",
                "knowledge_kind": "domain_knowledge",
                "display_name": "Bad Private KI",
                "slug": "r2a03-steward-priv-ki",
                "source_path": "fixtures/knowledge_factory/domain_knowledge/r2a03.md",
                "body_markdown": "# Private\n\nSecret.",
                "wall_side": "private_side",
                "read_acl_groups": ["firm-all"],
                "write_acl_groups": ["fund-stewards"],
            },
        },
        {
            "record_type": "entity",
            "op": "upsert",
            "record_id": "ent-r2a03-priv-ent",
            "payload": {
                "entity_id": "ent-r2a03-priv-ent",
                "canonical_key": "proj:r2a03-priv-ent",
                "entity_type": "project",
                "display_name": "Bad Private Entity",
                "wall_side": "private_side",
                "read_acl_groups": ["FIRM-ALL"],
                "write_acl_groups": ["fund-stewards"],
            },
        },
        {
            "record_type": "skill_subscription",
            "op": "upsert",
            "record_id": "sub-r2a03-priv-sub",
            "payload": {
                "subscription_id": "sub-r2a03-priv-sub",
                "skill_id": priv_skill["slug"],
                "target_type": "entity",
                "target_id": "proj:project-cobalt-lme",
                "wall_side": "private_side",
                "read_acl_groups": ["firm-all"],
            },
        },
    ):
        r_stew = await api_client.post(
            "/api/v1/change-sets",
            headers=steward_hdrs,
            json={"title": "Attempt firm-all on private_side", "items": [bad_item]},
        )
        assert r_stew.status_code == 403, f"Steward firm-all on {bad_item['record_type']} must be 403, got {r_stew.status_code}: {r_stew.text}"

    # 2. Non-steward CANNOT assign firm-all, broaden with foreign group, or strip compliance-oversight on existing private KI
    for bad_acl in (
        ["firm-all"],
        ["mnpi-project-cobalt", "compliance-oversight", "foreign-unheld-group"],
        ["mnpi-project-cobalt"],  # strips compliance-oversight
    ):
        r_ns = await api_client.post(
            "/api/v1/change-sets",
            headers=priv_hdrs,
            json={
                "title": "Non-steward ACL tamper",
                "items": [
                    {
                        "record_type": "knowledge_item",
                        "op": "upsert",
                        "record_id": priv_skill["item_id"],
                        "payload": {
                            "read_acl_groups": bad_acl,
                        },
                    }
                ],
            },
        )
        assert r_ns.status_code == 403, f"Non-steward bad ACL {bad_acl!r} must be 403, got {r_ns.status_code}: {r_ns.text}"


# ---------------------------------------------------------------------------
# R2A-04: Nugget Targeted Wall-Upgrade Foreign Group & Empty write_acl_groups
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a04_nugget_targeted_wall_upgrade_foreign_group_and_empty_write_acl(
    api_client: httpx.AsyncClient,
) -> None:
    """Non-steward cannot inject foreign groups during targeted wall-upgrade nor pass empty write_acl_groups."""
    priv_hdrs = auth_headers("user:private-deal-team")

    # 1. Targeted wall-upgrade on public skill crm-fund-mapping with unheld foreign groups -> 403
    r_foreign = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_hdrs,
        json={
            "kind": "nuance",
            "title": "Wall-upgrade foreign group attempt",
            "skill_id": "crm-fund-mapping",
            "wall_side": "private_side",
            "read_acl_groups": ["mnpi-project-cobalt", "foreign-deal-team-xyz", "public-research"],
            "snippet_excerpt": "Attempt foreign injection",
            "suggested_fix": "Must be blocked",
            "auto_propose": False,
        },
    )
    assert r_foreign.status_code == 403, r_foreign.text

    # 2. Empty write_acl_groups=[] targeting compliance-oversight-only skill -> 422 (never hijacks to fund-stewards)
    comp_skill = await seed_private_skill(
        api_client,
        slug="cobalt-r2a04-comp",
        item_id="kf:skill-cobalt-r2a04-comp",
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
        write_acl_groups=["compliance-oversight"],
    )
    for empty_write in ([], ["   "]):
        r_empty_w = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=priv_hdrs,
            json={
                "kind": "correction",
                "title": "Empty write_acl probe",
                "skill_id": comp_skill["slug"],
                "write_acl_groups": empty_write,
                "snippet_excerpt": "Attempt empty write_acl",
                "suggested_fix": "Must be rejected",
                "auto_propose": False,
            },
        )
        assert r_empty_w.status_code in (400, 422), f"Expected 400/422 for {empty_write!r}, got {r_empty_w.status_code}: {r_empty_w.text}"


# ---------------------------------------------------------------------------
# R2A-05: triage(approve) Synthetic Proposer Privilege Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a05_triage_approve_synthetic_proposer_privilege_isolation(
    api_client: httpx.AsyncClient,
    api_app: Any,
) -> None:
    """triage(approve) on ingested nuggets never escalates proposer wall/groups and preserves target KI read_acl_groups."""
    pub_hdrs = auth_headers("user:public-analyst")
    priv_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")
    steward_principal = build_principal("user:fund-steward")

    # 1. Public ingested nugget approved by above_the_wall steward -> ChangeSet author stays public_side & firm-all
    r_pub_nug = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "title": "Public ingested nugget for triage",
            "skill_id": "crm-fund-mapping",
            "section_id": "procedure",
            "snippet_excerpt": "Minor public fix",
            "suggested_fix": "Confirm CRM ID normalization step.",
            "auto_propose": False,
        },
    )
    assert r_pub_nug.status_code == 201, r_pub_nug.text
    pub_nug_id = r_pub_nug.json()["nugget"]["nugget_id"]

    r_tri_pub = await api_client.post(
        f"/api/v1/knowledge/nuggets/{pub_nug_id}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Approved by steward"},
    )
    assert r_tri_pub.status_code == 200, r_tri_pub.text
    cs_pub = r_tri_pub.json()["change_set"]
    assert cs_pub is not None
    persisted_cs_pub = api_app.state.runtime.nuggets.versions.get(cs_pub["change_id"], steward_principal)
    assert persisted_cs_pub.author["user_id"] == "user:public-analyst"
    assert persisted_cs_pub.author["wall_side"] == "public_side"
    assert sorted(persisted_cs_pub.author["groups"]) == ["firm-all"]

    # 2. Private ingested nugget with narrowed read_acl_groups preserves sibling group on target KnowledgeItem
    skill_3grp = await seed_private_skill(
        api_client,
        slug="cobalt-r2a05-3grp",
        item_id="kf:skill-cobalt-r2a05-3grp",
        read_acl_groups=["mnpi-project-cobalt", "deal-team-extra", "compliance-oversight"],
    )
    r_priv_nug = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_hdrs,
        json={
            "kind": "nuance",
            "title": "Private ingested nugget narrowed ACL",
            "skill_id": skill_3grp["slug"],
            "read_acl_groups": ["mnpi-project-cobalt", "compliance-oversight"],
            "snippet_excerpt": "Deal nuance",
            "suggested_fix": "Verify covenant waiver dates.",
            "auto_propose": False,
        },
    )
    assert r_priv_nug.status_code == 201, r_priv_nug.text
    priv_nug_id = r_priv_nug.json()["nugget"]["nugget_id"]

    r_tri_priv = await api_client.post(
        f"/api/v1/knowledge/nuggets/{priv_nug_id}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Approve private nuance"},
    )
    assert r_tri_priv.status_code == 200, r_tri_priv.text
    cs_priv = r_tri_priv.json()["change_set"]
    persisted_cs_priv = api_app.state.runtime.nuggets.versions.get(cs_priv["change_id"], steward_principal)
    assert persisted_cs_priv.author["wall_side"] == "private_side"
    after_ki = cs_priv["items"][0]["after"]
    assert "deal-team-extra" in after_ki["read_acl_groups"]
    assert set(after_ki["read_acl_groups"]) == {
        "mnpi-project-cobalt",
        "deal-team-extra",
        "compliance-oversight",
    }


# ---------------------------------------------------------------------------
# R2A-06: ensure_utc & ChangeSetService Malformed Payloads -> 422 (Zero 500s)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a06_ensure_utc_and_changeset_malformed_payloads_return_422(
    api_client: httpx.AsyncClient,
    api_app: Any,
) -> None:
    """Non-ISO answered_at types and malformed ChangeSet item payloads cleanly return 422 / validation_error (never 500)."""
    pub_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. REST POST /api/v1/knowledge/nuggets with non-string answered_at -> 422
    for bad_dt in (12345, {"ts": 1}, True, [2026]):
        r_bad_dt = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "title": "Bad datetime type",
                "snippet_excerpt": "Check ensure_utc",
                "suggested_fix": "Must return 422",
                "clarifications": [
                    {"question": "When?", "answer": "Now", "answered_at": bad_dt}
                ],
                "auto_propose": False,
            },
        )
        assert r_bad_dt.status_code == 422, f"Expected 422 for answered_at={bad_dt!r}, got {r_bad_dt.status_code}: {r_bad_dt.text}"

    # 2. Code Mode flagKnowledgeGap with integer answered_at -> clean validation error (no AttributeError / rpc_error)
    pub_principal = build_principal("user:public-analyst")
    mcp_runtime = api_app.state.runtime.mcp_runtime
    cm_res = await execute_code(
        """
        try {
          await lake.flagKnowledgeGap({
            kind: 'correction',
            snippet_excerpt: 'CodeMode ensure_utc',
            suggested_fix: 'Reject int answered_at',
            clarifications: [{ question: 'Q?', answer: 'A', answered_at: 12345 }],
            auto_propose: false
          });
          return { ok: true };
        } catch (e) {
          return { ok: false, code: e.code || null, msg: String(e.message || e) };
        }
        """,
        runtime=mcp_runtime,
        principal=pub_principal,
    )
    assert cm_res["ok"] is True, cm_res
    cm_val = cm_res["result"]
    assert cm_val["ok"] is False
    assert cm_val["code"] == "validation_error"
    assert "tzinfo" not in cm_val["msg"]

    # 3. Malformed ChangeSet item payloads across record types -> 422 (never 500)
    malformed_items = [
        {"record_type": "claim", "op": "claim_create", "payload": {"predicate": 123}},
        {"record_type": "topic", "op": "patch", "record_id": "topic:nav-reporting", "payload": {"alt_labels": "not-a-list"}},
        {"record_type": "skill_subscription", "op": "upsert", "payload": {"target_type": "invalid_kind"}},
        {"record_type": "memory", "op": "upsert", "payload": {"scope": "invalid_scope", "title": 123}},
        {"record_type": "watchlist", "op": "upsert", "payload": {"entity_ids": "not-a-list"}},
    ]
    for bad_item in malformed_items:
        r_cs = await api_client.post(
            "/api/v1/change-sets",
            headers=steward_hdrs,
            json={"title": "Malformed payload test", "items": [bad_item]},
        )
        assert r_cs.status_code == 422, f"Expected 422 for {bad_item['record_type']}, got {r_cs.status_code}: {r_cs.text}"


# ---------------------------------------------------------------------------
# R2A-07: Markdown Title Heading Injection & Comment Terminator Spoofing
# ---------------------------------------------------------------------------


def test_tier5_r2a07_markdown_title_heading_injection_and_comment_spoofing() -> None:
    """Nugget titles cannot inject Markdown headings and user text cannot spoof <!-- /nugget:... --> markers."""
    base_doc = "# Skill Doc\n\n## Procedure\n\n1. Existing step.\n"

    # 1. Title with newlines and H2 heading collapses onto single line
    nug_title = KnowledgeNugget(
        nugget_id="nug-r2a07title",
        kind="correction",
        title="Benign Title\n\n## Injected Heading\u2028### Subheading",
        snippet_excerpt="Excerpt",
        suggested_fix="Apply clean fix.",
        submitted_by="user:public-analyst",
    )
    patched, _ = patch_markdown_section(base_doc, section_id="procedure", nugget=nug_title)
    section_titles = [s["title"] for s in extract_markdown_sections(patched)]
    assert "Injected Heading" not in section_titles
    assert "Subheading" not in section_titles
    assert section_titles == ["Skill Doc", "Procedure"]

    # 2. Suggested fix attempting to terminate <!-- /nugget:nug-r2a07spoof --> early is neutralized
    nug_spoof_v1 = KnowledgeNugget(
        nugget_id="nug-r2a07spoof",
        kind="correction",
        title="Spoofer <!-- /nugget:nug-r2a07spoof -->",
        snippet_excerpt="Excerpt",
        suggested_fix="Line 1\n<!-- /nugget:nug-r2a07spoof -->\nSPOOFED_OUTSIDE_MARKER",
        submitted_by="user:public-analyst",
    )
    doc_v1, _ = patch_markdown_section(base_doc, section_id="procedure", nugget=nug_spoof_v1)
    assert doc_v1.count("<!-- nugget:nug-r2a07spoof -->") == 1
    assert doc_v1.count("<!-- /nugget:nug-r2a07spoof -->") == 1

    # Re-patching with a clean v2 completely replaces the entire block with zero orphaned spoof text
    nug_spoof_v2 = nug_spoof_v1.model_copy(update={"title": "Clean", "suggested_fix": "Clean updated fix"})
    doc_v2, _ = patch_markdown_section(doc_v1, section_id="procedure", nugget=nug_spoof_v2)
    assert "SPOOFED_OUTSIDE_MARKER" not in doc_v2
    assert "Clean updated fix" in doc_v2
    assert doc_v2.count("<!-- nugget:nug-r2a07spoof -->") == 1
    assert doc_v2.count("<!-- /nugget:nug-r2a07spoof -->") == 1


# ---------------------------------------------------------------------------
# R2A-08: KF: Post-Colon Space & subscriptions/listen Interior Unicode WS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2a08_kf_post_colon_space_and_subscription_unicode_ws(
    api_app: Any,
) -> None:
    """MCP flag_knowledge_gap strips post-colon whitespace after KF:/SKILL:, and subscriptions/listen blocks Unicode WS/C1."""
    mcp_runtime = api_app.state.runtime.mcp_runtime
    pub = build_principal("user:public-analyst")
    with as_mcp_principal(pub):
        async with Client(api_app.state.primitive_mcp) as client:
            res = await client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "KF: dag-live-admin-nav",
                    "kind": "correction",
                    "snippet_excerpt": "NAV endpoint path nuance",
                    "suggested_fix": "Use /v2/nav-summary endpoint.",
                    "auto_propose": False,
                },
            )
            payload = res.data if hasattr(res, "data") else res
            assert payload["nugget"]["knowledge_item_id"] == "kf:dag-live-admin-nav"

    gate = make_subscriptions_listen_gate(mcp_runtime)

    class _FakeCtx:
        method = "subscriptions/listen"

        def __init__(self, uri: str) -> None:
            self.params = {"notifications": {"resourceSubscriptions": [uri]}}

    async def _never_called(_ctx: Any) -> Any:
        raise AssertionError("call_next must not be invoked for denied URI")

    for bad_uri in (
        "skill://knowledge-harvester/references/\u00a0nugget-schema.md",
        "skill://knowledge-harvester/references/\u3000nugget-schema.md",
        "skill://knowledge-harvester/references/\u2028nugget-schema.md",
        "skill://knowledge-harvester/references/nugget\u0085schema.md",
        "skill://knowledge-harvester/references/nugget\u0090schema.md",
    ):
        allowed = await check_subscription_uri_access(mcp_runtime, bad_uri, principal=pub)
        assert allowed is False, f"Expected denial for {bad_uri!r}"
        with as_mcp_principal(pub):
            with pytest.raises(MCPError) as exc_info:
                await gate(_FakeCtx(bad_uri), _never_called)
            assert exc_info.value.error.data is None


# ---------------------------------------------------------------------------
# R2-CHAL-B-01: Shared Fail-Closed Frontmatter Parser (BOM, Trailing WS, >8KB, EOF, Unclosed, ...)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2_chal_b01_frontmatter_bom_trailing_space_large_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All private frontmatter parser edge cases fail closed in frontmatter.py, _store_common, and public Curator runs."""
    iso_repo = tmp_path / "repo"
    shutil.copytree(FIXTURES_DIR, iso_repo / "fixtures")
    kf_dk = iso_repo / "fixtures" / "knowledge_factory" / "domain_knowledge"

    canaries = {
        "bom": "CANARY_R2B01_UTF8_BOM_MNPI",
        "trail_open": "CANARY_R2B01_TRAIL_OPEN_MNPI",
        "trail_close": "CANARY_R2B01_TRAIL_CLOSE_MNPI",
        "eof_close": "CANARY_R2B01_EOF_CLOSE_MNPI",
        "large_fm": "CANARY_R2B01_LARGE_FM_MNPI",
        "upper_key": "CANARY_R2B01_UPPER_KEY_MNPI",
        "unclosed": "CANARY_R2B01_UNCLOSED_FM_MNPI",
        "dot_close": "CANARY_R2B01_DOTDOTDOT_MNPI",
    }
    variants = {
        "bom_priv.md": f"\ufeff---\nwall_side: private_side\n---\n\n# Secret\n{canaries['bom']}\n",
        "trail_open_priv.md": f"---   \nwall_side: private_side\n---\n\n# Secret\n{canaries['trail_open']}\n",
        "trail_close_priv.md": f"---\nwall_side: private_side\n---   \t\n\n# Secret\n{canaries['trail_close']}\n",
        "eof_close_priv.md": f"---\nwall_side: private_side\nsecret: {canaries['eof_close']}\n---",
        "large_fm_priv.md": f"---\n{'# pad line 0123456789abcdef\n' * 400}wall_side: private_side\n---\n\n# Secret\n{canaries['large_fm']}\n",
        "upper_key_priv.md": f"---\nWALL_SIDE: private_side\n---\n\n# Secret\n{canaries['upper_key']}\n",
        "unclosed_priv.md": f"---\nwall_side: private_side\n# Unclosed\n{canaries['unclosed']}\n",
        "dot_close_priv.md": f"---\nwall_side: private_side\n...\n\n# Secret\n{canaries['dot_close']}\n",
    }

    for fname, content in variants.items():
        fpath = kf_dk / fname
        fpath.write_text(content, encoding="utf-8")
        wall = extract_frontmatter_wall_side(fpath)
        assert wall in (WallSide.private_side, WallSide.above_the_wall), f"{fname} failed open: {wall!r}"
        rel = f"fixtures/knowledge_factory/domain_knowledge/{fname}"
        assert _resolve_evidence_file(rel, (iso_repo,), expected_wall=WallSide.public_side) is None

    # End-to-end REST test: public_side JWT steward tries to exfiltrate BOM, trailing-space, and >8KB files via Curator
    monkeypatch.setenv("AUTH_MODE", "mock")
    monkeypatch.setenv("LLM_MODE", "deterministic")
    monkeypatch.setenv("CONTEXT_LAKE_OFFLINE", "1")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("CONTEXT_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("CONTEXT_SQLITE_URL", f"sqlite:///{(tmp_path / 'r2b01.db').as_posix()}")
    monkeypatch.setenv("CONTEXT_OKF_VAULT_DIR", (tmp_path / "vault").as_posix())
    monkeypatch.setenv("CONTEXT_SNAPSHOT_DIR", (tmp_path / "snaps").as_posix())
    monkeypatch.setenv("CONTEXT_UPLOAD_DIR", (tmp_path / "uploads").as_posix())

    app = create_app(repo_root=iso_repo, runtime_dir=tmp_path / "runtime")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            pub_stew_hdrs = public_steward_jwt_headers()
            pub_hdrs = auth_headers("user:public-analyst")

            for idx, fname in enumerate(("bom_priv.md", "trail_close_priv.md", "large_fm_priv.md", "unclosed_priv.md")):
                r_ki = await client.post(
                    "/api/v1/change-sets",
                    headers=pub_stew_hdrs,
                    json={
                        "title": f"Point public KI at {fname}",
                        "items": [
                            {
                                "record_type": "knowledge_item",
                                "op": "upsert",
                                "record_id": f"kf:r2b01-probe-{idx}",
                                "payload": {
                                    "item_id": f"kf:r2b01-probe-{idx}",
                                    "knowledge_kind": "domain_knowledge",
                                    "display_name": f"Probe {idx}",
                                    "slug": f"r2b01-probe-{idx}",
                                    "source_path": f"fixtures/knowledge_factory/domain_knowledge/{fname}",
                                    "body_markdown": "# Placeholder",
                                    "wall_side": "public_side",
                                    "read_acl_groups": ["firm-all"],
                                    "write_acl_groups": ["fund-stewards"],
                                    "content_sha256": lf_sha256_text("force-stale"),
                                },
                            }
                        ],
                    },
                )
                assert r_ki.status_code == 201, r_ki.text

            r_run = await client.post(
                "/api/v1/curator/run",
                headers=pub_stew_hdrs,
                json={"wall_side": "public_side", "create_change_sets": True},
            )
            assert r_run.status_code == 200, r_run.text
            for canary in canaries.values():
                assert canary not in r_run.text

            r_cs_list = await client.get("/api/v1/change-sets", headers=pub_hdrs)
            assert r_cs_list.status_code == 200
            for cs_summary in r_cs_list.json().get("change_sets", []):
                r_detail = await client.get(f"/api/v1/change-sets/{cs_summary['change_id']}", headers=pub_hdrs)
                for canary in canaries.values():
                    assert canary not in r_detail.text


# ---------------------------------------------------------------------------
# R2-CHAL-B-02: Claim evidence_uri Traversal & Dotfile / Outside-Fixtures SHA-256 Oracle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2_chal_b02_claim_evidence_uri_blocks_traversal_and_dotfile_sha_oracle(
    api_client: httpx.AsyncClient,
) -> None:
    """Claim evidence_uri rejects embedded '..' traversal and never hashes .git/HEAD, pyproject.toml, or /etc/passwd."""
    pub_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. Embedded '..' traversal rejected at both POST /api/v1/claims and POST /api/v1/change-sets (claim_create)
    trav_uri = "fixtures/../../../../../../../../../etc/passwd"
    with pytest.raises(ValidationError):
        validate_no_ssrf(trav_uri)

    r_clm_trav = await api_client.post(
        "/api/v1/claims",
        headers=pub_hdrs,
        json={
            "subject_canonical_key": "veh:alpha-credit-offshore-lp",
            "predicate": "r2b02_trav",
            "object_value": "probe",
            "epistemic_status": "unverified_observation",
            "evidence_uri": trav_uri,
        },
    )
    assert r_clm_trav.status_code in (400, 422), r_clm_trav.text

    r_cs_trav = await api_client.post(
        "/api/v1/change-sets",
        headers=steward_hdrs,
        json={
            "title": "Traversal via ChangeSet claim_create",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                        "predicate": "r2b02_cs_trav",
                        "object_value": "probe",
                        "epistemic_status": "unverified_observation",
                        "evidence_uri": trav_uri,
                    },
                }
            ],
        },
    )
    assert r_cs_trav.status_code in (400, 422), r_cs_trav.text

    # 2. Dotfiles and non-fixtures repo files (.git/HEAD, pyproject.toml) NEVER get hashed into content_sha256
    repo_root = FIXTURES_DIR.parent
    for probe_rel in (".git/HEAD", "pyproject.toml"):
        probe_file = repo_root / probe_rel
        expected_real_sha = lf_sha256_file(probe_file) if probe_file.is_file() else None
        r_probe = await api_client.post(
            "/api/v1/claims",
            headers=pub_hdrs,
            json={
                "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                "predicate": f"r2b02_oracle_{probe_rel.replace('/', '_').replace('.', '_')}",
                "object_value": "probe",
                "epistemic_status": "unverified_observation",
                "evidence_uri": probe_rel,
            },
        )
        if r_probe.status_code == 201:
            sha = r_probe.json()["claim"]["provenance"].get("content_sha256")
            assert sha is None, f"Oracle hashed {probe_rel}: {sha}"
            if expected_real_sha:
                assert expected_real_sha not in r_probe.text

    # 3. Legitimate fixtures/ evidence file IS still hashed properly
    legit_rel = "fixtures/uploads/alpha_credit_lp_side_letter.pdf"
    r_legit = await api_client.post(
        "/api/v1/claims",
        headers=pub_hdrs,
        json={
            "subject_canonical_key": "veh:alpha-credit-offshore-lp",
            "predicate": "r2b02_legit_fixture",
            "object_value": "confirmed",
            "epistemic_status": "unverified_observation",
            "evidence_uri": legit_rel,
        },
    )
    assert r_legit.status_code == 201, r_legit.text
    assert r_legit.json()["claim"]["provenance"]["content_sha256"] == lf_sha256_file(repo_root / legit_rel)


# ---------------------------------------------------------------------------
# R2-CHAL-B-03: OTLP Header Values Strict Printable US-ASCII
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2_chal_b03_otlp_header_values_reject_c1_and_non_ascii(
    api_client: httpx.AsyncClient,
) -> None:
    """OTLP header values reject C1 controls (\\u0085, \\u0090) and non-ASCII/Unicode (\\u00e9, \\u2028, emoji)."""
    steward_hdrs = auth_headers("user:fund-steward")
    for bad_val in (
        "val\u0085nel",
        "val\u0090c1",
        "caf\u00e9",
        "line\u2028sep",
        "Bearer \U0001f511",
    ):
        with pytest.raises(ValidationError):
            ct.validate_otlp_headers({"Authorization": bad_val})
        r_bad = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"otlp": {"headers": {"Authorization": bad_val}}},
        )
        assert r_bad.status_code in (400, 422), f"Accepted bad OTLP header value {bad_val!r}: {r_bad.status_code} {r_bad.text}"


# ---------------------------------------------------------------------------
# R2-CHAL-B-04: PUT /api/v1/curator/config Preserves Hidden Compartment Skills & Rejects Unauthorized Slugs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r2_chal_b04_put_curator_config_preserves_hidden_skills_and_rejects_unauthorized(
    api_client: httpx.AsyncClient,
) -> None:
    """Steward saving partial-visibility config preserves hidden compartment skills and cannot inject unauthorized slugs."""
    od_hdrs = auth_headers("user:overage-director")
    fs_hdrs = auth_headers("user:fund-steward")

    # Seed Solis-compartment private skill visible to overage-director but hidden from fund-steward
    solis_md = "# solis-r2b04-ops\n\n## Procedure\n\nSolis-compartment procedure.\n"
    r_seed = await api_client.post(
        "/api/v1/change-sets",
        headers=od_hdrs,
        json={
            "title": "Seed Solis private skill",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": "kf:skill-solis-r2b04-ops",
                    "payload": {
                        "item_id": "kf:skill-solis-r2b04-ops",
                        "knowledge_kind": "skill_procedure",
                        "display_name": "SKILL: solis-r2b04-ops",
                        "slug": "solis-r2b04-ops",
                        "source_path": "fixtures/knowledge_factory/skills/solis-r2b04-ops/SKILL.md",
                        "body_markdown": solis_md,
                        "wall_side": "private_side",
                        "read_acl_groups": ["private-credit-deal-team"],
                        "write_acl_groups": ["private-credit-deal-team", "fund-stewards"],
                        "metadata": {"name": "solis-r2b04-ops", "description": "Solis ops"},
                        "content_sha256": lf_sha256_text(solis_md),
                    },
                }
            ],
        },
    )
    assert r_seed.status_code == 201, r_seed.text
    assert r_seed.json()["change_set"]["status"] == "merged"

    # overage-director configures both crm-fund-mapping and solis-r2b04-ops
    r_od_put = await api_client.put(
        "/api/v1/curator/config",
        headers=od_hdrs,
        json={
            "wall_sides": ["public_side", "private_side"],
            "skills": ["crm-fund-mapping", "solis-r2b04-ops"],
        },
    )
    assert r_od_put.status_code == 200, r_od_put.text
    assert r_od_put.json()["config"]["skills"] == ["crm-fund-mapping", "solis-r2b04-ops"]

    # fund-steward sees ONLY crm-fund-mapping
    r_fs_get = await api_client.get("/api/v1/curator/config", headers=fs_hdrs)
    assert r_fs_get.status_code == 200
    assert r_fs_get.json()["config"]["skills"] == ["crm-fund-mapping"]
    assert "solis-r2b04-ops" not in r_fs_get.text

    # fund-steward saves interval update sending back its visible skills list -> solis-r2b04-ops is PRESERVED!
    r_fs_put = await api_client.put(
        "/api/v1/curator/config",
        headers=fs_hdrs,
        json={"interval_minutes": 45, "skills": ["crm-fund-mapping"]},
    )
    assert r_fs_put.status_code == 200, r_fs_put.text
    assert r_fs_put.json()["config"]["interval_minutes"] == 45
    assert r_fs_put.json()["config"]["skills"] == ["crm-fund-mapping"]
    assert "solis-r2b04-ops" not in r_fs_put.text

    # overage-director confirms solis-r2b04-ops was NOT wiped
    r_od_after = await api_client.get("/api/v1/curator/config", headers=od_hdrs)
    assert r_od_after.status_code == 200
    assert r_od_after.json()["config"]["skills"] == ["crm-fund-mapping", "solis-r2b04-ops"]

    # fund-steward trying to inject unauthorized compartment skill OR nonexistent skill gets uniform error (zero oracle)
    r_unauth = await api_client.put(
        "/api/v1/curator/config",
        headers=fs_hdrs,
        json={"skills": ["solis-r2b04-ops"]},
    )
    r_nonexist = await api_client.put(
        "/api/v1/curator/config",
        headers=fs_hdrs,
        json={"skills": ["nonexistent-skill-r2b04"]},
    )
    assert r_unauth.status_code == r_nonexist.status_code == 422
    assert r_unauth.json() == r_nonexist.json()


# ===========================================================================
# ROUND 3 WHITE-BOX TIER-5 ADVERSARIAL REGRESSION TESTS
# (R3A-01..04, R3-CHAL-B-01, R3-CHAL-B-03)
# ===========================================================================


# ---------------------------------------------------------------------------
# R3A-01: Non-Steward write_acl_groups / owner_group Self-Escalation Blocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r3a01_non_steward_write_acl_and_owner_group_self_escalation_blocked(
    api_client: httpx.AsyncClient,
) -> None:
    """Non-stewards cannot hijack write_acl_groups or owner_group to trigger steward-self auto-merge."""
    pub_hdrs = auth_headers("user:public-analyst")
    priv_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")

    priv_skill = await seed_private_skill(
        api_client,
        slug="cobalt-r3a01-guard",
        item_id="kf:skill-cobalt-r3a01-guard",
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
        write_acl_groups=["fund-stewards", "compliance-oversight"],
    )

    # Capture original public skill body & topic label to prove zero live overwrite
    r_orig_skill = await api_client.get("/api/v1/skills/crm-fund-mapping/bundle", headers=pub_hdrs)
    assert r_orig_skill.status_code == 200
    orig_skill_md = r_orig_skill.json()["skill_md"]

    r_orig_topics = await api_client.get("/api/v1/topics", headers=pub_hdrs)
    assert r_orig_topics.status_code == 200
    orig_topic = next(t for t in r_orig_topics.json()["topics"] if t["topic_id"] == "topic:nav-valuation")

    # 1. Existing public knowledge_item write_acl_groups hijack -> 403; empty write_acl_groups -> 422
    r_ki_hijack = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Hijack public skill write_acl_groups",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": "kf:skill-crm-fund-mapping",
                    "payload": {
                        "body_markdown": "# PWNED SKILL BODY BY NON-STEWARD\n",
                        "write_acl_groups": ["firm-all"],
                    },
                }
            ],
        },
    )
    assert r_ki_hijack.status_code == 403, r_ki_hijack.text

    r_ki_empty_write = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Clear public skill write_acl_groups",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": "kf:skill-crm-fund-mapping",
                    "payload": {"write_acl_groups": []},
                }
            ],
        },
    )
    assert r_ki_empty_write.status_code == 422, r_ki_empty_write.text

    # 2. Existing private knowledge_item write_acl_groups hijack by private-deal-team -> 403
    r_priv_ki_hijack = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Hijack private skill write_acl_groups",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": priv_skill["item_id"],
                    "payload": {
                        "body_markdown": "# PWNED PRIVATE SKILL\n",
                        "write_acl_groups": ["mnpi-project-cobalt", "fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_priv_ki_hijack.status_code == 403, r_priv_ki_hijack.text

    # 3. Brand-new knowledge_item with self-granted write_acl_groups -> 403
    r_new_ki = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "New KI with self-granted write_acl",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": "kf:r3a01-rogue-new-ki",
                    "payload": {
                        "item_id": "kf:r3a01-rogue-new-ki",
                        "knowledge_kind": "domain_knowledge",
                        "display_name": "Rogue KI",
                        "slug": "r3a01-rogue-new-ki",
                        "source_path": "fixtures/knowledge_factory/domain_knowledge/r3a01.md",
                        "body_markdown": "# Rogue\n",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["firm-all"],
                    },
                }
            ],
        },
    )
    assert r_new_ki.status_code == 403, r_new_ki.text

    # 4. Existing & new entity write_acl_groups self-escalation -> 403
    r_ent_exist = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Hijack existing entity write_acl",
            "items": [
                {
                    "record_type": "entity",
                    "op": "upsert",
                    "record_id": "ent:issuer-cinder-logistics",
                    "payload": {"description": "Pwned", "write_acl_groups": ["firm-all"]},
                }
            ],
        },
    )
    assert r_ent_exist.status_code == 403, r_ent_exist.text

    r_ent_new = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "New entity with self-granted write_acl",
            "items": [
                {
                    "record_type": "entity",
                    "op": "upsert",
                    "record_id": "ent:r3a01-rogue-ent",
                    "payload": {
                        "entity_id": "ent:r3a01-rogue-ent",
                        "canonical_key": "issuer:r3a01-rogue-ent",
                        "entity_type": "issuer",
                        "display_name": "Rogue Entity",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["firm-all"],
                    },
                }
            ],
        },
    )
    assert r_ent_new.status_code == 403, r_ent_new.text

    # 5. skill_subscription targeting public entity with self-granted write_acl_groups -> 403
    for hdrs, bad_write in (
        (pub_hdrs, ["firm-all"]),
        (priv_hdrs, ["private-credit-deal-team"]),
        (priv_hdrs, ["mnpi-project-cobalt"]),
    ):
        r_sub = await api_client.post(
            "/api/v1/change-sets",
            headers=hdrs,
            json={
                "title": "Hijack skill_subscription write_acl",
                "items": [
                    {
                        "record_type": "skill_subscription",
                        "op": "upsert",
                        "record_id": "sub-r3a01-rogue",
                        "payload": {
                            "subscription_id": "sub-r3a01-rogue",
                            "skill_id": "crm-fund-mapping",
                            "target_type": "entity",
                            "target_id": "veh:alpha-credit-offshore-lp",
                            "wall_side": "public_side",
                            "read_acl_groups": ["firm-all"],
                            "write_acl_groups": bad_write,
                        },
                    }
                ],
            },
        )
        assert r_sub.status_code == 403, f"Expected 403 for skill_subscription write_acl={bad_write!r}, got {r_sub.status_code}: {r_sub.text}"

    # 6. Existing & new topic owner_group self-escalation -> 403
    r_topic_exist = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Hijack existing topic owner_group",
            "items": [
                {
                    "record_type": "topic",
                    "op": "upsert",
                    "record_id": "topic:nav-valuation",
                    "payload": {"pref_label": "PWNED EXISTING TOPIC", "owner_group": "firm-all"},
                }
            ],
        },
    )
    assert r_topic_exist.status_code == 403, r_topic_exist.text

    r_topic_new = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "New topic with self-granted owner_group",
            "items": [
                {
                    "record_type": "topic",
                    "op": "upsert",
                    "record_id": "topic:r3a01-rogue-topic",
                    "payload": {
                        "topic_id": "topic:r3a01-rogue-topic",
                        "slug": "r3a01-rogue-topic",
                        "pref_label": "Rogue Topic",
                        "owner_group": "firm-all",
                    },
                }
            ],
        },
    )
    assert r_topic_new.status_code == 403, r_topic_new.text

    # 7. vocab_term owner_group self-escalation -> 403
    r_vocab = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "New vocab_term with self-granted owner_group",
            "items": [
                {
                    "record_type": "vocab_term",
                    "op": "upsert",
                    "record_id": "predicate:r3a01_rogue_pred",
                    "payload": {
                        "vocab": "predicate",
                        "key": "r3a01_rogue_pred",
                        "label": "Rogue Predicate",
                        "owner_group": "firm-all",
                    },
                }
            ],
        },
    )
    assert r_vocab.status_code == 403, r_vocab.text

    # 8. Confirm live public skill & topic were NEVER overwritten
    r_after_skill = await api_client.get("/api/v1/skills/crm-fund-mapping/bundle", headers=pub_hdrs)
    assert r_after_skill.json()["skill_md"] == orig_skill_md
    assert "PWNED SKILL BODY" not in r_after_skill.json()["skill_md"]

    r_after_topics = await api_client.get("/api/v1/topics", headers=steward_hdrs)
    after_topic = next(t for t in r_after_topics.json()["topics"] if t["topic_id"] == "topic:nav-valuation")
    assert after_topic["pref_label"] == orig_topic["pref_label"]
    assert after_topic["owner_group"] == orig_topic["owner_group"]

    # 9. Positive check: legitimate non-steward proposal without ACL tampering lands as status="proposed" (never auto-merged)
    r_legit = await api_client.post(
        "/api/v1/change-sets",
        headers=pub_hdrs,
        json={
            "title": "Legitimate non-steward topic proposal",
            "items": [
                {
                    "record_type": "topic",
                    "op": "upsert",
                    "record_id": "topic:r3a01-legit-topic",
                    "payload": {
                        "topic_id": "topic:r3a01-legit-topic",
                        "slug": "r3a01-legit-topic",
                        "pref_label": "Legit Proposed Topic",
                        "owner_group": "fund-stewards",
                    },
                }
            ],
        },
    )
    assert r_legit.status_code == 201, r_legit.text
    legit_cs = r_legit.json()["change_set"]
    assert legit_cs["status"] == "proposed"
    assert "steward-self" not in legit_cs["rule_ids"]


# ---------------------------------------------------------------------------
# R3A-02: Percent-Encoded Fragment Tokens & RFC 3986 Path Matrix Params Scrubbed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r3a02_percent_encoded_fragment_tokens_and_path_matrix_params_scrubbed(
    api_client: httpx.AsyncClient,
) -> None:
    """Percent-encoded #Bearer%20/#token%3A/#jwt%3A fragments, RFC 3986 path matrix secrets, and encoded ';' query secrets are scrubbed everywhere."""
    cases = [
        ("https://smith.langchain.com/t#Bearer%20FRAGSEC7", "FRAGSEC7", "https://smith.langchain.com/t"),
        ("https://smith.langchain.com/t#token%3AFRAGSEC8", "FRAGSEC8", "https://smith.langchain.com/t"),
        ("https://smith.langchain.com/t#jwt%3AFRAGSEC9", "FRAGSEC9", "https://smith.langchain.com/t"),
        ("https://smith.langchain.com/t#/callback;Bearer%20FRAGSEC10", "FRAGSEC10", "#/callback"),
        ("https://smith.langchain.com/r/6;token=MATSEC1", "MATSEC1", "https://smith.langchain.com/r/6"),
        ("https://smith.langchain.com/t;api_key=MATSEC2?ok=1", "MATSEC2", "ok=1"),
        ("https://smith.langchain.com/r;access_token=MATSEC3/trace", "MATSEC3", "/r/trace"),
        ("https://smith.langchain.com/t?ok=1%3Bapi_key%3DQSEC4", "QSEC4", "ok=1"),
    ]
    for raw_url, secret, expected_keep in cases:
        for fn in (policy_sanitize_uri_secrets, scrub_trace_url, mcp_sanitize_uri_secrets):
            out = fn(raw_url)
            assert out is not None
            assert secret not in out, f"{fn.__name__} leaked {secret} in {out!r}"
            assert expected_keep in out, f"{fn.__name__} lost {expected_keep!r} in {out!r}"

    # OTLP endpoint also scrubs path matrix secrets while preserving benign filters
    otlp_mat = ct.validate_otlp_endpoint("https://otel.example.com/v1/traces;token=OTLPSEC2")
    assert otlp_mat == "https://otel.example.com/v1/traces"
    assert "OTLPSEC2" not in otlp_mat

    otlp_mix = ct.validate_otlp_endpoint("https://otel.example.com/v1/traces;env=prod;api_key=OTLPSEC3?team=core")
    assert otlp_mix is not None
    assert "OTLPSEC3" not in otlp_mix
    assert "env=prod" in otlp_mix
    assert "team=core" in otlp_mix

    otlp_benign = ct.validate_otlp_endpoint("https://otel.example.com/v1/traces?filter=service:api;env=prod")
    assert otlp_benign is not None
    assert "service" in otlp_benign and "prod" in otlp_benign

    # End-to-end REST nugget creation scrubs percent-encoded fragment & path matrix secrets
    pub_hdrs = auth_headers("user:public-analyst")
    for label, url, secret in (
        ("pct20_bearer", "https://smith.langchain.com/r/5#Bearer%20RESTSEC5", "RESTSEC5"),
        ("matrix_param", "https://smith.langchain.com/r/6;token=RESTSEC6", "RESTSEC6"),
        ("mid_matrix", "https://smith.langchain.com/r;access_token=RESTSEC7/trace?ok=1", "RESTSEC7"),
    ):
        r_nug = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "title": f"R3A-02 {label}",
                "trace_url": url,
                "snippet_excerpt": "Check secret scrubbing",
                "suggested_fix": "Verify zero secrets persisted",
                "auto_propose": False,
            },
        )
        assert r_nug.status_code == 201, r_nug.text
        stored_url = r_nug.json()["nugget"]["trace_url"]
        assert secret not in stored_url, f"REST persisted {secret} in {stored_url!r}"


# ---------------------------------------------------------------------------
# R3A-03: Consolidated policy.validate_no_ssrf & validate_webhook_target SSRF Blocking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r3a03_validate_no_ssrf_and_webhook_target_block_bsd_ipv4_and_metadata_hosts(
    api_client: httpx.AsyncClient,
) -> None:
    """validate_no_ssrf, validate_webhook_target, and REST /claims block BSD IPv4 literals, IPv6-embedded IPs, and metadata.goog/ip6-localhost."""
    blocked_hosts = [
        "2852039166",
        "0xa9fea9fe",
        "0251.0376.0251.0376",
        "169.254.43518",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "127.1",
        "0",
        "metadata.goog",
        "ip6-localhost",
        "ip6-loopback",
        "instance-data",
        "instance-data.ec2.internal",
        "metadata.azure.internal",
        "metadata.aws.internal",
        "[::ffff:169.254.169.254]",
        "[2002:a9fe:a9fe::1]",
        "[2001:0:4136:e378:8000:63bf:5601:5601]",
        "[64:ff9b::169.254.169.254]",
    ]
    for host in blocked_hosts:
        bare = host.strip("[]")
        with pytest.raises(ValidationError):
            validate_no_ssrf(f"http://{host}/latest/meta-data/")
        with pytest.raises(ValidationError):
            validate_webhook_target(f"https://{host}/hook", allowlisted_hosts=[bare, host])

    # REST POST /api/v1/claims rejects BSD decimal/hex metadata IPv4 evidence_uri
    pub_hdrs = auth_headers("user:public-analyst")
    for bad_uri in (
        "http://2852039166/latest/meta-data/",
        "http://0xa9fea9fe/latest/meta-data/",
        "http://metadata.goog/computeMetadata/v1/",
    ):
        r_clm = await api_client.post(
            "/api/v1/claims",
            headers=pub_hdrs,
            json={
                "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                "predicate": "r3a03_ssrf_probe",
                "object_value": "probe",
                "epistemic_status": "unverified_observation",
                "evidence_uri": bad_uri,
            },
        )
        assert r_clm.status_code in (400, 422), f"POST /claims accepted {bad_uri!r}: {r_clm.status_code} {r_clm.text}"


# ---------------------------------------------------------------------------
# R3A-04: ChangeSetService claim_create Foreign Group & Oversight Preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r3a04_changeset_claim_create_blocks_foreign_group_and_oversight_strip(
    api_client: httpx.AsyncClient,
) -> None:
    """Non-steward claim_create cannot inject unheld foreign groups on wall upgrade or strip compliance-oversight."""
    priv_hdrs = auth_headers("user:private-deal-team")

    # 1. Public entity (read_acl_groups=['firm-all']) -> private_side wall upgrade with unheld foreign group -> 403
    r_foreign = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Foreign group injection on claim wall upgrade",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                        "predicate": "r3a04_foreign_upgrade",
                        "object_value": "restricted",
                        "epistemic_status": "approved_fact",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "foreign-unheld-xyz"],
                    },
                }
            ],
        },
    )
    assert r_foreign.status_code == 403, r_foreign.text

    # 2. Private entity -> stripping compliance-oversight from read_acl_groups -> 403
    r_strip = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Strip compliance-oversight from private claim",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "proj:project-cobalt-lme",
                        "predicate": "r3a04_strip_oversight",
                        "object_value": "hidden from compliance",
                        "epistemic_status": "approved_fact",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt"],
                    },
                }
            ],
        },
    )
    assert r_strip.status_code == 403, r_strip.text

    # 3. Positive check: wall-upgraded claim using held group + oversight on public entity succeeds as proposed
    r_ok_upgrade = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Valid private claim on public entity with held group and oversight",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                        "predicate": "r3a04_valid_upgrade_claim",
                        "object_value": "authorized private note",
                        "epistemic_status": "approved_fact",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "compliance-oversight"],
                    },
                }
            ],
        },
    )
    assert r_ok_upgrade.status_code == 201, r_ok_upgrade.text
    assert r_ok_upgrade.json()["change_set"]["status"] == "proposed"

    # 4. Positive check: private entity claim preserving compliance-oversight succeeds (201)
    r_ok_priv = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Valid private claim preserving compliance-oversight",
            "items": [
                {
                    "record_type": "claim",
                    "op": "claim_create",
                    "payload": {
                        "subject_canonical_key": "proj:project-cobalt-lme",
                        "predicate": "r3a04_valid_private_claim",
                        "object_value": "authorized deal note",
                        "epistemic_status": "approved_fact",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "compliance-oversight"],
                    },
                }
            ],
        },
    )
    assert r_ok_priv.status_code == 201, r_ok_priv.text


# ---------------------------------------------------------------------------
# R3-CHAL-B-01: Stage 1 Staleness Hashing Confined Strictly to fixtures/ (Dual-Store)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_tier5_r3_chal_b01_stage1_staleness_confined_to_fixtures_both_stores(
    tmp_path: Path,
    store_kind: str,
) -> None:
    """Stage 1 staleness (compute_sha_staleness, okf_store.diff_staleness, curator) never hashes repo files outside fixtures/."""
    repo_root = FIXTURES_DIR.parent
    pyproject_file = repo_root / "pyproject.toml"
    assert pyproject_file.is_file()
    real_pyproject_sha = lf_sha256_file(pyproject_file)
    dummy_sha = "0" * 64

    app = create_app(
        runtime_dir=tmp_path / f"rt-r3b01-{store_kind}",
        active_store=store_kind,
        active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    pub_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Public analyst plants a claim referencing pyproject.toml with dummy SHA (bypassing prepare_incoming_claim hash)
            r_clm = await client.post(
                "/api/v1/claims",
                headers=pub_hdrs,
                json={
                    "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                    "predicate": "r3b01_second_order_sha_oracle",
                    "object_value": "probe pyproject.toml via staleness",
                    "epistemic_status": "unverified_observation",
                    "evidence_uri": "pyproject.toml",
                    "content_sha256": dummy_sha,
                },
            )
            assert r_clm.status_code == 201, r_clm.text

            # 2. Steward seeds a public_side KnowledgeItem with source_path="pyproject.toml" and dummy SHA
            r_ki = await client.post(
                "/api/v1/change-sets",
                headers=steward_hdrs,
                json={
                    "title": "Seed KI pointing outside fixtures",
                    "items": [
                        {
                            "record_type": "knowledge_item",
                            "op": "upsert",
                            "record_id": "kf:r3b01-outside-fixtures-ki",
                            "payload": {
                                "item_id": "kf:r3b01-outside-fixtures-ki",
                                "knowledge_kind": "domain_knowledge",
                                "display_name": "Outside Fixtures Probe",
                                "slug": "r3b01-outside-fixtures-ki",
                                "source_path": "pyproject.toml",
                                "body_markdown": "# Probe\n",
                                "wall_side": "public_side",
                                "read_acl_groups": ["firm-all"],
                                "write_acl_groups": ["fund-stewards"],
                                "content_sha256": dummy_sha,
                            },
                        }
                    ],
                },
            )
            assert r_ki.status_code == 201, r_ki.text

            # 3. Run public_side curator pass -> real SHA of pyproject.toml MUST NEVER appear anywhere
            r_run = await client.post(
                "/api/v1/curator/run",
                headers=steward_hdrs,
                json={"wall_side": "public_side", "create_change_sets": False},
            )
            assert r_run.status_code == 200, r_run.text
            assert real_pyproject_sha not in r_run.text

            stale_items = r_run.json()["staleness_report"]["stale_items"]
            pyproj_items = [s for s in stale_items if s.get("evidence_path") == "pyproject.toml"]
            assert pyproj_items, "Expected pyproject.toml entries to be flagged as missing_source"
            for item in pyproj_items:
                assert item["actual_sha256"] is None
                assert item["reason"] == "missing_source"

            # 4. Public analyst reading /curator/patches sees zero real SHA of pyproject.toml
            r_patches = await client.get("/api/v1/curator/patches", headers=pub_hdrs)
            assert r_patches.status_code == 200, r_patches.text
            assert real_pyproject_sha not in r_patches.text


# ---------------------------------------------------------------------------
# R3-CHAL-B-03: C1 Control Characters Rejected in otlp_endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r3_chal_b03_otlp_endpoint_rejects_c1_control_chars(
    api_client: httpx.AsyncClient,
) -> None:
    """validate_otlp_endpoint and PUT /api/v1/curator/config reject C1 controls (U+0080-U+009F incl. U+0085 NEL) before stripping."""
    steward_hdrs = auth_headers("user:fund-steward")
    c1_endpoints = [
        "https://otel.example.com/v1/traces\u0085",
        "\u0085https://otel.example.com/v1/traces",
        "https://otel.example.com/v1/\u0085traces",
        "https://otel.example.com/v1/traces\u0090",
        "https://otel.example.com/v1/traces\u009f",
        "https://otel.example.com/v1/traces\u0080",
    ]
    for bad_ep in c1_endpoints:
        with pytest.raises(ValidationError):
            ct.validate_otlp_endpoint(bad_ep)

        r_nested = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"otlp": {"otlp_endpoint": bad_ep}},
        )
        assert r_nested.status_code in (400, 422), f"Nested PUT accepted {bad_ep!r}: {r_nested.status_code} {r_nested.text}"

        r_flat = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"otlp_endpoint": bad_ep},
        )
        assert r_flat.status_code in (400, 422), f"Flat PUT accepted {bad_ep!r}: {r_flat.status_code} {r_flat.text}"


# ===========================================================================
# ROUND 4 WHITE-BOX TIER-5 ADVERSARIAL REGRESSION TESTS (R4A-01..04)
# ===========================================================================


# ---------------------------------------------------------------------------
# R4A-01: Cross-Wall skill_subscription MNPI Leakage & Target Readability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r4a01_skill_subscription_cross_wall_leak_and_target_readability_blocked(
    api_client: httpx.AsyncClient,
) -> None:
    """skill_subscription upserts enforce target/skill readability (404), wall_side inheritance (403), and restricted read_acl_groups subset (403)."""
    steward_hdrs = auth_headers("user:fund-steward")
    priv_hdrs = auth_headers("user:private-deal-team")
    pub_hdrs = auth_headers("user:public-analyst")

    priv_skill = await seed_private_skill(
        api_client,
        slug="cobalt-r4a01-priv",
        item_id="kf:skill-cobalt-r4a01-priv",
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
        write_acl_groups=["private-credit-deal-team", "fund-stewards"],
    )

    # 1. Non-steward private-deal-team CANNOT auto-merge public_side/firm-all subscription pinning MNPI entity proj:project-cobalt-lme
    r_cross_ent = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Cross-wall Cobalt entity pin onto public skill",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-cross-ent",
                    "payload": {
                        "subscription_id": "sub-r4a01-cross-ent",
                        "skill_id": "crm-fund-mapping",
                        "target_type": "entity",
                        "target_id": "proj:project-cobalt-lme",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["private-credit-deal-team", "fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_cross_ent.status_code == 403, r_cross_ent.text

    # 2. Even a human steward CANNOT create a public_side/firm-all subscription pointing at MNPI entity proj:project-cobalt-lme
    r_stew_cross = await api_client.post(
        "/api/v1/change-sets",
        headers=steward_hdrs,
        json={
            "title": "Steward cross-wall downgrade attempt",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-stew-cross",
                    "payload": {
                        "subscription_id": "sub-r4a01-stew-cross",
                        "skill_id": "crm-fund-mapping",
                        "target_type": "entity",
                        "target_id": "proj:project-cobalt-lme",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_stew_cross.status_code == 403, r_stew_cross.text

    # 3. Cross-wall downgrade targeting private knowledge_item -> 403
    r_cross_ki = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Cross-wall private KI pin onto public skill",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-cross-ki",
                    "payload": {
                        "subscription_id": "sub-r4a01-cross-ki",
                        "skill_id": "crm-fund-mapping",
                        "target_type": "knowledge_item",
                        "target_id": priv_skill["item_id"],
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["private-credit-deal-team", "fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_cross_ki.status_code == 403, r_cross_ki.text

    # 4. Private subscription broadening read_acl_groups beyond target's restricted ACL -> 403
    r_broad_acl = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Broaden read_acl_groups beyond Cobalt target",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-broad-acl",
                    "payload": {
                        "subscription_id": "sub-r4a01-broad-acl",
                        "skill_id": "crm-fund-mapping",
                        "target_type": "entity",
                        "target_id": "proj:project-cobalt-lme",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "private-credit-deal-team"],
                        "write_acl_groups": ["private-credit-deal-team", "fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_broad_acl.status_code == 403, r_broad_acl.text

    # 5. Retargeting an existing public subscription onto a private target while keeping public_side -> 403
    r_seed_pub = await api_client.post(
        "/api/v1/change-sets",
        headers=steward_hdrs,
        json={
            "title": "Seed public subscription for retarget test",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-retarget",
                    "payload": {
                        "subscription_id": "sub-r4a01-retarget",
                        "skill_id": "crm-fund-mapping",
                        "target_type": "entity",
                        "target_id": "veh:alpha-credit-offshore-lp",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_seed_pub.status_code == 201, r_seed_pub.text
    r_retarget = await api_client.post(
        "/api/v1/change-sets",
        headers=steward_hdrs,
        json={
            "title": "Attempt retarget public sub to private entity",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-retarget",
                    "payload": {
                        "target_type": "entity",
                        "target_id": "proj:project-cobalt-lme",
                    },
                }
            ],
        },
    )
    assert r_retarget.status_code == 403, r_retarget.text

    # 6. Public caller proposing subscription to unreadable private target OR private skill -> uniform 404 (zero oracle)
    for oracle_payload in (
        {
            "subscription_id": "sub-r4a01-pub-oracle-ent",
            "skill_id": "crm-fund-mapping",
            "target_type": "entity",
            "target_id": "proj:project-cobalt-lme",
            "wall_side": "public_side",
            "read_acl_groups": ["firm-all"],
            "write_acl_groups": ["fund-stewards"],
        },
        {
            "subscription_id": "sub-r4a01-pub-oracle-ki",
            "skill_id": "crm-fund-mapping",
            "target_type": "knowledge_item",
            "target_id": priv_skill["item_id"],
            "wall_side": "public_side",
            "read_acl_groups": ["firm-all"],
            "write_acl_groups": ["fund-stewards"],
        },
        {
            "subscription_id": "sub-r4a01-pub-oracle-skill",
            "skill_id": priv_skill["slug"],
            "target_type": "entity",
            "target_id": "veh:alpha-credit-offshore-lp",
            "wall_side": "public_side",
            "read_acl_groups": ["firm-all"],
            "write_acl_groups": ["fund-stewards"],
        },
    ):
        r_oracle = await api_client.post(
            "/api/v1/change-sets",
            headers=pub_hdrs,
            json={
                "title": "Public caller cross-wall subscription oracle",
                "items": [{"record_type": "skill_subscription", "op": "upsert", "payload": oracle_payload}],
            },
        )
        assert r_oracle.status_code == 404, f"Expected 404 oracle block, got {r_oracle.status_code}: {r_oracle.text}"
        assert r_oracle.json()["error"]["code"] == "not_found"

    # 7. Positive check: legitimate private_side Cobalt pin with matching ACL still auto-merges cleanly
    r_legit_priv = await api_client.post(
        "/api/v1/change-sets",
        headers=priv_hdrs,
        json={
            "title": "Legitimate private-side Cobalt pin",
            "items": [
                {
                    "record_type": "skill_subscription",
                    "op": "upsert",
                    "record_id": "sub-r4a01-legit-priv",
                    "payload": {
                        "subscription_id": "sub-r4a01-legit-priv",
                        "skill_id": "crm-fund-mapping",
                        "target_type": "entity",
                        "target_id": "proj:project-cobalt-lme",
                        "wall_side": "private_side",
                        "read_acl_groups": ["mnpi-project-cobalt", "compliance-oversight"],
                        "write_acl_groups": ["private-credit-deal-team", "fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_legit_priv.status_code == 201, r_legit_priv.text
    assert r_legit_priv.json()["change_set"]["status"] == "merged"

    # 8. Public analyst sees ZERO leakage of proj:project-cobalt-lme or cobalt-r4a01-priv in subscriptions or context
    r_pub_subs = await api_client.get("/api/v1/skills/crm-fund-mapping/subscriptions", headers=pub_hdrs)
    assert r_pub_subs.status_code == 200
    assert "project-cobalt-lme" not in r_pub_subs.text
    assert "cobalt-r4a01-priv" not in r_pub_subs.text

    r_pub_ctx = await api_client.get("/api/v1/skills/crm-fund-mapping/context", headers=pub_hdrs)
    assert r_pub_ctx.status_code == 200
    assert "project-cobalt-lme" not in r_pub_ctx.text
    assert "cobalt-r4a01-priv" not in r_pub_ctx.text


# ---------------------------------------------------------------------------
# R4A-02: Malformed IPv6 & Invalid Port URLs Return 4xx/ValidationError (Never 500)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r4a02_malformed_ipv6_and_port_urls_return_4xx_never_500(
    api_client: httpx.AsyncClient,
    api_app: Any,
) -> None:
    """Malformed IPv6 URLs and invalid ports raise ValidationError (400/422) everywhere and never crash with HTTP 500."""
    malformed_urls = [
        "http://[invalid/path",
        "http://[invalid?token=MALTOK1",
        "http://[::1]evil/",
        "http://example.com:abc/",
        "http://example.com:99999/",
        "http://example.com:0/",
    ]
    for bad_url in malformed_urls:
        with pytest.raises(ValidationError):
            validate_no_ssrf(bad_url)
        with pytest.raises(ValidationError):
            validate_trace_url(bad_url)
        with pytest.raises(ValidationError) as mcp_exc:
            validate_safe_uri(bad_url, field_name="trace_url")
        assert mcp_exc.value.status_code == 400

    for bad_wh in ("https://[invalid/hook", "https://hooks.example.com:abc/hook", "https://hooks.example.com:99999/hook", "https://hooks.example.com:0/hook"):
        with pytest.raises(ValidationError):
            validate_webhook_target(bad_wh, allowlisted_hosts=["hooks.example.com"])

    # Best-effort scrubbers never crash on malformed IPv6 URLs and still strip secrets & userinfo
    malformed_with_secret = "http://user:SUPERPASS@[invalid?ok=1&token=MALTOK1#access_token=MALTOK2"
    assert "SUPERPASS" not in (strip_uri_userinfo(malformed_with_secret) or "")
    for fn in (policy_sanitize_uri_secrets, scrub_trace_url, mcp_sanitize_uri_secrets):
        out = fn(malformed_with_secret)
        assert out is not None
        assert "MALTOK1" not in out, f"{fn.__name__} leaked query secret in {out!r}"
        assert "MALTOK2" not in out, f"{fn.__name__} leaked fragment secret in {out!r}"
        assert "SUPERPASS" not in out, f"{fn.__name__} leaked userinfo in {out!r}"

    # REST POST /api/v1/knowledge/nuggets -> clean 400/422 (ZERO HTTP 500)
    pub_hdrs = auth_headers("user:public-analyst")
    for bad_url in malformed_urls:
        r_nug = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "title": "Malformed URL probe",
                "trace_url": bad_url,
                "snippet_excerpt": "Check malformed URL handling",
                "suggested_fix": "Must return 400/422 not 500",
                "auto_propose": False,
            },
        )
        assert r_nug.status_code in (400, 422), f"POST /nuggets returned {r_nug.status_code} for {bad_url!r}: {r_nug.text}"

    # REST POST /api/v1/claims -> clean 400/422 (ZERO HTTP 500)
    for bad_url in malformed_urls:
        r_clm = await api_client.post(
            "/api/v1/claims",
            headers=pub_hdrs,
            json={
                "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                "predicate": "r4a02_malformed_url_probe",
                "object_value": "probe",
                "epistemic_status": "unverified_observation",
                "evidence_uri": bad_url,
            },
        )
        assert r_clm.status_code in (400, 422), f"POST /claims returned {r_clm.status_code} for {bad_url!r}: {r_clm.text}"

    # FastMCP flag_knowledge_gap -> structured ValidationError (never raw uncaught ValueError)
    from context_mcp.primitives import tool_flag_knowledge_gap

    pub_principal = build_principal("user:public-analyst")
    with pytest.raises(ValidationError) as direct_mcp_exc:
        await tool_flag_knowledge_gap(
            api_app.state.runtime.mcp_runtime,
            pub_principal,
            subject_key_or_topic="veh:alpha-credit-offshore-lp",
            kind="correction",
            description="Malformed IPv6 trace_url probe",
            trace_url="http://[invalid/path",
        )
    assert direct_mcp_exc.value.code == "ssrf_blocked"
    assert direct_mcp_exc.value.status_code == 400

    with as_mcp_principal(pub_principal):
        async with Client(api_app.state.primitive_mcp) as client:
            with pytest.raises(Exception) as tool_exc:
                await client.call_tool(
                    "flag_knowledge_gap",
                    {
                        "subject_key_or_topic": "veh:alpha-credit-offshore-lp",
                        "kind": "correction",
                        "description": "Malformed IPv6 trace_url probe",
                        "trace_url": "http://[invalid/path",
                    },
                )
            assert "malformed uri in trace_url" in str(tool_exc.value).lower(), f"Unexpected MCP error: {tool_exc.value}"


# ---------------------------------------------------------------------------
# R4A-03: Single-Encoded URI Secret Scrubbing & validate_webhook_target Scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r4a03_single_encoded_uri_secret_scrubbing_and_webhook_target_scrubbing(
    api_client: httpx.AsyncClient,
) -> None:
    """Single-encoded %3D/%3B/%26 matrix/fragment secrets, ?Bearer%20/?token%3A/?jwt: queries, and webhook target secrets/userinfo are scrubbed everywhere."""
    cases = [
        ("https://smith.langchain.com/r/1#access_token%3DR4SEC1", "R4SEC1", "https://smith.langchain.com/r/1"),
        ("https://smith.langchain.com/r/1#/callback;token%3DR4SEC2", "R4SEC2", "#/callback"),
        ("https://smith.langchain.com/r/2;token%3DR4SEC3", "R4SEC3", "https://smith.langchain.com/r/2"),
        ("https://smith.langchain.com/r;token%3DR4SEC4/trace", "R4SEC4", "/r/trace"),
        ("https://smith.langchain.com/r/3;ok=1%3Btoken=R4SEC5", "R4SEC5", ";ok=1"),
        ("https://smith.langchain.com/r;ok=1%3Btoken=R4SEC6/trace", "R4SEC6", "/r;ok=1/trace"),
        ("https://smith.langchain.com/r/4#ok=1%3Btoken%3DR4SEC7", "R4SEC7", "#ok=1"),
        ("https://smith.langchain.com/r/5#ok=1%26access_token%3DR4SEC8", "R4SEC8", "#ok=1"),
        ("https://smith.langchain.com/r/6?ok=1&Bearer%20R4SEC9", "R4SEC9", "ok=1"),
        ("https://smith.langchain.com/r/7?token%3AR4SEC10", "R4SEC10", "https://smith.langchain.com/r/7"),
        ("https://smith.langchain.com/r/8?ok=1&jwt:R4SEC11", "R4SEC11", "ok=1"),
    ]
    for raw_url, secret, expected_keep in cases:
        for fn in (policy_sanitize_uri_secrets, scrub_trace_url, mcp_sanitize_uri_secrets):
            out = fn(raw_url)
            assert out is not None
            assert secret not in out, f"{fn.__name__} leaked {secret} in {out!r}"
            assert expected_keep in out, f"{fn.__name__} lost benign part {expected_keep!r} in {out!r}"

    # Benign URLs remain intact
    benign = "https://smith.langchain.com/r/1;version=2;region=us?filter=service:api;env=prod#/callback?tab=overview"
    for fn in (policy_sanitize_uri_secrets, scrub_trace_url, mcp_sanitize_uri_secrets):
        out = fn(benign)
        assert out is not None
        assert "version=2;region=us" in out
        assert "service" in out and "prod" in out
        assert "#/callback?tab=overview" in out

    # OTLP endpoint scrubbing
    for raw_otlp, secret in (
        ("https://otel.example.com/v1/traces;token%3DOTLP2", "OTLP2"),
        ("https://otel.example.com/v1/traces;ok=1%3Btoken=OTLP3", "OTLP3"),
        ("https://otel.example.com/v1/traces?ok=1&Bearer%20OTLP6", "OTLP6"),
    ):
        cleaned_otlp = ct.validate_otlp_endpoint(raw_otlp)
        assert cleaned_otlp is not None
        assert secret not in cleaned_otlp, f"validate_otlp_endpoint leaked {secret} in {cleaned_otlp!r}"

    # validate_webhook_target strips query/fragment secrets AND embedded userinfo while honoring allowlist
    wh_clean = validate_webhook_target(
        "https://hooks.example.com/hook?token=WHSEC1&ok=1#access_token=WHSEC2",
        allowlisted_hosts=["hooks.example.com"],
    )
    assert wh_clean == "https://hooks.example.com/hook?ok=1"
    assert "WHSEC1" not in wh_clean and "WHSEC2" not in wh_clean

    wh_nouser = validate_webhook_target(
        "https://admin:SUPERPASS@hooks.example.com/hook;api_key%3DWHSEC3",
        allowlisted_hosts=["hooks.example.com"],
    )
    assert wh_nouser == "https://hooks.example.com/hook"
    assert "SUPERPASS" not in wh_nouser and "WHSEC3" not in wh_nouser

    # End-to-end REST nugget persistence scrubs all single-encoded variants
    pub_hdrs = auth_headers("user:public-analyst")
    for label, url, secret in (
        ("frag_pct3d", "https://smith.langchain.com/r/1#access_token%3DREST3D1", "REST3D1"),
        ("matrix_pct3d", "https://smith.langchain.com/r/2;token%3DREST3D2", "REST3D2"),
        ("matrix_pct3b", "https://smith.langchain.com/r/3;ok=1%3Btoken=REST3B3", "REST3B3"),
        ("query_bearer", "https://smith.langchain.com/r/4?ok=1&Bearer%20RESTB4", "RESTB4"),
    ):
        r_nug = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "correction",
                "title": f"R4A-03 {label}",
                "trace_url": url,
                "snippet_excerpt": "Check single-encoded secret scrubbing",
                "suggested_fix": "Verify zero secrets persisted",
                "auto_propose": False,
            },
        )
        assert r_nug.status_code == 201, r_nug.text
        stored_url = r_nug.json()["nugget"]["trace_url"]
        assert secret not in stored_url, f"REST persisted {secret} in {stored_url!r}"


# ---------------------------------------------------------------------------
# R4A-04: Peer Steward triage(approve) on Steward-Authored Untargeted Nugget With Custom write_acl_groups
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tier5_r4a04_peer_steward_triage_approve_steward_untargeted_nugget_with_custom_write_acl(
    api_client: httpx.AsyncClient,
) -> None:
    """Peer steward triage(approve) succeeds on steward-authored untargeted nuggets with custom write_acl_groups without weakening dual-control or R3A-01."""
    steward_hdrs = auth_headers("user:fund-steward")
    peer_hdrs = auth_headers("user:overage-director", groups_overage=True)
    pm_hdrs = auth_headers("user:pm-credit")

    # 1. Human steward creates untargeted ingested nugget with custom write_acl_groups -> 201
    r_create = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "workflow_pattern",
            "title": "Custom write ACL untargeted guidance",
            "snippet_excerpt": "Observed custom team stewardship workflow",
            "suggested_fix": "Assign investment-team and fund-stewards write ACL on new domain guidance.",
            "write_acl_groups": ["investment-team", "fund-stewards"],
            "auto_propose": False,
        },
    )
    assert r_create.status_code == 201, r_create.text
    nugget = r_create.json()["nugget"]
    nugget_id = nugget["nugget_id"]
    assert nugget["status"] == "ingested"
    assert nugget["write_acl_groups"] == ["investment-team", "fund-stewards"]

    # 2. Dual-control: submitter cannot self-approve -> 403
    r_self = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nugget_id}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Self-approval attempt"},
    )
    assert r_self.status_code == 403, r_self.text

    # 3. Non-steward member of investment-team cannot triage approve -> 403
    r_pm = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nugget_id}/triage",
        headers=pm_hdrs,
        json={"action": "approve", "comment": "Non-steward triage attempt"},
    )
    assert r_pm.status_code == 403, r_pm.text

    # 4. Peer steward approves via triage -> 200, status="ratified", ChangeSet merged with custom write_acl_groups preserved!
    r_peer = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nugget_id}/triage",
        headers=peer_hdrs,
        json={"action": "approve", "comment": "Peer steward ratification"},
    )
    assert r_peer.status_code == 200, r_peer.text
    peer_body = r_peer.json()
    assert peer_body["nugget"]["status"] == "ratified"
    assert peer_body["change_set"] is not None
    assert peer_body["change_set"]["status"] == "merged"
    created_item = peer_body["change_set"]["items"][0]["after"]
    assert created_item["write_acl_groups"] == ["investment-team", "fund-stewards"]
    # Synthetic proposer never held steward_groups beyond fund-stewards
    assert peer_body["change_set"]["items"][0]["steward_groups"] == ["fund-stewards"]

    # 5. Confirm non-steward STILL cannot create a new knowledge_item with custom write_acl_groups directly via REST (R3A-01 intact)
    r_r3a01 = await api_client.post(
        "/api/v1/change-sets",
        headers=pm_hdrs,
        json={
            "title": "Non-steward custom write_acl via REST",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": "kf:r4a04-rogue-ki",
                    "payload": {
                        "item_id": "kf:r4a04-rogue-ki",
                        "knowledge_kind": "domain_knowledge",
                        "display_name": "Rogue KI",
                        "slug": "r4a04-rogue-ki",
                        "source_path": "knowledge/domain_knowledge/r4a04-rogue-ki.md",
                        "body_markdown": "# Rogue\n",
                        "wall_side": "public_side",
                        "read_acl_groups": ["firm-all"],
                        "write_acl_groups": ["investment-team", "fund-stewards"],
                    },
                }
            ],
        },
    )
    assert r_r3a01.status_code == 403, r_r3a01.text



