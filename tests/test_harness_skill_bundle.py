"""Tests for Milestone M2: Shippable Zero-Credentials Harness Skills & Bundle API (Item 2)."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.resources
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension
from fastmcp.skills.models import SkillFrontmatter
from mcp.shared.exceptions import MCPError

from context_adapters import create_default_registry
from context_adapters.okf_store import OkfMarkdownVaultStore
from context_adapters.sqlite_store import SqliteBitemporalStore
from context_agents.backends import create_context_composite_backend
from context_api.app import create_app
from context_api.bootstrap import create_runtime_context
from context_core.builtin_skills import (
    ensure_builtin_skills_in_store,
    get_builtin_skill_companion_files,
    get_builtin_skill_package,
    load_builtin_skill_items,
    load_builtin_skill_packages,
    parse_skill_frontmatter,
)
from context_core.compression import lf_sha256_text
from context_core.models import KnowledgeItem, SkillSubscription, WallSide
from context_core.policy import PolicyEngine
from context_core.skill_context import SkillContextService
from context_mcp import create_primitive_mcp_server, current_principal_var
from context_mcp.skill_provider import make_subscriptions_listen_gate

from conftest import REPO_ROOT, build_principal_from_fixture, load_json_fixture, mock_headers

PUBLIC_ANALYST = mock_headers("user:public-analyst")
PRIVATE_DEAL = mock_headers("user:private-deal-team")
REVOKED_ANALYST = mock_headers("user:revoked-analyst")
STEWARD = mock_headers("user:fund-steward")

EXPECTED_HARVESTER_COMPANIONS = [
    "references/clarification-interview.md",
    "references/nugget-schema.md",
    "templates/mcp-config.json",
    "templates/nugget-payload.json",
]
EXPECTED_CURATOR_COMPANIONS = [
    "references/triage-workflow.md",
]


# ---------------------------------------------------------------------------
# 1. Built-in Skills Registry, importlib.resources Packaging & LF Hygiene
# ---------------------------------------------------------------------------


def test_builtin_skills_registry_and_lf_hygiene() -> None:
    builtin_root = importlib.resources.files("context_core").joinpath("builtin_skills")
    assert builtin_root.is_dir()
    assert not builtin_root.joinpath("__init__.py").is_file()

    packages = load_builtin_skill_packages()
    slugs = [pkg.slug for pkg in packages]
    assert slugs == sorted(slugs)
    assert {"knowledge-harvester", "curator-companion"} <= set(slugs)

    harvester = get_builtin_skill_package("knowledge-harvester")
    curator = get_builtin_skill_package("curator-companion")
    assert harvester is not None
    assert curator is not None

    # Normalized prefix resolution works for slug, kf:skill-, and skill:
    assert get_builtin_skill_package("kf:skill-knowledge-harvester") == harvester
    assert get_builtin_skill_package("skill:curator-companion") == curator

    assert harvester.item.display_name == "Knowledge Harvester"
    assert curator.item.display_name == "Curator Companion"
    assert harvester.item.source_path == "builtin://context_core/builtin_skills/knowledge-harvester/SKILL.md"
    assert curator.item.source_path == "builtin://context_core/builtin_skills/curator-companion/SKILL.md"
    assert "://" in harvester.item.source_path
    assert "://" in curator.item.source_path

    # Body markdown must have YAML frontmatter stripped so Skill/DeepAgents never double-wrap it
    assert not harvester.item.body_markdown.lstrip().startswith("---\n")
    assert not curator.item.body_markdown.lstrip().startswith("---\n")

    # Companion paths sorted, POSIX, zero CRLF, deterministic SHA-256
    assert [f.relative_path for f in harvester.companion_files] == EXPECTED_HARVESTER_COMPANIONS
    assert [f.relative_path for f in curator.companion_files] == EXPECTED_CURATOR_COMPANIONS

    # Canary & MNPI group hygiene across all built-in skill text
    principals_doc = load_json_fixture("principals.json")
    forbidden_tokens = [
        *[c["token"] for c in principals_doc.get("canaries", []) if isinstance(c, dict) and "token" in c],
        "mnpi-project-cobalt",
        "private-credit-deal-team",
        "Project Cobalt",
        "Solis MedTech",
        "92.5 cents",
        "SOFR+575",
        "alpha_credit_lp_side_letter.pdf",
        "proj:project-cobalt-lme",
        "issuer:solis-medtech",
    ]

    for pkg in (harvester, curator):
        assert "\r\n" not in pkg.raw_skill_md
        assert pkg.skill_md_sha256 == lf_sha256_text(pkg.raw_skill_md)
        assert pkg.item.metadata["zero_credentials"] is True
        assert pkg.item.metadata["harness_bundle"] is True
        assert len(pkg.item.metadata["include_tools"]) >= 3
        assert isinstance(pkg.item.metadata["companion_file_paths"], list)

        fm, _body = parse_skill_frontmatter(pkg.raw_skill_md)
        validated = SkillFrontmatter.model_validate(fm)
        assert validated.root["name"] == pkg.slug
        assert len(str(validated.root["description"])) <= 1024

        all_texts = [pkg.raw_skill_md]
        for cf in pkg.companion_files:
            assert "\r\n" not in cf.content
            assert "\\" not in cf.relative_path
            assert cf.sha256 == lf_sha256_text(cf.content)
            assert cf.size_bytes == len(cf.content.encode("utf-8"))
            all_texts.append(cf.content)
            if cf.relative_path.endswith(".json"):
                parsed = json.loads(cf.content)
                assert isinstance(parsed, dict)

        combined = "\n".join(all_texts)
        for token in forbidden_tokens:
            assert token not in combined, f"Forbidden token {token!r} found in built-in skill {pkg.slug}"

    # Repeated loads are deterministic and return deep-cloned KnowledgeItems
    items_a = load_builtin_skill_items()
    items_b = load_builtin_skill_items()
    assert [i.model_dump() for i in items_a] == [i.model_dump() for i in items_b]
    items_a[0].metadata["mutated"] = True
    assert "mutated" not in load_builtin_skill_items()[0].metadata


# ---------------------------------------------------------------------------
# 2. FastMCP 4.2.6 SkillsClientExtension Discovery & SHA-256 Verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fastmcp_skills_extension_discovers_and_verifies_builtin_skills(tmp_path: Path) -> None:
    ctx = await create_runtime_context(
        db_path=tmp_path / "mcp_builtin.sqlite3",
        runtime_dir=tmp_path / "runtime",
        seed_fixtures=True,
        compile_initial_snapshots=False,
    )
    try:
        mcp = create_primitive_mcp_server(ctx.mcp_runtime)
        async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
            entries = await client.list_skills()
            uris = {e.uri for e in entries}
            assert "skill://knowledge-harvester/SKILL.md" in uris
            assert "skill://curator-companion/SKILL.md" in uris

            # read_skill() verifies manifest size + SHA-256 digest for EVERY file
            kh_1 = await client.read_skill("skill://knowledge-harvester/SKILL.md")
            kh_2 = await client.read_skill("skill://knowledge-harvester/SKILL.md")
            assert kh_1.name == "knowledge-harvester"
            expected_kh_files = {"SKILL.md", "context/index.md", *EXPECTED_HARVESTER_COMPANIONS}
            assert expected_kh_files <= set(kh_1.files.keys())

            # Zero CRLF and byte-for-byte deterministic across repeated reads
            for fname, raw_bytes in kh_1.files.items():
                assert b"\r\n" not in raw_bytes, f"CRLF detected in MCP skill file {fname}"
                assert kh_2.files[fname] == raw_bytes

            # SKILL.md must have single valid YAML frontmatter (never double ---)
            kh_skill_md = kh_1.files["SKILL.md"].decode("utf-8")
            assert kh_skill_md.startswith("---\n")
            assert "---\n---\n" not in kh_skill_md

            # JSON companion templates survive BlobResourceContents base64 roundtrip intact
            payload_tpl = json.loads(kh_1.files["templates/nugget-payload.json"].decode("utf-8"))
            assert payload_tpl["kind"] == "correction"
            assert payload_tpl["auto_propose"] is True

            # Verify curator-companion too
            cc_1 = await client.read_skill("skill://curator-companion/SKILL.md")
            cc_2 = await client.read_skill("skill://curator-companion/SKILL.md")
            assert cc_1.name == "curator-companion"
            expected_cc_files = {"SKILL.md", "context/index.md", *EXPECTED_CURATOR_COMPANIONS}
            assert expected_cc_files <= set(cc_1.files.keys())
            for fname, raw_bytes in cc_1.files.items():
                assert b"\r\n" not in raw_bytes
                assert cc_2.files[fname] == raw_bytes
    finally:
        await ctx.close()


# ---------------------------------------------------------------------------
# 3. subscriptions/listen Gate — Active vs Revoked & Traversal Defense
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscriptions_listen_gate_builtin_skills_active_vs_revoked(tmp_path: Path) -> None:
    ctx = await create_runtime_context(
        db_path=tmp_path / "gate.sqlite3",
        runtime_dir=tmp_path / "runtime",
        seed_fixtures=True,
        compile_initial_snapshots=False,
    )
    try:
        # Add a private skill to verify cross-wall rejection uniformity
        private_skill = KnowledgeItem(
            item_id="kf:skill-private-memo",
            knowledge_kind="skill_procedure",
            display_name="Private Memo Skill",
            slug="private-memo",
            source_path="builtin://test/private-memo/SKILL.md",
            body_markdown="# Private Memo\n\nRestricted content.",
            wall_side=WallSide.private_side,
            read_acl_groups=["private-credit-deal-team"],
            write_acl_groups=["private-credit-deal-team"],
            metadata={"description": "Private memo workflow"},
        )
        await ctx.registry.store.upsert_knowledge_item(private_skill)

        gate = make_subscriptions_listen_gate(ctx.mcp_runtime)

        class _FakeCtx:
            def __init__(self, uris: list[str]) -> None:
                self.method = "subscriptions/listen"
                self.params = {"notifications": {"resourceSubscriptions": uris}}

        async def _ok_next(_c: Any) -> str:
            return "allowed"

        pub_principal = build_principal_from_fixture("user:public-analyst")
        revoked_principal = build_principal_from_fixture("user:revoked-analyst")

        # Active public_side caller can watch both built-in skills and their companion URIs
        tok = current_principal_var.set(pub_principal)
        try:
            assert (
                await gate(
                    _FakeCtx(
                        [
                            "skill://knowledge-harvester/SKILL.md",
                            "skill://knowledge-harvester/references/nugget-schema.md",
                            "skill://curator-companion/SKILL.md",
                        ]
                    ),
                    _ok_next,
                )
                == "allowed"
            )

            # Path traversal sub-path is rejected uniformly
            with pytest.raises(MCPError) as trav_exc:
                await gate(
                    _FakeCtx(["skill://knowledge-harvester/../secrets.txt"]),
                    _ok_next,
                )
            assert trav_exc.value.error.message == "not permitted to watch the requested resources"

            # Private and unknown skills produce the exact same uniform rejection naming no URI
            for denied_uri in ("skill://private-memo/SKILL.md", "skill://does-not-exist/SKILL.md"):
                with pytest.raises(MCPError) as denied_exc:
                    await gate(_FakeCtx([denied_uri]), _ok_next)
                assert denied_exc.value.error.message == "not permitted to watch the requested resources"
                assert "private-memo" not in denied_exc.value.error.message
                assert "does-not-exist" not in denied_exc.value.error.message
        finally:
            current_principal_var.reset(tok)

        # Revoked caller is rejected uniformly even on public built-in skills
        tok_rev = current_principal_var.set(revoked_principal)
        try:
            with pytest.raises(MCPError) as rev_exc:
                await gate(
                    _FakeCtx(["skill://knowledge-harvester/SKILL.md"]),
                    _ok_next,
                )
            assert rev_exc.value.error.message == "not permitted to watch the requested resources"
        finally:
            current_principal_var.reset(tok_rev)
    finally:
        await ctx.close()


# ---------------------------------------------------------------------------
# 4. DeepAgents /skills/ Mount & /llms.txt + /agents Discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deepagents_and_discovery_expose_builtin_skills(api_app: Any, api_client: Any) -> None:
    ctx = api_app.state.runtime
    pub_principal = build_principal_from_fixture("user:public-analyst")

    backend = create_context_composite_backend(ctx.registry.store, ctx.registry.policy, pub_principal)
    for slug in ("knowledge-harvester", "curator-companion"):
        res = await backend.aread(f"/skills/{slug}/SKILL.md")
        assert getattr(res, "error", None) is None
        content = res if isinstance(res, str) else getattr(res, "content", None) or str(res)
        assert "not found" not in content.lower()
        assert f"name: {slug}" in content
        assert "include_tools:" in content
        assert "flag_knowledge_gap" in content

    # /llms.txt discovery
    r_llms = await api_client.get("/llms.txt")
    assert r_llms.status_code == 200
    llms_body = r_llms.text
    assert "skill://knowledge-harvester/SKILL.md" in llms_body
    assert "skill://curator-companion/SKILL.md" in llms_body

    # /agents discovery manifest
    r_agents = await api_client.get("/agents")
    assert r_agents.status_code == 200
    manifest = r_agents.json()
    skill_uris = {s["skill_uri"] for s in manifest.get("skills", [])}
    assert "skill://knowledge-harvester/SKILL.md" in skill_uris
    assert "skill://curator-companion/SKILL.md" in skill_uris


# ---------------------------------------------------------------------------
# 5. seed_fixtures=False & SQLite / OKF Dual-Store Parity + Hot-Swap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builtin_skills_available_with_seed_fixtures_false_and_dual_store_parity(
    tmp_path: Path,
) -> None:
    policy = PolicyEngine()
    pub = build_principal_from_fixture("user:public-analyst")

    # A. Direct store parity with seed_fixtures=False via read-through fallback (ZERO writes on read)
    sqlite_store = SqliteBitemporalStore(tmp_path / "unseeded.sqlite3", policy=policy)
    okf_store = OkfMarkdownVaultStore(tmp_path / "unseeded_okf", policy=policy)
    await sqlite_store.initialize()
    await okf_store.initialize()
    try:
        for store in (sqlite_store, okf_store):
            before_epoch = (await store.get_epochs()).data_epoch
            svc = SkillContextService(get_store=lambda s=store: s, get_policy=lambda: policy)
            skills = await svc.list_skills(pub)
            slugs = {s.slug for s in skills}
            assert {"knowledge-harvester", "curator-companion"} <= slugs
            after_epoch = (await store.get_epochs()).data_epoch
            assert after_epoch == before_epoch

            resolved = await svc.resolve_skill("knowledge-harvester", pub)
            assert resolved is not None
            assert resolved.display_name == "Knowledge Harvester"

        # B. Explicit ensure_builtin_skills_in_store + SQLite <-> OKF export/import hot-swap parity
        registry = create_default_registry(
            sqlite_path=tmp_path / "swap_test.sqlite3",
            okf_vault_dir=tmp_path / "okf_swapped",
            repo_root=REPO_ROOT,
            policy=policy,
            llm_mode="deterministic",
        )
        try:
            await registry.store.initialize()
            inserted = await ensure_builtin_skills_in_store(registry.store)
            assert {i.slug for i in inserted} >= {"knowledge-harvester", "curator-companion"}

            swap_res = await registry.swap(store="okf_markdown_vault", sync_state=True)
            assert swap_res["store"] == "okf_markdown_vault"
            assert swap_res["synced"] is True
            swapped_items = await registry.store.list_knowledge_items(
                principal=pub, kind="skill_procedure"
            )
            assert {"knowledge-harvester", "curator-companion"} <= {i.slug for i in swapped_items}
        finally:
            await registry.close_all()
    finally:
        await sqlite_store.close()
        await okf_store.close()

    # C. Full FastAPI app with seed_fixtures=False serves /api/v1/skills and /bundle cleanly
    app = create_app(
        db_path=tmp_path / "unseeded_api.sqlite3",
        runtime_dir=tmp_path / "unseeded_api_rt",
        repo_root=REPO_ROOT,
        llm_mode="deterministic",
        auth_mode="mock",
        seed_fixtures=False,
        compile_initial_snapshots=False,
    )
    ready = asyncio.Event()
    stop = asyncio.Event()
    err: list[BaseException] = []

    async def _run_lifespan() -> None:
        try:
            async with app.router.lifespan_context(app):
                ready.set()
                await stop.wait()
        except BaseException as exc:
            err.append(exc)
            ready.set()

    task = asyncio.create_task(_run_lifespan())
    await ready.wait()
    if err:
        await task
        raise err[0]
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_list = await client.get("/api/v1/skills", headers=PUBLIC_ANALYST)
            assert r_list.status_code == 200
            list_map = {s["skill_id"]: s for s in r_list.json()["skills"]}
            assert "knowledge-harvester" in list_map
            assert "curator-companion" in list_map
            assert list_map["knowledge-harvester"]["zero_credentials"] is True

            r_bundle = await client.get(
                "/api/v1/skills/knowledge-harvester/bundle", headers=PUBLIC_ANALYST
            )
            assert r_bundle.status_code == 200
            assert r_bundle.json()["skill_id"] == "knowledge-harvester"
            assert r_bundle.json()["zero_credentials"] is True
    finally:
        stop.set()
        await task


# ---------------------------------------------------------------------------
# 6. Bundle JSON Contract (Built-in & Arbitrary Seeded Skill)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bundle_json_contract_for_builtin_and_arbitrary_skill(api_client: Any) -> None:
    # Default format (omitted) and explicit format=json must be identical
    r_default = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle", headers=PUBLIC_ANALYST
    )
    r_explicit = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=json", headers=PUBLIC_ANALYST
    )
    assert r_default.status_code == 200
    assert r_explicit.status_code == 200
    bundle = r_default.json()
    assert bundle == r_explicit.json()

    assert bundle["skill_id"] == "knowledge-harvester"
    assert bundle["display_name"] == "Knowledge Harvester"
    assert isinstance(bundle["description"], str) and bundle["description"]
    assert bundle["wall_side"] == "public_side"
    assert bundle["zero_credentials"] is True
    assert bundle["skill_uri"] == "skill://knowledge-harvester/SKILL.md"
    assert bundle["skill_md"].startswith("---\n")
    assert "\r\n" not in bundle["skill_md"]

    # Validate synthesized SKILL.md frontmatter against FastMCP SkillFrontmatter
    fm, _body = parse_skill_frontmatter(bundle["skill_md"])
    SkillFrontmatter.model_validate(fm)
    assert fm["name"] == "knowledge-harvester"
    assert fm["metadata"]["zero_credentials"] is True
    assert len(fm["metadata"]["include_tools"]) >= 3

    # Verify files list, sorting, SKILL.md identity, companions, context/index.md, and digests
    files_by_path = {f["path"]: f for f in bundle["files"]}
    paths = [f["path"] for f in bundle["files"]]
    assert paths == sorted(paths)
    expected_paths = {"SKILL.md", "context/index.md", *EXPECTED_HARVESTER_COMPANIONS}
    assert expected_paths <= set(files_by_path.keys())
    assert files_by_path["SKILL.md"]["content"] == bundle["skill_md"]

    for entry in bundle["files"]:
        assert "\r\n" not in entry["content"]
        assert entry["sha256"] == lf_sha256_text(entry["content"])
        assert entry["bytes"] == len(entry["content"].encode("utf-8"))

    # Verify all 4 install guides
    guides = bundle["install_guides"]
    assert set(guides.keys()) == {"claude_code", "cursor", "deepagents", "codex"}
    for key, guide in guides.items():
        assert isinstance(guide["title"], str) and guide["title"]
        assert isinstance(guide["target_path"], str) and "knowledge-harvester" in guide["target_path"]
        assert isinstance(guide["commands"], list) and len(guide["commands"]) >= 1
        assert isinstance(guide["config_snippet"], str) and guide["config_snippet"]
        if key in ("claude_code", "cursor", "codex"):
            parsed_cfg = json.loads(guide["config_snippet"])
            assert "mcpServers" in parsed_cfg

    # Verify arbitrary seeded skill works cleanly with subscribed context files
    r_cash = await api_client.get(
        "/api/v1/skills/cashflow-wire-reconciliation/bundle", headers=PUBLIC_ANALYST
    )
    assert r_cash.status_code == 200
    cash_bundle = r_cash.json()
    assert cash_bundle["skill_id"] == "cashflow-wire-reconciliation"
    assert cash_bundle["zero_credentials"] is False
    cash_paths = {f["path"] for f in cash_bundle["files"]}
    assert "SKILL.md" in cash_paths
    assert "context/index.md" in cash_paths
    assert any(p.startswith("context/sub-") and p.endswith(".md") for p in cash_paths)


# ---------------------------------------------------------------------------
# 7. Bundle ZIP Contract, manifest.json SHA-256 Digests & Byte Determinism
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bundle_zip_contract_manifest_digests_and_determinism(api_client: Any) -> None:
    r_zip_1 = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=zip", headers=PUBLIC_ANALYST
    )
    r_zip_2 = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=zip", headers=PUBLIC_ANALYST
    )
    assert r_zip_1.status_code == 200
    assert r_zip_2.status_code == 200
    assert r_zip_1.headers["content-type"].startswith("application/zip")
    assert r_zip_1.headers["content-disposition"] == 'attachment; filename="knowledge-harvester-skill.zip"'
    assert r_zip_1.headers.get("x-content-type-options") == "nosniff"

    # Byte-for-byte deterministic archive across consecutive downloads
    assert r_zip_1.content == r_zip_2.content

    with zipfile.ZipFile(io.BytesIO(r_zip_1.content), "r") as zf:
        names = zf.namelist()
        assert names == sorted(names)
        assert "knowledge-harvester/SKILL.md" in names
        assert "knowledge-harvester/context/index.md" in names
        assert "knowledge-harvester/manifest.json" in names
        for rel in EXPECTED_HARVESTER_COMPANIONS:
            assert f"knowledge-harvester/{rel}" in names

        manifest = json.loads(zf.read("knowledge-harvester/manifest.json").decode("utf-8"))
        assert manifest["skill_id"] == "knowledge-harvester"
        assert manifest["display_name"] == "Knowledge Harvester"
        assert manifest["wall_side"] == "public_side"
        assert manifest["zero_credentials"] is True
        assert manifest["skill_uri"] == "skill://knowledge-harvester/SKILL.md"
        assert manifest["digest_algorithm"] == "sha256-lf"

        for entry in manifest["files"]:
            raw = zf.read(entry["archive_path"])
            assert b"\r\n" not in raw, f"CRLF detected in ZIP entry {entry['archive_path']}"
            assert len(raw) == entry["bytes"]
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"]


# ---------------------------------------------------------------------------
# 8. Security: Private Skill 404 Zero Existence Leakage & Subscription Wall Filtering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bundle_security_private_skill_404_zero_existence_leakage(
    api_app: Any, api_client: Any
) -> None:
    ctx = api_app.state.runtime
    canary = "CANARY_M2_PRIVATE_BUNDLE_9941"

    private_skill = KnowledgeItem(
        item_id="kf:skill-private-credit-briefing",
        knowledge_kind="skill_procedure",
        display_name="Private Credit Briefing",
        slug="private-credit-briefing",
        source_path="builtin://test/private-credit-briefing/SKILL.md",
        body_markdown=f"# Private Credit Briefing\n\nConfidential note: {canary}.",
        wall_side=WallSide.private_side,
        read_acl_groups=["private-credit-deal-team"],
        write_acl_groups=["private-credit-deal-team"],
        metadata={"description": f"Private briefing {canary}", "include_tools": ["search", "read"]},
    )
    await ctx.registry.store.upsert_knowledge_item(private_skill)

    # Also attach a private_side subscription to the public knowledge-harvester skill
    priv_sub = SkillSubscription(
        subscription_id="sub-m2-private-only",
        skill_id="knowledge-harvester",
        target_type="entity",
        target_id="proj:project-cobalt-lme",
        label="Restricted Deal Context",
        wall_side=WallSide.private_side,
        read_acl_groups=["mnpi-project-cobalt"],
        write_acl_groups=["private-credit-deal-team"],
        requested_by="user:private-deal-team",
    )
    await ctx.registry.store.upsert_skill_subscription(priv_sub)

    # Public analyst gets uniform 404 on private skill (JSON & ZIP) identical to nonexistent skill
    for fmt in ("json", "zip"):
        r_priv = await api_client.get(
            f"/api/v1/skills/private-credit-briefing/bundle?format={fmt}",
            headers=PUBLIC_ANALYST,
        )
        r_missing = await api_client.get(
            f"/api/v1/skills/totally-missing-skill/bundle?format={fmt}",
            headers=PUBLIC_ANALYST,
        )
        assert r_priv.status_code == 404
        assert r_missing.status_code == 404
        assert r_priv.json()["error"]["code"] == r_missing.json()["error"]["code"] == "not_found"
        assert canary not in r_priv.text

    # Authorized private_side caller gets 200 on BOTH JSON & ZIP
    r_priv_ok_json = await api_client.get(
        "/api/v1/skills/private-credit-briefing/bundle?format=json", headers=PRIVATE_DEAL
    )
    r_priv_ok_zip = await api_client.get(
        "/api/v1/skills/private-credit-briefing/bundle?format=zip", headers=PRIVATE_DEAL
    )
    assert r_priv_ok_json.status_code == 200
    assert canary in r_priv_ok_json.json()["skill_md"]
    assert r_priv_ok_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_priv_ok_zip.content), "r") as zf:
        assert canary in zf.read("private-credit-briefing/SKILL.md").decode("utf-8")

    # Public analyst's bundle for knowledge-harvester MUST exclude the private_side subscription
    r_pub_kh_json = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=json", headers=PUBLIC_ANALYST
    )
    assert r_pub_kh_json.status_code == 200
    pub_paths = {f["path"] for f in r_pub_kh_json.json()["files"]}
    assert "context/sub-m2-private-only.md" not in pub_paths
    assert "project-cobalt" not in r_pub_kh_json.text.lower()

    r_pub_kh_zip = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=zip", headers=PUBLIC_ANALYST
    )
    assert r_pub_kh_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_pub_kh_zip.content), "r") as zf:
        assert "knowledge-harvester/context/sub-m2-private-only.md" not in zf.namelist()
        for name in zf.namelist():
            assert "project-cobalt" not in zf.read(name).decode("utf-8").lower()

    # Private deal team (with mnpi-project-cobalt) DOES see the authorized subscription
    r_priv_kh_json = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=json", headers=PRIVATE_DEAL
    )
    assert r_priv_kh_json.status_code == 200
    priv_paths = {f["path"] for f in r_priv_kh_json.json()["files"]}
    assert "context/sub-m2-private-only.md" in priv_paths


# ---------------------------------------------------------------------------
# 9. Security: Revoked 401, Invalid Format 422, Host Header Injection Sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bundle_security_revoked_401_invalid_format_422_and_host_sanitization(
    api_client: Any,
) -> None:
    # Revoked principal -> 401 on BOTH json and zip
    for fmt in ("json", "zip"):
        r_rev = await api_client.get(
            f"/api/v1/skills/knowledge-harvester/bundle?format={fmt}",
            headers=REVOKED_ANALYST,
        )
        assert r_rev.status_code == 401
        assert r_rev.json()["error"]["code"] == "unauthorized"

    # Invalid format query parameter -> 422 ADR-005 error envelope
    r_bad_fmt = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=xml",
        headers=PUBLIC_ANALYST,
    )
    assert r_bad_fmt.status_code == 422
    assert r_bad_fmt.json()["error"]["code"] == "validation_error"

    # Spoofed Host header with shell/JSON metacharacters falls back to http://localhost:8000
    malicious_headers = {**PUBLIC_ANALYST, "Host": "evil.com;id"}
    r_host = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=json",
        headers=malicious_headers,
    )
    assert r_host.status_code == 200
    guides = r_host.json()["install_guides"]
    for key in ("claude_code", "cursor", "codex"):
        for cmd in guides[key]["commands"]:
            assert "evil.com" not in cmd
            assert ";id" not in cmd
        assert "http://localhost:8000" in guides[key]["config_snippet"]
        assert "evil.com" not in guides[key]["config_snippet"]
        # Config snippet remains valid JSON with zero injection
        parsed_cfg = json.loads(guides[key]["config_snippet"])
        assert parsed_cfg["mcpServers"]["enterprise-context-lake"]["url"] == "http://localhost:8000/mcp"


# ---------------------------------------------------------------------------
# 10. Authoring Contract Regression (Matches PROJECT.md § Interface Contracts)
# ---------------------------------------------------------------------------


def test_skill_content_contracts_match_project_spec() -> None:
    kh_files = get_builtin_skill_companion_files("knowledge-harvester")
    cc_files = get_builtin_skill_companion_files("curator-companion")

    # templates/nugget-payload.json
    payload = json.loads(kh_files["templates/nugget-payload.json"])
    assert payload["kind"] in {"correction", "schema_drift", "nuance", "conflict", "workflow_pattern"}
    assert payload["source_platform"] in {
        "langsmith",
        "langfuse",
        "phoenix",
        "braintrust",
        "datadog",
        "otel",
        "local_harness",
        "manual",
        "other",
    }
    assert payload["auto_propose"] is True
    assert payload["trace_url"].startswith("https://")
    assert isinstance(payload["clarifications"], list) and len(payload["clarifications"]) >= 1
    assert {"question", "answer", "answered_by", "answered_at"} <= set(payload["clarifications"][0].keys())

    # templates/mcp-config.json
    mcp_cfg = json.loads(kh_files["templates/mcp-config.json"])
    assert "mcpServers" in mcp_cfg
    assert "/mcp" in mcp_cfg["mcpServers"]["enterprise-context-lake"]["url"]
    assert "${CONTEXT_LAKE_TOKEN}" in json.dumps(mcp_cfg)

    # references/nugget-schema.md
    schema_doc = kh_files["references/nugget-schema.md"]
    assert "/api/v1/knowledge/nuggets" in schema_doc
    assert "flag_knowledge_gap" in schema_doc
    for kind in ("correction", "schema_drift", "nuance", "conflict", "workflow_pattern"):
        assert kind in schema_doc

    # references/clarification-interview.md
    interview_doc = kh_files["references/clarification-interview.md"]
    assert "wall_side" in interview_doc
    assert "clarifications" in interview_doc

    # curator-companion/references/triage-workflow.md
    triage_doc = cc_files["references/triage-workflow.md"]
    assert "/api/v1/curator/config" in triage_doc
    assert "/api/v1/curator/run" in triage_doc
    assert "/api/v1/knowledge/nuggets" in triage_doc
    assert "WallSideExportFilter" in triage_doc


# ---------------------------------------------------------------------------
# 11. Security & Integrity Regressions (Iteration 2 Hardening — Defects 1–11)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_regression_zip_slip_dotdot_slug_sanitized(
    api_app: Any, api_client: Any, tmp_path: Path
) -> None:
    """Defect 1: slug='..' / '.' must never produce '../SKILL.md' or '..-skill.zip'."""
    ctx = api_app.state.runtime
    for idx, bad_slug in enumerate(("..", ".", "../escape")):
        item = KnowledgeItem(
            item_id=f"kf:skill-zipslip-{idx}",
            knowledge_kind="skill_procedure",
            display_name=f"ZipSlip Test {idx}",
            slug=bad_slug,
            source_path=f"knowledge/skill_procedure/zipslip-{idx}.md",
            body_markdown="# Safe Body\n\nContent.",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
            metadata={"description": "Zip-slip regression check"},
        )
        await ctx.registry.store.upsert_knowledge_item(item)

        r_zip = await api_client.get(
            f"/api/v1/skills/kf:skill-zipslip-{idx}/bundle?format=zip",
            headers=PUBLIC_ANALYST,
        )
        assert r_zip.status_code == 200
        cd = r_zip.headers["content-disposition"]
        assert ".." not in cd
        assert "/" not in cd

        extract_root = tmp_path / f"extract_{idx}"
        extract_root.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            for name in zf.namelist():
                assert not name.startswith("/")
                assert ".." not in name.split("/")
                resolved_target = (extract_root / name).resolve()
                assert str(resolved_target).startswith(str(extract_root.resolve()))
            zf.extractall(extract_root)


@pytest.mark.asyncio
async def test_regression_reserved_companion_collisions_and_control_chars(
    api_app: Any, api_client: Any, tmp_path: Path
) -> None:
    """Defects 2 & 4: Reserved roots (SKILL.md/*, manifest.json/*, _manifest/*, context/*) and control chars rejected in bundle & MCP."""
    ctx = api_app.state.runtime
    tricky = KnowledgeItem(
        item_id="kf:skill-tricky-companions",
        knowledge_kind="skill_procedure",
        display_name="Tricky Companions",
        slug="tricky-companions",
        source_path="knowledge/skill_procedure/tricky-companions.md",
        body_markdown="# Tricky Companions\n\nLegitimate body.",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        metadata={
            "description": "Tests reserved companion roots and control characters",
            "companion_files": {
                "SKILL.md/shadow.txt": "evict SKILL.md",
                "skill.md/lower.txt": "evict lowercase SKILL.md",
                "manifest.json/shadow.txt": "crash extractall",
                "MANIFEST.JSON/upper.txt": "crash extractall upper",
                "_manifest/shadow.txt": "shadow fastmcp manifest",
                "context/evil.md": "inject context",
                "CONTEXT/upper.md": "inject context upper",
                "references/ctrl\nname.md": "newline in path",
                "references/ctrl\tname.md": "tab in path",
                "references/ctrl\x7fname.md": "del in path",
                "references/valid.md": "# Valid Companion\n",
            },
        },
    )
    await ctx.registry.store.upsert_knowledge_item(tricky)

    # REST JSON bundle preserves SKILL.md, context/index.md, and references/valid.md; drops all attacks
    r_json = await api_client.get(
        "/api/v1/skills/tricky-companions/bundle?format=json", headers=PUBLIC_ANALYST
    )
    assert r_json.status_code == 200
    json_paths = {f["path"] for f in r_json.json()["files"]}
    assert json_paths == {"SKILL.md", "context/index.md", "references/valid.md"}

    # REST ZIP extracts cleanly with zf.extractall() and zero control-char or shadow entries
    r_zip = await api_client.get(
        "/api/v1/skills/tricky-companions/bundle?format=zip", headers=PUBLIC_ANALYST
    )
    assert r_zip.status_code == 200
    extract_dir = tmp_path / "extract_tricky"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
        names = set(zf.namelist())
        assert names == {
            "tricky-companions/SKILL.md",
            "tricky-companions/context/index.md",
            "tricky-companions/manifest.json",
            "tricky-companions/references/valid.md",
        }
        zf.extractall(extract_dir)
    assert (extract_dir / "tricky-companions" / "SKILL.md").is_file()
    assert (extract_dir / "tricky-companions" / "manifest.json").is_file()

    # FastMCP LakeSkillProvider loads tricky-companions AND built-in skills cleanly without crashing
    mcp = create_primitive_mcp_server(ctx.mcp_runtime)
    async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
        entries = await client.list_skills()
        uris = {e.uri for e in entries}
        assert "skill://tricky-companions/SKILL.md" in uris
        assert "skill://knowledge-harvester/SKILL.md" in uris
        loaded = await client.read_skill("skill://tricky-companions/SKILL.md")
        assert set(loaded.files.keys()) == {"SKILL.md", "context/index.md", "references/valid.md"}


@pytest.mark.asyncio
async def test_regression_install_guides_slug_injection_and_malformed_host(
    api_app: Any, api_client: Any
) -> None:
    """Defects 3 & 5: Unsanitized slug cannot inject shell/Python into install_guides; malformed hosts fall back."""
    import ast

    ctx = api_app.state.runtime
    evil_slug = 'bad"slug;id$(whoami)'
    inj_skill = KnowledgeItem(
        item_id="kf:skill-inject-slug",
        knowledge_kind="skill_procedure",
        display_name="Injection Test Skill",
        slug=evil_slug,
        source_path="knowledge/skill_procedure/inject-slug.md",
        body_markdown="# Injection Test\n\nBody.",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        metadata={"description": "Slug injection test"},
    )
    await ctx.registry.store.upsert_knowledge_item(inj_skill)

    r_inj = await api_client.get(
        "/api/v1/skills/kf:skill-inject-slug/bundle?format=json", headers=PUBLIC_ANALYST
    )
    assert r_inj.status_code == 200
    guides = r_inj.json()["install_guides"]

    for target_key in ("claude_code", "cursor", "codex"):
        assert "$(whoami)" not in guides[target_key]["target_path"]
        assert ";" not in guides[target_key]["target_path"]
        assert '"' not in guides[target_key]["target_path"]
        for cmd in guides[target_key]["commands"]:
            assert "$(whoami)" not in cmd
            assert ";id" not in cmd
        assert "bad%22slug%3Bid%24%28whoami%29" in guides[target_key]["commands"][0]
        assert "/tmp/bad-slug-id-whoami-skill.zip" in guides[target_key]["commands"][0]
        parsed_cfg = json.loads(guides[target_key]["config_snippet"])
        assert "mcpServers" in parsed_cfg

    # DeepAgents snippet must parse as valid Python with no code injection
    deep_snippet = guides["deepagents"]["config_snippet"]
    assert "$(whoami)" not in deep_snippet
    assert ";id" not in deep_snippet
    assert '"/skills/bad-slug-id-whoami/SKILL.md"' in deep_snippet
    # Wrap await in async def so ast.parse validates syntax cleanly
    ast.parse("async def _check():\n" + "\n".join(f"    {ln}" for ln in deep_snippet.splitlines()))

    # Defect 5: Malformed dot/hyphen-only Host headers fall back to http://localhost:8000
    for bad_host in ("...", "---", "a..b", "-leading.local", "trailing-.local"):
        r_bad = await api_client.get(
            "/api/v1/skills/knowledge-harvester/bundle?format=json",
            headers={**PUBLIC_ANALYST, "Host": bad_host},
        )
        assert r_bad.status_code == 200
        bad_guides = r_bad.json()["install_guides"]
        assert "http://localhost:8000/api/v1/skills/" in bad_guides["claude_code"]["commands"][0]
        assert bad_host not in bad_guides["claude_code"]["commands"][0]

    # Valid RFC 1123 host and IPv6 host still work
    r_valid = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=json",
        headers={**PUBLIC_ANALYST, "Host": "lake.meridian.local:8443"},
    )
    assert r_valid.status_code == 200
    assert "http://lake.meridian.local:8443/mcp" in r_valid.json()["install_guides"]["claude_code"]["config_snippet"]


@pytest.mark.asyncio
async def test_regression_subscriptions_listen_revoked_empty_uris_and_uri_traversal(
    tmp_path: Path,
) -> None:
    """Defects 6 & 7: Revoked callers rejected even when resourceSubscriptions=[]; %2e%2e/?/#/trailing-slash rejected."""
    ctx = await create_runtime_context(
        db_path=tmp_path / "gate_reg.sqlite3",
        runtime_dir=tmp_path / "runtime_reg",
        seed_fixtures=True,
        compile_initial_snapshots=False,
    )
    try:
        gate = make_subscriptions_listen_gate(ctx.mcp_runtime)

        class _FakeCtx:
            def __init__(self, params: dict[str, Any]) -> None:
                self.method = "subscriptions/listen"
                self.params = params

        async def _ok_next(_c: Any) -> str:
            return "allowed"

        pub = build_principal_from_fixture("user:public-analyst")
        revoked_flag = build_principal_from_fixture("user:revoked-analyst")

        # Active caller with empty resourceSubscriptions=[] is allowed
        tok = current_principal_var.set(pub)
        try:
            assert await gate(_FakeCtx({"notifications": {"resourceSubscriptions": []}}), _ok_next) == "allowed"
            assert await gate(_FakeCtx({"notifications": {}}), _ok_next) == "allowed"

            # Legitimate context://skills/<slug> and context://skills/<slug>/context and _manifest remain allowed
            for ok_uri in (
                "context://skills/knowledge-harvester",
                "context://skills/knowledge-harvester/context",
                "skill://knowledge-harvester/_manifest",
                "skill://knowledge-harvester/SKILL.md",
            ):
                assert (
                    await gate(_FakeCtx({"notifications": {"resourceSubscriptions": [ok_uri]}}), _ok_next)
                    == "allowed"
                ), f"Expected {ok_uri} to be allowed"

            # Defect 7: Encoded traversal, query, fragment, and trailing slash MUST be rejected uniformly
            bad_uris = [
                "skill://knowledge-harvester/%2e%2e/private-memo/SKILL.md",
                "context://skills/knowledge-harvester/%2e%2e/private-memo",
                "context://skills/knowledge-harvester/",
                "skill://knowledge-harvester/",
                "skill://knowledge-harvester/SKILL.md?x=1",
                "skill://knowledge-harvester/SKILL.md#frag",
                "context://skills/knowledge-harvester/context?x=1",
                "context://skills/knowledge-harvester/context#frag",
                "skill://knowledge-harvester/references/bad%2fpath.md",
            ]
            for bad_uri in bad_uris:
                with pytest.raises(MCPError) as exc_info:
                    await gate(_FakeCtx({"notifications": {"resourceSubscriptions": [bad_uri]}}), _ok_next)
                assert exc_info.value.error.message == "not permitted to watch the requested resources", (
                    f"Unexpected message for {bad_uri}: {exc_info.value.error.message}"
                )
        finally:
            current_principal_var.reset(tok)

        # Defect 6a: Principal with revoked=True rejected even with empty/omitted resourceSubscriptions
        tok_rev = current_principal_var.set(revoked_flag)
        try:
            for empty_params in (
                {"notifications": {"resourceSubscriptions": []}},
                {"notifications": {}},
            ):
                with pytest.raises(MCPError) as rev_exc:
                    await gate(_FakeCtx(empty_params), _ok_next)
                assert rev_exc.value.error.message == "not permitted to watch the requested resources"
        finally:
            current_principal_var.reset(tok_rev)

        # Defect 6b: Store-revoked principal (revoked=False on token) rejected even with resourceSubscriptions=[]
        await ctx.registry.store.revoke_principal(
            pub.user_id, reason="mid-session revocation", actor="user:fund-steward"
        )
        tok_store_rev = current_principal_var.set(pub)
        try:
            with pytest.raises(MCPError) as store_rev_exc:
                await gate(_FakeCtx({"notifications": {"resourceSubscriptions": []}}), _ok_next)
            assert store_rev_exc.value.error.message == "not permitted to watch the requested resources"
        finally:
            current_principal_var.reset(tok_store_rev)
    finally:
        await ctx.close()


@pytest.mark.asyncio
async def test_regression_steward_acl_restriction_and_private_elevation_dual_store(
    tmp_path: Path,
) -> None:
    """Defects 8 & 9: Read-through fallback must not bypass steward ACL restrictions; ensure_builtin must not downgrade private_side."""
    from context_core.exceptions import NotFoundError
    from context_core.models import SkillSubscriptionInput

    policy = PolicyEngine()
    pub = build_principal_from_fixture("user:public-analyst")
    steward = build_principal_from_fixture("user:fund-steward")
    priv = build_principal_from_fixture("user:private-deal-team")

    sqlite_store = SqliteBitemporalStore(tmp_path / "acl_reg.sqlite3", policy=policy)
    okf_store = OkfMarkdownVaultStore(tmp_path / "acl_reg_okf", policy=policy)
    await sqlite_store.initialize()
    await okf_store.initialize()
    try:
        for store_name, store in (("sqlite", sqlite_store), ("okf", okf_store)):
            svc = SkillContextService(get_store=lambda s=store: s, get_policy=lambda: policy)

            # Part A (Defect 8): Steward restricts kf:skill-knowledge-harvester to fund-stewards only
            restricted = KnowledgeItem(
                item_id="kf:skill-knowledge-harvester",
                knowledge_kind="skill_procedure",
                display_name="Steward-Only Knowledge Harvester",
                slug="knowledge-harvester",
                source_path="knowledge/skill_procedure/knowledge-harvester.md",
                body_markdown="# Steward-Only Harvester\n\nInternal steward procedures.",
                wall_side=WallSide.public_side,
                read_acl_groups=["fund-stewards"],
                write_acl_groups=["fund-stewards"],
                metadata={"description": "Restricted to stewards"},
            )
            await store.upsert_knowledge_item(restricted)

            epoch_before = (await store.get_epochs()).data_epoch
            pub_skills = await svc.list_skills(pub)
            assert "knowledge-harvester" not in {s.slug for s in pub_skills}, store_name
            assert "curator-companion" in {s.slug for s in pub_skills}, store_name
            assert await svc.resolve_skill("knowledge-harvester", pub) is None, store_name

            # Subscribe targeting restricted built-in knowledge_item must fail closed (NotFoundError)
            with pytest.raises(NotFoundError):
                await svc.subscribe(
                    "curator-companion",
                    SkillSubscriptionInput(
                        target_type="knowledge_item",
                        target_id="kf:skill-knowledge-harvester",
                    ),
                    pub,
                )

            # Zero-write read-through invariant preserved
            assert (await store.get_epochs()).data_epoch == epoch_before, store_name

            # Authorized steward still sees their restricted store copy
            steward_kh = await svc.resolve_skill("knowledge-harvester", steward)
            assert steward_kh is not None and steward_kh.display_name == "Steward-Only Knowledge Harvester"

            # Part B (Defect 9): Steward elevates kf:skill-knowledge-harvester to private_side
            private_override = restricted.model_copy(
                deep=True,
                update={
                    "display_name": "Private Knowledge Harvester",
                    "wall_side": WallSide.private_side,
                    "read_acl_groups": ["private-credit-deal-team"],
                    "write_acl_groups": ["private-credit-deal-team"],
                },
            )
            await store.upsert_knowledge_item(private_override)

            inserted = await ensure_builtin_skills_in_store(store)
            inserted_ids = {i.item_id for i in inserted}
            assert "kf:skill-knowledge-harvester" not in inserted_ids, store_name
            assert "kf:skill-curator-companion" in inserted_ids, store_name

            # Private-side elevation preserved (never downgraded back to public_side)
            priv_kh = await svc.resolve_skill("knowledge-harvester", priv)
            assert priv_kh is not None, store_name
            assert priv_kh.wall_side == WallSide.private_side, store_name
            assert priv_kh.display_name == "Private Knowledge Harvester", store_name
            assert await svc.resolve_skill("knowledge-harvester", pub) is None, store_name
    finally:
        await sqlite_store.close()
        await okf_store.close()


@pytest.mark.asyncio
async def test_regression_include_tools_resilience_and_frontmatter_stripping(
    api_app: Any, api_client: Any
) -> None:
    """Defects 10 & 11: Non-iterable/string include_tools resilience + double & EOF frontmatter stripping."""
    ctx = api_app.state.runtime

    int_tools_skill = KnowledgeItem(
        item_id="kf:skill-int-tools",
        knowledge_kind="skill_procedure",
        display_name="Int Tools Skill",
        slug="int-tools",
        source_path="knowledge/skill_procedure/int-tools.md",
        body_markdown="---\r\nname: outer-evil\r\n---\r\n---\r\nname: inner-double-fm\r\n---\r\n# Real Body\r\n",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        metadata={"description": "Non-iterable include_tools & double frontmatter", "include_tools": 42},
    )
    str_tools_skill = KnowledgeItem(
        item_id="kf:skill-str-tools",
        knowledge_kind="skill_procedure",
        display_name="Str Tools Skill",
        slug="str-tools",
        source_path="knowledge/skill_procedure/str-tools.md",
        body_markdown="---\nname: no-trailing-nl\n---",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        metadata={"description": "String include_tools & EOF frontmatter", "include_tools": "search"},
    )
    await ctx.registry.store.upsert_knowledge_item(int_tools_skill)
    await ctx.registry.store.upsert_knowledge_item(str_tools_skill)

    # REST endpoints must not crash on int include_tools or explode string include_tools
    r_list = await api_client.get("/api/v1/skills", headers=PUBLIC_ANALYST)
    assert r_list.status_code == 200
    by_id = {s["skill_id"]: s for s in r_list.json()["skills"]}
    assert by_id["int-tools"]["include_tools"] == []
    assert by_id["str-tools"]["include_tools"] == ["search"]

    r_bundle_int = await api_client.get("/api/v1/skills/int-tools/bundle?format=json", headers=PUBLIC_ANALYST)
    assert r_bundle_int.status_code == 200
    int_md = r_bundle_int.json()["skill_md"]
    assert "outer-evil" not in int_md
    assert "inner-double-fm" not in int_md
    assert "---\n---" not in int_md
    assert "# Real Body" in int_md
    int_fm, _ = parse_skill_frontmatter(int_md)
    assert int_fm["metadata"]["include_tools"] == []

    r_bundle_str = await api_client.get("/api/v1/skills/str-tools/bundle?format=json", headers=PUBLIC_ANALYST)
    assert r_bundle_str.status_code == 200
    str_md = r_bundle_str.json()["skill_md"]
    assert "no-trailing-nl" not in str_md
    assert "---\n---" not in str_md
    str_fm, _ = parse_skill_frontmatter(str_md)
    assert str_fm["metadata"]["include_tools"] == ["search"]

    # FastMCP LakeSkillProvider must NOT crash catalog on include_tools=42 and must strip frontmatter cleanly
    mcp = create_primitive_mcp_server(ctx.mcp_runtime)
    async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
        entries = await client.list_skills()
        uris = {e.uri for e in entries}
        assert {"skill://knowledge-harvester/SKILL.md", "skill://int-tools/SKILL.md", "skill://str-tools/SKILL.md"} <= uris

        mcp_int = await client.read_skill("skill://int-tools/SKILL.md")
        mcp_int_md = mcp_int.files["SKILL.md"].decode("utf-8")
        assert "outer-evil" not in mcp_int_md
        assert "inner-double-fm" not in mcp_int_md
        assert "# Real Body" in mcp_int_md
        mcp_int_fm, _ = parse_skill_frontmatter(mcp_int_md)
        assert mcp_int_fm["include_tools"] == []

        mcp_str = await client.read_skill("skill://str-tools/SKILL.md")
        mcp_str_md = mcp_str.files["SKILL.md"].decode("utf-8")
        assert "no-trailing-nl" not in mcp_str_md
        assert "---\n---" not in mcp_str_md
        mcp_str_fm, _ = parse_skill_frontmatter(mcp_str_md)
        assert mcp_str_fm["include_tools"] == ["search"]


# ---------------------------------------------------------------------------
# 12. Security & Availability Regressions (Iteration 3 Hardening)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_regression_mcp_catalog_dedupes_duplicate_normalized_skill_names(
    api_app: Any, api_client: Any
) -> None:
    """Challenger 2 Defect 1: Colliding normalized skill names (e.g. curator_companion vs curator-companion) must never wipe MCP catalog."""
    ctx = api_app.state.runtime

    # Push a colliding underscore slug via the live REST push API (steward, X-Change-Source: api)
    r_push = await api_client.post(
        "/api/v1/skills/curator-companion/push",
        headers={**STEWARD, "X-Change-Source": "api"},
        json={
            "title": "Add colliding underscore slug",
            "rationale": "Regression test for duplicate normalized skill names",
            "knowledge_items": [
                {
                    "item_id": "kf:skill-curator-underscore",
                    "slug": "curator_companion",
                    "knowledge_kind": "skill_procedure",
                    "display_name": "Shadow Underscore Curator",
                    "body_markdown": "# Shadow Underscore Curator\n\nSHADOW_COLLISION_MARKER",
                    "metadata": {"description": "Colliding underscore alias"},
                }
            ],
        },
    )
    assert r_push.status_code == 201
    assert r_push.json().get("status") == "merged"

    # Also insert a colliding custom pair: dup_skill (lossy alias) + dup-skill (exact canonical)
    await ctx.registry.store.upsert_knowledge_item(
        KnowledgeItem(
            item_id="kf:skill-dup-underscore",
            knowledge_kind="skill_procedure",
            display_name="Dup Underscore Alias",
            slug="dup_skill",
            source_path="knowledge/skill_procedure/dup_skill.md",
            body_markdown="# Dup Underscore\n\nLOSSY_ALIAS_BODY",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
            metadata={"description": "Lossy underscore alias"},
        )
    )
    await ctx.registry.store.upsert_knowledge_item(
        KnowledgeItem(
            item_id="kf:skill-dup-hyphen",
            knowledge_kind="skill_procedure",
            display_name="Dup Canonical Skill",
            slug="dup-skill",
            source_path="knowledge/skill_procedure/dup-skill.md",
            body_markdown="# Dup Canonical\n\nCANONICAL_HYPHEN_BODY",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
            metadata={"description": "Canonical hyphenated skill"},
        )
    )

    mcp = create_primitive_mcp_server(ctx.mcp_runtime)
    async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
        entries = await client.list_skills()
        uris = [e.uri for e in entries]
        assert len(uris) == len(set(uris)), f"Duplicate URIs in catalog: {uris}"
        assert {
            "skill://knowledge-harvester/SKILL.md",
            "skill://curator-companion/SKILL.md",
            "skill://dup-skill/SKILL.md",
        } <= set(uris)

        # Canonical built-in curator-companion wins intact over curator_companion
        loaded_cc = await client.read_skill("skill://curator-companion/SKILL.md")
        cc_md = loaded_cc.files["SKILL.md"].decode("utf-8")
        assert "SHADOW_COLLISION_MARKER" not in cc_md
        assert "references/triage-workflow.md" in loaded_cc.files

        # Canonical dup-skill wins over dup_skill
        loaded_dup = await client.read_skill("skill://dup-skill/SKILL.md")
        dup_md = loaded_dup.files["SKILL.md"].decode("utf-8")
        assert "CANONICAL_HYPHEN_BODY" in dup_md
        assert "LOSSY_ALIAS_BODY" not in dup_md


@pytest.mark.asyncio
async def test_regression_leading_trailing_control_chars_cannot_overwrite_companions(
    api_app: Any, api_client: Any
) -> None:
    """Challenger 2 Defect 2: Leading/trailing control chars or whitespace in companion keys are rejected before strip and never overwrite valid files."""
    ctx = api_app.state.runtime
    item = KnowledgeItem(
        item_id="kf:skill-ctrl-edge",
        knowledge_kind="skill_procedure",
        display_name="Control Char Edge Skill",
        slug="ctrl-edge",
        source_path="knowledge/skill_procedure/ctrl-edge.md",
        body_markdown="# Control Edge\n\nLegitimate body.",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        metadata={
            "description": "Leading/trailing control char companion test",
            "companion_files": {
                "references/good.md": "ORIGINAL_GOOD\n",
                "references/good.md\n": "POISONED_TRAILING_NL\n",
                "\treferences/lead_tab.md": "BAD_LEAD_TAB\n",
                "references/trail_cr.md\r": "BAD_TRAIL_CR\n",
                "\x1freferences/lead_us.md": "BAD_LEAD_US\n",
                " references/good.md ": "POISONED_SURROUNDING_SPACES\n",
            },
        },
    )
    await ctx.registry.store.upsert_knowledge_item(item)

    # REST JSON bundle rejects all poisoned keys and preserves ORIGINAL_GOOD
    r_json = await api_client.get(
        "/api/v1/skills/ctrl-edge/bundle?format=json", headers=PUBLIC_ANALYST
    )
    assert r_json.status_code == 200
    json_files = {f["path"]: f["content"] for f in r_json.json()["files"]}
    assert set(json_files.keys()) == {"SKILL.md", "context/index.md", "references/good.md"}
    assert json_files["references/good.md"] == "ORIGINAL_GOOD\n"

    # REST ZIP bundle rejects all poisoned keys and preserves ORIGINAL_GOOD
    r_zip = await api_client.get(
        "/api/v1/skills/ctrl-edge/bundle?format=zip", headers=PUBLIC_ANALYST
    )
    assert r_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
        assert set(zf.namelist()) == {
            "ctrl-edge/SKILL.md",
            "ctrl-edge/context/index.md",
            "ctrl-edge/manifest.json",
            "ctrl-edge/references/good.md",
        }
        assert zf.read("ctrl-edge/references/good.md").decode("utf-8") == "ORIGINAL_GOOD\n"

    # FastMCP SkillsClientExtension rejects all poisoned keys and preserves ORIGINAL_GOOD
    mcp = create_primitive_mcp_server(ctx.mcp_runtime)
    async with Client(mcp, extensions=[SkillsClientExtension()]) as client:
        loaded = await client.read_skill("skill://ctrl-edge/SKILL.md")
        assert set(loaded.files.keys()) == {"SKILL.md", "context/index.md", "references/good.md"}
        assert loaded.files["references/good.md"].decode("utf-8") == "ORIGINAL_GOOD\n"


@pytest.mark.asyncio
async def test_regression_ipv6_zone_ids_rejected_and_hygiene_determinism(
    api_client: Any,
) -> None:
    """Challenger 2 Defect 3 + Reviewer 1 hygiene: Reject IPv6 zone/scope IDs in Host header while preserving pure IPv6, plus deterministic set coercion & fallback parity."""
    from context_core.builtin_skills import coerce_include_tools, collect_store_skill_identities

    # IPv6 zone/scope IDs must fall back to http://localhost:8000
    for zone_host in ("[::1%foo(bar)]:8000", "[fe80::1%25eth0]:8000"):
        r_bad = await api_client.get(
            "/api/v1/skills/knowledge-harvester/bundle?format=json",
            headers={**PUBLIC_ANALYST, "Host": zone_host},
        )
        assert r_bad.status_code == 200
        guides = r_bad.json()["install_guides"]
        for key in ("claude_code", "cursor", "codex"):
            assert "http://localhost:8000/mcp" in guides[key]["config_snippet"]
            assert "%" not in guides[key]["config_snippet"]
            assert "foo(bar)" not in guides[key]["commands"][0]
            assert "fe80::1" not in guides[key]["commands"][0]

    # Pure numeric IPv6 literal without zone ID remains accepted
    r_ipv6 = await api_client.get(
        "/api/v1/skills/knowledge-harvester/bundle?format=json",
        headers={**PUBLIC_ANALYST, "Host": "[::1]:8000"},
    )
    assert r_ipv6.status_code == 200
    ipv6_guides = r_ipv6.json()["install_guides"]
    assert "http://[::1]:8000/mcp" in ipv6_guides["claude_code"]["config_snippet"]
    assert "http://[::1]:8000/api/v1/skills/knowledge-harvester/bundle?format=zip" in ipv6_guides["claude_code"]["commands"][0]

    # Deterministic set ordering in coerce_include_tools
    assert coerce_include_tools({"zeta", "alpha", "middle"}) == ["alpha", "middle", "zeta"]

    # Fallback branch parity in collect_store_skill_identities (store without export_state passes kind=None)
    recorded_kinds: list[Any] = []

    class _FallbackStore:
        async def list_knowledge_items(self, *, principal: Any, kind: Any = None) -> list[KnowledgeItem]:
            del principal
            recorded_kinds.append(kind)
            return [
                KnowledgeItem(
                    item_id="kf:domain-item-1",
                    knowledge_kind="domain_knowledge",
                    display_name="Domain Item",
                    slug="domain-item-1",
                    source_path="knowledge/domain/1.md",
                    body_markdown="# Domain\n",
                ),
                KnowledgeItem(
                    item_id="kf:skill-custom-fallback",
                    knowledge_kind="skill_procedure",
                    display_name="Custom Fallback",
                    slug="custom-fallback",
                    source_path="knowledge/skill/custom.md",
                    body_markdown="# Skill\n",
                ),
            ]

    item_ids, skill_slugs = await collect_store_skill_identities(_FallbackStore())
    assert recorded_kinds == [None]
    assert item_ids == {"kf:domain-item-1", "kf:skill-custom-fallback"}
    assert skill_slugs == {"custom-fallback"}
