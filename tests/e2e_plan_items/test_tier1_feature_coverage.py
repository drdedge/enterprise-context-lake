"""Tier 1 E2E Feature Coverage — Happy-Path Verification Across Plan Items 1-3.

Exercises every feature in PROJECT.md Features #1-#12 over genuine ASGI HTTP,
FastMCP 4.2.6 (`SkillsClientExtension`), Code Mode Node sandbox, DeepAgents
`/skills/` mount, and dual-store (`sqlite_bitemporal` & `okf_markdown_vault`) parity.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension

from ._helpers import (
    as_mcp_principal,
    assert_no_crlf,
    assert_pointer_only_events,
    auth_headers,
    build_principal,
    lf_sha256_bytes,
    lf_sha256_text,
)


# ---------------------------------------------------------------------------
# Item 1: BYO-Traces Nugget Ingestion REST API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nugget_create_all_five_kinds_receipt_and_pointer_event(
    api_client: httpx.AsyncClient,
) -> None:
    """Create nuggets across all 5 NuggetKind values, verify SHA-256 receipts & pointer-only events."""
    analyst_hdrs = auth_headers("user:public-analyst")

    kind_specs = [
        (
            "correction",
            "langsmith",
            "crm-fund-mapping",
            "step-by-step-procedure",
            "CRM account alias lookup used legacy ticker instead of LEI.",
            "Always resolve LEI via canonical entity graph before CRM fund lookup.",
        ),
        (
            "schema_drift",
            "langfuse",
            "cashflow-wire-reconciliation",
            "purpose-binding-scope",
            "Administrator feed renamed settlement_dt to value_date_utc.",
            "Map value_date_utc to settlement_date in wire reconciliation queries.",
        ),
        (
            "nuance",
            "phoenix",
            "gips-portfolio-reporting",
            "bitemporal-historical-reproduction-procedure",
            "Restated Q4 composite returns require explicit recorded_as_of cutoff.",
            "Pin recorded_as_of to audit sign-off timestamp when reproducing GIPS disclosures.",
        ),
        (
            "conflict",
            "datadog",
            "crm-fund-mapping",
            "purpose-binding-scope",
            "Custodian code ADM-904 conflicts with regional CRM sheet ADM-904-ALT.",
            "Prefer ratified ADM-904 custodian code and flag regional overrides for review.",
        ),
        (
            "workflow_pattern",
            "local_harness",
            "cashflow-wire-reconciliation",
            "conflict-partial-evidence-safety-protocol",
            "Analysts repeatedly cross-check wire cutoffs with NAV feed health first.",
            "Add pre-flight check against live_admin_nav_api before initiating wire match.",
        ),
    ]

    created_ids: list[str] = []
    change_ids: list[str] = []
    raw_snippets: list[str] = []

    for idx, (kind, platform, skill_id, section_id, snippet, fix) in enumerate(kind_specs, start=1):
        trace_id = f"tr-tier1-{kind}-{idx:03d}"
        trace_url = f"https://smith.langchain.com/o/meridian/projects/p/ops/r/{trace_id}?view=trace"
        resp = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=analyst_hdrs,
            json={
                "kind": kind,
                "title": f"Tier1 {kind} finding #{idx}",
                "trace_id": trace_id,
                "trace_url": trace_url,
                "source_platform": platform,
                "skill_id": skill_id,
                "section_id": section_id,
                "snippet_excerpt": snippet,
                "suggested_fix": fix,
                "clarifications": [
                    {
                        "question": f"Does this {kind} apply to all public funds?",
                        "answer": "Yes, confirmed with operations desk.",
                        "answered_by": "user:public-analyst",
                    }
                ],
                "tags": ["tier1", kind],
                "auto_propose": True,
            },
        )
        assert resp.status_code == 201, f"Failed creating {kind} nugget: {resp.status_code} {resp.text}"
        body = resp.json()
        nugget = body["nugget"]
        assert nugget["kind"] == kind
        assert nugget["status"] == "proposed"
        assert nugget["trace_id"] == trace_id
        assert nugget["trace_url"] == trace_url
        assert nugget["source_platform"] == platform
        assert nugget["skill_id"] == skill_id
        assert nugget["section_id"] == section_id
        assert nugget["snippet_excerpt"] == snippet
        assert nugget["suggested_fix"] == fix
        assert len(nugget["clarifications"]) == 1
        assert nugget["wall_side"] == "public_side"
        assert body["change_set"] is not None
        assert body["change_id"] == body["change_set"]["change_id"]
        assert nugget["change_set_id"] == body["change_id"]
        assert isinstance(body["data_epoch"], int)
        assert body["receipt_id"]

        # Verify immutable SHA-256 receipt
        rcpt_resp = await api_client.get(
            f"/api/v1/receipts/{body['receipt_id']}",
            headers=analyst_hdrs,
        )
        assert rcpt_resp.status_code == 200, rcpt_resp.text
        receipt = rcpt_resp.json()["receipt"]
        assert receipt["receipt_id"] == body["receipt_id"]
        assert len(receipt["receipt_sha256"]) == 64
        assert receipt["wall_side"] == "public_side"

        created_ids.append(nugget["nugget_id"])
        change_ids.append(body["change_id"])
        raw_snippets.append(snippet)
        raw_snippets.append(fix)
        raw_snippets.append("Yes, confirmed with operations desk.")

    # Verify pointer-only lake.proposal.created SEP-3415 event via /api/v1/events/poll
    poll_resp = await api_client.post(
        "/api/v1/events/poll",
        headers=analyst_hdrs,
        json={"name": "lake.proposal.created", "arguments": {}, "limit": 100},
    )
    assert poll_resp.status_code == 200, poll_resp.text
    poll_body = poll_resp.json()
    polled_change_ids = {ev["data"]["change_id"] for ev in poll_body["events"]}
    for cid in change_ids:
        assert cid in polled_change_ids, f"Expected lake.proposal.created event for {cid}"

    assert_pointer_only_events(poll_body["events"], raw_snippets)

    # List filtering + total + counts_by_status
    list_all = await api_client.get("/api/v1/knowledge/nuggets", headers=analyst_hdrs)
    assert list_all.status_code == 200, list_all.text
    all_body = list_all.json()
    assert all_body["total"] >= 5
    assert all_body["counts_by_status"]["proposed"] >= 5
    returned_ids = {n["nugget_id"] for n in all_body["nuggets"]}
    for nid in created_ids:
        assert nid in returned_ids

    list_corr = await api_client.get(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        params={
            "status": "proposed",
            "kind": "correction",
            "skill_id": "crm-fund-mapping",
            "source_platform": "langsmith",
        },
    )
    assert list_corr.status_code == 200, list_corr.text
    corr_items = list_corr.json()["nuggets"]
    assert len(corr_items) == 1
    assert corr_items[0]["nugget_id"] == created_ids[0]

    # Detail view includes linked ChangeSet with section-targeted word-level redline
    detail = await api_client.get(
        f"/api/v1/knowledge/nuggets/{created_ids[0]}",
        headers=analyst_hdrs,
    )
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["nugget"]["nugget_id"] == created_ids[0]
    cs = detail_body["change_set"]
    assert cs is not None
    assert cs["change_id"] == change_ids[0]
    assert len(cs["items"]) >= 1
    redline = cs["items"][0].get("redline")
    assert redline is not None and len(redline) >= 1
    assert any(seg.get("op") in ("insert", "delete") for seg in redline)


@pytest.mark.asyncio
async def test_nugget_deferred_propose_and_triage_lifecycle(
    api_client: httpx.AsyncClient,
) -> None:
    """Exercise auto_propose=False -> explicit /propose -> steward /triage (approve, reject, archive)."""
    analyst_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. auto_propose=False -> ingested with change_set=None
    r_ing = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "nuance",
            "title": "Deferred proposal nuance",
            "trace_id": "tr-deferred-001",
            "source_platform": "langfuse",
            "skill_id": "crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": "Feeder funds inherit master LEI during CRM onboarding.",
            "suggested_fix": "Document feeder-to-master LEI inheritance rule in CRM fund mapping.",
            "auto_propose": False,
        },
    )
    assert r_ing.status_code == 201, r_ing.text
    ing_body = r_ing.json()
    assert ing_body["nugget"]["status"] == "ingested"
    assert ing_body["change_set"] is None
    assert ing_body["change_id"] is None
    nid_approve = ing_body["nugget"]["nugget_id"]

    # 2. Explicit POST /propose -> 201 + proposed + ChangeSet
    r_prop = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_approve}/propose",
        headers=analyst_hdrs,
    )
    assert r_prop.status_code == 201, r_prop.text
    prop_body = r_prop.json()
    assert prop_body["nugget"]["status"] == "proposed"
    assert prop_body["change_set"] is not None
    assert prop_body["change_id"] == prop_body["change_set"]["change_id"]

    # 3. Steward /triage approve -> ratified, ChangeSet merged, data_epoch bumped
    r_hb = await api_client.get("/healthz")
    assert r_hb.status_code == 200, r_hb.text
    epoch_before = r_hb.json()["data_epoch"]
    r_appr = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_approve}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Verified with fund ops"},
    )
    assert r_appr.status_code == 200, r_appr.text
    appr_body = r_appr.json()
    assert appr_body["nugget"]["status"] == "ratified"
    assert appr_body["change_set"] is not None
    assert appr_body["change_set"]["status"] == "merged"
    r_ha = await api_client.get("/healthz")
    assert r_ha.status_code == 200, r_ha.text
    epoch_after = r_ha.json()["data_epoch"]
    assert epoch_after > epoch_before
    assert appr_body["data_epoch"] >= epoch_after

    # 4. Steward /triage reject -> rejected (and linked ChangeSet rejected)
    r_rej_src = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "correction",
            "title": "To be rejected",
            "source_platform": "manual",
            "skill_id": "crm-fund-mapping",
            "section_id": "purpose-binding-scope",
            "snippet_excerpt": "Unverified field rename rumor.",
            "suggested_fix": "Rename field without verification.",
            "auto_propose": True,
        },
    )
    assert r_rej_src.status_code == 201, r_rej_src.text
    nid_reject = r_rej_src.json()["nugget"]["nugget_id"]

    r_rej = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_reject}/triage",
        headers=steward_hdrs,
        json={"action": "reject", "comment": "Not confirmed by vendor"},
    )
    assert r_rej.status_code == 200, r_rej.text
    rej_body = r_rej.json()
    assert rej_body["nugget"]["status"] == "rejected"
    assert rej_body["change_set"] is not None
    assert rej_body["change_set"]["status"] == "rejected"

    # 5. Steward /triage archive -> archived
    r_arch_src = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json={
            "kind": "workflow_pattern",
            "title": "Duplicate workflow pattern to archive",
            "source_platform": "local_harness",
            "skill_id": "crm-fund-mapping",
            "snippet_excerpt": "Already captured in existing runbook.",
            "suggested_fix": "No-op duplicate suggestion.",
            "auto_propose": False,
        },
    )
    assert r_arch_src.status_code == 201, r_arch_src.text
    nid_archive = r_arch_src.json()["nugget"]["nugget_id"]

    r_arch = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid_archive}/triage",
        headers=steward_hdrs,
        json={"action": "archive", "comment": "Duplicate of existing guidance"},
    )
    assert r_arch.status_code == 200, r_arch.text
    assert r_arch.json()["nugget"]["status"] == "archived"


# ---------------------------------------------------------------------------
# Item 1: Upgraded FastMCP flag_knowledge_gap & Code Mode lake.flagKnowledgeGap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_and_codemode_upgraded_flag_knowledge_gap(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Verify upgraded MCP `flag_knowledge_gap` & Code Mode `lake.flagKnowledgeGap` create real nuggets."""
    from context_mcp import execute_code, search_sdk

    analyst = build_principal("user:public-analyst")

    # 1. FastMCP primitive tool call with full BYO-traces fields
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            res = await client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "crm-fund-mapping",
                    "kind": "correction",
                    "description": "CRM mapping misses Cayman feeder suffix.",
                    "severity": "high",
                    "trace_id": "tr-mcp-nugget-001",
                    "trace_url": "https://cloud.langfuse.com/project/ops/traces/tr-mcp-nugget-001",
                    "source_platform": "langfuse",
                    "skill_id": "crm-fund-mapping",
                    "section_id": "step-by-step-procedure",
                    "snippet_excerpt": "Feeder suffix -KY was dropped during CRM lookup.",
                    "suggested_fix": "Preserve -KY legal suffix when matching offshore feeder entities.",
                    "clarifications": [
                        {
                            "question": "Does this apply to onshore sleeves?",
                            "answer": "No, only offshore Cayman feeders.",
                        }
                    ],
                    "auto_propose": True,
                },
            )
    payload = res.structured_content
    assert payload is not None
    # Legacy keys preserved
    for legacy_key in (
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
        assert legacy_key in payload, f"Missing legacy key {legacy_key!r} in {payload}"
    # Upgraded nugget keys populated
    assert payload["nugget"] is not None
    assert payload["nugget_id"] == payload["nugget"]["nugget_id"]
    assert payload["change_set_id"] is not None
    assert payload["change_id"] == payload["change_set_id"]
    assert payload["status"] == "proposed"

    # Confirm persisted & visible via REST
    get_resp = await api_client.get(
        f"/api/v1/knowledge/nuggets/{payload['nugget_id']}",
        headers=auth_headers("user:public-analyst"),
    )
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["nugget"]["trace_id"] == "tr-mcp-nugget-001"
    assert get_resp.json()["change_set"]["change_id"] == payload["change_id"]

    # 2. Code Mode SDK discovery + sandbox execution via lake.flagKnowledgeGap
    runtime = api_app.state.runtime
    sdk = search_sdk("flagKnowledgeGap", principal=analyst, policy=runtime.registry.policy)
    method_names = {m["name"] for m in sdk["methods"]}
    assert "flagKnowledgeGap" in method_names

    cm_res = await execute_code(
        """
        const out = await lake.flagKnowledgeGap({
          subject_key_or_topic: "cashflow-wire-reconciliation",
          kind: "schema_drift",
          description: "Wire feed added iso_currency_code field",
          severity: "medium",
          trace_id: "tr-codemode-nugget-002",
          trace_url: "https://smith.langchain.com/o/meridian/r/tr-codemode-nugget-002",
          source_platform: "langsmith",
          skill_id: "cashflow-wire-reconciliation",
          section_id: "purpose-binding-scope",
          snippet_excerpt: "iso_currency_code replaces currency_cd in wire CSV.",
          suggested_fix: "Read iso_currency_code with fallback to currency_cd.",
          auto_propose: true,
        });
        return out;
        """,
        runtime=runtime.mcp_runtime,
        principal=analyst,
        timeout_ms=5000,
    )
    assert cm_res["ok"] is True, f"Code Mode failed: {cm_res.get('error')}"
    cm_out = cm_res["result"]
    assert cm_out["nugget_id"]
    assert cm_out["change_set_id"]
    assert cm_out["status"] == "proposed"

    cm_get = await api_client.get(
        f"/api/v1/knowledge/nuggets/{cm_out['nugget_id']}",
        headers=auth_headers("user:public-analyst"),
    )
    assert cm_get.status_code == 200, cm_get.text
    assert cm_get.json()["nugget"]["kind"] == "schema_drift"
    assert cm_get.json()["nugget"]["trace_id"] == "tr-codemode-nugget-002"


# ---------------------------------------------------------------------------
# Item 2: Shippable Zero-Credentials Harness Skills & Bundle REST API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builtin_harness_skills_fastmcp_discovery_and_deepagents(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Verify FastMCP 4.2 SkillsClientExtension SHA-256 verification, /llms.txt, /agents, & DeepAgents /skills/."""
    from context_agents import create_context_composite_backend

    analyst = build_principal("user:public-analyst")

    # 1. Native FastMCP 4.2 SkillsClientExtension list_skills + read_skill (with SHA-256 verification)
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            entries = await client.list_skills()
            uris = {e.uri for e in entries}
            assert "skill://knowledge-harvester/SKILL.md" in uris
            assert "skill://curator-companion/SKILL.md" in uris

            harvester = await client.read_skill("skill://knowledge-harvester/SKILL.md")
            expected_harvester_files = {
                "SKILL.md",
                "references/nugget-schema.md",
                "references/clarification-interview.md",
                "templates/nugget-payload.json",
                "templates/mcp-config.json",
                "context/index.md",
            }
            assert expected_harvester_files.issubset(set(harvester.files.keys())), (
                f"Missing companion files: {expected_harvester_files - set(harvester.files.keys())}"
            )
            for fname, raw in harvester.files.items():
                assert b"\r\n" not in raw, f"CRLF found in FastMCP skill file {fname}"

            # Templates must be valid JSON
            nugget_tpl = json.loads(harvester.files["templates/nugget-payload.json"].decode("utf-8"))
            assert isinstance(nugget_tpl, dict)
            mcp_tpl = json.loads(harvester.files["templates/mcp-config.json"].decode("utf-8"))
            assert isinstance(mcp_tpl, dict)

            companion = await client.read_skill("skill://curator-companion/SKILL.md")
            assert "SKILL.md" in companion.files
            assert "references/triage-workflow.md" in companion.files
            for fname, raw in companion.files.items():
                assert b"\r\n" not in raw, f"CRLF found in curator-companion file {fname}"

    # 2. Discovery surfaces: GET /llms.txt and GET /agents
    llms_resp = await api_client.get("/llms.txt")
    assert llms_resp.status_code == 200
    assert "knowledge-harvester" in llms_resp.text
    assert "curator-companion" in llms_resp.text

    agents_resp = await api_client.get("/agents")
    assert agents_resp.status_code == 200
    agent_skills = {s["skill_id"]: s for s in agents_resp.json()["skills"]}
    assert "knowledge-harvester" in agent_skills
    assert "curator-companion" in agent_skills
    assert agent_skills["knowledge-harvester"]["skill_uri"] == "skill://knowledge-harvester/SKILL.md"

    # 3. DeepAgents /skills/ composite backend mount
    registry = api_app.state.runtime.registry
    comp = create_context_composite_backend(registry.store, registry.policy, analyst)
    read_res = await comp.aread("/skills/knowledge-harvester/SKILL.md")
    assert read_res.error is None, f"DeepAgents /skills/ read failed: {read_res.error}"
    assert read_res.file_data is not None
    skill_text = read_res.file_data["content"]
    assert "knowledge-harvester" in skill_text
    assert "\r\n" not in skill_text


@pytest.mark.asyncio
async def test_harness_skill_bundle_json_and_zip_download(
    api_client: httpx.AsyncClient,
) -> None:
    """Verify GET /api/v1/skills/knowledge-harvester/bundle?format=json and format=zip."""
    analyst_hdrs = auth_headers("user:public-analyst")

    # 1. JSON bundle with 4 install guides and verified LF SHA-256 digests
    r_json = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle",
        headers=analyst_hdrs,
        params={"format": "json"},
    )
    assert r_json.status_code == 200, r_json.text
    bundle = r_json.json()
    assert bundle["skill_id"] == "knowledge-harvester"
    assert bundle["zero_credentials"] is True
    assert bundle["skill_uri"] == "skill://knowledge-harvester/SKILL.md"
    assert "knowledge-harvester" in bundle["skill_md"]
    assert bundle["wall_side"] == "public_side"

    files_by_path = {f["path"]: f for f in bundle["files"]}
    for required in (
        "SKILL.md",
        "references/nugget-schema.md",
        "references/clarification-interview.md",
        "templates/nugget-payload.json",
        "templates/mcp-config.json",
        "context/index.md",
    ):
        assert required in files_by_path, f"Missing {required} in JSON bundle files"
        entry = files_by_path[required]
        assert entry["sha256"] == lf_sha256_text(entry["content"])
        assert entry["bytes"] == len(entry["content"].encode("utf-8"))

    guides = bundle["install_guides"]
    for harness_key in ("claude_code", "cursor", "deepagents", "codex"):
        assert harness_key in guides, f"Missing install guide for {harness_key}"
        guide = guides[harness_key]
        assert guide["title"]
        assert guide["target_path"]
        assert isinstance(guide["commands"], list) and len(guide["commands"]) >= 1
        assert all(isinstance(cmd, str) and cmd.strip() for cmd in guide["commands"])
        assert isinstance(guide["config_snippet"], str) and guide["config_snippet"].strip()

    # 2. ZIP bundle download with manifest.json SHA-256 verification
    r_zip = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle",
        headers=analyst_hdrs,
        params={"format": "zip"},
    )
    assert r_zip.status_code == 200, r_zip.text
    assert "application/zip" in r_zip.headers.get("content-type", "")
    assert "attachment" in r_zip.headers.get("content-disposition", "")
    assert "knowledge-harvester" in r_zip.headers.get("content-disposition", "")

    with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
        names = set(zf.namelist())
        assert "knowledge-harvester/SKILL.md" in names
        assert "knowledge-harvester/references/nugget-schema.md" in names
        assert "knowledge-harvester/references/clarification-interview.md" in names
        assert "knowledge-harvester/templates/nugget-payload.json" in names
        assert "knowledge-harvester/templates/mcp-config.json" in names
        assert "knowledge-harvester/context/index.md" in names

        manifest_name = next((n for n in names if n.endswith("manifest.json")), None)
        assert manifest_name is not None, f"manifest.json missing from zip: {names}"
        manifest = json.loads(zf.read(manifest_name).decode("utf-8"))
        manifest_files = manifest.get("files", [])
        assert len(manifest_files) >= 6
        for mf in manifest_files:
            rel_path = mf["path"]
            archive_key = (
                rel_path if rel_path in names else f"knowledge-harvester/{rel_path}"
            )
            assert archive_key in names, f"Manifest path {rel_path} missing from ZIP"
            raw = zf.read(archive_key)
            assert b"\r\n" not in raw, f"CRLF in ZIP member {archive_key}"
            assert mf["sha256"] == lf_sha256_bytes(raw)


# ---------------------------------------------------------------------------
# Item 3: Curator Profile, Scheduler, OTel Sink & Real ChangeSet Curator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_curator_config_defaults_update_and_scheduler_lifecycle(
    api_client: httpx.AsyncClient,
) -> None:
    """Verify CuratorConfig defaults, PUT persistence, GET /status parity, and scheduler start/stop."""
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. Defaults
    r_def = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
    assert r_def.status_code == 200, r_def.text
    def_body = r_def.json()
    cfg = def_body["config"]
    assert cfg["enabled"] is False
    assert cfg["interval_minutes"] == 60
    assert cfg["wall_sides"] == ["public_side"]
    assert cfg["otlp"]["enabled"] is False
    assert def_body["otel_sink"]["wall_filter_enforced"] is True
    assert def_body["scheduler"]["running"] is False

    r_stat = await api_client.get("/api/v1/curator/status", headers=steward_hdrs)
    assert r_stat.status_code == 200, r_stat.text
    stat_body = r_stat.json()
    assert stat_body["enabled"] is False
    assert stat_body["scheduler"]["running"] is False
    assert stat_body["otel_sink"]["wall_filter_enforced"] is True

    # 2. Steward PUT updates config + opt-in scheduler start -> verify persistence -> clean disable
    try:
        r_put = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={
                "enabled": True,
                "interval_minutes": 15,
                "wall_sides": ["public_side", "private_side"],
                "instructions": "Focus on wire cutoffs and schema drift redlines.",
                "model": "deterministic",
                "skills": ["crm-fund-mapping", "cashflow-wire-reconciliation"],
                "create_change_sets": True,
                "otlp": {
                    "enabled": False,
                    "otlp_endpoint": "https://otel.example.com/v1/traces",
                    "service_name": "meridian-curator-tier1",
                    "allow_content": False,
                    "headers": {"Authorization": "Bearer tier1-secret-token"},
                },
            },
        )
        assert r_put.status_code == 200, r_put.text
        put_body = r_put.json()
        assert put_body["config"]["enabled"] is True
        assert put_body["config"]["interval_minutes"] == 15
        assert put_body["config"]["wall_sides"] == ["public_side", "private_side"]
        assert put_body["config"]["instructions"] == "Focus on wire cutoffs and schema drift redlines."
        assert put_body["config"]["skills"] == ["crm-fund-mapping", "cashflow-wire-reconciliation"]
        assert put_body["config"]["create_change_sets"] is True
        assert put_body["config"]["otlp"]["service_name"] == "meridian-curator-tier1"
        assert put_body["config"]["otlp"]["headers"]["Authorization"] == "***"
        assert put_body["scheduler"]["running"] is True
        assert put_body["otel_sink"]["wall_filter_enforced"] is True

        # Persistence on subsequent GET
        r_get2 = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
        assert r_get2.status_code == 200
        assert r_get2.json()["config"]["interval_minutes"] == 15
        assert r_get2.json()["config"]["instructions"] == "Focus on wire cutoffs and schema drift redlines."
        assert r_get2.json()["scheduler"]["running"] is True

        r_stat2 = await api_client.get("/api/v1/curator/status", headers=steward_hdrs)
        assert r_stat2.status_code == 200
        assert r_stat2.json()["enabled"] is True
        assert r_stat2.json()["scheduler"]["running"] is True
    finally:
        r_off = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"enabled": False, "otlp": {"enabled": False}},
        )
        assert r_off.status_code == 200, r_off.text
        assert r_off.json()["scheduler"]["running"] is False


@pytest.mark.asyncio
async def test_curator_run_turns_ingested_nuggets_into_idempotent_changesets(
    api_client: httpx.AsyncClient,
) -> None:
    """POST /api/v1/curator/run turns ingested nuggets across 3 knowledge kinds into idempotent ChangeSets."""
    analyst_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    targets = [
        ("skill_procedure", "crm-fund-mapping", "kf:skill-crm-fund-mapping", "step-by-step-procedure"),
        ("data_access_guidance", None, "kf:dag-live-admin-nav", "live-query-contract"),
        ("domain_knowledge", None, "kf:domain-dual-role-party-policy", "operational-requirement"),
    ]
    nugget_ids: list[str] = []
    for kind_label, skill_id, item_id, section_id in targets:
        payload: dict[str, Any] = {
            "kind": "correction",
            "title": f"Curator batch fix for {kind_label}",
            "trace_id": f"tr-curator-{kind_label}",
            "source_platform": "langsmith",
            "knowledge_item_id": item_id,
            "section_id": section_id,
            "snippet_excerpt": f"Observed drift in {kind_label} ({item_id}).",
            "suggested_fix": f"Update {kind_label} section {section_id} with verified rule.",
            "auto_propose": False,
        }
        if skill_id:
            payload["skill_id"] = skill_id
        r = await api_client.post("/api/v1/knowledge/nuggets", headers=analyst_hdrs, json=payload)
        assert r.status_code == 201, r.text
        assert r.json()["nugget"]["status"] == "ingested"
        nugget_ids.append(r.json()["nugget"]["nugget_id"])

    # First Curator pass on public_side
    r_run1 = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r_run1.status_code == 200, r_run1.text
    run1 = r_run1.json()
    assert len(run1["created_change_sets"]) >= 3
    assert set(nugget_ids).issubset(set(run1["processed_nugget_ids"]))
    assert len(run1["passes"]) >= 1
    assert all(p["wall_side"] == "public_side" for p in run1["passes"])

    # Every processed nugget is now proposed with a real ADR-007 ChangeSet
    first_cs_ids: dict[str, str] = {}
    for nid in nugget_ids:
        r_det = await api_client.get(f"/api/v1/knowledge/nuggets/{nid}", headers=steward_hdrs)
        assert r_det.status_code == 200, r_det.text
        det = r_det.json()
        assert det["nugget"]["status"] == "proposed"
        assert det["change_set"] is not None
        assert det["change_set"]["status"] == "proposed"
        first_cs_ids[nid] = det["change_set"]["change_id"]

    # Repeat Curator pass must be idempotent (no duplicate ChangeSets for already-proposed nuggets)
    r_run2 = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r_run2.status_code == 200, r_run2.text
    run2 = r_run2.json()
    for nid in nugget_ids:
        assert nid not in run2["processed_nugget_ids"], (
            f"Idempotency violation: nugget {nid} reprocessed on repeat Curator run"
        )
        r_det2 = await api_client.get(f"/api/v1/knowledge/nuggets/{nid}", headers=steward_hdrs)
        assert r_det2.status_code == 200, r_det2.text
        det2 = r_det2.json()
        assert det2["change_set"]["change_id"] == first_cs_ids[nid]


# ---------------------------------------------------------------------------
# ADR-002 Dual-Store Parity (SQLite vs OKF Markdown Vault)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("active_store", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_dual_store_parity_nuggets_and_curator_config(
    app_client_factory: Any,
    active_store: str,
) -> None:
    """Parametrized ADR-002 parity across SQLite and OKF Markdown Vault for nuggets & CuratorConfig."""
    retrieval = "facet_graph" if active_store == "okf_markdown_vault" else "lexical_manifest"
    async with app_client_factory(active_store=active_store, active_retrieval=retrieval) as (app, client):
        analyst_hdrs = auth_headers("user:public-analyst")
        steward_hdrs = auth_headers("user:fund-steward")

        # 1. Nugget create (ingested) -> propose -> ratify
        r_create = await client.post(
            "/api/v1/knowledge/nuggets",
            headers=analyst_hdrs,
            json={
                "kind": "correction",
                "title": f"Parity test on {active_store}",
                "trace_id": f"tr-parity-{active_store}",
                "source_platform": "langsmith",
                "skill_id": "crm-fund-mapping",
                "section_id": "step-by-step-procedure",
                "snippet_excerpt": f"Parity snippet on {active_store}.",
                "suggested_fix": f"Parity fix on {active_store}.",
                "auto_propose": False,
            },
        )
        assert r_create.status_code == 201, r_create.text
        nid = r_create.json()["nugget"]["nugget_id"]

        r_prop = await client.post(
            f"/api/v1/knowledge/nuggets/{nid}/propose",
            headers=analyst_hdrs,
        )
        assert r_prop.status_code == 201, r_prop.text

        r_hb = await client.get("/healthz")
        assert r_hb.status_code == 200, r_hb.text
        epoch_before = r_hb.json()["data_epoch"]
        r_triage = await client.post(
            f"/api/v1/knowledge/nuggets/{nid}/triage",
            headers=steward_hdrs,
            json={"action": "approve", "comment": f"Approve on {active_store}"},
        )
        assert r_triage.status_code == 200, r_triage.text
        assert r_triage.json()["nugget"]["status"] == "ratified"
        r_ha = await client.get("/healthz")
        assert r_ha.status_code == 200, r_ha.text
        epoch_after = r_ha.json()["data_epoch"]
        assert epoch_after > epoch_before

        # 2. CuratorConfig PUT + GET persistence
        r_cfg_put = await client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={
                "enabled": False,
                "interval_minutes": 45,
                "instructions": f"Custom instructions for {active_store}",
                "skills": ["crm-fund-mapping"],
            },
        )
        assert r_cfg_put.status_code == 200, r_cfg_put.text

        r_cfg_get = await client.get("/api/v1/curator/config", headers=steward_hdrs)
        assert r_cfg_get.status_code == 200, r_cfg_get.text
        assert r_cfg_get.json()["config"]["interval_minutes"] == 45
        assert r_cfg_get.json()["config"]["instructions"] == f"Custom instructions for {active_store}"

        # 3. OKF LF-only hygiene verification
        if active_store == "okf_markdown_vault":
            vault_dir = Path(app.state.runtime.runtime_dir) / "okf_vault"
            assert vault_dir.exists()
            assert_no_crlf(vault_dir)
