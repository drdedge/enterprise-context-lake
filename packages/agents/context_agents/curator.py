"""Background Knowledge Factory Curator: zero-LLM SHA-256 staleness pre-pass, wall-isolated passes, and ADR-007 ChangeSets."""

from __future__ import annotations

import difflib
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
import yaml

from context_core.compression import (
    format_utc,
    lf_sha256_file,
    lf_sha256_text,
    normalize_lf_text,
    to_posix_path,
    utc_now,
)
from context_core.exceptions import AuthorizationError
from context_core.frontmatter import extract_frontmatter_wall_side, strip_yaml_frontmatter
from context_core.model_boundary import external_model_allowed
from context_core.models import (
    ClaimCreateInput,
    CuratorConfig,
    CuratorDraftPatch,
    KnowledgeItem,
    KnowledgeNugget,
    Principal,
    StalenessItem,
    StalenessReport,
    WallSide,
)
from context_core.nuggets import (
    patch_markdown_section,
    render_nugget_markdown_block,
    scrub_trace_url,
    strictest_wall,
)
from context_core.policy import wall_allows
from context_core.ports import PolicyPort, StalenessCheckable, StorePort
from context_core.skill_context import normalize_skill_slug
from context_core.tracing import mark_trace_wall_side, traced
from context_core.versioning import ChangeItemInput, ChangeSet, claim_slot_id

try:  # Optional adapter-level ContextVar so VersionedStore attributes implicit writes cleanly
    from context_adapters.versioned_store import current_actor as _current_actor_var
except ImportError:  # pragma: no cover
    _current_actor_var = None  # type: ignore[assignment]


CURATOR_SERVICE_GROUP = "curator-service"

_PUBLIC_CURATOR_GROUPS: frozenset[str] = frozenset(
    {
        "firm-all",
        "reporting-readers",
        "product-team",
        CURATOR_SERVICE_GROUP,
    }
)

_PRIVATE_CURATOR_GROUPS: frozenset[str] = _PUBLIC_CURATOR_GROUPS | frozenset(
    {
        "mnpi-project-cobalt",
        "custodian-legal-docs",
    }
)

_ABOVE_WALL_CURATOR_GROUPS: frozenset[str] = _PRIVATE_CURATOR_GROUPS

_CURATOR_GROUPS_BY_WALL: dict[WallSide, frozenset[str]] = {
    WallSide.public_side: _PUBLIC_CURATOR_GROUPS,
    WallSide.private_side: _PRIVATE_CURATOR_GROUPS,
    WallSide.above_the_wall: _ABOVE_WALL_CURATOR_GROUPS,
}

CURATOR_SERVICE_USER_IDS: frozenset[str] = frozenset(
    {
        f"agent:curator:{WallSide.public_side.value}",
        f"agent:curator:{WallSide.private_side.value}",
        f"agent:curator:{WallSide.above_the_wall.value}",
    }
)

DEFAULT_CURATOR_INSTRUCTIONS = (
    "Prioritize actionable corrections, schema drift, and stale evidence into concise Markdown redlines."
)


def make_curator_service_principal(wall_side: WallSide | str) -> Principal:
    """Create a least-privilege wall-scoped service principal for a single Curator pass.

    Holds strictly read-only groups with ZERO overlap against any steward, write-ACL,
    ``owner_group``, or release-manager group (NEVER grants ``fund-stewards``,
    ``compliance-oversight``, ``investment-team``, ``ir-rp-team``, ``crm-writers``,
    ``public-research``, ``private-credit-deal-team``, ``pm-credit``,
    ``release_manager_groups``, or steward roles) so:
    1. Cross-wall reads are physically impossible under ``PolicyEngine``.
    2. Curator-authored ChangeSets always land in ``proposed`` for independent steward review
       with zero self-approval deadlock (never triggers ``steward-self`` auto-merge) and zero
       ability to approve ChangeSets, reject others' ChangeSets, or cut releases.
    3. ``actor_mode="service"`` prevents reading any user's personal memory notes.
    """
    ws = wall_side if isinstance(wall_side, WallSide) else WallSide(str(wall_side))
    return Principal(
        user_id=f"agent:curator:{ws.value}",
        display_name=f"Background Curator ({ws.value})",
        email=f"curator-{ws.value.replace('_', '-')}@agents.meridian.local",
        roles=frozenset({"curator_agent"}),
        groups=_CURATOR_GROUPS_BY_WALL[ws],
        wall_side=ws,
        auth_mode="local_mock",
        actor_mode="service",
        channel_mode="direct",
        revoked=False,
    )


def _is_curator_service_principal(principal: Principal) -> bool:
    return (
        not principal.revoked
        and principal.user_id in CURATOR_SERVICE_USER_IDS
        and principal.actor_mode == "service"
    )


def _is_steward(principal: Principal) -> bool:
    if (
        principal.revoked
        or principal.actor_mode == "service"
        or principal.user_id in CURATOR_SERVICE_USER_IDS
    ):
        return False
    return bool(
        principal.groups.intersection({"fund-stewards", "compliance-oversight"})
        or principal.roles.intersection({"fund_steward", "compliance_reviewer", "managing_director"})
    )


def _normalize_patch_read_acl(base_groups: Sequence[str], *, wall_side: WallSide) -> list[str]:
    """Deduplicate source read ACLs while keeping non-public patches readable by same/higher-wall curators.

    On non-public walls, ``"firm-all"`` is always stripped (falling back to ``"compliance-oversight"``
    if empty) so a non-public ``CuratorDraftPatch`` can never be widened to ``"firm-all"``.
    Wall-safe because ``PolicyEngine.can_read_record`` enforces
    ``wall_allows(principal.wall_side, patch.wall_side)`` before checking group intersection,
    so ``agent:curator:public_side`` and public users remain strictly blocked from non-public patches.
    """
    out: list[str] = []
    seen: set[str] = set()
    for grp in base_groups:
        if not grp or grp in seen:
            continue
        if wall_side != WallSide.public_side and grp == "firm-all":
            continue
        seen.add(grp)
        out.append(grp)
    if not out:
        fallback = "firm-all" if wall_side == WallSide.public_side else "compliance-oversight"
        out.append(fallback)
        seen.add(fallback)
    if wall_side != WallSide.public_side and CURATOR_SERVICE_GROUP not in seen:
        out.append(CURATOR_SERVICE_GROUP)
    return out


def _build_unified_diff(target_label: str, before_lines: list[str], after_lines: list[str]) -> str:
    diff = difflib.unified_diff(
        before_lines,
        after_lines,
        fromfile=f"a/{target_label}",
        tofile=f"b/{target_label}",
        lineterm="",
    )
    return "\n".join(diff)


def _strip_yaml_frontmatter(raw_text: str) -> str:
    return strip_yaml_frontmatter(raw_text)


def _extract_frontmatter_wall_side(path: Path) -> WallSide | None:
    """Parse optional YAML frontmatter wall_side from a disk file (fail-closed on malformed frontmatter)."""
    return extract_frontmatter_wall_side(path)


def _append_stale_reverification_notice(
    body_markdown: str,
    *,
    item_id: str,
    reason: str,
    evidence_path: str,
    expected_sha256: str,
    actual_sha256: str | None,
) -> str:
    normalized = normalize_lf_text(body_markdown or "")
    start_marker = f"<!-- curator:stale:{item_id} -->"
    end_marker = f"<!-- /curator:stale:{item_id} -->"
    block = normalize_lf_text(
        "\n".join(
            [
                start_marker,
                f"**[stale:{reason}] Re-verification Required**",
                "",
                (
                    f"Source `{evidence_path}` drifted (`{reason}`; "
                    f"expected `{expected_sha256[:12]}`, actual `{(actual_sha256 or 'MISSING')[:12]}`)."
                ),
                end_marker,
            ]
        )
    )
    start_idx = normalized.find(start_marker)
    end_idx = normalized.find(end_marker)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        replaced = normalized[:start_idx] + block + normalized[end_idx + len(end_marker) :]
        return normalize_lf_text(replaced).rstrip("\n") + "\n"
    prefix = normalized.rstrip("\n")
    if "## Curated Updates" in prefix:
        return normalize_lf_text(f"{prefix}\n\n{block}\n")
    if prefix.strip():
        return normalize_lf_text(f"{prefix}\n\n## Curated Updates\n\n{block}\n")
    return normalize_lf_text(f"## Curated Updates\n\n{block}\n")


class CuratorPassResult(BaseModel):
    """Result of a single wall-isolated BackgroundCurator pass."""

    wall_side: WallSide
    started_at: str
    finished_at: str
    staleness_report: StalenessReport
    created_patches: list[CuratorDraftPatch] = Field(default_factory=list)
    created_change_sets: list[dict[str, Any]] = Field(default_factory=list)
    processed_nugget_ids: list[str] = Field(default_factory=list)
    status: Literal["completed", "error"] = "completed"
    error: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "wall_side": self.wall_side.value,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stale_count": self.staleness_report.stale_count,
            "patches_created": len(self.created_patches),
            "change_sets_created": len(self.created_change_sets),
            "nuggets_processed": len(self.processed_nugget_ids),
            "status": self.status,
        }


class BackgroundCurator:
    """Two-stage Knowledge Factory Curator (ADR-003 §2, ADR-004 §2, ADR-007).

    Stage 1 (Zero-LLM SHA-256 Staleness Pre-Pass):
      - Compares expected LF-normalized/binary SHA-256 hashes on stored Claims and KnowledgeItems
        against source files on disk (and OKF `.sha256.json` sidecars when StorePort supports it).
    Stage 2A (Wall-Isolated Draft Patch Synthesis):
      - Emits reviewable `CuratorDraftPatch` diffs (`status="pending_steward_review"`) for stale
        evidence and quarantined `unverified_observation` / `flag_knowledge_gap` items.
      - Strictly partitioned by `wall_side`: `private_side` items NEVER cross into `public_side` patches.
      - NEVER auto-mutates any live `approved_fact` claim!
    Stage 2B (Real ADR-007 ChangeSet Proposals):
      - Consumes `ingested` `KnowledgeNugget`s + Stage 1 stale `KnowledgeItem`s strictly on a single
        `wall_side`, deduplicated against open `proposed` ChangeSets, authored by `agent:curator:<ws>`.
      - Emits pointer-only `lake.proposal.created` SEP-3415 events (zero prose on wire).
    """

    def __init__(
        self,
        *,
        store: StorePort,
        policy: PolicyPort,
        repo_root: Path | None = None,
        versions: Any | None = None,
        skills: Any | None = None,
        nuggets: Any | None = None,
        config: CuratorConfig | None = None,
        llm_mode: str = "deterministic",
    ) -> None:
        self._store = store
        self._policy = policy
        self._repo_root = repo_root or Path(__file__).resolve().parents[3]
        self._versions = versions
        self._skills = skills
        self._nuggets = nuggets
        self._config = config
        self._llm_mode = llm_mode

    def _vault_dirs(self) -> list[Path]:
        """Collect resolved OKF vault directory paths from the active store (unwrapping proxies)."""
        dirs: list[Path] = []
        seen: set[int] = set()
        cur: Any = self._store
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            vd = getattr(cur, "vault_dir", None)
            if vd is not None:
                try:
                    dirs.append(Path(vd).resolve())
                except OSError:
                    pass
            cur = getattr(cur, "_inner", None) or getattr(cur, "inner", None)
        return dirs

    def _resolve_safe_source_path(
        self,
        raw_path: str,
        *,
        expected_wall: WallSide | None = None,
        require_knowledge_root: bool = False,
    ) -> Path | None:
        """Resolve a repository-relative source path with strict containment and frontmatter wall checks."""
        if not raw_path or not isinstance(raw_path, str):
            return None
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw_path):
            return None
        if "\\" in raw_path:
            return None
        cleaned = to_posix_path(raw_path.strip())
        if not cleaned or "://" in cleaned:
            return None
        if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":"):
            return None
        parts = cleaned.split("/")
        if any(seg in ("", "..") for seg in parts):
            return None

        try:
            repo_root = self._repo_root.resolve()
            raw_candidate = repo_root / cleaned
            if raw_candidate.is_symlink():
                return None
            resolved = raw_candidate.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(repo_root):
            return None

        rel_parts = resolved.relative_to(repo_root).parts
        if not rel_parts:
            return None
        # Block dotfiles/dotdirs (.git, .env, .venv, .agents, etc.) and runtime/OKF vault directories
        if any(p.startswith(".") for p in rel_parts):
            return None
        if rel_parts[0] == "runtime":
            return None
        for vd in self._vault_dirs():
            if resolved.is_relative_to(vd):
                return None

        # Confine Stage 1 staleness hashing strictly to fixtures/ (never hash repo source/config files)
        if rel_parts[0] != "fixtures":
            return None
        if require_knowledge_root:
            if len(rel_parts) < 3 or rel_parts[1] != "knowledge_factory":
                return None

        if not resolved.is_file():
            return None

        if expected_wall is not None:
            disk_wall = _extract_frontmatter_wall_side(resolved)
            if disk_wall is not None and not wall_allows(expected_wall, disk_wall):
                return None
        return resolved

    async def run_staleness_prepass(
        self,
        *,
        principal: Principal,
        wall_side: WallSide | str | None = None,
        skills: Sequence[str] | None = None,
        target_knowledge_kinds: Sequence[str] | None = None,
    ) -> StalenessReport:
        """Stage 1: Pure deterministic zero-LLM SHA-256 staleness scan partitioned by wall_side."""
        target_ws: WallSide | None = None
        if wall_side is not None:
            target_ws = wall_side if isinstance(wall_side, WallSide) else WallSide(str(wall_side))
            if not wall_allows(principal.wall_side, target_ws):
                raise AuthorizationError("Cannot run curator scan across an unauthorized wall_side")

        skill_filter = {normalize_skill_slug(s) for s in (skills or []) if str(s).strip()}
        kind_filter = {str(k) for k in (target_knowledge_kinds or []) if str(k).strip()}

        # Pre-fetch authorized KnowledgeItems so kind/skill filters and ACL checks apply consistently
        kitems = await self._store.list_knowledge_items(principal=principal)
        filtered_kitems: list[KnowledgeItem] = []
        for ki in kitems:
            if target_ws is not None and ki.wall_side != target_ws:
                continue
            if not self._policy.can_read_record(
                principal,
                wall_side=ki.wall_side,
                read_acl_groups=ki.read_acl_groups,
            ):
                continue
            if kind_filter and ki.knowledge_kind not in kind_filter:
                continue
            if skill_filter:
                if ki.knowledge_kind != "skill_procedure":
                    continue
                if (
                    normalize_skill_slug(ki.slug) not in skill_filter
                    and normalize_skill_slug(ki.item_id) not in skill_filter
                ):
                    continue
            filtered_kitems.append(ki)
        allowed_item_ids_lower = {ki.item_id.lower() for ki in filtered_kitems}

        # Pre-fetch authorized Claims so StorePort.diff_staleness() is strictly principal-ACL scoped
        claims = [] if skill_filter else await self._store.query_claims(principal=principal)
        filtered_claims = [
            clm
            for clm in claims
            if (target_ws is None or clm.acl.wall_side == target_ws)
            and self._policy.can_read_record(
                principal,
                wall_side=clm.acl.wall_side,
                read_acl_groups=clm.acl.read_acl_groups,
            )
        ]
        allowed_claim_ids = {clm.claim_id for clm in filtered_claims if not clm.evidence_redacted}

        checked = 0
        stale_items: list[StalenessItem] = []
        seen_keys: set[tuple[str | None, str | None, str]] = set()

        # Delegate to StorePort.diff_staleness when available (e.g., OkfMarkdownVaultStore sidecars),
        # enforcing strict principal group ACLs (fail-closed on any unauthorized or unowned record).
        if isinstance(self._store, StalenessCheckable):
            store_rep = await self._store.diff_staleness(
                wall_side=target_ws.value if target_ws else None
            )
            for item in store_rep.stale_items:
                if not wall_allows(principal.wall_side, item.wall_side):
                    continue
                if target_ws is not None and item.wall_side != target_ws:
                    continue
                if not item.item_id and not item.claim_id:
                    continue
                if item.item_id and item.item_id.lower() not in allowed_item_ids_lower:
                    continue
                if item.claim_id and item.claim_id not in allowed_claim_ids:
                    continue
                key = (item.claim_id, item.item_id, item.evidence_path)
                if key not in seen_keys:
                    seen_keys.add(key)
                    stale_items.append(item)

        # Verify authorized Claims carrying local evidence_uri + expected content_sha256
        for clm in filtered_claims:
            if clm.evidence_redacted:
                continue
            ev_uri = clm.provenance.evidence_uri
            expected_sha = clm.provenance.content_sha256
            if not ev_uri or not expected_sha or "://" in ev_uri:
                continue
            path = self._resolve_safe_source_path(
                ev_uri,
                expected_wall=clm.acl.wall_side,
                require_knowledge_root=False,
            )
            checked += 1
            key = (clm.claim_id, None, ev_uri)
            if path is None or not path.is_file():
                if key not in seen_keys:
                    seen_keys.add(key)
                    stale_items.append(
                        StalenessItem(
                            claim_id=clm.claim_id,
                            evidence_path=ev_uri,
                            expected_sha256=expected_sha,
                            actual_sha256=None,
                            reason="missing_source",
                            wall_side=clm.acl.wall_side,
                        )
                    )
                continue
            actual_sha = lf_sha256_file(path)
            if actual_sha != expected_sha and key not in seen_keys:
                seen_keys.add(key)
                stale_items.append(
                    StalenessItem(
                        claim_id=clm.claim_id,
                        evidence_path=ev_uri,
                        expected_sha256=expected_sha,
                        actual_sha256=actual_sha,
                        reason="hash_mismatch",
                        wall_side=clm.acl.wall_side,
                    )
                )

        # Verify filtered KnowledgeItems with local source_path + content_sha256
        for ki in filtered_kitems:
            if not ki.source_path or not ki.content_sha256 or "://" in ki.source_path:
                continue
            path = self._resolve_safe_source_path(
                ki.source_path,
                expected_wall=ki.wall_side,
                require_knowledge_root=False,
            )
            checked += 1
            key = (None, ki.item_id, ki.source_path)
            if path is None or not path.is_file():
                if key not in seen_keys:
                    seen_keys.add(key)
                    stale_items.append(
                        StalenessItem(
                            item_id=ki.item_id,
                            evidence_path=ki.source_path,
                            expected_sha256=ki.content_sha256,
                            actual_sha256=None,
                            reason="missing_source",
                            wall_side=ki.wall_side,
                        )
                    )
                continue
            actual_sha = lf_sha256_file(path)
            if actual_sha != ki.content_sha256 and key not in seen_keys:
                seen_keys.add(key)
                stale_items.append(
                    StalenessItem(
                        item_id=ki.item_id,
                        evidence_path=ki.source_path,
                        expected_sha256=ki.content_sha256,
                        actual_sha256=actual_sha,
                        reason="hash_mismatch",
                        wall_side=ki.wall_side,
                    )
                )

        return StalenessReport(
            checked_count=max(checked, len(stale_items)),
            stale_items=stale_items,
            wall_side=target_ws,
            checked_at=utc_now(),
        )

    async def run(
        self,
        *,
        principal: Principal,
        wall_side: WallSide | str | None = None,
    ) -> tuple[StalenessReport, list[CuratorDraftPatch]]:
        """Execute Stage 1 (zero-LLM SHA pre-pass) + Stage 2A (wall-isolated draft patch synthesis)."""
        with traced("curator.run", principal=principal):
            # A run across every wall (wall_side=None) touches private-side items, so it never exports.
            mark_trace_wall_side(wall_side if wall_side is not None else "all_walls")
            return await self._run_untraced(principal=principal, wall_side=wall_side)

    async def _synthesize_draft_patches(
        self,
        *,
        principal: Principal,
        staleness: StalenessReport,
        target_ws: WallSide | None,
        skill_filter: set[str] | None = None,
        instructions: str | None = None,
    ) -> list[CuratorDraftPatch]:
        existing_patches = await self._store.list_curator_patches(principal=principal, status="all")
        existing_sigs = {
            (p.target_id, p.wall_side.value, tuple(sorted(p.source_claim_ids)), tuple(sorted(p.stale_evidence_paths)))
            for p in existing_patches
            if p.status == "pending_steward_review"
        }

        guidance_suffix = ""
        cleaned_instr = (instructions or "").strip()
        if cleaned_instr and cleaned_instr != DEFAULT_CURATOR_INSTRUCTIONS:
            guidance_suffix = f" Guidance: {cleaned_instr[:180]}"

        # Pre-index accessible KnowledgeItems and Claims so stale patches inherit source ACLs
        # (preserving exact MNPI compartments and failing closed on unauthorized records).
        stale_item_ids_lower = {s.item_id.lower() for s in staleness.stale_items if s.item_id}
        stale_claim_ids = {s.claim_id for s in staleness.stale_items if s.claim_id}
        ki_by_id: dict[str, KnowledgeItem] = {}
        if stale_item_ids_lower:
            for ki in await self._store.list_knowledge_items(principal=principal):
                if ki.item_id.lower() in stale_item_ids_lower:
                    ki_by_id[ki.item_id.lower()] = ki
        claim_by_id: dict[str, Any] = {}
        if stale_claim_ids:
            for clm in await self._store.query_claims(principal=principal):
                if clm.claim_id in stale_claim_ids and not clm.evidence_redacted:
                    claim_by_id[clm.claim_id] = clm

        created: list[CuratorDraftPatch] = []

        # 1. Draft patches from SHA-256 staleness findings (strictly partitioned per wall_side)
        for stale in staleness.stale_items:
            if target_ws is not None and stale.wall_side != target_ws:
                continue
            if not stale.item_id and not stale.claim_id:
                continue
            if stale.item_id and stale.item_id.lower() not in ki_by_id:
                continue
            if stale.claim_id and stale.claim_id not in claim_by_id:
                continue
            if stale.item_id:
                base_read_groups: Sequence[str] = ki_by_id[stale.item_id.lower()].read_acl_groups
            else:
                assert stale.claim_id is not None
                clm_obj = claim_by_id[stale.claim_id]
                if clm_obj.acl.evidence_acl_groups:
                    ev_groups = [g for g in clm_obj.acl.evidence_acl_groups if g and g.strip()]
                    ev_group_set = set(ev_groups)
                    intersection = [g for g in clm_obj.acl.read_acl_groups if g in ev_group_set]
                    if intersection:
                        base_read_groups = intersection
                    else:
                        # Disjoint read_acl_groups and evidence_acl_groups cannot be represented
                        # as a single OR-group list without widening past either can_read_claim
                        # or can_read_evidence — fail closed and skip patch creation.
                        continue
                else:
                    base_read_groups = clm_obj.acl.read_acl_groups

            tid = stale.claim_id or stale.item_id or stale.evidence_path
            src_claim_ids = (stale.claim_id,) if stale.claim_id else ()
            sig = (tid, stale.wall_side.value, src_claim_ids, (stale.evidence_path,))
            if sig in existing_sigs:
                continue
            patch_read_groups = _normalize_patch_read_acl(base_read_groups, wall_side=stale.wall_side)
            before = [
                f"target: {tid}",
                f"evidence_path: {stale.evidence_path}",
                f"content_sha256: {stale.expected_sha256}",
                "status: verified",
            ]
            after = [
                f"target: {tid}",
                f"evidence_path: {stale.evidence_path}",
                f"content_sha256: {stale.actual_sha256 or 'MISSING'}",
                f"status: needs_reverification ({stale.reason})",
            ]
            patch = CuratorDraftPatch(
                patch_id=f"patch-{uuid.uuid4().hex[:12]}",
                wall_side=stale.wall_side,
                read_acl_groups=patch_read_groups,
                target_type="claim" if stale.claim_id else "knowledge_item",
                target_id=tid,
                title=f"Re-verify stale evidence ({stale.reason}): {stale.evidence_path}",
                rationale=(
                    f"Zero-LLM SHA-256 pre-pass detected {stale.reason} on {stale.evidence_path} "
                    f"(expected {stale.expected_sha256[:12]}, actual {(stale.actual_sha256 or 'none')[:12]})."
                    f"{guidance_suffix}"
                ),
                unified_diff=_build_unified_diff(stale.evidence_path, before, after),
                proposed_changes={
                    "reason": stale.reason,
                    "expected_sha256": stale.expected_sha256,
                    "actual_sha256": stale.actual_sha256,
                },
                source_claim_ids=list(src_claim_ids),
                stale_evidence_paths=[stale.evidence_path],
                status="pending_steward_review",
                created_by=principal.user_id if _is_curator_service_principal(principal) else "agent:curator",
            )
            await self._store.save_curator_patch(patch)
            existing_sigs.add(sig)
            created.append(patch)

        # 2. Draft patches from quarantined unverified_observation / flag_knowledge_gap items
        # Strictly partition by (wall_side, subject_id, sorted_read_acl_groups) so private_side
        # NEVER mixes with public_side and distinct MNPI compartments are NEVER merged!
        if not skill_filter:
            observations = await self._store.query_claims(
                principal=principal,
                epistemic_statuses=["unverified_observation", "candidate_sop"],
            )
            grouped: dict[tuple[WallSide, str, tuple[str, ...]], list[Any]] = {}
            for obs in observations:
                if target_ws is not None and obs.acl.wall_side != target_ws:
                    continue
                compartment = tuple(sorted(set(obs.acl.read_acl_groups)))
                grouped.setdefault((obs.acl.wall_side, obs.subject_id, compartment), []).append(obs)

            for (ws, subject_id, _compartment), obs_list in sorted(
                grouped.items(),
                key=lambda kv: (kv[0][0].value, kv[0][1], kv[0][2]),
            ):
                claim_ids = sorted(o.claim_id for o in obs_list)
                sig = (subject_id, ws.value, tuple(claim_ids), ())
                if sig in existing_sigs:
                    continue

                # Always derive read ACL strictly from the observations' own compartment
                # (NEVER widen to entity.read_acl_groups, which may belong to a public entity).
                base_obs_groups: Sequence[str] = list(obs_list[0].acl.read_acl_groups)
                if ws != WallSide.public_side:
                    base_obs_groups = [g for g in base_obs_groups if g != "firm-all"] or [
                        "compliance-oversight"
                    ]
                read_groups = _normalize_patch_read_acl(base_obs_groups, wall_side=ws)
                patch_reader_groups = {g for g in read_groups if g != CURATOR_SERVICE_GROUP}

                entity = await self._store.get_entity(subject_id, principal=principal)
                label = entity.canonical_key if entity else subject_id
                active_facts = [
                    f
                    for f in await self._store.query_claims(
                        principal=principal,
                        subject_ids=[subject_id],
                        epistemic_statuses=["approved_fact"],
                    )
                    if (
                        (f.acl.wall_side == WallSide.public_side and "firm-all" in f.acl.read_acl_groups)
                        or (
                            wall_allows(ws, f.acl.wall_side)
                            and patch_reader_groups
                            and patch_reader_groups.issubset(set(f.acl.read_acl_groups))
                        )
                    )
                ]
                before_lines = [f"{f.predicate}: {f.object_value} [{f.claim_id}]" for f in active_facts[:10]] or [
                    "# No active approved_fact for proposed predicate"
                ]
                after_lines = list(before_lines)
                for o in obs_list:
                    after_lines.append(
                        f"+ proposed ({o.kind or 'observation'}): {o.predicate} = {o.object_value} [{o.claim_id}]"
                    )

                patch = CuratorDraftPatch(
                    patch_id=f"patch-{uuid.uuid4().hex[:12]}",
                    wall_side=ws,
                    read_acl_groups=read_groups,
                    target_type="entity",
                    target_id=subject_id,
                    title=f"Review {len(obs_list)} quarantined observation(s) for {label}",
                    rationale=(
                        f"Synthesized from {len(obs_list)} quarantined observation/gap report(s) on "
                        f"wall `{ws.value}` without modifying any live approved_fact."
                        f"{guidance_suffix}"
                    ),
                    unified_diff=_build_unified_diff(f"{label}.okf.md", before_lines, after_lines),
                    proposed_changes={
                        "subject_id": subject_id,
                        "subject_canonical_key": label,
                        "observations": [
                            {
                                "claim_id": o.claim_id,
                                "kind": o.kind or "observation",
                                "predicate": o.predicate,
                                "object_value": o.object_value,
                                "source_system": o.provenance.source_system,
                            }
                            for o in obs_list
                        ],
                    },
                    source_claim_ids=claim_ids,
                    stale_evidence_paths=[],
                    status="pending_steward_review",
                    created_by=principal.user_id if _is_curator_service_principal(principal) else "agent:curator",
                )
                await self._store.save_curator_patch(patch)
                existing_sigs.add(sig)
                created.append(patch)

        return created

    async def _run_untraced(
        self,
        *,
        principal: Principal,
        wall_side: WallSide | str | None = None,
    ) -> tuple[StalenessReport, list[CuratorDraftPatch]]:
        if not (_is_steward(principal) or _is_curator_service_principal(principal)):
            raise AuthorizationError("Steward authorization required to run background curator")

        target_ws: WallSide | None = None
        if wall_side is not None:
            target_ws = wall_side if isinstance(wall_side, WallSide) else WallSide(str(wall_side))

        staleness = await self.run_staleness_prepass(principal=principal, wall_side=target_ws)
        created = await self._synthesize_draft_patches(
            principal=principal,
            staleness=staleness,
            target_ws=target_ws,
        )
        return staleness, created

    async def run_wall_pass(
        self,
        *,
        wall_side: WallSide | str,
        principal: Principal | None = None,
        config: CuratorConfig | None = None,
        skills: Sequence[str] | None = None,
        instructions: str | None = None,
        create_change_sets: bool | None = None,
        caller_principal: Principal | None = None,
    ) -> CuratorPassResult:
        """Execute a strictly single-wall curation pass producing legacy patches + real ADR-007 ChangeSets."""
        ws = wall_side if isinstance(wall_side, WallSide) else WallSide(str(wall_side))
        started_at = format_utc(utc_now()) or ""

        if caller_principal is not None:
            if not _is_steward(caller_principal):
                raise AuthorizationError("Steward authorization required to run background curator")
            if not wall_allows(caller_principal.wall_side, ws):
                raise AuthorizationError(f"Caller lacks clearance to run curator on wall_side '{ws.value}'")

        if principal is not None:
            if principal.revoked or not (_is_curator_service_principal(principal) or _is_steward(principal)):
                raise AuthorizationError("Authorized curator or steward principal required")
            if not wall_allows(principal.wall_side, ws):
                raise AuthorizationError(f"Principal lacks clearance for wall_side '{ws.value}'")
            pass_principal = (
                principal
                if (_is_curator_service_principal(principal) and principal.wall_side == ws)
                else make_curator_service_principal(ws)
            )
        else:
            pass_principal = make_curator_service_principal(ws)

        actor_token = _current_actor_var.set(pass_principal) if _current_actor_var is not None else None
        try:
            eff_cfg = config or self._config or await self._store.get_curator_config()
            eff_skills = list(skills) if skills is not None else list(eff_cfg.skills)
            eff_instructions = (instructions if instructions is not None else eff_cfg.instructions).strip()
            eff_create_cs = create_change_sets if create_change_sets is not None else eff_cfg.create_change_sets
            eff_kinds = list(eff_cfg.target_knowledge_kinds) or [
                "skill_procedure",
                "data_access_guidance",
                "domain_knowledge",
            ]
            skill_filter = {normalize_skill_slug(s) for s in eff_skills if str(s).strip()}
            kind_filter = {str(k) for k in eff_kinds if str(k).strip()}

            # Fail-closed ADR-009 model boundary check (never calls external LLM for non-public walls or deterministic mode)
            _allow_external = (
                self._llm_mode != "deterministic"
                and eff_cfg.model != "deterministic"
                and eff_cfg.model_boundary == "external"
                and external_model_allowed([ws])
            )
            _ = _allow_external  # Deterministic curation path never makes external network calls

            # Stage 1: Zero-LLM SHA-256 staleness scan strictly on ws
            staleness = await self.run_staleness_prepass(
                principal=pass_principal,
                wall_side=ws,
                skills=eff_skills or None,
                target_knowledge_kinds=eff_kinds,
            )
            staleness.stale_items = [s for s in staleness.stale_items if s.wall_side == ws]

            # Stage 2A: Preserve legacy CuratorDraftPatch synthesis strictly on ws
            all_created_patches = await self._synthesize_draft_patches(
                principal=pass_principal,
                staleness=staleness,
                target_ws=ws,
                skill_filter=skill_filter or None,
                instructions=eff_instructions,
            )

            # Stage 2B: Real idempotent ADR-007 ChangeSet proposals strictly on ws
            created_change_sets_raw: list[ChangeSet] = []
            processed_nuggets: list[KnowledgeNugget] = []

            if eff_create_cs and self._versions is not None:
                created_change_sets_raw, processed_nuggets = await self._emit_change_sets_for_wall(
                    ws=ws,
                    pass_principal=pass_principal,
                    staleness=staleness,
                    skill_filter=skill_filter,
                    kind_filter=kind_filter,
                    instructions=eff_instructions,
                )

            # Filter outputs through caller_principal visibility (ADR-003 zero existence leakage)
            if caller_principal is not None:
                # Unconditionally recompute caller-visible staleness items AND checked_count
                # so unauthorized MNPI compartments never leak via existence-count oracle (DEFECT-9B).
                caller_kitems: list[KnowledgeItem] = []
                for ki in await self._store.list_knowledge_items(principal=caller_principal):
                    if ki.wall_side != ws:
                        continue
                    if not self._policy.can_read_record(
                        caller_principal,
                        wall_side=ki.wall_side,
                        read_acl_groups=ki.read_acl_groups,
                    ):
                        continue
                    if not self._policy.can_read_record(
                        pass_principal,
                        wall_side=ki.wall_side,
                        read_acl_groups=ki.read_acl_groups,
                    ):
                        continue
                    if kind_filter and ki.knowledge_kind not in kind_filter:
                        continue
                    if skill_filter:
                        if ki.knowledge_kind != "skill_procedure":
                            continue
                        if (
                            normalize_skill_slug(ki.slug) not in skill_filter
                            and normalize_skill_slug(ki.item_id) not in skill_filter
                        ):
                            continue
                    caller_kitems.append(ki)

                raw_caller_claims = (
                    [] if skill_filter else await self._store.query_claims(principal=caller_principal)
                )
                caller_claims = [
                    clm
                    for clm in raw_caller_claims
                    if clm.acl.wall_side == ws
                    and not clm.evidence_redacted
                    and self._policy.can_read_record(
                        caller_principal,
                        wall_side=clm.acl.wall_side,
                        read_acl_groups=clm.acl.read_acl_groups,
                    )
                    and self._policy.can_read_evidence(pass_principal, clm)
                ]

                caller_ki_ids_lower = {ki.item_id.lower() for ki in caller_kitems}
                caller_claim_ids = {clm.claim_id for clm in caller_claims}
                visible_stale_items = [
                    s
                    for s in staleness.stale_items
                    if (s.item_id or s.claim_id)
                    and (not s.item_id or s.item_id.lower() in caller_ki_ids_lower)
                    and (not s.claim_id or s.claim_id in caller_claim_ids)
                ]

                caller_checked = 0
                for clm in caller_claims:
                    ev_uri = clm.provenance.evidence_uri
                    expected_sha = clm.provenance.content_sha256
                    if not ev_uri or not expected_sha or "://" in ev_uri:
                        continue
                    caller_checked += 1
                for ki in caller_kitems:
                    if not ki.source_path or not ki.content_sha256 or "://" in ki.source_path:
                        continue
                    caller_checked += 1

                visible_staleness = staleness.model_copy(
                    update={
                        "stale_items": visible_stale_items,
                        "checked_count": max(caller_checked, len(visible_stale_items)),
                    }
                )
                visible_patches = [
                    p
                    for p in all_created_patches
                    if self._policy.can_read_record(
                        caller_principal,
                        wall_side=p.wall_side,
                        read_acl_groups=p.read_acl_groups,
                    )
                ]
                visible_cs_views = [
                    self._versions.view(cs, caller_principal)
                    for cs in created_change_sets_raw
                    if self._versions is not None and self._versions.can_view_change_set(caller_principal, cs)
                ]
                visible_nugget_ids = [
                    n.nugget_id
                    for n in processed_nuggets
                    if self._policy.can_read_record(
                        caller_principal,
                        wall_side=n.wall_side,
                        read_acl_groups=n.read_acl_groups,
                    )
                ]
            else:
                visible_staleness = staleness
                visible_patches = all_created_patches
                visible_cs_views = [
                    self._versions.view(cs, pass_principal)
                    for cs in created_change_sets_raw
                    if self._versions is not None
                ]
                visible_nugget_ids = [n.nugget_id for n in processed_nuggets]

            finished_at = format_utc(utc_now()) or ""
            return CuratorPassResult(
                wall_side=ws,
                started_at=started_at,
                finished_at=finished_at,
                staleness_report=visible_staleness,
                created_patches=visible_patches,
                created_change_sets=visible_cs_views,
                processed_nugget_ids=visible_nugget_ids,
                status="completed",
            )
        finally:
            if _current_actor_var is not None and actor_token is not None:
                _current_actor_var.reset(actor_token)

    async def _emit_change_sets_for_wall(
        self,
        *,
        ws: WallSide,
        pass_principal: Principal,
        staleness: StalenessReport,
        skill_filter: set[str],
        kind_filter: set[str],
        instructions: str,
    ) -> tuple[list[ChangeSet], list[KnowledgeNugget]]:
        vc = self._versions
        assert vc is not None

        # Step 1: Open ChangeSet deduplication index on this wall
        open_cs = vc.list_visible(
            pass_principal,
            statuses=["proposed"],
            include_implicit=False,
            limit=500,
        )
        open_targets: dict[tuple[str, str], ChangeSet] = {}
        open_cs_ids: set[str] = set()
        for cs in open_cs:
            open_cs_ids.add(cs.change_id)
            for it in cs.items:
                if it.record_id:
                    open_targets[(it.record_type, it.record_id)] = cs

        # Step 2: Load authorized KnowledgeItems strictly matching ws
        kitems = [
            ki
            for ki in await self._store.list_knowledge_items(principal=pass_principal)
            if ki.wall_side == ws
        ]
        ki_by_id: dict[str, KnowledgeItem] = {ki.item_id.lower(): ki for ki in kitems}
        ki_by_skill_slug: dict[str, KnowledgeItem] = {}
        for ki in kitems:
            if ki.knowledge_kind == "skill_procedure":
                ki_by_skill_slug[normalize_skill_slug(ki.slug)] = ki
                ki_by_skill_slug[normalize_skill_slug(ki.item_id)] = ki

        created_change_sets: list[ChangeSet] = []
        processed_nuggets: list[KnowledgeNugget] = []

        # Step 3: Consume ingested KnowledgeNuggets strictly matching ws + filters
        ingested = await self._store.list_knowledge_nuggets(
            principal=pass_principal,
            status="ingested",
            wall_side=ws,
            limit=500,
        )
        eligible_nuggets = [
            n
            for n in ingested
            if n.wall_side == ws and not (n.change_set_id and n.change_set_id in open_cs_ids)
        ]
        eligible_nuggets.sort(key=lambda n: (n.created_at, n.nugget_id))

        ki_batches: dict[str, tuple[KnowledgeItem, list[KnowledgeNugget]]] = {}
        entity_nuggets: list[KnowledgeNugget] = []
        untargeted_nuggets: list[KnowledgeNugget] = []

        for nug in eligible_nuggets:
            if skill_filter:
                matched_skill = bool(nug.skill_id and normalize_skill_slug(nug.skill_id) in skill_filter)
                matched_ki = bool(
                    nug.knowledge_item_id and normalize_skill_slug(nug.knowledge_item_id) in skill_filter
                )
                if not (matched_skill or matched_ki):
                    continue

            # Resolve target KnowledgeItem (if any)
            target_ki: KnowledgeItem | None = None
            if nug.knowledge_item_id:
                target_ki = ki_by_id.get(nug.knowledge_item_id.lower())
            if target_ki is None and nug.skill_id:
                norm_slug = normalize_skill_slug(nug.skill_id)
                target_ki = ki_by_skill_slug.get(norm_slug)
                if target_ki is None and self._skills is not None:
                    try:
                        resolved = await self._skills.resolve_skill(nug.skill_id, pass_principal)
                        if isinstance(resolved, KnowledgeItem) and resolved.wall_side == ws:
                            target_ki = resolved
                            ki_by_id[resolved.item_id.lower()] = resolved
                            ki_by_skill_slug[norm_slug] = resolved
                    except Exception:
                        target_ki = None

            if target_ki is not None:
                if target_ki.wall_side != ws:
                    continue
                if kind_filter and target_ki.knowledge_kind not in kind_filter:
                    continue
                # Fail-closed compartment non-widening (DEFECT-9A): never batch a narrower-compartment
                # nugget into a broader same-wall KnowledgeItem whose readers include groups outside nug.
                target_readers = {g.strip() for g in target_ki.read_acl_groups if g and g.strip()}
                nug_readers = {g.strip() for g in nug.read_acl_groups if g and g.strip()}
                nugget_compatible = bool(target_readers) and (
                    target_readers.issubset(nug_readers)
                    or (ws == WallSide.public_side and "firm-all" in nug_readers)
                )
                if not nugget_compatible:
                    continue
                if target_ki.item_id not in ki_batches:
                    ki_batches[target_ki.item_id] = (target_ki, [])
                ki_batches[target_ki.item_id][1].append(nug)
            elif nug.knowledge_item_id or nug.skill_id:
                # Explicit target was specified but not on this wall or unauthorized: fail closed
                continue
            elif nug.entity_key:
                entity_nuggets.append(nug)
            else:
                if (not kind_filter or "domain_knowledge" in kind_filter) and not skill_filter:
                    untargeted_nuggets.append(nug)

        # 3A. Batched KnowledgeItem proposals (SKILL.md, data_access_guidance, domain_knowledge)
        for ki_id, (ki, group) in ki_batches.items():
            if ("knowledge_item", ki_id) in open_targets:
                continue
            body = ki.body_markdown
            for nug in group:
                body, _ = patch_markdown_section(body, section_id=nug.section_id, nugget=nug)
            eff_wall = strictest_wall(ki.wall_side, *(n.wall_side for n in group))
            if eff_wall != ws:
                continue
            updated_ki = ki.model_copy(
                update={
                    "body_markdown": body,
                    "content_sha256": lf_sha256_text(body),
                    "wall_side": ws,
                }
            )
            item = ChangeItemInput(
                record_type="knowledge_item",
                op="upsert",
                record_id=updated_ki.item_id,
                payload=updated_ki.model_dump(mode="json"),
            )
            title = (
                f"Curator ({group[0].kind}): {group[0].title or group[0].nugget_id}"
                if len(group) == 1
                else f"Curator: {len(group)} updates for {ki.display_name}"
            )
            reason = (
                f"Curator wall pass ({ws.value}) from {len(group)} nugget(s) "
                f"[{', '.join(n.nugget_id for n in group)}]."
                + (f" Guidance: {instructions[:240]}" if instructions else "")
            )
            cs = await vc.propose(
                title=title,
                reason=reason,
                items=[item],
                principal=pass_principal,
                source="nugget",
                agent_id=pass_principal.user_id,
                run_id=group[0].run_id or group[0].trace_id,
            )
            open_targets[("knowledge_item", ki_id)] = cs
            open_cs_ids.add(cs.change_id)
            created_change_sets.append(cs)

            new_status = "ratified" if cs.status == "merged" else "proposed"
            for nug in group:
                saved_nug = await self._store.upsert_knowledge_nugget(
                    nug.model_copy(
                        update={
                            "status": new_status,
                            "change_set_id": cs.change_id,
                            "updated_at": utc_now(),
                        }
                    )
                )
                processed_nuggets.append(saved_nug)

            if cs.status == "proposed" and self._skills is not None:
                skill_slug = (
                    normalize_skill_slug(ki.slug)
                    if ki.knowledge_kind == "skill_procedure"
                    else group[0].skill_id
                )
                await self._skills.emit_proposal_created(
                    cs,
                    skill_id=skill_slug,
                    scope_summary={
                        "skill_id": skill_slug,
                        "target_type": "knowledge_item",
                        "target_id": ki.item_id,
                        "wall_side": ws.value,
                        "item_count": len(cs.items),
                    },
                    wall_side=ws,
                    read_acl_groups=list(updated_ki.read_acl_groups),
                )

        # 3B. Entity-targeted nuggets -> Claim proposals
        for nug in entity_nuggets:
            assert nug.entity_key is not None
            ent = await self._store.get_entity(nug.entity_key, principal=pass_principal)
            if ent is None or ent.wall_side != ws:
                continue
            obj_val = normalize_lf_text(nug.suggested_fix).strip()
            if nug.clarifications:
                qa_parts = [
                    f"Q: {normalize_lf_text(c.question).strip()} -> A: {normalize_lf_text(c.answer).strip()}"
                    for c in nug.clarifications
                ]
                obj_val = f"{obj_val} | {' ; '.join(qa_parts)}"
            claim_read_acl = [g.strip() for g in nug.read_acl_groups if g and g.strip()]
            if ws != WallSide.public_side:
                claim_read_acl = [g for g in claim_read_acl if g != "firm-all"] or ["compliance-oversight"]
            elif not claim_read_acl:
                claim_read_acl = ["firm-all"]
            claim_inp = ClaimCreateInput(
                subject_id=ent.entity_id,
                subject_canonical_key=ent.canonical_key,
                predicate=f"nugget_{nug.kind}",
                object_value=obj_val,
                context_purpose="general",
                scope_type="firm",
                scope_id="firm",
                channel="directive" if nug.kind == "workflow_pattern" else "fact",
                epistemic_status="approved_fact",
                kind=nug.kind,
                is_mandatory=False,
                source_system=f"nugget:{nug.source_platform}",
                evidence_uri=scrub_trace_url(nug.trace_url),
                learned_from_run_id=nug.trace_id or nug.run_id,
                excerpt=normalize_lf_text(nug.snippet_excerpt).strip()[:400] or None,
                wall_side=ws,
                read_acl_groups=claim_read_acl,
                write_acl_groups=list(nug.write_acl_groups),
                force_supersede=False,
            )
            payload = claim_inp.model_dump(mode="json", exclude={"expected_data_epoch"})
            slot = claim_slot_id(payload)
            if ("claim", slot) in open_targets:
                continue
            item = ChangeItemInput(
                record_type="claim",
                op="claim_create",
                payload=payload,
            )
            reason = (
                f"Curator wall pass ({ws.value}) from nugget [{nug.nugget_id}]."
                + (f" Guidance: {instructions[:240]}" if instructions else "")
            )
            cs = await vc.propose(
                title=f"Curator ({nug.kind}): {nug.title or nug.nugget_id}",
                reason=reason,
                items=[item],
                principal=pass_principal,
                source="nugget",
                agent_id=pass_principal.user_id,
                run_id=nug.run_id or nug.trace_id,
            )
            open_targets[("claim", slot)] = cs
            open_cs_ids.add(cs.change_id)
            created_change_sets.append(cs)

            new_status = "ratified" if cs.status == "merged" else "proposed"
            saved_nug = await self._store.upsert_knowledge_nugget(
                nug.model_copy(
                    update={
                        "status": new_status,
                        "change_set_id": cs.change_id,
                        "updated_at": utc_now(),
                    }
                )
            )
            processed_nuggets.append(saved_nug)

            if cs.status == "proposed" and self._skills is not None:
                await self._skills.emit_proposal_created(
                    cs,
                    skill_id=None,
                    scope_summary={
                        "skill_id": None,
                        "target_type": "entity",
                        "target_id": ent.canonical_key,
                        "wall_side": ws.value,
                        "item_count": len(cs.items),
                    },
                    wall_side=ws,
                    read_acl_groups=claim_read_acl,
                )

        # 3C. Untargeted nuggets -> new domain_knowledge KnowledgeItem
        for nug in untargeted_nuggets:
            slug = f"nugget-{nug.nugget_id.removeprefix('nug-')}"
            item_id = f"kf:{slug}"
            if ("knowledge_item", item_id) in open_targets:
                continue
            excerpt_part = (
                f"## Excerpt\n\n{normalize_lf_text(nug.snippet_excerpt).strip()}\n\n"
                if nug.snippet_excerpt.strip()
                else ""
            )
            body_markdown = normalize_lf_text(
                f"# {nug.title or nug.nugget_id}\n\n"
                f"{excerpt_part}"
                f"## Proposed Guidance\n\n{render_nugget_markdown_block(nug)}\n"
            )
            ki_read_acl = [g.strip() for g in nug.read_acl_groups if g and g.strip()]
            if ws != WallSide.public_side:
                ki_read_acl = [g for g in ki_read_acl if g != "firm-all"] or ["compliance-oversight"]
            elif not ki_read_acl:
                ki_read_acl = ["firm-all"]
            new_ki = KnowledgeItem(
                item_id=item_id,
                knowledge_kind="domain_knowledge",
                display_name=nug.title or nug.nugget_id,
                slug=slug,
                source_path=f"knowledge/domain_knowledge/{slug}.md",
                body_markdown=body_markdown,
                wall_side=ws,
                read_acl_groups=ki_read_acl,
                write_acl_groups=list(nug.write_acl_groups),
                metadata={
                    "nugget_id": nug.nugget_id,
                    "source_platform": nug.source_platform,
                },
                content_sha256=lf_sha256_text(body_markdown),
            )
            item = ChangeItemInput(
                record_type="knowledge_item",
                op="upsert",
                record_id=new_ki.item_id,
                payload=new_ki.model_dump(mode="json"),
            )
            reason = (
                f"Curator wall pass ({ws.value}) from untargeted nugget [{nug.nugget_id}]."
                + (f" Guidance: {instructions[:240]}" if instructions else "")
            )
            cs = await vc.propose(
                title=f"Curator ({nug.kind}): {nug.title or nug.nugget_id}",
                reason=reason,
                items=[item],
                principal=pass_principal,
                source="nugget",
                agent_id=pass_principal.user_id,
                run_id=nug.run_id or nug.trace_id,
            )
            open_targets[("knowledge_item", item_id)] = cs
            open_cs_ids.add(cs.change_id)
            created_change_sets.append(cs)

            new_status = "ratified" if cs.status == "merged" else "proposed"
            saved_nug = await self._store.upsert_knowledge_nugget(
                nug.model_copy(
                    update={
                        "status": new_status,
                        "change_set_id": cs.change_id,
                        "updated_at": utc_now(),
                    }
                )
            )
            processed_nuggets.append(saved_nug)

            if cs.status == "proposed" and self._skills is not None:
                await self._skills.emit_proposal_created(
                    cs,
                    skill_id=None,
                    scope_summary={
                        "skill_id": None,
                        "target_type": "knowledge_item",
                        "target_id": item_id,
                        "wall_side": ws.value,
                        "item_count": len(cs.items),
                    },
                    wall_side=ws,
                    read_acl_groups=ki_read_acl,
                )

        # Step 4: Stage 1 stale KnowledgeItems -> real ADR-007 ChangeSet proposals
        for stale in staleness.stale_items:
            if not stale.item_id or stale.wall_side != ws:
                continue
            ki = ki_by_id.get(stale.item_id.lower())
            if ki is None:
                continue
            if kind_filter and ki.knowledge_kind not in kind_filter:
                continue
            if ("knowledge_item", ki.item_id) in open_targets:
                continue

            new_body = ki.body_markdown
            new_sha = stale.actual_sha256 or ki.content_sha256
            if stale.reason == "hash_mismatch" and stale.evidence_path:
                src_path = self._resolve_safe_source_path(
                    stale.evidence_path,
                    expected_wall=ws,
                    require_knowledge_root=True,
                )
                if src_path is not None and src_path.is_file():
                    raw_disk = src_path.read_text(encoding="utf-8", errors="replace")
                    candidate_body = _strip_yaml_frontmatter(raw_disk)
                    if candidate_body.strip():
                        new_body = candidate_body.rstrip("\n") + "\n"
                        new_sha = stale.actual_sha256 or lf_sha256_text(new_body)

            if normalize_lf_text(new_body).strip() == normalize_lf_text(ki.body_markdown).strip():
                new_body = _append_stale_reverification_notice(
                    ki.body_markdown,
                    item_id=ki.item_id,
                    reason=stale.reason,
                    evidence_path=stale.evidence_path,
                    expected_sha256=stale.expected_sha256,
                    actual_sha256=stale.actual_sha256,
                )
                new_sha = stale.actual_sha256 or lf_sha256_text(new_body)

            updated_ki = ki.model_copy(
                update={
                    "body_markdown": new_body,
                    "content_sha256": new_sha,
                    "wall_side": ws,
                }
            )
            item = ChangeItemInput(
                record_type="knowledge_item",
                op="upsert",
                record_id=updated_ki.item_id,
                payload=updated_ki.model_dump(mode="json"),
            )
            reason = (
                f"Curator staleness scan ({ws.value}): {stale.reason} on {stale.evidence_path}."
                + (f" Guidance: {instructions[:240]}" if instructions else "")
            )
            cs = await vc.propose(
                title=f"Curator stale refresh ({stale.reason}): {ki.display_name}",
                reason=reason,
                items=[item],
                principal=pass_principal,
                source="agent",
                agent_id=pass_principal.user_id,
            )
            open_targets[("knowledge_item", ki.item_id)] = cs
            open_cs_ids.add(cs.change_id)
            created_change_sets.append(cs)

            if cs.status == "proposed" and self._skills is not None:
                skill_slug = normalize_skill_slug(ki.slug) if ki.knowledge_kind == "skill_procedure" else None
                await self._skills.emit_proposal_created(
                    cs,
                    skill_id=skill_slug,
                    scope_summary={
                        "skill_id": skill_slug,
                        "target_type": "knowledge_item",
                        "target_id": ki.item_id,
                        "wall_side": ws.value,
                        "item_count": len(cs.items),
                    },
                    wall_side=ws,
                    read_acl_groups=list(updated_ki.read_acl_groups),
                )

        return created_change_sets, processed_nuggets
