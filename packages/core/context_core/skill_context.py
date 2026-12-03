"""Skill Context Subscriptions, Pinning, Governed Push, and Pub/Sub Change Tracking (ADR-010).

Single domain service backing:
- REST endpoints (`/api/v1/skills/*`)
- FastMCP 4.2.6 tools (`pull_skill_context`, `skill_push`, `subscribe_skill_context`,
  `unsubscribe_skill_context`, `list_skill_subscriptions`)
- FastMCP 4.2.6 native Skills over MCP (`LakeSkillProvider` / SEP-2640)
- FastMCP 4.2.5+ `subscriptions/listen` resource invalidation notifications
- Server-Side Code Mode (`lake.pullSkillContext`, `lake.skillPush`, etc.)
"""

from __future__ import annotations

import asyncio
import inspect
import re
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from context_core.builtin_skills import (
    coerce_include_tools,
    collect_store_skill_identities,
    load_builtin_skill_items,
)
from context_core.compression import (
    ensure_utc,
    format_utc,
    lf_sha256_text,
    normalize_lf_text,
    utc_now,
)
from context_core.events import (
    EVENT_CONFLICT_OPENED,
    EVENT_PROPOSAL_CREATED,
    EVENT_SKILL_CONTEXT_CHANGED,
    ConflictOpenedPayload,
    EventPollResult,
    InMemoryEventLog,
    LakeEventEnvelope,
    ProposalCreatedPayload,
    SkillContextChangedPayload,
    format_cursor,
    make_event_id,
    matches_subscription_args,
    parse_cursor,
    validate_subscription_args,
)
from context_core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
)
from context_core.models import (
    Claim,
    ClaimCreateInput,
    ClaimFacets,
    Entity,
    KnowledgeItem,
    Principal,
    SkillBinding,
    SkillSubscription,
    SkillSubscriptionInput,
    WallSide,
)
from context_core.policy import PolicyEngine, sanitize_uri_secrets, wall_allows
from context_core.ports import EventLogPort
from context_core.receipts import build_receipt
from context_core.versioning import ChangeItemInput, ChangeSet

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify_heading(text: str) -> str:
    """Normalize a Markdown heading title to a stable kebab-case anchor slug."""
    return _SLUG_RE.sub("-", (text or "").strip().lower()).strip("-")


def normalize_skill_slug(skill_id: str) -> str:
    s = (skill_id or "").strip().lower()
    if s.startswith("kf:skill-"):
        return s.removeprefix("kf:skill-")
    if s.startswith("skill:"):
        return s.removeprefix("skill:")
    if s.startswith("ent:skill-"):
        return s.removeprefix("ent:skill-")
    return s


_SAFE_CONTEXT_FILE_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _safe_context_filename(raw: str) -> str:
    clean = _SAFE_CONTEXT_FILE_RE.sub("-", (raw or "item").strip()).strip("-")
    return clean or "item"


def render_skill_context_files(
    slug: str,
    principal: Principal,
    pack: dict[str, Any],
) -> dict[str, str]:
    """Deterministically materialize ``context/index.md`` and ``context/<sub_id>.md`` (LF-only, no timestamps).

    Shared across FastMCP ``LakeSkillProvider`` and REST ``GET /api/v1/skills/{id}/bundle`` so
    per-file SHA-256 digests stay byte-for-byte identical across MCP and downloadable bundles.
    """
    items = list(pack.get("items") or [])
    files: dict[str, str] = {}
    index_lines = [
        f"# Subscribed Context Index: `{slug}`",
        "",
        f"- **Wall Side:** `{principal.wall_side.value}`",
        f"- **Active Subscribed Items:** {len(items)}",
        "",
    ]
    if items:
        index_lines.append("| File | Type | Target | Mode | Label |")
        index_lines.append("|---|---|---|---|---|")
        for entry in items:
            fname = f"context/{_safe_context_filename(str(entry['subscription_id']))}.md"
            md = normalize_lf_text(str(entry.get("markdown") or ""))
            if md and not md.endswith("\n"):
                md = md + "\n"
            files[fname] = md
            pin_mode = (entry.get("pin") or {}).get("pin_mode", "live")
            label = str(entry.get("label") or entry["target_id"]).replace("|", "/")
            index_lines.append(
                f"| `{fname}` | `{entry['target_type']}` | `{entry['target_id']}` | `{pin_mode}` | {label} |"
            )
    else:
        index_lines.append("_No active authorized context subscriptions for this caller._")
    files["context/index.md"] = normalize_lf_text("\n".join(index_lines).strip() + "\n")
    return dict(sorted(files.items()))


def extract_markdown_sections(
    markdown: str, section_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    """Split Markdown by headings and return matching sections (or all sections when empty).

    Matches requested ``section_ids`` against both heading slugs (e.g. ``live-query-contract``)
    and case-insensitive heading titles.
    """
    lines = (markdown or "").replace("\r\n", "\n").splitlines()
    raw_sections: list[dict[str, Any]] = []
    cur_title: str | None = None
    cur_slug: str = "preamble"
    cur_level: int = 0
    cur_start: int = 1
    cur_lines: list[str] = []

    def _flush(end_line: int) -> None:
        text = "\n".join(cur_lines).strip()
        if not text and cur_title is None:
            return
        raw_sections.append(
            {
                "section_id": cur_slug,
                "title": cur_title or "Preamble",
                "level": cur_level,
                "start_line": cur_start,
                "end_line": end_line,
                "markdown": text,
                "content_sha256": lf_sha256_text(text),
            }
        )

    fence_char: str | None = None
    fence_len: int = 0
    _FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")

    for idx, line in enumerate(lines, start=1):
        if fence_char is not None:
            # Closing fence: up to 3 leading spaces, >= fence_len of same char, only optional trailing spaces
            stripped_leading = line.lstrip(" ")
            leading_spaces = len(line) - len(stripped_leading)
            if (
                leading_spaces <= 3
                and stripped_leading.startswith(fence_char * fence_len)
                and stripped_leading.rstrip(" \t").strip(fence_char) == ""
            ):
                fence_char = None
                fence_len = 0
            cur_lines.append(line)
            continue

        fm = _FENCE_OPEN_RE.match(line)
        if fm:
            marker = fm.group(1)
            info = fm.group(2)
            # CommonMark: info string for backtick fences cannot contain backticks
            if marker[0] != "`" or "`" not in info:
                fence_char = marker[0]
                fence_len = len(marker)
                cur_lines.append(line)
                continue

        m = _HEADING_RE.match(line)
        if m:
            _flush(idx - 1)
            cur_level = len(m.group(1))
            cur_title = m.group(2).strip()
            cur_slug = slugify_heading(cur_title) or f"section-{idx}"
            cur_start = idx
            cur_lines = [line]
        else:
            cur_lines.append(line)
    _flush(len(lines))

    if not section_ids:
        return raw_sections

    wanted = {slugify_heading(s) for s in section_ids if s and s.strip()}
    wanted_raw = {s.strip().lower() for s in section_ids if s and s.strip()}
    matched: list[dict[str, Any]] = []
    # Include nested child headings belonging to a matched parent heading
    i = 0
    while i < len(raw_sections):
        sec = raw_sections[i]
        if sec["section_id"] in wanted or sec["title"].lower() in wanted_raw:
            parent_level = sec["level"]
            chunk_parts = [sec["markdown"]]
            end_line = sec["end_line"]
            j = i + 1
            while j < len(raw_sections) and parent_level > 0 and raw_sections[j]["level"] > parent_level:
                chunk_parts.append(raw_sections[j]["markdown"])
                end_line = raw_sections[j]["end_line"]
                j += 1
            combined = "\n\n".join(p for p in chunk_parts if p).strip()
            matched.append(
                {
                    "section_id": sec["section_id"],
                    "title": sec["title"],
                    "level": parent_level,
                    "start_line": sec["start_line"],
                    "end_line": end_line,
                    "markdown": combined,
                    "content_sha256": lf_sha256_text(combined),
                }
            )
            i = j
        else:
            i += 1
    return matched


class SkillChangeEvent(BaseModel):
    """Structured skill-scoped context change event for pub/sub & cursor polling."""

    event_id: str
    cursor: int
    skill_id: str
    data_epoch: int
    change_kind: str  # claim_written | knowledge_item_updated | conflict_resolved | subscription_changed | channel_moved | entity_updated | topic_updated
    target_type: str
    target_id: str
    summary: str = ""
    resource_uris: list[str] = Field(default_factory=list)
    wall_side: WallSide = WallSide.public_side
    read_acl_groups: list[str] = Field(default_factory=lambda: ["firm-all"])
    timestamp: str = Field(default_factory=lambda: format_utc(utc_now()) or "")


class SkillPushClaimInput(BaseModel):
    """Claim observation or proposal pushed by a skill."""

    subject_canonical_key: str
    predicate: str
    object_value: str
    rationale: str = ""
    context_purpose: str = "general"
    scope_type: Literal["run", "skill", "project", "firm"] = "firm"
    scope_id: str = "firm"
    channel: Literal["fact", "directive"] = "fact"
    epistemic_status: Literal[
        "unverified_observation",
        "candidate_sop",
        "disputed",
        "approved_fact",
        "skill_convention",
        "project_convention",
    ] = "unverified_observation"
    kind: str | None = "observation"
    evidence_uri: str | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    facets: ClaimFacets = Field(default_factory=ClaimFacets)


class SkillPushKnowledgeInput(BaseModel):
    """Knowledge note, chunk, data-access guidance, or SKILL.md update pushed by a skill."""

    item_id: str | None = None
    slug: str | None = None
    knowledge_kind: Literal[
        "domain_knowledge",
        "skill_procedure",
        "data_access_guidance",
        "page_template",
    ] = "domain_knowledge"
    display_name: str
    body_markdown: str
    topics: list[str] = Field(default_factory=list)
    related_entities: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    wall_side: WallSide | None = None
    read_acl_groups: list[str] | None = None
    write_acl_groups: list[str] | None = None


class SkillPushInput(BaseModel):
    """Unified payload allowing a skill to push observations, claims, or knowledge items to the lake."""

    title: str = ""
    rationale: str = ""
    run_id: str | None = None
    agent_id: str | None = None
    claims: list[SkillPushClaimInput] = Field(default_factory=list)
    knowledge_items: list[SkillPushKnowledgeInput] = Field(default_factory=list)


@dataclass
class ResolvedSkill:
    """Authorized view of a skill combining its KnowledgeItem procedure and optional Entity."""

    slug: str
    item: KnowledgeItem | None
    entity: Entity | None

    @property
    def display_name(self) -> str:
        if self.entity is not None:
            return self.entity.display_name
        if self.item is not None:
            return self.item.display_name
        return self.slug

    @property
    def description(self) -> str:
        if self.item is not None and self.item.metadata.get("description"):
            return str(self.item.metadata["description"])
        if self.entity is not None and self.entity.description:
            return self.entity.description
        return f"Institutional skill {self.slug}"

    @property
    def wall_side(self) -> WallSide:
        if self.item is not None:
            return self.item.wall_side
        if self.entity is not None:
            return self.entity.wall_side
        return WallSide.public_side

    @property
    def read_acl_groups(self) -> list[str]:
        if self.item is not None:
            return list(self.item.read_acl_groups)
        if self.entity is not None:
            return list(self.entity.read_acl_groups)
        return ["firm-all"]

    @property
    def write_acl_groups(self) -> list[str]:
        groups: set[str] = set()
        if self.item is not None:
            groups.update(self.item.write_acl_groups)
        if self.entity is not None:
            groups.update(self.entity.write_acl_groups)
        return sorted(groups) or ["fund-stewards"]


ResourceNotifyHook = Callable[[list[str], bool], Awaitable[None] | None]
EventEnvelopeHook = Callable[[LakeEventEnvelope], Awaitable[None] | None]


class SkillContextService:
    """Core service for skill context subscriptions, one-call pulls, governed pushes, and change events."""

    def __init__(
        self,
        *,
        get_store: Callable[[], Any],
        get_policy: Callable[[], PolicyEngine],
        get_versions: Callable[[], Any] | None = None,
        get_wiki: Callable[[], Any] | None = None,
        get_event_log: Callable[[], EventLogPort | None] | None = None,
        max_events: int = 500,
    ) -> None:
        self._get_store = get_store
        self._get_policy = get_policy
        self._get_versions = get_versions
        self._get_wiki = get_wiki
        self._get_event_log = get_event_log
        self._fallback_event_log = InMemoryEventLog(max_events=max_events)
        self._notify_hooks: list[ResourceNotifyHook] = []
        self._event_hooks: list[EventEnvelopeHook] = []

    @property
    def store(self) -> Any:
        return self._get_store()

    @property
    def policy(self) -> PolicyEngine:
        return self._get_policy()

    @property
    def versions(self) -> Any:
        return self._get_versions() if self._get_versions is not None else None

    @property
    def wiki(self) -> Any:
        return self._get_wiki() if self._get_wiki is not None else None

    @property
    def event_log(self) -> EventLogPort:
        if self._get_event_log is not None:
            log = self._get_event_log()
            if log is not None:
                return log
        return self._fallback_event_log

    def register_notify_hook(self, hook: ResourceNotifyHook) -> None:
        """Register an async/sync callback invoked with (resource_uris, resources_list_changed)."""
        if hook not in self._notify_hooks:
            self._notify_hooks.append(hook)

    def register_event_hook(self, hook: EventEnvelopeHook) -> None:
        """Register an async/sync callback invoked for every persisted canonical `LakeEventEnvelope`."""
        if hook not in self._event_hooks:
            self._event_hooks.append(hook)

    async def _append_and_dispatch_event(self, envelope: LakeEventEnvelope) -> LakeEventEnvelope:
        stored: LakeEventEnvelope = self.event_log.append(envelope)
        for hook in list(self._event_hooks):
            try:
                res = hook(stored)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                continue
        return stored

    async def _check_active_principal(self, principal: Principal) -> Principal:
        if principal.revoked or await self.store.is_principal_revoked(principal.user_id):
            raise AuthenticationError("Principal has been revoked")
        return principal

    # ------------------------------------------------------------------
    # Skill catalog & resolution (strictly caller-authorized)
    # ------------------------------------------------------------------

    def _authorized_builtin_skill_items(self, principal: Principal) -> list[KnowledgeItem]:
        """Return policy-authorized packaged built-in skills without mutating store state."""
        out: list[KnowledgeItem] = []
        for item in load_builtin_skill_items():
            if self.policy.can_read_record(
                principal,
                wall_side=item.wall_side,
                read_acl_groups=item.read_acl_groups,
            ):
                out.append(item)
        return out

    async def _missing_authorized_builtin_skill_items(
        self,
        principal: Principal,
        *,
        already_present_slugs: set[str] | None = None,
        target_id: str | None = None,
    ) -> list[KnowledgeItem]:
        """Return authorized packaged built-in skills that do NOT already exist in the store.

        Checks store existence across all walls and ACLs server-side (read-only, zero writes)
        so steward ACL restrictions or private-side elevations are never bypassed by fallback.
        """
        target_lower = target_id.lower() if target_id is not None else None
        candidates: list[KnowledgeItem] = []
        for item in self._authorized_builtin_skill_items(principal):
            norm_slug = normalize_skill_slug(item.slug)
            if already_present_slugs is not None and norm_slug in already_present_slugs:
                continue
            if target_lower is not None and not (
                item.item_id.lower() == target_lower or item.slug.lower() == target_lower
            ):
                continue
            candidates.append(item)
        if not candidates:
            return []
        store_ids, store_slugs = await collect_store_skill_identities(self.store)
        out: list[KnowledgeItem] = []
        for item in candidates:
            norm_slug = normalize_skill_slug(item.slug)
            if (
                item.item_id.lower() in store_ids
                or item.slug.lower() in store_slugs
                or norm_slug in store_slugs
            ):
                continue
            out.append(item)
        return out

    async def list_skills(self, principal: Principal) -> list[ResolvedSkill]:
        eff = await self._check_active_principal(principal)
        items = await self.store.list_knowledge_items(principal=eff, kind="skill_procedure")
        entities = await self.store.list_entities(principal=eff, entity_types=["skill"], limit=500)
        by_slug: dict[str, ResolvedSkill] = {}
        ent_by_slug: dict[str, Entity] = {}
        for ent in entities:
            s = normalize_skill_slug(ent.canonical_key)
            ent_by_slug[s] = ent
        for item in items:
            s = normalize_skill_slug(item.slug)
            by_slug[s] = ResolvedSkill(slug=s, item=item, entity=ent_by_slug.get(s))
        for s, ent in ent_by_slug.items():
            if s not in by_slug:
                by_slug[s] = ResolvedSkill(slug=s, item=None, entity=ent)
        for builtin_item in await self._missing_authorized_builtin_skill_items(
            eff, already_present_slugs=set(by_slug.keys())
        ):
            s = normalize_skill_slug(builtin_item.slug)
            if s not in by_slug:
                by_slug[s] = ResolvedSkill(slug=s, item=builtin_item, entity=ent_by_slug.get(s))
        return [by_slug[k] for k in sorted(by_slug)]

    async def resolve_skill(self, skill_id: str, principal: Principal) -> ResolvedSkill | None:
        eff = await self._check_active_principal(principal)
        raw = (skill_id or "").strip().lower()
        norm = normalize_skill_slug(raw)
        for sk in await self.list_skills(eff):
            if sk.slug == norm:
                return sk
            if sk.item is not None and (
                sk.item.item_id.lower() == raw or sk.item.slug.lower() == norm
            ):
                return sk
            if sk.entity is not None and (
                sk.entity.entity_id.lower() == raw
                or sk.entity.canonical_key.lower() == raw
                or normalize_skill_slug(sk.entity.canonical_key) == norm
            ):
                return sk
        return None

    async def _effective_subscriptions(
        self, skill: ResolvedSkill, principal: Principal, *, active_only: bool = True
    ) -> list[SkillSubscription]:
        subs = await self.store.list_skill_subscriptions(
            principal=principal, skill_id=skill.slug, active_only=active_only
        )
        # Synthesize implicit entity subscriptions from legacy SkillBindings if not already subscribed
        if skill.entity is not None:
            existing_entity_targets = {
                s.target_id.lower() for s in subs if s.target_type == "entity"
            }
            bindings: list[SkillBinding] = await self.store.list_skill_bindings(
                skill_entity_id=skill.entity.entity_id
            )
            for b in bindings:
                if active_only and not b.active:
                    continue
                ent = await self.store.get_entity(b.target_entity_id, principal=principal)
                if ent is None:
                    continue
                if (
                    ent.entity_id.lower() in existing_entity_targets
                    or ent.canonical_key.lower() in existing_entity_targets
                ):
                    continue
                subs.append(
                    SkillSubscription(
                        subscription_id=f"binding:{b.binding_id}",
                        skill_id=skill.slug,
                        target_type="entity",
                        target_id=ent.canonical_key,
                        label=f"{ent.display_name} ({b.mapping_purpose})",
                        context_purpose=b.mapping_purpose,
                        predicates=list(b.required_predicates),
                        pin_mode="live",
                        priority=500,
                        active=b.active,
                        wall_side=ent.wall_side,
                        read_acl_groups=list(ent.read_acl_groups),
                        write_acl_groups=list(ent.write_acl_groups),
                        requested_by="system:skill_binding",
                        rationale=f"Derived from SkillBinding {b.binding_id}",
                    )
                )
        subs.sort(key=lambda s: (s.priority, s.subscription_id))
        return subs

    # ------------------------------------------------------------------
    # Subscription listing, proposals, and steward management
    # ------------------------------------------------------------------

    async def list_subscriptions(
        self, skill_id: str, principal: Principal, *, include_inactive: bool = False
    ) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        skill = await self.resolve_skill(skill_id, eff)
        if skill is None:
            raise NotFoundError(f"Skill not found: {skill_id}")

        subs = await self._effective_subscriptions(skill, eff, active_only=not include_inactive)
        pending: list[dict[str, Any]] = []
        vc = self.versions
        if vc is not None:
            for raw_cs in vc.list_visible(eff, statuses=["proposed"], include_implicit=False):
                cs = vc.view(raw_cs, eff)
                matching_items = [
                    it
                    for it in cs.get("items", [])
                    if it.get("record_type") == "skill_subscription"
                    and normalize_skill_slug(
                        str((it.get("after") or it.get("before") or {}).get("skill_id") or "")
                    )
                    == skill.slug
                ]
                if matching_items:
                    pending.append(
                        {
                            "change_id": cs["change_id"],
                            "title": cs["title"],
                            "status": cs["status"],
                            "author_id": cs["author_id"],
                            "source": cs["source"],
                            "approvers": cs["approvers"],
                            "created_at": cs["created_at"],
                            "items": matching_items,
                        }
                    )

        return {
            "skill_id": skill.slug,
            "display_name": skill.display_name,
            "resource_uris": {
                "skill_md": f"skill://{skill.slug}/SKILL.md",
                "skill_resource": f"context://skills/{skill.slug}",
                "context_resource": f"context://skills/{skill.slug}/context",
            },
            "subscriptions": [s.model_dump(mode="json") for s in subs],
            "pending_proposals": pending,
        }

    async def _resolve_target_acl(
        self,
        target_type: str,
        target_id: str,
        principal: Principal,
        skill: ResolvedSkill,
    ) -> tuple[str, WallSide, list[str], list[str], str]:
        """Validate caller can read target and derive fail-closed wall_side, ACLs, canonical ID, and label."""
        if target_type in ("entity", "wiki_page"):
            ent = await self.store.get_entity(target_id, principal=principal)
            if ent is None:
                raise NotFoundError("Target entity not found")
            return (
                ent.canonical_key,
                ent.wall_side,
                list(ent.read_acl_groups),
                list(ent.write_acl_groups),
                ent.display_name,
            )
        if target_type == "knowledge_item":
            items = await self.store.list_knowledge_items(principal=principal)
            matched = next(
                (
                    k
                    for k in items
                    if k.item_id.lower() == target_id.lower() or k.slug.lower() == target_id.lower()
                ),
                None,
            )
            if matched is None:
                fallback_items = await self._missing_authorized_builtin_skill_items(
                    principal, target_id=target_id
                )
                matched = fallback_items[0] if fallback_items else None
            if matched is None:
                raise NotFoundError("Target knowledge item not found")
            return (
                matched.item_id,
                matched.wall_side,
                list(matched.read_acl_groups),
                list(matched.write_acl_groups),
                matched.display_name,
            )
        if target_type == "topic":
            topics = await self.store.list_topics(principal=principal)
            matched_t = next(
                (
                    t
                    for t in topics
                    if t.slug.lower() == target_id.lower() or t.topic_id.lower() == target_id.lower()
                ),
                None,
            )
            if matched_t is None:
                raise NotFoundError("Target topic not found")
            return (
                matched_t.slug,
                skill.wall_side,
                list(skill.read_acl_groups),
                sorted({matched_t.owner_group, *skill.write_acl_groups}),
                matched_t.pref_label,
            )
        if target_type == "claim_slice":
            return (
                target_id or "*",
                skill.wall_side,
                list(skill.read_acl_groups),
                list(skill.write_acl_groups),
                f"Claim slice ({target_id or '*'})",
            )
        raise ValidationError(f"Unsupported subscription target_type: {target_type}")

    async def subscribe(
        self,
        skill_id: str,
        inp: SkillSubscriptionInput,
        principal: Principal,
        *,
        source: str = "api",
        agent_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Pin/subscribe a context target to a skill.

        - Stewards of the skill/target are auto-approved and merged immediately.
        - Skills, agents, and non-stewards create a governed ChangeSet (`status='proposed'`)
          awaiting steward approval (or a future bounded approval agent).
        """
        eff = await self._check_active_principal(principal)
        skill = await self.resolve_skill(skill_id, eff)
        if skill is None:
            raise NotFoundError(f"Skill not found: {skill_id}")

        canonical_target, target_wall, target_read_acl, target_write_acl, default_label = (
            await self._resolve_target_acl(inp.target_type, inp.target_id, eff, skill)
        )

        # Enforce caller cannot request a subscription with a wall_side they cannot read
        eff_wall = inp.wall_side or target_wall
        if not wall_allows(eff.wall_side, eff_wall):
            raise AuthorizationError("Information barrier: cannot subscribe across wall side")
        # Never weaken wall_side below target's wall_side (e.g., pinning private_side target as public_side)
        if target_wall == WallSide.private_side and eff_wall == WallSide.public_side:
            eff_wall = WallSide.private_side
        elif target_wall == WallSide.above_the_wall and eff_wall != WallSide.above_the_wall:
            eff_wall = WallSide.above_the_wall

        read_acl = list(inp.read_acl_groups) if inp.read_acl_groups is not None else list(target_read_acl)
        write_acl = (
            list(inp.write_acl_groups)
            if inp.write_acl_groups is not None
            else sorted(set(target_write_acl) | set(skill.write_acl_groups))
        )

        sub_id = inp.subscription_id or f"sub-{skill.slug[:18]}-{uuid.uuid4().hex[:8]}"
        sub = SkillSubscription(
            subscription_id=sub_id,
            skill_id=skill.slug,
            target_type=inp.target_type,
            target_id=canonical_target,
            label=inp.label or default_label,
            context_purpose=inp.context_purpose,
            predicates=list(inp.predicates),
            section_ids=list(inp.section_ids),
            facets=dict(inp.facets),
            include_subtopics=inp.include_subtopics,
            pin_mode=inp.pin_mode,
            channel=inp.channel,
            pinned_release=inp.pinned_release,
            pinned_version_no=inp.pinned_version_no,
            priority=inp.priority,
            active=inp.active,
            wall_side=eff_wall,
            read_acl_groups=read_acl,
            write_acl_groups=write_acl,
            requested_by=eff.user_id,
            rationale=inp.rationale,
        )

        scope_summary = {
            "skill_id": skill.slug,
            "target_type": sub.target_type,
            "target_id": sub.target_id,
            "wall_side": sub.wall_side.value,
            "read_acl_groups": list(sub.read_acl_groups),
            "pin_mode": sub.pin_mode,
            "channel": sub.channel,
            "section_ids": list(sub.section_ids),
            "predicates": list(sub.predicates),
            "steward_groups": list(sub.write_acl_groups),
            "within_skill_wall": sub.wall_side == skill.wall_side,
        }

        vc = self.versions
        if vc is not None:
            cs: ChangeSet = await vc.propose(
                title=f"Subscribe {skill.slug} -> {sub.target_type}:{sub.target_id}",
                reason=sub.rationale or f"Pin {sub.target_type} {sub.target_id} to skill {skill.slug}",
                items=[
                    ChangeItemInput(
                        record_type="skill_subscription",
                        op="upsert",
                        record_id=sub.subscription_id,
                        payload=sub.model_dump(mode="json"),
                    )
                ],
                principal=eff,
                source=source,
                agent_id=agent_id or (f"skill:{skill.slug}" if source == "skill" else None),
                run_id=run_id,
            )
            if cs.status == "merged":
                await self.notify_skill_change(
                    skill_ids=[skill.slug],
                    change_kind="subscription_changed",
                    target_type=sub.target_type,
                    target_id=sub.target_id,
                    summary=f"Pinned {sub.target_type}:{sub.target_id} to {skill.slug}",
                    wall_side=sub.wall_side,
                    read_acl_groups=sub.read_acl_groups,
                    resources_list_changed=True,
                    mutation_id=cs.change_id,
                )
            elif cs.status == "proposed":
                await self.emit_proposal_created(
                    cs,
                    skill_id=skill.slug,
                    scope_summary=scope_summary,
                    wall_side=sub.wall_side,
                    read_acl_groups=sub.read_acl_groups,
                )
            return {
                "status": cs.status,
                "pending_approval": cs.status == "proposed",
                "change_id": cs.change_id,
                "approval": cs.approval,
                "rule_ids": list(cs.rule_ids),
                "approvers": list(cs.approvers),
                "subscription": sub.model_dump(mode="json"),
                "scope_summary": scope_summary,
            }

        # Fallback if versioning service is not configured: stewards only
        if eff.actor_mode == "service" or not eff.groups.intersection(set(write_acl)):
            raise AuthorizationError("Only stewards may directly modify skill subscriptions")
        saved = await self.store.upsert_skill_subscription(sub)
        await self.notify_skill_change(
            skill_ids=[skill.slug],
            change_kind="subscription_changed",
            target_type=saved.target_type,
            target_id=saved.target_id,
            summary=f"Pinned {saved.target_type}:{saved.target_id} to {skill.slug}",
            wall_side=saved.wall_side,
            read_acl_groups=saved.read_acl_groups,
            resources_list_changed=True,
            mutation_id=f"sub-upsert:{saved.subscription_id}",
        )
        return {
            "status": "merged",
            "pending_approval": False,
            "change_id": None,
            "approval": "auto",
            "rule_ids": ["steward-direct"],
            "approvers": [],
            "subscription": saved.model_dump(mode="json"),
            "scope_summary": scope_summary,
        }

    async def unsubscribe(
        self,
        skill_id: str,
        subscription_id: str,
        principal: Principal,
        *,
        rationale: str = "",
        source: str = "api",
        agent_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        skill = await self.resolve_skill(skill_id, eff)
        if skill is None:
            raise NotFoundError(f"Skill not found: {skill_id}")
        existing = await self.store.get_skill_subscription(subscription_id, principal=eff)
        if existing is None or existing.skill_id != skill.slug:
            raise NotFoundError(f"Skill subscription not found: {subscription_id}")

        vc = self.versions
        if vc is not None:
            cs: ChangeSet = await vc.propose(
                title=f"Unsubscribe {skill.slug} from {existing.target_type}:{existing.target_id}",
                reason=rationale or f"Remove subscription {subscription_id}",
                items=[
                    ChangeItemInput(
                        record_type="skill_subscription",
                        op="delete",
                        record_id=subscription_id,
                        payload={"subscription_id": subscription_id},
                    )
                ],
                principal=eff,
                source=source,
                agent_id=agent_id or (f"skill:{skill.slug}" if source == "skill" else None),
                run_id=run_id,
            )
            if cs.status == "merged":
                await self.notify_skill_change(
                    skill_ids=[skill.slug],
                    change_kind="subscription_changed",
                    target_type=existing.target_type,
                    target_id=existing.target_id,
                    summary=f"Unsubscribed {skill.slug} from {existing.target_type}:{existing.target_id}",
                    wall_side=existing.wall_side,
                    read_acl_groups=existing.read_acl_groups,
                    resources_list_changed=True,
                    mutation_id=cs.change_id,
                )
            elif cs.status == "proposed":
                await self.emit_proposal_created(
                    cs,
                    skill_id=skill.slug,
                    scope_summary={
                        "skill_id": skill.slug,
                        "subscription_id": subscription_id,
                        "op": "delete",
                        "target_type": existing.target_type,
                        "target_id": existing.target_id,
                        "wall_side": existing.wall_side.value,
                        "within_skill_wall": existing.wall_side == skill.wall_side,
                    },
                    wall_side=existing.wall_side,
                    read_acl_groups=existing.read_acl_groups,
                )
            return {
                "status": cs.status,
                "pending_approval": cs.status == "proposed",
                "change_id": cs.change_id,
                "approval": cs.approval,
                "rule_ids": list(cs.rule_ids),
                "approvers": list(cs.approvers),
                "subscription_id": subscription_id,
            }

        if eff.actor_mode == "service" or not eff.groups.intersection(set(existing.write_acl_groups)):
            raise AuthorizationError("Only stewards may directly delete skill subscriptions")
        await self.store.delete_skill_subscription(subscription_id)
        await self.notify_skill_change(
            skill_ids=[skill.slug],
            change_kind="subscription_changed",
            target_type=existing.target_type,
            target_id=existing.target_id,
            summary=f"Unsubscribed {skill.slug} from {existing.target_type}:{existing.target_id}",
            wall_side=existing.wall_side,
            read_acl_groups=existing.read_acl_groups,
            resources_list_changed=True,
            mutation_id=f"sub-delete:{subscription_id}",
        )
        return {
            "status": "merged",
            "pending_approval": False,
            "change_id": None,
            "approval": "auto",
            "rule_ids": ["steward-direct"],
            "approvers": [],
            "subscription_id": subscription_id,
        }

    # ------------------------------------------------------------------
    # One-call pull of all subscribed/pinned context for a skill
    # ------------------------------------------------------------------

    async def _resolve_single_subscription(
        self,
        sub: SkillSubscription,
        principal: Principal,
        *,
        as_of: datetime | None,
        recorded_as_of: datetime | None,
        channel: str | None,
        release: int | None,
        touched_claims: list[Claim],
        touched_conflicts: list[Any],
    ) -> dict[str, Any] | None:
        """Resolve one subscription item strictly within caller ACLs & wall side; returns None if unauthorized."""
        eff_channel = channel or sub.channel
        eff_release = release if release is not None else (
            sub.pinned_release if sub.pin_mode == "pinned" else None
        )
        eff_rec = recorded_as_of
        if eff_rec is None and (eff_channel or eff_release is not None) and self.versions is not None:
            try:
                cut = self.versions.resolve_as_of(channel=eff_channel, release=eff_release)
                eff_rec = ensure_utc(cut)
            except Exception:
                eff_rec = recorded_as_of

        # Drift detection for pinned subscriptions
        drift_info: dict[str, Any] = {
            "pin_mode": sub.pin_mode,
            "channel": eff_channel,
            "pinned_release": eff_release,
            "pinned_version_no": sub.pinned_version_no,
            "drifted": False,
            "latest_version_no": None,
        }

        if sub.target_type == "entity":
            ent = await self.store.get_entity(sub.target_id, principal=principal)
            if ent is None:
                return None
            claims = await self.store.query_claims(
                principal=principal,
                subject_ids=[ent.entity_id],
                predicates=sub.predicates or None,
                context_purpose=sub.context_purpose,
                as_of=as_of,
                recorded_as_of=eff_rec,
                include_superseded=False,
            )
            claims = _filter_claims_by_facets(claims, sub.facets)
            conflicts = await self.store.list_conflicts(
                principal=principal, status="open", subject_id=ent.entity_id
            )
            if sub.predicates:
                pred_set = set(sub.predicates)
                conflicts = [cf for cf in conflicts if cf.predicate in pred_set]
            touched_claims.extend(claims)
            touched_conflicts.extend(conflicts)

            if self.versions is not None:
                latest_v = self.versions.ledger.latest_version("entity", ent.entity_id)
                if latest_v is not None:
                    drift_info["latest_version_no"] = latest_v.version_no
                    if sub.pinned_version_no is not None and latest_v.version_no != sub.pinned_version_no:
                        drift_info["drifted"] = True

            md = _render_entity_subscription_markdown(sub, ent, claims, conflicts)
            return {
                "subscription_id": sub.subscription_id,
                "target_type": "entity",
                "target_id": ent.canonical_key,
                "label": sub.label or ent.display_name,
                "priority": sub.priority,
                "pin": drift_info,
                "entity": ent.model_dump(mode="json"),
                "claims": [_dump_claim_safe(c) for c in claims],
                "facts": [_dump_claim_safe(c) for c in claims if c.channel == "fact"],
                "directives": [_dump_claim_safe(c) for c in claims if c.channel == "directive"],
                "conflicts": [cf.model_dump(mode="json") for cf in conflicts],
                "markdown": md,
                "content_sha256": lf_sha256_text(md),
            }

        if sub.target_type == "knowledge_item":
            items = await self.store.list_knowledge_items(principal=principal)
            ki = next(
                (
                    k
                    for k in items
                    if k.item_id.lower() == sub.target_id.lower()
                    or k.slug.lower() == sub.target_id.lower()
                ),
                None,
            )
            if ki is None:
                fallback_items = await self._missing_authorized_builtin_skill_items(
                    principal, target_id=sub.target_id
                )
                ki = fallback_items[0] if fallback_items else None
            if ki is None:
                return None

            body_to_use = ki.body_markdown
            version_used: int | None = None
            if self.versions is not None:
                latest_v = self.versions.ledger.latest_version("knowledge_item", ki.item_id)
                if latest_v is not None:
                    drift_info["latest_version_no"] = latest_v.version_no
                    version_used = latest_v.version_no
                if sub.pin_mode == "pinned" and sub.pinned_version_no is not None:
                    pinned_v = self.versions.ledger.get_version(
                        "knowledge_item", ki.item_id, sub.pinned_version_no
                    )
                    if pinned_v is not None and pinned_v.payload is not None:
                        body_to_use = str(pinned_v.payload.get("body_markdown") or body_to_use)
                        version_used = pinned_v.version_no
                    if latest_v is not None and latest_v.version_no != sub.pinned_version_no:
                        drift_info["drifted"] = True
                elif eff_rec is not None:
                    at_v = self.versions.ledger.version_at(
                        "knowledge_item", ki.item_id, format_utc(eff_rec) or ""
                    )
                    if at_v is not None and at_v.payload is not None:
                        body_to_use = str(at_v.payload.get("body_markdown") or body_to_use)
                        version_used = at_v.version_no

            sections = extract_markdown_sections(body_to_use, sub.section_ids or None)
            if sub.section_ids:
                rendered_body = "\n\n".join(sec["markdown"] for sec in sections).strip()
            else:
                rendered_body = body_to_use.strip()

            md = f"# {sub.label or ki.display_name}\n\n"
            md += f"- **Source:** `{ki.item_id}` (`{ki.knowledge_kind}`)\n"
            if sub.section_ids:
                md += f"- **Pinned Sections:** {', '.join(f'`{s}`' for s in sub.section_ids)}\n"
            if version_used is not None:
                md += f"- **Version:** `v{version_used}` (drifted={drift_info['drifted']})\n"
            md += f"\n{rendered_body}\n"

            return {
                "subscription_id": sub.subscription_id,
                "target_type": "knowledge_item",
                "target_id": ki.item_id,
                "label": sub.label or ki.display_name,
                "priority": sub.priority,
                "pin": drift_info,
                "knowledge_item": {
                    "item_id": ki.item_id,
                    "slug": ki.slug,
                    "knowledge_kind": ki.knowledge_kind,
                    "display_name": ki.display_name,
                    "source_path": ki.source_path,
                    "wall_side": ki.wall_side.value,
                    "topics": list(ki.topics),
                    "version_no": version_used,
                },
                "sections": sections,
                "markdown": md,
                "content_sha256": lf_sha256_text(md),
            }

        if sub.target_type == "topic":
            topics = await self.store.list_topics(principal=principal)
            root_t = next(
                (
                    t
                    for t in topics
                    if t.slug.lower() == sub.target_id.lower()
                    or t.topic_id.lower() == sub.target_id.lower()
                ),
                None,
            )
            if root_t is None:
                return None

            topic_slugs = {root_t.slug}
            if sub.include_subtopics:
                frontier = [root_t.topic_id]
                seen_ids = {root_t.topic_id}
                while frontier:
                    cur = frontier.pop()
                    for t in topics:
                        if t.broader_topic_id == cur and t.topic_id not in seen_ids:
                            seen_ids.add(t.topic_id)
                            topic_slugs.add(t.slug)
                            frontier.append(t.topic_id)

            entities = await self.store.list_entities(
                principal=principal, topic_slug=root_t.slug, limit=100
            )
            kitems = [
                k
                for k in await self.store.list_knowledge_items(principal=principal)
                if k.knowledge_kind != "skill_procedure"
                and set(k.topics).intersection(topic_slugs)
            ]
            eids = [e.entity_id for e in entities]
            claims: list[Claim] = []
            if eids:
                claims = await self.store.query_claims(
                    principal=principal,
                    subject_ids=eids,
                    predicates=sub.predicates or None,
                    context_purpose=sub.context_purpose,
                    as_of=as_of,
                    recorded_as_of=eff_rec,
                    include_superseded=False,
                )
                claims = _filter_claims_by_facets(claims, sub.facets)
                touched_claims.extend(claims)

            lines = [
                f"# Topic: {root_t.pref_label} (`{root_t.slug}`)",
                "",
                f"- **Included Slugs:** {', '.join(sorted(topic_slugs))}",
                f"- **Authorized Entities:** {len(entities)} | **Claims:** {len(claims)} | **Knowledge Notes:** {len(kitems)}",
                "",
            ]
            if entities:
                lines.append("## Entities")
                for e in sorted(entities, key=lambda x: x.canonical_key):
                    lines.append(f"- `{e.canonical_key}` — **{e.display_name}** ({e.entity_type})")
                lines.append("")
            if kitems:
                lines.append("## Knowledge Items")
                for k in sorted(kitems, key=lambda x: x.item_id):
                    lines.append(f"- `{k.item_id}` — **{k.display_name}** ({k.knowledge_kind})")
                lines.append("")
            if claims:
                lines.append("## Active Claims")
                for c in sorted(claims, key=lambda x: (x.subject_id, x.predicate, x.claim_id))[:50]:
                    lines.append(f"- `{c.claim_id}` `{c.predicate}` = `{c.object_value}` ({c.epistemic_status})")
                lines.append("")
            md = "\n".join(lines).strip() + "\n"
            return {
                "subscription_id": sub.subscription_id,
                "target_type": "topic",
                "target_id": root_t.slug,
                "label": sub.label or root_t.pref_label,
                "priority": sub.priority,
                "pin": drift_info,
                "topic": root_t.model_dump(mode="json"),
                "included_topic_slugs": sorted(topic_slugs),
                "entities": [
                    {
                        "entity_id": e.entity_id,
                        "canonical_key": e.canonical_key,
                        "display_name": e.display_name,
                        "entity_type": e.entity_type,
                    }
                    for e in entities
                ],
                "knowledge_items": [
                    {
                        "item_id": k.item_id,
                        "slug": k.slug,
                        "display_name": k.display_name,
                        "knowledge_kind": k.knowledge_kind,
                    }
                    for k in kitems
                ],
                "claims": [_dump_claim_safe(c) for c in claims[:50]],
                "markdown": md,
                "content_sha256": lf_sha256_text(md),
            }

        if sub.target_type == "wiki_page":
            ent = await self.store.get_entity(sub.target_id, principal=principal)
            if ent is None:
                return None
            wiki_svc = self.wiki
            if wiki_svc is None:
                return None
            # Cut page strictly on caller's own wall side
            side = principal.wall_side.value
            try:
                page = await wiki_svc.build_page(
                    ent.canonical_key,
                    principal,
                    side=side,
                    as_of=as_of,
                    recorded_as_of=eff_rec,
                )
            except Exception:
                return None

            selected_sections = list(page.sections)
            if sub.section_ids:
                wanted = {s.strip().lower() for s in sub.section_ids}
                selected_sections = [
                    s
                    for s in selected_sections
                    if s.id.lower() in wanted or slugify_heading(s.title) in wanted
                ]

            md_lines = [
                f"# {sub.label or page.title} (`{page.canonical_key}`)",
                "",
                f"- **Type:** `{page.entity_type}` | **Wall Side:** `{page.side.value}` | **Template:** `{page.template_id}`",
                "",
            ]
            for sec in selected_sections:
                md_lines.append(f"## {sec.title}")
                md_lines.append("")
                if sec.text:
                    md_lines.append(sec.text.strip())
                    md_lines.append("")
                for st in sec.statements:
                    cite = f" [{st.n}]" if getattr(st, "n", None) else ""
                    md_lines.append(f"- {st.text}{cite}")
                if sec.statements:
                    md_lines.append("")
                if sec.mermaid:
                    md_lines.extend(["```mermaid", sec.mermaid.strip(), "```", ""])

            if page.citations:
                md_lines.extend(["## Citations", ""])
                for c in page.citations:
                    src = getattr(c, "source_system", "") or ""
                    md_lines.append(f"- [{c.n}] `{c.claim_id}` ({src})")
                md_lines.append("")

            md = "\n".join(md_lines).strip() + "\n"
            return {
                "subscription_id": sub.subscription_id,
                "target_type": "wiki_page",
                "target_id": ent.canonical_key,
                "label": sub.label or page.title,
                "priority": sub.priority,
                "pin": drift_info,
                "side": page.side.value,
                "sections": [s.model_dump(mode="json") for s in selected_sections],
                "citations": [c.model_dump(mode="json") for c in page.citations],
                "markdown": md,
                "content_sha256": lf_sha256_text(md),
            }

        if sub.target_type == "claim_slice":
            subj_ids: list[str] | None = None
            if sub.target_id and sub.target_id != "*":
                ent = await self.store.get_entity(sub.target_id, principal=principal)
                if ent is None:
                    return None
                subj_ids = [ent.entity_id]
            claims = await self.store.query_claims(
                principal=principal,
                subject_ids=subj_ids,
                predicates=sub.predicates or None,
                context_purpose=sub.context_purpose,
                as_of=as_of,
                recorded_as_of=eff_rec,
                include_superseded=False,
            )
            claims = _filter_claims_by_facets(claims, sub.facets)
            touched_claims.extend(claims)
            lines = [f"# Claim Slice: {sub.label or sub.target_id}", ""]
            for c in sorted(claims, key=lambda x: (x.subject_id, x.predicate, x.claim_id))[:100]:
                lines.append(
                    f"- `{c.claim_id}` `{c.subject_id}` · **{c.predicate}** ({c.context_purpose}, {c.epistemic_status}): `{c.object_value}`"
                )
            md = "\n".join(lines).strip() + "\n"
            return {
                "subscription_id": sub.subscription_id,
                "target_type": "claim_slice",
                "target_id": sub.target_id,
                "label": sub.label or f"Claim slice ({sub.target_id})",
                "priority": sub.priority,
                "pin": drift_info,
                "claims": [_dump_claim_safe(c) for c in claims[:100]],
                "markdown": md,
                "content_sha256": lf_sha256_text(md),
            }

        return None

    async def pull_skill_context(
        self,
        skill_id: str,
        principal: Principal,
        *,
        since_epoch: int | None = None,
        channel: str | None = None,
        release: int | None = None,
        as_of: datetime | str | None = None,
        recorded_as_of: datetime | str | None = None,
        include_skill_md: bool = True,
        record_receipt: bool = True,
        tool_or_endpoint: str = "skill.pull_context",
    ) -> dict[str, Any]:
        """Pull all caller-authorized context subscribed/pinned to a skill in one call."""
        eff = await self._check_active_principal(principal)
        skill = await self.resolve_skill(skill_id, eff)
        if skill is None:
            raise NotFoundError(f"Skill not found: {skill_id}")

        eff_as_of = ensure_utc(as_of)
        eff_rec = ensure_utc(recorded_as_of)
        if eff_rec is None and (channel or release is not None) and self.versions is not None:
            cut = self.versions.resolve_as_of(channel=channel, release=release)
            eff_rec = ensure_utc(cut)

        subs = await self._effective_subscriptions(skill, eff, active_only=True)
        touched_claims: list[Claim] = []
        touched_conflicts: list[Any] = []
        resolved_items: list[dict[str, Any]] = []

        for sub in subs:
            item = await self._resolve_single_subscription(
                sub,
                eff,
                as_of=eff_as_of,
                recorded_as_of=eff_rec,
                channel=channel,
                release=release,
                touched_claims=touched_claims,
                touched_conflicts=touched_conflicts,
            )
            if item is not None:
                resolved_items.append(item)

        epochs = await self.store.get_epochs()
        # Deduplicate touched claims & conflicts for receipt
        uniq_claims = list({c.claim_id: c for c in touched_claims}.values())
        uniq_conflicts = list({cf.conflict_set_id: cf for cf in touched_conflicts}.values())

        receipt = build_receipt(
            principal=eff,
            epochs=epochs,
            as_of=eff_as_of,
            recorded_as_of=eff_rec,
            claims=uniq_claims,
            conflicts=uniq_conflicts,
            memories=[],
            tool_or_endpoint=tool_or_endpoint,
        )
        if record_receipt:
            await self.store.record_receipt(receipt)

        # Compute recent skill changes since `since_epoch`
        recent_changes = self.list_skill_changes(
            skill.slug, eff, since_epoch=since_epoch
        )
        changed = (
            True
            if since_epoch is None
            else (epochs.data_epoch > since_epoch or bool(recent_changes["events"]))
        )

        # Render combined markdown bundle (deterministic for digest verification)
        md_sections = [
            f"# Subscribed Context Pack: `{skill.slug}`",
            "",
            f"- **Skill:** {skill.display_name}",
            f"- **Wall Side:** `{eff.wall_side.value}` | **Data Epoch:** `{epochs.data_epoch}` | **Policy Epoch:** `{epochs.policy_epoch}`",
            f"- **Receipt:** `{receipt.receipt_id}`",
            f"- **Subscribed Items:** {len(resolved_items)}",
            "",
        ]
        if include_skill_md and skill.item is not None:
            md_sections.extend(["## Skill Procedure (`SKILL.md`)", "", skill.item.body_markdown.strip(), ""])
        for entry in resolved_items:
            md_sections.extend(
                [
                    f"---",
                    f"<!-- subscription:{entry['subscription_id']} type:{entry['target_type']} target:{entry['target_id']} -->",
                    entry["markdown"].strip(),
                    "",
                ]
            )
        combined_md = "\n".join(md_sections).strip() + "\n"

        return {
            "skill_id": skill.slug,
            "display_name": skill.display_name,
            "description": skill.description,
            "include_tools": coerce_include_tools(
                (skill.item.metadata if skill.item else {}).get("include_tools")
            ),
            "skill_md": skill.item.body_markdown if (include_skill_md and skill.item) else None,
            "resource_uris": {
                "skill_md": f"skill://{skill.slug}/SKILL.md",
                "context": f"context://skills/{skill.slug}/context",
            },
            "changed": changed,
            "since_epoch": since_epoch,
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
            "recent_changes": recent_changes["events"],
            "cursor": recent_changes["cursor"],
            "items": resolved_items,
            "item_count": len(resolved_items),
            "conflict_count": len(uniq_conflicts),
            "markdown": combined_md,
            "content_sha256": lf_sha256_text(combined_md),
            "receipt_id": receipt.receipt_id,
            "receipt": receipt.model_dump(mode="json"),
        }

    # ------------------------------------------------------------------
    # Governed skill push back into the lake
    # ------------------------------------------------------------------

    async def push_from_skill(
        self,
        skill_id: str,
        payload: SkillPushInput,
        principal: Principal,
        *,
        source: str = "skill",
    ) -> dict[str, Any]:
        """Push observations, claims, or knowledge items from a skill run through ADR-007 governance."""
        eff = await self._check_active_principal(principal)
        skill = await self.resolve_skill(skill_id, eff)
        if skill is None:
            raise NotFoundError(f"Skill not found: {skill_id}")
        if not payload.claims and not payload.knowledge_items:
            raise ValidationError("skill_push requires at least one claim or knowledge_item")

        change_items: list[ChangeItemInput] = []
        affected_targets: list[tuple[str, str, WallSide, list[str]]] = []

        for c in payload.claims:
            target = await self.store.get_entity(c.subject_canonical_key, principal=eff)
            if target is None:
                raise NotFoundError(f"Subject entity not found: {c.subject_canonical_key}")
            claim_inp = ClaimCreateInput(
                subject_id=target.entity_id,
                subject_canonical_key=target.canonical_key,
                predicate=c.predicate,
                object_value=c.object_value,
                context_purpose=c.context_purpose,
                scope_type=c.scope_type,
                scope_id=skill.slug if c.scope_type == "skill" else c.scope_id,
                channel=c.channel,
                epistemic_status=c.epistemic_status,
                kind=c.kind,
                is_mandatory=False,
                facets=c.facets,
                source_system=f"skill:{skill.slug}",
                evidence_uri=sanitize_uri_secrets(c.evidence_uri),
                learned_from_run_id=payload.run_id,
                excerpt=(c.rationale or payload.rationale)[:400] or None,
                wall_side=target.wall_side,
                read_acl_groups=list(target.read_acl_groups),
                write_acl_groups=list(target.write_acl_groups),
                valid_from=c.valid_from,
                valid_to=c.valid_to,
                force_supersede=False,
            )
            change_items.append(
                ChangeItemInput(
                    record_type="claim",
                    op="claim_create",
                    payload=claim_inp.model_dump(mode="json", exclude={"expected_data_epoch"}),
                )
            )
            affected_targets.append(
                ("entity", target.canonical_key, target.wall_side, list(target.read_acl_groups))
            )

        for ki_in in payload.knowledge_items:
            slug = (ki_in.slug or slugify_heading(ki_in.display_name) or f"note-{uuid.uuid4().hex[:6]}")
            item_id = ki_in.item_id or (
                f"kf:skill-{slug}" if ki_in.knowledge_kind == "skill_procedure" else f"kf:{slug}"
            )
            wall = ki_in.wall_side or skill.wall_side
            if not wall_allows(eff.wall_side, wall):
                raise AuthorizationError("Information barrier: cannot push knowledge item across wall side")
            read_acl = list(ki_in.read_acl_groups) if ki_in.read_acl_groups is not None else list(skill.read_acl_groups)
            write_acl = list(ki_in.write_acl_groups) if ki_in.write_acl_groups is not None else list(skill.write_acl_groups)
            body = ki_in.body_markdown.replace("\r\n", "\n").strip()
            ki = KnowledgeItem(
                item_id=item_id,
                knowledge_kind=ki_in.knowledge_kind,
                display_name=ki_in.display_name,
                slug=slug,
                source_path=f"knowledge/{ki_in.knowledge_kind}/{slug}.md",
                body_markdown=body,
                wall_side=wall,
                read_acl_groups=read_acl,
                write_acl_groups=write_acl,
                topics=list(ki_in.topics),
                related_entities=list(ki_in.related_entities),
                metadata={
                    **ki_in.metadata,
                    "pushed_by_skill": skill.slug,
                    **({"run_id": payload.run_id} if payload.run_id else {}),
                },
                content_sha256=lf_sha256_text(body),
            )
            change_items.append(
                ChangeItemInput(
                    record_type="knowledge_item",
                    op="upsert",
                    record_id=ki.item_id,
                    payload=ki.model_dump(mode="json"),
                )
            )
            affected_targets.append(("knowledge_item", ki.item_id, ki.wall_side, list(ki.read_acl_groups)))

        vc = self.versions
        if vc is None:
            raise ValidationError("Version control service is required for governed skill push")

        cs: ChangeSet = await vc.propose(
            title=payload.title or f"Skill push from {skill.slug} ({len(change_items)} item(s))",
            reason=payload.rationale or f"Pushed by skill:{skill.slug}",
            items=change_items,
            principal=eff,
            source=source,
            agent_id=payload.agent_id or f"skill:{skill.slug}",
            run_id=payload.run_id,
        )

        notified_skills: list[str] = []
        if cs.status == "merged":
            for idx, (ttype, tid, wall, acl) in enumerate(affected_targets):
                affected = await self.notify_for_target_change(
                    target_type=ttype,
                    target_id=tid,
                    change_kind="claim_written" if ttype == "entity" else "knowledge_item_updated",
                    summary=cs.title,
                    wall_side=wall,
                    read_acl_groups=acl,
                    mutation_id=f"{cs.change_id}:{idx}:{ttype}:{tid}",
                )
                for sk_slug in affected:
                    if sk_slug not in notified_skills:
                        notified_skills.append(sk_slug)
        elif cs.status == "proposed":
            # Fail-closed envelope ACL: if any pushed item is private_side, mark proposal envelope private_side
            priv_targets = [(w, a) for _, _, w, a in affected_targets if w == WallSide.private_side]
            if priv_targets:
                env_wall = WallSide.private_side
                env_acl = sorted({g for _, a in priv_targets for g in a}) or ["mnpi-restricted"]
            else:
                env_wall = skill.wall_side
                env_acl = sorted({g for _, _, _, a in affected_targets for g in a}) or list(skill.read_acl_groups)
            await self.emit_proposal_created(
                cs,
                skill_id=skill.slug,
                scope_summary={
                    "skill_id": skill.slug,
                    "item_count": len(cs.items),
                    "wall_side": env_wall.value,
                    "within_skill_wall": env_wall == skill.wall_side,
                },
                wall_side=env_wall,
                read_acl_groups=env_acl,
            )

        epochs = await self.store.get_epochs()
        return {
            "skill_id": skill.slug,
            "status": cs.status,
            "pending_approval": cs.status == "proposed",
            "change_id": cs.change_id,
            "approval": cs.approval,
            "rule_ids": list(cs.rule_ids),
            "approvers": list(cs.approvers),
            "item_count": len(cs.items),
            "notified_skills": notified_skills,
            "data_epoch": epochs.data_epoch,
            "policy_epoch": epochs.policy_epoch,
        }

    # ------------------------------------------------------------------
    # Pub/Sub Change Tracking, SEP-3415 Canonical Events & MCP Hooks
    # ------------------------------------------------------------------

    async def affected_skills_for_target(
        self,
        *,
        target_type: str,
        target_id: str,
        topic_slugs: list[str] | None = None,
    ) -> list[str]:
        """Return deduplicated skill slugs subscribed to the given target."""
        norm_tid = (target_id or "").strip().lower()
        affected: set[str] = set()

        # Resolve entity canonical_key & entity_id aliases if target is an entity
        candidate_ids = {norm_tid}
        if target_type in ("entity", "wiki_page") and hasattr(self.store, "get_entity_raw"):
            ent = await self.store.get_entity_raw(target_id)
            if ent is not None:
                candidate_ids.add(ent.entity_id.lower())
                candidate_ids.add(ent.canonical_key.lower())

        all_subs: list[SkillSubscription] = await self.store.list_skill_subscriptions(
            principal=None, active_only=True
        )
        topic_set = {s.strip().lower() for s in (topic_slugs or []) if s}
        for sub in all_subs:
            sub_tid = sub.target_id.strip().lower()
            if sub.target_type == target_type and sub_tid in candidate_ids:
                affected.add(sub.skill_id)
            elif target_type == "entity" and sub.target_type == "wiki_page" and sub_tid in candidate_ids:
                affected.add(sub.skill_id)
            elif target_type == "entity" and sub.target_type == "claim_slice" and (
                sub_tid == "*" or sub_tid in candidate_ids
            ):
                affected.add(sub.skill_id)
            elif sub.target_type == "topic" and (
                (target_type == "topic" and sub_tid in candidate_ids)
                or (sub_tid in topic_set)
            ):
                affected.add(sub.skill_id)

        # Also check legacy SkillBindings for entity changes
        if target_type == "entity":
            bindings = await self.store.list_skill_bindings()
            for b in bindings:
                if not b.active:
                    continue
                if b.target_entity_id.lower() in candidate_ids:
                    affected.add(normalize_skill_slug(b.skill_entity_id))

        # If a skill_procedure knowledge item itself changed, include that skill
        if target_type == "knowledge_item" and norm_tid.startswith("kf:skill-"):
            affected.add(normalize_skill_slug(norm_tid))

        return sorted(affected)

    async def notify_skill_change(
        self,
        *,
        skill_ids: list[str],
        change_kind: str,
        target_type: str,
        target_id: str,
        summary: str = "",
        wall_side: WallSide = WallSide.public_side,
        read_acl_groups: list[str] | None = None,
        resources_list_changed: bool = False,
        mutation_id: str | None = None,
    ) -> list[LakeEventEnvelope]:
        """Persist pointer-only `lake.skill_context.changed` events and fire MCP/SSE hooks.

        Uses one deterministic upstream `event_id` per mutation across all affected skills
        (matching SEP-3415 deduplication semantics) and keeps ACL metadata strictly on the
        server-side `LakeEventEnvelope` (never on wire payloads).
        """
        del summary  # Deliberately omitted from wire payloads (SEP-3415 untrusted-input / MNPI guardrail)
        epochs = await self.store.get_epochs()
        acl = list(read_acl_groups) if read_acl_groups is not None else ["firm-all"]
        emitted: list[LakeEventEnvelope] = []
        uris_to_notify: list[str] = []

        upstream_event_id = make_event_id(
            "skill_context",
            mutation_id or f"{change_kind}:{target_type}:{target_id}:ep{epochs.data_epoch}",
        )

        for sk in sorted({normalize_skill_slug(s) for s in skill_ids if s}):
            uris = [
                f"context://skills/{sk}/context",
                f"skill://{sk}/SKILL.md",
            ]
            payload = SkillContextChangedPayload(
                skill_id=sk,
                change_kind=change_kind,
                target_type=target_type,
                target_id=target_id,
                data_epoch=epochs.data_epoch,
                resource_uris=uris,
            ).model_dump(mode="json")
            env = LakeEventEnvelope(
                event_id=upstream_event_id,
                name=EVENT_SKILL_CONTEXT_CHANGED,
                data_epoch=epochs.data_epoch,
                payload=payload,
                wall_side=wall_side,
                read_acl_groups=acl,
            )
            stored = await self._append_and_dispatch_event(env)
            emitted.append(stored)
            uris_to_notify.extend(uris)

        if uris_to_notify or resources_list_changed:
            dedup_uris = list(dict.fromkeys(uris_to_notify))
            for hook in list(self._notify_hooks):
                try:
                    res = hook(dedup_uris, resources_list_changed)
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    continue
        return emitted

    async def notify_for_target_change(
        self,
        *,
        target_type: str,
        target_id: str,
        change_kind: str,
        summary: str = "",
        wall_side: WallSide = WallSide.public_side,
        read_acl_groups: list[str] | None = None,
        topic_slugs: list[str] | None = None,
        resources_list_changed: bool = False,
        mutation_id: str | None = None,
    ) -> list[str]:
        """Compute affected subscribed skills for a mutated record and emit notifications."""
        affected = await self.affected_skills_for_target(
            target_type=target_type,
            target_id=target_id,
            topic_slugs=topic_slugs,
        )
        if affected or resources_list_changed:
            await self.notify_skill_change(
                skill_ids=affected,
                change_kind=change_kind,
                target_type=target_type,
                target_id=target_id,
                summary=summary,
                wall_side=wall_side,
                read_acl_groups=read_acl_groups,
                resources_list_changed=resources_list_changed,
                mutation_id=mutation_id,
            )
        return affected

    async def emit_proposal_created(
        self,
        cs: ChangeSet,
        *,
        skill_id: str | None = None,
        scope_summary: dict[str, Any] | None = None,
        wall_side: WallSide = WallSide.public_side,
        read_acl_groups: list[str] | None = None,
    ) -> LakeEventEnvelope:
        """Persist a pointer-only `lake.proposal.created` event for stewards and approval agents."""
        epochs = await self.store.get_epochs()
        record_types = sorted({it.record_type for it in cs.items})
        # Bound scope_summary strictly to non-MNPI structural policy flags
        safe_scope = {
            k: v
            for k, v in (scope_summary or {}).items()
            if k
            in {
                "skill_id",
                "subscription_id",
                "op",
                "target_type",
                "target_id",
                "wall_side",
                "pin_mode",
                "channel",
                "section_ids",
                "predicates",
                "within_skill_wall",
                "item_count",
            }
        }
        payload = ProposalCreatedPayload(
            change_id=cs.change_id,
            source=cs.source,
            record_types=record_types,
            skill_id=normalize_skill_slug(skill_id) if skill_id else None,
            approvers=list(cs.approvers),
            rule_ids=list(cs.rule_ids),
            scope_summary=safe_scope,
            data_epoch=epochs.data_epoch,
        ).model_dump(mode="json")
        env = LakeEventEnvelope(
            event_id=make_event_id("proposal", cs.change_id),
            name=EVENT_PROPOSAL_CREATED,
            data_epoch=epochs.data_epoch,
            payload=payload,
            wall_side=wall_side,
            read_acl_groups=list(read_acl_groups) if read_acl_groups is not None else ["firm-all"],
        )
        return await self._append_and_dispatch_event(env)

    async def emit_conflict_opened(
        self,
        *,
        conflict_set_id: str,
        entity_key: str,
        predicate: str,
        claim_count: int = 2,
        wall_side: WallSide = WallSide.public_side,
        read_acl_groups: list[str] | None = None,
    ) -> LakeEventEnvelope:
        """Persist a pointer-only `lake.conflict.opened` event when competing claims collide."""
        epochs = await self.store.get_epochs()
        affected_skills = await self.affected_skills_for_target(
            target_type="entity",
            target_id=entity_key,
        )
        payload = ConflictOpenedPayload(
            conflict_set_id=conflict_set_id,
            entity_key=entity_key,
            predicate=predicate,
            claim_count=max(2, int(claim_count)),
            affected_skills=affected_skills,
            data_epoch=epochs.data_epoch,
        ).model_dump(mode="json")
        env = LakeEventEnvelope(
            event_id=make_event_id("conflict", conflict_set_id),
            name=EVENT_CONFLICT_OPENED,
            data_epoch=epochs.data_epoch,
            payload=payload,
            wall_side=wall_side,
            read_acl_groups=list(read_acl_groups) if read_acl_groups is not None else ["firm-all"],
        )
        return await self._append_and_dispatch_event(env)

    async def poll_events(
        self,
        event_name: str,
        principal: Principal,
        *,
        arguments: dict[str, Any] | None = None,
        cursor: str | int | None = None,
        since_epoch: int | None = None,
        limit: int = 100,
    ) -> EventPollResult:
        """SEP-3415-aligned `events/poll` query with strict per-event `PolicyPort` filtering."""
        eff = await self._check_active_principal(principal)
        try:
            validated_args = validate_subscription_args(event_name, arguments)
            since_seq = parse_cursor(cursor)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        # Over-fetch slightly so ACL & argument filtering still fills up to `limit`
        fetch_limit = min(max(limit * 4, 200), 2000)
        envelopes, latest_seq, truncated = self.event_log.query_since(
            name=event_name,
            since_seq=since_seq,
            since_epoch=since_epoch,
            limit=fetch_limit,
        )

        occurrences = []
        last_returned_seq = since_seq or 0
        for env in envelopes:
            if env.owner_user_id and env.owner_user_id != eff.user_id:
                continue
            if not self.policy.can_read_record(
                eff, wall_side=env.wall_side, read_acl_groups=env.read_acl_groups
            ):
                continue
            if not matches_subscription_args(event_name, env.payload, validated_args):
                continue
            occurrences.append(env.to_wire_occurrence())
            last_returned_seq = max(last_returned_seq, env.seq)
            if len(occurrences) >= limit:
                break

        epochs = await self.store.get_epochs()
        # Advance cursor to latest_seq when we drained the log, or to last_returned_seq if paginated
        out_seq = last_returned_seq if len(occurrences) >= limit else latest_seq
        next_poll_ms = 500 if len(occurrences) >= limit else 5000
        return EventPollResult(
            events=occurrences,
            cursor=format_cursor(out_seq, epoch=epochs.data_epoch),
            truncated=truncated,
            nextPollMs=next_poll_ms,
            count=len(occurrences),
        )

    def list_skill_changes(
        self,
        skill_id: str,
        principal: Principal,
        *,
        since_epoch: int | None = None,
        since_cursor: str | int | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """ACL-filtered, SEP-3415-aligned cursor/epoch change feed for stateless skill polling."""
        norm = normalize_skill_slug(skill_id)
        try:
            since_seq = parse_cursor(since_cursor)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        fetch_limit = min(max(limit * 4, 200), 2000)
        envelopes, latest_seq, truncated = self.event_log.query_since(
            name=EVENT_SKILL_CONTEXT_CHANGED,
            since_seq=since_seq,
            since_epoch=since_epoch,
            limit=fetch_limit,
        )

        events: list[dict[str, Any]] = []
        last_epoch = 0
        last_returned_seq = since_seq or 0
        for env in envelopes:
            last_epoch = max(last_epoch, env.data_epoch)
            if str(env.payload.get("skill_id") or "").lower() != norm:
                continue
            if not self.policy.can_read_record(
                principal, wall_side=env.wall_side, read_acl_groups=env.read_acl_groups
            ):
                continue
            occ = env.to_wire_occurrence()
            # Pointer-only fields (zero wall_side, zero read_acl_groups, zero untrusted summary)
            events.append(
                {
                    "eventId": occ.eventId,
                    "event_id": occ.eventId,
                    "name": occ.name,
                    "cursor": occ.cursor,
                    "timestamp": occ.timestamp,
                    "data": occ.data,
                    **occ.data,
                }
            )
            last_returned_seq = max(last_returned_seq, env.seq)
            if len(events) >= limit:
                break

        out_seq = last_returned_seq if len(events) >= limit else latest_seq
        next_poll_ms = 500 if len(events) >= limit else 5000
        return {
            "skill_id": norm,
            "cursor": format_cursor(out_seq, epoch=last_epoch),
            "truncated": truncated,
            "next_poll_ms": next_poll_ms,
            "events": events,
            "count": len(events),
        }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _dump_claim_safe(claim: Claim) -> dict[str, Any]:
    data = claim.model_dump(mode="json")
    if claim.provenance.evidence_uri:
        data["provenance"]["evidence_uri"] = sanitize_uri_secrets(claim.provenance.evidence_uri)
    return data


def _filter_claims_by_facets(claims: list[Claim], facets: dict[str, Any] | None) -> list[Claim]:
    if not facets:
        return claims
    out: list[Claim] = []
    for c in claims:
        if facets.get("domain_nature") and c.facets.domain_nature != facets["domain_nature"]:
            continue
        if facets.get("modality") and c.facets.modality != facets["modality"]:
            continue
        if facets.get("epistemic_temporal") and c.facets.epistemic_temporal != facets["epistemic_temporal"]:
            continue
        if facets.get("actual_stage") and c.facets.actual_stage != facets["actual_stage"]:
            continue
        if facets.get("periodicity") and c.facets.periodicity != facets["periodicity"]:
            continue
        if facets.get("epistemic_statuses") and c.epistemic_status not in facets["epistemic_statuses"]:
            continue
        out.append(c)
    return out


def _render_entity_subscription_markdown(
    sub: SkillSubscription,
    entity: Entity,
    claims: list[Claim],
    conflicts: list[Any],
) -> str:
    lines = [
        f"# {sub.label or entity.display_name} (`{entity.canonical_key}`)",
        "",
        f"- **Type:** `{entity.entity_type}` | **Wall:** `{entity.wall_side.value}` | **Status:** `{entity.status}`",
    ]
    if sub.context_purpose:
        lines.append(f"- **Context Purpose:** `{sub.context_purpose}`")
    if entity.description:
        lines.extend(["", entity.description])

    facts = sorted(
        (c for c in claims if c.channel == "fact"),
        key=lambda c: (c.predicate, c.claim_id),
    )
    directives = sorted(
        (c for c in claims if c.channel == "directive"),
        key=lambda c: (not c.is_mandatory, c.predicate, c.claim_id),
    )
    if facts:
        lines.extend(["", "## Active Facts"])
        for c in facts:
            ev = (
                f" — *{c.evidence_redaction_label}*"
                if c.evidence_redacted
                else f" — `{c.provenance.source_system}`"
            )
            lines.append(
                f"- `{c.claim_id}` **{c.predicate}** ({c.context_purpose}, {c.epistemic_status}): `{c.object_value}`{ev}"
            )
    if directives:
        lines.extend(["", "## Directives"])
        for c in directives:
            mand = " [MANDATORY]" if c.is_mandatory else ""
            lines.append(f"- `{c.claim_id}` **{c.predicate}**{mand}: {c.object_value}")
    if conflicts:
        lines.extend(["", "## Open Conflicts"])
        for cf in sorted(conflicts, key=lambda x: x.conflict_set_id):
            lines.append(
                f"- `{cf.conflict_set_id}` `{cf.predicate}` ({len(cf.claim_ids)} competing claims)"
            )
    return "\n".join(lines).strip() + "\n"
