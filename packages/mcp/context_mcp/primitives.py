"""Single-source-of-truth caller-bound primitives backing both Raw FastMCP and Code Mode RPC."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError as PydanticValidationError

from context_core.compression import ensure_utc, format_utc
from context_core.exceptions import AuthenticationError, NotFoundError, SurfacePolicyError, ValidationError
from context_core.models import (
    Claim,
    ClaimCreateInput,
    ClaimFacets,
    ContextBundleQuery,
    KnowledgeNuggetCreateInput,
    MemoryUpsertInput,
    NuggetClarification,
    Principal,
    SearchFilter,
)
from context_core.nuggets import KnowledgeNuggetService, validate_trace_url

from context_mcp.runtime import LakeRuntime, make_receipt
from context_mcp.security import sanitize_uri_secrets, validate_safe_uri

VALID_GAP_KINDS = frozenset({"gap", "stale", "wrong", "observation"})
VALID_NUGGET_KINDS = frozenset(
    {"correction", "schema_drift", "nuance", "conflict", "workflow_pattern"}
)
VALID_FLAG_KINDS = VALID_GAP_KINDS | VALID_NUGGET_KINDS
_LEGACY_TO_NUGGET_KIND: dict[str, str] = {
    "wrong": "correction",
    "stale": "schema_drift",
    "gap": "nuance",
    "observation": "workflow_pattern",
}
_CANONICAL_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]*:[a-zA-Z0-9._-]+$")


def _normalize_direction(direction: str) -> str:
    d = (direction or "both").strip().lower()
    if d == "forward":
        return "out"
    if d == "reverse":
        return "in"
    if d not in ("both", "in", "out"):
        return "both"
    return d


def _build_search_filter(
    *,
    entity_types: list[str] | None = None,
    topic_slug: str | None = None,
    facets: dict[str, Any] | None = None,
    scope_types: list[str] | None = None,
    epistemic_statuses: list[str] | None = None,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> SearchFilter:
    f = facets or {}
    return SearchFilter(
        entity_types=entity_types,
        topic_slug=topic_slug,
        domain_nature=f.get("domain_nature"),
        modality=f.get("modality"),
        epistemic_temporal=f.get("epistemic_temporal"),
        actual_stage=f.get("actual_stage"),
        periodicity=f.get("periodicity"),
        ingestion_channel=f.get("ingestion_channel"),
        coverage_statuses=f.get("coverage_statuses"),
        conflicts_only=bool(f.get("conflicts_only", False)),
        scope_types=scope_types,
        epistemic_statuses=epistemic_statuses,
        as_of=ensure_utc(as_of),
        recorded_as_of=ensure_utc(recorded_as_of),
        limit=max(1, min(int(limit), 200)),
        offset=max(0, int(offset)),
    )


def _dump_claim(claim: Claim) -> dict[str, Any]:
    data = claim.model_dump(mode="json")
    if claim.provenance.evidence_uri:
        data["provenance"]["evidence_uri"] = sanitize_uri_secrets(claim.provenance.evidence_uri)
    return data


async def _get_latest_snapshot_version(runtime: LakeRuntime, principal: Principal) -> int | None:
    snap_port = runtime.snapshots
    if snap_port is None:
        return None
    partitions = runtime.policy.allowed_snapshot_partitions(principal)
    for acl_tier, wall_side in partitions:
        try:
            manifest = await snap_port.get_latest_manifest(acl_tier, wall_side)
            if manifest is not None:
                return manifest.version_id
        except Exception:
            continue
    return None


async def tool_filter(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    entity_types: list[str] | None = None,
    topic_slug: str | None = None,
    facets: dict[str, Any] | None = None,
    scope_types: list[str] | None = None,
    epistemic_statuses: list[str] | None = None,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    limit: int = 50,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Metadata & facet slice returning lightweight authorized hits."""
    flt = _build_search_filter(
        entity_types=entity_types,
        topic_slug=topic_slug,
        facets=facets,
        scope_types=scope_types,
        epistemic_statuses=epistemic_statuses,
        as_of=as_of,
        recorded_as_of=recorded_as_of,
        limit=limit,
    )
    hits = await runtime.retrieval.filter_items(flt, principal=principal)
    epochs = await runtime.store.get_epochs()
    snap_ver = await _get_latest_snapshot_version(runtime, principal)
    claim_ids = [h.id for h in hits if h.hit_type == "claim"]
    redacted_ids = [h.id for h in hits if h.hit_type == "claim" and h.evidence_redacted]

    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.filter",
        as_of=flt.as_of,
        recorded_as_of=flt.recorded_as_of,
        snapshot_version=snap_ver,
        claim_ids=claim_ids,
        redacted_evidence_claim_ids=redacted_ids,
    )
    if record_receipt:
        await runtime.store.record_receipt(receipt)

    return {
        "items": [h.model_dump(mode="json") for h in hits],
        "total": len(hits),
        "receipt_id": receipt.receipt_id,
        "snapshot_version": snap_ver,
        "data_epoch": epochs.data_epoch,
        "policy_epoch": epochs.policy_epoch,
        "receipt": receipt.model_dump(mode="json"),
    }


async def tool_search(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    query: str,
    entity_types: list[str] | None = None,
    topic_slug: str | None = None,
    facets: dict[str, Any] | None = None,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    limit: int = 25,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Lexical + alias + facet search across authorized entities, claims, and knowledge items."""
    flt = _build_search_filter(
        entity_types=entity_types,
        topic_slug=topic_slug,
        facets=facets,
        as_of=as_of,
        recorded_as_of=recorded_as_of,
        limit=limit,
    )
    hits = await runtime.retrieval.search(query, flt=flt, principal=principal, limit=flt.limit)
    epochs = await runtime.store.get_epochs()
    snap_ver = await _get_latest_snapshot_version(runtime, principal)
    claim_ids = [h.id for h in hits if h.hit_type == "claim"]
    redacted_ids = [h.id for h in hits if h.hit_type == "claim" and h.evidence_redacted]
    memory_ids = [h.id for h in hits if h.hit_type == "memory"]

    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.search",
        as_of=flt.as_of,
        recorded_as_of=flt.recorded_as_of,
        snapshot_version=snap_ver,
        claim_ids=claim_ids,
        redacted_evidence_claim_ids=redacted_ids,
        memory_ids=memory_ids,
    )
    if record_receipt:
        await runtime.store.record_receipt(receipt)

    return {
        "query": query,
        "hits": [h.model_dump(mode="json") for h in hits],
        "total": len(hits),
        "receipt_id": receipt.receipt_id,
        "snapshot_version": snap_ver,
        "data_epoch": epochs.data_epoch,
        "policy_epoch": epochs.policy_epoch,
        "receipt": receipt.model_dump(mode="json"),
    }


async def tool_read(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    id_or_key: str,
    include_claims: bool = True,
    include_identifiers: bool = True,
    include_lineage: bool = True,
    include_topics: bool = True,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Fetch full authorized entity/knowledge card with redacted evidence stubs; 404-style not_found if denied."""
    eff_as_of = ensure_utc(as_of)
    eff_rec = ensure_utc(recorded_as_of)
    epochs = await runtime.store.get_epochs()
    snap_ver = await _get_latest_snapshot_version(runtime, principal)

    entity = await runtime.store.get_entity(id_or_key, principal=principal)
    if entity is None:
        # Check authorized knowledge items as fallback (zero existence leakage)
        kitems = await runtime.store.list_knowledge_items(principal=principal)
        matched_ki = next(
            (k for k in kitems if k.item_id == id_or_key or k.slug == id_or_key),
            None,
        )
        if matched_ki is None:
            return {
                "found": False,
                "error": {"code": "not_found", "message": "Resource not found"},
                "data_epoch": epochs.data_epoch,
                "policy_epoch": epochs.policy_epoch,
            }
        receipt = make_receipt(
            principal=principal,
            data_epoch=epochs.data_epoch,
            policy_epoch=epochs.policy_epoch,
            tool_or_endpoint="mcp.read",
            as_of=eff_as_of,
            recorded_as_of=eff_rec,
            snapshot_version=snap_ver,
        )
        if record_receipt:
            await runtime.store.record_receipt(receipt)
        return {
            "found": True,
            "kind": "knowledge_item",
            "knowledge_item": matched_ki.model_dump(mode="json"),
            "receipt_id": receipt.receipt_id,
            "snapshot_version": snap_ver,
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
            "receipt": receipt.model_dump(mode="json"),
        }

    claims: list[Claim] = []
    if include_claims:
        claims = await runtime.store.query_claims(
            principal=principal,
            subject_ids=[entity.entity_id],
            as_of=eff_as_of,
            recorded_as_of=eff_rec,
        )
    identifiers = (
        await runtime.store.list_identifiers(entity.entity_id, as_of=eff_as_of, recorded_as_of=eff_rec)
        if include_identifiers
        else []
    )
    lineage = (
        await runtime.store.list_lineage_events(entity.entity_id, principal=principal)
        if include_lineage
        else []
    )
    topics_list: list[dict[str, Any]] = []
    if include_topics:
        attachments = await runtime.store.list_topic_attachments(
            principal=principal, target_id=entity.entity_id
        )
        all_topics = {t.topic_id: t for t in await runtime.store.list_topics(principal=principal)}
        for att in attachments:
            t = all_topics.get(att.topic_id)
            if t is not None:
                topics_list.append(t.model_dump(mode="json"))

    conflicts = await runtime.store.list_conflicts(
        principal=principal, status="open", subject_id=entity.entity_id
    )
    positions = await runtime.store.list_positions(
        principal=principal,
        vehicle_id=entity.entity_id if entity.entity_type == "legal_vehicle" else None,
        issuer_id=entity.entity_id if entity.entity_type == "issuer" else None,
    )
    if entity.entity_type not in ("legal_vehicle", "issuer"):
        positions = []
    coverages = (
        await runtime.store.list_coverages(principal=principal, issuer_id=entity.entity_id)
        if entity.entity_type == "issuer"
        else []
    )

    claim_ids = [c.claim_id for c in claims]
    redacted_ids = [c.claim_id for c in claims if c.evidence_redacted]
    conflict_ids = [cf.conflict_set_id for cf in conflicts]

    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.read",
        as_of=eff_as_of,
        recorded_as_of=eff_rec,
        snapshot_version=snap_ver,
        claim_ids=claim_ids,
        redacted_evidence_claim_ids=redacted_ids,
        conflict_set_ids=conflict_ids,
    )
    if record_receipt:
        await runtime.store.record_receipt(receipt)

    return {
        "found": True,
        "kind": "entity",
        "entity": entity.model_dump(mode="json"),
        "claims": [_dump_claim(c) for c in claims],
        "facts": [_dump_claim(c) for c in claims if c.channel == "fact"],
        "directives": [_dump_claim(c) for c in claims if c.channel == "directive"],
        "identifiers": [i.model_dump(mode="json") for i in identifiers],
        "lineage": [ev.model_dump(mode="json") for ev in lineage],
        "topics": topics_list,
        "conflicts": [cf.model_dump(mode="json") for cf in conflicts],
        "positions": [p.model_dump(mode="json") for p in positions],
        "coverages": [cv.model_dump(mode="json") for cv in coverages],
        "receipt_id": receipt.receipt_id,
        "snapshot_version": snap_ver,
        "data_epoch": epochs.data_epoch,
        "policy_epoch": epochs.policy_epoch,
        "receipt": receipt.model_dump(mode="json"),
    }


async def tool_neighbours(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    id_or_key: str,
    depth: int = 1,
    direction: str = "both",
    predicates: list[str] | None = None,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Bounded-hop (1-3) bidirectional/directional traversal omitting unauthorized neighbors."""
    eff_depth = max(1, min(int(depth), 3))
    eff_dir = _normalize_direction(direction)
    eff_as_of = ensure_utc(as_of)
    eff_rec = ensure_utc(recorded_as_of)

    # Zero-leakage root existence check
    entity = await runtime.store.get_entity(id_or_key, principal=principal)
    epochs = await runtime.store.get_epochs()
    if entity is None:
        return {
            "found": False,
            "error": {"code": "not_found", "message": "Resource not found"},
            "nodes": [],
            "edges": [],
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
        }

    graph = await runtime.retrieval.neighbours(
        entity.entity_id,
        principal=principal,
        depth=eff_depth,
        direction=eff_dir,
        predicates=predicates,
        as_of=eff_as_of,
        recorded_as_of=eff_rec,
    )
    snap_ver = await _get_latest_snapshot_version(runtime, principal)
    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.neighbours",
        as_of=eff_as_of,
        recorded_as_of=eff_rec,
        snapshot_version=snap_ver,
    )
    if record_receipt:
        await runtime.store.record_receipt(receipt)

    payload = graph.model_dump(mode="json")
    payload.update(
        {
            "found": True,
            "root_id": entity.entity_id,
            "depth": eff_depth,
            "direction": eff_dir,
            "receipt_id": receipt.receipt_id,
            "snapshot_version": snap_ver,
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
            "receipt": receipt.model_dump(mode="json"),
        }
    )
    return payload


async def tool_impact(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    node_id: str,
    max_depth: int = 5,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """ACL-enforced reverse-BFS impact traversal from any authorized node."""
    eff_as_of = ensure_utc(as_of)
    eff_rec = ensure_utc(recorded_as_of)
    epochs = await runtime.store.get_epochs()

    try:
        impact = await runtime.graph.impact_traversal(
            node_id,
            principal=principal,
            max_depth=max(1, min(int(max_depth), 6)),
            as_of=eff_as_of,
            recorded_as_of=eff_rec,
        )
    except NotFoundError:
        return {
            "found": False,
            "error": {"code": "not_found", "message": "Resource not found"},
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
        }

    snap_ver = await _get_latest_snapshot_version(runtime, principal)
    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.impact",
        as_of=eff_as_of,
        recorded_as_of=eff_rec,
        snapshot_version=snap_ver,
    )
    if record_receipt:
        await runtime.store.record_receipt(receipt)

    data = impact.model_dump(mode="json")
    data["found"] = True
    data["receipt_id"] = receipt.receipt_id
    data["snapshot_version"] = snap_ver
    data["data_epoch"] = epochs.data_epoch
    data["policy_epoch"] = epochs.policy_epoch
    data["receipt"] = receipt.model_dump(mode="json")
    return data


async def tool_lookup(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    canonical_key: str,
    predicate: str,
    context_purpose: str = "general",
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    snapshot_version: int | None = None,
    record_receipt: bool = True,
) -> dict[str, Any]:
    """Deterministic exact mapping lookup (approved facts + conflict flag; excludes unverified observations)."""
    eff_as_of = ensure_utc(as_of)
    eff_rec = ensure_utc(recorded_as_of)
    epochs = await runtime.store.get_epochs()
    snap_ver = snapshot_version or await _get_latest_snapshot_version(runtime, principal)

    entity = await runtime.store.get_entity(canonical_key, principal=principal)
    if entity is None:
        return {
            "found": False,
            "error": {"code": "not_found", "message": "Resource not found"},
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
        }

    claims = await runtime.store.query_claims(
        principal=principal,
        subject_ids=[entity.entity_id],
        predicates=[predicate],
        context_purpose=context_purpose if context_purpose != "general" else None,
        as_of=eff_as_of,
        recorded_as_of=eff_rec,
    )
    if context_purpose != "general":
        exact = [c for c in claims if c.context_purpose == context_purpose]
        if exact:
            claims = exact
    else:
        exact_general = [c for c in claims if c.context_purpose == "general"]
        if exact_general:
            claims = exact_general

    approved = [c for c in claims if c.epistemic_status == "approved_fact"]
    disputed = [c for c in claims if c.epistemic_status == "disputed"]
    # Never inject unverified_observation into deterministic lookup
    approved.sort(key=lambda c: (c.valid_from, c.recorded_at, c.claim_id), reverse=True)
    primary = approved[0] if approved else None

    open_conflicts = [
        cf
        for cf in await runtime.store.list_conflicts(
            principal=principal, status="open", subject_id=entity.entity_id
        )
        if cf.predicate == predicate
        and (context_purpose == "general" or cf.context_purpose == context_purpose)
    ]

    surfaced_claims = ([primary] if primary else []) + disputed
    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.lookup",
        as_of=eff_as_of,
        recorded_as_of=eff_rec,
        snapshot_version=snap_ver,
        claim_ids=[c.claim_id for c in surfaced_claims],
        redacted_evidence_claim_ids=[c.claim_id for c in surfaced_claims if c.evidence_redacted],
        conflict_set_ids=[cf.conflict_set_id for cf in open_conflicts],
    )
    if record_receipt:
        await runtime.store.record_receipt(receipt)

    return {
        "found": primary is not None or bool(disputed),
        "canonical_key": entity.canonical_key,
        "entity_id": entity.entity_id,
        "predicate": predicate,
        "context_purpose": primary.context_purpose if primary else context_purpose,
        "value": primary.object_value if primary else None,
        "object_entity_id": primary.object_entity_id if primary else None,
        "claim": _dump_claim(primary) if primary else None,
        "has_conflict": bool(open_conflicts or disputed),
        "conflict_set_ids": [cf.conflict_set_id for cf in open_conflicts],
        "disputed_claims": [_dump_claim(c) for c in disputed],
        "receipt_id": receipt.receipt_id,
        "snapshot_version": snap_ver,
        "data_epoch": epochs.data_epoch,
        "policy_epoch": epochs.policy_epoch,
        "receipt": receipt.model_dump(mode="json"),
    }


async def tool_resolve_context(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    entity_keys: list[str],
    skill_id: str | None = None,
    project_id: str | None = None,
    run_id: str | None = None,
    include_unverified: bool = False,
    as_of: datetime | str | None = None,
    recorded_as_of: datetime | str | None = None,
    snapshot_version: int | None = None,
) -> dict[str, Any]:
    """Two-channel stratified context bundle (facts, directives, conflicts, memories, receipt)."""
    query = ContextBundleQuery(
        entity_keys=entity_keys,
        skill_id=skill_id,
        project_id=project_id,
        run_id=run_id,
        include_unverified=include_unverified,
        as_of=ensure_utc(as_of),
        recorded_as_of=ensure_utc(recorded_as_of),
        snapshot_version=snapshot_version,
        tool_or_endpoint="mcp.resolve_context",
    )
    bundle = await runtime.retrieval.resolve_context(query, principal=principal)
    data = bundle.model_dump(mode="json")
    data["receipt_id"] = bundle.receipt.receipt_id
    data["snapshot_version"] = bundle.receipt.snapshot_version
    data["data_epoch"] = bundle.receipt.data_epoch
    data["policy_epoch"] = bundle.receipt.policy_epoch
    return data


def get_nugget_service(runtime: LakeRuntime) -> KnowledgeNuggetService:
    """Return the runtime's KnowledgeNuggetService (lazily instantiating a fallback if not pre-wired)."""
    svc = runtime.extra.get("nuggets")
    if isinstance(svc, KnowledgeNuggetService):
        return svc
    versions_obj = runtime.extra.get("versions")
    skills_obj = runtime.extra.get("skills")
    svc = KnowledgeNuggetService(
        get_store=lambda: runtime.store,
        get_policy=lambda: runtime.policy,
        get_versions=versions_obj if callable(versions_obj) else (lambda: versions_obj),
        get_skills=skills_obj if callable(skills_obj) else (lambda: skills_obj),
    )
    runtime.extra["nuggets"] = svc
    return svc


def _validate_trace_url(trace_url: str | None) -> str | None:
    cleaned = validate_safe_uri(trace_url, field_name="trace_url")
    if not cleaned:
        return None
    try:
        return validate_trace_url(cleaned)
    except ValidationError as exc:
        raise ValidationError(
            str(exc),
            code="ssrf_blocked",
            status_code=400,
        ) from exc


def _normalize_clarifications(
    raw: list[dict[str, Any]] | None, principal: Principal
) -> list[NuggetClarification]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValidationError("clarifications must be a list of {question, answer} dicts")
    out: list[NuggetClarification] = []
    for item in raw:
        if isinstance(item, NuggetClarification):
            out.append(item)
            continue
        if not isinstance(item, dict):
            raise ValidationError("Each clarification must be a dict with 'question' and 'answer'")
        q = str(item.get("question") or item.get("q") or "").strip()
        a = str(item.get("answer") or item.get("a") or "").strip()
        if not q or not a:
            raise ValidationError("Each clarification requires non-empty 'question' and 'answer'")
        payload: dict[str, Any] = {
            "question": q,
            "answer": a,
            "answered_by": item.get("answered_by") or principal.user_id,
        }
        if item.get("answered_at") is not None:
            payload["answered_at"] = item["answered_at"]
        try:
            out.append(NuggetClarification.model_validate(payload))
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid clarification entry: {exc}") from exc
    return out


def _opt_str(val: Any, field_name: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValidationError(f"{field_name} must be a string")
    return val


async def tool_flag_knowledge_gap(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    subject_key_or_topic: str | None = None,
    kind: str = "gap",
    description: str = "",
    severity: str = "medium",
    suggested_source: str | None = None,
    trace_id: str | None = None,
    trace_url: str | None = None,
    source_platform: str | None = None,
    skill_id: str | None = None,
    knowledge_item_id: str | None = None,
    section_id: str | None = None,
    snippet_excerpt: str | None = None,
    suggested_fix: str | None = None,
    clarifications: list[dict[str, Any]] | None = None,
    auto_propose: bool = True,
) -> dict[str, Any]:
    """Record a quarantined observation OR ingest a BYO-Traces KnowledgeNugget into ADR-007 redlines."""
    subject_key_or_topic = _opt_str(subject_key_or_topic, "subject_key_or_topic")
    kind_val = _opt_str(kind, "kind")
    description = _opt_str(description, "description") or ""
    severity = _opt_str(severity, "severity") or "medium"
    suggested_source = _opt_str(suggested_source, "suggested_source")
    trace_id = _opt_str(trace_id, "trace_id")
    trace_url = _opt_str(trace_url, "trace_url")
    source_platform = _opt_str(source_platform, "source_platform")
    skill_id = _opt_str(skill_id, "skill_id")
    knowledge_item_id = _opt_str(knowledge_item_id, "knowledge_item_id")
    section_id = _opt_str(section_id, "section_id")
    snippet_excerpt = _opt_str(snippet_excerpt, "snippet_excerpt")
    suggested_fix = _opt_str(suggested_fix, "suggested_fix")

    norm_kind = (kind_val or "gap").strip().lower()
    if norm_kind not in VALID_FLAG_KINDS:
        raise ValidationError(f"Invalid kind '{kind}'; expected one of {sorted(VALID_FLAG_KINDS)}")

    safe_source = validate_safe_uri(suggested_source, field_name="suggested_source")
    if safe_source and safe_source.lower().startswith(("http://", "https://")):
        safe_source = _validate_trace_url(safe_source)
    safe_trace_url = _validate_trace_url(trace_url)

    has_nugget_fields = any(
        val is not None and val != "" and val != []
        for val in (
            trace_id,
            safe_trace_url,
            source_platform,
            skill_id,
            knowledge_item_id,
            section_id,
            snippet_excerpt,
            suggested_fix,
            clarifications,
        )
    )
    is_nugget = (norm_kind in VALID_NUGGET_KINDS) or has_nugget_fields

    if not is_nugget:
        # 100% backward-compatible legacy quarantined observation path
        subj = (subject_key_or_topic or "").strip()
        target = await runtime.store.get_entity(subj, principal=principal) if subj else None
        if target is None:
            entities = await runtime.store.list_entities(principal=principal, limit=50)
            target = next((e for e in entities if e.canonical_key == "proj:q1-2026-audit"), None)
            if target is None and entities:
                target = entities[0]
        if target is None:
            raise NotFoundError("No authorized subject entity available for knowledge gap report")

        payload = ClaimCreateInput(
            subject_id=target.entity_id,
            subject_canonical_key=target.canonical_key,
            predicate=f"knowledge_{norm_kind}",
            object_value=f"[{severity.upper()}] {subj or target.canonical_key}: {description}",
            context_purpose="knowledge_factory",
            scope_type="firm",
            scope_id="firm",
            channel="fact",
            epistemic_status="unverified_observation",
            kind=norm_kind,
            is_mandatory=False,
            facets=ClaimFacets(
                domain_nature="non_financial",
                modality="qualitative",
                epistemic_temporal="actual",
                periodicity="point_in_time",
                ingestion_channel="agent_extracted",
            ),
            source_system="agent:flag_knowledge_gap",
            evidence_uri=safe_source,
            excerpt=description[:400],
            wall_side=target.wall_side,
            read_acl_groups=list(target.read_acl_groups),
            write_acl_groups=list(target.write_acl_groups),
            force_supersede=False,
        )
        res = await runtime.store.write_claim(payload, principal=principal)
        epochs = await runtime.store.get_epochs()
        receipt = make_receipt(
            principal=principal,
            data_epoch=res.data_epoch,
            policy_epoch=epochs.policy_epoch,
            tool_or_endpoint="mcp.flag_knowledge_gap",
            claim_ids=[res.claim.claim_id],
        )
        await runtime.store.record_receipt(receipt)
        return {
            "quarantined": True,
            "kind": norm_kind,
            "severity": severity,
            "claim": _dump_claim(res.claim),
            "conflict_detected": res.conflict_detected,
            "conflict_set_id": res.conflict_set_id,
            "data_epoch": res.data_epoch,
            "policy_epoch": epochs.policy_epoch,
            "receipt_id": receipt.receipt_id,
        }

    # BYO-Traces KnowledgeNugget delegation path
    nugget_kind = (
        norm_kind if norm_kind in VALID_NUGGET_KINDS else _LEGACY_TO_NUGGET_KIND[norm_kind]
    )
    subj = (subject_key_or_topic or "").strip()
    eff_skill_id = (skill_id or "").strip() or None
    eff_ki_id = (knowledge_item_id or "").strip() or None
    eff_entity_key: str | None = None
    inferred_title: str | None = None

    if subj:
        subj_low = subj.lower()
        if subj_low.startswith("kf:"):
            if eff_ki_id is None:
                suffix = subj[3:].strip()
                if suffix:
                    eff_ki_id = f"kf:{suffix}"
        elif subj_low.startswith("skill:"):
            if eff_skill_id is None:
                suffix = subj[6:].strip()
                if suffix:
                    eff_skill_id = suffix
        elif _CANONICAL_KEY_RE.match(subj):
            eff_entity_key = subj
        else:
            inferred_title = subj

    eff_snippet = (snippet_excerpt or "").strip() or (description or "").strip()
    eff_fix = (suggested_fix or "").strip() or (description or "").strip() or eff_snippet
    if not eff_snippet and not eff_fix:
        raise ValidationError("Either description or snippet_excerpt/suggested_fix is required")
    if not eff_snippet:
        eff_snippet = eff_fix

    eff_title = (
        inferred_title
        or ((description or "").strip()[:120] or None)
        or (eff_snippet[:120] if eff_snippet else None)
    )
    eff_trace_url = safe_trace_url or (
        safe_source
        if safe_source and safe_source.lower().startswith(("http://", "https://"))
        else None
    )
    norm_clarifications = _normalize_clarifications(clarifications, principal)

    try:
        nugget_in = KnowledgeNuggetCreateInput(
            kind=nugget_kind,  # type: ignore[arg-type]
            title=eff_title,
            trace_id=(trace_id or "").strip() or None,
            trace_url=eff_trace_url,
            source_platform=source_platform or ("local_harness" if trace_id or eff_trace_url else "manual"),  # type: ignore[arg-type]
            skill_id=eff_skill_id,
            knowledge_item_id=eff_ki_id,
            entity_key=eff_entity_key,
            section_id=(section_id or "").strip() or None,
            snippet_excerpt=eff_snippet,
            suggested_fix=eff_fix,
            clarifications=norm_clarifications,
            auto_propose=bool(auto_propose),
        )
    except PydanticValidationError as exc:
        raise ValidationError(f"Invalid knowledge nugget payload: {exc}") from exc

    svc = get_nugget_service(runtime)
    result = await svc.create_nugget(
        nugget_in,
        principal=principal,
        tool_or_endpoint="mcp.flag_knowledge_gap",
    )
    epochs = await runtime.store.get_epochs()
    nugget_dict = (
        result["nugget"].model_dump(mode="json")
        if hasattr(result["nugget"], "model_dump")
        else result["nugget"]
    )
    change_set = result.get("change_set")
    if hasattr(change_set, "model_dump"):
        change_set = change_set.model_dump(mode="json")
    change_set_id = (
        nugget_dict.get("change_set_id")
        or result.get("change_id")
        or (change_set.get("change_id") if isinstance(change_set, dict) else None)
    )
    return {
        # Legacy keys (100% preserved)
        "quarantined": True,
        "kind": nugget_dict["kind"],
        "severity": severity,
        "claim": None,
        "conflict_detected": False,
        "conflict_set_id": None,
        "data_epoch": result.get("data_epoch", epochs.data_epoch),
        "policy_epoch": epochs.policy_epoch,
        "receipt_id": result["receipt_id"],
        # BYO-Traces nugget keys
        "nugget": nugget_dict,
        "nugget_id": nugget_dict["nugget_id"],
        "change_set_id": change_set_id,
        "change_id": result.get("change_id") or change_set_id,
        "change_set": change_set,
        "status": nugget_dict["status"],
    }


async def tool_propose_update(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    subject_canonical_key: str,
    predicate: str,
    object_value: str,
    rationale: str,
    kind: str = "observation",
    context_purpose: str = "general",
    evidence_uri: str | None = None,
    valid_from: datetime | str | None = None,
    valid_to: datetime | str | None = None,
) -> dict[str, Any]:
    """Quarantined update proposal: ALWAYS writes unverified_observation and NEVER overwrites approved_fact."""
    norm_kind = (kind or "observation").strip().lower()
    if norm_kind not in VALID_GAP_KINDS:
        raise ValidationError(f"Invalid kind '{kind}'; expected one of {sorted(VALID_GAP_KINDS)}")

    safe_uri = validate_safe_uri(evidence_uri, field_name="evidence_uri")
    target = await runtime.store.get_entity(subject_canonical_key, principal=principal)
    if target is None:
        raise NotFoundError("Resource not found")

    payload = ClaimCreateInput(
        subject_id=target.entity_id,
        subject_canonical_key=target.canonical_key,
        predicate=predicate,
        object_value=object_value,
        context_purpose=context_purpose or "general",
        scope_type="firm",
        scope_id="firm",
        channel="fact",
        epistemic_status="unverified_observation",
        kind=norm_kind,
        is_mandatory=False,
        facets=ClaimFacets(
            domain_nature="non_financial",
            modality="qualitative",
            epistemic_temporal="actual",
            periodicity="evergreen",
            ingestion_channel="agent_extracted",
        ),
        source_system="agent:propose_update",
        evidence_uri=safe_uri,
        excerpt=rationale[:400],
        wall_side=target.wall_side,
        read_acl_groups=list(target.read_acl_groups),
        write_acl_groups=list(target.write_acl_groups),
        valid_from=ensure_utc(valid_from),
        valid_to=ensure_utc(valid_to),
        force_supersede=False,
    )
    res = await runtime.store.write_claim(payload, principal=principal)
    epochs = await runtime.store.get_epochs()
    receipt = make_receipt(
        principal=principal,
        data_epoch=res.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.propose_update",
        claim_ids=[res.claim.claim_id],
        conflict_set_ids=[res.conflict_set_id] if res.conflict_set_id else [],
    )
    await runtime.store.record_receipt(receipt)
    return {
        "quarantined": True,
        "epistemic_status": "unverified_observation",
        "kind": norm_kind,
        "claim": _dump_claim(res.claim),
        "conflict_detected": res.conflict_detected,
        "conflict_set_id": res.conflict_set_id,
        "data_epoch": res.data_epoch,
        "policy_epoch": epochs.policy_epoch,
        "receipt_id": receipt.receipt_id,
    }


async def tool_memory_upsert(
    runtime: LakeRuntime,
    principal: Principal,
    *,
    key: str,
    content: str,
    scope_type: str = "user",
    skill_id: str | None = None,
    tags: list[str] | None = None,
    linked_entity_ids: list[str] | None = None,
    linked_topic_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Write or update caller's personal memory; strictly blocked on shared/service surfaces."""
    if not runtime.policy.is_memory_allowed(principal):
        raise SurfacePolicyError(
            "Personal memory is disabled on shared channels or service identities",
            code="surface_policy_blocked",
            status_code=403,
        )
    if scope_type not in ("user", "user_x_skill", "run"):
        raise ValidationError(f"Unsupported personal memory scope_type: {scope_type}")

    record = await runtime.store.upsert_memory(
        MemoryUpsertInput(
            scope_type=scope_type,  # type: ignore[arg-type]
            skill_id=skill_id,
            key=key,
            content=content,
            tags=list(tags or []),
            linked_entity_ids=list(linked_entity_ids or []),
            linked_topic_ids=list(linked_topic_ids or []),
        ),
        principal=principal,
    )
    epochs = await runtime.store.get_epochs()
    receipt = make_receipt(
        principal=principal,
        data_epoch=epochs.data_epoch,
        policy_epoch=epochs.policy_epoch,
        tool_or_endpoint="mcp.memory_upsert",
        memory_ids=[record.memory_id],
    )
    await runtime.store.record_receipt(receipt)
    return {
        "memory": record.model_dump(mode="json"),
        "data_epoch": epochs.data_epoch,
        "policy_epoch": epochs.policy_epoch,
        "receipt_id": receipt.receipt_id,
    }


async def read_memory_me_resource(runtime: LakeRuntime, principal: Principal) -> dict[str, Any]:
    """Read FastMCP resource `context://memory/me` respecting OBO + direct channel gating."""
    if principal.revoked or await runtime.store.is_principal_revoked(principal.user_id):
        raise AuthenticationError("Principal has been revoked")

    if not runtime.policy.is_memory_allowed(principal):
        reason = (
            "Personal context disabled in shared channel"
            if principal.channel_mode == "shared"
            else "Personal context disabled for service identity"
        )
        return {
            "memory_enabled": False,
            "disabled_reason": reason,
            "notes": [],
            "watchlist": None,
            "alerts": [],
        }

    notes = await runtime.store.list_memories(principal=principal)
    watchlist = await runtime.store.get_watchlist(principal=principal)
    return {
        "memory_enabled": True,
        "disabled_reason": None,
        "notes": [n.model_dump(mode="json") for n in notes],
        "watchlist": watchlist.model_dump(mode="json"),
        "alerts": [a.model_dump(mode="json") for a in watchlist.alerts],
    }


async def read_skill_resource(
    runtime: LakeRuntime, principal: Principal, skill_id: str
) -> dict[str, Any]:
    """Read FastMCP resource `context://skills/{skill_id}` with zero existence leakage."""
    if principal.revoked or await runtime.store.is_principal_revoked(principal.user_id):
        raise AuthenticationError("Principal has been revoked")

    items = await runtime.store.list_knowledge_items(principal=principal, kind="skill_procedure")
    norm = skill_id.strip().lower().removeprefix("skill:")
    for item in items:
        if (
            item.slug.lower() == norm
            or item.item_id.lower() == skill_id.lower()
            or str(item.metadata.get("name", "")).lower() == norm
        ):
            return {
                "found": True,
                "skill_id": item.slug,
                "display_name": item.display_name,
                "include_tools": item.metadata.get("include_tools", []),
                "metadata": item.metadata,
                "body_markdown": item.body_markdown,
                "content_sha256": item.content_sha256,
                "source_path": item.source_path,
                "recorded_at": format_utc(item.recorded_at),
            }
    return {"found": False, "error": {"code": "not_found", "message": "Skill not found"}}
