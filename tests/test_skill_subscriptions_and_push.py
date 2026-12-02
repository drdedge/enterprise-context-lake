"""End-to-end tests for Skill Context Subscriptions, Pinning, Governed Push & FastMCP 4.2.6 (ADR-010)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension
from mcp.shared.exceptions import MCPError

from context_adapters.okf_store import OkfMarkdownVaultStore
from context_adapters.sqlite_store import SqliteBitemporalStore
from context_api.bootstrap import create_runtime_context
from context_core.models import (
    KnowledgeItem,
    Principal,
    SkillSubscription,
    WallSide,
)
from context_core.policy import PolicyEngine
from context_mcp import (
    create_codemode_mcp_server,
    create_primitive_mcp_server,
    current_principal_var,
    execute_code,
    search_sdk,
)

from conftest import mock_headers


STEWARD = mock_headers("user:fund-steward")
PUBLIC_ANALYST = mock_headers("user:public-analyst")
PRIVATE_DEAL = mock_headers("user:private-deal-team")
COMPLIANCE = mock_headers("user:compliance-above-wall")
SERVICE_CALLER = mock_headers("user:public-analyst", actor_mode="service")


def _make_principal(
    user_id: str,
    *,
    groups: list[str],
    wall_side: WallSide = WallSide.public_side,
    actor_mode: str = "obo",
    channel_mode: str = "direct",
) -> Principal:
    return Principal(
        user_id=user_id,
        display_name=user_id,
        email=f"{user_id}@meridian.local",
        groups=frozenset(groups),
        wall_side=wall_side,
        actor_mode=actor_mode,  # type: ignore[arg-type]
        channel_mode=channel_mode,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 1. Store Conformance (SQLite & OKF Markdown Vault + Runtime Hot-Swap)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skill_subscription_store_conformance_and_hotswap(tmp_path: Path) -> None:
    policy = PolicyEngine()
    sqlite_store = SqliteBitemporalStore(tmp_path / "lake.sqlite3", policy=policy)
    okf_store = OkfMarkdownVaultStore(tmp_path / "okf_vault", policy=policy)
    await sqlite_store.initialize()
    await okf_store.initialize()

    pub = _make_principal("user:public-analyst", groups=["firm-all"], wall_side=WallSide.public_side)
    priv = _make_principal(
        "user:private-deal-team",
        groups=["firm-all", "mnpi-project-cobalt", "private-credit-deal-team"],
        wall_side=WallSide.private_side,
    )

    pub_sub = SkillSubscription(
        subscription_id="sub-test-pub",
        skill_id="skill:crm-fund-mapping",
        target_type="knowledge_item",
        target_id="kf:dag-live-admin-nav",
        label="Admin NAV Contract",
        section_ids=["live-query-contract"],
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        requested_by="user:fund-steward",
    )
    priv_sub = SkillSubscription(
        subscription_id="sub-test-priv",
        skill_id="crm-fund-mapping",
        target_type="entity",
        target_id="proj:project-cobalt-lme",
        label="Project Cobalt Private Pin",
        wall_side=WallSide.private_side,
        read_acl_groups=["mnpi-project-cobalt"],
        write_acl_groups=["private-credit-deal-team"],
        requested_by="user:private-deal-team",
    )

    for store in (sqlite_store, okf_store):
        await store.upsert_skill_subscription(pub_sub)
        await store.upsert_skill_subscription(priv_sub)

        # Public analyst sees only public_side subscription; zero leakage on private_side
        pub_list = await store.list_skill_subscriptions(principal=pub, skill_id="crm-fund-mapping")
        assert [s.subscription_id for s in pub_list] == ["sub-test-pub"]
        assert await store.get_skill_subscription("sub-test-priv", principal=pub) is None

        # Private deal team sees both
        priv_list = await store.list_skill_subscriptions(principal=priv, skill_id="crm-fund-mapping")
        assert {s.subscription_id for s in priv_list} == {"sub-test-pub", "sub-test-priv"}

    # Export/import parity across store swap
    exported = await sqlite_store.export_state()
    okf_store2 = OkfMarkdownVaultStore(tmp_path / "okf_swap", policy=policy)
    await okf_store2.import_state(exported)
    swapped = await okf_store2.list_skill_subscriptions(principal=priv, skill_id="crm-fund-mapping")
    assert {s.subscription_id for s in swapped} == {"sub-test-pub", "sub-test-priv"}

    # Delete
    assert await sqlite_store.delete_skill_subscription("sub-test-pub") is True
    assert await sqlite_store.delete_skill_subscription("sub-test-pub") is False
    assert await okf_store.delete_skill_subscription("sub-test-pub") is True

    await sqlite_store.close()
    await okf_store.close()
    await okf_store2.close()


# ---------------------------------------------------------------------------
# 2. One-Call Pull (Entities, Chunks, Topics, Wiki Sections) + Pinned Drift
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pull_skill_context_rest_json_and_markdown(api_client: Any) -> None:
    # List skills catalog
    r_list = await api_client.get("/api/v1/skills", headers=PUBLIC_ANALYST)
    assert r_list.status_code == 200
    slugs = {s["skill_id"] for s in r_list.json()["skills"]}
    assert {"cashflow-wire-reconciliation", "crm-fund-mapping", "gips-portfolio-reporting"} <= slugs

    # Pull cashflow skill context: entity + pinned markdown chunk (live-query-contract)
    r_pull = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/context",
        headers=PUBLIC_ANALYST,
    )
    assert r_pull.status_code == 200
    pack = r_pull.json()
    assert pack["skill_id"] == "cashflow-wire-reconciliation"
    assert pack["item_count"] >= 2
    assert pack["receipt_id"]
    assert pack["receipt"]["receipt_sha256"]

    by_id = {it["subscription_id"]: it for it in pack["items"]}
    # Entity subscription includes has_admin_code & open conflict
    assert "sub-cashflow-alpha-offshore" in by_id
    ent_item = by_id["sub-cashflow-alpha-offshore"]
    assert ent_item["target_type"] == "entity"
    assert any(c["predicate"] == "has_admin_code" for c in ent_item["claims"])
    assert len(ent_item["conflicts"]) >= 1

    # Knowledge item chunk pin extracts ONLY `live-query-contract` section
    assert "sub-cashflow-admin-nav-dag" in by_id
    chunk_item = by_id["sub-cashflow-admin-nav-dag"]
    assert chunk_item["target_type"] == "knowledge_item"
    assert [s["section_id"] for s in chunk_item["sections"]] == ["live-query-contract"]
    assert "NAV Endpoint" in chunk_item["markdown"]
    assert "Authoritative System of Record" not in chunk_item["markdown"]

    # GIPS skill pulls pinned wiki page sections AND topic subtree
    r_gips = await api_client.get(
        "/api/v1/skills/gips-portfolio-reporting/context",
        headers=PUBLIC_ANALYST,
    )
    assert r_gips.status_code == 200
    gips_items = {it["subscription_id"]: it for it in r_gips.json()["items"]}
    assert "sub-gips-composite-wiki" in gips_items
    assert gips_items["sub-gips-composite-wiki"]["target_type"] == "wiki_page"
    assert "sub-gips-performance-topic" in gips_items
    assert gips_items["sub-gips-performance-topic"]["target_type"] == "topic"

    # Markdown negotiation
    r_md = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/context?format=markdown",
        headers=PUBLIC_ANALYST,
    )
    assert r_md.status_code == 200
    assert "text/markdown" in r_md.headers["content-type"]
    assert "# Subscribed Context Pack: `cashflow-wire-reconciliation`" in r_md.text

    # `since_epoch` reports changed=False when epoch has not moved
    cur_epoch = pack["data_epoch"]
    r_same = await api_client.get(
        f"/api/v1/skills/cashflow-wire-reconciliation/context?since_epoch={cur_epoch}",
        headers=PUBLIC_ANALYST,
    )
    assert r_same.status_code == 200
    assert r_same.json()["changed"] is False


# ---------------------------------------------------------------------------
# 3. Steward Direct Pinning vs. Skill Proposal -> Steward Approval Workflow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscription_governance_steward_vs_skill_proposal(api_client: Any) -> None:
    # A. Non-steward / skill requests a new subscription -> 202 proposed change set (not yet active)
    skill_headers = mock_headers(
        "user:public-analyst",
        extra={"X-Change-Source": "skill", "X-Agent-Id": "skill:crm-fund-mapping", "X-Run-Id": "run-sub-1"},
    )
    r_req = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=skill_headers,
        json={
            "subscription_id": "sub-crm-nav-requested",
            "target_type": "knowledge_item",
            "target_id": "kf:dag-live-admin-nav",
            "section_ids": ["live-query-contract"],
            "rationale": "CRM skill needs admin NAV query contract for LP FAQ answers",
        },
    )
    assert r_req.status_code == 202
    req_body = r_req.json()
    assert req_body["status"] == "proposed"
    assert req_body["pending_approval"] is True
    assert req_body["change_id"]
    assert req_body["approvers"] == ["steward"]
    assert req_body["scope_summary"]["within_skill_wall"] is True
    assert req_body["scope_summary"]["target_id"] == "kf:dag-live-admin-nav"

    # Must NOT be active yet, but MUST appear in pending_proposals
    r_subs = await api_client.get("/api/v1/skills/crm-fund-mapping/subscriptions", headers=STEWARD)
    assert r_subs.status_code == 200
    subs_data = r_subs.json()
    assert all(s["subscription_id"] != "sub-crm-nav-requested" for s in subs_data["subscriptions"])
    assert any(p["change_id"] == req_body["change_id"] for p in subs_data["pending_proposals"])

    # B. Steward approves the skill's subscription request -> merges and activates!
    r_app = await api_client.post(
        f"/api/v1/change-sets/{req_body['change_id']}/approve",
        headers=STEWARD,
        json={"comment": "Approved within public-side scope"},
    )
    assert r_app.status_code == 200
    assert r_app.json()["change_set"]["status"] == "merged"

    # Now active in pull_skill_context AND recorded in skill changes feed
    r_pull = await api_client.get("/api/v1/skills/crm-fund-mapping/context", headers=PUBLIC_ANALYST)
    assert r_pull.status_code == 200
    assert any(it["subscription_id"] == "sub-crm-nav-requested" for it in r_pull.json()["items"])

    r_changes = await api_client.get("/api/v1/skills/crm-fund-mapping/changes", headers=PUBLIC_ANALYST)
    assert r_changes.status_code == 200
    assert any(ev["change_kind"] == "subscription_changed" for ev in r_changes.json()["events"])

    # C. Steward directly pins a subscription -> 201 merged immediately
    r_direct = await api_client.post(
        "/api/v1/skills/crm-fund-mapping/subscriptions",
        headers=STEWARD,
        json={
            "subscription_id": "sub-crm-steward-direct",
            "target_type": "topic",
            "target_id": "client-commercial",
            "rationale": "Steward direct pin",
        },
    )
    assert r_direct.status_code == 201
    assert r_direct.json()["status"] == "merged"
    assert r_direct.json()["pending_approval"] is False

    # D. Steward directly removes a subscription -> 200 merged immediately
    r_del = await api_client.delete(
        "/api/v1/skills/crm-fund-mapping/subscriptions/sub-crm-steward-direct",
        headers=STEWARD,
    )
    assert r_del.status_code == 200
    assert r_del.json()["status"] == "merged"


# ---------------------------------------------------------------------------
# 4. MNPI Wall Isolation & Zero Existence Leakage on Subscriptions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skill_subscriptions_enforce_mnpi_wall(api_client: Any) -> None:
    # Public analyst cannot request a subscription to a private-side entity (404 zero existence leakage)
    r_leak = await api_client.post(
        "/api/v1/skills/cashflow-wire-reconciliation/subscriptions",
        headers=PUBLIC_ANALYST,
        json={
            "target_type": "entity",
            "target_id": "proj:project-cobalt-lme",
            "rationale": "Attempt cross-wall pin",
        },
    )
    assert r_leak.status_code == 404

    # Private deal team steward can pin Project Cobalt (inherits wall_side=private_side)
    r_priv = await api_client.post(
        "/api/v1/skills/cashflow-wire-reconciliation/subscriptions",
        headers=PRIVATE_DEAL,
        json={
            "subscription_id": "sub-cashflow-cobalt-private",
            "target_type": "entity",
            "target_id": "proj:project-cobalt-lme",
            "rationale": "Private-side restructuring context for authorized deal team runs",
        },
    )
    # Private deal team is in proj:project-cobalt-lme's write_acl_groups -> steward -> auto-merged
    assert r_priv.status_code == 201
    assert r_priv.json()["subscription"]["wall_side"] == "private_side"

    # Private deal team pull sees the private-side pinned item
    r_priv_pull = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/context", headers=PRIVATE_DEAL
    )
    assert r_priv_pull.status_code == 200
    assert any(
        it["subscription_id"] == "sub-cashflow-cobalt-private"
        for it in r_priv_pull.json()["items"]
    )

    # Public analyst pull MUST NOT see it anywhere (zero leakage in items, markdown, or changes)
    r_pub_pull = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/context", headers=PUBLIC_ANALYST
    )
    assert r_pub_pull.status_code == 200
    pub_pack = r_pub_pull.json()
    assert all(it["subscription_id"] != "sub-cashflow-cobalt-private" for it in pub_pack["items"])
    assert "cobalt" not in pub_pack["markdown"].lower()

    r_pub_changes = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/changes", headers=PUBLIC_ANALYST
    )
    assert r_pub_changes.status_code == 200
    assert all("cobalt" not in json.dumps(ev).lower() for ev in r_pub_changes.json()["events"])


# ---------------------------------------------------------------------------
# 5. Governed Skill Push Back Into the Lake (Observations vs Privileged Notes)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skill_push_quarantined_observation_and_privileged_review(api_client: Any) -> None:
    # Capture cursor before push
    r_before = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/changes", headers=PUBLIC_ANALYST
    )
    cursor_before = r_before.json()["cursor"]

    # 1. Low-risk observation pushed by a skill -> auto-approved quarantined (201) + notifies subscribed skill
    r_obs = await api_client.post(
        "/api/v1/skills/cashflow-wire-reconciliation/push",
        headers=PUBLIC_ANALYST,
        json={
            "title": "Wire confirmation observation",
            "rationale": "Observed T+1 Citco settlement confirmation",
            "run_id": "run-wire-42",
            "claims": [
                {
                    "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                    "predicate": "wire_settlement_note",
                    "object_value": "Citco wire confirmed T+1",
                    "epistemic_status": "unverified_observation",
                    "context_purpose": "legal_vehicle",
                }
            ],
        },
    )
    assert r_obs.status_code == 201
    obs_data = r_obs.json()
    assert obs_data["status"] == "merged"
    assert obs_data["pending_approval"] is False
    assert "cashflow-wire-reconciliation" in obs_data["notified_skills"]

    # Cursor poll catches the new change event
    r_after = await api_client.get(
        f"/api/v1/skills/cashflow-wire-reconciliation/changes?since_cursor={cursor_before}",
        headers=PUBLIC_ANALYST,
    )
    assert r_after.status_code == 200
    assert r_after.json()["count"] >= 1
    assert any(ev["change_kind"] == "claim_written" for ev in r_after.json()["events"])

    # 2. Privileged knowledge item pushed by a skill -> parked for steward review (202)
    r_note = await api_client.post(
        "/api/v1/skills/cashflow-wire-reconciliation/push",
        headers=PUBLIC_ANALYST,
        json={
            "title": "Propose wire escalation playbook update",
            "rationale": "Learned new custodian cutoff rule during run-wire-42",
            "run_id": "run-wire-42",
            "knowledge_items": [
                {
                    "slug": "custodian-cutoff-playbook",
                    "knowledge_kind": "domain_knowledge",
                    "display_name": "Custodian Wire Cutoff Playbook",
                    "body_markdown": "# Custodian Cutoff\n\n## Wire Cutoff\n\nSubmit wires before 14:00 EST.",
                    "topics": ["cashflows-liquidity"],
                }
            ],
        },
    )
    assert r_note.status_code == 202
    note_data = r_note.json()
    assert note_data["status"] == "proposed"
    assert note_data["pending_approval"] is True
    assert note_data["approvers"] == ["steward"]

    # Steward approves -> note lands in the lake and becomes pin-able!
    r_approve = await api_client.post(
        f"/api/v1/change-sets/{note_data['change_id']}/approve",
        headers=STEWARD,
        json={"comment": "Verified cutoff window with treasury ops"},
    )
    assert r_approve.status_code == 200
    assert r_approve.json()["change_set"]["status"] == "merged"

    # Pin the newly pushed note to the skill & pull its specific chunk
    r_pin = await api_client.post(
        "/api/v1/skills/cashflow-wire-reconciliation/subscriptions",
        headers=STEWARD,
        json={
            "subscription_id": "sub-cashflow-cutoff-chunk",
            "target_type": "knowledge_item",
            "target_id": "kf:custodian-cutoff-playbook",
            "section_ids": ["wire-cutoff"],
            "pin_mode": "pinned",
            "pinned_version_no": 1,
        },
    )
    assert r_pin.status_code == 201

    r_pull = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/context", headers=PUBLIC_ANALYST
    )
    by_id = {it["subscription_id"]: it for it in r_pull.json()["items"]}
    assert "sub-cashflow-cutoff-chunk" in by_id
    assert "14:00 EST" in by_id["sub-cashflow-cutoff-chunk"]["markdown"]
    assert by_id["sub-cashflow-cutoff-chunk"]["pin"]["drifted"] is False


# ---------------------------------------------------------------------------
# 6. FastMCP 4.2.6 Native Skills over MCP (SEP-2640), Tools & subscriptions/listen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fastmcp_4_2_skills_extension_and_subscriptions_listen(tmp_path: Path) -> None:
    ctx = await create_runtime_context(
        db_path=tmp_path / "mcp_test.sqlite3",
        runtime_dir=tmp_path / "runtime",
        seed_fixtures=True,
        compile_initial_snapshots=False,
    )
    try:
        mcp = create_primitive_mcp_server(ctx.mcp_runtime)

        # A. FastMCP 4.2 SEP-2640 Skills discovery + SHA-256 verified read_skill()
        async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
            entries = await client.list_skills()
            uris = {e.uri for e in entries}
            assert "skill://cashflow-wire-reconciliation/SKILL.md" in uris
            assert "skill://crm-fund-mapping/SKILL.md" in uris
            assert "skill://gips-portfolio-reporting/SKILL.md" in uris

            # read_skill() fetches manifest via skills/get, reads every file, and verifies SHA-256 digests!
            skill = await client.read_skill("skill://cashflow-wire-reconciliation/SKILL.md")
            assert skill.name == "cashflow-wire-reconciliation"
            assert "SKILL.md" in skill.files
            assert "context/index.md" in skill.files
            assert "context/sub-cashflow-alpha-offshore.md" in skill.files
            assert "context/sub-cashflow-admin-nav-dag.md" in skill.files
            nav_chunk = skill.files["context/sub-cashflow-admin-nav-dag.md"].decode("utf-8")
            assert "NAV Endpoint" in nav_chunk

            # B. MCP tool pull_skill_context + resource context://skills/{id}/context
            res = await client.call_tool(
                "pull_skill_context", {"skill_id": "cashflow-wire-reconciliation"}
            )
            assert res.structured_content is not None
            assert res.structured_content["found"] is True
            assert res.structured_content["item_count"] >= 2

            raw_res = await client.read_resource(
                "context://skills/cashflow-wire-reconciliation/context"
            )
            parsed = json.loads(raw_res[0].text)
            assert parsed["skill_id"] == "cashflow-wire-reconciliation"

            # C. FastMCP 4.2.5+ subscriptions/listen: receive ResourceUpdated when subscribed context changes
            received: list[str] = []
            bus = mcp._mcp_server.subscriptions
            assert bus is not None

            def _listener(ev: Any) -> None:
                uri = getattr(ev, "uri", None)
                if uri is not None:
                    received.append(str(uri))

            unsub = bus.subscribe(_listener)
            try:
                push_res = await client.call_tool(
                    "skill_push",
                    {
                        "skill_id": "cashflow-wire-reconciliation",
                        "rationale": "Trigger live resource invalidation cue",
                        "claims": [
                            {
                                "subject_canonical_key": "veh:alpha-credit-offshore-lp",
                                "predicate": "mcp_push_note",
                                "object_value": "Confirmed via FastMCP tool",
                                "epistemic_status": "unverified_observation",
                            }
                        ],
                    },
                )
                assert push_res.structured_content["status"] == "merged"
                assert "context://skills/cashflow-wire-reconciliation/context" in received
                assert "skill://cashflow-wire-reconciliation/SKILL.md" in received
            finally:
                unsub()

        # D. subscriptions/listen security gate blocks unauthorized / unknown resource URIs uniformly
        from context_mcp.skill_provider import make_subscriptions_listen_gate

        gate = make_subscriptions_listen_gate(ctx.mcp_runtime)

        class _FakeCtx:
            def __init__(self, method: str, uris: list[str]) -> None:
                self.method = method
                self.params = {"notifications": {"resourceSubscriptions": uris}}

        async def _ok_next(_c: Any) -> str:
            return "allowed"

        # Authorized skill URI passes
        assert (
            await gate(
                _FakeCtx("subscriptions/listen", ["context://skills/cashflow-wire-reconciliation/context"]),
                _ok_next,
            )
            == "allowed"
        )

        # Unknown/unauthorized URI rejected with uniform message naming no URI
        with pytest.raises(MCPError) as exc_info:
            await gate(
                _FakeCtx("subscriptions/listen", ["context://skills/nonexistent-secret/context"]),
                _ok_next,
            )
        assert exc_info.value.error.message == "not permitted to watch the requested resources"

        # Service identity cannot watch context://memory/me
        svc_principal = _make_principal(
            "user:public-analyst", groups=["firm-all"], actor_mode="service"
        )
        tok = current_principal_var.set(svc_principal)
        try:
            with pytest.raises(MCPError) as svc_exc:
                await gate(
                    _FakeCtx("subscriptions/listen", ["context://memory/me"]),
                    _ok_next,
                )
            assert svc_exc.value.error.message == "not permitted to watch the requested resources"
        finally:
            current_principal_var.reset(tok)
    finally:
        await ctx.close()


# ---------------------------------------------------------------------------
# 7. Code Mode Integration (search_sdk & execute_code)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codemode_skill_pull_and_push(tmp_path: Path) -> None:
    ctx = await create_runtime_context(
        db_path=tmp_path / "cm_test.sqlite3",
        runtime_dir=tmp_path / "runtime",
        seed_fixtures=True,
        compile_initial_snapshots=False,
    )
    try:
        pub = ctx.auth.directory.resolve_mock_principal("user:public-analyst")
        sdk = search_sdk("skill", principal=pub, policy=ctx.registry.policy)
        names = {m["name"] for m in sdk["methods"]}
        assert {
            "pullSkillContext",
            "listSkillSubscriptions",
            "subscribeSkillContext",
            "unsubscribeSkillContext",
            "skillPush",
        } <= names

        res = await execute_code(
            """
            const pack = await lake.pullSkillContext("cashflow-wire-reconciliation");
            const pushed = await lake.skillPush({
              skill_id: "cashflow-wire-reconciliation",
              rationale: "Code Mode skill observation",
              claims: [{
                subject_canonical_key: "veh:alpha-credit-offshore-lp",
                predicate: "codemode_note",
                object_value: "Verified inside sandbox",
                epistemic_status: "unverified_observation"
              }]
            });
            return { items: pack.item_count, push_status: pushed.status };
            """,
            runtime=ctx.mcp_runtime,
            principal=pub,
            timeout_ms=5000,
        )
        assert res["ok"] is True, res.get("error")
        assert res["result"]["items"] >= 2
        assert res["result"]["push_status"] == "merged"
    finally:
        await ctx.close()
