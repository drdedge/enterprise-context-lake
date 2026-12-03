"""Change sets: propose, approve, merge, revert; releases and channels; barrier-filtered history.

The information barrier is enforced here, in the application layer, on every version, diff and change
set (SQL Server row-level security is not assumed; see ADR-007).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Callable

from pydantic import ValidationError as PydanticValidationError

from context_core.exceptions import (
    AuthorizationError,
    NotFoundError,
    OptimisticConcurrencyError,
    PendingApprovalError,
    ValidationError,
)
from context_core.models import (
    Claim,
    ClaimCreateInput,
    ClaimUpdateInput,
    Entity,
    KnowledgeItem,
    MemoryUpsertInput,
    Principal,
    SkillSubscription,
    Topic,
    TopicPatchInput,
    WallSide,
    WatchlistUpdateInput,
)
from context_core.builtin_skills import (
    collect_store_skill_identities,
    load_builtin_skill_items,
)
from context_core.policy import PolicyEngine, wall_allows
from context_core.vocabulary import VocabTerm, normalize_term_key, term_id_for, validate_term_change
from context_core.versioning import (
    CHANNEL_NAMES,
    TEXT_FIELD,
    ActiveChange,
    Approval,
    ChangeItem,
    ChangeItemInput,
    ChangeSet,
    ChannelMove,
    ItemFacts,
    Release,
    RuleSet,
    VersionRecord,
    active_change,
    approver_kinds_covered,
    approvals_satisfied,
    can_view_history,
    can_view_version,
    claim_slot_id,
    combine_decisions,
    current_attribution,
    field_changes,
    load_rules,
    match_rule,
    record_label,
    redline_text,
    sanitize_payload,
    ts,
    wall_value,
)

PRIVILEGED_STATUSES = {"approved_fact"}
_PRIVILEGED_STEWARD_GROUPS = frozenset({"fund-stewards", "compliance-oversight"})


def _principal_snapshot(p: Principal) -> dict[str, Any]:
    return p.model_dump(mode="json")


def _principal_from(snapshot: dict[str, Any] | None) -> Principal | None:
    return Principal.model_validate(snapshot) if snapshot else None


class ChangeSetService:
    """Application service behind the /api/v1 change-set, history and release endpoints."""

    def __init__(
        self,
        *,
        get_store: Callable[[], Any],
        ledger: Any,
        policy: PolicyEngine,
        rules: RuleSet | None = None,
    ) -> None:
        self._get_store = get_store
        self.ledger = ledger
        self.policy = policy
        self.rules = rules or load_rules()
        self._merge_lock = asyncio.Lock()

    @property
    def store(self) -> Any:
        return self._get_store()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _resolve_subscription_skill_acl(
        self,
        after: dict[str, Any] | None,
        author: Principal,
    ) -> tuple[WallSide, list[str], list[str]] | None:
        """Resolve store-authoritative (wall_side, read_acl, write_acl) for a skill_subscription's skill_id.

        Raises uniform ``NotFoundError`` when the skill does not exist or is unreadable by ``author``
        (ADR-003 zero existence leakage).
        """
        if not after:
            return None
        raw_skill_id = str(after.get("skill_id") or "").strip().lower()
        if raw_skill_id.startswith("skill:"):
            raw_skill_id = raw_skill_id.removeprefix("skill:")
        if not raw_skill_id:
            raise ValidationError("skill_subscription requires skill_id")
        if not hasattr(self.store, "list_knowledge_items") and not hasattr(
            self.store, "get_entity_raw"
        ):
            return None

        matched_ki = None
        if hasattr(self.store, "list_knowledge_items"):
            items = await self.store.list_knowledge_items(principal=author)
            matched_ki = next(
                (
                    k
                    for k in items
                    if k.knowledge_kind == "skill_procedure"
                    and (
                        k.slug.lower() == raw_skill_id
                        or k.item_id.lower() == f"kf:skill-{raw_skill_id}"
                        or k.item_id.lower() == raw_skill_id
                    )
                ),
                None,
            )

        matched_ent = None
        if hasattr(self.store, "get_entity_raw"):
            ent = await self.store.get_entity_raw(f"skill:{raw_skill_id}")
            if ent is not None and self.policy.can_read_entity(author, ent):
                matched_ent = ent

        if matched_ki is None and matched_ent is None:
            store_ids, store_slugs = await collect_store_skill_identities(self.store)
            for item in load_builtin_skill_items():
                slug_low = item.slug.strip().lower()
                if slug_low != raw_skill_id and item.item_id.lower() != raw_skill_id:
                    continue
                if item.item_id.lower() in store_ids or slug_low in store_slugs:
                    continue
                if self.policy.can_read_record(
                    author,
                    wall_side=item.wall_side,
                    read_acl_groups=item.read_acl_groups,
                ):
                    matched_ki = item
                    break

        if matched_ki is None and matched_ent is None:
            raise NotFoundError(f"Skill not found: {raw_skill_id}")

        if matched_ki is not None and matched_ent is not None:
            skill_wall = (
                matched_ent.wall_side
                if wall_allows(matched_ent.wall_side, matched_ki.wall_side)
                else matched_ki.wall_side
            )
            skill_read = list(matched_ki.read_acl_groups)
            skill_write = sorted(
                {
                    str(g).strip()
                    for g in [*(matched_ki.write_acl_groups or []), *(matched_ent.write_acl_groups or [])]
                    if str(g).strip()
                }
            )
            return skill_wall, skill_read, skill_write
        if matched_ki is not None:
            return (
                matched_ki.wall_side,
                list(matched_ki.read_acl_groups),
                [str(g).strip() for g in (matched_ki.write_acl_groups or []) if str(g).strip()],
            )
        assert matched_ent is not None
        return (
            matched_ent.wall_side,
            list(matched_ent.read_acl_groups),
            [str(g).strip() for g in (matched_ent.write_acl_groups or []) if str(g).strip()],
        )

    async def _resolve_subscription_target_acl(
        self,
        after: dict[str, Any] | None,
        author: Principal,
    ) -> tuple[WallSide, list[str], list[str]] | None:
        """Resolve store-authoritative (wall_side, read_acl, write_acl) for a skill_subscription target.

        Never trusts caller-supplied ACL fields and raises uniform ``NotFoundError`` when a
        referenced target does not exist or is unreadable by ``author`` (ADR-003 zero existence leakage).
        """
        if not after:
            return None
        target_type = str(after.get("target_type") or "").strip().lower()
        target_id = str(after.get("target_id") or "").strip()
        if not target_type or not target_id:
            return None
        if target_type in ("entity", "wiki_page"):
            if not hasattr(self.store, "get_entity_raw"):
                return None
            ent = await self.store.get_entity_raw(target_id)
            if ent is None or not self.policy.can_read_entity(author, ent):
                raise NotFoundError(f"Subscription target not found: {target_id}")
            return (
                ent.wall_side,
                list(ent.read_acl_groups),
                [str(g).strip() for g in (ent.write_acl_groups or []) if str(g).strip()],
            )
        if target_type == "knowledge_item":
            if not hasattr(self.store, "list_knowledge_items"):
                return None
            items = await self.store.list_knowledge_items(principal=author)
            matched = next(
                (
                    k
                    for k in items
                    if k.item_id.lower() == target_id.lower() or k.slug.lower() == target_id.lower()
                ),
                None,
            )
            if matched is None:
                store_ids, store_slugs = await collect_store_skill_identities(self.store)
                for item in load_builtin_skill_items():
                    if (
                        item.item_id.lower() != target_id.lower()
                        and item.slug.lower() != target_id.lower()
                    ):
                        continue
                    if (
                        item.item_id.lower() in store_ids
                        or item.slug.strip().lower() in store_slugs
                    ):
                        continue
                    if self.policy.can_read_record(
                        author,
                        wall_side=item.wall_side,
                        read_acl_groups=item.read_acl_groups,
                    ):
                        matched = item
                        break
            if matched is None:
                raise NotFoundError(f"Subscription target not found: {target_id}")
            return (
                matched.wall_side,
                list(matched.read_acl_groups),
                [str(g).strip() for g in (matched.write_acl_groups or []) if str(g).strip()],
            )
        if target_type == "topic":
            if not hasattr(self.store, "list_topics"):
                return None
            topics = await self.store.list_topics(principal=author)
            matched_t = next(
                (
                    t
                    for t in topics
                    if t.slug.lower() == target_id.lower() or t.topic_id.lower() == target_id.lower()
                ),
                None,
            )
            if matched_t is None:
                raise NotFoundError(f"Subscription target not found: {target_id}")
            owner = str(matched_t.owner_group).strip() if matched_t.owner_group else ""
            return (WallSide.public_side, ["firm-all"], [owner] if owner else [])
        if target_type == "claim":
            if not hasattr(self.store, "get_claim_raw"):
                return None
            clm = await self.store.get_claim_raw(target_id)
            if clm is None or not self.policy.can_read_claim(author, clm):
                raise NotFoundError(f"Subscription target not found: {target_id}")
            return (
                clm.acl.wall_side,
                list(clm.acl.read_acl_groups),
                [str(g).strip() for g in (clm.acl.write_acl_groups or []) if str(g).strip()],
            )
        if target_type == "claim_slice":
            if target_id != "*" and hasattr(self.store, "get_entity_raw"):
                ent = await self.store.get_entity_raw(target_id)
                if ent is None or not self.policy.can_read_entity(author, ent):
                    raise NotFoundError(f"Subscription target not found: {target_id}")
                return (
                    ent.wall_side,
                    list(ent.read_acl_groups),
                    [str(g).strip() for g in (ent.write_acl_groups or []) if str(g).strip()],
                )
            return None
        return None

    async def _steward_groups(
        self,
        record_type: str,
        after: dict[str, Any] | None,
        before: dict[str, Any] | None,
        *,
        author: Principal | None = None,
    ) -> list[str]:
        if record_type in ("entity", "knowledge_item", "skill_subscription"):
            if before is not None:
                # Existing records: steward eligibility is derived STRICTLY from `before`
                # so callers can never inject their own group into `after` to self-escalate.
                groups = {
                    str(g).strip()
                    for g in (before.get("write_acl_groups") or [])
                    if str(g).strip()
                }
                return sorted(groups) or ["fund-stewards"]
            if author is not None and self._is_human_steward(author):
                groups = {
                    str(g).strip()
                    for g in ((after or {}).get("write_acl_groups") or [])
                    if str(g).strip()
                }
                return sorted(groups) or ["fund-stewards"]
            if record_type == "skill_subscription" and author is not None:
                resolved_target = await self._resolve_subscription_target_acl(after, author)
                target_write = resolved_target[2] if resolved_target is not None else None
                if target_write:
                    return sorted(set(target_write) | {"fund-stewards"})
                return ["fund-stewards"]
            after_groups = {
                str(g).strip()
                for g in ((after or {}).get("write_acl_groups") or [])
                if str(g).strip()
            }
            return sorted(after_groups & _PRIVILEGED_STEWARD_GROUPS) or ["fund-stewards"]
        if record_type in ("topic", "vocab_term"):
            if before is not None:
                owner = str(before.get("owner_group") or "").strip()
                return [owner] if owner else ["fund-stewards"]
            owner = str((after or {}).get("owner_group") or "").strip()
            if author is not None and self._is_human_steward(author):
                return [owner] if owner else ["fund-stewards"]
            return [owner] if owner in _PRIVILEGED_STEWARD_GROUPS else ["fund-stewards"]
        if record_type == "claim":
            rec = after or before or {}
            subject = rec.get("subject_id")
            ent = await self.store.get_entity_raw(subject) if subject and hasattr(self.store, "get_entity_raw") else None
            return list(ent.write_acl_groups) if ent is not None else ["fund-stewards"]
        return []

    def _visible(self, principal: Principal, v: VersionRecord | None, current: VersionRecord | None) -> bool:
        if v is None:
            return can_view_version(self.policy, principal, current)
        return can_view_history(self.policy, principal, v, current)

    def _item_visible(self, principal: Principal, item: ChangeItem) -> bool:
        if principal.revoked:
            return False
        if item.owner_user_id is not None:
            return item.owner_user_id == principal.user_id
        for payload, wall, acl in (
            (item.before, item.wall_side_before, None),
            (item.after, item.wall_side_after, item.read_acl_after),
        ):
            if payload is None:
                continue
            if item.record_type == "claim":
                if not self.policy.can_read_claim(principal, Claim.model_validate(payload)):
                    return False
                continue
            groups = acl if acl is not None and payload is item.after else payload.get("read_acl_groups")
            if wall is not None and not wall_allows(principal.wall_side, wall):
                return False
            if groups is not None and not self.policy.can_read_record(
                principal, wall_side=wall or "public_side", read_acl_groups=groups
            ):
                return False
        if item.record_id:
            current = self.ledger.latest_version(item.record_type, item.record_id)
            if current is not None and not can_view_version(self.policy, principal, current):
                return False
        return True

    def can_view_change_set(self, principal: Principal, cs: ChangeSet) -> bool:
        if principal.revoked:
            return False
        if cs.items:
            return all(self._item_visible(principal, i) for i in cs.items)
        versions = self.ledger.versions_for_change(cs.change_id)
        return all(
            can_view_history(self.policy, principal, v, self.ledger.latest_version(v.record_type, v.record_id))
            for v in versions
        )

    def _redact_change_set(self, principal: Principal, cs: ChangeSet) -> dict[str, Any]:
        """Serialize a change set for a viewer: drop the principal snapshot, sanitize claim evidence."""
        body = cs.model_dump(mode="json", exclude={"author"})
        for item in body["items"]:
            for key in ("before", "after"):
                payload = item.get(key)
                if payload and item["record_type"] == "claim":
                    clean = self.policy.sanitize_claim_for_principal(principal, Claim.model_validate(payload))
                    item[key] = clean.model_dump(mode="json") if clean is not None else None
            item["changes"] = field_changes(item.get("before"), item.get("after"))
            text_field = TEXT_FIELD.get(item["record_type"])
            if text_field:
                item["redline"] = redline_text(
                    (item.get("before") or {}).get(text_field), (item.get("after") or {}).get(text_field)
                )
        body["can_approve"] = False
        return body

    # ------------------------------------------------------------------
    # Preparing items (before image, preview of after image, facts for rules)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_human_steward(author: Principal) -> bool:
        return bool(
            not author.revoked
            and author.actor_mode != "service"
            and (
                author.groups.intersection({"fund-stewards", "compliance-oversight"})
                or author.roles.intersection({"fund_steward", "compliance_reviewer", "managing_director"})
            )
        )

    @staticmethod
    def _is_internal_curator(author: Principal) -> bool:
        return bool(
            not author.revoked
            and author.actor_mode == "service"
            and author.user_id
            in (
                "agent:curator:public_side",
                "agent:curator:private_side",
                "agent:curator:above_the_wall",
            )
            and "curator_agent" in author.roles
        )

    @classmethod
    def _enforce_owner_group(
        cls,
        *,
        rt: str,
        author: Principal,
        after: dict[str, Any],
        before_payload: dict[str, Any] | None,
    ) -> None:
        owner_after = str(after.get("owner_group") or "").strip()
        if not owner_after:
            raise ValidationError(f"{rt} owner_group cannot be empty")
        if cls._is_human_steward(author) or cls._is_internal_curator(author):
            return
        if before_payload is not None:
            before_owner = str(before_payload.get("owner_group") or "").strip()
            if before_owner:
                if owner_after != before_owner:
                    raise AuthorizationError(
                        f"Information barrier: non-stewards cannot modify owner_group on {rt}"
                    )
            elif owner_after not in _PRIVILEGED_STEWARD_GROUPS:
                raise AuthorizationError(
                    f"Information barrier: non-stewards cannot assign non-steward owner_group on {rt}"
                )
        elif owner_after not in _PRIVILEGED_STEWARD_GROUPS:
            raise AuthorizationError(
                f"Information barrier: non-stewards cannot assign non-steward owner_group on new {rt}"
            )

    @classmethod
    def _enforce_upsert_acl(
        cls,
        *,
        rt: str,
        author: Principal,
        after: dict[str, Any],
        before_payload: dict[str, Any] | None,
        target_write_acl: list[str] | None = None,
        allow_trusted_write_acl: bool = False,
    ) -> None:
        wall_after_str = wall_value(after.get("wall_side"))
        read_after = [str(g).strip() for g in (after.get("read_acl_groups") or []) if str(g).strip()]
        if not read_after:
            raise ValidationError(f"{rt} read_acl_groups cannot be empty")
        write_after = [str(g).strip() for g in (after.get("write_acl_groups") or []) if str(g).strip()]
        if not write_after:
            raise ValidationError(f"{rt} write_acl_groups cannot be empty")
        if wall_after_str != WallSide.public_side.value and any(
            g.lower() == "firm-all" for g in read_after
        ):
            raise AuthorizationError(
                f"Information barrier: cannot assign firm-all read_acl_groups on non-public {rt}"
            )
        if cls._is_human_steward(author):
            return
        is_internal_curator = cls._is_internal_curator(author)
        if before_payload is not None:
            before_wall_str = wall_value(before_payload.get("wall_side"))
            before_read = [
                str(g).strip()
                for g in (before_payload.get("read_acl_groups") or [])
                if str(g).strip()
            ]
            if before_wall_str and not wall_allows(wall_after_str, before_wall_str):
                raise AuthorizationError(
                    f"Information barrier: non-stewards cannot downgrade wall_side on {rt}"
                )
            before_has_firm_all = any(g.lower() == "firm-all" for g in before_read)
            if not before_has_firm_all and not set(read_after).issubset(set(before_read)):
                raise AuthorizationError(
                    f"Information barrier: non-stewards cannot broaden read_acl_groups on {rt}"
                )
            required_oversight = set(before_read).intersection(_PRIVILEGED_STEWARD_GROUPS)
            if required_oversight and not required_oversight.issubset(set(read_after)):
                raise AuthorizationError(
                    f"Information barrier: non-stewards cannot remove compliance-oversight or fund-stewards from {rt} read_acl_groups"
                )
            if before_has_firm_all and wall_after_str != WallSide.public_side.value:
                allowed = set(author.groups) | _PRIVILEGED_STEWARD_GROUPS
                if not set(read_after).issubset(allowed):
                    raise AuthorizationError(
                        f"Information barrier: non-stewards cannot inject unheld groups into restricted {rt} read_acl_groups"
                    )
            if not is_internal_curator:
                before_write = [
                    str(g).strip()
                    for g in (before_payload.get("write_acl_groups") or [])
                    if str(g).strip()
                ]
                if before_write:
                    if set(write_after) != set(before_write):
                        raise AuthorizationError(
                            f"Information barrier: non-stewards cannot modify write_acl_groups on {rt}"
                        )
                elif not set(write_after).issubset(_PRIVILEGED_STEWARD_GROUPS):
                    raise AuthorizationError(
                        f"Information barrier: non-stewards cannot assign non-steward write_acl_groups on {rt}"
                    )
        else:
            if wall_after_str != WallSide.public_side.value and not is_internal_curator:
                allowed = set(author.groups) | _PRIVILEGED_STEWARD_GROUPS
                if not set(read_after).issubset(allowed):
                    raise AuthorizationError(
                        f"Information barrier: non-stewards cannot inject unheld groups into restricted {rt} read_acl_groups"
                    )
            if not is_internal_curator:
                if rt == "skill_subscription":
                    allowed_write = set(target_write_acl or []) | _PRIVILEGED_STEWARD_GROUPS
                    required_write = set(target_write_acl or []).intersection(
                        _PRIVILEGED_STEWARD_GROUPS
                    )
                    if not set(write_after).issubset(allowed_write):
                        raise AuthorizationError(
                            "Information barrier: non-stewards cannot assign unauthorized write_acl_groups on skill_subscription"
                        )
                    if required_write and not required_write.issubset(set(write_after)):
                        raise AuthorizationError(
                            "Information barrier: non-stewards cannot remove steward or oversight groups from skill_subscription write_acl_groups"
                        )
                elif not allow_trusted_write_acl and not set(write_after).issubset(
                    _PRIVILEGED_STEWARD_GROUPS
                ):
                    raise AuthorizationError(
                        f"Information barrier: non-stewards cannot assign non-steward write_acl_groups on new {rt}"
                    )

    async def _prepare_item(
        self,
        seq: int,
        raw: ChangeItemInput,
        author: Principal,
        *,
        allow_trusted_write_acl: bool = False,
    ) -> ChangeItem:
        rt, op = raw.record_type, raw.op
        payload = dict(raw.payload)
        record_id = raw.record_id
        before_v: VersionRecord | None = None
        after: dict[str, Any] | None
        owner: str | None = None

        try:
            if rt == "claim":
                if op == "claim_create":
                    inp = ClaimCreateInput.model_validate(payload)
                    subject = inp.subject_id or inp.subject_canonical_key or ""
                    ent = await self.store.get_entity_raw(subject) if hasattr(self.store, "get_entity_raw") else None
                    if ent is None or not self.policy.can_read_entity(author, ent):
                        raise NotFoundError(f"Subject entity not found: {subject}")
                    # Enforce fail-closed wall_side and read_acl_groups inheritance from subject entity
                    acl = (inp.acl or Claim.model_fields["acl"].default_factory()).model_copy(deep=True)  # type: ignore[misc]
                    if inp.wall_side is not None and not wall_allows(inp.wall_side, ent.wall_side):
                        raise AuthorizationError(
                            f"Information barrier: claim wall_side ({inp.wall_side.value}) cannot be less restrictive than subject entity ({ent.wall_side.value})"
                        )
                    if inp.wall_side is None and ent.wall_side != WallSide.public_side:
                        if not wall_allows(acl.wall_side, ent.wall_side):
                            acl.wall_side = ent.wall_side
                        if inp.read_acl_groups is None and (
                            any(g.lower() == "firm-all" for g in acl.read_acl_groups)
                            or (
                                "firm-all" not in ent.read_acl_groups
                                and not set(acl.read_acl_groups).issubset(set(ent.read_acl_groups))
                            )
                        ):
                            acl.read_acl_groups = list(ent.read_acl_groups)
                    if not wall_allows(acl.wall_side, ent.wall_side):
                        acl.wall_side = ent.wall_side
                    if acl.wall_side != WallSide.public_side and any(
                        g.lower() == "firm-all" for g in acl.read_acl_groups
                    ):
                        if inp.read_acl_groups is not None:
                            raise AuthorizationError(
                                "Information barrier: cannot assign firm-all read_acl_groups on non-public claim"
                            )
                        inherited = [g for g in ent.read_acl_groups if g.lower() != "firm-all"]
                        if not inherited:
                            inherited = sorted(g for g in author.groups if g.lower() != "firm-all")
                        if not inherited:
                            raise AuthorizationError(
                                "Information barrier: cannot assign firm-all read_acl_groups on non-public claim"
                            )
                        acl.read_acl_groups = inherited
                    claim_read = [
                        str(g).strip()
                        for g in (acl.read_acl_groups or [])
                        if str(g).strip()
                    ]
                    if not claim_read:
                        raise ValidationError("claim read_acl_groups cannot be empty")
                    acl.read_acl_groups = claim_read
                    if not self._is_human_steward(author):
                        ent_has_firm_all = any(
                            g.lower() == "firm-all" for g in ent.read_acl_groups
                        )
                        if not ent_has_firm_all and not set(claim_read).issubset(
                            set(ent.read_acl_groups)
                        ):
                            raise AuthorizationError(
                                "Information barrier: claim read_acl_groups cannot broaden beyond subject entity read_acl_groups"
                            )
                        if (
                            ent_has_firm_all
                            and acl.wall_side != WallSide.public_side
                            and not self._is_internal_curator(author)
                        ):
                            allowed = set(author.groups) | _PRIVILEGED_STEWARD_GROUPS
                            if not set(claim_read).issubset(allowed):
                                raise AuthorizationError(
                                    "Information barrier: non-stewards cannot inject unheld groups into restricted claim read_acl_groups"
                                )
                        required_oversight = set(ent.read_acl_groups).intersection(
                            _PRIVILEGED_STEWARD_GROUPS
                        )
                        if required_oversight and not required_oversight.issubset(
                            set(claim_read)
                        ):
                            raise AuthorizationError(
                                "Information barrier: non-stewards cannot remove compliance-oversight or fund-stewards from claim read_acl_groups"
                            )
                    payload["acl"] = acl.model_dump(mode="json")
                    payload["wall_side"] = acl.wall_side.value
                    payload["read_acl_groups"] = list(acl.read_acl_groups)
                    preview = Claim(
                        claim_id="(new)",
                        subject_id=ent.entity_id,
                        predicate=inp.predicate,
                        object_value=inp.object_value,
                        object_entity_id=inp.object_entity_id,
                        context_purpose=inp.context_purpose,
                        scope_type=inp.scope_type,
                        scope_id=inp.scope_id,
                        channel=inp.channel,
                        epistemic_status=inp.epistemic_status,
                        is_mandatory=inp.is_mandatory,
                        facets=inp.facets,
                        provenance=inp.provenance or Claim.model_fields["provenance"].default_factory(),  # type: ignore[misc]
                        acl=acl,
                    )
                    record_id = claim_slot_id(preview)
                    before_v = self.ledger.latest_version("claim", record_id)
                    after = preview.model_dump(mode="json")
                elif op == "claim_update":
                    claim_id = payload.pop("claim_id", None) or (record_id if record_id and "|" not in record_id else None)
                    if not claim_id:
                        raise ValidationError("claim_update needs payload.claim_id")
                    existing = await self.store.get_claim_raw(claim_id) if hasattr(self.store, "get_claim_raw") else None
                    if existing is None or not self.policy.can_read_claim(author, existing):
                        raise NotFoundError(f"Claim not found: {claim_id}")
                    if existing.superseded_at is not None:
                        raise OptimisticConcurrencyError(f"Claim {claim_id} was already superseded")
                    patch = ClaimUpdateInput.model_validate(payload)
                    record_id = claim_slot_id(existing)
                    before_v = self.ledger.latest_version("claim", record_id)
                    upd = {k: v for k, v in patch.model_dump(exclude_none=True).items() if k in {"object_value", "epistemic_status", "valid_from", "valid_to", "is_mandatory", "facets"}}
                    after = existing.model_copy(update=upd).model_dump(mode="json")
                    payload = {"claim_id": claim_id, **patch.model_dump(mode="json", exclude_none=True)}
                    before_payload = existing.model_dump(mode="json")
                    before_v = before_v.model_copy(update={"payload": before_payload}) if before_v else None
                else:
                    raise ValidationError(f"Unsupported op {op} for claims")
            elif rt == "topic" and op == "patch":
                # Rename, nest, merge or archive: applied through update_topic, which also keeps the
                # parent/child links of neighbouring topics consistent.
                record_id = record_id or payload.get("topic_id")
                payload.pop("topic_id", None)
                if not record_id:
                    raise ValidationError("topic patch needs record_id")
                fields = TopicPatchInput.model_validate(payload).model_dump(mode="json", exclude_none=True)
                before_v = self.ledger.latest_version("topic", record_id)
                if before_v is None or before_v.payload is None or not can_view_version(self.policy, author, before_v):
                    raise NotFoundError(f"Topic not found: {record_id}")
                after = Topic.model_validate({**before_v.payload, **fields}).model_dump(mode="json")
                self._enforce_owner_group(
                    rt="topic",
                    author=author,
                    after=after,
                    before_payload=before_v.payload,
                )
                payload = {"topic_id": record_id, **fields}
            elif rt == "vocab_term":
                # Steward edits to the editable taxonomy (ADR-008): add a term, re-parent, relabel,
                # approve a proposed term (status active), merge it into another, or deprecate it.
                if op != "upsert":
                    raise ValidationError("vocab_term supports op 'upsert' only (deprecate with status instead of deleting)")
                if not record_id:
                    vocab, key = payload.get("vocab"), payload.get("key")
                    if not vocab or not key:
                        raise ValidationError("vocab_term upsert needs record_id (<vocab>:<key>) or payload.vocab and payload.key")
                    record_id = term_id_for(normalize_term_key(vocab), normalize_term_key(key))
                vocab, _, key = record_id.partition(":")
                before_v = self.ledger.latest_version("vocab_term", record_id)
                base = before_v.payload if before_v and before_v.payload else None
                if base is None and hasattr(self.store, "get_vocab_term"):
                    current = await self.store.get_vocab_term(record_id)
                    base = current.model_dump(mode="json") if current else None
                    if base is not None:
                        before_v = VersionRecord(
                            record_type="vocab_term",
                            record_id=record_id,
                            version_no=0,
                            change_id="direct",
                            op="baseline",
                            recorded_at=ts(),
                            wall_side="public_side",
                            read_acl_groups=["firm-all"],
                            label=record_label("vocab_term", base),
                            payload=base,
                        )
                term = VocabTerm.model_validate({**(base or {}), **payload, "vocab": vocab, "key": key})
                if hasattr(self.store, "vocabulary_index"):
                    validate_term_change(term, await self.store.vocabulary_index())
                after = term.model_dump(mode="json")
                self._enforce_owner_group(
                    rt="vocab_term",
                    author=author,
                    after=after,
                    before_payload=base,
                )
                payload = after
            elif rt in ("entity", "knowledge_item", "topic"):
                model = {"entity": Entity, "knowledge_item": KnowledgeItem, "topic": Topic}[rt]
                key = {"entity": "entity_id", "knowledge_item": "item_id", "topic": "topic_id"}[rt]
                if op != "upsert":
                    raise ValidationError(f"{rt} supports op 'upsert' only (archive with status instead of deleting)")
                record_id = record_id or payload.get(key)
                if not record_id:
                    raise ValidationError(f"{rt} upsert needs {key}")
                payload[key] = record_id
                before_v = self.ledger.latest_version(rt, record_id)
                if before_v is None and rt == "entity" and hasattr(self.store, "get_entity_raw"):
                    existing_ent = await self.store.get_entity_raw(record_id)
                    if existing_ent is not None:
                        ent_dump = existing_ent.model_dump(mode="json")
                        before_v = VersionRecord(
                            record_type="entity",
                            record_id=record_id,
                            version_no=0,
                            change_id="direct",
                            op="baseline",
                            recorded_at=ts(),
                            wall_side=wall_value(existing_ent.wall_side),
                            read_acl_groups=list(existing_ent.read_acl_groups),
                            label=record_label("entity", ent_dump),
                            payload=ent_dump,
                        )
                if before_v is not None and not can_view_version(self.policy, author, before_v):
                    raise NotFoundError(f"{rt} not found: {record_id}")
                before_payload = before_v.payload if before_v and before_v.payload else None
                merged = {**(before_payload or {}), **payload}
                after = model.model_validate(merged).model_dump(mode="json")
                if rt in ("entity", "knowledge_item"):
                    self._enforce_upsert_acl(
                        rt=rt,
                        author=author,
                        after=after,
                        before_payload=before_payload,
                        allow_trusted_write_acl=(allow_trusted_write_acl and rt == "knowledge_item"),
                    )
                elif rt == "topic":
                    self._enforce_owner_group(
                        rt="topic",
                        author=author,
                        after=after,
                        before_payload=before_payload,
                    )
                payload = after
            elif rt == "skill_subscription":
                if op == "delete":
                    record_id = record_id or payload.get("subscription_id")
                    if not record_id:
                        raise ValidationError("skill_subscription delete needs record_id or subscription_id")
                    before_v = self.ledger.latest_version("skill_subscription", record_id)
                    if before_v is None or before_v.payload is None:
                        getter = getattr(self.store, "get_skill_subscription_raw", None)
                        existing_sub = await getter(record_id) if getter is not None else None
                        if existing_sub is None:
                            raise NotFoundError(f"Skill subscription not found: {record_id}")
                        before_v = VersionRecord(
                            record_type="skill_subscription",
                            record_id=record_id,
                            version_no=0,
                            change_id="direct",
                            op="baseline",
                            recorded_at=ts(),
                            wall_side=wall_value(existing_sub.wall_side),
                            read_acl_groups=list(existing_sub.read_acl_groups),
                            label=record_label("skill_subscription", existing_sub.model_dump(mode="json")),
                            payload=existing_sub.model_dump(mode="json"),
                        )
                    if not can_view_version(self.policy, author, before_v):
                        raise NotFoundError(f"Skill subscription not found: {record_id}")
                    after = None
                    payload = {"subscription_id": record_id}
                elif op == "upsert":
                    record_id = record_id or payload.get("subscription_id") or f"sub-{uuid.uuid4().hex[:12]}"
                    payload["subscription_id"] = record_id
                    before_v = self.ledger.latest_version("skill_subscription", record_id)
                    if before_v is None:
                        getter = getattr(self.store, "get_skill_subscription_raw", None)
                        existing_sub = await getter(record_id) if getter is not None else None
                        if existing_sub is not None:
                            sub_dump = existing_sub.model_dump(mode="json")
                            before_v = VersionRecord(
                                record_type="skill_subscription",
                                record_id=record_id,
                                version_no=0,
                                change_id="direct",
                                op="baseline",
                                recorded_at=ts(),
                                wall_side=wall_value(existing_sub.wall_side),
                                read_acl_groups=list(existing_sub.read_acl_groups),
                                label=record_label("skill_subscription", sub_dump),
                                payload=sub_dump,
                            )
                    if before_v is not None and not can_view_version(self.policy, author, before_v):
                        raise NotFoundError(f"Skill subscription not found: {record_id}")
                    before_payload = before_v.payload if before_v and before_v.payload else None
                    merged = {**(before_payload or {}), **payload}
                    if not merged.get("requested_by"):
                        merged["requested_by"] = author.user_id
                    after = SkillSubscription.model_validate(merged).model_dump(mode="json")
                    skill_acl = await self._resolve_subscription_skill_acl(after, author)
                    target_acl = await self._resolve_subscription_target_acl(after, author)
                    target_write_acl = (
                        target_acl[2]
                        if before_payload is None and target_acl is not None
                        else None
                    )
                    self._enforce_upsert_acl(
                        rt="skill_subscription",
                        author=author,
                        after=after,
                        before_payload=before_payload,
                        target_write_acl=target_write_acl,
                    )
                    sub_wall = wall_value(after.get("wall_side"))
                    sub_read = [
                        str(g).strip()
                        for g in (after.get("read_acl_groups") or [])
                        if str(g).strip()
                    ]
                    for ref_label, ref_acl in (("target", target_acl), ("skill", skill_acl)):
                        if ref_acl is None:
                            continue
                        ref_wall, ref_read_acl, _ref_write_acl = ref_acl
                        if not wall_allows(sub_wall, ref_wall):
                            raise AuthorizationError(
                                f"Information barrier: skill_subscription wall_side ({sub_wall}) cannot be less restrictive than {ref_label} ({ref_wall.value})"
                            )
                        ref_has_firm_all = any(g.lower() == "firm-all" for g in ref_read_acl)
                        if not ref_has_firm_all or ref_wall != WallSide.public_side:
                            if any(g.lower() == "firm-all" for g in sub_read):
                                raise AuthorizationError(
                                    f"Information barrier: cannot assign firm-all read_acl_groups on skill_subscription for restricted {ref_label}"
                                )
                            if not set(sub_read).issubset(set(ref_read_acl)):
                                raise AuthorizationError(
                                    f"Information barrier: skill_subscription read_acl_groups cannot broaden beyond restricted {ref_label} read_acl_groups"
                                )
                    payload = after
                else:
                    raise ValidationError(f"Unsupported op {op} for skill_subscription")
            elif rt == "memory":
                owner = author.user_id
                if op == "delete":
                    if not record_id:
                        raise ValidationError("memory delete needs record_id")
                    before_v = self.ledger.latest_version("memory", record_id)
                    after = None
                elif op == "upsert":
                    inp = MemoryUpsertInput.model_validate({**payload, "memory_id": record_id or payload.get("memory_id")})
                    record_id = inp.memory_id or f"mem-{uuid.uuid4().hex[:12]}"
                    payload = {**inp.model_dump(mode="json"), "memory_id": record_id}
                    before_v = self.ledger.latest_version("memory", record_id)
                    after = {**(before_v.payload if before_v and before_v.payload else {}), **payload, "user_id": owner}
                else:
                    raise ValidationError(f"Unsupported op {op} for memory")
                if before_v is not None and before_v.owner_user_id not in (None, owner):
                    raise NotFoundError(f"Memory not found: {record_id}")
            elif rt == "watchlist":
                if op != "upsert":
                    raise ValidationError("watchlist supports op 'upsert' only")
                owner = author.user_id
                record_id = owner
                inp_w = WatchlistUpdateInput.model_validate(payload)
                payload = inp_w.model_dump(mode="json")
                before_v = self.ledger.latest_version("watchlist", owner)
                after = {**payload, "user_id": owner}
            else:  # pragma: no cover - guarded by the RecordType literal
                raise ValidationError(f"Unknown record type {rt}")
        except PydanticValidationError as exc:
            raise ValidationError(f"Invalid {rt} payload: {exc}") from exc

        before = before_v.payload if before_v else None
        wall_before = wall_value((before or {}).get("wall_side") or ((before or {}).get("acl") or {}).get("wall_side")) if before else None
        wall_after = wall_value((after or {}).get("wall_side") or ((after or {}).get("acl") or {}).get("wall_side")) if after else None
        read_after: list[str] | None = None
        if after is not None:
            read_after = after.get("read_acl_groups") if rt in ("entity", "knowledge_item", "skill_subscription") else (
                (after.get("acl") or {}).get("read_acl_groups") if rt == "claim" else None
            )
        if raw.base_version is not None and before_v is not None and raw.base_version != before_v.version_no:
            raise OptimisticConcurrencyError(
                f"{rt} {record_id} is at version {before_v.version_no}, not {raw.base_version}; refresh and retry"
            )

        item = ChangeItem(
            seq=seq,
            record_type=rt,
            op=op,
            record_id=record_id,
            base_version=before_v.version_no if before_v else None,
            payload=payload,
            label=record_label(rt, after or before),
            before_version=before_v.version_no if before_v else None,
            before=before,
            after=after,
            wall_side_before=wall_before,
            wall_side_after=wall_after,
            read_acl_after=read_after,
            owner_user_id=owner,
        )
        item.steward_groups = await self._steward_groups(rt, after, before, author=author)
        # The author must be able to see what they change, before and after (no writing across the wall)
        if owner is None and not self._item_visible(author, item):
            raise AuthorizationError("Information barrier: you cannot propose a change to a record you cannot read")
        return item

    def _facts(self, item: ChangeItem, *, kind: str, source: str, author: Principal) -> ItemFacts:
        status = (item.after or {}).get("epistemic_status") if item.record_type == "claim" else None
        privileged = item.record_type == "claim" and (
            item.op == "claim_update"
            or status in PRIVILEGED_STATUSES
            or bool((item.after or {}).get("is_mandatory"))
        )
        return ItemFacts(
            kind=kind,
            record_type=item.record_type,
            op=item.op,
            source=source,
            wall_side=item.wall_side_after or item.wall_side_before,
            epistemic_status=status,
            privileged=privileged,
            crosses_wall=bool(
                item.wall_side_before and item.wall_side_after and item.wall_side_before != item.wall_side_after
            ),
            author_is_owner=item.owner_user_id is not None and item.owner_user_id == author.user_id,
            author_is_steward=bool(
                not author.revoked
                and author.actor_mode != "service"
                and author.groups.intersection(item.steward_groups)
            ),
        )

    # ------------------------------------------------------------------
    # Propose / approve / reject / merge
    # ------------------------------------------------------------------

    async def propose(
        self,
        *,
        title: str,
        items: list[ChangeItemInput],
        principal: Principal,
        reason: str = "",
        kind: str = "change",
        source: str | None = None,
        agent_id: str | None = None,
        run_id: str | None = None,
        reverts_change_id: str | None = None,
        allow_trusted_write_acl: bool = False,
    ) -> ChangeSet:
        cs = await self._build(
            title=title, items=items, principal=principal, reason=reason, kind=kind, source=source,
            agent_id=agent_id, run_id=run_id, reverts_change_id=reverts_change_id,
            allow_trusted_write_acl=allow_trusted_write_acl,
        )
        self.ledger.save_change_set(cs)
        if cs.approval == "auto":
            cs = await self._merge(cs, merger=principal)
        return cs

    async def gate_direct_write(self, *, title: str, items: list[ChangeItemInput], principal: Principal) -> None:
        """Check a write from an existing endpoint (REST, MCP, agents) against the approval rules.

        Returns quietly when the rules auto-approve it, and the caller writes straight through as before
        (still recorded in history). Otherwise the edit is filed as a proposed change set and
        PendingApprovalError is raised, which the API returns as 202 with the change set.
        """
        cs = await self._build(title=title, items=items, principal=principal)
        if cs.approval == "auto":
            return
        self.ledger.save_change_set(cs)
        raise PendingApprovalError(
            f"This change needs approval ({', '.join(cs.rule_ids)}). It was filed as change set {cs.change_id}.",
            change_set=self.view(cs, principal),
        )

    async def _build(
        self,
        *,
        title: str,
        items: list[ChangeItemInput],
        principal: Principal,
        reason: str = "",
        kind: str = "change",
        source: str | None = None,
        agent_id: str | None = None,
        run_id: str | None = None,
        reverts_change_id: str | None = None,
        allow_trusted_write_acl: bool = False,
    ) -> ChangeSet:
        if principal.revoked:
            raise AuthorizationError("Revoked principal cannot propose changes")
        if not items:
            raise ValidationError("A change set needs at least one item")
        attr = current_attribution.get()
        src = source or (attr.source if attr else "api")
        prepared = [
            await self._prepare_item(
                i,
                raw,
                principal,
                allow_trusted_write_acl=allow_trusted_write_acl,
            )
            for i, raw in enumerate(items)
        ]
        rules = []
        for item in prepared:
            rule = match_rule(self.rules, self._facts(item, kind=kind, source=src, author=principal))
            item.rule_id = rule.id
            rules.append(rule)
        decision = combine_decisions(rules)
        cs = ChangeSet(
            change_id=f"cs-{uuid.uuid4().hex[:12]}",
            title=title.strip() or "Untitled change",
            reason=reason,
            kind=kind,  # type: ignore[arg-type]
            source=src,
            author_id=principal.user_id,
            author_name=principal.display_name,
            author=_principal_snapshot(principal),
            agent_id=agent_id or (attr.agent_id if attr else None),
            run_id=run_id or (attr.run_id if attr else None),
            approval=decision.approval,
            rule_ids=decision.rule_ids,
            approvers=decision.approvers,
            delegated_approver_groups=decision.delegated_approver_groups,
            min_approvals=decision.min_approvals,
            allow_self_approval=decision.allow_self_approval,
            items=prepared,
            reverts_change_id=reverts_change_id,
        )
        return cs

    def get(self, change_id: str, principal: Principal) -> ChangeSet:
        cs = self.ledger.get_change_set(change_id)
        if cs is None or not self.can_view_change_set(principal, cs):
            raise NotFoundError(f"Change set not found: {change_id}")
        return cs

    def view(self, cs: ChangeSet, principal: Principal) -> dict[str, Any]:
        body = self._redact_change_set(principal, cs)
        body["can_approve"] = self._can_approve(principal, cs)[0]
        body["approver_kinds_you_cover"] = approver_kinds_covered(principal, cs) if cs.status == "proposed" else []
        return body

    def list_visible(self, principal: Principal, *, statuses: list[str] | None = None, include_implicit: bool = False, limit: int = 100) -> list[ChangeSet]:
        out = []
        for cs in self.ledger.list_change_sets(statuses=statuses, include_implicit=include_implicit, limit=limit * 3):
            if self.can_view_change_set(principal, cs):
                out.append(cs)
            if len(out) >= limit:
                break
        return out

    def _can_approve(self, principal: Principal, cs: ChangeSet) -> tuple[bool, str, list[str]]:
        if cs.status != "proposed":
            return False, f"Change set is {cs.status}", []
        if principal.revoked:
            return False, "Revoked principal", []
        if principal.user_id == cs.author_id and not cs.allow_self_approval:
            return False, "Authors cannot approve their own change set", []
        if any(a.approver_id == principal.user_id and a.decision == "approve" for a in cs.approvals):
            return False, "You have already approved this change set", []
        if not self.can_view_change_set(principal, cs):
            return False, "Not visible", []
        covers = approver_kinds_covered(principal, cs)
        if not covers:
            return False, f"Needs approval from: {', '.join(cs.approvers)}", []
        return True, "", covers

    async def approve(self, change_id: str, principal: Principal, comment: str = "") -> ChangeSet:
        cs = self.get(change_id, principal)
        ok, why, covers = self._can_approve(principal, cs)
        if not ok:
            raise AuthorizationError(why)
        cs.approvals.append(
            Approval(approver_id=principal.user_id, approver_name=principal.display_name, decision="approve", comment=comment, covers=covers)
        )
        self.ledger.save_change_set(cs)
        if approvals_satisfied(cs):
            cs.decided_at = ts()
            cs = await self._merge(cs, merger=principal)
        return cs

    async def reject(self, change_id: str, principal: Principal, comment: str = "") -> ChangeSet:
        cs = self.get(change_id, principal)
        if cs.status != "proposed":
            raise ValidationError(f"Change set is {cs.status}")
        is_author = principal.user_id == cs.author_id
        if not is_author and not approver_kinds_covered(principal, cs):
            raise AuthorizationError(f"Needs one of: {', '.join(cs.approvers)} (or the author, to withdraw)")
        cs.approvals.append(
            Approval(approver_id=principal.user_id, approver_name=principal.display_name, decision="reject", comment=comment or ("Withdrawn" if is_author else ""))
        )
        cs.status = "rejected"
        cs.decided_at = ts()
        self.ledger.save_change_set(cs)
        return cs

    async def _apply_item(self, item: ChangeItem, *, author: Principal, merger: Principal) -> None:
        store = self.store
        rt, op, p = item.record_type, item.op, item.payload
        # Privileged claim edits are applied with the approver's authority; personal records as the owner.
        applier = (
            merger
            if (merger.actor_mode != "service" and merger.groups.intersection(item.steward_groups))
            else author
        )
        if rt == "entity":
            await store.upsert_entity(Entity.model_validate({**p, "updated_at": ts()}))
        elif rt == "knowledge_item":
            await store.upsert_knowledge_item(KnowledgeItem.model_validate({**p, "recorded_at": ts()}))
        elif rt == "topic" and op == "patch":
            body = {k: v for k, v in p.items() if k != "topic_id"}
            await store.update_topic(item.record_id, TopicPatchInput.model_validate(body), principal=applier)
        elif rt == "topic":
            await store.upsert_topic(Topic.model_validate(p))
        elif rt == "vocab_term":
            await store.upsert_vocab_term(VocabTerm.model_validate(p))
        elif rt == "claim" and op == "claim_create":
            await store.write_claim(ClaimCreateInput.model_validate(p), principal=applier)
        elif rt == "claim" and op == "claim_update":
            body = dict(p)
            claim_id = body.pop("claim_id")
            body["force_supersede"] = True
            await store.update_claim(claim_id, ClaimUpdateInput.model_validate(body), principal=applier)
        elif rt == "memory" and op == "upsert":
            await store.upsert_memory(MemoryUpsertInput.model_validate(p), principal=author)
        elif rt == "memory" and op == "delete":
            await store.delete_memory(item.record_id, principal=author)
        elif rt == "watchlist":
            await store.put_watchlist(WatchlistUpdateInput.model_validate(p), principal=author)
        elif rt == "skill_subscription" and op == "upsert":
            await store.upsert_skill_subscription(SkillSubscription.model_validate({**p, "updated_at": ts()}))
        elif rt == "skill_subscription" and op == "delete":
            await store.delete_skill_subscription(item.record_id or p.get("subscription_id"))
        else:  # pragma: no cover
            raise ValidationError(f"Cannot apply {rt}/{op}")

    async def _merge(self, cs: ChangeSet, *, merger: Principal) -> ChangeSet:
        author = _principal_from(cs.author) or merger
        async with self._merge_lock:
            # Optimistic concurrency: every record must still be at the version the change was based on
            stale = []
            for item in cs.items:
                if not item.record_id:
                    continue
                latest = self.ledger.latest_version(item.record_type, item.record_id)
                now_no = latest.version_no if latest else None
                if now_no != item.base_version:
                    stale.append(f"{item.record_type} {item.label or item.record_id} (v{item.base_version} -> v{now_no})")
            if stale:
                cs.status = "conflict"
                cs.error = "Changed since proposed: " + "; ".join(stale)
                self.ledger.save_change_set(cs)
                raise OptimisticConcurrencyError(cs.error)
            token = active_change.set(ActiveChange(cs.change_id))
            try:
                for item in cs.items:
                    await self._apply_item(item, author=author, merger=merger)
                    if item.record_id:
                        latest = self.ledger.latest_version(item.record_type, item.record_id)
                        item.applied_version = latest.version_no if latest and latest.change_id == cs.change_id else None
            except Exception as exc:
                # Items applied before the failure stay applied and are visible in history under this
                # change set (prototype: not one transaction across stores; see ADR-007).
                cs.status = "failed"
                cs.error = f"{type(exc).__name__}: {exc}"
                self.ledger.save_change_set(cs)
                raise
            finally:
                active_change.reset(token)
            cs.status = "merged"
            cs.merged_at = ts()
            cs.merged_by = merger.user_id
            cs.decided_at = cs.decided_at or cs.merged_at
            self.ledger.save_change_set(cs)
            if cs.reverts_change_id:
                original = self.ledger.get_change_set(cs.reverts_change_id)
                if original is not None:
                    original.reverted_by_change_id = cs.change_id
                    self.ledger.save_change_set(original)
        return cs

    # ------------------------------------------------------------------
    # Revert
    # ------------------------------------------------------------------

    def _inverse_item(self, v: VersionRecord) -> ChangeItemInput:
        latest = self.ledger.latest_version(v.record_type, v.record_id)
        if latest is None or latest.version_no != v.version_no:
            raise OptimisticConcurrencyError(
                f"{v.record_type} {v.label or v.record_id} has changed since (now v{latest.version_no if latest else 0}); "
                "revert the later change first or edit it directly"
            )
        prev = self.ledger.get_version(v.record_type, v.record_id, v.version_no - 1) if v.version_no > 1 else None
        rt = v.record_type
        if rt in ("entity", "topic", "knowledge_item"):
            if prev is None or prev.payload is None:
                if rt == "knowledge_item":
                    raise ValidationError("Reverting the creation of a note is not supported yet; archive it instead")
                return ChangeItemInput(record_type=rt, op="upsert", record_id=v.record_id, payload={**(v.payload or {}), "status": "archived"})  # type: ignore[arg-type]
            return ChangeItemInput(record_type=rt, op="upsert", record_id=v.record_id, payload=dict(prev.payload))  # type: ignore[arg-type]
        if rt == "vocab_term":
            # Undoing a new term deprecates it; anything else restores the previous version
            if prev is None or prev.payload is None:
                return ChangeItemInput(record_type=rt, op="upsert", record_id=v.record_id, payload={**(v.payload or {}), "status": "deprecated"})  # type: ignore[arg-type]
            return ChangeItemInput(record_type=rt, op="upsert", record_id=v.record_id, payload=dict(prev.payload))  # type: ignore[arg-type]
        if rt == "skill_subscription":
            if v.payload is None:
                return ChangeItemInput(record_type="skill_subscription", op="upsert", record_id=v.record_id, payload=dict(prev.payload or {}) if prev else {})
            if prev is None or prev.payload is None:
                return ChangeItemInput(record_type="skill_subscription", op="delete", record_id=v.record_id, payload={"subscription_id": v.record_id})
            return ChangeItemInput(record_type="skill_subscription", op="upsert", record_id=v.record_id, payload=dict(prev.payload))
        if rt == "claim":
            current = Claim.model_validate(v.payload)
            if prev is None or prev.payload is None:
                return ChangeItemInput(record_type="claim", op="claim_update", payload={"claim_id": current.claim_id, "epistemic_status": "revoked", "rationale": "revert"})
            old = prev.payload
            return ChangeItemInput(
                record_type="claim",
                op="claim_update",
                payload={
                    "claim_id": current.claim_id,
                    "object_value": old.get("object_value"),
                    "epistemic_status": old.get("epistemic_status"),
                    "valid_from": old.get("valid_from"),
                    "valid_to": old.get("valid_to"),
                    "is_mandatory": old.get("is_mandatory"),
                    "facets": old.get("facets"),
                    "rationale": "revert",
                },
            )
        if rt == "memory":
            if v.payload is None:  # revert a deletion
                return ChangeItemInput(record_type="memory", op="upsert", record_id=v.record_id, payload=dict(prev.payload or {}) if prev else {})
            if prev is None or prev.payload is None:
                return ChangeItemInput(record_type="memory", op="delete", record_id=v.record_id)
            return ChangeItemInput(record_type="memory", op="upsert", record_id=v.record_id, payload=dict(prev.payload))
        if rt == "watchlist":
            payload = dict(prev.payload) if prev and prev.payload else {"entity_ids": [], "topic_ids": [], "source_ids": []}
            return ChangeItemInput(record_type="watchlist", op="upsert", record_id=v.record_id, payload=payload)
        raise ValidationError(f"Cannot revert {rt}")

    async def revert(self, change_id: str, principal: Principal, reason: str = "") -> ChangeSet:
        original = self.get(change_id, principal)
        if original.status != "merged":
            raise ValidationError("Only merged change sets can be reverted")
        if original.reverted_by_change_id:
            raise ValidationError(f"Already reverted by {original.reverted_by_change_id}")
        versions = self.ledger.versions_for_change(change_id)
        if not versions:
            raise ValidationError("This change set recorded no versions to revert")
        latest_per_record: dict[tuple[str, str], VersionRecord] = {}
        for v in versions:
            latest_per_record[(v.record_type, v.record_id)] = v
        items = [self._inverse_item(v) for v in latest_per_record.values()]
        return await self.propose(
            title=f"Revert: {original.title}",
            reason=reason or f"Revert {change_id}",
            items=items,
            principal=principal,
            kind="revert",
            reverts_change_id=change_id,
        )

    # ------------------------------------------------------------------
    # History and diffs
    # ------------------------------------------------------------------

    def _visible_versions(self, record_type: str, record_id: str, principal: Principal) -> list[VersionRecord]:
        versions = self.ledger.list_versions(record_type, record_id)
        if not versions:
            raise NotFoundError(f"No history for {record_type} {record_id}")
        current = versions[-1]
        visible = [v for v in versions if self._visible(principal, v, current)]
        if not visible:
            raise NotFoundError(f"No history for {record_type} {record_id}")
        return visible

    def history(self, record_type: str, record_id: str, principal: Principal) -> dict[str, Any]:
        visible = self._visible_versions(record_type, record_id, principal)
        releases = self.ledger.list_releases()
        channels = {c.name: c.release_id for c in self.ledger.get_channels()}
        in_release: dict[int, list[int]] = {}
        for rel in releases:
            v = self.ledger.version_at(record_type, record_id, rel.cut_at)
            if v is not None:
                in_release.setdefault(v.version_no, []).append(rel.release_id)
        change_cache: dict[str, ChangeSet | None] = {}

        def _cs(cid: str) -> ChangeSet | None:
            if cid not in change_cache:
                change_cache[cid] = self.ledger.get_change_set(cid)
            return change_cache[cid]

        latest_no = self.ledger.latest_version(record_type, record_id).version_no  # type: ignore[union-attr]
        out_versions = []
        for v in reversed(visible):
            cs = _cs(v.change_id)
            rels = in_release.get(v.version_no, [])
            out_versions.append(
                {
                    "version_no": v.version_no,
                    "op": v.op,
                    "recorded_at": v.recorded_at,
                    "label": v.label,
                    "change_id": v.change_id,
                    "title": cs.title if cs else "",
                    "reason": cs.reason if cs else "",
                    "author_id": cs.author_id if cs else "system",
                    "author_name": cs.author_name if cs else "",
                    "source": cs.source if cs else "system",
                    "agent_id": cs.agent_id if cs else None,
                    "run_id": cs.run_id if cs else None,
                    "kind": cs.kind if cs else "direct",
                    "approvals": [a.model_dump() for a in cs.approvals] if cs else [],
                    "reverted_by_change_id": cs.reverted_by_change_id if cs else None,
                    "reverts_change_id": cs.reverts_change_id if cs else None,
                    "releases": rels,
                    "channels": [n for n, rid in channels.items() if rid in rels],
                    "is_head": v.version_no == latest_no,
                }
            )
        proposals = []
        for cs in self.ledger.change_sets_for_record(record_type, record_id):
            if cs.status not in ("proposed", "rejected", "conflict") or cs.implicit:
                continue
            if not self.can_view_change_set(principal, cs):
                continue
            base = next((i.base_version for i in cs.items if i.record_id == record_id), None)
            proposals.append(
                {
                    "change_id": cs.change_id,
                    "title": cs.title,
                    "status": cs.status,
                    "base_version": base,
                    "author_name": cs.author_name,
                    "source": cs.source,
                    "created_at": cs.created_at,
                    "approvers": cs.approvers,
                    "approvals": [a.model_dump() for a in cs.approvals],
                }
            )
        return {
            "record_type": record_type,
            "record_id": record_id,
            "label": visible[-1].label,
            "head_version": visible[-1].version_no if visible[-1].version_no == latest_no else None,
            "versions": out_versions,
            "proposals": proposals,
            "channels": channels,
        }

    def get_version(self, record_type: str, record_id: str, version_no: int, principal: Principal) -> dict[str, Any]:
        current = self.ledger.latest_version(record_type, record_id)
        v = self.ledger.get_version(record_type, record_id, version_no)
        if v is None or not self._visible(principal, v, current):
            raise NotFoundError(f"Version not found: {record_type} {record_id} v{version_no}")
        body = v.model_dump(mode="json", exclude={"read_acl_groups", "owner_user_id", "content_hash"})
        body["payload"] = sanitize_payload(self.policy, principal, v)
        return body

    def diff(self, record_type: str, record_id: str, from_no: int | None, to_no: int | None, principal: Principal) -> dict[str, Any]:
        current = self.ledger.latest_version(record_type, record_id)
        if current is None:
            raise NotFoundError(f"No history for {record_type} {record_id}")
        to_no = to_no or current.version_no
        if from_no is None:
            from_no = to_no - 1
        b = self.ledger.get_version(record_type, record_id, from_no) if from_no >= 1 else None
        a = self.ledger.get_version(record_type, record_id, to_no)
        if a is None or not self._visible(principal, a, current):
            raise NotFoundError(f"Version not found: v{to_no}")
        restricted = b is not None and not self._visible(principal, b, current)
        before = None if (b is None or restricted) else sanitize_payload(self.policy, principal, b)
        after = sanitize_payload(self.policy, principal, a)
        text_field = TEXT_FIELD.get(record_type)
        return {
            "record_type": record_type,
            "record_id": record_id,
            "from_version": from_no if b is not None else None,
            "to_version": to_no,
            "restricted": restricted,
            "message": "Changed, details restricted" if restricted else None,
            "changes": [] if restricted else field_changes(before, after),
            "redline": [] if restricted or not text_field else redline_text((before or {}).get(text_field), (after or {}).get(text_field)),
            "text_field": text_field,
        }

    def subject_claim_slots(self, subject_id: str, principal: Principal) -> list[dict[str, Any]]:
        """Claim histories about one entity (each slot is one evolving piece of context)."""
        out = []
        for v in self.ledger.latest_versions_with_prefix("claim", f"{subject_id}|"):
            if can_view_version(self.policy, principal, v):
                out.append({"record_id": v.record_id, "label": v.label, "version_no": v.version_no, "recorded_at": v.recorded_at})
        return sorted(out, key=lambda s: s["label"])

    # ------------------------------------------------------------------
    # Releases and channels
    # ------------------------------------------------------------------

    def _require_release_manager(self, principal: Principal) -> None:
        if (
            principal.revoked
            or principal.actor_mode == "service"
            or not principal.groups.intersection(self.rules.release_manager_groups)
        ):
            raise AuthorizationError(
                "Only release managers can cut releases or move channels: " + ", ".join(self.rules.release_manager_groups)
            )

    async def cut_release(self, principal: Principal, notes: str = "") -> Release:
        self._require_release_manager(principal)
        async with self._merge_lock:
            epochs = await self.store.get_epochs()
            previous = self.ledger.list_releases()
            cut_at = ts()
            change_ids = self.ledger.merged_change_ids_between(previous[-1].cut_at if previous else None, cut_at)
            release = self.ledger.create_release(
                Release(release_id=0, cut_at=cut_at, data_epoch=epochs.data_epoch, change_ids=change_ids, notes=notes, created_by=principal.user_id)
            )
            self._move(principal, "dev", release.release_id, "New release")
        return release

    def _move(self, principal: Principal, name: str, release_id: int, reason: str) -> None:
        current = {c.name: c.release_id for c in self.ledger.get_channels()}
        self.ledger.move_channel(
            ChannelMove(name=name, from_release=current.get(name), to_release=release_id, moved_by=principal.user_id, reason=reason)
        )

    def move_channel(self, name: str, release_id: int, principal: Principal, reason: str = "") -> dict[str, Any]:
        self._require_release_manager(principal)
        if name not in CHANNEL_NAMES:
            raise ValidationError(f"Unknown channel {name}; use one of {', '.join(CHANNEL_NAMES)}")
        if self.ledger.get_release(release_id) is None:
            raise NotFoundError(f"Release not found: {release_id}")
        self._move(principal, name, release_id, reason)
        return self.channels()

    def channels(self) -> dict[str, Any]:
        rels = {r.release_id: r for r in self.ledger.list_releases()}
        return {
            "channels": [
                {**c.model_dump(), "cut_at": rels[c.release_id].cut_at if c.release_id in rels else None}
                for c in self.ledger.get_channels()
            ],
            "moves": [m.model_dump() for m in self.ledger.channel_moves()][-50:],
        }

    def releases(self, principal: Principal) -> list[dict[str, Any]]:
        channels = self.ledger.get_channels()
        out = []
        for r in reversed(self.ledger.list_releases()):
            body = r.model_dump()
            body["channels"] = [c.name for c in channels if c.release_id == r.release_id]
            # Only count changes the viewer may see, so release notes do not leak private-side activity
            visible = []
            for cid in r.change_ids:
                cs = self.ledger.get_change_set(cid)
                if cs is not None and self.can_view_change_set(principal, cs):
                    visible.append({"change_id": cid, "title": cs.title, "author_name": cs.author_name, "source": cs.source})
            body["change_ids"] = [c["change_id"] for c in visible]
            body["changes"] = visible
            out.append(body)
        return out

    def resolve_as_of(self, *, channel: str | None = None, release: int | None = None) -> str | None:
        """System-time cut to read at: a release's cut time. ``dev`` with no release means 'now'."""
        if release is not None:
            rel = self.ledger.get_release(release)
            if rel is None:
                raise NotFoundError(f"Release not found: {release}")
            return rel.cut_at
        if channel:
            if channel not in CHANNEL_NAMES:
                raise ValidationError(f"Unknown channel {channel}")
            ptr = next((c for c in self.ledger.get_channels() if c.name == channel), None)
            if ptr is None or ptr.release_id is None:
                if channel == "dev":
                    return None
                raise NotFoundError(f"Channel {channel} has no release yet")
            rel = self.ledger.get_release(ptr.release_id)
            return rel.cut_at if rel else None
        return None

    def record_at(self, record_type: str, record_id: str, principal: Principal, *, channel: str | None = None, release: int | None = None) -> dict[str, Any]:
        at = self.resolve_as_of(channel=channel, release=release)
        current = self.ledger.latest_version(record_type, record_id)
        v = current if at is None else self.ledger.version_at(record_type, record_id, at)
        if v is None or v.payload is None or not self._visible(principal, v, current):
            raise NotFoundError(f"{record_type} {record_id} not found at that version")
        body = v.model_dump(mode="json", exclude={"read_acl_groups", "owner_user_id", "content_hash"})
        body["payload"] = sanitize_payload(self.policy, principal, v)
        body["as_of"] = at
        return body
