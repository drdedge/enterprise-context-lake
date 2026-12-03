"""Tier 2 E2E Boundaries, Corner Cases & Adversarial Security Tests.

Enforces ADR-003 MNPI zero existence leakage, wall-downgrade prevention, private
skill bundle/discovery isolation, SSRF & secret query param scrubbing, OTLP endpoint
security & header masking, fail-closed WallSideExportFilter, RBAC/wall-clearance/
self-approval/revocation, input validation boundaries, and fail-closed
`subscriptions/listen` gate.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.skills import SkillsClientExtension
from mcp.shared.exceptions import MCPError

from ._helpers import (
    DEFAULT_PRIVATE_SKILL_BODY_CANARY,
    IsolatedOtelCapture,
    as_mcp_principal,
    assert_pointer_only_events,
    auth_headers,
    build_principal,
    public_steward_jwt_headers,
    seed_private_skill,
    span_blob,
)


# ---------------------------------------------------------------------------
# ADR-003 MNPI Zero Existence Leakage & Wall-Downgrade Prevention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mnpi_zero_existence_leakage_and_post_acl_counts(
    api_client: httpx.AsyncClient,
) -> None:
    """Private nuggets on Cobalt and Solis return uniform 404 to unauthorized callers and never inflate counts."""
    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")
    overage_hdrs = auth_headers("user:overage-director", groups_overage=True)

    # Record baseline public list count before seeding private nuggets
    r_base_pub = await api_client.get("/api/v1/knowledge/nuggets", headers=pub_hdrs)
    assert r_base_pub.status_code == 200, r_base_pub.text
    baseline_pub = r_base_pub.json()
    baseline_total = baseline_pub["total"]
    baseline_counts = dict(baseline_pub["counts_by_status"])

    # 1. Private-side Cobalt nugget submitted by user:private-deal-team
    cobalt_canary = "CANARY_NUGGET_MNPI_COBALT_8841"
    r_cob = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "title": "Project Cobalt LME covenant nuance",
            "trace_id": "tr-mnpi-cobalt-001",
            "source_platform": "langsmith",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": f"Private deal note: {cobalt_canary}",
            "suggested_fix": f"Update Cobalt covenant carve-out ({cobalt_canary}).",
            "auto_propose": True,
        },
    )
    assert r_cob.status_code == 201, r_cob.text
    cob_body = r_cob.json()
    cob_nid = cob_body["nugget"]["nugget_id"]
    cob_cid = cob_body["change_id"]
    assert cob_cid is not None, "Expected auto_propose=True to create a ChangeSet"
    assert cob_body["nugget"]["wall_side"] == "private_side"

    # Public analyst gets uniform 404 on GET, /propose, and linked ChangeSet (matching nonexistent ID)
    fake_nid = "nug-does-not-exist-0000"
    r_fake = await api_client.get(f"/api/v1/knowledge/nuggets/{fake_nid}", headers=pub_hdrs)
    r_priv_get = await api_client.get(f"/api/v1/knowledge/nuggets/{cob_nid}", headers=pub_hdrs)
    assert r_fake.status_code == 404
    assert r_priv_get.status_code == 404
    assert r_fake.json()["error"]["code"] == r_priv_get.json()["error"]["code"] == "not_found"
    assert cobalt_canary not in r_priv_get.text

    r_priv_prop = await api_client.post(f"/api/v1/knowledge/nuggets/{cob_nid}/propose", headers=pub_hdrs)
    assert r_priv_prop.status_code == 404
    assert r_priv_prop.json()["error"]["code"] == "not_found"
    assert cobalt_canary not in r_priv_prop.text

    # Compare /triage on private nugget vs nonexistent nugget for non-steward public caller (zero oracle)
    r_fake_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{fake_nid}/triage",
        headers=pub_hdrs,
        json={"action": "approve", "comment": "unauthorized"},
    )
    r_priv_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{cob_nid}/triage",
        headers=pub_hdrs,
        json={"action": "approve", "comment": "unauthorized"},
    )
    assert r_priv_triage.status_code == r_fake_triage.status_code
    assert r_priv_triage.json()["error"]["code"] == r_fake_triage.json()["error"]["code"]
    assert cobalt_canary not in r_priv_triage.text

    r_priv_cs = await api_client.get(f"/api/v1/change-sets/{cob_cid}", headers=pub_hdrs)
    assert r_priv_cs.status_code == 404
    assert r_priv_cs.json()["error"]["code"] == "not_found"
    assert cobalt_canary not in r_priv_cs.text

    # Public analyst polling SEP-3415 lake.proposal.created must NOT see private cob_cid or canary
    r_pub_poll = await api_client.post(
        "/api/v1/events/poll",
        headers=pub_hdrs,
        json={"name": "lake.proposal.created", "arguments": {}, "limit": 100},
    )
    assert r_pub_poll.status_code == 200, r_pub_poll.text
    pub_poll_events = r_pub_poll.json()["events"]
    assert cob_cid not in {ev.get("data", {}).get("change_id") for ev in pub_poll_events}
    assert_pointer_only_events(pub_poll_events, [cobalt_canary])

    # Public list omits private nugget AND total / counts_by_status strictly exclude it
    r_after_pub = await api_client.get("/api/v1/knowledge/nuggets", headers=pub_hdrs)
    assert r_after_pub.status_code == 200, r_after_pub.text
    after_pub = r_after_pub.json()
    assert after_pub["total"] == baseline_total
    assert after_pub["counts_by_status"] == baseline_counts
    assert cobalt_canary not in json.dumps(after_pub)
    assert cob_nid not in {n["nugget_id"] for n in after_pub["nuggets"]}

    # 2. Solis Medtech private nugget: user:fund-steward lacks private-credit-deal-team -> 404;
    #    user:overage-director has private-credit-deal-team -> 200!
    r_base_steward = await api_client.get("/api/v1/knowledge/nuggets", headers=steward_hdrs)
    assert r_base_steward.status_code == 200, r_base_steward.text
    steward_base = r_base_steward.json()
    steward_base_total = steward_base["total"]
    steward_base_counts = dict(steward_base["counts_by_status"])

    solis_canary = "CANARY_NUGGET_MNPI_SOLIS_7723"
    r_sol = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "title": "Solis TLB pricing nuance",
            "trace_id": "tr-mnpi-solis-001",
            "source_platform": "langfuse",
            "entity_key": "issuer:solis-medtech",
            "snippet_excerpt": f"Solis pricing sheet: {solis_canary}",
            "suggested_fix": f"Confirm Solis spread floor ({solis_canary}).",
            "auto_propose": False,
        },
    )
    assert r_sol.status_code == 201, r_sol.text
    sol_nid = r_sol.json()["nugget"]["nugget_id"]

    # Steward list total & counts_by_status strictly exclude Solis nugget
    r_after_steward = await api_client.get("/api/v1/knowledge/nuggets", headers=steward_hdrs)
    assert r_after_steward.status_code == 200, r_after_steward.text
    steward_after = r_after_steward.json()
    assert steward_after["total"] == steward_base_total
    assert steward_after["counts_by_status"] == steward_base_counts
    assert sol_nid not in {n["nugget_id"] for n in steward_after["nuggets"]}
    assert solis_canary not in json.dumps(steward_after)

    # Steward (who passes steward RBAC) gets exact 404 on GET, /propose, AND /triage for Solis
    r_sol_steward = await api_client.get(f"/api/v1/knowledge/nuggets/{sol_nid}", headers=steward_hdrs)
    assert r_sol_steward.status_code == 404
    assert r_sol_steward.json()["error"]["code"] == "not_found"
    assert solis_canary not in r_sol_steward.text

    r_sol_steward_prop = await api_client.post(
        f"/api/v1/knowledge/nuggets/{sol_nid}/propose",
        headers=steward_hdrs,
    )
    assert r_sol_steward_prop.status_code == 404
    assert r_sol_steward_prop.json()["error"]["code"] == "not_found"
    assert solis_canary not in r_sol_steward_prop.text

    r_sol_steward_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{sol_nid}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "steward without solis ACL"},
    )
    assert r_sol_steward_triage.status_code == 404
    assert r_sol_steward_triage.json()["error"]["code"] == "not_found"
    assert solis_canary not in r_sol_steward_triage.text

    r_sol_overage = await api_client.get(f"/api/v1/knowledge/nuggets/{sol_nid}", headers=overage_hdrs)
    assert r_sol_overage.status_code == 200, r_sol_overage.text
    assert solis_canary in r_sol_overage.text


@pytest.mark.asyncio
async def test_no_wall_downgrade_and_public_target_existence_hiding(
    api_client: httpx.AsyncClient,
) -> None:
    """Cannot downgrade a private target's wall_side or broaden read ACL; public caller gets 404."""
    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")

    priv_skill = await seed_private_skill(api_client)

    r_base_pub = await api_client.get("/api/v1/knowledge/nuggets", headers=pub_hdrs)
    assert r_base_pub.status_code == 200, r_base_pub.text
    base_pub_total = r_base_pub.json()["total"]
    base_pub_counts = dict(r_base_pub.json()["counts_by_status"])

    # 1a. Private deal team trying to downgrade wall_side="public_side" on private entity -> exact 403
    r_down_ent = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "wall_side": "public_side",
            "snippet_excerpt": "Attempting wall downgrade on Cobalt.",
            "suggested_fix": "Should never persist as public_side.",
            "auto_propose": False,
        },
    )
    assert r_down_ent.status_code == 403, f"Expected 403 on entity wall downgrade: {r_down_ent.text}"

    # 1b. Private deal team trying to downgrade wall_side="public_side" on private skill -> exact 403
    r_down_skill = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "skill_id": priv_skill["slug"],
            "wall_side": "public_side",
            "snippet_excerpt": "Attempting wall downgrade on private skill.",
            "suggested_fix": "Should never persist as public_side.",
            "auto_propose": False,
        },
    )
    assert r_down_skill.status_code == 403, f"Expected 403 on skill wall downgrade: {r_down_skill.text}"

    # 1c. Private deal team trying to downgrade wall_side="public_side" on private knowledge_item_id -> exact 403
    r_down_ki = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "knowledge_item_id": priv_skill["item_id"],
            "wall_side": "public_side",
            "snippet_excerpt": "Attempting wall downgrade on private knowledge_item_id.",
            "suggested_fix": "Should never persist as public_side.",
            "auto_propose": False,
        },
    )
    assert r_down_ki.status_code == 403, f"Expected 403 on knowledge_item_id wall downgrade: {r_down_ki.text}"

    # 1d. Broadening read_acl_groups=["firm-all"] on private entity / private knowledge_item_id -> exact 403
    r_broad_ent = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "read_acl_groups": ["firm-all"],
            "snippet_excerpt": "Attempting ACL broadening to firm-all on Cobalt.",
            "suggested_fix": "Should never broaden target read_acl_groups.",
            "auto_propose": False,
        },
    )
    assert r_broad_ent.status_code == 403, f"Expected 403 on entity read_acl_groups broadening: {r_broad_ent.text}"

    r_broad_ki = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "correction",
            "knowledge_item_id": priv_skill["item_id"],
            "read_acl_groups": ["firm-all"],
            "snippet_excerpt": "Attempting ACL broadening to firm-all on private skill item.",
            "suggested_fix": "Should never broaden target read_acl_groups.",
            "auto_propose": False,
        },
    )
    assert r_broad_ki.status_code == 403, f"Expected 403 on knowledge_item_id read_acl_groups broadening: {r_broad_ki.text}"

    # 2. Public caller targeting private entity or private skill -> 404 (zero existence leakage)
    r_pub_ent = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": "Probing existence of Cobalt.",
            "suggested_fix": "Probe.",
            "auto_propose": False,
        },
    )
    assert r_pub_ent.status_code == 404, r_pub_ent.text

    r_pub_skill = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "skill_id": priv_skill["slug"],
            "snippet_excerpt": "Probing existence of private skill.",
            "suggested_fix": "Probe.",
            "auto_propose": False,
        },
    )
    assert r_pub_skill.status_code == 404, r_pub_skill.text

    # 3. Verify public analyst list total & counts_by_status remain strictly unchanged
    r_after_pub = await api_client.get("/api/v1/knowledge/nuggets", headers=pub_hdrs)
    assert r_after_pub.status_code == 200, r_after_pub.text
    assert r_after_pub.json()["total"] == base_pub_total
    assert r_after_pub.json()["counts_by_status"] == base_pub_counts


@pytest.mark.asyncio
async def test_private_skill_bundle_and_discovery_isolation(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Private skill bundle returns uniform 404 to public analyst, 200 to authorized callers, and never appears in discovery."""
    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")

    priv = await seed_private_skill(api_client, slug="cobalt-private-ops")
    slug = priv["slug"]

    # Public analyst gets uniform 404 matching nonexistent skill slug for both JSON and ZIP bundles
    for fmt in ("json", "zip"):
        r_pub = await api_client.get(
            f"/api/v1/skills/{slug}/bundle",
            headers=pub_hdrs,
            params={"format": fmt},
        )
        r_missing = await api_client.get(
            "/api/v1/skills/does-not-exist-bundle-000/bundle",
            headers=pub_hdrs,
            params={"format": fmt},
        )
        assert r_pub.status_code == 404, f"Private skill leaked on format={fmt}: {r_pub.status_code}"
        assert r_missing.status_code == 404
        assert r_pub.json()["error"]["code"] == r_missing.json()["error"]["code"] == "not_found"
        for forbidden in (
            DEFAULT_PRIVATE_SKILL_BODY_CANARY,
            "Restricted MNPI",
            "private_side",
            "mnpi-project-cobalt",
        ):
            assert forbidden not in r_pub.text, f"Private bundle 404 leaked {forbidden!r}"

    # Authorized private deal team and steward get 200
    for hdrs in (deal_hdrs, steward_hdrs):
        r_ok = await api_client.get(
            f"/api/v1/skills/{slug}/bundle",
            headers=hdrs,
            params={"format": "json"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["skill_id"] == slug
        assert r_ok.json()["wall_side"] == "private_side"

    # Never appears in /llms.txt, /agents, or public FastMCP list_skills()
    llms = await api_client.get("/llms.txt")
    assert llms.status_code == 200
    assert slug not in llms.text

    agents = await api_client.get("/agents")
    assert agents.status_code == 200
    assert slug not in {s["skill_id"] for s in agents.json()["skills"]}

    pub_principal = build_principal("user:public-analyst")
    with as_mcp_principal(pub_principal):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            pub_uris = {e.uri for e in await client.list_skills()}
            assert f"skill://{slug}/SKILL.md" not in pub_uris


# ---------------------------------------------------------------------------
# SSRF Blocking & Secret Query Parameter Stripping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://127.0.0.1:8080/admin",
        "http://localhost/admin",
        "http://[::1]/admin",
        "http://0.0.0.0/",
        "http://10.0.0.1/secret",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://example.com/a",
        "s3://bucket/key",
    ],
)
async def test_trace_url_ssrf_blocked_on_rest_and_mcp(
    api_app: Any,
    api_client: httpx.AsyncClient,
    bad_url: str,
) -> None:
    """Block SSRF and disallowed schemes on trace_url for both REST and MCP flag_knowledge_gap."""
    analyst_hdrs = auth_headers("user:public-analyst")

    r_rest = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "correction",
            "trace_url": bad_url,
            "skill_id": "crm-fund-mapping",
            "snippet_excerpt": "SSRF test snippet",
            "suggested_fix": "SSRF test fix",
            "auto_propose": False,
        },
    )
    assert r_rest.status_code in (400, 422), (
        f"Expected 400/422 for SSRF trace_url {bad_url!r}, got {r_rest.status_code}: {r_rest.text}"
    )

    analyst = build_principal("user:public-analyst")
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp) as client:
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool(
                    "flag_knowledge_gap",
                    {
                        "subject_key_or_topic": "crm-fund-mapping",
                        "kind": "correction",
                        "description": "SSRF probe",
                        "trace_url": bad_url,
                        "skill_id": "crm-fund-mapping",
                        "snippet_excerpt": "SSRF probe",
                        "suggested_fix": "Block me",
                        "auto_propose": False,
                    },
                )
    err_msg = str(exc_info.value).lower()
    assert any(
        kw in err_msg
        for kw in (
            "ssrf",
            "blocked",
            "scheme",
            "http",
            "uri",
            "url",
            "host",
            "private",
            "loopback",
            "local",
            "non-public",
            "disallowed",
            "invalid",
            "unsafe",
        )
    ), f"Unexpected MCP ToolError reason for SSRF URL {bad_url!r}: {exc_info.value!r}"


@pytest.mark.asyncio
async def test_trace_url_secret_query_params_stripped(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Secret query parameters on trace_url are stripped cleanly on both REST and MCP while preserving safe params."""
    analyst_hdrs = auth_headers("user:public-analyst")
    dirty_url = (
        "https://smith.langchain.com/o/org/projects/p/proj/r/tr_99"
        "?token=SECRET_TOK&api_key=SECRET_KEY&sig=SECRET_SIG&x-amz-signature=AWS_SIG&view=trace"
    )
    r = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "nuance",
            "trace_id": "tr_99",
            "trace_url": dirty_url,
            "source_platform": "langsmith",
            "skill_id": "crm-fund-mapping",
            "snippet_excerpt": "Trace link contained signed query secrets.",
            "suggested_fix": "Verify URL secret scrubbing.",
            "auto_propose": False,
        },
    )
    assert r.status_code == 201, r.text
    body_text = r.text
    for secret in ("SECRET_TOK", "SECRET_KEY", "SECRET_SIG", "AWS_SIG"):
        assert secret not in body_text, f"Secret {secret} leaked in POST response"

    nugget = r.json()["nugget"]
    assert "view=trace" in nugget["trace_url"]

    # Confirm persisted record is equally scrubbed
    r_get = await api_client.get(
        f"/api/v1/knowledge/nuggets/{nugget['nugget_id']}",
        headers=analyst_hdrs,
    )
    assert r_get.status_code == 200, r_get.text
    for secret in ("SECRET_TOK", "SECRET_KEY", "SECRET_SIG", "AWS_SIG"):
        assert secret not in r_get.text
    assert "view=trace" in r_get.json()["nugget"]["trace_url"]

    # Also verify MCP flag_knowledge_gap strips secrets from tool output AND persisted REST GET
    mcp_dirty_url = (
        "https://cloud.langfuse.com/project/ops/traces/tr_mcp_99"
        "?token=MCP_SECRET_TOK&api_key=MCP_SECRET_KEY&sig=MCP_SECRET_SIG&x-amz-signature=MCP_AWS_SIG&view=trace"
    )
    analyst = build_principal("user:public-analyst")
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp) as client:
            mcp_res = await client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "crm-fund-mapping",
                    "kind": "nuance",
                    "description": "MCP trace secret scrub check",
                    "trace_id": "tr_mcp_99",
                    "trace_url": mcp_dirty_url,
                    "source_platform": "langfuse",
                    "skill_id": "crm-fund-mapping",
                    "snippet_excerpt": "MCP trace link contained signed query secrets.",
                    "suggested_fix": "Verify MCP URL secret scrubbing.",
                    "auto_propose": False,
                },
            )
    mcp_out = mcp_res.structured_content
    assert mcp_out is not None
    mcp_blob = json.dumps(mcp_out, default=str)
    for secret in ("MCP_SECRET_TOK", "MCP_SECRET_KEY", "MCP_SECRET_SIG", "MCP_AWS_SIG"):
        assert secret not in mcp_blob, f"Secret {secret} leaked in MCP flag_knowledge_gap return"
    assert "view=trace" in mcp_out["nugget"]["trace_url"]

    r_mcp_get = await api_client.get(
        f"/api/v1/knowledge/nuggets/{mcp_out['nugget_id']}",
        headers=analyst_hdrs,
    )
    assert r_mcp_get.status_code == 200, r_mcp_get.text
    for secret in ("MCP_SECRET_TOK", "MCP_SECRET_KEY", "MCP_SECRET_SIG", "MCP_AWS_SIG"):
        assert secret not in r_mcp_get.text
    assert "view=trace" in r_mcp_get.json()["nugget"]["trace_url"]


# ---------------------------------------------------------------------------
# OTLP Endpoint Security, Header Masking & Fail-Closed WallSideExportFilter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "file:///etc/passwd",
        "ftp://bad.example.com/v1/traces",
        "javascript:alert(1)",
        "http://169.254.169.254/v1/traces",
        "http://metadata.google.internal/v1/traces",
    ],
)
async def test_curator_otlp_endpoint_rejects_disallowed_schemes_and_metadata(
    api_client: httpx.AsyncClient,
    bad_endpoint: str,
) -> None:
    """PUT /api/v1/curator/config rejects non-http/https schemes and cloud metadata hosts."""
    steward_hdrs = auth_headers("user:fund-steward")
    r = await api_client.put(
        "/api/v1/curator/config",
        headers=steward_hdrs,
        json={
            "otlp": {
                "enabled": False,
                "otlp_endpoint": bad_endpoint,
                "service_name": "test-bad-otlp",
                "allow_content": False,
            }
        },
    )
    assert r.status_code in (400, 422), (
        f"Expected 400/422 for bad otlp_endpoint {bad_endpoint!r}, got {r.status_code}: {r.text}"
    )


@pytest.mark.asyncio
async def test_curator_otlp_header_masking_and_query_secret_stripping(
    api_client: httpx.AsyncClient,
) -> None:
    """Secret OTLP headers are masked as '***' and query secrets stripped from otlp_endpoint on GET."""
    steward_hdrs = auth_headers("user:fund-steward")
    try:
        r_put = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={
                "otlp": {
                    "enabled": False,
                    "otlp_endpoint": "https://otel.example.com/v1/traces?api_key=OTLP_QUERY_SECRET&env=prod",
                    "service_name": "meridian-masked-test",
                    "allow_content": False,
                    "headers": {
                        "Authorization": "Bearer super-secret-otlp-token",
                        "X-API-Key": "top-secret-key",
                    },
                }
            },
        )
        assert r_put.status_code == 200, r_put.text
        for secret in ("super-secret-otlp-token", "top-secret-key", "OTLP_QUERY_SECRET"):
            assert secret not in r_put.text

        r_get = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
        assert r_get.status_code == 200, r_get.text
        for secret in ("super-secret-otlp-token", "top-secret-key", "OTLP_QUERY_SECRET"):
            assert secret not in r_get.text

        otlp = r_get.json()["config"]["otlp"]
        assert otlp["headers"]["Authorization"] == "***"
        assert otlp["headers"]["X-API-Key"] == "***"
        assert "env=prod" in (otlp["otlp_endpoint"] or "")
    finally:
        await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"enabled": False, "otlp": {"enabled": False, "headers": {}}},
        )


@pytest.mark.asyncio
async def test_wall_side_export_filter_fail_closed_and_content_scrubbing(
    isolated_otel_capture: IsolatedOtelCapture,
    api_client: httpx.AsyncClient,
) -> None:
    """Verify WallSideExportFilter drops restricted/unmarked/revoked spans, scrubs content, and protects curator.run."""
    from context_core import tracing as ct

    # 1. Fail-closed drops for private_side, above_the_wall, unmarked, and revoked spans
    for label, wall, revoked in (
        ("private_span", "private_side", False),
        ("above_wall_span", "above_the_wall", False),
        ("revoked_span", "public_side", True),
    ):
        with ct.traced(label) as span:
            ct.mark_trace_wall_side(wall, revoked=revoked)
            span.set_attribute("gen_ai.prompt", f"CANARY_{label}")

    # Unmarked span (no mark_trace_wall_side call)
    with ct.traced("unmarked_span") as span:
        span.set_attribute("gen_ai.prompt", "CANARY_UNMARKED")

    assert isolated_otel_capture.exported.get_finished_spans() == ()
    assert isolated_otel_capture.wall_filter.dropped_traces == 4

    # 2. Public span exports metadata with ALL CONTENT_ATTRIBUTE_PREFIXES & events scrubbed when allow_content=False
    isolated_otel_capture.clear()
    prefix_canaries: list[str] = []
    with ct.traced("public_metadata_span") as span:
        ct.mark_trace_wall_side("public_side")
        span.set_attribute("context.receipt_id", "rcpt-tier2-pub")
        for idx, prefix in enumerate(ct.CONTENT_ATTRIBUTE_PREFIXES):
            canary = f"SENSITIVE_CONTENT_CANARY_{idx:02d}_{prefix.replace('.', '_')}"
            span.set_attribute(prefix, canary)
            prefix_canaries.append(canary)
        span.add_event("raw_event", {"payload": "SENSITIVE_EVENT_DATA"})

    exported_spans = isolated_otel_capture.exported.get_finished_spans()
    assert len(exported_spans) == 1
    attrs = dict(exported_spans[0].attributes or {})
    assert attrs.get("context.receipt_id") == "rcpt-tier2-pub"
    assert attrs.get("context.wall_side") == "public_side"
    assert exported_spans[0].events == ()
    blob = span_blob(isolated_otel_capture.exported)
    assert "SENSITIVE_EVENT_DATA" not in blob
    for canary in prefix_canaries:
        assert canary not in blob, f"Content canary {canary!r} leaked when allow_content=False"
    for key in attrs:
        assert not any(key.startswith(p) for p in ct.CONTENT_ATTRIBUTE_PREFIXES), (
            f"Content attribute {key!r} leaked when allow_content=False"
        )

    # 2b. Sticky mixed-trace drop: public_side root -> private_side child -> public_side resume -> entire trace dropped
    isolated_otel_capture.clear()
    with ct.traced("mixed_root_public") as root_span:
        ct.mark_trace_wall_side("public_side")
        root_span.set_attribute("context.receipt_id", "rcpt-mixed-sticky")
        with ct.traced("mixed_child_private") as child_span:
            ct.mark_trace_wall_side("private_side")
            child_span.set_attribute("gen_ai.prompt", "STICKY_MIXED_PRIVATE_CANARY")
        # Attempting to re-mark public_side after private_side MUST NOT un-taint trace
        ct.mark_trace_wall_side("public_side")

    assert isolated_otel_capture.exported.get_finished_spans() == (), (
        "Sticky mixed trace (public -> private -> public) must be dropped fail-closed"
    )
    assert isolated_otel_capture.wall_filter.dropped_traces >= 1

    # 3. allow_content=True preserves public_side content but STILL drops private_side, above_the_wall, unmarked & revoked
    isolated_otel_capture.set_allow_content(True)
    with ct.traced("public_with_content") as span:
        ct.mark_trace_wall_side("public_side")
        span.set_attribute("gen_ai.prompt", "ALLOWED_PUBLIC_PROMPT")

    with ct.traced("private_with_allow_content") as span:
        ct.mark_trace_wall_side("private_side")
        span.set_attribute("gen_ai.prompt", "FORBIDDEN_PRIVATE_PROMPT")

    with ct.traced("above_with_allow_content") as span:
        ct.mark_trace_wall_side("above_the_wall")
        span.set_attribute("gen_ai.prompt", "FORBIDDEN_ABOVE_PROMPT")

    with ct.traced("unmarked_with_allow_content") as span:
        span.set_attribute("gen_ai.prompt", "FORBIDDEN_UNMARKED_PROMPT")

    with ct.traced("revoked_with_allow_content") as span:
        ct.mark_trace_wall_side("public_side", revoked=True)
        span.set_attribute("gen_ai.prompt", "FORBIDDEN_REVOKED_PROMPT")

    blob_allow = span_blob(isolated_otel_capture.exported)
    assert "ALLOWED_PUBLIC_PROMPT" in blob_allow
    for forbidden in (
        "FORBIDDEN_PRIVATE_PROMPT",
        "FORBIDDEN_ABOVE_PROMPT",
        "FORBIDDEN_UNMARKED_PROMPT",
        "FORBIDDEN_REVOKED_PROMPT",
    ):
        assert forbidden not in blob_allow
    assert len(isolated_otel_capture.exported.get_finished_spans()) == 1
    assert isolated_otel_capture.wall_filter.dropped_traces == 4

    # 4. Invariant preserved: POST /api/v1/curator/run with {} as user:fund-steward returns 200 and exports 0 spans
    isolated_otel_capture.set_allow_content(False)
    r_cur = await api_client.post(
        "/api/v1/curator/run",
        headers=auth_headers("user:fund-steward"),
        json={},
    )
    assert r_cur.status_code == 200, r_cur.text
    assert isolated_otel_capture.exported.get_finished_spans() == ()
    assert any(s.name == "curator.run" for s in isolated_otel_capture.internal.get_finished_spans())


# ---------------------------------------------------------------------------
# RBAC, Wall-Clearance, Self-Approval & Revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rbac_wall_clearance_self_approval_and_revocation(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Verify non-steward 403, public-steward JWT wall-clearance 403, self-approval 403, and revoked 401."""
    pub_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")
    overage_hdrs = auth_headers("user:overage-director", groups_overage=True)
    revoked_hdrs = auth_headers("user:revoked-analyst")
    pub_steward_jwt = public_steward_jwt_headers()

    # 1. Non-steward 403 on Curator config PUT & Curator run
    assert (
        await api_client.put(
            "/api/v1/curator/config",
            headers=pub_hdrs,
            json={"interval_minutes": 30},
        )
    ).status_code == 403
    assert (
        await api_client.post(
            "/api/v1/curator/run",
            headers=pub_hdrs,
            json={"wall_side": "public_side"},
        )
    ).status_code == 403

    # 2. Genuine public_side steward (HS256 JWT) gets 403 configuring private_side or above_the_wall
    for forbidden_wall in ("private_side", "above_the_wall"):
        r_wall = await api_client.put(
            "/api/v1/curator/config",
            headers=pub_steward_jwt,
            json={"wall_sides": [forbidden_wall]},
        )
        assert r_wall.status_code == 403, (
            f"Expected 403 for public_side steward configuring {forbidden_wall}, got {r_wall.status_code}: {r_wall.text}"
        )

    # Public steward CAN update public_side config
    r_pub_steward_ok = await api_client.put(
        "/api/v1/curator/config",
        headers=pub_steward_jwt,
        json={"wall_sides": ["public_side"], "interval_minutes": 50},
    )
    assert r_pub_steward_ok.status_code == 200, r_pub_steward_ok.text

    # 3. Steward self-approval prevention: steward submits nugget (auto_propose=True) -> lands in 'proposed'
    #    (proving nugget-proposal rule precedes steward-self), cannot approve own nugget (403),
    #    distinct steward (user:overage-director) CAN approve (200).
    r_self = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=steward_hdrs,
        json={
            "kind": "correction",
            "title": "Steward-authored nugget requiring independent approval",
            "trace_id": "tr-self-approval-001",
            "source_platform": "langsmith",
            "skill_id": "crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": "Steward noticed duplicate LEI suffix rule.",
            "suggested_fix": "Deduplicate LEI suffix normalization step.",
            "auto_propose": True,
        },
    )
    assert r_self.status_code == 201, r_self.text
    self_body = r_self.json()
    assert self_body["nugget"]["status"] == "proposed", (
        "Steward-authored nugget must require review (nugget-proposal rule precedes steward-self)"
    )
    assert self_body["change_set"]["status"] == "proposed"
    nid_self = self_body["nugget"]["nugget_id"]

    # Non-steward cannot triage (403)
    assert (
        await api_client.post(
            f"/api/v1/knowledge/nuggets/{nid_self}/triage",
            headers=pub_hdrs,
            json={"action": "approve", "comment": "non-steward attempt"},
        )
    ).status_code == 403

    # Same steward cannot self-approve (403)
    r_self_approve = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_self}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "self-approve attempt"},
    )
    assert r_self_approve.status_code == 403, (
        f"Self-approval must be blocked with 403, got {r_self_approve.status_code}: {r_self_approve.text}"
    )

    # Distinct steward succeeds (200)
    r_peer_approve = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_self}/triage",
        headers=overage_hdrs,
        json={"action": "approve", "comment": "Independent steward ratification"},
    )
    assert r_peer_approve.status_code == 200, r_peer_approve.text
    assert r_peer_approve.json()["nugget"]["status"] == "ratified"

    # 4. Revoked principal gets 401 across Nuggets REST, Skill Bundle REST, Curator REST, & ToolError on MCP
    revoked_calls = [
        ("GET", "/api/v1/knowledge/nuggets", None),
        (
            "POST",
            "/api/v1/knowledge/nuggets",
            {
                "kind": "correction",
                "skill_id": "crm-fund-mapping",
                "snippet_excerpt": "revoked",
                "suggested_fix": "revoked",
            },
        ),
        ("GET", "/api/v1/skills/knowledge-harvester/bundle?format=json", None),
        ("GET", "/api/v1/curator/config", None),
        ("PUT", "/api/v1/curator/config", {"interval_minutes": 30}),
        ("GET", "/api/v1/curator/status", None),
        ("POST", "/api/v1/curator/run", {"wall_side": "public_side"}),
    ]
    for method, path, body in revoked_calls:
        r_rev = await api_client.request(method, path, headers=revoked_hdrs, json=body)
        assert r_rev.status_code == 401, (
            f"Expected 401 for revoked principal on {method} {path}, got {r_rev.status_code}"
        )

    revoked_principal = build_principal("user:revoked-analyst")
    with as_mcp_principal(revoked_principal):
        async with Client(api_app.state.primitive_mcp) as client:
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool(
                    "flag_knowledge_gap",
                    {
                        "subject_key_or_topic": "crm-fund-mapping",
                        "kind": "correction",
                        "description": "Revoked caller attempt",
                        "skill_id": "crm-fund-mapping",
                        "snippet_excerpt": "revoked",
                        "suggested_fix": "revoked",
                    },
                )
    rev_err = str(exc_info.value).lower()
    assert "unauthorized" in rev_err or "revoked" in rev_err, (
        f"Expected unauthorized/revoked ToolError, got: {exc_info.value!r}"
    )


# ---------------------------------------------------------------------------
# Input Validation Boundaries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_input_validation_boundaries(
    api_client: httpx.AsyncClient,
) -> None:
    """Reject invalid kind, empty snippet/fix, invalid interval_minutes, empty/invalid wall_sides, invalid triage action."""
    analyst_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # Invalid nugget kind
    r_bad_kind = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "made_up_kind",
            "skill_id": "crm-fund-mapping",
            "snippet_excerpt": "something",
            "suggested_fix": "something",
        },
    )
    assert r_bad_kind.status_code in (400, 422)

    # Empty snippet_excerpt and suggested_fix
    for bad_fields in (
        {"snippet_excerpt": "", "suggested_fix": "Valid fix"},
        {"snippet_excerpt": "   ", "suggested_fix": "Valid fix"},
        {"snippet_excerpt": "Valid snippet", "suggested_fix": ""},
        {"snippet_excerpt": "Valid snippet", "suggested_fix": "   "},
    ):
        r_empty = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=analyst_hdrs,
            json={"kind": "correction", "skill_id": "crm-fund-mapping", **bad_fields},
        )
        assert r_empty.status_code in (400, 422), (
            f"Expected 400/422 for empty field {bad_fields}, got {r_empty.status_code}"
        )

    # Create valid nugget to test invalid triage action
    r_ok = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "nuance",
            "skill_id": "crm-fund-mapping",
            "snippet_excerpt": "Valid snippet",
            "suggested_fix": "Valid fix",
            "auto_propose": False,
        },
    )
    assert r_ok.status_code == 201
    nid = r_ok.json()["nugget"]["nugget_id"]

    r_bad_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid}/triage",
        headers=steward_hdrs,
        json={"action": "delete_everything"},
    )
    assert r_bad_triage.status_code in (400, 422)

    # Invalid CuratorConfig interval_minutes (<= 0 or extreme) & empty/invalid wall_sides
    for bad_cfg in (
        {"interval_minutes": 0},
        {"interval_minutes": -5},
        {"interval_minutes": 9999999},
        {"wall_sides": []},
        {"wall_sides": ["imaginary_wall"]},
    ):
        r_bad_cfg = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json=bad_cfg,
        )
        assert r_bad_cfg.status_code in (400, 422), (
            f"Expected 400/422 for CuratorConfig {bad_cfg}, got {r_bad_cfg.status_code}: {r_bad_cfg.text}"
        )


# ---------------------------------------------------------------------------
# Fail-Closed `subscriptions/listen` Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscriptions_listen_gate_fail_closed(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """make_subscriptions_listen_gate enforces uniform fail-closed denial with zero URI/existence leakage."""
    from context_mcp.skill_provider import make_subscriptions_listen_gate

    priv = await seed_private_skill(api_client, slug="cobalt-private-ops")
    priv_uri = f"skill://{priv['slug']}/SKILL.md"
    pub_uri = "skill://knowledge-harvester/SKILL.md"

    gate = make_subscriptions_listen_gate(api_app.state.runtime.mcp_runtime)

    class _FakeCtx:
        def __init__(self, method: str, uris: list[str]) -> None:
            self.method = method
            self.params = {"notifications": {"resourceSubscriptions": uris}}

    async def _ok_next(_c: Any) -> str:
        return "allowed"

    pub_principal = build_principal("user:public-analyst")
    revoked_principal = build_principal("user:revoked-analyst")

    # 1. Authorized public skill allowed
    with as_mcp_principal(pub_principal):
        assert await gate(_FakeCtx("subscriptions/listen", [pub_uri]), _ok_next) == "allowed"

    # 2. Denied cases for public analyst: private skill, nonexistent skill, mixed, traversal, context URI, unknown scheme
    denied_lists = [
        [priv_uri],
        ["skill://does-not-exist-anywhere/SKILL.md"],
        [pub_uri, priv_uri],
        [f"skill://knowledge-harvester/../{priv['slug']}/SKILL.md"],
        [f"context://skills/{priv['slug']}/context"],
        ["file:///etc/passwd"],
        ["http://example.com/resource"],
    ]
    with as_mcp_principal(pub_principal):
        for uris in denied_lists:
            with pytest.raises(MCPError) as exc_info:
                await gate(_FakeCtx("subscriptions/listen", uris), _ok_next)
            assert exc_info.value.error.message == "not permitted to watch the requested resources"
            assert exc_info.value.error.data is None
            assert priv["slug"] not in exc_info.value.error.message

    # 3. Revoked principal denied even for public skill
    with as_mcp_principal(revoked_principal):
        with pytest.raises(MCPError) as exc_info:
            await gate(_FakeCtx("subscriptions/listen", [pub_uri]), _ok_next)
        assert exc_info.value.error.message == "not permitted to watch the requested resources"
        assert exc_info.value.error.data is None
