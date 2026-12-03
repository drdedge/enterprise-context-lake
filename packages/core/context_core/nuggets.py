"""BYO-Traces Knowledge Nugget service, surgical Markdown patching, and ADR-007 redline routing.

External agent harnesses (Claude Code, Cursor, DeepAgents) or operators submit lightweight trace
pointers (`trace_id`, `trace_url`, `source_platform`) plus distilled knowledge (`snippet_excerpt`,
`suggested_fix`, interactive Q&A `clarifications`). This module enforces fail-closed MNPI barriers,
SSRF/secret scrubbing on `trace_url`, deterministic LF-normalized Markdown section patching,
ADR-007 ChangeSet routing (`source="nugget"`), SHA-256 receipts, and steward triage.
"""

from __future__ import annotations

import ipaddress
import re
import uuid
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from context_core.compression import canonical_json, lf_sha256_text, normalize_lf_text, utc_now
from context_core.exceptions import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
)
from context_core.models import (
    ClaimCreateInput,
    Entity,
    KnowledgeItem,
    KnowledgeNugget,
    KnowledgeNuggetCreateInput,
    NuggetClarification,
    Principal,
    WallSide,
)
from context_core.policy import (
    PolicyEngine,
    is_non_global_or_blocked_ip,
    normalize_uri_host_candidates,
    parse_ip_host,
    sanitize_uri_secrets,
    scrub_malformed_uri_secrets,
    scrub_uri_fragment,
    scrub_uri_path_params,
    scrub_uri_query,
    strip_uri_userinfo,
    validate_no_ssrf,
    wall_allows,
)
from context_core.receipts import build_receipt
from context_core.skill_context import (
    SkillContextService,
    extract_markdown_sections,
    normalize_skill_slug,
    slugify_heading,
)
from context_core.versioning import ChangeItemInput, ChangeSet

_WALL_RANK: dict[WallSide, int] = {
    WallSide.public_side: 0,
    WallSide.private_side: 1,
    WallSide.above_the_wall: 2,
}

_EXTRA_SENSITIVE_KEYS = frozenset(
    {
        "client_secret",
        "pwd",
        "skoid",
        "sktid",
        "skt",
        "ske",
        "sks",
        "skv",
        "session",
        "session_id",
        "jwt",
        "bearer",
        "cookie",
    }
)
_EXTRA_SENSITIVE_PREFIXES = ("amz-",)
_EXTRA_BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)
_IPV4_PART_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")

_ALL_NUGGET_STATUSES: tuple[str, ...] = (
    "ingested",
    "proposed",
    "ratified",
    "rejected",
    "archived",
)


def strictest_wall(*walls: WallSide | str | None) -> WallSide:
    """Return the strictest MNPI wall side (`above_the_wall > private_side > public_side`)."""
    best = WallSide.public_side
    for w in walls:
        if w is None:
            continue
        ws = w if isinstance(w, WallSide) else WallSide(str(w))
        if _WALL_RANK[ws] > _WALL_RANK[best]:
            best = ws
    return best


def is_steward_principal(principal: Principal) -> bool:
    """True when the principal holds steward or compliance oversight privileges."""
    if principal.revoked or principal.actor_mode == "service":
        return False
    return bool(
        principal.groups.intersection({"fund-stewards", "compliance-oversight"})
        or principal.roles.intersection(
            {"fund_steward", "compliance_reviewer", "managing_director"}
        )
    )


def scrub_trace_url(uri: str | None) -> str | None:
    """Strip embedded URL userinfo, sensitive path matrix params, query params, and fragment parameters."""
    if uri is None:
        return None
    cleaned = strip_uri_userinfo(uri)
    if not cleaned:
        return cleaned
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return scrub_malformed_uri_secrets(
            cleaned,
            extra_keys=_EXTRA_SENSITIVE_KEYS,
            extra_prefixes=_EXTRA_SENSITIVE_PREFIXES,
        )
    if (
        parsed.query
        or parsed.fragment
        or parsed.params
        or ";" in parsed.path
        or "%3b" in parsed.path.lower()
    ):
        clean_path, clean_params = scrub_uri_path_params(
            parsed.path,
            parsed.params,
            extra_keys=_EXTRA_SENSITIVE_KEYS,
            extra_prefixes=_EXTRA_SENSITIVE_PREFIXES,
        )
        clean_query = (
            scrub_uri_query(
                parsed.query,
                extra_keys=_EXTRA_SENSITIVE_KEYS,
                extra_prefixes=_EXTRA_SENSITIVE_PREFIXES,
            )
            if parsed.query
            else ""
        )
        clean_fragment = (
            scrub_uri_fragment(
                parsed.fragment,
                extra_keys=_EXTRA_SENSITIVE_KEYS,
                extra_prefixes=_EXTRA_SENSITIVE_PREFIXES,
            )
            if parsed.fragment
            else ""
        )
        cleaned = urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                clean_path,
                clean_params,
                clean_query,
                clean_fragment,
            )
        )
    return strip_uri_userinfo(sanitize_uri_secrets(cleaned))


def _parse_ip_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Delegate IP parsing (standard + BSD numeric IPv4) to consolidated policy.parse_ip_host."""
    return parse_ip_host(host)


def validate_trace_url(trace_url: str | None) -> str | None:
    """Validate and scrub a BYO-Traces external URL (strictly http/https, no SSRF, no secrets/userinfo)."""
    if trace_url is None:
        return None
    # Reject control characters (including CRLF/NUL/DEL/C1 incl. NEL) anywhere in raw input before stripping
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in trace_url):
        raise ValidationError("Invalid control character in trace_url")
    raw = trace_url.strip()
    if not raw:
        return None
    # Reject interior whitespace (spaces/tabs/etc.) and control chars
    if any(ord(ch) <= 0x20 or 0x7F <= ord(ch) <= 0x9F or ch.isspace() for ch in raw):
        raise ValidationError("Whitespace or control characters are not permitted inside trace_url")
    if "\\" in raw:
        raise ValidationError("Backslash is not permitted in trace_url")
    if raw.startswith("//") or raw.startswith("\\\\"):
        raise ValidationError("Blocked protocol-relative or UNC trace_url")
    cleaned = validate_no_ssrf(raw)
    assert cleaned is not None
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Malformed trace_url: {exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValidationError(
            f"trace_url must use http or https scheme, got: {scheme or 'none'}"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("Invalid port in trace_url") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError("Port out of range in trace_url")
    raw_host = (parsed.hostname or "").strip("[]").split("%", 1)[0]
    if not raw_host:
        raise ValidationError("Blocked missing host in trace_url")
    idna_host, candidate_hosts = normalize_uri_host_candidates(raw_host)
    for cand_host in candidate_hosts:
        if (
            not cand_host
            or cand_host in _EXTRA_BLOCKED_HOSTS
            or cand_host.endswith(".localhost")
            or cand_host.endswith(".internal")
            or cand_host.endswith(".local")
        ):
            raise ValidationError(f"Blocked SSRF host in trace_url: {cand_host}")
        ip = _parse_ip_host(cand_host)
        if ip is not None and is_non_global_or_blocked_ip(ip):
            raise ValidationError(f"Blocked non-public IP in trace_url: {cand_host}")
    if not raw_host.isascii():
        canon_host = f"[{idna_host}]" if ":" in idna_host else idna_host
        canon_netloc = f"{canon_host}:{port}" if port is not None else canon_host
        cleaned = urlunparse(
            (parsed.scheme, canon_netloc, parsed.path, parsed.params, parsed.query, parsed.fragment)
        )
    return scrub_trace_url(cleaned)


def compute_nugget_sha256(
    *,
    kind: str,
    title: str,
    trace_id: str | None,
    trace_url: str | None,
    source_platform: str,
    skill_id: str | None,
    knowledge_item_id: str | None,
    entity_key: str | None,
    section_id: str | None,
    snippet_excerpt: str,
    suggested_fix: str,
    clarifications: list[NuggetClarification],
    tags: list[str],
) -> str:
    """Compute a deterministic LF-normalized SHA-256 digest of a nugget's semantic content."""
    payload = {
        "kind": kind,
        "title": normalize_lf_text(title).strip(),
        "trace_id": trace_id,
        "trace_url": scrub_trace_url(trace_url),
        "source_platform": source_platform,
        "skill_id": skill_id,
        "knowledge_item_id": knowledge_item_id,
        "entity_key": entity_key,
        "section_id": section_id,
        "snippet_excerpt": normalize_lf_text(snippet_excerpt).strip(),
        "suggested_fix": normalize_lf_text(suggested_fix).strip(),
        "clarifications": [
            {
                "question": normalize_lf_text(c.question).strip(),
                "answer": normalize_lf_text(c.answer).strip(),
            }
            for c in clarifications
        ],
        "tags": sorted(set(tags)),
    }
    return lf_sha256_text(canonical_json(payload))


def _sanitize_single_line_md(text: str) -> str:
    """Collapse line breaks, control chars, and Unicode line/paragraph separators into single spaces."""
    cleaned = "".join(
        " "
        if (
            ord(ch) < 0x20
            or 0x7F <= ord(ch) <= 0x9F
            or ch in ("\u2028", "\u2029")
        )
        else ch
        for ch in (text or "")
    )
    return " ".join(cleaned.split())


def _neutralize_html_comments(text: str) -> str:
    """Neutralize HTML comment delimiters inside user-supplied text so nugget markers cannot be spoofed."""
    return (text or "").replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def render_nugget_markdown_block(nugget: KnowledgeNugget) -> str:
    """Render an idempotent, LF-only Markdown block wrapped in deterministic HTML markers."""
    title = _neutralize_html_comments(_sanitize_single_line_md(nugget.title or nugget.nugget_id)) or nugget.nugget_id
    fix = _neutralize_html_comments(normalize_lf_text(nugget.suggested_fix).strip())
    lines: list[str] = [
        f"<!-- nugget:{nugget.nugget_id} -->",
        f"**[{nugget.kind}] {title}**",
        "",
        fix,
    ]
    if nugget.clarifications:
        lines.extend(["", "**Clarifications:**"])
        for c in nugget.clarifications:
            q = _neutralize_html_comments(normalize_lf_text(c.question).strip())
            a = _neutralize_html_comments(normalize_lf_text(c.answer).strip())
            by = (
                f" *(answered by {_neutralize_html_comments(_sanitize_single_line_md(c.answered_by))})*"
                if c.answered_by
                else ""
            )
            lines.append(f"- **Q:** {q}\n  **A:** {a}{by}")
    prov_parts: list[str] = []
    if nugget.source_platform:
        prov_parts.append(f"Source: `{nugget.source_platform}`")
    if nugget.trace_id:
        safe_trace_id = _neutralize_html_comments(_sanitize_single_line_md(nugget.trace_id))
        if safe_trace_id:
            prov_parts.append(f"Trace: `{safe_trace_id}`")
    clean_url = scrub_trace_url(nugget.trace_url)
    if clean_url:
        prov_parts.append(f"Link: {_neutralize_html_comments(clean_url)}")
    if prov_parts:
        lines.extend(["", f"*{' | '.join(prov_parts)}*"])
    lines.append(f"<!-- /nugget:{nugget.nugget_id} -->")
    return normalize_lf_text("\n".join(lines))


def _heading_from_section_id(section_id: str) -> str:
    sanitized = "".join(
        " " if (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F) else ch for ch in (section_id or "")
    )
    raw = " ".join(sanitized.split()).lstrip("#").strip()
    if not raw:
        return "Curated Updates"
    if " " in raw or any(ch.isupper() for ch in raw):
        return raw
    return raw.replace("-", " ").replace("_", " ").title()


def patch_markdown_section(
    body_markdown: str,
    *,
    section_id: str | None,
    nugget: KnowledgeNugget,
) -> tuple[str, str]:
    """Surgically patch a Markdown section with a nugget block (idempotent, LF-only).

    Returns ``(patched_markdown, applied_section_slug)``.
    """
    normalized = normalize_lf_text(body_markdown or "")
    block = render_nugget_markdown_block(nugget)
    start_marker = f"<!-- nugget:{nugget.nugget_id} -->"
    end_marker = f"<!-- /nugget:{nugget.nugget_id} -->"

    # Idempotent marker replacement using innermost valid (start_marker, end_marker) pair
    search_from = 0
    matched_pair: tuple[int, int] | None = None
    while True:
        end_pos = normalized.find(end_marker, search_from)
        if end_pos == -1:
            break
        start_idx = normalized.rfind(start_marker, search_from, end_pos)
        if start_idx != -1:
            matched_pair = (start_idx, end_pos + len(end_marker))
            break
        search_from = end_pos + len(end_marker)

    if matched_pair is not None:
        start_idx, end_idx = matched_pair
        replaced = normalized[:start_idx] + block + normalized[end_idx:]
        replaced = normalize_lf_text(replaced).rstrip("\n") + "\n"
        applied = slugify_heading(section_id) if (section_id and section_id.strip()) else "curated-updates"
        return replaced, applied or "curated-updates"

    lines = normalized.splitlines()
    block_lines = block.splitlines()
    raw_sec = (section_id or "").strip()

    # Case A: explicit section_id matches an existing section
    if raw_sec:
        matched = extract_markdown_sections(normalized, [raw_sec])
        if matched:
            sec = matched[0]
            insert_idx = int(sec["end_line"])
            before = list(lines[:insert_idx])
            while before and not before[-1].strip():
                before.pop()
            after = list(lines[insert_idx:])
            while after and not after[0].strip():
                after.pop(0)
            out_lines = before + [""] + block_lines + ([""] + after if after else [])
            return normalize_lf_text("\n".join(out_lines)).rstrip("\n") + "\n", str(sec["section_id"])

        # Case B: explicit section_id did not match -> append clean ## Heading
        heading = _heading_from_section_id(raw_sec)
        prefix = normalized.rstrip("\n")
        if prefix.strip():
            patched = f"{prefix}\n\n## {heading}\n\n{block}\n"
        else:
            patched = f"## {heading}\n\n{block}\n"
        return normalize_lf_text(patched), slugify_heading(heading) or "curated-updates"

    # Case C: no section_id -> insert into existing ## Curated Updates or append it
    existing = extract_markdown_sections(normalized, ["curated-updates"])
    if existing:
        sec = existing[0]
        insert_idx = int(sec["end_line"])
        before = list(lines[:insert_idx])
        while before and not before[-1].strip():
            before.pop()
        after = list(lines[insert_idx:])
        while after and not after[0].strip():
            after.pop(0)
        out_lines = before + [""] + block_lines + ([""] + after if after else [])
        return normalize_lf_text("\n".join(out_lines)).rstrip("\n") + "\n", "curated-updates"

    prefix = normalized.rstrip("\n")
    if prefix.strip():
        patched = f"{prefix}\n\n## Curated Updates\n\n{block}\n"
    else:
        patched = f"## Curated Updates\n\n{block}\n"
    return normalize_lf_text(patched), "curated-updates"


class KnowledgeNuggetService:
    """Orchestrates BYO-Traces nugget ingestion, ADR-007 ChangeSet redlines, and steward triage."""

    def __init__(
        self,
        *,
        get_store: Callable[[], Any],
        get_policy: Callable[[], PolicyEngine],
        get_versions: Callable[[], Any] | None = None,
        get_skills: Callable[[], SkillContextService | None] | None = None,
    ) -> None:
        self._get_store = get_store
        self._get_policy = get_policy
        self._get_versions = get_versions or (lambda: None)
        self._get_skills = get_skills or (lambda: None)

    @property
    def store(self) -> Any:
        return self._get_store()

    @property
    def policy(self) -> PolicyEngine:
        return self._get_policy()

    @property
    def versions(self) -> Any | None:
        return self._get_versions()

    @property
    def skills(self) -> SkillContextService | None:
        return self._get_skills()

    async def _check_active_principal(self, principal: Principal) -> Principal:
        if principal.revoked or await self.store.is_principal_revoked(principal.user_id):
            raise AuthenticationError("Principal access has been revoked")
        return principal

    async def _resolve_knowledge_item(
        self, item_id_or_slug: str, eff: Principal
    ) -> KnowledgeItem | None:
        needle = item_id_or_slug.strip().lower()
        items = await self.store.list_knowledge_items(principal=eff)
        for ki in items:
            if ki.item_id.lower() == needle or ki.slug.lower() == needle:
                return ki
        return None

    async def _resolve_skill_target(
        self, skill_id: str, eff: Principal
    ) -> tuple[str, KnowledgeItem | None, Entity | None, WallSide, list[str], list[str]] | None:
        if self.skills is not None:
            resolved = await self.skills.resolve_skill(skill_id, eff)
            if resolved is None:
                return None
            return (
                resolved.slug,
                resolved.item,
                resolved.entity,
                resolved.wall_side,
                list(resolved.read_acl_groups),
                list(resolved.write_acl_groups),
            )
        # Fallback when SkillContextService is not attached (e.g. minimal unit tests)
        slug = normalize_skill_slug(skill_id)
        items = await self.store.list_knowledge_items(principal=eff, kind="skill_procedure")
        for ki in items:
            if normalize_skill_slug(ki.slug) == slug or ki.item_id.lower() == skill_id.strip().lower():
                return (
                    normalize_skill_slug(ki.slug),
                    ki,
                    None,
                    ki.wall_side,
                    list(ki.read_acl_groups),
                    list(ki.write_acl_groups),
                )
        ent = await self.store.get_entity(f"skill:{slug}", principal=eff)
        if ent is not None:
            return (
                slug,
                None,
                ent,
                ent.wall_side,
                list(ent.read_acl_groups),
                list(ent.write_acl_groups),
            )
        return None

    async def _resolve_targets(
        self,
        inp: KnowledgeNuggetCreateInput,
        eff: Principal,
    ) -> dict[str, Any]:
        resolved_ki: KnowledgeItem | None = None
        resolved_entity: Entity | None = None
        resolved_skill_id: str | None = None
        resolved_ki_id: str | None = None
        resolved_entity_key: str | None = None

        target_meta: list[tuple[WallSide, list[str], list[str]]] = []

        if inp.knowledge_item_id:
            ki = await self._resolve_knowledge_item(inp.knowledge_item_id, eff)
            if ki is None:
                raise NotFoundError(f"Target knowledge item not found: {inp.knowledge_item_id}")
            resolved_ki = ki
            resolved_ki_id = ki.item_id
            target_meta.append((ki.wall_side, list(ki.read_acl_groups), list(ki.write_acl_groups)))
            if ki.knowledge_kind == "skill_procedure" and not inp.skill_id:
                resolved_skill_id = normalize_skill_slug(ki.slug)

        if inp.skill_id:
            sk = await self._resolve_skill_target(inp.skill_id, eff)
            if sk is None:
                raise NotFoundError(f"Target skill not found: {inp.skill_id}")
            sk_slug, sk_item, sk_ent, sk_wall, sk_read, sk_write = sk
            resolved_skill_id = sk_slug
            target_meta.append((sk_wall, sk_read, sk_write))
            if resolved_ki is None and sk_item is not None:
                resolved_ki = sk_item
                resolved_ki_id = sk_item.item_id
            if resolved_entity is None and sk_ent is not None and resolved_ki is None:
                resolved_entity = sk_ent

        if inp.entity_key:
            ent = await self.store.get_entity(inp.entity_key, principal=eff)
            if ent is None:
                raise NotFoundError(f"Target entity not found: {inp.entity_key}")
            resolved_entity = ent
            resolved_entity_key = ent.canonical_key
            target_meta.append(
                (ent.wall_side, list(ent.read_acl_groups), list(ent.write_acl_groups))
            )

        # Wall resolution
        if target_meta:
            target_wall = strictest_wall(*(m[0] for m in target_meta))
            if inp.wall_side is not None:
                if not wall_allows(eff.wall_side, inp.wall_side):
                    raise AuthorizationError(
                        "Information barrier: cannot submit nugget above caller wall_side"
                    )
                if _WALL_RANK[inp.wall_side] < _WALL_RANK[target_wall]:
                    raise AuthorizationError(
                        f"Information barrier: cannot downgrade wall_side ({inp.wall_side.value}) "
                        f"below target wall_side ({target_wall.value})"
                    )
                eff_wall = strictest_wall(inp.wall_side, target_wall)
            else:
                eff_wall = target_wall
        else:
            if inp.wall_side is not None:
                if not wall_allows(eff.wall_side, inp.wall_side):
                    raise AuthorizationError(
                        "Information barrier: cannot submit nugget above caller wall_side"
                    )
                eff_wall = inp.wall_side
            else:
                eff_wall = (
                    WallSide.private_side
                    if eff.wall_side == WallSide.private_side
                    else WallSide.public_side
                )

        if not wall_allows(eff.wall_side, eff_wall):
            raise AuthorizationError(
                "Information barrier: caller is not permitted on resolved wall_side"
            )

        # ACL inheritance
        if target_meta:
            target_read_acl = list(target_meta[0][1])
            for _, r_acl, _ in target_meta[1:]:
                r_set = set(r_acl)
                if "firm-all" in target_read_acl and "firm-all" not in r_set:
                    target_read_acl = list(r_acl)
                elif "firm-all" not in target_read_acl and "firm-all" in r_set:
                    continue
                else:
                    inter = [g for g in target_read_acl if g in r_set]
                    if not inter:
                        raise AuthorizationError(
                            "Cannot combine targets from disjoint read ACL compartments into a single nugget"
                        )
                    target_read_acl = inter
            write_union = sorted({g for _, _, w_acl in target_meta for g in w_acl})
            target_write_acl = write_union or ["fund-stewards"]

            if inp.read_acl_groups is not None:
                cleaned_read = list(dict.fromkeys(g.strip() for g in inp.read_acl_groups if g.strip()))
                if not cleaned_read:
                    raise ValidationError("read_acl_groups cannot be empty")
                if eff_wall != WallSide.public_side and any(
                    g.lower() == "firm-all" for g in cleaned_read
                ):
                    raise AuthorizationError("Cannot assign firm-all read ACL to restricted nugget")
                if "firm-all" not in target_read_acl and not set(cleaned_read).issubset(
                    set(target_read_acl)
                ):
                    raise AuthorizationError("Cannot broaden read_acl_groups beyond target ACL")
                if (
                    eff_wall != WallSide.public_side
                    and "firm-all" in target_read_acl
                    and not is_steward_principal(eff)
                ):
                    allowed_groups = set(eff.groups) | {"compliance-oversight"}
                    if not set(cleaned_read).issubset(allowed_groups):
                        raise AuthorizationError(
                            "Non-stewards cannot inject unheld groups into restricted nugget read_acl_groups"
                        )
                required_oversight = set(target_read_acl).intersection(
                    {"compliance-oversight", "fund-stewards"}
                )
                if (
                    not is_steward_principal(eff)
                    and required_oversight
                    and not required_oversight.issubset(set(cleaned_read))
                ):
                    raise AuthorizationError(
                        "Non-stewards cannot remove compliance-oversight or steward read ACL groups from target"
                    )
                eff_read_acl = cleaned_read
            elif eff_wall != WallSide.public_side and "firm-all" in target_read_acl:
                if eff_wall == WallSide.above_the_wall:
                    caller_restricted = sorted(
                        g for g in eff.groups if g in {"compliance-oversight", "fund-stewards"}
                    ) or sorted(g for g in eff.groups if g != "firm-all")
                else:
                    caller_restricted = sorted(g for g in eff.groups if g != "firm-all")
                if not caller_restricted:
                    raise AuthorizationError(
                        "Cannot derive restricted read_acl_groups for caller without non-firm-all groups"
                    )
                eff_read_acl = caller_restricted
            else:
                eff_read_acl = list(target_read_acl)

            if inp.write_acl_groups is not None:
                cleaned_write = list(
                    dict.fromkeys(g.strip() for g in inp.write_acl_groups if g.strip())
                )
                if not cleaned_write:
                    raise ValidationError("write_acl_groups cannot be empty")
                if not is_steward_principal(eff) and not set(cleaned_write).issubset(
                    set(target_write_acl)
                ):
                    raise AuthorizationError("Only stewards may widen write_acl_groups")
                eff_write_acl = cleaned_write
            else:
                eff_write_acl = list(target_write_acl)
        else:
            if inp.read_acl_groups is not None:
                cleaned_read = list(dict.fromkeys(g.strip() for g in inp.read_acl_groups if g.strip()))
                if not cleaned_read:
                    raise ValidationError("read_acl_groups cannot be empty")
                if eff_wall != WallSide.public_side and any(
                    g.lower() == "firm-all" for g in cleaned_read
                ):
                    raise AuthorizationError("Cannot assign firm-all read ACL to restricted nugget")
                if eff_wall != WallSide.public_side and not is_steward_principal(eff):
                    allowed_groups = set(eff.groups) | {"compliance-oversight"}
                    if not set(cleaned_read).issubset(allowed_groups):
                        raise AuthorizationError(
                            "Non-stewards cannot inject unheld groups into restricted nugget read_acl_groups"
                        )
                eff_read_acl = cleaned_read
            elif eff_wall == WallSide.public_side:
                eff_read_acl = ["firm-all"] if "firm-all" in eff.groups else sorted(eff.groups)
            elif eff_wall == WallSide.private_side:
                eff_read_acl = sorted(g for g in eff.groups if g != "firm-all") or [
                    "compliance-oversight"
                ]
            else:
                eff_read_acl = sorted(
                    g for g in eff.groups if g in {"compliance-oversight", "fund-stewards"}
                ) or ["compliance-oversight"]

            if inp.write_acl_groups is not None:
                cleaned_write = list(
                    dict.fromkeys(g.strip() for g in inp.write_acl_groups if g.strip())
                )
                if not cleaned_write:
                    raise ValidationError("write_acl_groups cannot be empty")
                if not is_steward_principal(eff) and not set(cleaned_write).issubset(
                    {"fund-stewards", "compliance-oversight"}
                ):
                    raise AuthorizationError("Only stewards may set custom write_acl_groups")
                eff_write_acl = cleaned_write
            else:
                eff_write_acl = ["fund-stewards"]

        if eff_wall != WallSide.public_side and any(g.lower() == "firm-all" for g in eff_read_acl):
            raise AuthorizationError("Cannot assign firm-all read ACL to restricted nugget")

        if not self.policy.can_read_record(eff, wall_side=eff_wall, read_acl_groups=eff_read_acl):
            raise AuthorizationError("Caller cannot access requested wall_side / read_acl_groups")

        return {
            "resolved_ki": resolved_ki,
            "resolved_entity": resolved_entity,
            "skill_id": resolved_skill_id,
            "knowledge_item_id": resolved_ki_id,
            "entity_key": resolved_entity_key,
            "wall_side": eff_wall,
            "read_acl_groups": eff_read_acl,
            "write_acl_groups": eff_write_acl,
        }

    async def create_nugget(
        self,
        inp: KnowledgeNuggetCreateInput,
        principal: Principal,
        *,
        agent_id: str | None = None,
        run_id: str | None = None,
        tool_or_endpoint: str = "api.knowledge.nuggets.create",
    ) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        clean_trace_url = validate_trace_url(inp.trace_url)
        resolved = await self._resolve_targets(inp, eff)

        norm_excerpt = normalize_lf_text(inp.snippet_excerpt).strip()
        norm_fix = normalize_lf_text(inp.suggested_fix).strip()
        raw_title = normalize_lf_text(inp.title or "").strip()
        title = raw_title or f"{inp.kind.replace('_', ' ').title()}: {norm_fix[:72]}"
        norm_clarifications = [
            NuggetClarification(
                question=normalize_lf_text(c.question).strip(),
                answer=normalize_lf_text(c.answer).strip(),
                answered_by=c.answered_by or eff.user_id,
                answered_at=c.answered_at,
            )
            for c in inp.clarifications
        ]
        source_platform = inp.source_platform or (
            "local_harness" if (inp.trace_id or clean_trace_url) else "manual"
        )
        now = utc_now()
        nugget_id = f"nug-{uuid.uuid4().hex[:12]}"
        digest = compute_nugget_sha256(
            kind=inp.kind,
            title=title,
            trace_id=inp.trace_id,
            trace_url=clean_trace_url,
            source_platform=source_platform,
            skill_id=resolved["skill_id"],
            knowledge_item_id=resolved["knowledge_item_id"],
            entity_key=resolved["entity_key"],
            section_id=inp.section_id,
            snippet_excerpt=norm_excerpt,
            suggested_fix=norm_fix,
            clarifications=norm_clarifications,
            tags=list(inp.tags),
        )
        nugget = KnowledgeNugget(
            nugget_id=nugget_id,
            kind=inp.kind,
            status="ingested",
            title=title,
            trace_id=inp.trace_id,
            trace_url=clean_trace_url,
            source_platform=source_platform,
            skill_id=resolved["skill_id"],
            knowledge_item_id=resolved["knowledge_item_id"],
            entity_key=resolved["entity_key"],
            section_id=inp.section_id,
            snippet_excerpt=norm_excerpt,
            suggested_fix=norm_fix,
            clarifications=norm_clarifications,
            tags=list(inp.tags),
            wall_side=resolved["wall_side"],
            read_acl_groups=resolved["read_acl_groups"],
            write_acl_groups=resolved["write_acl_groups"],
            submitted_by=eff.user_id,
            agent_id=agent_id,
            run_id=run_id,
            change_set_id=None,
            claim_id=None,
            content_sha256=digest,
            created_at=now,
            updated_at=now,
        )
        saved = await self.store.upsert_knowledge_nugget(nugget)

        cs_view: dict[str, Any] | None = None
        change_id: str | None = None
        if inp.auto_propose and self.versions is not None:
            saved, cs_view, change_id = await self._propose_internal(
                saved,
                eff,
                resolved_ki=resolved["resolved_ki"],
                resolved_entity=resolved["resolved_entity"],
                agent_id=agent_id,
                run_id=run_id,
            )

        epochs = await self.store.get_epochs()
        receipt = build_receipt(
            principal=eff,
            epochs=epochs,
            tool_or_endpoint=tool_or_endpoint,
        )
        await self.store.record_receipt(receipt)
        return {
            "nugget": saved.model_dump(mode="json"),
            "change_set": cs_view,
            "change_id": change_id,
            "receipt_id": receipt.receipt_id,
            "data_epoch": epochs.data_epoch,
        }

    # Alias for callers expecting ingest_nugget
    ingest_nugget = create_nugget

    async def _propose_internal(
        self,
        nugget: KnowledgeNugget,
        eff: Principal,
        *,
        resolved_ki: KnowledgeItem | None = None,
        resolved_entity: Entity | None = None,
        agent_id: str | None = None,
        run_id: str | None = None,
        preserve_target_acl: bool = False,
        allow_trusted_write_acl: bool = False,
    ) -> tuple[KnowledgeNugget, dict[str, Any], str]:
        vc = self.versions
        if vc is None:
            raise ValidationError("Version control service is required to propose nugget changes")

        # Resolve target if not pre-resolved
        ki = resolved_ki
        ent = resolved_entity
        if ki is None and nugget.knowledge_item_id:
            ki = await self._resolve_knowledge_item(nugget.knowledge_item_id, eff)
            if ki is None:
                raise NotFoundError(f"Target knowledge item not found: {nugget.knowledge_item_id}")
        if ki is None and nugget.skill_id:
            sk = await self._resolve_skill_target(nugget.skill_id, eff)
            if sk is None:
                raise NotFoundError(f"Target skill not found: {nugget.skill_id}")
            ki = sk[1]
            if ki is None and ent is None:
                ent = sk[2]
        if ki is None and ent is None and nugget.entity_key:
            ent = await self.store.get_entity(nugget.entity_key, principal=eff)
            if ent is None:
                raise NotFoundError(f"Target entity not found: {nugget.entity_key}")

        if ki is not None:
            patched_body, _applied_section = patch_markdown_section(
                ki.body_markdown,
                section_id=nugget.section_id,
                nugget=nugget,
            )
            eff_ki_wall = strictest_wall(ki.wall_side, nugget.wall_side)
            if (not preserve_target_acl and is_steward_principal(eff)) or eff_ki_wall != ki.wall_side:
                next_ki_read_acl = list(nugget.read_acl_groups)
            else:
                # Non-stewards (and triage synthetic proposers) on the same wall cannot narrow target KnowledgeItem read_acl_groups
                next_ki_read_acl = list(ki.read_acl_groups)
            updated_ki = ki.model_copy(
                update={
                    "body_markdown": patched_body,
                    "content_sha256": lf_sha256_text(patched_body),
                    "wall_side": eff_ki_wall,
                    "read_acl_groups": next_ki_read_acl,
                }
            )
            item = ChangeItemInput(
                record_type="knowledge_item",
                op="upsert",
                record_id=updated_ki.item_id,
                payload=updated_ki.model_dump(mode="json"),
            )
            target_type, target_id = "knowledge_item", updated_ki.item_id
        elif ent is not None:
            obj_val = normalize_lf_text(nugget.suggested_fix).strip()
            if nugget.clarifications:
                qa_parts = [
                    f"Q: {normalize_lf_text(c.question).strip()} -> A: {normalize_lf_text(c.answer).strip()}"
                    for c in nugget.clarifications
                ]
                obj_val = f"{obj_val} | {' ; '.join(qa_parts)}"
            claim_inp = ClaimCreateInput(
                subject_id=ent.entity_id,
                subject_canonical_key=ent.canonical_key,
                predicate=f"nugget_{nugget.kind}",
                object_value=obj_val,
                context_purpose="general",
                scope_type="firm",
                scope_id="firm",
                channel="directive" if nugget.kind == "workflow_pattern" else "fact",
                epistemic_status="approved_fact",
                kind=nugget.kind,
                is_mandatory=False,
                source_system=f"nugget:{nugget.source_platform}",
                evidence_uri=scrub_trace_url(nugget.trace_url),
                learned_from_run_id=nugget.trace_id or nugget.run_id,
                excerpt=normalize_lf_text(nugget.snippet_excerpt).strip()[:400] or None,
                wall_side=strictest_wall(ent.wall_side, nugget.wall_side),
                read_acl_groups=list(nugget.read_acl_groups),
                write_acl_groups=list(nugget.write_acl_groups),
                force_supersede=False,
            )
            item = ChangeItemInput(
                record_type="claim",
                op="claim_create",
                payload=claim_inp.model_dump(mode="json", exclude={"expected_data_epoch"}),
            )
            target_type, target_id = "entity", ent.canonical_key
        else:
            slug = f"nugget-{nugget.nugget_id.removeprefix('nug-')}"
            item_id = f"kf:{slug}"
            safe_heading = _neutralize_html_comments(
                _sanitize_single_line_md(nugget.title or nugget.nugget_id)
            ) or nugget.nugget_id
            excerpt_part = (
                f"## Excerpt\n\n{_neutralize_html_comments(normalize_lf_text(nugget.snippet_excerpt).strip())}\n\n"
                if nugget.snippet_excerpt.strip()
                else ""
            )
            body_markdown = normalize_lf_text(
                f"# {safe_heading}\n\n"
                f"{excerpt_part}"
                f"## Proposed Guidance\n\n{render_nugget_markdown_block(nugget)}\n"
            )
            new_ki = KnowledgeItem(
                item_id=item_id,
                knowledge_kind="domain_knowledge",
                display_name=nugget.title or nugget.nugget_id,
                slug=slug,
                source_path=f"knowledge/domain_knowledge/{slug}.md",
                body_markdown=body_markdown,
                wall_side=nugget.wall_side,
                read_acl_groups=list(nugget.read_acl_groups),
                write_acl_groups=list(nugget.write_acl_groups),
                metadata={
                    "nugget_id": nugget.nugget_id,
                    "source_platform": nugget.source_platform,
                },
                content_sha256=lf_sha256_text(body_markdown),
            )
            item = ChangeItemInput(
                record_type="knowledge_item",
                op="upsert",
                record_id=new_ki.item_id,
                payload=new_ki.model_dump(mode="json"),
            )
            target_type, target_id = "knowledge_item", new_ki.item_id

        reason = f"Knowledge nugget {nugget.nugget_id} from {nugget.source_platform}" + (
            f" (trace {nugget.trace_id})" if nugget.trace_id else ""
        )
        cs = await vc.propose(
            title=f"Nugget ({nugget.kind}): {nugget.title or nugget.nugget_id}",
            reason=reason,
            items=[item],
            principal=eff,
            source="nugget",
            agent_id=agent_id or nugget.agent_id,
            run_id=run_id or nugget.run_id or nugget.trace_id,
            allow_trusted_write_acl=allow_trusted_write_acl,
        )
        new_status = "ratified" if cs.status == "merged" else "proposed"
        updated = nugget.model_copy(
            update={
                "status": new_status,
                "change_set_id": cs.change_id,
                "updated_at": utc_now(),
            }
        )
        saved = await self.store.upsert_knowledge_nugget(updated)

        if cs.status == "proposed" and self.skills is not None:
            await self.skills.emit_proposal_created(
                cs,
                skill_id=saved.skill_id,
                scope_summary={
                    "skill_id": saved.skill_id,
                    "target_type": target_type,
                    "target_id": target_id,
                    "wall_side": saved.wall_side.value,
                    "item_count": len(cs.items),
                },
                wall_side=saved.wall_side,
                read_acl_groups=list(saved.read_acl_groups),
            )

        return saved, vc.view(cs, eff), cs.change_id

    async def list_nuggets(
        self,
        principal: Principal,
        *,
        status: str | None = None,
        kind: str | None = None,
        skill_id: str | None = None,
        knowledge_item_id: str | None = None,
        source_platform: str | None = None,
        wall_side: WallSide | str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        norm_sk = normalize_skill_slug(skill_id) if skill_id else None
        visible_nuggets: list[KnowledgeNugget] = await self.store.list_knowledge_nuggets(
            principal=eff,
            status=None,
            kind=kind,
            skill_id=norm_sk,
            knowledge_item_id=knowledge_item_id,
            source_platform=source_platform,
            wall_side=wall_side,
            limit=None,
        )
        counts_by_status = {s: 0 for s in _ALL_NUGGET_STATUSES}
        for n in visible_nuggets:
            if n.status in counts_by_status:
                counts_by_status[n.status] += 1
        if status and status != "all":
            filtered = [n for n in visible_nuggets if n.status == status]
        else:
            filtered = visible_nuggets
        return {
            "nuggets": [n.model_dump(mode="json") for n in filtered[:limit]],
            "total": len(filtered),
            "counts_by_status": counts_by_status,
        }

    async def get_nugget(self, nugget_id: str, principal: Principal) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        nugget = await self.store.get_knowledge_nugget(nugget_id, principal=eff)
        if nugget is None:
            raise NotFoundError(f"Knowledge nugget not found: {nugget_id}")
        cs_view: dict[str, Any] | None = None
        if nugget.change_set_id and self.versions is not None:
            try:
                cs = self.versions.get(nugget.change_set_id, eff)
                cs_view = self.versions.view(cs, eff)
            except NotFoundError:
                cs_view = None
        return {
            "nugget": nugget.model_dump(mode="json"),
            "change_set": cs_view,
        }

    async def propose_for_nugget(
        self,
        nugget_id: str,
        principal: Principal,
        *,
        agent_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        nugget = await self.store.get_knowledge_nugget(nugget_id, principal=eff)
        if nugget is None:
            raise NotFoundError(f"Knowledge nugget not found: {nugget_id}")
        if self.versions is None:
            raise ValidationError("Version control service is required to propose nugget changes")
        if nugget.status in ("ratified", "archived", "rejected"):
            raise ValidationError(f"Cannot propose nugget in status '{nugget.status}'")

        # Idempotent when an active proposed ChangeSet already exists
        if nugget.change_set_id:
            try:
                existing_cs = self.versions.get(nugget.change_set_id, eff)
                if existing_cs.status == "proposed":
                    epochs = await self.store.get_epochs()
                    return {
                        "nugget": nugget.model_dump(mode="json"),
                        "change_set": self.versions.view(existing_cs, eff),
                        "change_id": existing_cs.change_id,
                        "data_epoch": epochs.data_epoch,
                    }
            except NotFoundError:
                pass

        saved, cs_view, change_id = await self._propose_internal(
            nugget,
            eff,
            agent_id=agent_id,
            run_id=run_id,
        )
        epochs = await self.store.get_epochs()
        return {
            "nugget": saved.model_dump(mode="json"),
            "change_set": cs_view,
            "change_id": change_id,
            "data_epoch": epochs.data_epoch,
        }

    async def triage(
        self,
        nugget_id: str,
        *,
        action: Literal["approve", "reject", "archive"],
        principal: Principal,
        comment: str = "",
    ) -> dict[str, Any]:
        eff = await self._check_active_principal(principal)
        # Uniform 403 for non-stewards before lookup (zero existence leakage)
        if not is_steward_principal(eff):
            raise AuthorizationError("Steward privileges required to triage knowledge nuggets")

        nugget = await self.store.get_knowledge_nugget(nugget_id, principal=eff)
        if nugget is None:
            raise NotFoundError(f"Knowledge nugget not found: {nugget_id}")

        cs_view: dict[str, Any] | None = None
        synced_cs_id: str | None = None
        synced_cs_status: str | None = None
        new_status = nugget.status
        linked_cs_id = nugget.change_set_id

        if action == "approve":
            if nugget.status in ("rejected", "archived", "ratified"):
                raise ValidationError(f"Cannot approve nugget in status '{nugget.status}'")
            if nugget.submitted_by == eff.user_id:
                raise AuthorizationError(
                    "Dual-control required: submitter cannot self-approve their own nugget"
                )
            if self.versions is not None:
                if not linked_cs_id:
                    # Materialize a real ADR-007 ChangeSet attributed to the original submitter so
                    # ratifying an ingested nugget genuinely applies its redline under dual-control,
                    # strictly scoped to the nugget's own wall_side and read_acl_groups (never
                    # inheriting the approving steward's wall clearance or restricted groups).
                    proposer_groups = set(nugget.read_acl_groups)
                    if nugget.wall_side != WallSide.public_side and "firm-all" not in proposer_groups:
                        target_ki = (
                            await self._resolve_knowledge_item(nugget.knowledge_item_id, eff)
                            if nugget.knowledge_item_id
                            else None
                        )
                        if target_ki is None and nugget.skill_id:
                            sk_res = await self._resolve_skill_target(nugget.skill_id, eff)
                            target_ki = sk_res[1] if sk_res is not None else None
                        if target_ki is not None and "firm-all" in target_ki.read_acl_groups:
                            proposer_groups.add("firm-all")
                        elif target_ki is None and nugget.entity_key:
                            target_ent = await self.store.get_entity(nugget.entity_key, principal=eff)
                            if target_ent is not None and "firm-all" in target_ent.read_acl_groups:
                                proposer_groups.add("firm-all")
                    proposer = Principal(
                        user_id=nugget.submitted_by,
                        display_name=nugget.submitted_by,
                        email=f"{nugget.submitted_by}@nugget.local",
                        roles=frozenset(),
                        groups=frozenset(proposer_groups),
                        wall_side=nugget.wall_side,
                        auth_mode=eff.auth_mode,
                        actor_mode="service",
                        channel_mode="direct",
                        revoked=False,
                    )
                    nugget, _, linked_cs_id = await self._propose_internal(
                        nugget,
                        proposer,
                        preserve_target_acl=True,
                        allow_trusted_write_acl=True,
                    )
                await self.enforce_approval_dual_control(linked_cs_id, eff)
                cs = self.versions.get(linked_cs_id, eff)
                if cs.status == "proposed":
                    cs = await self.versions.approve(linked_cs_id, eff, comment)
                    if cs.status == "merged":
                        new_status = "ratified"
                        synced_cs_id = cs.change_id
                        synced_cs_status = cs.status
                        await self._notify_after_merge(cs)
                    else:
                        new_status = "proposed"
                elif cs.status == "merged":
                    new_status = "ratified"
                    synced_cs_id = cs.change_id
                    synced_cs_status = cs.status
                else:
                    raise ValidationError(
                        f"Cannot approve nugget: linked change set {cs.change_id} is {cs.status}"
                    )
                cs_view = self.versions.view(cs, eff)
            else:
                new_status = "ratified"
                cs_view = None
        elif action == "reject":
            if nugget.status in ("ratified", "archived", "rejected"):
                raise ValidationError(f"Cannot reject nugget in status '{nugget.status}'")
            if linked_cs_id and self.versions is not None:
                cs = self.versions.get(linked_cs_id, eff)
                if cs.status == "proposed":
                    cs = await self.versions.reject(linked_cs_id, eff, comment)
                elif cs.status == "merged":
                    raise ValidationError(
                        f"Cannot reject nugget: linked change set {cs.change_id} is already merged"
                    )
                if cs.status == "rejected":
                    synced_cs_id = cs.change_id
                    synced_cs_status = cs.status
                cs_view = self.versions.view(cs, eff)
            else:
                cs_view = None
            new_status = "rejected"
        elif action == "archive":
            if nugget.status == "archived":
                raise ValidationError("Nugget is already archived")
            if linked_cs_id and self.versions is not None:
                try:
                    cs = self.versions.get(linked_cs_id, eff)
                    if cs.status == "proposed":
                        cs = await self.versions.reject(
                            linked_cs_id, eff, comment or "Archived nugget"
                        )
                    if cs.status in ("merged", "rejected"):
                        synced_cs_id = cs.change_id
                        synced_cs_status = cs.status
                    cs_view = self.versions.view(cs, eff)
                except NotFoundError:
                    cs_view = None
            else:
                cs_view = None
            new_status = "archived"
        else:
            raise ValidationError(f"Unsupported triage action: {action}")

        updated = nugget.model_copy(
            update={"status": new_status, "change_set_id": linked_cs_id, "updated_at": utc_now()}
        )
        saved = await self.store.upsert_knowledge_nugget(updated)
        if synced_cs_id and synced_cs_status:
            await self.sync_status_for_change_set(synced_cs_id, synced_cs_status)
        epochs = await self.store.get_epochs()
        return {
            "nugget": saved.model_dump(mode="json"),
            "change_set": cs_view,
            "data_epoch": epochs.data_epoch,
        }

    async def enforce_approval_dual_control(
        self, change_id: str, principal: Principal
    ) -> None:
        """Fail closed if a nugget's original submitter attempts to self-approve its ChangeSet."""
        eff = await self._check_active_principal(principal)
        raw_lister = getattr(self.store, "list_knowledge_nuggets_raw", None)
        if raw_lister is not None:
            matches = await raw_lister(change_set_id=change_id)
        else:
            state = await self.store.export_state()
            matches = [
                n for n in state.get("knowledge_nuggets", []) if n.change_set_id == change_id
            ]
        for nug in matches:
            if nug.submitted_by == eff.user_id:
                raise AuthorizationError(
                    "Dual-control required: submitter cannot self-approve their own nugget"
                )

    async def sync_status_for_change_set(
        self, change_id: str, cs_status: str
    ) -> list[KnowledgeNugget]:
        """Synchronize linked KnowledgeNugget statuses when a ChangeSet is merged or rejected directly."""
        target_status = {"merged": "ratified", "rejected": "rejected"}.get(cs_status)
        if target_status is None:
            return []
        raw_lister = getattr(self.store, "list_knowledge_nuggets_raw", None)
        if raw_lister is not None:
            matches = await raw_lister(change_set_id=change_id)
        else:
            state = await self.store.export_state()
            matches = [
                n for n in state.get("knowledge_nuggets", []) if n.change_set_id == change_id
            ]
        updated_list: list[KnowledgeNugget] = []
        for nug in matches:
            if nug.status == target_status or nug.status == "archived":
                continue
            upd = nug.model_copy(update={"status": target_status, "updated_at": utc_now()})
            updated_list.append(await self.store.upsert_knowledge_nugget(upd))
        return updated_list

    async def _notify_after_merge(self, cs: ChangeSet) -> None:
        if self.skills is None:
            return
        for idx, item in enumerate(cs.items):
            wall = strictest_wall(item.wall_side_after, item.wall_side_before)
            rec = item.after or item.before or {}
            acl = list(
                item.read_acl_after
                or rec.get("read_acl_groups")
                or (["firm-all"] if wall == WallSide.public_side else ["compliance-oversight"])
            )
            mut_id = f"{cs.change_id}:{idx}:{item.record_type}"
            if item.record_type == "knowledge_item":
                tid = str(item.record_id or rec.get("item_id") or "")
                if tid:
                    await self.skills.notify_for_target_change(
                        target_type="knowledge_item",
                        target_id=tid,
                        change_kind="knowledge_item_updated",
                        summary=cs.title,
                        wall_side=wall,
                        read_acl_groups=acl,
                        topic_slugs=list(rec.get("topics") or []),
                        resources_list_changed=(rec.get("knowledge_kind") == "skill_procedure"),
                        mutation_id=mut_id,
                    )
            elif item.record_type == "claim":
                subj = str(rec.get("subject_id") or "")
                if subj:
                    await self.skills.notify_for_target_change(
                        target_type="entity",
                        target_id=subj,
                        change_kind="claim_written",
                        summary=cs.title,
                        wall_side=wall,
                        read_acl_groups=acl,
                        mutation_id=mut_id,
                    )
