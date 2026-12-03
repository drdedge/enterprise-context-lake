"""REST endpoints for skill context subscriptions, one-call pulls, change polling, and governed push (ADR-010)."""

from __future__ import annotations

import io
import ipaddress
import json
import os
import re
import zipfile
from pathlib import PureWindowsPath
from typing import Any, Literal
from urllib.parse import quote, urlparse

import yaml
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from context_agents.subscription_approver import (
    BoundedSubscriptionApprovalAgent,
    SubscriptionApprovalBoundsPatch,
)
from context_core.builtin_skills import (
    coerce_include_tools,
    get_builtin_skill_companion_files,
    strip_leading_frontmatter,
)
from context_core.compression import lf_sha256_text, normalize_lf_text
from context_core.events import describe_event_catalog
from context_core.exceptions import AuthorizationError, NotFoundError
from context_core.models import Principal, SkillSubscriptionInput
from context_core.skill_context import (
    ResolvedSkill,
    SkillContextService,
    SkillPushInput,
    render_skill_context_files,
)

from context_api.routes import _current_principal, _get_ctx, _is_steward, _wants_markdown

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])
events_router = APIRouter(prefix="/api/v1/events", tags=["events"])

_DEFAULT_PUBLIC_BASE_URL = "http://localhost:8000"
_SAFE_HOST_RE = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_DANGEROUS_URL_CHARS = frozenset(' \t\r\n\x00;"\'`$\\|&<>')
_DETERMINISTIC_ZIP_DT = (2026, 1, 1, 0, 0, 0)
_RESERVED_COMPANION_ROOTS = frozenset({"skill.md", "_manifest", "manifest.json", "context"})


def _skill_service(request: Request) -> SkillContextService:
    ctx = _get_ctx(request)
    return ctx.skills


def _approval_agent(request: Request) -> BoundedSubscriptionApprovalAgent:
    ctx = _get_ctx(request)
    return ctx.subscription_approver


def _require_steward(principal: Principal) -> None:
    if principal.revoked:
        raise AuthorizationError("Principal is revoked")
    if not _is_steward(principal):
        raise AuthorizationError("Steward role is required to operate or configure the approval agent")


def _change_source(request: Request, default: str = "api") -> str:
    src = (request.headers.get("x-change-source") or "").strip().lower()
    if src in ("ui", "api", "harness", "agent", "skill", "upload", "import"):
        return src
    return default


class ApprovalAgentRunBody(BaseModel):
    """Parameters for triggering a bounded approval sweep."""

    dry_run: bool = False
    reset_cursor: bool = False
    include_open_backlog: bool = True


@router.get("")
async def list_skills(
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """List caller-authorized skills with subscription counts and FastMCP 4.2 URIs."""
    svc = _skill_service(request)
    skills = await svc.list_skills(principal)
    out: list[dict[str, Any]] = []
    for sk in skills:
        subs = await svc.list_subscriptions(sk.slug, principal)
        meta = sk.item.metadata if sk.item else {}
        out.append(
            {
                "skill_id": sk.slug,
                "display_name": sk.display_name,
                "description": sk.description,
                "wall_side": sk.wall_side.value,
                "zero_credentials": bool(meta.get("zero_credentials", False)),
                "include_tools": coerce_include_tools(meta.get("include_tools")),
                "subscription_count": len(subs["subscriptions"]),
                "pending_proposal_count": len(subs["pending_proposals"]),
                "resource_uris": subs["resource_uris"],
            }
        )
    return {"skills": out, "total": len(out)}


@router.get("/proposals")
async def list_all_skill_subscription_proposals(
    request: Request,
    skill_id: str | None = Query(default=None),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """List all pending `skill_subscription` change-set proposals visible to the caller."""
    ctx = _get_ctx(request)
    vc = getattr(ctx.registry, "versions", None)
    if vc is None:
        return {"proposals": [], "total": 0}
    raw_list = vc.list_visible(principal, statuses=["proposed"], include_implicit=False, limit=200)
    out: list[dict[str, Any]] = []
    for cs in raw_list:
        sub_items = [it for it in cs.items if it.record_type == "skill_subscription"]
        if not sub_items:
            continue
        first_rec = sub_items[0].after or sub_items[0].before or sub_items[0].payload or {}
        rec_skill = str(first_rec.get("skill_id") or "")
        if skill_id and rec_skill.lower() != skill_id.strip().lower():
            continue
        view = vc.view(cs, principal)
        view["skill_id"] = rec_skill or None
        view["target_type"] = first_rec.get("target_type")
        view["target_id"] = first_rec.get("target_id")
        view["op"] = sub_items[0].op
        view["wall_side"] = sub_items[0].wall_side_after or sub_items[0].wall_side_before or first_rec.get("wall_side")
        out.append(view)
    return {"proposals": out, "total": len(out)}


@router.get("/approval-agent")
async def get_approval_agent_status(
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Inspect Bounded Subscription Approval Agent identity, policy bounds, cursor, and recent decisions."""
    del principal
    return _approval_agent(request).status()


@router.post("/approval-agent/run")
async def run_approval_agent_sweep(
    body: ApprovalAgentRunBody,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Run a bounded approval sweep over `lake.proposal.created` (`record_types=['skill_subscription']`)."""
    _require_steward(principal)
    agent = _approval_agent(request)
    res = await agent.run_once(
        dry_run=body.dry_run,
        reset_cursor=body.reset_cursor,
        include_open_backlog=body.include_open_backlog,
    )
    if res.get("approved", 0) > 0:
        _get_ctx(request).bundle_cache.clear()
    return res


@router.put("/approval-agent/bounds")
async def update_approval_agent_bounds(
    body: SubscriptionApprovalBoundsPatch,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Update bounded policy thresholds (public_side-only barrier remains strictly enforced)."""
    _require_steward(principal)
    agent = _approval_agent(request)
    updated = agent.update_bounds(body)
    return {"bounds": updated.model_dump(mode="json"), "agent_id": agent.principal.user_id}


@router.get("/{skill_id}")
async def get_skill_detail(
    skill_id: str,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Read an authorized skill procedure, active subscriptions, and pending subscription proposals."""
    svc = _skill_service(request)
    sk = await svc.resolve_skill(skill_id, principal)
    if sk is None:
        raise NotFoundError(f"Skill not found: {skill_id}")
    subs = await svc.list_subscriptions(sk.slug, principal)
    meta = dict(sk.item.metadata) if sk.item is not None else {}
    return {
        "skill_id": sk.slug,
        "display_name": sk.display_name,
        "description": sk.description,
        "wall_side": sk.wall_side.value,
        "zero_credentials": bool(meta.get("zero_credentials", False)),
        "include_tools": coerce_include_tools(meta.get("include_tools")),
        "body_markdown": sk.item.body_markdown if sk.item is not None else "",
        "metadata": meta,
        "resource_uris": subs["resource_uris"],
        "subscriptions": subs["subscriptions"],
        "pending_proposals": subs["pending_proposals"],
    }


def _safe_base_url(request: Request) -> str:
    """Derive a sanitized ``scheme://host[:port]`` base URL resistant to Host-header injection."""
    env_url = (os.environ.get("CONTEXT_LAKE_PUBLIC_URL") or "").strip()
    if env_url:
        candidate = env_url
    else:
        raw_host = request.headers.get("host") or ""
        if any(ch in _DANGEROUS_URL_CHARS for ch in raw_host):
            return _DEFAULT_PUBLIC_BASE_URL
        candidate = str(request.base_url).strip()

    if not candidate or any(ch in _DANGEROUS_URL_CHARS for ch in candidate):
        return _DEFAULT_PUBLIC_BASE_URL

    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except ValueError:
        return _DEFAULT_PUBLIC_BASE_URL

    if parsed.scheme not in ("http", "https"):
        return _DEFAULT_PUBLIC_BASE_URL
    if parsed.username or parsed.password:
        return _DEFAULT_PUBLIC_BASE_URL

    host = (parsed.hostname or "").strip()
    if not host:
        return _DEFAULT_PUBLIC_BASE_URL

    formatted_host: str
    if len(host) <= 253 and _SAFE_HOST_RE.match(host):
        formatted_host = host
    else:
        if "%" in host:
            return _DEFAULT_PUBLIC_BASE_URL
        try:
            addr = ipaddress.IPv6Address(host)
            if addr.scope_id is not None:
                return _DEFAULT_PUBLIC_BASE_URL
            formatted_host = f"[{host}]"
        except ValueError:
            return _DEFAULT_PUBLIC_BASE_URL

    if port is not None and not (1 <= port <= 65535):
        return _DEFAULT_PUBLIC_BASE_URL

    return f"{parsed.scheme}://{formatted_host}{f':{port}' if port else ''}"


def _sanitize_archive_slug(slug: str) -> str:
    """Produce a strictly safe archive/filename slug with no dots, slashes, or traversal tokens."""
    clean = _SAFE_SLUG_RE.sub("-", (slug or "").strip().lower()).strip("-")
    if not clean or clean in (".", "..") or ".." in clean:
        return "skill"
    return clean


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _is_valid_bundle_companion_path(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    if _has_control_chars(path) or path != path.strip():
        return False
    if path.startswith("/") or "\\" in path:
        return False
    if PureWindowsPath(path).drive:
        return False
    segments = path.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return False
    if segments[0].strip().lower() in _RESERVED_COMPANION_ROOTS:
        return False
    return True


def _drop_bundle_dir_collisions(files: dict[str, str]) -> dict[str, str]:
    dir_prefixes: set[str] = set()
    for rel_path in files:
        parts = rel_path.split("/")
        for idx in range(1, len(parts)):
            dir_prefixes.add("/".join(parts[:idx]))
    return {k: v for k, v in sorted(files.items()) if k not in dir_prefixes}


def _strip_leading_frontmatter_for_bundle(markdown: str) -> str:
    return strip_leading_frontmatter(markdown)


def _synthesize_bundle_skill_md(sk: ResolvedSkill, meta: dict[str, Any]) -> str:
    """Synthesize LF-normalized Agent Skills SKILL.md with YAML frontmatter + body."""
    fm_meta: dict[str, Any] = {
        "include_tools": coerce_include_tools(meta.get("include_tools")),
    }
    for key in ("zero_credentials", "harness_bundle", "harness_targets"):
        if key in meta:
            fm_meta[key] = meta[key]

    fm: dict[str, Any] = {
        "name": sk.slug,
        "display_name": sk.display_name,
        "description": normalize_lf_text(sk.description).strip()[:1024],
        "scope": str(meta.get("scope") or "skill"),
        "wall_side": sk.wall_side.value,
        "read_acl_groups": [str(g) for g in sk.read_acl_groups],
        "version": str(meta.get("version") or "1.0.0"),
        "metadata": fm_meta,
    }
    stripped_body = (
        _strip_leading_frontmatter_for_bundle(sk.item.body_markdown)
        if sk.item is not None and sk.item.body_markdown.strip()
        else ""
    )
    raw_body = stripped_body or f"# {sk.display_name}\n\n{sk.description}"
    yaml_header = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
    return normalize_lf_text(f"---\n{yaml_header}\n---\n\n{raw_body}\n")


def _build_install_guides(slug: str, safe_slug: str, base_url: str) -> dict[str, dict[str, Any]]:
    url_slug = quote(slug, safe="-_")
    deepagents_path_literal = json.dumps(f"/skills/{safe_slug}/SKILL.md")
    return {
        "claude_code": {
            "title": "Claude Code",
            "target_path": f".claude/skills/{safe_slug}/",
            "commands": [
                f'mkdir -p .claude/skills && curl -fsSL "{base_url}/api/v1/skills/{url_slug}/bundle?format=zip" -o /tmp/{safe_slug}-skill.zip && unzip -oq /tmp/{safe_slug}-skill.zip -d .claude/skills/',
                f'claude mcp add --transport http context-lake "{base_url}/mcp"',
            ],
            "config_snippet": json.dumps(
                {
                    "mcpServers": {
                        "enterprise-context-lake": {
                            "type": "http",
                            "url": f"{base_url}/mcp",
                            "headers": {"Authorization": "Bearer ${CONTEXT_LAKE_TOKEN}"},
                        }
                    }
                },
                indent=2,
            ),
        },
        "cursor": {
            "title": "Cursor",
            "target_path": f".cursor/skills/{safe_slug}/",
            "commands": [
                f'mkdir -p .cursor/skills && curl -fsSL "{base_url}/api/v1/skills/{url_slug}/bundle?format=zip" -o /tmp/{safe_slug}-skill.zip && unzip -oq /tmp/{safe_slug}-skill.zip -d .cursor/skills/',
            ],
            "config_snippet": json.dumps(
                {
                    "mcpServers": {
                        "enterprise-context-lake": {
                            "url": f"{base_url}/mcp",
                            "headers": {"Authorization": "Bearer ${CONTEXT_LAKE_TOKEN}"},
                        }
                    }
                },
                indent=2,
            ),
        },
        "deepagents": {
            "title": "DeepAgents",
            "target_path": f"/skills/{safe_slug}/SKILL.md",
            "commands": [
                f"# Mounted automatically at /skills/{safe_slug}/SKILL.md via create_context_composite_backend(store, policy, principal)",
            ],
            "config_snippet": (
                "from context_agents import create_context_composite_backend\n"
                "backend = create_context_composite_backend(store, policy, principal)\n"
                f"skill_doc = await backend.aread({deepagents_path_literal})\n"
            ),
        },
        "codex": {
            "title": "Codex / Generic MCP",
            "target_path": f".codex/skills/{safe_slug}/",
            "commands": [
                f'mkdir -p .codex/skills && curl -fsSL "{base_url}/api/v1/skills/{url_slug}/bundle?format=zip" -o /tmp/{safe_slug}-skill.zip && unzip -oq /tmp/{safe_slug}-skill.zip -d .codex/skills/',
                f"# Or read natively via FastMCP 4.2 SkillsClientExtension: skill://{safe_slug}/SKILL.md",
            ],
            "config_snippet": json.dumps(
                {
                    "mcpServers": {
                        "enterprise-context-lake": {
                            "transport": "streamable-http",
                            "url": f"{base_url}/mcp",
                            "skill_uri": f"skill://{safe_slug}/SKILL.md",
                            "headers": {"Authorization": "Bearer ${CONTEXT_LAKE_TOKEN}"},
                        }
                    }
                },
                indent=2,
            ),
        },
    }


@router.get("/{skill_id}/bundle", response_model=None)
async def get_skill_bundle_endpoint(
    skill_id: str,
    request: Request,
    format: Literal["json", "zip"] = Query(default="json"),
    principal: Principal = Depends(_current_principal),
) -> Any:
    """Download or inspect a caller-authorized skill bundle (JSON with install guides or deterministic ZIP)."""
    svc = _skill_service(request)
    sk = await svc.resolve_skill(skill_id, principal)
    if sk is None:
        raise NotFoundError(f"Skill not found: {skill_id}")

    slug = sk.slug
    safe_slug = _sanitize_archive_slug(slug)
    meta = dict(sk.item.metadata) if sk.item is not None else {}
    zero_credentials = bool(meta.get("zero_credentials", False))
    skill_uri = f"skill://{slug}/SKILL.md"
    skill_md = _synthesize_bundle_skill_md(sk, meta)

    # Prune directory collisions ONLY on companion files before merging reserved SKILL.md / context/* files
    companion_map: dict[str, str] = {}
    for rel_path, content in get_builtin_skill_companion_files(slug).items():
        if not isinstance(rel_path, str) or _has_control_chars(rel_path) or rel_path != rel_path.strip():
            continue
        if _is_valid_bundle_companion_path(rel_path):
            lf_content = normalize_lf_text(str(content))
            if lf_content and not lf_content.endswith("\n"):
                lf_content = lf_content + "\n"
            companion_map[rel_path] = lf_content

    raw_inline = meta.get("companion_files")
    if isinstance(raw_inline, dict):
        for raw_path, raw_content in sorted(raw_inline.items(), key=lambda pair: str(pair[0])):
            if not isinstance(raw_path, str) or not isinstance(raw_content, str):
                continue
            if _has_control_chars(raw_path) or raw_path != raw_path.strip():
                continue
            if _is_valid_bundle_companion_path(raw_path):
                lf_content = normalize_lf_text(raw_content)
                if lf_content and not lf_content.endswith("\n"):
                    lf_content = lf_content + "\n"
                companion_map[raw_path] = lf_content

    clean_companions = _drop_bundle_dir_collisions(companion_map)

    file_map: dict[str, str] = {"SKILL.md": skill_md}
    file_map.update(clean_companions)

    pack = await svc.pull_skill_context(
        slug,
        principal,
        include_skill_md=False,
        record_receipt=False,
        tool_or_endpoint="api.skills.bundle",
    )
    for rel_path, content in render_skill_context_files(slug, principal, pack).items():
        file_map[rel_path] = normalize_lf_text(content)

    files_list: list[dict[str, Any]] = []
    for rel_path, content in sorted(file_map.items()):
        lf_content = normalize_lf_text(content)
        files_list.append(
            {
                "path": rel_path,
                "content": lf_content,
                "sha256": lf_sha256_text(lf_content),
                "bytes": len(lf_content.encode("utf-8")),
            }
        )

    if format == "zip":
        manifest_obj = {
            "digest_algorithm": "sha256-lf",
            "display_name": sk.display_name,
            "files": [
                {
                    "archive_path": f"{safe_slug}/{entry['path']}",
                    "bytes": entry["bytes"],
                    "path": entry["path"],
                    "sha256": entry["sha256"],
                }
                for entry in files_list
            ],
            "schema_version": "1.0",
            "skill_id": slug,
            "skill_uri": skill_uri,
            "wall_side": sk.wall_side.value,
            "zero_credentials": zero_credentials,
        }
        manifest_json = normalize_lf_text(json.dumps(manifest_obj, indent=2, sort_keys=True) + "\n")

        archive_entries: list[tuple[str, bytes]] = [
            (f"{safe_slug}/{entry['path']}", entry["content"].encode("utf-8"))
            for entry in files_list
        ]
        archive_entries.append((f"{safe_slug}/manifest.json", manifest_json.encode("utf-8")))
        archive_entries.sort(key=lambda pair: pair[0])

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for archive_path, raw_bytes in archive_entries:
                zi = zipfile.ZipInfo(filename=archive_path, date_time=_DETERMINISTIC_ZIP_DT)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o644 << 16
                zf.writestr(zi, raw_bytes)

        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_slug}-skill.zip"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    base_url = _safe_base_url(request)
    return {
        "skill_id": slug,
        "display_name": sk.display_name,
        "description": sk.description,
        "wall_side": sk.wall_side.value,
        "zero_credentials": zero_credentials,
        "skill_uri": skill_uri,
        "skill_md": skill_md,
        "files": files_list,
        "install_guides": _build_install_guides(slug, safe_slug, base_url),
    }


@router.get("/{skill_id}/context", response_model=None)
async def pull_skill_context_endpoint(
    skill_id: str,
    request: Request,
    since_epoch: int | None = Query(default=None),
    channel: Literal["dev", "staging", "production"] | None = Query(default=None),
    release: int | None = Query(default=None),
    as_of: str | None = Query(default=None),
    recorded_as_of: str | None = Query(default=None),
    include_skill_md: bool = Query(default=True),
    format: Literal["json", "markdown"] | None = Query(default=None),
    principal: Principal = Depends(_current_principal),
) -> Any:
    """One-call pull of all caller-authorized context subscribed or pinned to a skill."""
    svc = _skill_service(request)
    pack = await svc.pull_skill_context(
        skill_id,
        principal,
        since_epoch=since_epoch,
        channel=channel,
        release=release,
        as_of=as_of,
        recorded_as_of=recorded_as_of,
        include_skill_md=include_skill_md,
        tool_or_endpoint="api.skills.pull_context",
    )
    if format == "markdown" or (format is None and _wants_markdown(request)):
        return PlainTextResponse(content=pack["markdown"], media_type="text/markdown; charset=utf-8")
    return pack


@router.get("/{skill_id}/changes")
async def poll_skill_changes_endpoint(
    skill_id: str,
    request: Request,
    since_epoch: int | None = Query(default=None),
    since_cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Stateless SEP-3415-aligned opaque-cursor/epoch change feed for a skill's subscribed context."""
    svc = _skill_service(request)
    sk = await svc.resolve_skill(skill_id, principal)
    if sk is None:
        raise NotFoundError(f"Skill not found: {skill_id}")
    epochs = await _get_ctx(request).registry.store.get_epochs()
    feed = svc.list_skill_changes(
        sk.slug,
        principal,
        since_epoch=since_epoch,
        since_cursor=since_cursor,
        limit=limit,
    )
    feed["data_epoch"] = epochs.data_epoch
    feed["policy_epoch"] = epochs.policy_epoch
    return feed


@router.get("/{skill_id}/subscriptions")
async def list_skill_subscriptions_endpoint(
    skill_id: str,
    request: Request,
    include_inactive: bool = Query(default=False),
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """List active subscriptions and pending proposals for a skill."""
    svc = _skill_service(request)
    return await svc.list_subscriptions(skill_id, principal, include_inactive=include_inactive)


@router.post("/{skill_id}/subscriptions", response_model=None)
async def subscribe_skill_context_endpoint(
    skill_id: str,
    body: SkillSubscriptionInput,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> JSONResponse:
    """Pin/subscribe a context target to a skill (201 if steward/auto-approved; 202 if queued for review)."""
    svc = _skill_service(request)
    source = _change_source(request, default="api")
    agent_id = request.headers.get("x-agent-id")
    run_id = request.headers.get("x-run-id")
    res = await svc.subscribe(
        skill_id,
        body,
        principal,
        source=source,
        agent_id=agent_id,
        run_id=run_id,
    )
    status_code = 202 if res.get("pending_approval") else 201
    return JSONResponse(status_code=status_code, content=res)


@router.delete("/{skill_id}/subscriptions/{subscription_id}", response_model=None)
async def unsubscribe_skill_context_endpoint(
    skill_id: str,
    subscription_id: str,
    request: Request,
    rationale: str = Query(default=""),
    principal: Principal = Depends(_current_principal),
) -> JSONResponse:
    """Remove or propose removing a skill context subscription (200 if merged; 202 if queued for review)."""
    svc = _skill_service(request)
    source = _change_source(request, default="api")
    agent_id = request.headers.get("x-agent-id")
    run_id = request.headers.get("x-run-id")
    res = await svc.unsubscribe(
        skill_id,
        subscription_id,
        principal,
        rationale=rationale,
        source=source,
        agent_id=agent_id,
        run_id=run_id,
    )
    status_code = 202 if res.get("pending_approval") else 200
    return JSONResponse(status_code=status_code, content=res)


@router.post("/{skill_id}/push", response_model=None)
async def push_from_skill_endpoint(
    skill_id: str,
    body: SkillPushInput,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> JSONResponse:
    """Push observations, claims, or knowledge items from a skill through ADR-007 governance."""
    svc = _skill_service(request)
    source = _change_source(request, default="skill")
    res = await svc.push_from_skill(skill_id, body, principal, source=source)
    status_code = 202 if res.get("pending_approval") else 201
    return JSONResponse(status_code=status_code, content=res)


# ---------------------------------------------------------------------------
# SEP-3415-Aligned Event Catalog & Cursor Polling (`/api/v1/events/catalog`, `/api/v1/events/poll`)
# ---------------------------------------------------------------------------


class EventPollBody(BaseModel):
    """SEP-3415 `events/poll` request payload."""

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    cursor: str | int | None = None
    since_epoch: int | None = None
    limit: int = Field(default=100, ge=1, le=500)


@events_router.get("/catalog")
async def get_event_catalog(
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Return canonical lake event types matching SEP-3415 `events/list` schema."""
    del request, principal
    return {
        "extension": "io.modelcontextprotocol/events",
        "events": describe_event_catalog(include_webhooks=False),
    }


@events_router.post("/poll")
async def poll_events_endpoint(
    body: EventPollBody,
    request: Request,
    principal: Principal = Depends(_current_principal),
) -> dict[str, Any]:
    """Stateless, ACL-filtered SEP-3415 `events/poll` over canonical lake event types."""
    svc = _skill_service(request)
    res = await svc.poll_events(
        body.name,
        principal,
        arguments=body.arguments,
        cursor=body.cursor,
        since_epoch=body.since_epoch,
        limit=body.limit,
    )
    return res.model_dump(mode="json")
