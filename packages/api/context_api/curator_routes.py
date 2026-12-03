"""REST endpoints for Curator configuration, scheduler status, manual runs, and draft patches."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from context_core.compression import utc_now
from context_core.exceptions import AuthorizationError, ValidationError
from context_core.models import (
    CuratorConfig,
    CuratorConfigPatch,
    CuratorOtlpConfig,
    Principal,
    WallSide,
)
from context_core.policy import sanitize_uri_secrets, wall_allows
from context_core.skill_context import normalize_skill_slug
from context_core.tracing import (
    DEFAULT_CURATOR_SERVICE_NAME,
    configure_dynamic_otlp_sink,
    mark_trace_wall_side,
    mask_otlp_headers,
    merge_otlp_headers,
    validate_otlp_endpoint,
)

from context_agents.curator import CURATOR_SERVICE_USER_IDS
from context_api.routes import _current_principal, _get_ctx, _is_steward

router = APIRouter(prefix="/api/v1/curator", tags=["curator"])


class CuratorRunBody(BaseModel):
    wall_side: Literal["public_side", "private_side", "above_the_wall"] | None = None
    skills: list[str] | None = None
    instructions: str | None = None
    create_change_sets: bool | None = None


def _require_steward(principal: Principal) -> None:
    if principal.user_id in CURATOR_SERVICE_USER_IDS or not _is_steward(principal):
        raise AuthorizationError("Steward authorization required for curator administration")


def _serialize_masked_config(
    cfg: CuratorConfig,
    *,
    principal: Principal | None = None,
    authorized_skill_slugs: set[str] | None = None,
) -> dict[str, Any]:
    """Serialize CuratorConfig with OTLP secret headers masked, query secrets scrubbed, and caller-scoped walls/skills."""
    data = cfg.model_dump(mode="json")
    if principal is not None:
        raw_walls = data.get("wall_sides") or []
        data["wall_sides"] = [ws for ws in raw_walls if wall_allows(principal.wall_side, ws)]
        if authorized_skill_slugs is not None:
            raw_skills = data.get("skills") or []
            data["skills"] = [
                sk for sk in raw_skills if normalize_skill_slug(str(sk)) in authorized_skill_slugs
            ]
    otlp_data = data.get("otlp")
    if isinstance(otlp_data, dict):
        otlp_data["headers"] = mask_otlp_headers(cfg.otlp.headers)
        endpoint = otlp_data.get("otlp_endpoint")
        if endpoint:
            try:
                otlp_data["otlp_endpoint"] = validate_otlp_endpoint(endpoint)
            except Exception:
                otlp_data["otlp_endpoint"] = sanitize_uri_secrets(str(endpoint)) or None
    return data


def _assert_no_raw_endpoint_control_chars(raw_payload: Any) -> None:
    """Reject C0/DEL/C1 control chars (including CRLF and U+0085 NEL) in raw otlp_endpoint before Pydantic .strip()."""
    if not isinstance(raw_payload, dict):
        return
    candidates: list[Any] = []
    if "otlp_endpoint" in raw_payload:
        candidates.append(raw_payload.get("otlp_endpoint"))
    otlp_obj = raw_payload.get("otlp")
    if isinstance(otlp_obj, dict) and "otlp_endpoint" in otlp_obj:
        candidates.append(otlp_obj.get("otlp_endpoint"))
    for val in candidates:
        if isinstance(val, str) and any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in val):
            raise ValidationError("Invalid control character in otlp_endpoint")


async def _config_response_payload(
    ctx: Any, cfg: CuratorConfig, principal: Principal
) -> dict[str, Any]:
    authorized_slugs: set[str] | None = None
    if cfg.skills and getattr(ctx, "skills", None) is not None:
        visible_skills = await ctx.curator_scheduler.run_serialized_read(
            lambda: ctx.skills.list_skills(principal)
        )
        authorized_slugs = {normalize_skill_slug(sk.slug) for sk in visible_skills}
    return {
        "config": _serialize_masked_config(
            cfg,
            principal=principal,
            authorized_skill_slugs=authorized_slugs,
        ),
        "scheduler": ctx.curator_scheduler.status(principal=principal),
        "otel_sink": ctx.otel_sink.status(),
    }


async def _curator_principal(request: Request) -> Principal:
    """Resolve the caller principal serialized under `_run_lock` on `:memory:` SQLite.

    `_current_principal` executes `store.get_epochs()` and `store.is_principal_revoked()`
    before route bodies run. Serializing via `run_serialized_read` prevents staggered
    curator requests from colliding with in-flight `:memory:` `StaticPool` transactions
    while remaining lock-free on file-backed SQLite and OKF vaults.
    """
    ctx = _get_ctx(request)
    return await ctx.curator_scheduler.run_serialized_read(
        lambda: _current_principal(request)
    )


@router.get("/config")
async def get_curator_config(
    request: Request,
    principal: Principal = Depends(_curator_principal),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    cfg = await ctx.curator_scheduler.run_serialized_read(
        lambda: ctx.registry.store.get_curator_config()
    )
    return await _config_response_payload(ctx, cfg, principal)


@router.put("/config")
async def put_curator_config(
    request: Request,
) -> dict[str, Any]:
    # Buffer HTTP body bytes before acquiring scheduler locks so network I/O never holds _run_lock.
    raw_body = await request.body()
    ctx = _get_ctx(request)

    async def _persist_and_configure() -> tuple[CuratorConfig, tuple[Any, Principal]]:
        # Resolve principal atomically inside apply_config_update's single _lifecycle_lock -> _run_lock
        # hold: serializes :memory: SQLite auth reads (DEFECT-18A) AND avoids releasing _run_lock
        # between auth and config persistence so PUT {"enabled": False} stops a multi-wall scheduled
        # cycle before the next queued wall can acquire _run_lock.
        principal = await _current_principal(request)
        _require_steward(principal)
        try:
            raw_payload = json.loads(raw_body)
        except Exception as exc:
            raise ValidationError(f"Invalid JSON body for curator config: {exc}") from exc
        if not isinstance(raw_payload, dict):
            raise ValidationError("Curator config update body must be a JSON object")
        _assert_no_raw_endpoint_control_chars(raw_payload)
        try:
            body = CuratorConfigPatch.model_validate(raw_payload)
        except PydanticValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc

        current = await ctx.registry.store.get_curator_config()

        for ws in current.wall_sides:
            if not wall_allows(principal.wall_side, ws):
                raise AuthorizationError(
                    f"Caller lacks clearance to modify curator config covering wall_side '{ws.value}'"
                )

        next_wall_sides = (
            list(dict.fromkeys(body.wall_sides))
            if body.wall_sides is not None
            else list(current.wall_sides)
        )
        for ws in next_wall_sides:
            if not wall_allows(principal.wall_side, ws):
                raise AuthorizationError(
                    f"Caller lacks clearance to configure wall_side '{ws.value}'"
                )

        otlp_patch = body.otlp
        if otlp_patch is not None:
            next_otlp_enabled = (
                bool(otlp_patch.enabled)
                if ("enabled" in otlp_patch.model_fields_set and otlp_patch.enabled is not None)
                else current.otlp.enabled
            )
            if "otlp_endpoint" in otlp_patch.model_fields_set:
                raw_endpoint = otlp_patch.otlp_endpoint
            else:
                raw_endpoint = current.otlp.otlp_endpoint
            next_endpoint = validate_otlp_endpoint(raw_endpoint)

            if "service_name" in otlp_patch.model_fields_set and otlp_patch.service_name is not None:
                next_service_name = otlp_patch.service_name.strip() or DEFAULT_CURATOR_SERVICE_NAME
            else:
                next_service_name = current.otlp.service_name

            next_allow_content = (
                bool(otlp_patch.allow_content)
                if ("allow_content" in otlp_patch.model_fields_set and otlp_patch.allow_content is not None)
                else current.otlp.allow_content
            )

            if "headers" not in otlp_patch.model_fields_set:
                next_headers = merge_otlp_headers(current.otlp.headers, None)
            elif otlp_patch.headers is None:
                next_headers = {}
            else:
                next_headers = merge_otlp_headers(current.otlp.headers, otlp_patch.headers)
        else:
            next_otlp_enabled = current.otlp.enabled
            next_endpoint = validate_otlp_endpoint(current.otlp.otlp_endpoint)
            next_service_name = current.otlp.service_name
            next_allow_content = current.otlp.allow_content
            next_headers = dict(current.otlp.headers)

        next_otlp = CuratorOtlpConfig(
            enabled=next_otlp_enabled,
            otlp_endpoint=next_endpoint,
            service_name=next_service_name,
            allow_content=next_allow_content,
            headers=next_headers,
        )

        next_skills = list(current.skills)
        if body.skills is not None:
            if getattr(ctx, "skills", None) is not None:
                visible_skills = await ctx.skills.list_skills(principal)
                authorized_slugs = {normalize_skill_slug(sk.slug) for sk in visible_skills}
                for raw_skill in body.skills:
                    if normalize_skill_slug(raw_skill) not in authorized_slugs:
                        raise ValidationError("Unknown or unauthorized skill in curator config")
                hidden_existing = [
                    sk
                    for sk in current.skills
                    if normalize_skill_slug(sk) not in authorized_slugs
                ]
                next_skills = list(dict.fromkeys([*body.skills, *hidden_existing]))
            else:
                next_skills = list(dict.fromkeys(body.skills))

        merged = CuratorConfig(
            enabled=body.enabled if body.enabled is not None else current.enabled,
            interval_minutes=(
                body.interval_minutes if body.interval_minutes is not None else current.interval_minutes
            ),
            wall_sides=next_wall_sides,
            instructions=body.instructions if body.instructions is not None else current.instructions,
            model=body.model if body.model is not None else current.model,
            model_boundary=(
                body.model_boundary if body.model_boundary is not None else current.model_boundary
            ),
            skills=next_skills,
            target_knowledge_kinds=(
                body.target_knowledge_kinds
                if body.target_knowledge_kinds is not None
                else list(current.target_knowledge_kinds)
            ),
            create_change_sets=(
                body.create_change_sets
                if body.create_change_sets is not None
                else current.create_change_sets
            ),
            otlp=next_otlp,
            updated_at=utc_now(),
            updated_by=principal.user_id,
        )

        saved = await ctx.registry.store.put_curator_config(merged)
        configure_dynamic_otlp_sink(saved.otlp, reset_counters=False)
        epochs = await ctx.registry.store.get_epochs()
        return saved, (epochs, principal)

    saved, (epochs, principal) = await ctx.curator_scheduler.apply_config_update(_persist_and_configure)
    ctx.events.publish(
        "curator_config_updated",
        {"enabled": saved.enabled, "data_epoch": epochs.data_epoch},
    )
    return await _config_response_payload(ctx, saved, principal)


@router.get("/status")
async def get_curator_status(
    request: Request,
    principal: Principal = Depends(_curator_principal),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    cfg = await ctx.curator_scheduler.run_serialized_read(
        lambda: ctx.registry.store.get_curator_config()
    )
    return {
        "scheduler": ctx.curator_scheduler.status(principal=principal),
        "otel_sink": ctx.otel_sink.status(),
        "enabled": cfg.enabled,
    }


@router.post("/run")
async def run_curator(
    request: Request,
    body: CuratorRunBody | None = None,
    principal: Principal = Depends(_curator_principal),
) -> dict[str, Any]:
    _require_steward(principal)
    ctx = _get_ctx(request)

    if body is not None and body.wall_side is not None:
        req_ws = WallSide(body.wall_side)
        if not wall_allows(principal.wall_side, req_ws):
            raise AuthorizationError(
                f"Caller lacks clearance to run curator on wall_side '{req_ws.value}'"
            )
    else:
        # Multi-wall or unspecified wall_side manual run taints the HTTP trace restricted fail-closed
        mark_trace_wall_side("all_walls")

    result = await ctx.curator_scheduler.run_once(
        wall_side=body.wall_side if body is not None else None,
        skills=body.skills if body is not None else None,
        instructions=body.instructions if body is not None else None,
        create_change_sets=body.create_change_sets if body is not None else None,
        caller_principal=principal,
    )

    if result["created_patches"] or result["created_change_sets"] or result["processed_nugget_ids"]:
        ctx.bundle_cache.clear()

    epochs = await ctx.curator_scheduler.run_serialized_read(
        lambda: ctx.registry.store.get_epochs()
    )
    ctx.events.publish(
        "curator_run_completed",
        {"passes_count": len(result["passes"]), "data_epoch": epochs.data_epoch},
    )
    return result


@router.get("/patches")
async def list_curator_patches(
    request: Request,
    status: str = "pending_steward_review",
    principal: Principal = Depends(_curator_principal),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    patches = await ctx.curator_scheduler.run_serialized_read(
        lambda: ctx.registry.store.list_curator_patches(principal=principal, status=status)
    )
    return {"patches": [p.model_dump(mode="json") for p in patches]}
