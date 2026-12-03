"""FastMCP 4.2.6 Native Skills over MCP (SEP-2640) Provider & subscriptions/listen Gate (ADR-010).

Serves every caller-authorized institutional skill via `SkillCatalogProvider`:
- `skill://<slug>/SKILL.md` (procedure instructions & frontmatter metadata)
- `skill://<slug>/references/*` & `templates/*` (built-in and companion files)
- `skill://<slug>/context/index.md` (deterministic index of pinned/subscribed context)
- `skill://<slug>/context/<sub_id>.md` (ACL-filtered, deterministically hashed subscribed context files)

Also provides a fail-closed `subscriptions/listen` middleware gate so callers cannot watch
change timing on skills or personal resources they are not authorized to read.
"""

from __future__ import annotations

import logging
import math
import re
from pathlib import PureWindowsPath
from typing import Any
from urllib.parse import unquote

from fastmcp import Skill
from fastmcp.server.dependencies import get_http_headers
from fastmcp.skills.provider import SkillCatalogProvider
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST, SubscriptionsListenRequestParams

from context_core.builtin_skills import (
    coerce_include_tools,
    get_builtin_skill_companion_files,
    strip_leading_frontmatter,
)
from context_core.compression import normalize_lf_text
from context_core.exceptions import AuthenticationError
from context_core.models import Principal
from context_core.skill_context import (
    SkillContextService,
    normalize_skill_slug,
    render_skill_context_files,
)

from context_mcp.runtime import LakeRuntime

logger = logging.getLogger(__name__)

_SAFE_SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_SAFE_FILE_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_RESERVED_COMPANION_ROOTS = frozenset({"skill.md", "_manifest", "manifest.json", "context"})


def _safe_filename(raw: str) -> str:
    clean = _SAFE_FILE_RE.sub("-", (raw or "item").strip()).strip("-")
    return clean or "item"


def _valid_skill_name(slug: str) -> str | None:
    """Validate/normalize a slug to satisfy the Agent Skills name grammar (1-64 lowercase/digits/single hyphens)."""
    norm = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]+", "-", (slug or "").strip().lower())).strip("-")
    if not norm or len(norm) > 64 or not _SAFE_SKILL_NAME_RE.match(norm):
        return None
    return norm


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def _is_clean_relative_path(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    if _has_control_chars(path) or any(ch.isspace() for ch in path):
        return False
    if path.startswith("/") or "\\" in path or "?" in path or "#" in path or "%" in path:
        return False
    if PureWindowsPath(path).drive:
        return False
    segments = path.split("/")
    return all(seg not in ("", ".", "..") for seg in segments)


def _is_valid_relative_subpath(path: str) -> bool:
    """Validate a POSIX relative skill sub-path (no traversal, encoding, query/fragment, drive letters, backslashes, or control chars)."""
    if not _is_clean_relative_path(path):
        return False
    # Defense in depth: verify iterative URL decoding cannot introduce forbidden segments or chars
    decoded = path
    for _ in range(5):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
        if not _is_clean_relative_path(decoded):
            return False
    return True


def _is_valid_companion_path(path: str) -> bool:
    """Validate a companion file relative path, excluding reserved SKILL.md/_manifest/manifest.json/context roots."""
    if not _is_valid_relative_subpath(path):
        return False
    first_seg = path.split("/", 1)[0].strip().lower()
    if first_seg in _RESERVED_COMPANION_ROOTS:
        return False
    return True


def _drop_dir_collisions(files: dict[str, str]) -> dict[str, str]:
    """Drop entries whose path collides with a directory prefix of another entry."""
    dir_prefixes: set[str] = set()
    for rel_path in files:
        parts = rel_path.split("/")
        for idx in range(1, len(parts)):
            dir_prefixes.add("/".join(parts[:idx]))
    return {k: v for k, v in sorted(files.items()) if k not in dir_prefixes}


def _strip_leading_frontmatter(markdown: str) -> str:
    """Defensively strip all leading YAML frontmatter fences so Skill.__init__ never doubles them."""
    return strip_leading_frontmatter(markdown)


def _json_safe_frontmatter_value(value: Any) -> Any:
    """Recursively coerce a frontmatter value into FastMCP SkillFrontmatter-safe JSON primitives."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (list, tuple)):
        return [_json_safe_frontmatter_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _json_safe_frontmatter_value(v) for k, v in value.items()}
    return str(value)


def _collect_companion_files(slug: str, item_metadata: dict[str, Any]) -> dict[str, str]:
    """Merge packaged built-in companion files with optional dict-typed inline metadata files."""
    merged: dict[str, str] = {}
    for rel_path, content in get_builtin_skill_companion_files(slug).items():
        if not isinstance(rel_path, str) or _has_control_chars(rel_path) or rel_path != rel_path.strip():
            continue
        if _is_valid_companion_path(rel_path):
            lf_text = normalize_lf_text(str(content))
            if lf_text and not lf_text.endswith("\n"):
                lf_text = lf_text + "\n"
            merged[rel_path] = lf_text

    raw_inline = item_metadata.get("companion_files")
    if isinstance(raw_inline, dict):
        for raw_path, raw_content in sorted(raw_inline.items(), key=lambda pair: str(pair[0])):
            if not isinstance(raw_path, str) or not isinstance(raw_content, str):
                continue
            if _has_control_chars(raw_path) or raw_path != raw_path.strip():
                continue
            if not _is_valid_companion_path(raw_path):
                continue
            lf_text = normalize_lf_text(raw_content)
            if lf_text and not lf_text.endswith("\n"):
                lf_text = lf_text + "\n"
            merged[raw_path] = lf_text

    return _drop_dir_collisions(merged)


def get_skill_service(runtime: LakeRuntime) -> SkillContextService:
    """Return the runtime's SkillContextService (creating a fallback instance if not pre-wired)."""
    svc = runtime.extra.get("skills")
    if isinstance(svc, SkillContextService):
        return svc
    versions_getter = runtime.extra.get("versions")
    wiki_obj = runtime.extra.get("wiki")
    event_log_obj = runtime.extra.get("event_log")
    svc = SkillContextService(
        get_store=lambda: runtime.store,
        get_policy=lambda: runtime.policy,
        get_versions=versions_getter if callable(versions_getter) else (lambda: versions_getter),
        get_wiki=wiki_obj if callable(wiki_obj) else (lambda: wiki_obj),
        get_event_log=event_log_obj if callable(event_log_obj) else (lambda: event_log_obj),
    )
    runtime.extra["skills"] = svc
    return svc


class LakeSkillProvider(SkillCatalogProvider):
    """Dynamic per-caller FastMCP 4.2 SkillCatalogProvider backed by Enterprise Context Lake.

    Every MCP request resolves the caller's Principal and materializes ONLY authorized skills
    and ONLY authorized subscribed context files. All generated files omit volatile timestamps
    and random receipt IDs so SHA-256 digests remain deterministic between `skills/list` /
    `skills/get` and `resources/read` while underlying data is unchanged.
    """

    def __init__(self, runtime: LakeRuntime) -> None:
        super().__init__()
        self._runtime = runtime

    async def load_skills(self) -> list[Skill]:
        try:
            headers = get_http_headers(include_all=True) or None
            principal = await self._runtime.resolve_principal(headers)
        except Exception:
            return []

        svc = get_skill_service(self._runtime)
        resolved_skills = await svc.list_skills(principal)

        candidates: list[tuple[str, Any]] = []
        for sk in resolved_skills:
            name = _valid_skill_name(sk.slug)
            if name is None:
                continue
            candidates.append((name, sk))

        # Deterministically deduplicate by normalized name so exact canonical slugs always win
        # over lossy normalized aliases (e.g., curator-companion over curator_companion).
        candidates.sort(
            key=lambda pair: (
                pair[0],
                pair[1].slug != pair[0],
                pair[1].slug,
                pair[1].item.item_id if pair[1].item is not None else "",
            )
        )
        deduped: list[tuple[str, Any]] = []
        seen_names: set[str] = set()
        for name, sk in candidates:
            if name in seen_names:
                logger.warning(
                    "Skipping duplicate normalized skill %r (collides with %r) in LakeSkillProvider.load_skills",
                    sk.slug,
                    name,
                )
                continue
            seen_names.add(name)
            deduped.append((name, sk))

        out: list[Skill] = []
        for name, sk in deduped:
            try:
                # Pull authorized subscribed context without recording a receipt on catalog listing
                pack = await svc.pull_skill_context(
                    sk.slug,
                    principal,
                    include_skill_md=False,
                    record_receipt=False,
                    tool_or_endpoint="mcp.skills_provider",
                )
                items = pack.get("items", [])

                meta = dict(sk.item.metadata) if sk.item is not None else {}
                # Directory collision pruning runs strictly on companion files BEFORE merging reserved context/* files
                companion_files = _collect_companion_files(name, meta)
                context_files = render_skill_context_files(name, principal, pack)

                files: dict[str, str] = {}
                for rel_path, content in companion_files.items():
                    files[rel_path] = normalize_lf_text(content)
                for rel_path, content in context_files.items():
                    files[rel_path] = normalize_lf_text(content)
                files = dict(sorted(files.items()))

                stripped_body = (
                    _strip_leading_frontmatter(sk.item.body_markdown)
                    if sk.item is not None and sk.item.body_markdown.strip()
                    else ""
                )
                base_body = stripped_body or f"# {sk.display_name}\n\n{sk.description}"
                instructions = normalize_lf_text(
                    f"{base_body}\n\n"
                    "## Subscribed Context Files\n\n"
                    "Read `context/index.md` for pinned context files materialized for your access tier, "
                    f'or call `pull_skill_context(skill_id="{name}")` for live structured facts, conflicts, and receipts.\n'
                )

                frontmatter: dict[str, Any] = {
                    "version": str(meta.get("version") or "1.0.0"),
                    "wall_side": sk.wall_side.value,
                    "read_acl_groups": [str(g) for g in sk.read_acl_groups],
                    "include_tools": coerce_include_tools(meta.get("include_tools")),
                    "subscribed_count": len(items),
                }
                extra_meta: dict[str, Any] = {}
                for key in ("zero_credentials", "harness_bundle", "harness_targets"):
                    if key in meta:
                        extra_meta[key] = _json_safe_frontmatter_value(meta[key])
                if extra_meta:
                    frontmatter["metadata"] = extra_meta

                desc = normalize_lf_text(
                    sk.description or f"Enterprise Context Lake skill {name}"
                ).strip()[:1024]
                out.append(
                    Skill(
                        name=name,
                        description=desc,
                        instructions=instructions,
                        files=files,
                        frontmatter=frontmatter,
                    )
                )
            except Exception as exc:
                logger.warning(
                    "Skipping malformed skill %r in LakeSkillProvider.load_skills: %s",
                    sk.slug,
                    exc,
                )
                continue
        return out


async def _resolve_active_caller(runtime: LakeRuntime) -> Principal | None:
    """Resolve the active non-revoked caller Principal, or return None on auth/revocation failure."""
    try:
        headers = get_http_headers(include_all=True) or None
        principal = await runtime.resolve_principal(headers)
        if principal.revoked or await runtime.store.is_principal_revoked(principal.user_id):
            return None
        return principal
    except AuthenticationError:
        return None
    except Exception:
        return None


def _is_valid_uri_slug(slug: str) -> bool:
    if not slug or slug in (".", ".."):
        return False
    if slug != slug.strip() or any(ch.isspace() for ch in slug):
        return False
    if _has_control_chars(slug):
        return False
    if any(ch in slug for ch in ("/", "\\", "?", "#", "%")):
        return False
    return True


async def check_subscription_uri_access(
    runtime: LakeRuntime,
    uri: str,
    *,
    principal: Principal | None = None,
) -> bool:
    """Return True iff the current caller is authorized to watch change notifications on `uri`."""
    eff = principal if principal is not None else await _resolve_active_caller(runtime)
    if eff is None:
        return False
    if eff.revoked or await runtime.store.is_principal_revoked(eff.user_id):
        return False

    if not isinstance(uri, str) or not uri or _has_control_chars(uri):
        return False

    if uri == "context://memory/me":
        return bool(runtime.policy.is_memory_allowed(eff))

    if uri.startswith("context://skills/"):
        rest = uri.removeprefix("context://skills/")
        if not rest or "?" in rest or "#" in rest or "%" in rest or "\\" in rest:
            return False
        parts = rest.split("/", 1)
        slug = parts[0]
        if not _is_valid_uri_slug(slug):
            return False
        if len(parts) == 2:
            if not parts[1] or not _is_valid_relative_subpath(parts[1]):
                return False
        svc = get_skill_service(runtime)
        return (await svc.resolve_skill(normalize_skill_slug(slug), eff)) is not None

    if uri.startswith("skill://"):
        rest = uri.removeprefix("skill://")
        if not rest or "?" in rest or "#" in rest or "%" in rest or "\\" in rest:
            return False
        parts = rest.split("/", 1)
        slug = parts[0]
        if not _is_valid_uri_slug(slug):
            return False
        if len(parts) == 2:
            if not parts[1]:
                return False
            if parts[1] != "_manifest" and not _is_valid_relative_subpath(parts[1]):
                return False
        svc = get_skill_service(runtime)
        return (await svc.resolve_skill(normalize_skill_slug(slug), eff)) is not None

    # Fail closed for unknown/unregistered resource URIs
    return False


def make_subscriptions_listen_gate(runtime: LakeRuntime) -> Any:
    """Build an MCP SDK v2 ServerMiddleware gating `subscriptions/listen` against PolicyPort.

    Prevents timing/existence leaks: unconditionally enforces caller authentication & revocation
    on every `subscriptions/listen` request (even with empty `resourceSubscriptions`), and if ANY
    requested resource URI is unauthorized for the caller, rejects the entire listen request with
    a uniform error naming no URI.
    """

    async def gate_subscriptions_listen(ctx: Any, call_next: Any) -> Any:
        if getattr(ctx, "method", None) == "subscriptions/listen":
            raw_params = getattr(ctx, "params", None) or {}
            try:
                params = SubscriptionsListenRequestParams.model_validate(raw_params, by_name=False)
            except Exception as exc:
                raise MCPError(INVALID_REQUEST, "invalid subscriptions/listen parameters") from exc
            principal = await _resolve_active_caller(runtime)
            if principal is None:
                raise MCPError(
                    INVALID_REQUEST,
                    "not permitted to watch the requested resources",
                )
            uris = list(params.notifications.resource_subscriptions or ())
            if uris:
                for uri in uris:
                    allowed = await check_subscription_uri_access(
                        runtime, str(uri), principal=principal
                    )
                    if not allowed:
                        raise MCPError(
                            INVALID_REQUEST,
                            "not permitted to watch the requested resources",
                        )
        return await call_next(ctx)

    return gate_subscriptions_listen
