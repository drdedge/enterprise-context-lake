"""Oracle 3: Hexagonal Adapter Conformance Suite (pytest + Hypothesis).

Executes the EXACT SAME behavioral contract suite via parametrization against:
  - BOTH StorePort adapters: SqliteBitemporalStore AND OkfMarkdownVaultStore
  - BOTH RetrievalPort adapters: LexicalManifestRetriever AND FacetGraphRetriever
Plus:
  - Hypothesis property-based tests for bitemporal windows and ACL/wall_side matrices
  - OKF v0.2 vault invariants (POSIX '/' paths, LF-normalized SHA-256, _index.md <= 200 lines)
  - Live runtime adapter hot-swap via GET/PUT /api/v1/config/adapters
"""

from __future__ import annotations

import asyncio
import inspect
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from conftest import (
    FIXTURES_DIR,
    build_principal_from_fixture,
    mock_headers,
    parse_utc,
    resolve_symbol,
)


def _instantiate_store(adapter_kind: str, base_dir: Path, policy: Any) -> Any:
    if adapter_kind == "sqlite_bitemporal":
        cls = resolve_symbol(
            [
                ("context_adapters.sqlite_store", "SqliteBitemporalStore"),
                ("context_adapters.stores.sqlite", "SqliteBitemporalStore"),
                ("context_adapters", "SqliteBitemporalStore"),
            ]
        )
        db_path = base_dir / "conformance.sqlite3"
        sig = inspect.signature(cls)
        kw: dict[str, Any] = {}
        for k, v in (("db_path", db_path), ("database_path", db_path), ("path", db_path), ("policy", policy)):
            if k in sig.parameters:
                kw[k] = v
        return cls(**kw) if kw else cls(db_path)

    if adapter_kind == "okf_markdown_vault":
        cls = resolve_symbol(
            [
                ("context_adapters.okf_store", "OkfMarkdownVaultStore"),
                ("context_adapters.okf_vault", "OkfMarkdownVaultStore"),
                ("context_adapters.stores.okf", "OkfMarkdownVaultStore"),
                ("context_adapters", "OkfMarkdownVaultStore"),
            ]
        )
        vault_dir = base_dir / "okf_vault"
        sig = inspect.signature(cls)
        kw = {}
        for k, v in (("vault_dir", vault_dir), ("root_dir", vault_dir), ("base_dir", vault_dir), ("path", vault_dir), ("policy", policy)):
            if k in sig.parameters:
                kw[k] = v
        return cls(**kw) if kw else cls(vault_dir)

    raise ValueError(f"Unknown store adapter: {adapter_kind}")


def _instantiate_retriever(retriever_kind: str, store: Any, policy: Any) -> Any:
    if retriever_kind == "lexical_manifest":
        cls = resolve_symbol(
            [
                ("context_adapters.lexical_retriever", "LexicalManifestRetriever"),
                ("context_adapters.retrieval.lexical", "LexicalManifestRetriever"),
                ("context_adapters.retrievers", "LexicalManifestRetriever"),
                ("context_adapters", "LexicalManifestRetriever"),
            ]
        )
    elif retriever_kind == "facet_graph":
        cls = resolve_symbol(
            [
                ("context_adapters.facet_graph_retriever", "FacetGraphRetriever"),
                ("context_adapters.retrieval.facet_graph", "FacetGraphRetriever"),
                ("context_adapters.retrievers", "FacetGraphRetriever"),
                ("context_adapters", "FacetGraphRetriever"),
            ]
        )
    else:
        raise ValueError(f"Unknown retriever adapter: {retriever_kind}")

    sig = inspect.signature(cls)
    kw: dict[str, Any] = {}
    for k, v in (("store", store), ("policy", policy)):
        if k in sig.parameters:
            kw[k] = v
    return cls(**kw) if kw else cls(store)


async def _seed(store: Any) -> None:
    seed_fn = resolve_symbol(
        [
            ("context_core.seed", "seed_store_from_fixtures"),
            ("context_core.seeder", "seed_store_from_fixtures"),
            ("context_core.seed", "seed_fixtures"),
            ("context_core.seeder", "seed_fixtures"),
            ("context_core", "seed_store_from_fixtures"),
            ("context_core", "seed_fixtures"),
        ]
    )
    if inspect.iscoroutinefunction(seed_fn):
        sig = inspect.signature(seed_fn)
        if "fixtures_dir" in sig.parameters:
            await seed_fn(store, fixtures_dir=FIXTURES_DIR)
        else:
            await seed_fn(store)
    else:
        seed_fn(store)


@pytest.fixture(params=["sqlite_bitemporal", "okf_markdown_vault"])
async def seeded_store(request, tmp_path: Path):
    """Yields each seeded StorePort adapter identically, with guaranteed teardown."""
    PolicyEngine = resolve_symbol(
        [
            ("context_core.policy", "PolicyEngine"),
            ("context_adapters.policy", "PolicyEngine"),
            ("context_core", "PolicyEngine"),
        ]
    )
    policy = PolicyEngine()
    adapter_kind = request.param
    sub_dir = tmp_path / adapter_kind
    sub_dir.mkdir(parents=True, exist_ok=True)
    store = _instantiate_store(adapter_kind, sub_dir, policy)
    try:
        await store.initialize()
        await _seed(store)
        yield adapter_kind, store, policy, sub_dir
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_store_bitemporal_and_restatement_conformance(seeded_store) -> None:
    """Identical bitemporal replay semantics across SqliteBitemporalStore & OkfMarkdownVaultStore."""
    _kind, store, _policy, _sub_dir = seeded_store
    steward = build_principal_from_fixture("user:fund-steward")

    # 1. Pre-restatement Q4 2025 NAV
    pre_claims = await store.query_claims(
        principal=steward,
        subject_ids=["ent:grp-alpha-gips"],
        predicates=["composite_nav_usd"],
        as_of=parse_utc("2025-12-31T23:59:59Z"),
        recorded_as_of=parse_utc("2026-01-20T00:00:00Z"),
    )
    assert len(pre_claims) == 1
    assert pre_claims[0].claim_id == "clm-q4-2025-nav-prelim"
    assert pre_claims[0].object_value == "1284500000"

    # 2. Post-restatement Q4 2025 NAV
    post_claims = await store.query_claims(
        principal=steward,
        subject_ids=["ent:grp-alpha-gips"],
        predicates=["composite_nav_usd"],
        as_of=parse_utc("2025-12-31T23:59:59Z"),
        recorded_as_of=parse_utc("2026-02-25T00:00:00Z"),
    )
    assert len(post_claims) == 1
    assert post_claims[0].claim_id == "clm-q4-2025-nav-restated"
    assert post_claims[0].object_value == "1281900000"

    # 3. Pre-rename 2024 legal display name
    pre_name = await store.query_claims(
        principal=steward,
        subject_ids=["ent:veh-alpha-offshore"],
        predicates=["legal_display_name"],
        as_of=parse_utc("2024-06-15T00:00:00Z"),
        recorded_as_of=parse_utc("2024-06-20T00:00:00Z"),
    )
    assert len(pre_name) == 1
    assert pre_name[0].object_value == "Meridian Opportunistic Credit Offshore LP"


@pytest.mark.asyncio
async def test_store_acl_wall_evidence_and_memory_conformance(seeded_store) -> None:
    """Identical ACL, wall_side, split evidence redaction, topics, conflicts & personal memory across both stores."""
    kind, store, _policy, sub_dir = seeded_store
    pub = build_principal_from_fixture("user:public-analyst", channel_mode="direct")
    deal = build_principal_from_fixture("user:private-deal-team", channel_mode="direct")
    pm_direct = build_principal_from_fixture("user:pm-credit", channel_mode="direct")
    pm_shared = build_principal_from_fixture("user:pm-credit", channel_mode="shared")
    steward = build_principal_from_fixture("user:fund-steward", channel_mode="direct")

    # 1. Wall & ACL zero-leakage
    assert await store.get_entity("proj:project-cobalt-lme", principal=pub) is None
    assert await store.get_entity("issuer:solis-medtech", principal=pub) is None
    assert await store.get_entity("proj:project-cobalt-lme", principal=deal) is not None
    assert await store.get_entity("issuer:solis-medtech", principal=deal) is not None

    # 2. Split claim-vs-evidence redaction
    pub_clm = await store.get_claim("clm-admin-code-custodian", principal=pub)
    assert pub_clm is not None
    assert pub_clm.object_value == "ADM-904X"
    assert pub_clm.evidence_redacted is True
    assert pub_clm.evidence_redaction_label == "Restricted — Request Access"
    assert pub_clm.provenance.evidence_uri is None
    assert pub_clm.provenance.excerpt is None

    stew_clm = await store.get_claim("clm-admin-code-custodian", principal=steward)
    assert stew_clm is not None
    assert stew_clm.evidence_redacted is False
    assert stew_clm.provenance.evidence_uri == "fixtures/uploads/alpha_credit_lp_side_letter.pdf"

    # 3. Conflict preservation & non-overwrite
    conflicts = await store.list_conflicts(principal=steward, status="open")
    assert any(c.conflict_set_id == "conflict-alpha-admin-code-3way" and len(c.claim_ids) == 3 for c in conflicts)

    # 4. Dynamic Topics CRUD + ACL-filtered attachments
    Topic = resolve_symbol([("context_core.models", "Topic")])
    TopicPatchInput = resolve_symbol([("context_core.models", "TopicPatchInput")])
    new_topic = Topic(
        topic_id="topic:test-conformance-subtopic",
        slug="test-conformance-subtopic",
        pref_label="Conformance Subtopic",
        alt_labels=["Conf Sub"],
        broader_topic_id="topic:financial",
        topic_kind="emergent_candidate",
        owner_group="fund-stewards",
        status="proposed",
    )
    await store.upsert_topic(new_topic)
    patched = await store.update_topic(
        "topic:test-conformance-subtopic",
        TopicPatchInput(status="active", pref_label="Conformance Subtopic Active"),
        principal=steward,
    )
    assert patched.status == "active"
    assert patched.pref_label == "Conformance Subtopic Active"

    pub_att = await store.list_topic_attachments(principal=pub, topic_id="topic:lme-restructuring")
    deal_att = await store.list_topic_attachments(principal=deal, topic_id="topic:lme-restructuring")
    assert len(pub_att) < len(deal_att)

    # 5. Personal Memory CRUD & shared-channel isolation
    MemoryUpsertInput = resolve_symbol([("context_core.models", "MemoryUpsertInput")])
    pm_notes = await store.list_memories(principal=pm_direct)
    assert any(m.memory_id == "mem-pm-credit-001" for m in pm_notes)
    assert await store.list_memories(principal=pm_shared) == []
    assert not any(m.memory_id == "mem-pm-credit-001" for m in await store.list_memories(principal=pub))

    created = await store.upsert_memory(
        MemoryUpsertInput(
            scope_type="user",
            key="conformance-note",
            content="Temporary conformance note",
            tags=["test"],
        ),
        principal=pm_direct,
    )
    assert await store.get_memory(created.memory_id, principal=pm_direct) is not None
    assert await store.get_memory(created.memory_id, principal=pub) is None
    assert await store.delete_memory(created.memory_id, principal=pm_direct) is True

    # 6. OKF v0.2 vault hygiene checks when running on OkfMarkdownVaultStore
    if kind == "okf_markdown_vault":
        vault_dir = sub_dir / "okf_vault"
        md_files = list(vault_dir.rglob("*.md"))
        assert len(md_files) >= 5, f"Expected OKF markdown notes in {vault_dir}"
        for mf in md_files:
            raw = mf.read_bytes()
            assert b"\r\n" not in raw, f"CRLF detected in OKF note {mf}"
            if mf.name == "_index.md":
                assert len(raw.decode("utf-8").splitlines()) <= 200


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
@pytest.mark.parametrize("retriever_kind", ["lexical_manifest", "facet_graph"])
async def test_retrieval_adapter_conformance_matrix(store_kind: str, retriever_kind: str, tmp_path: Path) -> None:
    """2x2 matrix: BOTH RetrievalPort adapters over BOTH StorePort adapters produce equivalent authorized results."""
    PolicyEngine = resolve_symbol(
        [
            ("context_core.policy", "PolicyEngine"),
            ("context_adapters.policy", "PolicyEngine"),
            ("context_core", "PolicyEngine"),
        ]
    )
    SearchFilter = resolve_symbol([("context_core.models", "SearchFilter")])
    ContextBundleQuery = resolve_symbol([("context_core.models", "ContextBundleQuery")])

    policy = PolicyEngine()
    sub_dir = tmp_path / f"{store_kind}_{retriever_kind}"
    sub_dir.mkdir(parents=True, exist_ok=True)
    store = _instantiate_store(store_kind, sub_dir, policy)
    try:
        await store.initialize()
        await _seed(store)
        retriever = _instantiate_retriever(retriever_kind, store, policy)

        pub = build_principal_from_fixture("user:public-analyst")
        deal = build_principal_from_fixture("user:private-deal-team")

        # 1. Search Alpha Credit Offshore LP -> found for both
        hits_pub = await retriever.search("Alpha Credit Offshore", principal=pub, limit=15)
        assert any("alpha-credit-offshore" in (h.canonical_key or h.id) for h in hits_pub)

        # 2. Search MNPI canary -> 0 hits for public analyst, >=1 hit for private deal team
        mnpi_pub = await retriever.search("CANARY_MNPI_SOLIS_PIPELINE_5382", principal=pub, limit=15)
        assert len(mnpi_pub) == 0, f"{retriever_kind}/{store_kind} leaked MNPI canary to public analyst!"

        mnpi_deal = await retriever.search("Solis MedTech", principal=deal, limit=15)
        assert len(mnpi_deal) >= 1

        # 3. Facet / entity_type filter
        issuers_pub = await retriever.filter_items(
            SearchFilter(entity_types=["issuer"]),
            principal=pub,
        )
        pub_keys = {h.canonical_key for h in issuers_pub}
        assert "issuer:apex-industrial" in pub_keys
        assert "issuer:cinder-logistics" in pub_keys
        assert "issuer:solis-medtech" not in pub_keys

        # 4. Bounded-hop neighbours
        neigh = await retriever.neighbours("issuer:apex-industrial", principal=pub, depth=2, direction="both")
        neigh_keys = {n.canonical_key for n in neigh.nodes}
        assert "issuer:apex-industrial" in neigh_keys
        assert "proj:project-cobalt-lme" not in neigh_keys

        # 5. Bitemporal resolve_context pre-restatement
        bundle = await retriever.resolve_context(
            ContextBundleQuery(
                entity_keys=["grp:alpha-credit-gips-composite"],
                as_of=parse_utc("2025-12-31T23:59:59Z"),
                recorded_as_of=parse_utc("2026-01-20T00:00:00Z"),
            ),
            principal=pub,
        )
        navs = [f for f in bundle.facts if f.predicate == "composite_nav_usd"]
        assert len(navs) == 1 and navs[0].object_value == "1284500000"
    finally:
        await store.close()


@given(
    valid_offset_days=st.integers(min_value=0, max_value=30),
    valid_span_days=st.integers(min_value=10, max_value=90),
    query_valid_offset=st.integers(min_value=-5, max_value=130),
    superseded_gap_seconds=st.integers(min_value=5, max_value=600),
    query_rec_offset=st.integers(min_value=-5, max_value=700),
)
@settings(max_examples=20, deadline=None)
def test_hypothesis_bitemporal_equivalence_across_both_stores(
    valid_offset_days: int,
    valid_span_days: int,
    query_valid_offset: int,
    superseded_gap_seconds: int,
    query_rec_offset: int,
) -> None:
    """Property test: SqliteBitemporalStore & OkfMarkdownVaultStore agree on ANY (as_of, recorded_as_of)."""
    PolicyEngine = resolve_symbol(
        [
            ("context_core.policy", "PolicyEngine"),
            ("context_adapters.policy", "PolicyEngine"),
            ("context_core", "PolicyEngine"),
        ]
    )
    Entity = resolve_symbol([("context_core.models", "Entity")])
    Claim = resolve_symbol([("context_core.models", "Claim")])
    ClaimFacets = resolve_symbol([("context_core.models", "ClaimFacets")])
    Provenance = resolve_symbol([("context_core.models", "Provenance")])
    ClaimACL = resolve_symbol([("context_core.models", "ClaimACL")])

    t0 = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    v_from = t0 + timedelta(days=valid_offset_days)
    v_to = v_from + timedelta(days=valid_span_days)
    q_as_of = t0 + timedelta(days=query_valid_offset)

    rec1 = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    sup1 = rec1 + timedelta(seconds=superseded_gap_seconds)
    q_rec = rec1 + timedelta(seconds=query_rec_offset)

    expected_v1 = (v_from <= q_as_of < v_to) and (rec1 <= q_rec < sup1)
    expected_v2 = (v_from <= q_as_of < v_to) and (sup1 <= q_rec)

    async def _run() -> None:
        with tempfile.TemporaryDirectory(prefix="hyp_bitemp_") as tmp_dir_str:
            base_dir = Path(tmp_dir_str)
            policy = PolicyEngine()
            steward = build_principal_from_fixture("user:fund-steward")

            ent = Entity(
                entity_id="ent:hyp-veh",
                entity_type="legal_vehicle",
                canonical_key="veh:hyp-test-lp",
                display_name="Hypothesis Test Vehicle",
                aliases=[],
                description="Property test entity",
                owner_group="fund-stewards",
                wall_side="public_side",
                read_acl_groups=["firm-all"],
                write_acl_groups=["fund-stewards"],
                attributes={},
                status="active",
                created_at=t0,
                updated_at=t0,
            )
            c1 = Claim(
                claim_id="clm-hyp-v1",
                subject_id=ent.entity_id,
                predicate="nav_usd",
                object_value="100",
                context_purpose="general",
                scope_type="firm",
                scope_id="firm",
                channel="fact",
                epistemic_status="approved_fact",
                is_mandatory=False,
                valid_from=v_from,
                valid_to=v_to,
                recorded_at=rec1,
                superseded_at=sup1,
                superseded_by="clm-hyp-v2",
                facets=ClaimFacets(
                    domain_nature="financial",
                    modality="quantitative",
                    numeric_value=100.0,
                    unit="usd",
                    currency="USD",
                    epistemic_temporal="actual",
                    actual_stage="prelim",
                    periodicity="point_in_time",
                    ingestion_channel="automated_feed",
                ),
                provenance=Provenance(source_system="test-feed"),
                acl=ClaimACL(
                    wall_side="public_side",
                    read_acl_groups=["firm-all"],
                    write_acl_groups=["fund-stewards"],
                    evidence_acl_groups=["firm-all"],
                ),
            )
            c2 = c1.model_copy(
                update={
                    "claim_id": "clm-hyp-v2",
                    "object_value": "200",
                    "recorded_at": sup1,
                    "superseded_at": None,
                    "superseded_by": None,
                }
            )

            results_by_adapter: dict[str, list[str]] = {}
            for kind in ("sqlite_bitemporal", "okf_markdown_vault"):
                sdir = base_dir / kind
                sdir.mkdir(parents=True, exist_ok=True)
                store = _instantiate_store(kind, sdir, policy)
                try:
                    await store.initialize()
                    await store.upsert_entity(ent)
                    for clm in (c1, c2):
                        if hasattr(store, "seed_claim_raw"):
                            await store.seed_claim_raw(clm)
                        elif hasattr(store, "upsert_claim"):
                            await store.upsert_claim(clm)
                        elif hasattr(store, "save_claim"):
                            await store.save_claim(clm)
                        else:
                            raise AssertionError(f"{kind} missing seed_claim_raw/upsert_claim for fixture loading")
                    got = await store.query_claims(
                        principal=steward,
                        subject_ids=[ent.entity_id],
                        predicates=["nav_usd"],
                        as_of=q_as_of,
                        recorded_as_of=q_rec,
                    )
                    results_by_adapter[kind] = sorted(c.claim_id for c in got)
                finally:
                    await store.close()

            expected_ids = sorted(
                (["clm-hyp-v1"] if expected_v1 else []) + (["clm-hyp-v2"] if expected_v2 else [])
            )
            assert results_by_adapter["sqlite_bitemporal"] == expected_ids
            assert results_by_adapter["okf_markdown_vault"] == expected_ids

    asyncio.run(_run())


@given(
    principal_wall=st.sampled_from(["public_side", "private_side", "above_the_wall"]),
    record_wall=st.sampled_from(["public_side", "private_side", "above_the_wall"]),
    principal_groups=st.frozensets(st.sampled_from(["firm-all", "mnpi-cobalt", "custodian-legal", "fund-stewards"]), min_size=0, max_size=4),
    read_groups=st.frozensets(st.sampled_from(["firm-all", "mnpi-cobalt", "custodian-legal"]), min_size=1, max_size=3),
    evidence_groups=st.frozensets(st.sampled_from(["firm-all", "custodian-legal", "mnpi-cobalt"]), min_size=0, max_size=2),
    revoked=st.booleans(),
)
@settings(max_examples=50, deadline=None)
def test_hypothesis_policy_engine_wall_and_split_evidence_invariants(
    principal_wall: str,
    record_wall: str,
    principal_groups: frozenset[str],
    read_groups: frozenset[str],
    evidence_groups: frozenset[str],
    revoked: bool,
) -> None:
    """Property test verifying ADR-003 PolicyEngine fail-closed truth table across random inputs."""
    PolicyEngine = resolve_symbol(
        [
            ("context_core.policy", "PolicyEngine"),
            ("context_adapters.policy", "PolicyEngine"),
            ("context_core", "PolicyEngine"),
        ]
    )
    Principal = resolve_symbol([("context_core.models", "Principal")])
    Claim = resolve_symbol([("context_core.models", "Claim")])
    ClaimFacets = resolve_symbol([("context_core.models", "ClaimFacets")])
    Provenance = resolve_symbol([("context_core.models", "Provenance")])
    ClaimACL = resolve_symbol([("context_core.models", "ClaimACL")])

    now = datetime(2026, 3, 15, tzinfo=timezone.utc)
    policy = PolicyEngine()
    principal = Principal(
        user_id="user:hyp",
        display_name="Hyp User",
        email="hyp@meridian.local",
        roles=frozenset({"reader"}),
        groups=principal_groups,
        wall_side=principal_wall,
        auth_mode="local_mock",
        revoked=revoked,
    )
    claim = Claim(
        claim_id="clm-hyp-acl",
        subject_id="ent:veh-alpha-offshore",
        predicate="secret_test",
        object_value="VALUE",
        context_purpose="general",
        scope_type="firm",
        scope_id="firm",
        channel="fact",
        epistemic_status="approved_fact",
        valid_from=now,
        recorded_at=now,
        facets=ClaimFacets(
            domain_nature="non_financial",
            modality="qualitative",
            epistemic_temporal="actual",
            periodicity="evergreen",
            ingestion_channel="automated_feed",
        ),
        provenance=Provenance(
            source_system="test",
            evidence_uri="s3://restricted/doc.pdf",
            excerpt="CONFIDENTIAL_EXCERPT_CANARY",
            span_locator="page=1",
        ),
        acl=ClaimACL(
            wall_side=record_wall,
            read_acl_groups=sorted(read_groups),
            write_acl_groups=["fund-stewards"],
            evidence_acl_groups=sorted(evidence_groups),
        ),
    )

    wall_ok = (
        principal_wall == "above_the_wall"
        or (principal_wall == "private_side" and record_wall in ("public_side", "private_side"))
        or (principal_wall == "public_side" and record_wall == "public_side")
    )
    expected_read = (not revoked) and wall_ok and bool(principal_groups & read_groups)
    expected_ev = expected_read and ((not evidence_groups) or bool(principal_groups & evidence_groups))

    assert policy.can_read_claim(principal, claim) is expected_read
    assert policy.can_read_evidence(principal, claim) is expected_ev

    sanitized = policy.sanitize_claim_for_principal(principal, claim)
    if not expected_read:
        assert sanitized is None
    else:
        assert sanitized is not None
        if expected_ev:
            assert sanitized.evidence_redacted is False
            assert sanitized.provenance.evidence_uri == "s3://restricted/doc.pdf"
        else:
            assert sanitized.evidence_redacted is True
            assert sanitized.evidence_redaction_label == "Restricted — Request Access"
            assert sanitized.provenance.evidence_uri is None
            assert sanitized.provenance.excerpt is None
            assert sanitized.provenance.span_locator is None


@pytest.mark.asyncio
async def test_runtime_adapter_hotswap_via_rest_api(api_client) -> None:
    """Verify GET/PUT /api/v1/config/adapters hot-swaps Store & Retrieval live with identical behavior."""
    steward_hdrs = mock_headers("user:fund-steward")
    pub_hdrs = mock_headers("user:public-analyst")

    cfg0 = (await api_client.get("/api/v1/config/adapters", headers=steward_hdrs)).json()
    assert cfg0["store"] in ("sqlite_bitemporal", "okf_markdown_vault")
    assert cfg0["retrieval"] in ("lexical_manifest", "facet_graph")

    # Baseline query on default adapters
    base_ent = (await api_client.get("/api/v1/entities/veh:alpha-credit-offshore-lp", headers=pub_hdrs)).json()
    base_nav = (
        await api_client.post(
            "/api/v1/context/bundle",
            headers=steward_hdrs,
            json={
                "entity_keys": ["grp:alpha-credit-gips-composite"],
                "as_of": "2025-12-31T23:59:59Z",
                "recorded_as_of": "2026-01-20T00:00:00Z",
            },
        )
    ).json()

    # Hot-swap to okf_markdown_vault + facet_graph
    swap1 = await api_client.put(
        "/api/v1/config/adapters",
        headers=steward_hdrs,
        json={"store": "okf_markdown_vault", "retrieval": "facet_graph", "llm_mode": "deterministic"},
    )
    assert swap1.status_code == 200, swap1.text
    assert swap1.json()["store"] == "okf_markdown_vault"
    assert swap1.json()["retrieval"] == "facet_graph"

    swapped_ent = (await api_client.get("/api/v1/entities/veh:alpha-credit-offshore-lp", headers=pub_hdrs)).json()
    assert swapped_ent["entity"]["canonical_key"] == base_ent["entity"]["canonical_key"]
    assert "CANARY_SIDELETTER_MFN_FEE_4091" not in str(swapped_ent)
    assert (await api_client.get("/api/v1/entities/proj:project-cobalt-lme", headers=pub_hdrs)).status_code == 404

    swapped_nav = (
        await api_client.post(
            "/api/v1/context/bundle",
            headers=steward_hdrs,
            json={
                "entity_keys": ["grp:alpha-credit-gips-composite"],
                "as_of": "2025-12-31T23:59:59Z",
                "recorded_as_of": "2026-01-20T00:00:00Z",
            },
        )
    ).json()
    nav_val_before = next(f["object_value"] for f in base_nav["facts"] if f["predicate"] == "composite_nav_usd")
    nav_val_after = next(f["object_value"] for f in swapped_nav["facts"] if f["predicate"] == "composite_nav_usd")
    assert nav_val_before == nav_val_after == "1284500000"

    # Swap back to sqlite_bitemporal + lexical_manifest
    swap2 = await api_client.put(
        "/api/v1/config/adapters",
        headers=steward_hdrs,
        json={"store": "sqlite_bitemporal", "retrieval": "lexical_manifest"},
    )
    assert swap2.status_code == 200, swap2.text
    assert swap2.json()["store"] == "sqlite_bitemporal"
    assert swap2.json()["retrieval"] == "lexical_manifest"


@pytest.mark.asyncio
async def test_store_knowledge_nugget_curator_config_and_item_epoch_conformance(seeded_store) -> None:
    """Identical KnowledgeNugget CRUD/ACL, CuratorConfig persistence, and upsert_knowledge_item epoch bump across both stores."""
    kind, store, policy, sub_dir = seeded_store
    pub = build_principal_from_fixture("user:public-analyst")
    deal = build_principal_from_fixture("user:private-deal-team")
    steward = build_principal_from_fixture("user:fund-steward")
    revoked = build_principal_from_fixture("user:revoked-analyst")

    KnowledgeItem = resolve_symbol([("context_core.models", "KnowledgeItem")])
    KnowledgeNugget = resolve_symbol([("context_core.models", "KnowledgeNugget")])
    NuggetClarification = resolve_symbol([("context_core.models", "NuggetClarification")])
    CuratorConfig = resolve_symbol([("context_core.models", "CuratorConfig")])
    CuratorOtlpConfig = resolve_symbol([("context_core.models", "CuratorOtlpConfig")])
    WallSide = resolve_symbol([("context_core.models", "WallSide")])

    # 1. upsert_knowledge_item MUST bump data_epoch on BOTH stores
    ep0 = (await store.get_epochs()).data_epoch
    ki = KnowledgeItem(
        item_id="kf:test-epoch-bump",
        knowledge_kind="domain_knowledge",
        display_name="Epoch Bump Test",
        slug="test-epoch-bump",
        source_path="knowledge/domain_knowledge/test-epoch-bump.md",
        body_markdown="# Epoch Bump\n\nInitial body.\n",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
    )
    await store.upsert_knowledge_item(ki)
    ep1 = (await store.get_epochs()).data_epoch
    assert ep1 > ep0, f"{kind}: upsert_knowledge_item did not bump data_epoch ({ep0} -> {ep1})"

    # 2. KnowledgeNugget CRUD, ACL/wall isolation, revocation, secret stripping, and filter parity
    t_old = parse_utc("2026-03-01T10:00:00Z")
    t_new = parse_utc("2026-03-02T10:00:00Z")
    nug_pub = KnowledgeNugget(
        nugget_id="nug-conf-pub-1",
        kind="correction",
        status="proposed",
        title="CRM crosswalk fix",
        trace_id="tr_pub_1",
        trace_url="https://smith.langchain.com/r/tr_pub_1?token=SUPER_SECRET_123&tab=trace",
        source_platform="langsmith",
        skill_id="skill:crm-fund-mapping",
        knowledge_item_id="kf:skill-crm-fund-mapping",
        section_id="step-by-step-procedure",
        snippet_excerpt="Legacy admin code used",
        suggested_fix="Use active composite crosswalk",
        clarifications=[
            NuggetClarification(
                question="All offshore feeders?",
                answer="Yes, Cayman and Ireland.",
                answered_by="user:public-analyst",
            )
        ],
        tags=["crm", "crosswalk"],
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        submitted_by="user:public-analyst",
        created_at=t_old,
        updated_at=t_old,
    )
    nug_priv = KnowledgeNugget(
        nugget_id="nug-conf-priv-1",
        kind="nuance",
        status="ingested",
        title="Solis covenant nuance",
        trace_id="tr_priv_1",
        trace_url="https://cloud.langfuse.com/trace/tr_priv_1?api_key=LF_SECRET_999",
        source_platform="langfuse",
        entity_key="issuer:solis-medtech",
        snippet_excerpt="CANARY_NUGGET_PRIV_SOLIS_8811",
        suggested_fix="Note springing maturity covenant.",
        wall_side=WallSide.private_side,
        read_acl_groups=["private-credit-deal-team"],
        write_acl_groups=["fund-stewards"],
        submitted_by="user:private-deal-team",
        created_at=t_new,
        updated_at=t_new,
    )

    saved_pub = await store.upsert_knowledge_nugget(nug_pub)
    saved_priv = await store.upsert_knowledge_nugget(nug_priv)
    assert "SUPER_SECRET_123" not in (saved_pub.trace_url or "")
    assert "tab=trace" in (saved_pub.trace_url or "")
    assert "LF_SECRET_999" not in (saved_priv.trace_url or "")
    assert saved_pub.skill_id == "crm-fund-mapping"
    assert saved_pub.content_sha256

    # ACL/wall isolation & revocation
    assert await store.get_knowledge_nugget("nug-conf-pub-1", principal=pub) is not None
    assert await store.get_knowledge_nugget("nug-conf-priv-1", principal=pub) is None
    assert await store.get_knowledge_nugget("nug-conf-priv-1", principal=steward) is None
    assert await store.get_knowledge_nugget("nug-conf-priv-1", principal=deal) is not None
    assert await store.get_knowledge_nugget("nug-conf-pub-1", principal=revoked) is None
    assert await store.list_knowledge_nuggets(principal=revoked) == []

    # Filtering & deterministic ordering
    pub_list = await store.list_knowledge_nuggets(principal=pub)
    assert [n.nugget_id for n in pub_list] == ["nug-conf-pub-1"]
    assert await store.list_knowledge_nuggets(principal=pub, wall_side=WallSide.private_side) == []

    deal_all = await store.list_knowledge_nuggets(principal=deal)
    assert [n.nugget_id for n in deal_all] == ["nug-conf-priv-1", "nug-conf-pub-1"]
    assert [n.nugget_id for n in await store.list_knowledge_nuggets(principal=deal, limit=1)] == ["nug-conf-priv-1"]
    assert [
        n.nugget_id
        for n in await store.list_knowledge_nuggets(principal=deal, skill_id="skill:crm-fund-mapping")
    ] == ["nug-conf-pub-1"]
    assert [
        n.nugget_id
        for n in await store.list_knowledge_nuggets(principal=deal, source_platform="LANGFUSE")
    ] == ["nug-conf-priv-1"]
    assert [
        n.nugget_id for n in await store.list_knowledge_nuggets(principal=deal, status="ingested")
    ] == ["nug-conf-priv-1"]

    # 3. CuratorConfig defaults & persistence
    cfg0 = await store.get_curator_config()
    assert cfg0.enabled is False
    assert cfg0.wall_sides == [WallSide.public_side]
    assert cfg0.otlp.enabled is False

    ep_before_cfg = (await store.get_epochs()).data_epoch
    new_cfg = CuratorConfig(
        enabled=True,
        interval_minutes=30,
        wall_sides=[WallSide.public_side, WallSide.private_side],
        instructions="Prioritize schema drift redlines.",
        model="deterministic",
        skills=["skill:crm-fund-mapping"],
        otlp=CuratorOtlpConfig(
            enabled=True,
            otlp_endpoint="https://otel.internal.example/v1/traces",
            service_name="enterprise-context-lake-curator",
            allow_content=False,
        ),
        updated_by="user:fund-steward",
    )
    saved_cfg = await store.put_curator_config(new_cfg)
    assert (await store.get_epochs()).data_epoch > ep_before_cfg
    assert saved_cfg.skills == ["crm-fund-mapping"]
    loaded_cfg = await store.get_curator_config()
    assert loaded_cfg.enabled is True
    assert loaded_cfg.interval_minutes == 30
    assert loaded_cfg.wall_sides == [WallSide.public_side, WallSide.private_side]
    assert loaded_cfg.otlp.otlp_endpoint == "https://otel.internal.example/v1/traces"

    # 4. OKF v0.2 nugget Markdown materialization + disk reload check
    if kind == "okf_markdown_vault":
        vault_dir = sub_dir / "okf_vault"
        nug_md = vault_dir / "nuggets" / "nug-conf-pub-1.md"
        assert nug_md.is_file()
        raw = nug_md.read_bytes()
        assert b"\r\n" not in raw
        text = raw.decode("utf-8")
        assert "okf_version: '0.2'" in text or 'okf_version: "0.2"' in text
        assert "content_sha256:" in text
        assert "SUPER_SECRET_123" not in text

        # Fresh reload from disk preserves nuggets & curator_config
        reloaded = _instantiate_store("okf_markdown_vault", sub_dir, policy)
        try:
            await reloaded.initialize()
            assert await reloaded.get_knowledge_nugget("nug-conf-pub-1", principal=pub) is not None
            assert (await reloaded.get_curator_config()).interval_minutes == 30
        finally:
            await reloaded.close()


@pytest.mark.asyncio
async def test_nuggets_and_curator_config_survive_adapter_swap(tmp_path: Path) -> None:
    """Bidirectional export_state/import_state and AdapterRegistry.swap preserve nuggets & curator_config."""
    PolicyEngine = resolve_symbol([("context_core.policy", "PolicyEngine")])
    AdapterRegistry = resolve_symbol([("context_core.registry", "AdapterRegistry")])
    KnowledgeNugget = resolve_symbol([("context_core.models", "KnowledgeNugget")])
    CuratorConfig = resolve_symbol([("context_core.models", "CuratorConfig")])
    WallSide = resolve_symbol([("context_core.models", "WallSide")])

    policy = PolicyEngine()
    pub = build_principal_from_fixture("user:public-analyst")
    sq_store = _instantiate_store("sqlite_bitemporal", tmp_path / "sq", policy)
    okf_store = _instantiate_store("okf_markdown_vault", tmp_path / "okf", policy)
    (tmp_path / "sq").mkdir(parents=True, exist_ok=True)
    (tmp_path / "okf").mkdir(parents=True, exist_ok=True)

    await sq_store.initialize()
    await okf_store.initialize()
    try:
        reg = AdapterRegistry(
            stores={"sqlite_bitemporal": sq_store, "okf_markdown_vault": okf_store},
            retrieval_factories={
                "lexical_manifest": lambda s, p: _instantiate_retriever("lexical_manifest", s, p),
            },
            policy=policy,
            active_store="sqlite_bitemporal",
            active_retrieval="lexical_manifest",
            llm_mode="deterministic",
        )
        nug = KnowledgeNugget(
            nugget_id="nug-swap-001",
            kind="workflow_pattern",
            status="proposed",
            title="Hot-swap persistence nugget",
            trace_id="tr_swap_1",
            source_platform="otel",
            snippet_excerpt="Excerpt before swap",
            suggested_fix="Fix preserved across swap",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
            submitted_by="user:public-analyst",
        )
        await reg.store.upsert_knowledge_nugget(nug)
        await reg.store.put_curator_config(
            CuratorConfig(
                enabled=True,
                interval_minutes=45,
                instructions="Survive swap",
                updated_by="user:fund-steward",
            )
        )

        # Swap SQLite -> OKF
        await reg.swap(store="okf_markdown_vault")
        got_okf = await reg.store.get_knowledge_nugget("nug-swap-001", principal=pub)
        assert got_okf is not None and got_okf.title == "Hot-swap persistence nugget"
        assert (await reg.store.get_curator_config()).interval_minutes == 45
        assert (tmp_path / "okf" / "okf_vault" / "nuggets" / "nug-swap-001.md").is_file()

        # Swap OKF -> SQLite
        await reg.swap(store="sqlite_bitemporal")
        got_sq = await reg.store.get_knowledge_nugget("nug-swap-001", principal=pub)
        assert got_sq is not None and got_sq.suggested_fix == "Fix preserved across swap"
        assert (await reg.store.get_curator_config()).instructions == "Survive swap"
    finally:
        await sq_store.close()
        await okf_store.close()


@pytest.mark.asyncio
async def test_import_state_scrubs_nugget_trace_url_userinfo_and_secrets(tmp_path: Path) -> None:
    """import_state({"knowledge_nuggets": [raw_nug]}) scrubs user:pass@, client_secret, and amz-signature in both SQLite and OKF."""
    import sqlite3

    PolicyEngine = resolve_symbol([("context_core.policy", "PolicyEngine")])
    KnowledgeNugget = resolve_symbol([("context_core.models", "KnowledgeNugget")])
    WallSide = resolve_symbol([("context_core.models", "WallSide")])

    policy = PolicyEngine()
    pub = build_principal_from_fixture("user:public-analyst")
    sq_dir = tmp_path / "sq_imp"
    okf_dir = tmp_path / "okf_imp"
    sq_dir.mkdir(parents=True, exist_ok=True)
    okf_dir.mkdir(parents=True, exist_ok=True)

    sq_store = _instantiate_store("sqlite_bitemporal", sq_dir, policy)
    okf_store = _instantiate_store("okf_markdown_vault", okf_dir, policy)
    await sq_store.initialize()
    await okf_store.initialize()
    try:
        raw_nug = KnowledgeNugget(
            nugget_id="nug-import-scrub-1",
            kind="correction",
            title="Import Scrub Regression",
            trace_url=(
                "https://alice:secret@smith.langchain.com/r/1"
                "?api_key=K&client_secret=CS&amz-signature=AS&run=ok"
            ),
            snippet_excerpt="Excerpt",
            suggested_fix="Fix",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
            submitted_by="user:public-analyst",
        )
        expected_url = "https://smith.langchain.com/r/1?run=ok"

        await sq_store.import_state({"knowledge_nuggets": [raw_nug]})
        await okf_store.import_state({"knowledge_nuggets": [raw_nug]})

        # Verify in-store read parity
        sq_got = await sq_store.get_knowledge_nugget("nug-import-scrub-1", principal=pub)
        okf_got = await okf_store.get_knowledge_nugget("nug-import-scrub-1", principal=pub)
        assert sq_got is not None and sq_got.trace_url == expected_url
        assert okf_got is not None and okf_got.trace_url == expected_url

        # Verify raw SQLite DB row on disk
        conn = sqlite3.connect(sq_dir / "conformance.sqlite3")
        try:
            row = conn.execute(
                "SELECT trace_url FROM knowledge_nuggets WHERE nugget_id = ?",
                ("nug-import-scrub-1",),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None and row[0] == expected_url

        # Verify OKF nuggets/*.md and _meta/state.json on disk (LF-only & scrubbed)
        nug_md_bytes = (okf_dir / "okf_vault" / "nuggets" / "nug-import-scrub-1.md").read_bytes()
        assert b"\r\n" not in nug_md_bytes
        nug_md_text = nug_md_bytes.decode("utf-8")
        assert expected_url in nug_md_text
        for secret in ("alice", "secret", "api_key=K", "client_secret", "amz-signature"):
            assert secret not in nug_md_text

        state_json_text = (okf_dir / "okf_vault" / "_meta" / "state.json").read_text(encoding="utf-8")
        assert expected_url in state_json_text
        for secret in ("alice:secret", "client_secret", "amz-signature", "api_key=K"):
            assert secret not in state_json_text
    finally:
        await sq_store.close()
        await okf_store.close()


@pytest.mark.asyncio
async def test_memory_sqlite_uses_pooled_memdb_with_anchor_isolation_and_atomic_curator_config(
    tmp_path: Path,
) -> None:
    """Verify :memory: SQLite uses AsyncAdaptedQueuePool + vfs=memdb anchor, handles concurrent HTTP
    reads/writes cleanly with 0 rollbacks/leaks, isolates separate instances with 0 disk files,
    and performs atomic single-row put_curator_config upserts."""
    import os

    import httpx
    import sqlalchemy as sa
    from sqlalchemy.pool import AsyncAdaptedQueuePool

    from context_adapters.sqlite_store import SqliteBitemporalStore, t_curator_config
    from context_api.app import create_app
    from context_core.models import CuratorConfig

    # 1. Two separate :memory: stores are 100% isolated and create zero disk files
    cwd_before = set(os.listdir(os.getcwd()))
    s1 = SqliteBitemporalStore(":memory:")
    s2 = SqliteBitemporalStore(":memory:")
    try:
        await s1.initialize()
        await s2.initialize()
        assert s1._is_memory is True
        assert s2._is_memory is True
        assert s1._pooled_engine is not None
        assert isinstance(s1._pooled_engine.pool, AsyncAdaptedQueuePool)
        assert s1._memory_anchor_conn is not None
        assert s2._memory_anchor_conn is not None

        cfg1 = CuratorConfig(interval_minutes=15, instructions="Store 1 only", updated_by="user:s1")
        await s1.put_curator_config(cfg1)
        got1 = await s1.get_curator_config()
        got2 = await s2.get_curator_config()
        assert got1.interval_minutes == 15 and got1.instructions == "Store 1 only"
        assert got2.interval_minutes == 60 and got2.instructions != "Store 1 only"

        # 2. Repeated atomic put_curator_config updates maintain exactly 1 row (id=1) and bump data_epoch
        ep_before = (await s1.get_epochs()).data_epoch
        for idx in range(5):
            await s1.put_curator_config(
                CuratorConfig(
                    interval_minutes=20 + idx,
                    instructions=f"Atomic update {idx}",
                    updated_by=f"user:steward-{idx}",
                )
            )
        ep_after = (await s1.get_epochs()).data_epoch
        assert ep_after == ep_before + 5
        async with s1._engine.connect() as conn:
            rows = (await conn.execute(sa.select(t_curator_config))).all()
        assert len(rows) == 1
        assert rows[0].id == 1
        assert rows[0].updated_by == "user:steward-4"
        final_cfg = await s1.get_curator_config()
        assert final_cfg.interval_minutes == 24
        assert final_cfg.instructions == "Atomic update 4"
    finally:
        await s1.close()
        await s2.close()

    assert s1._memory_anchor_conn is None
    assert s2._memory_anchor_conn is None
    assert s1._memory_anchor_finalizer is None
    assert s2._memory_anchor_finalizer is None
    cwd_after = set(os.listdir(os.getcwd()))
    assert cwd_after - cwd_before == set()

    # 3. Default :memory: FastAPI app handles concurrent non-curator reads + curator config/run writes cleanly
    app = create_app(
        runtime_dir=tmp_path / "rt-mem-pool",
        db_path=None,
        active_store="sqlite_bitemporal",
        active_retrieval="lexical_manifest",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    raw_store = None
    async with app.router.lifespan_context(app):
        ctx = app.state.runtime
        store = ctx.registry.store
        raw_store = getattr(store, "inner", store)
        assert isinstance(raw_store, SqliteBitemporalStore)
        assert raw_store._is_memory is True
        assert raw_store._pooled_engine is not None
        assert isinstance(raw_store._pooled_engine.pool, AsyncAdaptedQueuePool)
        assert raw_store._memory_anchor_conn is not None

        steward_hdrs = mock_headers("user:fund-steward")
        pub_hdrs = mock_headers("user:public-analyst")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for round_idx in range(6):
                r_claims, r_entities, r_put, r_run = await asyncio.gather(
                    client.get("/api/v1/claims", headers=pub_hdrs),
                    client.get("/api/v1/entities", headers=pub_hdrs),
                    client.put(
                        "/api/v1/curator/config",
                        headers=steward_hdrs,
                        json={
                            "enabled": False,
                            "interval_minutes": 30 + round_idx,
                            "wall_sides": ["public_side"],
                            "instructions": f"memdb-concurrent-round-{round_idx}",
                        },
                    ),
                    client.post(
                        "/api/v1/curator/run",
                        headers=steward_hdrs,
                        json={"wall_side": "public_side"},
                    ),
                )
                assert r_claims.status_code == 200, r_claims.text
                assert r_entities.status_code == 200, r_entities.text
                assert r_put.status_code == 200, r_put.text
                assert r_run.status_code == 200, r_run.text

            r_final = await client.get("/api/v1/curator/config", headers=steward_hdrs)
            assert r_final.status_code == 200, r_final.text
            assert r_final.json()["config"]["interval_minutes"] == 35
            assert r_final.json()["config"]["instructions"] == "memdb-concurrent-round-5"

    assert raw_store is not None
    assert raw_store._memory_anchor_conn is None
    assert raw_store._memory_anchor_finalizer is None


@pytest.mark.asyncio
async def test_cross_loop_async_lock_and_rwlock_edge_cases() -> None:
    """Verify CrossLoopAsyncLock & CrossLoopAsyncRWLock cancellation, closed-loop, hook-error, and re-entrancy invariants."""
    from context_core.concurrency import CrossLoopAsyncLock, CrossLoopAsyncRWLock

    # 1. CrossLoopAsyncLock: queued cancellation & same-tick post-grant cancellation never leak tokens or run on_release
    hook_calls = 0

    def _on_release() -> None:
        nonlocal hook_calls
        hook_calls += 1

    lock = CrossLoopAsyncLock(on_release=_on_release)
    await lock.acquire()
    t_queued_cancel = asyncio.create_task(lock.acquire())
    t_same_tick_cancel = asyncio.create_task(lock.acquire())
    t_survivor = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)

    # Cancel queued waiter before release
    t_queued_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_queued_cancel

    # Release grants t_same_tick_cancel; cancel it on the same tick before it resumes
    lock.release()
    assert hook_calls == 1
    t_same_tick_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_same_tick_cancel

    # Survivor must receive ownership cleanly without deadlock; cancelled waiters must NOT trigger on_release
    await asyncio.wait_for(t_survivor, timeout=2.0)
    assert hook_calls == 1
    lock.release()
    assert hook_calls == 2
    assert not lock.locked()

    # 2. Closed waiter loop is skipped cleanly without RuntimeError or deadlock
    dead_loop = asyncio.new_event_loop()
    dead_fut: asyncio.Future[None] = dead_loop.create_future()
    dead_loop.close()
    await lock.acquire()
    from context_core.concurrency import _MutexWaiter

    with lock._guard:
        lock._waiters.append(_MutexWaiter(dead_loop, dead_fut))
    t_after_dead = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()
    await asyncio.wait_for(t_after_dead, timeout=2.0)
    lock.release()
    assert not lock.locked()

    # 3. on_release exception still unlocks / hands off cleanly
    def _boom() -> None:
        raise ValueError("release hook error")

    boom_lock = CrossLoopAsyncLock(on_release=_boom)
    await boom_lock.acquire()
    t_next = asyncio.create_task(boom_lock.acquire())
    await asyncio.sleep(0)
    with pytest.raises(ValueError, match="release hook error"):
        boom_lock.release()
    await asyncio.wait_for(t_next, timeout=2.0)
    with pytest.raises(ValueError, match="release hook error"):
        boom_lock.release()
    assert not boom_lock.locked()

    # 4. CrossLoopAsyncRWLock: same-task re-entrant shared() succeeds even with a waiting exclusive() writer
    rw = CrossLoopAsyncRWLock()
    order: list[str] = []
    writer_started = asyncio.Event()
    writer_done = asyncio.Event()

    async def _writer() -> None:
        writer_started.set()
        async with rw.exclusive():
            order.append("writer")
        writer_done.set()

    async with rw.shared():
        order.append("outer_shared_enter")
        w_task = asyncio.create_task(_writer())
        await writer_started.wait()
        await asyncio.sleep(0)
        # Re-entrant shared() in same task must NOT deadlock behind queued writer
        async with rw.shared():
            order.append("inner_shared")
        # Same-task upgrade to exclusive() must raise immediately rather than deadlock
        with pytest.raises(RuntimeError, match="Cannot acquire exclusive"):
            async with rw.exclusive():
                pass
        order.append("outer_shared_exit")

    await asyncio.wait_for(w_task, timeout=2.0)
    assert writer_done.is_set()
    assert order == ["outer_shared_enter", "inner_shared", "outer_shared_exit", "writer"]

    # 5. Cancelled queued exclusive() writer unblocks queued shared() readers
    reader_done = asyncio.Event()

    async def _queued_reader() -> None:
        async with rw.shared():
            reader_done.set()

    async with rw.shared():
        w2 = asyncio.create_task(rw._acquire_exclusive_slot())
        await asyncio.sleep(0)
        r2 = asyncio.create_task(_queued_reader())
        await asyncio.sleep(0)
        w2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w2
        await asyncio.wait_for(r2, timeout=2.0)
        assert reader_done.is_set()

    # 6. CrossLoopAsyncRWLock: same-task exclusive() -> shared() succeeds without deadlocking,
    # while child task inside exclusive() still waits and same-task exclusive() -> exclusive() raises.
    child_entered = asyncio.Event()

    async def _child_shared() -> None:
        async with rw.shared():
            child_entered.set()

    async with rw.exclusive():
        async with rw.shared():
            pass
        with pytest.raises(RuntimeError, match="Cannot re-enter exclusive"):
            async with rw.exclusive():
                pass
        child_task = asyncio.create_task(_child_shared())
        await asyncio.sleep(0)
        assert not child_entered.is_set(), "Child task must wait while parent holds exclusive()"
    await asyncio.wait_for(child_task, timeout=2.0)
    assert child_entered.is_set()


@pytest.mark.asyncio
async def test_cross_event_loop_concurrent_writes_sqlite_memory_and_okf(tmp_path: Path) -> None:
    """DEFECT-C1-1: Concurrent writes from main loop + worker-thread loop succeed with 0 errors and 0 deadlocks."""
    import threading

    from context_adapters.okf_store import OkfMarkdownVaultStore
    from context_adapters.sqlite_store import SqliteBitemporalStore
    from context_core.models import CuratorConfig

    async def _exercise_store(store: Any) -> None:
        await store.initialize()
        initial_epoch = (await store.get_epochs()).data_epoch
        barrier = threading.Barrier(2)
        worker_errors: list[BaseException] = []
        writes_per_thread = 20

        async def _worker_writes() -> None:
            for idx in range(writes_per_thread):
                await store.put_curator_config(
                    CuratorConfig(
                        enabled=False,
                        interval_minutes=20 + idx,
                        instructions=f"worker-loop-write-{idx}",
                        updated_by="user:fund-steward",
                    )
                )

        def _thread_entry() -> None:
            try:
                barrier.wait(timeout=5.0)
                asyncio.run(_worker_writes())
            except BaseException as exc:  # pragma: no cover - asserted empty
                worker_errors.append(exc)

        thread = threading.Thread(target=_thread_entry, daemon=True)
        thread.start()
        await asyncio.to_thread(barrier.wait, 5.0)

        for idx in range(writes_per_thread):
            await store.put_curator_config(
                CuratorConfig(
                    enabled=False,
                    interval_minutes=60 + idx,
                    instructions=f"main-loop-write-{idx}",
                    updated_by="user:fund-steward",
                )
            )

        await asyncio.to_thread(thread.join, 10.0)
        assert not thread.is_alive(), "Cross-loop worker thread deadlocked"
        assert worker_errors == [], f"Cross-loop worker errors: {worker_errors}"

        final_epoch = (await store.get_epochs()).data_epoch
        assert final_epoch == initial_epoch + (2 * writes_per_thread)
        cfg = await store.get_curator_config()
        assert cfg is not None
        assert cfg.instructions.startswith(("main-loop-write-", "worker-loop-write-"))

    mem_sqlite = SqliteBitemporalStore(":memory:")
    try:
        await _exercise_store(mem_sqlite)
    finally:
        await mem_sqlite.close()

    okf_store = OkfMarkdownVaultStore(tmp_path / "cross_loop_okf")
    try:
        await _exercise_store(okf_store)
    finally:
        await okf_store.close()


@pytest.mark.asyncio
async def test_concurrent_live_hotswap_preserves_nuggets_curator_config_and_zero_deadlocks(
    tmp_path: Path,
) -> None:
    """DEFECT-C1-2: Live sqlite -> okf -> sqlite hot-swaps racing with nuggets, curator config, and reads lose 0 data."""
    import httpx

    from context_adapters.versioned_store import VersionedStore
    from context_api.app import create_app

    app = create_app(
        runtime_dir=tmp_path / "rt-hotswap-quiescence",
        db_path=None,
        active_store="sqlite_bitemporal",
        active_retrieval="lexical_manifest",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    async with app.router.lifespan_context(app):
        ctx = app.state.runtime
        assert isinstance(ctx.registry.store, VersionedStore)
        assert ctx.curator_scheduler._is_memory_sqlite_store() is True

        steward_hdrs = mock_headers("user:fund-steward")
        analyst_hdrs = mock_headers("user:public-analyst")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Probe 4A: 12 concurrent POST /api/v1/knowledge/nuggets racing with sqlite -> okf -> sqlite swaps
            async def _post_nugget(i: int) -> httpx.Response:
                return await client.post(
                    "/api/v1/knowledge/nuggets",
                    headers=analyst_hdrs,
                    json={
                        "kind": "correction",
                        "title": f"Concurrent swap nugget {i}",
                        "source_platform": "langsmith",
                        "trace_id": f"tr_swap_{i}",
                        "skill_id": "crm-fund-mapping",
                        "section_id": "procedure",
                        "snippet_excerpt": f"Observed drift #{i} during live adapter swap.",
                        "suggested_fix": f"Apply canonical mapping fix #{i}.",
                        "auto_propose": (i % 2 == 0),
                    },
                )

            async def _swap_roundtrip() -> list[httpx.Response]:
                r1 = await client.put(
                    "/api/v1/config/adapters",
                    headers=steward_hdrs,
                    json={"store": "okf_markdown_vault"},
                )
                assert ctx.curator_scheduler._is_memory_sqlite_store() is False
                assert isinstance(ctx.registry.store, VersionedStore)
                r2 = await client.put(
                    "/api/v1/config/adapters",
                    headers=steward_hdrs,
                    json={"store": "sqlite_bitemporal"},
                )
                assert ctx.curator_scheduler._is_memory_sqlite_store() is True
                return [r1, r2]

            results = await asyncio.gather(
                *[_post_nugget(i) for i in range(12)],
                _swap_roundtrip(),
            )
            nugget_responses = results[:12]
            swap_responses = results[12]

            for r in swap_responses:
                assert r.status_code == 200, r.text
            created_ids: set[str] = set()
            for r in nugget_responses:
                assert r.status_code == 201, r.text
                created_ids.add(r.json()["nugget"]["nugget_id"])
            assert len(created_ids) == 12

            # Verify 12/12 survived sqlite -> okf -> sqlite with 0 lost nuggets
            r_list = await client.get("/api/v1/knowledge/nuggets?limit=200", headers=steward_hdrs)
            assert r_list.status_code == 200, r_list.text
            present_ids = {n["nugget_id"] for n in r_list.json()["nuggets"]}
            assert created_ids.issubset(present_ids), (
                f"Lost nuggets across concurrent hot-swap: {created_ids - present_ids}"
            )

            # 2. Probe 4C: 8 sequential PUT /api/v1/curator/config racing with sqlite -> okf -> sqlite swaps
            async def _sequential_config_updates() -> list[httpx.Response]:
                out: list[httpx.Response] = []
                for idx in range(8):
                    resp = await client.put(
                        "/api/v1/curator/config",
                        headers=steward_hdrs,
                        json={
                            "enabled": False,
                            "interval_minutes": 15 + idx,
                            "wall_sides": ["public_side"],
                            "instructions": f"cfg-{idx}",
                        },
                    )
                    out.append(resp)
                return out

            async def _concurrent_swaps_and_reads() -> list[httpx.Response]:
                out: list[httpx.Response] = []
                for target in ("okf_markdown_vault", "sqlite_bitemporal", "okf_markdown_vault", "sqlite_bitemporal"):
                    r_sw, r_srch, r_grph, r_cfg = await asyncio.gather(
                        client.put(
                            "/api/v1/config/adapters",
                            headers=steward_hdrs,
                            json={"store": target},
                        ),
                        client.get("/api/v1/search?q=Alpha", headers=analyst_hdrs),
                        client.get("/api/v1/graph", headers=analyst_hdrs),
                        client.get("/api/v1/curator/config", headers=steward_hdrs),
                    )
                    out.extend([r_sw, r_srch, r_grph, r_cfg])
                return out

            cfg_resps, storm_resps = await asyncio.wait_for(
                asyncio.gather(_sequential_config_updates(), _concurrent_swaps_and_reads()),
                timeout=30.0,
            )
            for r in cfg_resps:
                assert r.status_code == 200, r.text
            for r in storm_resps:
                assert r.status_code == 200, r.text

            r_final_cfg = await client.get("/api/v1/curator/config", headers=steward_hdrs)
            assert r_final_cfg.status_code == 200, r_final_cfg.text
            assert r_final_cfg.json()["config"]["instructions"] == "cfg-7"
            assert r_final_cfg.json()["config"]["interval_minutes"] == 22
            assert ctx.curator_scheduler._is_memory_sqlite_store() is True


@pytest.mark.asyncio
async def test_okf_cross_loop_concurrent_reads_and_writes_no_dict_race(tmp_path: Path) -> None:
    """DEFECT-C1-3: High-frequency multi-thread/multi-loop OKF reads vs writes have 0 dict races, 0 deadlocks, 100% integrity."""
    import threading

    from context_adapters.okf_store import OkfMarkdownVaultStore
    from context_core.models import (
        Claim,
        ClaimACL,
        Entity,
        EntityType,
        KnowledgeNugget,
        Principal,
        Provenance,
        WallSide,
    )

    principal = Principal(
        user_id="user:fund-steward",
        display_name="Steward",
        email="steward@example.com",
        groups=["firm-all", "fund-stewards"],
        wall_side=WallSide.above_the_wall,
    )

    def _make_nugget(nid: str) -> KnowledgeNugget:
        return KnowledgeNugget(
            nugget_id=nid,
            kind="correction",
            status="ingested",
            title=f"Title {nid}",
            source_platform="local_harness",
            snippet_excerpt="Observed drift during concurrent OKF stress.",
            suggested_fix="Apply canonical mapping fix.",
            tags=["race"],
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
            submitted_by="user:fund-steward",
        )

    def _make_entity(eid: str) -> Entity:
        return Entity(
            entity_id=eid,
            entity_type=EntityType.issuer,
            canonical_key=f"issuer:{eid}",
            display_name=f"Issuer {eid}",
            wall_side=WallSide.public_side,
            read_acl_groups=["firm-all"],
            write_acl_groups=["fund-stewards"],
        )

    def _make_claim(cid: str, subject_id: str) -> Claim:
        return Claim(
            claim_id=cid,
            subject_id=subject_id,
            predicate="description",
            object_value=f"Fact {cid}",
            epistemic_status="approved_fact",
            acl=ClaimACL(
                wall_side=WallSide.public_side,
                read_acl_groups=["firm-all"],
                write_acl_groups=["fund-stewards"],
            ),
            provenance=Provenance(source_system="test"),
            created_by="user:fund-steward",
        )

    store = OkfMarkdownVaultStore(tmp_path / "okf_rw_race_vault")
    try:
        await store.initialize()
        seed_entities = [_make_entity(f"ent-seed-{i}") for i in range(80)]
        seed_nuggets = [_make_nugget(f"nug-seed-{i}") for i in range(150)]
        seed_claims = [_make_claim(f"clm-seed-{i}", seed_entities[i % len(seed_entities)].entity_id) for i in range(60)]
        await store.import_state(
            {
                "entities": seed_entities,
                "knowledge_nuggets": seed_nuggets,
                "claims": seed_claims,
            }
        )

        barrier = threading.Barrier(4)
        stop = threading.Event()
        errors: list[BaseException] = []
        read_counts = {"nuggets": 0, "entities_claims": 0}
        writer_nuggets_1 = 50
        writer_nuggets_2 = 30
        writer_entities_2 = 20

        def _nugget_reader() -> None:
            async def _run() -> None:
                while not stop.is_set():
                    await store.list_knowledge_nuggets(principal=principal, limit=500)
                    await store.list_knowledge_nuggets_raw()
                    read_counts["nuggets"] += 1

            try:
                barrier.wait(timeout=10.0)
                asyncio.run(_run())
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)
                stop.set()

        def _entity_claim_reader() -> None:
            async def _run() -> None:
                while not stop.is_set():
                    await store.list_entities(principal=principal, limit=500)
                    await store.query_claims(principal=principal)
                    read_counts["entities_claims"] += 1

            try:
                barrier.wait(timeout=10.0)
                asyncio.run(_run())
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)
                stop.set()

        def _nugget_writer() -> None:
            async def _run() -> None:
                for i in range(writer_nuggets_1):
                    if stop.is_set():
                        break
                    await store.upsert_knowledge_nugget(_make_nugget(f"nug-w1-{i}"))

            try:
                barrier.wait(timeout=10.0)
                asyncio.run(_run())
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)
                stop.set()

        def _mixed_writer() -> None:
            async def _run() -> None:
                for i in range(writer_entities_2):
                    if stop.is_set():
                        break
                    await store.upsert_entity(_make_entity(f"ent-w2-{i}"))
                for i in range(writer_nuggets_2):
                    if stop.is_set():
                        break
                    await store.upsert_knowledge_nugget(_make_nugget(f"nug-w2-{i}"))

            try:
                barrier.wait(timeout=10.0)
                asyncio.run(_run())
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)
                stop.set()

        r1 = threading.Thread(target=_nugget_reader, daemon=True)
        r2 = threading.Thread(target=_entity_claim_reader, daemon=True)
        w1 = threading.Thread(target=_nugget_writer, daemon=True)
        w2 = threading.Thread(target=_mixed_writer, daemon=True)
        for t in (r1, r2, w1, w2):
            t.start()

        await asyncio.to_thread(w1.join, 30.0)
        await asyncio.to_thread(w2.join, 30.0)
        stop.set()
        await asyncio.to_thread(r1.join, 10.0)
        await asyncio.to_thread(r2.join, 10.0)

        for name, t in (("r1", r1), ("r2", r2), ("w1", w1), ("w2", w2)):
            assert not t.is_alive(), f"Thread {name} deadlocked under concurrent OKF RW stress"
        assert errors == [], f"Concurrent OKF RW errors: {errors!r}"
        assert read_counts["nuggets"] > 0
        assert read_counts["entities_claims"] > 0

        all_nuggets = await store.list_knowledge_nuggets(principal=principal, limit=1000)
        nugget_ids = {n.nugget_id for n in all_nuggets}
        expected_nuggets = (
            {f"nug-seed-{i}" for i in range(150)}
            | {f"nug-w1-{i}" for i in range(writer_nuggets_1)}
            | {f"nug-w2-{i}" for i in range(writer_nuggets_2)}
        )
        assert nugget_ids == expected_nuggets

        all_entities = await store.list_entities(principal=principal, limit=1000)
        entity_ids = {e.entity_id for e in all_entities}
        expected_entities = (
            {f"ent-seed-{i}" for i in range(80)}
            | {f"ent-w2-{i}" for i in range(writer_entities_2)}
        )
        assert entity_ids == expected_entities
    finally:
        await store.close()


