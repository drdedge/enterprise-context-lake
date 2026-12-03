"""Shared opaque-box helpers for Plan Items 1-3 E2E tests.

Deliberately kept in `_helpers.py` (separate from `conftest.py`) so tests in
`tests/e2e_plan_items/` never shadow root `tests/conftest.py`.
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURES_DIR = REPO_ROOT / "fixtures"
DEFAULT_LOCAL_HS256_SECRET = "meridian-local-dev-jwt-secret"
DEFAULT_PRIVATE_SKILL_BODY_CANARY = "CANARY_PRIVATE_SKILL_COBALT_BODY_3319"
FORBIDDEN_POINTER_EVENT_KEYS: frozenset[str] = frozenset(
    {
        "snippet_excerpt",
        "suggested_fix",
        "clarifications",
        "body_markdown",
        "raw_body",
        "excerpt",
        "content",
        "wall_side",
        "read_acl_groups",
        "owner_user_id",
    }
)


def lf_sha256_bytes(raw: bytes) -> str:
    """Compute SHA-256 over LF-normalized bytes."""
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def lf_sha256_text(text: str) -> str:
    """Compute SHA-256 over LF-normalized UTF-8 text."""
    return lf_sha256_bytes(text.encode("utf-8"))


def auth_headers(
    user_id: str,
    *,
    actor_mode: str = "obo",
    channel_mode: str = "direct",
    groups_overage: bool = False,
    if_match: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build explicit mock-auth HTTP headers (never relies on default user fallback)."""
    headers = {
        "X-Mock-User": user_id,
        "X-Mock-Actor-Mode": actor_mode,
        "X-Mock-Channel-Mode": channel_mode,
    }
    if groups_overage:
        headers["X-Mock-Groups-Overage"] = "true"
    if if_match is not None:
        headers["If-Match"] = if_match
    if extra:
        headers.update(extra)
    return headers


def build_principal(
    user_id: str,
    *,
    actor_mode: str = "obo",
    channel_mode: str = "direct",
    resolve_overage: bool = True,
) -> Any:
    """Load a canonical `Principal` directly from `fixtures/principals.json`."""
    from context_core.models import Principal

    principals_doc = json.loads((FIXTURES_DIR / "principals.json").read_text(encoding="utf-8"))
    rec = next(
        (p for p in principals_doc["principals"] if p["user_id"] == user_id),
        None,
    )
    if rec is None:
        raise ValueError(f"Unknown seeded principal in fixtures/principals.json: {user_id!r}")

    groups: list[str] = list(rec.get("groups", []))
    overage_resolved = False
    if rec.get("groups_overage") and resolve_overage:
        core_groups = list(rec["directory_core_groups"])
        prefix = rec["directory_extra_group_prefix"]
        extra_groups = [
            f"{prefix}{i:03d}" for i in range(1, int(rec["directory_extra_group_count"]) + 1)
        ]
        groups = core_groups + extra_groups
        overage_resolved = True

    return Principal(
        user_id=rec["user_id"],
        display_name=rec["display_name"],
        email=rec["email"],
        roles=frozenset(rec.get("roles", [])),
        groups=frozenset(groups),
        wall_side=rec["wall_side"],
        auth_mode="local_mock",
        actor_mode=actor_mode,
        channel_mode=channel_mode,
        revoked=bool(rec.get("revoked", False)),
        groups_overage_resolved=overage_resolved,
    )


def public_steward_jwt_headers(
    *,
    user_id: str = "user:public-steward",
    actor_mode: str = "obo",
    channel_mode: str = "direct",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Generate real HS256 Bearer JWT headers for a genuine `public_side` steward.

    Used to test wall-clearance enforcement (e.g., `PUT /api/v1/curator/config`
    rejecting `private_side` / `above_the_wall` walls with 403) without mocking auth.
    """
    from context_core.models import Principal
    from context_core.policy import make_local_test_jwt

    principal = Principal(
        user_id=user_id,
        display_name="Public Side Steward",
        email="public.steward@meridian.example",
        roles=frozenset({"fund_steward"}),
        groups=frozenset({"firm-all", "fund-stewards"}),
        wall_side="public_side",
        auth_mode="entra_jwt",
        actor_mode=actor_mode,
        channel_mode=channel_mode,
        revoked=False,
    )
    secret = os.environ.get("LOCAL_JWT_HS256_SECRET", DEFAULT_LOCAL_HS256_SECRET)
    token = make_local_test_jwt(principal, hs256_secret=secret)
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Actor-Mode": actor_mode,
        "X-Channel-Mode": channel_mode,
    }
    if extra:
        headers.update(extra)
    return headers


@contextmanager
def as_mcp_principal(principal: Any) -> Iterator[Any]:
    """Bind `context_mcp.current_principal_var` for in-process FastMCP calls and always reset."""
    from context_mcp import current_principal_var

    tok = current_principal_var.set(principal)
    try:
        yield principal
    finally:
        current_principal_var.reset(tok)


async def seed_private_skill(
    api_client: httpx.AsyncClient,
    *,
    slug: str = "cobalt-private-ops",
    item_id: str = "kf:skill-cobalt-private-ops",
    body_markdown: str | None = None,
    read_acl_groups: list[str] | None = None,
    write_acl_groups: list[str] | None = None,
) -> dict[str, Any]:
    """Seed a genuine `private_side` `skill_procedure` via `POST /api/v1/change-sets`.

    `fixtures/knowledge_factory/` intentionally contains only `public_side` skills, so
    E2E tests call this helper to create a real private skill through the versioned REST API.
    """
    markdown = body_markdown or (
        f"# {slug}\n\n"
        "## Purpose & Binding Scope\n\n"
        "Restricted MNPI deal-team operational procedure for Project Cobalt.\n\n"
        "## Procedure\n\n"
        "Verify restricted covenant headroom prior to lender call.\n"
        f"Internal sentinel: {DEFAULT_PRIVATE_SKILL_BODY_CANARY}.\n"
    )
    read_groups = list(read_acl_groups or ["mnpi-project-cobalt", "compliance-oversight"])
    write_groups = list(write_acl_groups or ["fund-stewards", "private-credit-deal-team"])

    payload = {
        "item_id": item_id,
        "knowledge_kind": "skill_procedure",
        "display_name": f"SKILL: {slug}",
        "slug": slug,
        "source_path": f"skills/{slug}/SKILL.md",
        "body_markdown": markdown,
        "wall_side": "private_side",
        "read_acl_groups": read_groups,
        "write_acl_groups": write_groups,
        "topics": ["private_credit"],
        "related_entities": ["proj:project-cobalt-lme"],
        "metadata": {
            "description": "Restricted private-side Project Cobalt operational procedure.",
            "include_tools": ["resolve_entity", "get_claims"],
        },
    }
    resp = await api_client.post(
        "/api/v1/change-sets",
        headers=auth_headers("user:fund-steward"),
        json={
            "title": f"Seed private skill {slug}",
            "reason": "E2E fixture setup for private-side skill isolation testing",
            "items": [
                {
                    "record_type": "knowledge_item",
                    "op": "upsert",
                    "record_id": item_id,
                    "payload": payload,
                }
            ],
        },
    )
    assert resp.status_code in (200, 201), f"Failed seeding private skill: {resp.status_code} {resp.text}"
    cs = resp.json()["change_set"]
    if cs.get("status") == "proposed":
        approve_resp = await api_client.post(
            f"/api/v1/change-sets/{cs['change_id']}/approve",
            headers=auth_headers("user:overage-director"),
            json={"comment": "Approve E2E private skill fixture"},
        )
        assert approve_resp.status_code == 200, (
            f"Failed approving seeded private skill: {approve_resp.status_code} {approve_resp.text}"
        )
        cs = approve_resp.json()["change_set"]
    assert cs.get("status") == "merged", f"Expected seeded private skill ChangeSet merged, got {cs}"
    return {
        "item_id": item_id,
        "slug": slug,
        "change_set": cs,
        "wall_side": "private_side",
        "read_acl_groups": read_groups,
        "write_acl_groups": write_groups,
        "body_canary": DEFAULT_PRIVATE_SKILL_BODY_CANARY,
    }


def span_blob(exporter: Any) -> str:
    """Serialize finished OTel spans into a JSON string for leakage/attribute checks."""
    serialized = []
    for span in exporter.get_finished_spans():
        serialized.append(
            {
                "name": span.name,
                "attributes": dict(span.attributes or {}),
                "events": [
                    {"name": ev.name, "attributes": dict(ev.attributes or {})}
                    for ev in (span.events or ())
                ],
            }
        )
    return json.dumps(serialized, default=str)


def assert_no_crlf(root: Path) -> None:
    """Assert every text file under `root` uses LF-only line endings."""
    text_exts = {".md", ".json", ".yml", ".yaml", ".txt", ".py"}
    bad: list[str] = []
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in text_exts:
            if b"\r\n" in p.read_bytes():
                bad.append(str(p))
    assert bad == [], f"Found CRLF line endings in files: {bad}"


def assert_pointer_only_events(
    events: list[dict[str, Any]],
    forbidden_substrings: Iterable[str],
) -> None:
    """Assert SEP-3415 wire events are strictly pointer-only (no raw content or forbidden keys)."""
    wire_blob = json.dumps(events, default=str)
    for forbidden in forbidden_substrings:
        if forbidden:
            assert forbidden not in wire_blob, (
                f"Pointer-only wire event leaked forbidden content substring: {forbidden!r}"
            )

    def _walk(obj: Any, path: str, *, allow_proposal_scope_wall: bool) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if (
                    k == "wall_side"
                    and allow_proposal_scope_wall
                    and path.endswith(".data.scope_summary")
                ):
                    # ADR-010 skill_context.emit_proposal_created explicitly allowlists
                    # scope_summary.wall_side as a structural policy flag for bounded approval agents.
                    continue
                assert k not in FORBIDDEN_POINTER_EVENT_KEYS, (
                    f"Pointer-only wire event contained forbidden key {k!r} at {path}"
                )
                _walk(v, f"{path}.{k}", allow_proposal_scope_wall=allow_proposal_scope_wall)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]", allow_proposal_scope_wall=allow_proposal_scope_wall)

    for idx, ev in enumerate(events):
        # Envelope-only ACL/wall fields must never appear on the outer wire object either
        for outer_key in ("wall_side", "read_acl_groups", "owner_user_id"):
            assert outer_key not in ev, (
                f"Pointer-only wire event contained forbidden outer key {outer_key!r} at events[{idx}]"
            )
        is_proposal = ev.get("name") == "lake.proposal.created"
        data = ev.get("data", {})
        _walk(data, f"events[{idx}].data", allow_proposal_scope_wall=is_proposal)


@dataclass
class IsolatedOtelCapture:
    """Local TracerProvider + WallSideExportFilter capture without touching global OTel provider."""

    provider: Any
    exported: Any
    internal: Any
    wall_filter: Any
    _monkeypatch: Any = field(repr=False)

    def clear(self) -> None:
        from context_core import tracing as ct

        self.exported.clear()
        self.internal.clear()
        ct.TRACE_WALLS.clear()

    def set_allow_content(self, allow_content: bool) -> None:
        """Rebuild local provider with fresh exporters & updated `allow_content` (no global mutation)."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from context_core import tracing as ct
        from context_api import tracing_middleware

        self.provider.shutdown()
        ct.TRACE_WALLS.clear()

        # Never reuse shut-down InMemorySpanExporter instances (_stopped = True drops all spans)
        self.exported = InMemorySpanExporter()
        self.internal = InMemorySpanExporter()

        new_filter = ct.WallSideExportFilter(
            SimpleSpanProcessor(self.exported),
            allow_content=allow_content,
        )
        new_provider = TracerProvider()
        new_provider.add_span_processor(SimpleSpanProcessor(self.internal))
        new_provider.add_span_processor(new_filter)
        self.provider = new_provider
        self.wall_filter = new_filter
        self._monkeypatch.setattr(ct._otel_trace, "get_tracer", new_provider.get_tracer)
        self._monkeypatch.setattr(tracing_middleware.trace, "get_tracer", new_provider.get_tracer)
