"""FastMCP 4.2.6 Native Skills over MCP (SEP-2640) Provider & subscriptions/listen Gate (ADR-010).

Serves every caller-authorized institutional skill via `SkillCatalogProvider`:
- `skill://<slug>/SKILL.md` (procedure instructions & frontmatter metadata)
- `skill://<slug>/context/index.md` (deterministic index of pinned/subscribed context)
- `skill://<slug>/context/<sub_id>.md` (ACL-filtered, deterministically hashed subscribed context files)

Also provides a fail-closed `subscriptions/listen` middleware gate so callers cannot watch
change timing on skills or personal resources they are not authorized to read.
"""

from __future__ import annotations

import re
from typing import Any

from fastmcp import Skill
from fastmcp.server.dependencies import get_http_headers
from fastmcp.skills.provider import SkillCatalogProvider
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST, SubscriptionsListenRequestParams

from context_core.exceptions import AuthenticationError
from context_core.skill_context import SkillContextService, normalize_skill_slug

from context_mcp.runtime import LakeRuntime

_SAFE_SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_SAFE_FILE_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _safe_filename(raw: str) -> str:
    clean = _SAFE_FILE_RE.sub("-", (raw or "item").strip()).strip("-")
    return clean or "item"


def _valid_skill_name(slug: str) -> str | None:
    """Validate/normalize a slug to satisfy the Agent Skills name grammar (1-64 lowercase/digits/single hyphens)."""
    norm = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]+", "-", (slug or "").strip().lower())).strip("-")
    if not norm or len(norm) > 64 or not _SAFE_SKILL_NAME_RE.match(norm):
        return None
    return norm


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
        out: list[Skill] = []

        for sk in resolved_skills:
            name = _valid_skill_name(sk.slug)
            if name is None:
                continue

            # Pull authorized subscribed context without recording a receipt on catalog listing
            pack = await svc.pull_skill_context(
                sk.slug,
                principal,
                include_skill_md=False,
                record_receipt=False,
                tool_or_endpoint="mcp.skills_provider",
            )
            items = pack.get("items", [])

            files: dict[str, str] = {}
            index_lines = [
                f"# Subscribed Context Index: `{name}`",
                "",
                f"- **Wall Side:** `{principal.wall_side.value}`",
                f"- **Active Subscribed Items:** {len(items)}",
                "",
            ]
            if items:
                index_lines.append("| File | Type | Target | Mode | Label |")
                index_lines.append("|---|---|---|---|---|")
                for entry in items:
                    fname = f"context/{_safe_filename(entry['subscription_id'])}.md"
                    files[fname] = entry["markdown"]
                    pin_mode = (entry.get("pin") or {}).get("pin_mode", "live")
                    label = str(entry.get("label") or entry["target_id"]).replace("|", "/")
                    index_lines.append(
                        f"| `{fname}` | `{entry['target_type']}` | `{entry['target_id']}` | `{pin_mode}` | {label} |"
                    )
            else:
                index_lines.append("_No active authorized context subscriptions for this caller._")
            files["context/index.md"] = "\n".join(index_lines).strip() + "\n"

            base_body = (
                sk.item.body_markdown.strip()
                if sk.item is not None and sk.item.body_markdown.strip()
                else f"# {sk.display_name}\n\n{sk.description}"
            )
            instructions = (
                f"{base_body}\n\n"
                "## Subscribed Context Files\n\n"
                "Read `context/index.md` for pinned context files materialized for your access tier, "
                f"or call `pull_skill_context(skill_id=\"{name}\")` for live structured facts, conflicts, and receipts.\n"
            )

            meta = dict(sk.item.metadata) if sk.item is not None else {}
            frontmatter: dict[str, Any] = {
                "version": str(meta.get("version") or "1.0.0"),
                "wall_side": sk.wall_side.value,
                "include_tools": list(meta.get("include_tools") or []),
                "subscribed_count": len(items),
            }
            desc = (sk.description or f"Enterprise Context Lake skill {name}").strip()[:1024]
            out.append(
                Skill(
                    name=name,
                    description=desc,
                    instructions=instructions,
                    files=files,
                    frontmatter=frontmatter,
                )
            )
        return out


async def check_subscription_uri_access(
    runtime: LakeRuntime, uri: str
) -> bool:
    """Return True iff the current caller is authorized to watch change notifications on `uri`."""
    try:
        headers = get_http_headers(include_all=True) or None
        principal = await runtime.resolve_principal(headers)
    except AuthenticationError:
        return False
    except Exception:
        return False

    if uri == "context://memory/me":
        return bool(runtime.policy.is_memory_allowed(principal))

    if uri.startswith("context://skills/"):
        rest = uri.removeprefix("context://skills/")
        slug = rest.split("/", 1)[0]
        if not slug:
            return False
        svc = get_skill_service(runtime)
        return (await svc.resolve_skill(normalize_skill_slug(slug), principal)) is not None

    if uri.startswith("skill://"):
        rest = uri.removeprefix("skill://")
        slug = rest.split("/", 1)[0]
        if not slug:
            return False
        svc = get_skill_service(runtime)
        return (await svc.resolve_skill(normalize_skill_slug(slug), principal)) is not None

    # Fail closed for unknown/unregistered resource URIs
    return False


def make_subscriptions_listen_gate(runtime: LakeRuntime) -> Any:
    """Build an MCP SDK v2 ServerMiddleware gating `subscriptions/listen` against PolicyPort.

    Prevents timing/existence leaks: if ANY requested resource URI is unauthorized for the
    caller, rejects the entire listen request with a uniform error naming no URI.
    """

    async def gate_subscriptions_listen(ctx: Any, call_next: Any) -> Any:
        if getattr(ctx, "method", None) == "subscriptions/listen":
            raw_params = getattr(ctx, "params", None) or {}
            try:
                params = SubscriptionsListenRequestParams.model_validate(raw_params, by_name=False)
            except Exception as exc:
                raise MCPError(INVALID_REQUEST, "invalid subscriptions/listen parameters") from exc
            uris = list(params.notifications.resource_subscriptions or ())
            if uris:
                for uri in uris:
                    allowed = await check_subscription_uri_access(runtime, str(uri))
                    if not allowed:
                        raise MCPError(
                            INVALID_REQUEST,
                            "not permitted to watch the requested resources",
                        )
        return await call_next(ctx)

    return gate_subscriptions_listen
