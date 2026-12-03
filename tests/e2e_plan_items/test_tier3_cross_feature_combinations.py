"""Tier 3 E2E Cross-Feature Pairwise Combination Tests.

Tests interactions across Items 1, 2, 3, ADR-002 dual-store hot-swap, ADR-007
ChangeSet redlines & approval rules, and ADR-010 FastMCP / SEP-3415 notifications.
"""

from __future__ import annotations

import json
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
    seed_private_skill,
)


# ---------------------------------------------------------------------------
# Combo 1: MCP -> ChangeSet Redline -> Steward Approve -> Epoch Bump -> Skill Notification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combo1_mcp_nugget_to_steward_approve_triggers_epoch_and_skill_subscription(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """MCP flag_knowledge_gap -> lake.proposal.created -> approve -> data_epoch bump -> lake.skill_context.changed + MCP bus."""
    analyst = build_principal("user:public-analyst")
    analyst_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    snippet_secret_phrase = "RAW_SNIPPET_ONLY_ADMIN_NAV_TIMEOUT_4412"
    fix_phrase = "Use retry_backoff_ms=500 on live_admin_nav_api contract calls."

    # 1. Submit BYO-Traces nugget via upgraded FastMCP tool targeting kf:dag-live-admin-nav
    #    (subscribed by cashflow-wire-reconciliation via sub-cashflow-admin-nav-dag / live-query-contract)
    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            res = await client.call_tool(
                "flag_knowledge_gap",
                {
                    "subject_key_or_topic": "kf:dag-live-admin-nav",
                    "kind": "schema_drift",
                    "description": "Live NAV query contract requires backoff header",
                    "severity": "high",
                    "trace_id": "tr-combo1-nav-001",
                    "trace_url": "https://smith.langchain.com/o/meridian/r/tr-combo1-nav-001",
                    "source_platform": "langsmith",
                    "knowledge_item_id": "kf:dag-live-admin-nav",
                    "section_id": "live-query-contract",
                    "snippet_excerpt": snippet_secret_phrase,
                    "suggested_fix": fix_phrase,
                    "auto_propose": True,
                },
            )
    out = res.structured_content
    assert out is not None
    nugget_id = out["nugget_id"]
    change_id = out["change_id"]
    assert nugget_id and change_id

    # 2. Verify pointer-only lake.proposal.created via /api/v1/events/poll (zero raw snippet leakage)
    poll_prop = await api_client.post(
        "/api/v1/events/poll",
        headers=analyst_hdrs,
        json={"name": "lake.proposal.created", "arguments": {}, "limit": 100},
    )
    assert poll_prop.status_code == 200, poll_prop.text
    prop_events = poll_prop.json()["events"]
    assert any(ev["data"]["change_id"] == change_id for ev in prop_events)
    assert_pointer_only_events(prop_events, [snippet_secret_phrase, fix_phrase])

    # 3. Record data_epoch + subscribe to live FastMCP subscription bus, then approve ChangeSet as steward
    r_hb = await api_client.get("/healthz")
    assert r_hb.status_code == 200, r_hb.text
    epoch_before = r_hb.json()["data_epoch"]
    mcp = api_app.state.primitive_mcp
    bus = mcp._mcp_server.subscriptions
    assert bus is not None
    received_uris: list[str] = []

    def _listener(ev: Any) -> None:
        uri = getattr(ev, "uri", None)
        if uri is not None:
            received_uris.append(str(uri))

    unsub = bus.subscribe(_listener)
    try:
        r_appr = await api_client.post(
            f"/api/v1/change-sets/{change_id}/approve",
            headers=steward_hdrs,
            json={"comment": "Ratify live-query-contract update"},
        )
        assert r_appr.status_code == 200, r_appr.text
        assert r_appr.json()["change_set"]["status"] == "merged"
    finally:
        unsub()

    # 4. Verify data_epoch strictly incremented
    r_ha = await api_client.get("/healthz")
    assert r_ha.status_code == 200, r_ha.text
    epoch_after = r_ha.json()["data_epoch"]
    assert epoch_after > epoch_before

    # 5. Verify nugget status synced to ratified
    r_nug = await api_client.get(f"/api/v1/knowledge/nuggets/{nugget_id}", headers=analyst_hdrs)
    assert r_nug.status_code == 200, r_nug.text
    assert r_nug.json()["nugget"]["status"] == "ratified"

    # 6. Verify pointer-only lake.skill_context.changed on both /skills/{id}/changes and /events/poll
    r_changes = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/changes",
        headers=analyst_hdrs,
    )
    assert r_changes.status_code == 200, r_changes.text
    changes_body = r_changes.json()
    assert changes_body["count"] >= 1
    assert any(
        ev["data"]["skill_id"] == "cashflow-wire-reconciliation"
        and ev["data"]["target_id"] == "kf:dag-live-admin-nav"
        for ev in changes_body["events"]
    )
    assert_pointer_only_events(changes_body["events"], [snippet_secret_phrase, fix_phrase])

    poll_changed = await api_client.post(
        "/api/v1/events/poll",
        headers=analyst_hdrs,
        json={
            "name": "lake.skill_context.changed",
            "arguments": {"skill_id": "cashflow-wire-reconciliation"},
            "limit": 100,
        },
    )
    assert poll_changed.status_code == 200, poll_changed.text
    changed_events = poll_changed.json()["events"]
    assert any(
        ev["data"]["skill_id"] == "cashflow-wire-reconciliation"
        for ev in changed_events
    )
    assert_pointer_only_events(changed_events, [snippet_secret_phrase, fix_phrase])

    # 7. Verify live FastMCP subscription bus received both skill resource URIs
    assert "context://skills/cashflow-wire-reconciliation/context" in received_uris
    assert "skill://cashflow-wire-reconciliation/SKILL.md" in received_uris


# ---------------------------------------------------------------------------
# Combo 2: Live Dual-Store Hot-Swap SQLite -> OKF -> SQLite
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combo2_live_dual_store_hotswap_preserves_nuggets_acls_and_curator_config(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Hot-swap SQLite -> OKF -> SQLite preserving public+private nuggets, ACLs, CuratorConfig, ChangeSets & epoch."""
    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")

    priv_canary = "CANARY_HOTSWAP_MNPI_COBALT_5190"

    # 1. Create public (proposed) + private (ingested) nuggets & update CuratorConfig on sqlite_bitemporal
    r_pub_nug = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "title": "Hot-swap public proposed nugget",
            "trace_id": "tr-hotswap-pub-001",
            "source_platform": "langsmith",
            "skill_id": "crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": "Public snippet created on SQLite.",
            "suggested_fix": "Public fix surviving hot-swap to OKF.",
            "auto_propose": True,
        },
    )
    assert r_pub_nug.status_code == 201, r_pub_nug.text
    pub_nid = r_pub_nug.json()["nugget"]["nugget_id"]
    pub_cid = r_pub_nug.json()["change_id"]

    r_priv_nug = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "title": "Hot-swap private ingested nugget",
            "trace_id": "tr-hotswap-priv-001",
            "source_platform": "langfuse",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": f"Private note: {priv_canary}",
            "suggested_fix": f"Private guidance: {priv_canary}",
            "auto_propose": False,
        },
    )
    assert r_priv_nug.status_code == 201, r_priv_nug.text
    priv_nid = r_priv_nug.json()["nugget"]["nugget_id"]

    try:
        r_cfg = await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={
                "enabled": False,
                "interval_minutes": 30,
                "instructions": "Hot-swap preserved curator guidance.",
                "skills": ["crm-fund-mapping"],
                "otlp": {
                    "enabled": False,
                    "otlp_endpoint": "https://otel.example.com/v1/traces",
                    "service_name": "meridian-hotswap",
                    "allow_content": False,
                    "headers": {"Authorization": "Bearer hotswap-secret-val"},
                },
            },
        )
        assert r_cfg.status_code == 200, r_cfg.text

        # 2. Live hot-swap SQLite -> OKF Markdown Vault
        r_swap_okf = await api_client.put(
            "/api/v1/config/adapters",
            headers=steward_hdrs,
            json={
                "store": "okf_markdown_vault",
                "retrieval": "facet_graph",
                "llm_mode": "deterministic",
            },
        )
        assert r_swap_okf.status_code == 200, r_swap_okf.text
        swap_okf_body = r_swap_okf.json()
        assert swap_okf_body["store"] == "okf_markdown_vault"
        assert swap_okf_body["synced"] is True

        # 3. Verify identical reads + intact MNPI ACLs + masked headers on OKF
        okf_pub = await api_client.get(f"/api/v1/knowledge/nuggets/{pub_nid}", headers=pub_hdrs)
        assert okf_pub.status_code == 200, okf_pub.text
        assert okf_pub.json()["nugget"]["status"] == "proposed"
        assert okf_pub.json()["change_set"]["change_id"] == pub_cid

        # MNPI isolation intact after swap to OKF
        okf_priv_denied = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=pub_hdrs)
        assert okf_priv_denied.status_code == 404
        assert priv_canary not in okf_priv_denied.text

        okf_priv_ok = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=deal_hdrs)
        assert okf_priv_ok.status_code == 200, okf_priv_ok.text
        assert okf_priv_ok.json()["nugget"]["wall_side"] == "private_side"
        assert priv_canary in okf_priv_ok.text

        r_okf_cfg = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
        assert r_okf_cfg.status_code == 200, r_okf_cfg.text
        okf_cfg = r_okf_cfg.json()["config"]
        assert okf_cfg["interval_minutes"] == 30
        assert okf_cfg["instructions"] == "Hot-swap preserved curator guidance."
        assert okf_cfg["skills"] == ["crm-fund-mapping"]
        assert okf_cfg["otlp"]["headers"]["Authorization"] == "***"
        assert "hotswap-secret-val" not in json.dumps(okf_cfg)

        # Verify LF-only hygiene on OKF markdown files
        vault_dir = Path(api_app.state.runtime.runtime_dir) / "okf_vault"
        assert vault_dir.exists()
        assert_no_crlf(vault_dir)

        # 4. Mutate on OKF: create new nugget AND ratify the proposed public nugget
        r_okf_new = await api_client.post(
            "/api/v1/knowledge/nuggets",
            headers=pub_hdrs,
            json={
                "kind": "workflow_pattern",
                "title": "Created on OKF vault",
                "trace_id": "tr-okf-created-002",
                "source_platform": "local_harness",
                "skill_id": "crm-fund-mapping",
                "snippet_excerpt": "OKF-originated workflow pattern.",
                "suggested_fix": "Verify round-trip back to SQLite.",
                "auto_propose": False,
            },
        )
        assert r_okf_new.status_code == 201, r_okf_new.text
        okf_new_nid = r_okf_new.json()["nugget"]["nugget_id"]

        r_ratify = await api_client.post(
            f"/api/v1/knowledge/nuggets/{pub_nid}/triage",
            headers=steward_hdrs,
            json={"action": "approve", "comment": "Ratified on OKF"},
        )
        assert r_ratify.status_code == 200, r_ratify.text
        assert r_ratify.json()["nugget"]["status"] == "ratified"
        r_h_okf = await api_client.get("/healthz")
        assert r_h_okf.status_code == 200, r_h_okf.text
        epoch_on_okf = r_h_okf.json()["data_epoch"]

        # 5. Live hot-swap back OKF -> SQLite and verify full round-trip continuity
        r_swap_sql = await api_client.put(
            "/api/v1/config/adapters",
            headers=steward_hdrs,
            json={
                "store": "sqlite_bitemporal",
                "retrieval": "lexical_manifest",
                "llm_mode": "deterministic",
            },
        )
        assert r_swap_sql.status_code == 200, r_swap_sql.text
        assert r_swap_sql.json()["store"] == "sqlite_bitemporal"
        assert r_swap_sql.json()["synced"] is True

        r_h_sql = await api_client.get("/healthz")
        assert r_h_sql.status_code == 200, r_h_sql.text
        epoch_back_sql = r_h_sql.json()["data_epoch"]
        assert epoch_back_sql >= epoch_on_okf

        r_sql_pub = await api_client.get(f"/api/v1/knowledge/nuggets/{pub_nid}", headers=pub_hdrs)
        assert r_sql_pub.status_code == 200, r_sql_pub.text
        sql_pub = r_sql_pub.json()
        assert sql_pub["nugget"]["status"] == "ratified"

        sql_new = await api_client.get(f"/api/v1/knowledge/nuggets/{okf_new_nid}", headers=pub_hdrs)
        assert sql_new.status_code == 200, sql_new.text
        assert sql_new.json()["nugget"]["title"] == "Created on OKF vault"

        sql_priv_denied = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=pub_hdrs)
        assert sql_priv_denied.status_code == 404

        r_sql_cfg = await api_client.get("/api/v1/curator/config", headers=steward_hdrs)
        assert r_sql_cfg.status_code == 200, r_sql_cfg.text
        sql_cfg = r_sql_cfg.json()["config"]
        assert sql_cfg["interval_minutes"] == 30
        assert sql_cfg["instructions"] == "Hot-swap preserved curator guidance."
    finally:
        await api_client.put(
            "/api/v1/curator/config",
            headers=steward_hdrs,
            json={"enabled": False, "otlp": {"enabled": False, "headers": {}}},
        )


# ---------------------------------------------------------------------------
# Combo 3: Harness Skill Bundle + Ingested Nugget + Curator Pass -> Steward Approve
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combo3_harness_bundle_nugget_curator_pass_and_steward_approval(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    """Use knowledge-harvester bundle template -> ingested nugget -> Curator ChangeSet -> human steward approves without self-approval deadlock."""
    analyst = build_principal("user:public-analyst")
    analyst_hdrs = auth_headers("user:public-analyst")
    steward_hdrs = auth_headers("user:fund-steward")

    # 1. Fetch bundle via REST and native FastMCP SkillsClientExtension
    r_bundle = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle",
        headers=analyst_hdrs,
        params={"format": "json"},
    )
    assert r_bundle.status_code == 200, r_bundle.text
    assert r_bundle.json()["zero_credentials"] is True

    with as_mcp_principal(analyst):
        async with Client(api_app.state.primitive_mcp, extensions=[SkillsClientExtension()]) as client:
            harvester = await client.read_skill("skill://knowledge-harvester/SKILL.md")
    template = json.loads(harvester.files["templates/nugget-payload.json"].decode("utf-8"))
    assert isinstance(template, dict)

    # 2. Construct grounded ingested nugget from template targeting crm-fund-mapping
    nugget_payload = dict(template)
    nugget_payload.update(
        {
            "kind": "correction",
            "title": "Harness-harvested CRM fund mapping update",
            "trace_id": "tr-combo3-harness-001",
            "trace_url": "https://cloud.langfuse.com/project/ops/traces/tr-combo3-harness-001",
            "source_platform": "local_harness",
            "skill_id": "crm-fund-mapping",
            "knowledge_item_id": "kf:skill-crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": "CRM alias table omitted Alpha Credit Offshore Class B share class.",
            "suggested_fix": "Include Class B share class mapping under veh:alpha-credit-offshore-lp.",
            "auto_propose": False,
        }
    )
    r_ing = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=analyst_hdrs,
        json=nugget_payload,
    )
    assert r_ing.status_code == 201, r_ing.text
    nid = r_ing.json()["nugget"]["nugget_id"]
    assert r_ing.json()["nugget"]["status"] == "ingested"

    # 3. Steward runs Curator pass scoped to public_side & crm-fund-mapping
    r_cur = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={
            "wall_side": "public_side",
            "skills": ["crm-fund-mapping"],
            "create_change_sets": True,
        },
    )
    assert r_cur.status_code == 200, r_cur.text
    cur_body = r_cur.json()
    assert nid in cur_body["processed_nugget_ids"]
    assert len(cur_body["created_change_sets"]) >= 1

    # 4. Inspect redline and confirm human steward (`user:fund-steward`) can approve without self-approval deadlock
    #    (proving Curator authored the ChangeSet as least-privilege service principal, not user:fund-steward!)
    r_det = await api_client.get(f"/api/v1/knowledge/nuggets/{nid}", headers=steward_hdrs)
    assert r_det.status_code == 200, r_det.text
    det = r_det.json()
    cs = det["change_set"]
    assert cs is not None
    assert cs["status"] == "proposed"
    assert cs["author_id"] != "user:fund-steward"
    assert len(cs["items"]) >= 1
    assert cs["items"][0].get("redline")

    r_approve = await api_client.post(
        f"/api/v1/knowledge/nuggets/{nid}/triage",
        headers=steward_hdrs,
        json={"action": "approve", "comment": "Approved Curator redline"},
    )
    assert r_approve.status_code == 200, (
        f"Steward approval of Curator ChangeSet failed (possible self-approval deadlock): "
        f"{r_approve.status_code} {r_approve.text}"
    )
    assert r_approve.json()["nugget"]["status"] == "ratified"
    assert r_approve.json()["change_set"]["status"] == "merged"


# ---------------------------------------------------------------------------
# Combo 4: Side-by-Side Single-Wall Public vs Private Curator Passes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combo4_single_wall_public_vs_private_curator_passes_zero_bleed(
    api_client: httpx.AsyncClient,
) -> None:
    """Run public_side and private_side Curator passes separately with zero cross-wall bleed."""
    pub_hdrs = auth_headers("user:public-analyst")
    deal_hdrs = auth_headers("user:private-deal-team")
    steward_hdrs = auth_headers("user:fund-steward")
    overage_hdrs = auth_headers("user:overage-director", groups_overage=True)

    priv_skill = await seed_private_skill(api_client, slug="cobalt-private-ops")
    pub_marker = "PUBLIC_CURATOR_MARKER_4011"
    priv_canary = "CANARY_PRIVATE_CURATOR_PASS_9042"

    # 1. Seed one public ingested nugget and one private ingested nugget
    r_pub = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=pub_hdrs,
        json={
            "kind": "correction",
            "title": "Public CRM rule update",
            "trace_id": "tr-combo4-pub",
            "source_platform": "langsmith",
            "skill_id": "crm-fund-mapping",
            "section_id": "step-by-step-procedure",
            "snippet_excerpt": f"Public observation: {pub_marker}",
            "suggested_fix": f"Apply public CRM normalization ({pub_marker}).",
            "auto_propose": False,
        },
    )
    assert r_pub.status_code == 201, r_pub.text
    pub_nid = r_pub.json()["nugget"]["nugget_id"]

    r_priv = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=deal_hdrs,
        json={
            "kind": "nuance",
            "title": "Private Cobalt deal-team procedure update",
            "trace_id": "tr-combo4-priv",
            "source_platform": "langfuse",
            "skill_id": priv_skill["slug"],
            "knowledge_item_id": priv_skill["item_id"],
            "section_id": "procedure",
            "snippet_excerpt": f"Restricted deal update: {priv_canary}",
            "suggested_fix": f"Update restricted lender checklist ({priv_canary}).",
            "auto_propose": False,
        },
    )
    assert r_priv.status_code == 201, r_priv.text
    priv_nid = r_priv.json()["nugget"]["nugget_id"]
    assert r_priv.json()["nugget"]["wall_side"] == "private_side"

    # 2. Run Curator pass strictly for public_side -> ONLY public nugget processed, zero private canary
    r_pub_pass = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r_pub_pass.status_code == 200, r_pub_pass.text
    pub_pass = r_pub_pass.json()
    assert pub_nid in pub_pass["processed_nugget_ids"]
    assert priv_nid not in pub_pass["processed_nugget_ids"]
    assert priv_canary not in r_pub_pass.text
    assert all(p["wall_side"] == "public_side" for p in pub_pass["passes"])

    # Private nugget must still be 'ingested' after public pass
    r_priv_still = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=deal_hdrs)
    assert r_priv_still.status_code == 200, r_priv_still.text
    priv_still_ing = r_priv_still.json()
    assert priv_still_ing["nugget"]["status"] == "ingested"

    # 3. Run Curator pass strictly for private_side -> ONLY private nugget processed into private_side ChangeSet
    r_priv_pass = await api_client.post(
        "/api/v1/curator/run",
        headers=steward_hdrs,
        json={"wall_side": "private_side", "create_change_sets": True},
    )
    assert r_priv_pass.status_code == 200, r_priv_pass.text
    priv_pass = r_priv_pass.json()
    assert priv_nid in priv_pass["processed_nugget_ids"]
    assert pub_nid not in priv_pass["processed_nugget_ids"]
    assert all(p["wall_side"] == "private_side" for p in priv_pass["passes"])

    # Verify generated private ChangeSet is 404 to public analyst and visible to steward & overage director
    r_priv_det = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=steward_hdrs)
    assert r_priv_det.status_code == 200, r_priv_det.text
    priv_det = r_priv_det.json()
    assert priv_det["nugget"]["status"] == "proposed"
    priv_cs = priv_det["change_set"]
    assert priv_cs is not None
    assert priv_cs["items"] and all(
        it.get("wall_side_after") == "private_side" for it in priv_cs["items"]
    )
    priv_cid = priv_cs["change_id"]

    r_cs_pub = await api_client.get(f"/api/v1/change-sets/{priv_cid}", headers=pub_hdrs)
    assert r_cs_pub.status_code == 404
    assert priv_canary not in r_cs_pub.text

    r_cs_overage = await api_client.get(f"/api/v1/change-sets/{priv_cid}", headers=overage_hdrs)
    assert r_cs_overage.status_code == 200
    assert priv_canary in r_cs_overage.text
