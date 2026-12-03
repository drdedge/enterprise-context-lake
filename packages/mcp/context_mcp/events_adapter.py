"""Feature-flagged SEP-3415 (`fastmcp-events` / `EventsExtension`) adapter & MNPI webhook guardrails (ADR-010).

Disabled by default (`LAKE_ENABLE_MCP_EVENTS=false`) so core runtime has zero hard dependency on
the experimental `fastmcp-events` package while keeping a single drop-in seam ready as host MCP
clients adopt SEP-3415 (`io.modelcontextprotocol/events`).

Install optional extra when ready:
    pip install -e ".[events]"
    LAKE_ENABLE_MCP_EVENTS=true
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlparse

from context_core.events import (
    ALL_LAKE_EVENT_NAMES,
    LakeEventEnvelope,
    describe_event_catalog,
    matches_subscription_args,
)
from context_core.exceptions import AuthorizationError, ValidationError
from context_core.models import Principal, WallSide
from context_core.policy import PolicyEngine, strip_uri_userinfo, validate_no_ssrf

from context_mcp.runtime import LakeRuntime
from context_mcp.skill_provider import get_skill_service

logger = logging.getLogger(__name__)


def is_mcp_events_enabled() -> bool:
    """Return True iff `LAKE_ENABLE_MCP_EVENTS` explicitly opts into SEP-3415 on `/mcp`."""
    raw = (os.environ.get("LAKE_ENABLE_MCP_EVENTS") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def allowed_webhook_hosts() -> list[str]:
    """Return explicitly allowlisted outbound HTTPS hostnames for SEP-3415 webhook delivery."""
    raw = os.environ.get("LAKE_MCP_EVENTS_WEBHOOK_HOSTS") or ""
    return sorted({h.strip().lower() for h in raw.split(",") if h.strip()})


def validate_webhook_target(
    url: str,
    *,
    allowlisted_hosts: Sequence[str] | None = None,
    wall_side: WallSide = WallSide.public_side,
) -> str:
    """Fail-closed ADR-003 / SSRF guardrail for SEP-3415 `events/subscribe` webhook URLs.

    Rules:
    1. `private_side` (MNPI) subscriptions are never permitted over outbound webhooks; use
       authenticated `events/poll` or `events/stream` instead.
    2. Webhook targets MUST use `https://` and pass `validate_no_ssrf`.
    3. Webhook delivery is disabled unless an explicit host allowlist is configured and matches.
    """
    if wall_side != WallSide.public_side:
        raise AuthorizationError(
            "Information barrier: outbound webhooks are prohibited for private_side/MNPI scopes"
        )

    cleaned = (url or "").strip()
    if not cleaned:
        raise ValidationError("Webhook URL is required")

    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Malformed webhook URL: {exc}") from exc
    if parsed.scheme.lower() != "https":
        raise ValidationError("SEP-3415 webhook target must use https://")

    cleaned = strip_uri_userinfo(cleaned) or ""
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Malformed webhook URL: {exc}") from exc
    if not parsed.hostname:
        raise ValidationError("SEP-3415 webhook target must include a valid hostname")

    # Enforce ADR-003 SSRF check + secret scrubbing (blocks loopback, link-local, RFC1918/metadata IPs, etc.)
    scrubbed = validate_no_ssrf(cleaned)
    assert scrubbed is not None

    hosts = {
        h.strip().lower()
        for h in (allowlisted_hosts if allowlisted_hosts is not None else allowed_webhook_hosts())
        if h and h.strip()
    }
    if not hosts:
        raise AuthorizationError(
            "SEP-3415 webhook delivery is disabled (configure LAKE_MCP_EVENTS_WEBHOOK_HOSTS allowlist)"
        )

    hostname = parsed.hostname.lower()
    if hostname not in hosts:
        raise AuthorizationError(f"Webhook host '{hostname}' is not in the configured allowlist")
    return scrubbed


def authorize_event_envelope_for_principal(
    envelope: LakeEventEnvelope,
    principal: Principal,
    policy: PolicyEngine,
    *,
    arguments: dict[str, Any] | None = None,
) -> bool:
    """Evaluate strict per-event `PolicyPort` ACL + SEP-3415 `inputSchema` filter match."""
    if principal.revoked:
        return False
    if envelope.owner_user_id and envelope.owner_user_id != principal.user_id:
        return False
    if not policy.can_read_record(
        principal, wall_side=envelope.wall_side, read_acl_groups=envelope.read_acl_groups
    ):
        return False
    return matches_subscription_args(envelope.name, envelope.payload, arguments)


def maybe_mount_mcp_events(
    mcp: Any,
    runtime: LakeRuntime,
    *,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """Attach `fastmcp-events` (`EventsExtension`) to `mcp` when explicitly opted in.

    Always leaves `poll` + `push` as the default delivery modes and keeps webhooks disabled unless
    `LAKE_MCP_EVENTS_WEBHOOK_HOSTS` is explicitly populated. Never raises if the optional extra
    is absent; returns a structured status dict for observability and tests.
    """
    want = is_mcp_events_enabled() if enabled is None else bool(enabled)
    wh_hosts = allowed_webhook_hosts()
    if not want:
        return {
            "mounted": False,
            "reason": "disabled_by_default",
            "events": list(ALL_LAKE_EVENT_NAMES),
            "webhooks_enabled": False,
        }

    try:
        import fastmcp_events  # type: ignore[import-not-found]
    except ImportError:
        logger.warning(
            "LAKE_ENABLE_MCP_EVENTS=true but optional dependency `fastmcp-events` is not installed. "
            "Install via `pip install -e '.[events]'` to enable SEP-3415 on /mcp."
        )
        return {
            "mounted": False,
            "reason": "fastmcp_events_not_installed",
            "events": list(ALL_LAKE_EVENT_NAMES),
            "webhooks_enabled": False,
        }

    events_ext_cls = getattr(fastmcp_events, "EventsExtension", None)
    if events_ext_cls is None:
        return {
            "mounted": False,
            "reason": "unsupported_fastmcp_events_api",
            "events": list(ALL_LAKE_EVENT_NAMES),
            "webhooks_enabled": False,
        }

    # Build extension with poll+push by default; webhooks only when host allowlist is explicit
    ext = events_ext_cls()
    if hasattr(mcp, "add_extension"):
        mcp.add_extension(ext)
    elif hasattr(ext, "attach"):
        ext.attach(mcp)

    skill_svc = get_skill_service(runtime)

    async def _bridge_envelope(env: LakeEventEnvelope) -> None:
        emit_fn = getattr(ext, "emit", None)
        if callable(emit_fn):
            res = emit_fn(env.name, env.payload, event_id=env.event_id)
            if hasattr(res, "__await__"):
                await res

    skill_svc.register_event_hook(_bridge_envelope)
    return {
        "mounted": True,
        "reason": "mounted",
        "events": [e["name"] for e in describe_event_catalog(include_webhooks=bool(wh_hosts))],
        "webhooks_enabled": bool(wh_hosts),
        "webhook_hosts": wh_hosts,
    }
