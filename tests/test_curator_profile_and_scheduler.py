"""Comprehensive M3 test suite: CuratorConfig, wall-isolated CuratorScheduler, fail-closed OTel sink, and ChangeSet BackgroundCurator."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from conftest import REPO_ROOT, build_principal_from_fixture, mock_headers
from context_adapters.okf_store import OkfMarkdownVaultStore
from context_adapters.sqlite_store import SqliteBitemporalStore
from context_adapters.versioned_store import VersionedStore
from context_agents import curator as curator_mod
from context_agents.curator import (
    CURATOR_SERVICE_GROUP,
    BackgroundCurator,
    make_curator_service_principal,
)
from context_agents.curator_scheduler import CuratorScheduler
from context_api import curator_routes as api_curator_routes
from context_api import routes as api_routes
from context_api.app import create_app
from context_core import tracing as ct
from context_core.compression import lf_sha256_text
from context_core.exceptions import AuthorizationError, NotFoundError, ValidationError
from context_core.model_boundary import external_model_allowed
from context_core.models import (
    ClaimCreateInput,
    CuratorConfig,
    KnowledgeItem,
    StalenessItem,
    StalenessReport,
    WallSide,
)
from context_core.policy import PolicyEngine
from context_core.ports import StalenessCheckable
from context_core.seeder import seed_store_from_fixtures
from context_core.versioning import ChangeItemInput, current_attribution, load_rules


def _public_steward_jwt_headers() -> dict[str, str]:
    secret = os.environ.get("LOCAL_JWT_HS256_SECRET", "meridian-local-dev-jwt-secret")
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": "user:public-steward-jwt",
            "name": "Public Steward (JWT)",
            "email": "public-steward@meridian.local",
            "roles": ["fund_steward"],
            "groups": ["firm-all", "public-research", "fund-stewards"],
            "wall_side": "public_side",
            "iat": now,
            "exp": now + 3600,
        },
        secret,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _span_blob(exporter: InMemorySpanExporter) -> str:
    parts: list[str] = []
    for s in exporter.get_finished_spans():
        parts.append(s.name)
        parts.append(json.dumps(dict(s.attributes or {}), default=str))
        for ev in s.events:
            parts.append(ev.name)
            parts.append(json.dumps(dict(ev.attributes or {}), default=str))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1. Endpoint Validation & OTLP Header Helpers (Unit + API)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("https://otel.example.com/v1/traces", "https://otel.example.com/v1/traces"),
        ("http://localhost:4318/v1/traces", "http://localhost:4318/v1/traces"),
        ("http://127.0.0.1:4318/v1/traces", "http://127.0.0.1:4318/v1/traces"),
        ("http://[::1]:4318/v1/traces", "http://[::1]:4318/v1/traces"),
        (
            "http://otel-collector.corp.internal:4318/v1/traces",
            "http://otel-collector.corp.internal:4318/v1/traces",
        ),
        (
            "https://user:pass@otel.example.com/v1/traces",
            "https://otel.example.com/v1/traces",
        ),
        (
            "https://otel.example.com/v1/traces?api_key=SECRET&client_secret=CS&amz-sig=AS&env=prod",
            "https://otel.example.com/v1/traces?env=prod",
        ),
    ],
)
def test_validate_otlp_endpoint_allows_and_scrubs(raw: str | None, expected: str | None) -> None:
    assert ct.validate_otlp_endpoint(raw) == expected


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "file:///etc/passwd",
        "ftp://bad.example.com/v1/traces",
        "javascript:alert(1)",
        "//otel.example.com/v1/traces",
        "http://169.254.169.254/v1/traces",
        "http://169.254.170.2/v1/traces",
        "http://metadata/v1/traces",
        "http://metadata.google.internal/v1/traces",
        "http://metadata.google.internal./v1/traces",
        "http://sub.metadata.goog/v1/traces",
        "http://instance-data.ec2.internal/v1/traces",
        "http://[::ffff:169.254.169.254]/v1/traces",
        "http://[::ffff:0:169.254.169.254]/v1/traces",
        "http://[64:ff9b::169.254.169.254]/v1/traces",
        "http://[fd00:ec2::254]/v1/traces",
        "http://[fe80::1]/v1/traces",
        "http://0.0.0.0/v1/traces",
        "http://100.100.100.200/v1/traces",
        "http://192.0.0.192/v1/traces",
        "http://0251.0376.0251.0376/v1/traces",
        "http://0xa9fea9fe/v1/traces",
        "http://2852039166/v1/traces",
        "http://169.254.43518/v1/traces",
        "https://otel.example.com@169.254.169.254/v1/traces",
        r"http://169.254.169.254\@otel.example.com/v1/traces",
        "https://otel.example.com/v1/traces\r\nX-Injected: 1",
        "https://otel.example.com/v1/traces\r\n",
        "https://otel.example.com/v1/ traces",
        "http://169\u3002254\u3002169\u3002254/v1/traces",
        "http://169\uff0e254\uff0e169\uff0e254/v1/traces",
        "http://169\uff61254\uff61169\uff61254/v1/traces",
        "http://metadata\uff0egoogle\uff0einternal/v1/traces",
        "http://\uff11\uff16\uff19.\uff12\uff15\uff14.\uff11\uff16\uff19.\uff12\uff15\uff14/v1/traces",
        "http://[64:ff9b:1::169.254.169.254]/v1/traces",
        "http://sub.instance-data.ec2.internal/v1/traces",
        "http://sub.metadata.azure.internal/v1/traces",
        "http://sub.metadata.aws.internal/v1/traces",
    ],
)
def test_validate_otlp_endpoint_blocks_ssrf_and_schemes(bad_endpoint: str) -> None:
    with pytest.raises(ValidationError):
        ct.validate_otlp_endpoint(bad_endpoint)


def test_otlp_header_masking_merging_and_crlf_rejection() -> None:
    existing = {"Authorization": "Bearer secret-1", "X-API-Key": "key-2"}
    assert ct.mask_otlp_headers(existing) == {"Authorization": "***", "X-API-Key": "***"}

    # None preserves existing
    assert ct.merge_otlp_headers(existing, None) == existing
    # Empty dict clears all
    assert ct.merge_otlp_headers(existing, {}) == {}
    # "***" preserves case-insensitively, drops omitted keys, never stores "***" for unknown keys
    merged = ct.merge_otlp_headers(
        existing,
        {
            "authorization": "***",
            "X-Unknown": "***",
            "X-New": "fresh-val",
        },
    )
    assert merged == {"authorization": "Bearer secret-1", "X-New": "fresh-val"}
    assert "X-Unknown" not in merged
    assert "X-API-Key" not in merged

    # CRLF / NUL injection rejected
    for bad in ({"X-Bad\r\n": "val"}, {"X-Good": "val\nInjected: 1"}, {"X-Null": "a\x00b"}):
        with pytest.raises(ValidationError):
            ct.merge_otlp_headers(existing, bad)


# ---------------------------------------------------------------------------
# 2. Curator Config, RBAC, Wall Clearance, Header Round-Trip & Route Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_curator_config_defaults_updates_rbac_wall_clearance_and_headers(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    # Verify zero duplicate curator route paths
    curator_paths = [
        (tuple(sorted(getattr(r, "methods", []))), getattr(r, "path", ""))
        for r in api_app.routes
        if str(getattr(r, "path", "")).startswith("/api/v1/curator")
    ]
    assert len(curator_paths) == len(set(curator_paths)), f"Duplicate curator routes: {curator_paths}"

    steward = mock_headers("user:fund-steward")
    analyst = mock_headers("user:public-analyst")
    revoked = mock_headers("user:revoked-analyst")
    pub_steward = _public_steward_jwt_headers()

    # Revoked principal -> 401 across all 5 endpoints
    assert (await api_client.get("/api/v1/curator/config", headers=revoked)).status_code == 401
    assert (await api_client.put("/api/v1/curator/config", headers=revoked, json={"interval_minutes": 10})).status_code == 401
    assert (await api_client.get("/api/v1/curator/status", headers=revoked)).status_code == 401
    assert (await api_client.post("/api/v1/curator/run", headers=revoked, json={})).status_code == 401
    assert (await api_client.get("/api/v1/curator/patches", headers=revoked)).status_code == 401

    # Non-steward GET config/status -> 200; PUT config & POST run -> 403
    r_get_pub = await api_client.get("/api/v1/curator/config", headers=analyst)
    assert r_get_pub.status_code == 200
    body = r_get_pub.json()
    assert body["config"]["enabled"] is False
    assert body["config"]["interval_minutes"] == 60
    assert body["config"]["wall_sides"] == ["public_side"]
    assert body["config"]["otlp"]["service_name"] == "enterprise-context-lake-curator"
    assert body["scheduler"]["running"] is False
    assert body["otel_sink"]["wall_filter_enforced"] is True

    assert (await api_client.get("/api/v1/curator/status", headers=analyst)).status_code == 200
    assert (await api_client.put("/api/v1/curator/config", headers=analyst, json={"interval_minutes": 15})).status_code == 403
    assert (await api_client.post("/api/v1/curator/run", headers=analyst, json={"wall_side": "public_side"})).status_code == 403

    # Genuine HS256 JWT public_side steward: 403 on private_side / above_the_wall, 200 on public_side
    for forbidden_wall in ("private_side", "above_the_wall"):
        r_forb = await api_client.put(
            "/api/v1/curator/config",
            headers=pub_steward,
            json={"wall_sides": [forbidden_wall]},
        )
        assert r_forb.status_code == 403
        r_run_forb = await api_client.post(
            "/api/v1/curator/run",
            headers=pub_steward,
            json={"wall_side": forbidden_wall},
        )
        assert r_run_forb.status_code == 403

    r_pub_ok = await api_client.put(
        "/api/v1/curator/config",
        headers=pub_steward,
        json={"wall_sides": ["public_side"], "interval_minutes": 45},
    )
    assert r_pub_ok.status_code == 200
    assert r_pub_ok.json()["config"]["interval_minutes"] == 45

    # Invalid bounds & CRLF headers rejected with 422
    for bad_payload in (
        {"interval_minutes": 0},
        {"interval_minutes": -5},
        {"interval_minutes": 9999999},
        {"wall_sides": []},
        {"otlp": {"otlp_endpoint": "http://169.254.169.254/v1/traces"}},
        {"otlp": {"headers": {"X-Bad": "val\r\nInjected: 1"}}},
    ):
        assert (await api_client.put("/api/v1/curator/config", headers=steward, json=bad_payload)).status_code == 422

    # Flat OTLP shorthands + secret header masking & round-trip preservation
    r_flat = await api_client.put(
        "/api/v1/curator/config",
        headers=steward,
        json={
            "otlp_enabled": True,
            "otlp_endpoint": "https://user:pass@otel.example.com/v1/traces?api_key=TOP_SECRET_Q&env=prod",
            "service_name": "curator-flat-test",
            "allow_content": False,
            "otlp_headers": {"Authorization": "Bearer live-secret-1", "X-API-Key": "live-secret-2"},
        },
    )
    assert r_flat.status_code == 200, r_flat.text
    for secret in ("live-secret-1", "live-secret-2", "TOP_SECRET_Q", "user:pass"):
        assert secret not in r_flat.text
    otlp_out = r_flat.json()["config"]["otlp"]
    assert otlp_out["otlp_endpoint"] == "https://otel.example.com/v1/traces?env=prod"
    assert otlp_out["service_name"] == "curator-flat-test"
    assert otlp_out["headers"] == {"Authorization": "***", "X-API-Key": "***"}
    assert r_flat.json()["otel_sink"]["active"] is True
    assert r_flat.json()["otel_sink"]["wall_filter_enforced"] is True

    # Round-trip "***" preserves secret in store, omitted headers also preserve secret
    r_rt = await api_client.put(
        "/api/v1/curator/config",
        headers=steward,
        json={"otlp": {"headers": {"Authorization": "***", "X-Unknown": "***"}}},
    )
    assert r_rt.status_code == 200
    stored = await api_app.state.runtime.registry.store.get_curator_config()
    assert stored.otlp.headers == {"Authorization": "Bearer live-secret-1"}

    r_omit = await api_client.put(
        "/api/v1/curator/config",
        headers=steward,
        json={"interval_minutes": 30},
    )
    assert r_omit.status_code == 200
    stored2 = await api_app.state.runtime.registry.store.get_curator_config()
    assert stored2.otlp.headers == {"Authorization": "Bearer live-secret-1"}

    # Explicit {} clears headers
    r_clear = await api_client.put(
        "/api/v1/curator/config",
        headers=steward,
        json={"enabled": False, "otlp": {"enabled": False, "headers": {}}},
    )
    assert r_clear.status_code == 200
    stored3 = await api_app.state.runtime.registry.store.get_curator_config()
    assert stored3.otlp.headers == {}
    assert r_clear.json()["otel_sink"]["active"] is False


# ---------------------------------------------------------------------------
# 3. DynamicWallFilteredSink Fail-Closed Routing, Offline Guardrail & Provider Hygiene
# ---------------------------------------------------------------------------


def test_dynamic_wall_filtered_sink_drops_restricted_and_scrubs_content() -> None:
    registry = ct._TraceWallRegistry()
    sink = ct.DynamicWallFilteredSink(registry=registry)
    exporter = InMemorySpanExporter()

    provider = TracerProvider()
    provider.add_span_processor(sink)
    tracer = provider.get_tracer("test-dynamic-sink")

    # Initially inactive -> zero spans exported, counters zero
    assert sink.active is False
    assert sink.status()["wall_filter_enforced"] is True
    with tracer.start_as_current_span("inactive-span") as sp:
        registry.mark(sp.get_span_context().trace_id, "public_side")
    assert exporter.get_finished_spans() == ()
    assert sink.exported_traces == 0
    assert sink.dropped_traces == 0

    # Activate with injected delegate, allow_content=False
    status = sink.reconfigure(
        enabled=True,
        otlp_endpoint="https://otel.example.com/v1/traces?api_key=SECRET",
        service_name="test-curator-sink",
        allow_content=False,
        delegate=SimpleSpanProcessor(exporter),
    )
    assert status["active"] is True
    assert status["wall_filter_enforced"] is True
    assert status["otlp_endpoint"] == "https://otel.example.com/v1/traces"

    # Public trace exports with content scrubbed
    with tracer.start_as_current_span("pub-root") as sp:
        registry.mark(sp.get_span_context().trace_id, "public_side")
        sp.set_attribute(ct.WALL_SIDE_ATTR, "public_side")
        sp.set_attribute("input.value", "SENSITIVE_PROMPT_TEXT")
        sp.set_attribute("gen_ai.prompt.0.content", "ANOTHER_SECRET_PROMPT")
        sp.set_attribute("context.receipt_id", "rcpt-pub-1")

    # Private, above_the_wall, unmarked, mixed, and revoked traces MUST all drop fail-closed
    with tracer.start_as_current_span("priv-root") as sp:
        registry.mark(sp.get_span_context().trace_id, "private_side")
        sp.set_attribute(ct.WALL_SIDE_ATTR, "private_side")
        sp.set_attribute("input.value", "PRIVATE_CANARY")

    with tracer.start_as_current_span("atw-root") as sp:
        registry.mark(sp.get_span_context().trace_id, "above_the_wall")
        sp.set_attribute(ct.WALL_SIDE_ATTR, "above_the_wall")

    with tracer.start_as_current_span("unmarked-root"):
        pass

    with tracer.start_as_current_span("mixed-root") as sp:
        registry.mark(sp.get_span_context().trace_id, "public_side")
        registry.mark(sp.get_span_context().trace_id, "private_side")
        registry.mark(sp.get_span_context().trace_id, "public_side")

    revoked_principal = build_principal_from_fixture("user:revoked-analyst")
    with tracer.start_as_current_span("revoked-root") as sp:
        registry.mark(
            sp.get_span_context().trace_id,
            "public_side" if ct.is_principal_exportable(revoked_principal) else "restricted",
        )

    assert len(exporter.get_finished_spans()) == 1
    assert exporter.get_finished_spans()[0].name == "pub-root"
    blob = _span_blob(exporter)
    assert "rcpt-pub-1" in blob
    assert "SENSITIVE_PROMPT_TEXT" not in blob
    assert "ANOTHER_SECRET_PROMPT" not in blob
    assert "PRIVATE_CANARY" not in blob
    assert sink.exported_traces == 1
    assert sink.dropped_traces == 5

    # Reconfigure allow_content=True preserves monotonic counters (old delegate is cleanly shut down)
    exporter2 = InMemorySpanExporter()
    sink.reconfigure(
        enabled=True,
        otlp_endpoint="https://otel.example.com/v1/traces",
        allow_content=True,
        delegate=SimpleSpanProcessor(exporter2),
    )
    with tracer.start_as_current_span("pub-content-allowed") as sp:
        registry.mark(sp.get_span_context().trace_id, "public_side")
        sp.set_attribute("input.value", "ALLOWED_PUBLIC_PROMPT")
    assert "ALLOWED_PUBLIC_PROMPT" in _span_blob(exporter2)
    assert sink.exported_traces == 2
    assert sink.dropped_traces == 5

    # Offline guardrail: CONTEXT_LAKE_OFFLINE=1 uses _OfflineNoopSpanProcessor (zero network I/O)
    assert os.environ.get("CONTEXT_LAKE_OFFLINE") == "1"
    offline_status = sink.reconfigure(
        enabled=True,
        otlp_endpoint="https://unreachable-offline.invalid/v1/traces",
        allow_content=False,
    )
    assert offline_status["active"] is True
    assert offline_status["wall_filter_enforced"] is True
    assert sink._offline_mode_active is True
    with tracer.start_as_current_span("offline-pub") as sp:
        registry.mark(sp.get_span_context().trace_id, "public_side")
    with tracer.start_as_current_span("offline-priv") as sp:
        registry.mark(sp.get_span_context().trace_id, "private_side")
    assert sink.exported_traces == 3
    assert sink.dropped_traces == 6

    sink.disable()
    assert sink.active is False
    assert sink.status()["wall_filter_enforced"] is True


# ---------------------------------------------------------------------------
# 4. CuratorScheduler Lifecycle, Lock Serialization & Least-Privilege Principals
# ---------------------------------------------------------------------------


def test_curator_service_principals_are_least_privilege_and_wall_scoped() -> None:
    for ws in (WallSide.public_side, WallSide.private_side, WallSide.above_the_wall):
        p = make_curator_service_principal(ws)
        assert p.user_id == f"agent:curator:{ws.value}"
        assert p.wall_side == ws
        assert p.actor_mode == "service"
        assert p.channel_mode == "direct"
        assert p.roles == frozenset({"curator_agent"})
        assert "fund-stewards" not in p.groups
        assert "investment-team" not in p.groups
        assert p.revoked is False
    # Verify model boundary fail-closed behavior for walls
    assert external_model_allowed([WallSide.public_side]) is True
    assert external_model_allowed([WallSide.private_side]) is False
    assert external_model_allowed([WallSide.above_the_wall]) is False


@pytest.mark.asyncio
async def test_curator_scheduler_lifecycle_and_lock_serialization(api_app: Any) -> None:
    ctx = api_app.state.runtime
    scheduler = CuratorScheduler(
        get_store=lambda: ctx.registry.store,
        get_policy=lambda: ctx.registry.policy,
        get_versions=lambda: ctx.registry.versions,
        get_skills=lambda: ctx.skills,
        repo_root=ctx.repo_root,
        interval_override_seconds=0.05,
    )

    # Default disabled: zero background tasks
    st0 = scheduler.status()
    assert st0["running"] is False
    assert st0["next_run_at"] is None
    assert st0["total_runs"] == 0

    try:
        # Enable -> starts loop, fires periodic pass on short interval
        await scheduler.reconfigure(CuratorConfig(enabled=True, interval_minutes=1, wall_sides=[WallSide.public_side]))
        assert scheduler.status()["running"] is True
        assert scheduler.status()["next_run_at"] is not None

        for _ in range(30):
            if scheduler.status()["total_runs"] >= 1:
                break
            await asyncio.sleep(0.02)
        st1 = scheduler.status()
        assert st1["total_runs"] >= 1
        assert len(st1["last_passes"]) >= 1
        assert st1["last_passes"][0]["wall_side"] == "public_side"
        assert st1["last_passes"][0]["status"] == "completed"

        # Disable -> cleanly cancels background task
        await scheduler.reconfigure(CuratorConfig(enabled=False, interval_minutes=60, wall_sides=[WallSide.public_side]))
        assert scheduler.status()["running"] is False
        assert scheduler.status()["next_run_at"] is None

        # Verify asyncio.Lock serialization: concurrent run_wall_pass calls never overlap
        active_now = 0
        max_concurrent = 0
        orig_run = BackgroundCurator.run_wall_pass

        async def _instrumented_run(self: BackgroundCurator, **kwargs: Any) -> Any:
            nonlocal active_now, max_concurrent
            active_now += 1
            max_concurrent = max(max_concurrent, active_now)
            await asyncio.sleep(0.04)
            try:
                return await orig_run(self, **kwargs)
            finally:
                active_now -= 1

        orig_attr = BackgroundCurator.run_wall_pass
        BackgroundCurator.run_wall_pass = _instrumented_run  # type: ignore[method-assign]
        try:
            await asyncio.gather(
                scheduler.run_wall_pass(WallSide.public_side),
                scheduler.run_wall_pass(WallSide.private_side),
            )
        finally:
            BackgroundCurator.run_wall_pass = orig_attr  # type: ignore[method-assign]
        assert max_concurrent == 1, f"Passes overlapped! max_concurrent={max_concurrent}"
    finally:
        await scheduler.stop()


# ---------------------------------------------------------------------------
# 5. Upgraded BackgroundCurator: Nuggets -> ChangeSets, Ratification, Zero Bleed, Stale Items & Legacy Patches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_curator_nuggets_to_changesets_ratification_events_and_wall_isolation(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    analyst = mock_headers("user:public-analyst")
    priv_user = mock_headers("user:private-deal-team")
    steward = mock_headers("user:fund-steward")
    overage = mock_headers("user:overage-director", groups_overage=True)

    # 1. Seed 3 public ingested nuggets across skill_procedure, data_access_guidance, domain_knowledge
    pub_targets = [
        ("skill_procedure", "crm-fund-mapping", "kf:skill-crm-fund-mapping", "step-by-step-procedure"),
        ("data_access_guidance", None, "kf:dag-live-admin-nav", "live-query-contract"),
        ("domain_knowledge", None, "kf:domain-dual-role-party-policy", "operational-requirement"),
    ]
    pub_nids: list[str] = []
    secret_prose = "UNIQUE_NUGGET_PROSE_MUST_NOT_APPEAR_ON_WIRE_9981"
    for label, skill_id, item_id, sec_id in pub_targets:
        payload: dict[str, Any] = {
            "kind": "correction",
            "title": f"M3 test fix ({label})",
            "trace_id": f"tr-m3-{label}",
            "source_platform": "langsmith",
            "knowledge_item_id": item_id,
            "section_id": sec_id,
            "snippet_excerpt": f"{secret_prose} excerpt for {label}",
            "suggested_fix": f"{secret_prose} verified rule for {label}.",
            "auto_propose": False,
        }
        if skill_id:
            payload["skill_id"] = skill_id
        r = await api_client.post("/api/v1/knowledge/nuggets", headers=analyst, json=payload)
        assert r.status_code == 201, r.text
        assert r.json()["nugget"]["status"] == "ingested"
        pub_nids.append(r.json()["nugget"]["nugget_id"])

    # 2. Seed a private_side ingested nugget with a distinct canary
    priv_canary = "CANARY_PRIVATE_CURATOR_ISOLATION_7741"
    r_priv = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_user,
        json={
            "kind": "nuance",
            "title": "Private Cobalt covenant note",
            "trace_id": "tr-m3-priv-1",
            "source_platform": "local_harness",
            "snippet_excerpt": f"{priv_canary} excerpt",
            "suggested_fix": f"{priv_canary} guidance update.",
            "wall_side": "private_side",
            "auto_propose": False,
        },
    )
    assert r_priv.status_code == 201, r_priv.text
    priv_nid = r_priv.json()["nugget"]["nugget_id"]

    # 3. Public-side pass processes ONLY public nuggets and leaks ZERO private canary
    r_pub_run = await api_client.post(
        "/api/v1/curator/run",
        headers=steward,
        json={
            "wall_side": "public_side",
            "create_change_sets": True,
            "instructions": "CUSTOM_CURATOR_INSTRUCTION_NO_WIRE_LEAK",
        },
    )
    assert r_pub_run.status_code == 200, r_pub_run.text
    assert priv_canary not in r_pub_run.text
    pub_run = r_pub_run.json()
    assert set(pub_nids).issubset(set(pub_run["processed_nugget_ids"]))
    assert priv_nid not in pub_run["processed_nugget_ids"]
    assert len(pub_run["created_change_sets"]) >= 3
    for cs in pub_run["created_change_sets"]:
        assert cs["author_id"] == "agent:curator:public_side"
        assert cs["author_id"] != "user:fund-steward"
        assert cs["status"] == "proposed"
        assert cs["items"] and cs["items"][0]["redline"]

    # Verify private nugget is still untouched (ingested)
    r_priv_chk = await api_client.get(f"/api/v1/knowledge/nuggets/{priv_nid}", headers=priv_user)
    assert r_priv_chk.status_code == 200
    assert r_priv_chk.json()["nugget"]["status"] == "ingested"

    # 4. Verify pointer-only lake.proposal.created events (ZERO prose / instructions on wire!)
    event_log = api_app.state.runtime.registry.event_log
    events, _, _ = event_log.query_since(name="lake.proposal.created", limit=50)
    assert events, "Expected lake.proposal.created events from Curator pass"
    wire_blob = json.dumps([e.model_dump(mode="json") for e in events])
    assert secret_prose not in wire_blob
    assert "CUSTOM_CURATOR_INSTRUCTION_NO_WIRE_LEAK" not in wire_blob
    assert priv_canary not in wire_blob

    # 5. Idempotency: repeat public pass must not reprocess or duplicate ChangeSets
    r_pub_run2 = await api_client.post(
        "/api/v1/curator/run",
        headers=steward,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r_pub_run2.status_code == 200
    for nid in pub_nids:
        assert nid not in r_pub_run2.json()["processed_nugget_ids"]

    # 6. Steward approves skill_procedure nugget ChangeSet -> data_epoch bumps + lake.skill_context.changed + ratified
    epochs_before = (await api_app.state.runtime.registry.store.get_epochs()).data_epoch
    r_triage = await api_client.post(
        f"/api/v1/knowledge/nuggets/{pub_nids[0]}/triage",
        headers=steward,
        json={"action": "approve", "comment": "Approved curator redline"},
    )
    assert r_triage.status_code == 200, r_triage.text
    triage_body = r_triage.json()
    assert triage_body["nugget"]["status"] == "ratified"
    assert triage_body["change_set"]["status"] == "merged"
    assert triage_body["data_epoch"] > epochs_before

    skill_events, _, _ = event_log.query_since(name="lake.skill_context.changed", limit=50)
    assert any(
        "crm-fund-mapping" in json.dumps(e.model_dump(mode="json")) for e in skill_events
    )

    # 7. Private-side pass processes ONLY the private nugget into a private_side ChangeSet
    r_priv_run = await api_client.post(
        "/api/v1/curator/run",
        headers=overage,
        json={"wall_side": "private_side", "create_change_sets": True},
    )
    assert r_priv_run.status_code == 200, r_priv_run.text
    priv_run = r_priv_run.json()
    assert priv_nid in priv_run["processed_nugget_ids"]
    priv_cs_list = [
        cs
        for cs in priv_run["created_change_sets"]
        if any(it.get("wall_side_after") == "private_side" for it in cs.get("items", []))
    ]
    assert priv_cs_list
    priv_cs_id = priv_cs_list[0]["change_id"]
    assert priv_cs_list[0]["author_id"] == "agent:curator:private_side"

    # Public analyst gets 404 on private ChangeSet; overage director gets 200
    assert (await api_client.get(f"/api/v1/change-sets/{priv_cs_id}", headers=analyst)).status_code == 404
    assert (await api_client.get(f"/api/v1/change-sets/{priv_cs_id}", headers=overage)).status_code == 200


@pytest.mark.asyncio
async def test_curator_stage1_stale_knowledge_item_creates_idempotent_changeset(
    api_app: Any,
    api_client: httpx.AsyncClient,
    tmp_path: Path,
) -> None:
    steward = mock_headers("user:fund-steward")
    ctx = api_app.state.runtime
    # Insert a KnowledgeItem pointing at a real repo-relative fixture whose expected content_sha256 disagrees with disk
    ki = KnowledgeItem(
        item_id="kf:dag-drifted-test",
        knowledge_kind="data_access_guidance",
        display_name="Drifted Guidance Test",
        slug="dag-drifted-test",
        source_path="fixtures/knowledge_factory/data_access_guidance/live_admin_nav_api.md",
        body_markdown="# Drifted Guidance\n\nStale stored text.\n",
        wall_side=WallSide.public_side,
        read_acl_groups=["firm-all"],
        write_acl_groups=["fund-stewards"],
        content_sha256=lf_sha256_text("stale-original-content"),
    )
    await ctx.registry.store.upsert_knowledge_item(ki)

    r1 = await api_client.post(
        "/api/v1/curator/run",
        headers=steward,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r1.status_code == 200, r1.text
    run1 = r1.json()
    stale_cs = [
        cs
        for cs in run1["created_change_sets"]
        if any(it.get("record_id") == "kf:dag-drifted-test" for it in cs.get("items", []))
    ]
    assert len(stale_cs) == 1
    assert stale_cs[0]["author_id"] == "agent:curator:public_side"
    assert stale_cs[0]["source"] == "agent"
    assert stale_cs[0]["status"] == "proposed"

    # Repeat pass is idempotent (no second ChangeSet for kf:dag-drifted-test)
    r2 = await api_client.post(
        "/api/v1/curator/run",
        headers=steward,
        json={"wall_side": "public_side", "create_change_sets": True},
    )
    assert r2.status_code == 200
    stale_cs2 = [
        cs
        for cs in r2.json()["created_change_sets"]
        if any(it.get("record_id") == "kf:dag-drifted-test" for it in cs.get("items", []))
    ]
    assert stale_cs2 == []


# ---------------------------------------------------------------------------
# 6. SQLite <-> OKF Live Adapter Hot-Swap Continuity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_curator_config_survives_sqlite_okf_live_hotswap(tmp_path: Path) -> None:
    app = create_app(
        runtime_dir=tmp_path / "rt",
        active_store="sqlite_bitemporal",
        active_retrieval="lexical_manifest",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    steward = mock_headers("user:fund-steward")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_put = await client.put(
                "/api/v1/curator/config",
                headers=steward,
                json={
                    "enabled": False,
                    "interval_minutes": 25,
                    "wall_sides": ["public_side", "private_side"],
                    "instructions": "Hot-swap persistence verification instructions.",
                    "otlp": {
                        "enabled": False,
                        "otlp_endpoint": "https://otel.example.com/v1/traces?api_key=DROP_ME&env=staging",
                        "service_name": "curator-hotswap-test",
                        "headers": {"Authorization": "Bearer hotswap-secret-token"},
                    },
                },
            )
            assert r_put.status_code == 200, r_put.text

            # Swap SQLite -> OKF Markdown Vault
            r_swap1 = await client.put(
                "/api/v1/config/adapters",
                headers=steward,
                json={"store": "okf_markdown_vault", "retrieval": "facet_graph"},
            )
            assert r_swap1.status_code == 200, r_swap1.text
            swap1_body = r_swap1.json()
            assert swap1_body["store"] == "okf_markdown_vault"
            assert swap1_body["synced"] is True

            r_get_okf = await client.get("/api/v1/curator/config", headers=steward)
            assert r_get_okf.status_code == 200
            assert "hotswap-secret-token" not in r_get_okf.text
            cfg_okf = r_get_okf.json()["config"]
            assert cfg_okf["interval_minutes"] == 25
            assert cfg_okf["wall_sides"] == ["public_side", "private_side"]
            assert cfg_okf["instructions"] == "Hot-swap persistence verification instructions."
            assert cfg_okf["otlp"]["headers"] == {"Authorization": "***"}
            assert cfg_okf["otlp"]["otlp_endpoint"] == "https://otel.example.com/v1/traces?env=staging"
            raw_okf = await app.state.runtime.registry.store.get_curator_config()
            assert raw_okf.otlp.headers == {"Authorization": "Bearer hotswap-secret-token"}

            # Swap OKF -> SQLite
            r_swap2 = await client.put(
                "/api/v1/config/adapters",
                headers=steward,
                json={"store": "sqlite_bitemporal", "retrieval": "lexical_manifest"},
            )
            assert r_swap2.status_code == 200, r_swap2.text
            swap2_body = r_swap2.json()
            assert swap2_body["store"] == "sqlite_bitemporal"
            assert swap2_body["synced"] is True
            raw_sql = await app.state.runtime.registry.store.get_curator_config()
            assert raw_sql.interval_minutes == 25
            assert raw_sql.otlp.headers == {"Authorization": "Bearer hotswap-secret-token"}


# ---------------------------------------------------------------------------
# 7. Security Remediation Regression Tests (DEFECT-1 through DEFECT-5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_defect1_curator_service_principals_never_escalate_to_steward_approver_or_release_manager(
    api_app: Any,
) -> None:
    ctx = api_app.state.runtime
    vc = ctx.registry.versions
    rules = load_rules()
    forbidden_groups = {"fund-stewards", "compliance-oversight", "investment-team"}

    # Seed an above_the_wall KnowledgeItem owned by compliance-oversight
    above_item = KnowledgeItem(
        item_id="kf:above-wall-compliance-policy",
        knowledge_kind="domain_knowledge",
        display_name="Above-the-Wall Compliance Policy",
        slug="above-wall-compliance-policy",
        source_path="fixtures/knowledge_factory/domain_knowledge/above_wall_policy.md",
        body_markdown="# Above-the-Wall Compliance Policy\n\nOriginal policy text.\n",
        wall_side=WallSide.above_the_wall,
        read_acl_groups=["custodian-legal-docs", "compliance-oversight"],
        write_acl_groups=["compliance-oversight"],
        content_sha256=lf_sha256_text("# Above-the-Wall Compliance Policy\n\nOriginal policy text.\n"),
    )
    await ctx.registry.store.upsert_knowledge_item(above_item)

    # Create a pending above_the_wall ChangeSet authored by a human steward
    human_steward = build_principal_from_fixture("user:fund-steward")
    after_doc = above_item.model_copy(
        update={
            "body_markdown": "# Above-the-Wall Compliance Policy\n\nProposed revision awaiting review.\n",
            "content_sha256": lf_sha256_text(
                "# Above-the-Wall Compliance Policy\n\nProposed revision awaiting review.\n"
            ),
        }
    )
    pending_cs = await vc.propose(
        title="Pending above-the-wall compliance update",
        items=[
            ChangeItemInput(
                op="upsert",
                record_type="knowledge_item",
                record_id=above_item.item_id,
                after=after_doc.model_dump(mode="json"),
            )
        ],
        principal=human_steward,
        source="nugget",
    )
    assert pending_cs.status == "proposed"

    # Verify ALL 3 curator service principals carry zero steward/approver/release-manager powers
    for ws in (WallSide.public_side, WallSide.private_side, WallSide.above_the_wall):
        sp = make_curator_service_principal(ws)
        assert curator_mod._is_steward(sp) is False
        assert api_routes._is_steward(sp) is False
        assert not sp.groups.intersection(forbidden_groups)
        assert not sp.groups.intersection(rules.release_manager_groups)

        # Cannot approve the pending above_the_wall ChangeSet:
        # public/private principals get NotFoundError (404 zero existence leakage),
        # while above_the_wall principal gets AuthorizationError (403).
        expected_exc = AuthorizationError if ws == WallSide.above_the_wall else NotFoundError
        with pytest.raises(expected_exc):
            await vc.approve(pending_cs.change_id, principal=sp)

        # Also cannot approve a same-wall ChangeSet on its own wall side (403)
        # and proposing with source="api" must NEVER trigger steward-self auto-merge.
        same_wall_item = KnowledgeItem(
            item_id=f"kf:defect1-{ws.value}-policy",
            knowledge_kind="domain_knowledge",
            display_name=f"Policy ({ws.value})",
            slug=f"defect1-{ws.value}-policy",
            source_path=f"fixtures/knowledge_factory/domain_knowledge/defect1_{ws.value}.md",
            body_markdown=f"# Policy ({ws.value})\n\nInitial text.\n",
            wall_side=ws,
            read_acl_groups=["firm-all"] if ws == WallSide.public_side else ["custodian-legal-docs"],
            write_acl_groups=["fund-stewards", "compliance-oversight"],
            content_sha256=lf_sha256_text(f"# Policy ({ws.value})\n\nInitial text.\n"),
        )
        await ctx.registry.store.upsert_knowledge_item(same_wall_item)
        same_wall_after = same_wall_item.model_copy(
            update={
                "body_markdown": f"# Policy ({ws.value})\n\nRevised text.\n",
                "content_sha256": lf_sha256_text(f"# Policy ({ws.value})\n\nRevised text.\n"),
            }
        )
        same_wall_pending = await vc.propose(
            title=f"Pending {ws.value} policy update",
            items=[
                ChangeItemInput(
                    op="upsert",
                    record_type="knowledge_item",
                    record_id=same_wall_item.item_id,
                    after=same_wall_after.model_dump(mode="json"),
                )
            ],
            principal=human_steward,
            source="nugget",
        )
        assert same_wall_pending.status == "proposed"
        with pytest.raises(AuthorizationError):
            await vc.approve(same_wall_pending.change_id, principal=sp)

        cs_api = await vc.propose(
            title=f"Curator service proposal ({ws.value})",
            items=[
                ChangeItemInput(
                    op="upsert",
                    record_type="knowledge_item",
                    record_id=same_wall_item.item_id,
                    after=same_wall_after.model_dump(mode="json"),
                )
            ],
            principal=sp,
            source="api",
        )
        assert cs_api.status == "proposed"
        assert "steward-self" not in cs_api.rule_ids

    # Service-mode principal carrying steward groups must STILL fail _is_steward
    svc_steward_spoof = human_steward.model_copy(update={"actor_mode": "service"})
    assert curator_mod._is_steward(svc_steward_spoof) is False
    assert api_routes._is_steward(svc_steward_spoof) is False


@pytest.mark.asyncio
async def test_defect1b_curator_principals_zero_write_acl_overlap_and_cannot_approve_or_reject_entities(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    ctx = api_app.state.runtime
    store = ctx.registry.store
    vc = ctx.registry.versions
    rules = load_rules()
    all_walls = (WallSide.public_side, WallSide.private_side, WallSide.above_the_wall)
    curator_principals = {ws: make_curator_service_principal(ws) for ws in all_walls}
    forbidden_write_groups = {
        "fund-stewards",
        "compliance-oversight",
        "investment-team",
        "ir-rp-team",
        "crm-writers",
        "public-research",
        "private-credit-deal-team",
        "pm-credit",
    }

    # 1. Exhaustive sweep over ALL 6 seeded store tables (entities, claims, knowledge_items,
    #    topics, vocab_terms, skill_subscriptions) AND approval_rules.yaml
    #    (release_manager_groups, approvers, delegated_approver_groups):
    #    100% ZERO overlap for all 3 curator service principals.
    state = await store.export_state()
    entities = state.get("entities", [])
    claims = state.get("claims", [])
    knowledge_items = state.get("knowledge_items", [])
    topics = state.get("topics", [])
    vocab_terms = state.get("vocab_terms", [])
    skill_subscriptions = state.get("skill_subscriptions", [])
    assert len(entities) >= 40
    assert len(claims) >= 40
    assert len(knowledge_items) >= 10
    assert len(topics) >= 10
    assert len(vocab_terms) >= 50
    assert len(skill_subscriptions) >= 1

    rule_approver_groups = {
        a.split(":", 1)[1]
        for rule in rules.rules
        for a in rule.approvers
        if a.startswith("group:")
    }
    rule_delegated_groups = {
        grp
        for rule in rules.rules
        for grp in rule.delegated_approver_groups
    }

    for ws, sp in curator_principals.items():
        assert sp.groups.intersection(forbidden_write_groups) == frozenset(), (
            f"Curator {ws.value} holds forbidden write/steward group: "
            f"{sp.groups.intersection(forbidden_write_groups)}"
        )
        assert sp.groups.intersection(rules.release_manager_groups) == frozenset()
        assert sp.groups.intersection(rule_approver_groups) == frozenset(), (
            f"Curator {ws.value} overlaps approval_rules approvers: "
            f"{sp.groups.intersection(rule_approver_groups)}"
        )
        assert sp.groups.intersection(rule_delegated_groups) == frozenset(), (
            f"Curator {ws.value} overlaps approval_rules delegated_approver_groups: "
            f"{sp.groups.intersection(rule_delegated_groups)}"
        )
        for ent in entities:
            assert sp.groups.intersection(ent.write_acl_groups) == frozenset(), (
                f"Curator {ws.value} overlaps Entity {ent.entity_id} write_acl_groups={ent.write_acl_groups}"
            )
        for clm in claims:
            assert sp.groups.intersection(clm.acl.write_acl_groups) == frozenset(), (
                f"Curator {ws.value} overlaps Claim {clm.claim_id} write_acl_groups={clm.acl.write_acl_groups}"
            )
        for ki in knowledge_items:
            assert sp.groups.intersection(ki.write_acl_groups) == frozenset(), (
                f"Curator {ws.value} overlaps KnowledgeItem {ki.item_id} write_acl_groups={ki.write_acl_groups}"
            )
        for topic in topics:
            owner_set = {topic.owner_group} if topic.owner_group else set()
            assert sp.groups.intersection(owner_set) == frozenset(), (
                f"Curator {ws.value} overlaps Topic {topic.topic_id} owner_group={topic.owner_group}"
            )
        for vterm in vocab_terms:
            owner_set = {vterm.owner_group} if vterm.owner_group else set()
            assert sp.groups.intersection(owner_set) == frozenset(), (
                f"Curator {ws.value} overlaps VocabTerm {vterm.term_id} owner_group={vterm.owner_group}"
            )
        for sub in skill_subscriptions:
            assert sp.groups.intersection(sub.write_acl_groups) == frozenset(), (
                f"Curator {ws.value} overlaps SkillSubscription {sub.subscription_id} "
                f"write_acl_groups={sub.write_acl_groups}"
            )

    # 1b. Operationally verify topic:client-commercial (owner_group="ir-rp-team"):
    #     NONE of the 3 curator service principals can approve, reject, or steward-self auto-merge.
    human_steward = build_principal_from_fixture("user:fund-steward")
    commercial_topic = next(
        (t for t in topics if t.topic_id == "topic:client-commercial"),
        None,
    )
    assert commercial_topic is not None, "Seeded topic:client-commercial missing"
    assert commercial_topic.owner_group == "ir-rp-team"
    updated_topic = commercial_topic.model_copy(
        update={"pref_label": f"{commercial_topic.pref_label} [pending defect-1b topic probe]"}
    )
    pending_topic_cs = await vc.propose(
        title="Pending update for topic:client-commercial",
        items=[
            ChangeItemInput(
                record_type="topic",
                op="upsert",
                record_id=commercial_topic.topic_id,
                after=updated_topic.model_dump(mode="json"),
            )
        ],
        principal=human_steward,
        source="nugget",
    )
    assert pending_topic_cs.status == "proposed"
    for ws, sp in curator_principals.items():
        with pytest.raises(AuthorizationError):
            await vc.approve(pending_topic_cs.change_id, principal=sp)
        with pytest.raises(AuthorizationError):
            await vc.reject(
                pending_topic_cs.change_id,
                principal=sp,
                comment="curator topic reject attempt",
            )
        assert vc.get(pending_topic_cs.change_id, principal=human_steward).status == "proposed"

        cs_topic_api = await vc.propose(
            title=f"Curator api topic proposal ({ws.value})",
            items=[
                ChangeItemInput(
                    record_type="topic",
                    op="upsert",
                    record_id=commercial_topic.topic_id,
                    after=updated_topic.model_dump(mode="json"),
                )
            ],
            principal=sp,
            source="api",
        )
        assert cs_topic_api.status == "proposed"
        assert "steward-self" not in cs_topic_api.rule_ids

    # 2. Explicitly test operational write-ACL entities from DEFECT-1B:
    #    - ent:client-helvetia-pension (crm-writers)
    #    - ent:issuer-cinder-logistics (public-research)
    #    - ent:proj-project-cobalt-lme (private-credit-deal-team, MNPI private_side)
    target_entity_specs = [
        ("ent:client-helvetia-pension", "crm-writers", WallSide.public_side),
        ("ent:issuer-cinder-logistics", "public-research", WallSide.public_side),
        ("ent:proj-project-cobalt-lme", "private-credit-deal-team", WallSide.private_side),
    ]
    for ent_id, expected_write_grp, expected_wall in target_entity_specs:
        ent = await store.get_entity(ent_id, principal=human_steward)
        assert ent is not None, f"Seeded entity {ent_id} missing"
        assert ent.wall_side == expected_wall
        assert expected_write_grp in ent.write_acl_groups

        updated_ent = ent.model_copy(
            update={"description": f"{ent.description or ent.display_name} [pending defect-1b probe]"}
        )
        pending = await vc.propose(
            title=f"Pending update for {ent_id}",
            items=[
                ChangeItemInput(
                    record_type="entity",
                    op="upsert",
                    record_id=ent.entity_id,
                    payload=updated_ent.model_dump(mode="json"),
                )
            ],
            principal=human_steward,
            source="nugget",
        )
        assert pending.status == "proposed"

        for ws, sp in curator_principals.items():
            # Cross-wall public curator must get NotFoundError (zero existence leakage);
            # same-or-higher wall curator must get AuthorizationError (403).
            is_cross_wall = ws == WallSide.public_side and expected_wall != WallSide.public_side
            expected_exc = NotFoundError if is_cross_wall else AuthorizationError

            with pytest.raises(expected_exc):
                await vc.approve(pending.change_id, principal=sp)
            with pytest.raises(expected_exc):
                await vc.reject(pending.change_id, principal=sp, comment="curator reject attempt")

            # Pending ChangeSet must remain strictly proposed (never merged or rejected)
            reloaded = vc.get(pending.change_id, principal=human_steward)
            assert reloaded.status == "proposed"

            # Proposing with source="api" must NEVER trigger steward-self auto-merge
            if is_cross_wall:
                with pytest.raises((AuthorizationError, NotFoundError)):
                    await vc.propose(
                        title=f"Cross-wall api proposal by {ws.value} on {ent_id}",
                        items=[
                            ChangeItemInput(
                                record_type="entity",
                                op="upsert",
                                record_id=ent.entity_id,
                                payload=updated_ent.model_dump(mode="json"),
                            )
                        ],
                        principal=sp,
                        source="api",
                    )
            else:
                cs_api = await vc.propose(
                    title=f"Curator api proposal by {ws.value} on {ent_id}",
                    items=[
                        ChangeItemInput(
                            record_type="entity",
                            op="upsert",
                            record_id=ent.entity_id,
                            payload=updated_ent.model_dump(mode="json"),
                        )
                    ],
                    principal=sp,
                    source="api",
                )
                assert cs_api.status == "proposed"
                assert "steward-self" not in cs_api.rule_ids

    # 3. Positive verification: agent:curator:private_side STILL reads & curates seeded MNPI
    #    private skill (cobalt-private-ops) and ent:proj-project-cobalt-lme nuggets cleanly.
    cobalt_skill_body = (
        "# cobalt-private-ops\n\n"
        "## Purpose & Binding Scope\n\n"
        "Restricted MNPI operational procedure for Project Cobalt.\n\n"
        "## Procedure\n\n"
        "Verify covenant headroom before lender call.\n"
    )
    cobalt_skill = KnowledgeItem(
        item_id="kf:skill-cobalt-private-ops",
        knowledge_kind="skill_procedure",
        display_name="SKILL: cobalt-private-ops",
        slug="cobalt-private-ops",
        source_path="skills/cobalt-private-ops/SKILL.md",
        body_markdown=cobalt_skill_body,
        wall_side=WallSide.private_side,
        read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
        write_acl_groups=["fund-stewards", "private-credit-deal-team"],
        topics=["private_credit"],
        related_entities=["proj:project-cobalt-lme"],
        content_sha256=lf_sha256_text(cobalt_skill_body),
    )
    await store.upsert_knowledge_item(cobalt_skill)

    priv_sp = curator_principals[WallSide.private_side]
    pub_sp = curator_principals[WallSide.public_side]
    assert priv_sp.groups.intersection(cobalt_skill.write_acl_groups) == frozenset()
    priv_ki_ids = {ki.item_id for ki in await store.list_knowledge_items(principal=priv_sp)}
    pub_ki_ids = {ki.item_id for ki in await store.list_knowledge_items(principal=pub_sp)}
    assert cobalt_skill.item_id in priv_ki_ids
    assert await store.get_entity("ent:proj-project-cobalt-lme", principal=priv_sp) is not None
    assert cobalt_skill.item_id not in pub_ki_ids
    assert await store.get_entity("ent:proj-project-cobalt-lme", principal=pub_sp) is None

    priv_user_hdrs = mock_headers("user:private-deal-team")
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)

    r_nug_skill = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_user_hdrs,
        json={
            "kind": "correction",
            "title": "Cobalt private skill covenant step update",
            "trace_id": "tr-cobalt-skill-1b",
            "source_platform": "local_harness",
            "skill_id": "cobalt-private-ops",
            "section_id": "procedure",
            "snippet_excerpt": "Add PIK toggle check during Cobalt lender call prep.",
            "suggested_fix": "Verify PIK toggle election notice 48h prior to Cobalt lender call.",
            "auto_propose": False,
        },
    )
    assert r_nug_skill.status_code == 201, r_nug_skill.text
    nug_skill_id = r_nug_skill.json()["nugget"]["nugget_id"]

    r_nug_ent = await api_client.post(
        "/api/v1/knowledge/nuggets",
        headers=priv_user_hdrs,
        json={
            "kind": "nuance",
            "title": "Project Cobalt LME consent threshold nuance",
            "trace_id": "tr-cobalt-ent-1b",
            "source_platform": "local_harness",
            "entity_key": "proj:project-cobalt-lme",
            "snippet_excerpt": "Supermajority threshold applies to non-pro-rata uptiering.",
            "suggested_fix": "Require 66.7% lender consent for any non-pro-rata Cobalt uptier tranche.",
            "auto_propose": False,
        },
    )
    assert r_nug_ent.status_code == 201, r_nug_ent.text
    nug_ent_id = r_nug_ent.json()["nugget"]["nugget_id"]

    r_priv_run = await api_client.post(
        "/api/v1/curator/run",
        headers=overage_hdrs,
        json={"wall_side": "private_side", "create_change_sets": True},
    )
    assert r_priv_run.status_code == 200, r_priv_run.text
    run_body = r_priv_run.json()
    assert nug_skill_id in run_body["processed_nugget_ids"]
    assert nug_ent_id in run_body["processed_nugget_ids"]

    created_by_id = {cs["change_id"]: cs for cs in run_body["created_change_sets"]}
    nug_skill_after = (
        await api_client.get(f"/api/v1/knowledge/nuggets/{nug_skill_id}", headers=priv_user_hdrs)
    ).json()["nugget"]
    nug_ent_after = (
        await api_client.get(f"/api/v1/knowledge/nuggets/{nug_ent_id}", headers=priv_user_hdrs)
    ).json()["nugget"]
    assert nug_skill_after["status"] == "proposed"
    assert nug_ent_after["status"] == "proposed"
    above_sp = curator_principals[WallSide.above_the_wall]
    for cid in (nug_skill_after["change_set_id"], nug_ent_after["change_set_id"]):
        assert cid in created_by_id
        cs_view = created_by_id[cid]
        assert cs_view["author_id"] == "agent:curator:private_side"
        assert cs_view["status"] == "proposed"
        assert "steward-self" not in cs_view.get("rule_ids", [])
        # Author curator cannot approve its own ChangeSet; other curator principals cannot approve OR reject it
        with pytest.raises(AuthorizationError):
            await vc.approve(cid, principal=priv_sp)
        with pytest.raises(AuthorizationError):
            await vc.approve(cid, principal=above_sp)
        with pytest.raises(AuthorizationError):
            await vc.reject(cid, principal=above_sp, comment="non-author curator cannot reject")
        with pytest.raises(NotFoundError):
            await vc.approve(cid, principal=pub_sp)
        with pytest.raises(NotFoundError):
            await vc.reject(cid, principal=pub_sp, comment="cross-wall curator cannot reject")


@pytest.mark.asyncio
async def test_defect2_and_defect5_otlp_endpoint_ssrf_and_trailing_crlf_rejected_via_api(
    api_client: httpx.AsyncClient,
) -> None:
    steward = mock_headers("user:fund-steward")
    blocked_endpoints = [
        "http://169\u3002254\u3002169\u3002254/v1/traces",
        "http://169\uff0e254\uff0e169\uff0e254/v1/traces",
        "http://169\uff61254\uff61169\uff61254/v1/traces",
        "http://metadata\uff0egoogle\uff0einternal/v1/traces",
        "http://\uff11\uff16\uff19.\uff12\uff15\uff14.\uff11\uff16\uff19.\uff12\uff15\uff14/v1/traces",
        "http://[64:ff9b:1::169.254.169.254]/v1/traces",
        "http://sub.instance-data.ec2.internal/v1/traces",
        "http://sub.metadata.azure.internal/v1/traces",
        "http://sub.metadata.aws.internal/v1/traces",
        "https://otel.example.com/v1/traces\r\n",
        "https://otel.example.com/v1/traces\n",
        "https://otel.example.com/v1/traces\x00",
    ]
    for bad in blocked_endpoints:
        r_nested = await api_client.put(
            "/api/v1/curator/config",
            headers=steward,
            json={"otlp": {"otlp_endpoint": bad}},
        )
        assert r_nested.status_code == 422, f"Expected 422 for nested {bad!r}, got {r_nested.status_code}: {r_nested.text}"

    # Also verify flat otlp_endpoint shorthand rejects trailing CRLF
    r_flat = await api_client.put(
        "/api/v1/curator/config",
        headers=steward,
        json={"otlp_endpoint": "https://otel.example.com/v1/traces\r\n"},
    )
    assert r_flat.status_code == 422, r_flat.text


@pytest.mark.asyncio
async def test_defect3_public_steward_cannot_wipe_higher_wall_sides_from_curator_config(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    steward = mock_headers("user:fund-steward")
    public_steward = _public_steward_jwt_headers()

    r_setup = await api_client.put(
        "/api/v1/curator/config",
        headers=steward,
        json={"wall_sides": ["public_side", "private_side"]},
    )
    assert r_setup.status_code == 200, r_setup.text

    # Public-side steward attempting to overwrite wall_sides to ["public_side"] MUST get 403
    r_wipe = await api_client.put(
        "/api/v1/curator/config",
        headers=public_steward,
        json={"wall_sides": ["public_side"]},
    )
    assert r_wipe.status_code == 403, r_wipe.text

    # Persisted CuratorConfig.wall_sides must remain intact
    stored = await api_app.state.runtime.registry.store.get_curator_config()
    assert stored.wall_sides == [WallSide.public_side, WallSide.private_side]


@pytest.mark.asyncio
async def test_defect4_cross_wall_pass_telemetry_hidden_from_public_principal(
    api_app: Any,
    api_client: httpx.AsyncClient,
) -> None:
    steward = mock_headers("user:fund-steward")
    analyst = mock_headers("user:public-analyst")

    # Execute a private_side curator pass
    r_run = await api_client.post(
        "/api/v1/curator/run",
        headers=steward,
        json={"wall_side": "private_side"},
    )
    assert r_run.status_code == 200, r_run.text

    # Public analyst must NOT see private_side pass telemetry on /status or /config
    for path in ("/api/v1/curator/status", "/api/v1/curator/config"):
        r_pub = await api_client.get(path, headers=analyst)
        assert r_pub.status_code == 200, r_pub.text
        sched_pub = r_pub.json()["scheduler"]
        assert all(p["wall_side"] == "public_side" for p in sched_pub["last_passes"])
        assert sched_pub["last_passes"] == []
        assert sched_pub["total_runs"] == 0
        assert sched_pub["last_run_at"] is None
        assert sched_pub["active_wall_side"] is None
        assert sched_pub["in_progress"] is False

        r_stw = await api_client.get(path, headers=steward)
        assert r_stw.status_code == 200, r_stw.text
        sched_stw = r_stw.json()["scheduler"]
        assert sched_stw["total_runs"] >= 1
        assert sched_stw["last_run_at"] is not None
        assert any(p["wall_side"] == "private_side" for p in sched_stw["last_passes"])

    # In-flight private_side pass must also mask active_wall_side and in_progress for public callers
    sched = api_app.state.runtime.curator_scheduler
    prev_in_progress = sched._in_progress
    prev_active_wall = sched._active_wall_side
    try:
        sched._in_progress = True
        sched._active_wall_side = "private_side"
        pub_principal = build_principal_from_fixture("user:public-analyst")
        stw_principal = build_principal_from_fixture("user:fund-steward")
        pub_st = sched.status(principal=pub_principal)
        assert pub_st["in_progress"] is False
        assert pub_st["active_wall_side"] is None
        stw_st = sched.status(principal=stw_principal)
        assert stw_st["in_progress"] is True
        assert stw_st["active_wall_side"] == "private_side"
        internal_st = sched.status()
        assert internal_st["in_progress"] is True
        assert internal_st["active_wall_side"] == "private_side"
    finally:
        sched._in_progress = prev_in_progress
        sched._active_wall_side = prev_active_wall


def test_defect5_uppercase_content_attributes_scrubbed_when_allow_content_false() -> None:
    exporter = InMemorySpanExporter()
    registry = ct._TraceWallRegistry()
    filt = ct.WallSideExportFilter(
        SimpleSpanProcessor(exporter),
        allow_content=False,
        registry=registry,
    )
    provider = TracerProvider()
    provider.add_span_processor(filt)
    tracer = provider.get_tracer("test-case-scrub")

    with tracer.start_as_current_span("public.uppercase.content") as sp:
        registry.mark(sp.get_span_context().trace_id, "public_side")
        sp.set_attribute(ct.WALL_SIDE_ATTR, "public_side")
        sp.set_attribute("GEN_AI.PROMPT", "SECRET_UPPERCASE_PROMPT_BODY")
        sp.set_attribute("LLM.INPUT_MESSAGES", "SECRET_UPPERCASE_LLM_INPUT")
        sp.set_attribute("safe.meta", "keep-me")

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert "GEN_AI.PROMPT" not in attrs
    assert "LLM.INPUT_MESSAGES" not in attrs
    assert attrs.get("safe.meta") == "keep-me"
    assert filt.exported_traces == 1
    assert filt.dropped_traces == 0
    provider.shutdown()


@pytest.mark.asyncio
async def test_defect6_non_public_stale_draft_patch_dedup_and_compartment_acl_parity(
    tmp_path: Path,
) -> None:
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)
    overage_principal = build_principal_from_fixture("user:overage-director")
    pub_analyst = build_principal_from_fixture("user:public-analyst")
    pub_curator = make_curator_service_principal(WallSide.public_side)
    priv_curator = make_curator_service_principal(WallSide.private_side)
    above_curator = make_curator_service_principal(WallSide.above_the_wall)

    # 1. Verify 3-pass idempotency + exact compartment ACL preservation across
    #    public_side, private_side, and above_the_wall on SQLite AND private_side on OKF Markdown Vault.
    store_wall_matrix: list[tuple[str, list[WallSide]]] = [
        ("sqlite_bitemporal", [WallSide.public_side, WallSide.private_side, WallSide.above_the_wall]),
        ("okf_markdown_vault", [WallSide.private_side]),
    ]
    for store_kind, walls in store_wall_matrix:
        temp_repo = tmp_path / f"repo-{store_kind}"
        shutil.copytree(REPO_ROOT / "fixtures", temp_repo / "fixtures")
        app = create_app(
            runtime_dir=tmp_path / f"rt-{store_kind}",
            repo_root=temp_repo,
            active_store=store_kind,
            active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
            llm_mode="deterministic",
            compile_initial_snapshots=False,
        )
        async with app.router.lifespan_context(app):
            store = app.state.runtime.registry.store
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                for ws in walls:
                    rel_src = f"fixtures/knowledge_factory/domain_knowledge/{store_kind}-{ws.value}-stale-source.md"
                    src_file = temp_repo / rel_src
                    initial_text = f"# Stale Probe ({store_kind} / {ws.value})\n\nInitial version.\n"
                    src_file.write_text(initial_text, encoding="utf-8")

                    if ws == WallSide.public_side:
                        read_groups = ["firm-all"]
                        write_groups = ["fund-stewards"]
                    elif ws == WallSide.private_side:
                        read_groups = ["mnpi-project-cobalt", "compliance-oversight"]
                        write_groups = ["fund-stewards", "private-credit-deal-team"]
                    else:
                        read_groups = ["custodian-legal-docs", "compliance-oversight"]
                        write_groups = ["compliance-oversight"]

                    item_id = f"kf:defect6-stale-{store_kind}-{ws.value}"
                    stale_ki = KnowledgeItem(
                        item_id=item_id,
                        knowledge_kind="domain_knowledge",
                        display_name=f"Stale Probe {ws.value}",
                        slug=f"defect6-stale-{store_kind}-{ws.value}",
                        source_path=rel_src,
                        body_markdown=initial_text,
                        wall_side=ws,
                        read_acl_groups=read_groups,
                        write_acl_groups=write_groups,
                        content_sha256=lf_sha256_text(initial_text),
                    )
                    await store.upsert_knowledge_item(stale_ki)

                    # Mutate the source file on disk to trigger Stage 1 SHA-256 hash_mismatch
                    src_file.write_text(initial_text + "\nDrifted line on disk.\n", encoding="utf-8")

                    pass_patch_counts: list[int] = []
                    pass_cs_counts: list[int] = []
                    for _ in range(3):
                        r_run = await client.post(
                            "/api/v1/curator/run",
                            headers=overage_hdrs,
                            json={"wall_side": ws.value, "create_change_sets": True},
                        )
                        assert r_run.status_code == 200, r_run.text
                        body = r_run.json()
                        matching_patches = [
                            p for p in body["created_patches"] if p["target_id"] == item_id
                        ]
                        matching_cs = [
                            cs
                            for cs in body["created_change_sets"]
                            if any(it.get("record_id") == item_id for it in cs.get("items", []))
                        ]
                        pass_patch_counts.append(len(matching_patches))
                        pass_cs_counts.append(len(matching_cs))

                    assert pass_patch_counts == [1, 0, 0], (
                        f"{store_kind}/{ws.value} expected [1, 0, 0] patches, got {pass_patch_counts}"
                    )
                    assert pass_cs_counts == [1, 0, 0], (
                        f"{store_kind}/{ws.value} expected [1, 0, 0] change sets, got {pass_cs_counts}"
                    )

                    overage_patches = [
                        p
                        for p in await store.list_curator_patches(
                            principal=overage_principal, status="all"
                        )
                        if p.target_id == item_id
                    ]
                    assert len(overage_patches) == 1
                    stored_patch = overage_patches[0]
                    assert stored_patch.wall_side == ws

                    if ws == WallSide.private_side:
                        assert "mnpi-project-cobalt" in stored_patch.read_acl_groups
                        assert "compliance-oversight" in stored_patch.read_acl_groups
                        assert CURATOR_SERVICE_GROUP in stored_patch.read_acl_groups
                        assert "private-credit-deal-team" not in stored_patch.read_acl_groups
                        assert "firm-all" not in stored_patch.read_acl_groups

                        priv_cur_patches = [
                            p
                            for p in await store.list_curator_patches(
                                principal=priv_curator, status="all"
                            )
                            if p.target_id == item_id
                        ]
                        assert len(priv_cur_patches) == 1
                        assert [
                            p
                            for p in await store.list_curator_patches(
                                principal=pub_analyst, status="all"
                            )
                            if p.target_id == item_id
                        ] == []
                        assert [
                            p
                            for p in await store.list_curator_patches(
                                principal=pub_curator, status="all"
                            )
                            if p.target_id == item_id
                        ] == []
                    elif ws == WallSide.above_the_wall:
                        assert "custodian-legal-docs" in stored_patch.read_acl_groups
                        assert "compliance-oversight" in stored_patch.read_acl_groups
                        assert CURATOR_SERVICE_GROUP in stored_patch.read_acl_groups
                        assert "private-credit-deal-team" not in stored_patch.read_acl_groups
                        assert len(
                            [
                                p
                                for p in await store.list_curator_patches(
                                    principal=above_curator, status="all"
                                )
                                if p.target_id == item_id
                            ]
                        ) == 1
                        for lower in (pub_analyst, pub_curator, priv_curator):
                            assert [
                                p
                                for p in await store.list_curator_patches(
                                    principal=lower, status="all"
                                )
                                if p.target_id == item_id
                            ] == []

                # 2. Verify 3 consecutive private_side runs over a stale private_side Claim
                #    (missing_source) ALSO deduplicate cleanly and preserve the Claim's read_acl_groups.
                if store_kind == "sqlite_bitemporal":
                    stale_claim = (
                        await store.write_claim(
                            ClaimCreateInput(
                                subject_id="ent:proj-project-cobalt-lme",
                                predicate="lme_consent_memo",
                                object_value="66.7% supermajority threshold",
                                epistemic_status="approved_fact",
                                source_system="deal_room",
                                evidence_uri="fixtures/nonexistent_cobalt_memo_defect6.txt",
                                content_sha256=lf_sha256_text("missing-cobalt-evidence"),
                                wall_side=WallSide.private_side,
                                read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
                                write_acl_groups=["fund-stewards", "private-credit-deal-team"],
                            ),
                            principal=overage_principal,
                        )
                    ).claim
                    claim_pass_counts: list[int] = []
                    for _ in range(3):
                        r_claim_run = await client.post(
                            "/api/v1/curator/run",
                            headers=overage_hdrs,
                            json={"wall_side": "private_side", "create_change_sets": True},
                        )
                        assert r_claim_run.status_code == 200, r_claim_run.text
                        claim_patches = [
                            p
                            for p in r_claim_run.json()["created_patches"]
                            if p["target_id"] == stale_claim.claim_id
                        ]
                        claim_pass_counts.append(len(claim_patches))
                    assert claim_pass_counts == [1, 0, 0], (
                        f"Expected [1, 0, 0] stale Claim patches, got {claim_pass_counts}"
                    )
                    stored_claim_patches = [
                        p
                        for p in await store.list_curator_patches(
                            principal=overage_principal, status="all"
                        )
                        if p.target_id == stale_claim.claim_id
                    ]
                    assert len(stored_claim_patches) == 1
                    cp = stored_claim_patches[0]
                    assert cp.wall_side == WallSide.private_side
                    assert cp.source_claim_ids == [stale_claim.claim_id]
                    assert "mnpi-project-cobalt" in cp.read_acl_groups
                    assert "compliance-oversight" in cp.read_acl_groups
                    assert CURATOR_SERVICE_GROUP in cp.read_acl_groups
                    assert "private-credit-deal-team" not in cp.read_acl_groups
                    assert len(
                        [
                            p
                            for p in await store.list_curator_patches(
                                principal=priv_curator, status="all"
                            )
                            if p.target_id == stale_claim.claim_id
                        ]
                    ) == 1
                    assert [
                        p
                        for p in await store.list_curator_patches(
                            principal=pub_analyst, status="all"
                        )
                        if p.target_id == stale_claim.claim_id
                    ] == []
                    assert [
                        p
                        for p in await store.list_curator_patches(
                            principal=pub_curator, status="all"
                        )
                        if p.target_id == stale_claim.claim_id
                    ] == []

                    # 3. Verify entity=None fallback on a private_side quarantined observation
                    #    (ent:issuer-solis-medtech is unreadable by agent:curator:private_side)
                    #    never stamps "firm-all" and deduplicates across consecutive passes.
                    assert (
                        await store.get_entity("ent:issuer-solis-medtech", principal=priv_curator)
                        is None
                    )
                    orphan_obs = (
                        await store.write_claim(
                            ClaimCreateInput(
                                subject_id="ent:issuer-solis-medtech",
                                predicate="knowledge_gap_report",
                                object_value="Private observation on restricted entity",
                                epistemic_status="unverified_observation",
                                kind="observation",
                                source_system="agent_observation",
                                wall_side=WallSide.private_side,
                                read_acl_groups=["mnpi-project-cobalt", "compliance-oversight"],
                                write_acl_groups=["fund-stewards"],
                            ),
                            principal=overage_principal,
                        )
                    ).claim
                    obs_counts: list[int] = []
                    for _ in range(2):
                        r_obs = await client.post(
                            "/api/v1/curator/run",
                            headers=overage_hdrs,
                            json={"wall_side": "private_side", "create_change_sets": False},
                        )
                        assert r_obs.status_code == 200, r_obs.text
                        obs_counts.append(
                            len(
                                [
                                    p
                                    for p in r_obs.json()["created_patches"]
                                    if p["target_id"] == orphan_obs.subject_id
                                ]
                            )
                        )
                    assert obs_counts == [1, 0]
                    orphan_patches = [
                        p
                        for p in await store.list_curator_patches(
                            principal=overage_principal, status="all"
                        )
                        if p.target_id == orphan_obs.subject_id
                    ]
                    assert len(orphan_patches) == 1
                    assert "firm-all" not in orphan_patches[0].read_acl_groups
                    assert "mnpi-project-cobalt" in orphan_patches[0].read_acl_groups
                    assert CURATOR_SERVICE_GROUP in orphan_patches[0].read_acl_groups
                    assert [
                        p
                        for p in await store.list_curator_patches(
                            principal=pub_analyst, status="all"
                        )
                        if p.target_id == orphan_obs.subject_id
                    ] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_defect8a_private_observation_on_public_entity_preserves_compartment_acl(
    store_kind: str,
    tmp_path: Path,
) -> None:
    """DEFECT-8A: private_side observations on a public_side entity never widen to entity ACLs or merge compartments."""
    app = create_app(
        runtime_dir=tmp_path / f"rt-defect8a-{store_kind}",
        active_store=store_kind,
        active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    priv_hdrs = mock_headers("user:private-deal-team")
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)
    steward_hdrs = mock_headers("user:fund-steward")
    pub_hdrs = mock_headers("user:public-analyst")

    cobalt_canary = "CANARY_COBALT_ONLY_MNPI_8842"
    custodian_canary = "CANARY_CUSTODIAN_ONLY_MNPI_8843"

    async def _submit_and_approve(client: httpx.AsyncClient, *, predicate: str, value: str, groups: list[str]) -> str:
        r_post = await client.post(
            "/api/v1/claims",
            headers=priv_hdrs,
            json={
                "subject_id": "ent:issuer-cinder-logistics",
                "predicate": predicate,
                "object_value": value,
                "kind": "observation",
                "context_purpose": "private_underwriting",
                "scope_type": "firm",
                "scope_id": "firm",
                "channel": "fact",
                "epistemic_status": "unverified_observation",
                "source_system": "private-dataroom",
                "wall_side": "private_side",
                "read_acl_groups": groups,
            },
        )
        assert r_post.status_code in (200, 201, 202), f"{store_kind}: {r_post.status_code} {r_post.text}"
        body = r_post.json()
        if r_post.status_code == 202:
            cs_id = (
                body.get("pending_approval", {}).get("change_id")
                or body.get("change_id")
                or body["change_set"]["change_id"]
            )
            r_app = await client.post(
                f"/api/v1/change-sets/{cs_id}/approve",
                headers=overage_hdrs,
                json={"comment": "Approve MNPI observation for defect-8a regression"},
            )
            assert r_app.status_code == 200, f"{store_kind}: {r_app.status_code} {r_app.text}"
            return cs_id
        return body.get("claim", {}).get("claim_id", "")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. File two private_side unverified_observations in DISTINCT MNPI compartments on public entity ent:issuer-cinder-logistics
            await _submit_and_approve(
                client,
                predicate="cobalt_mnpi_note",
                value=f"Project Cobalt restricted diligence: {cobalt_canary}",
                groups=["mnpi-project-cobalt"],
            )
            await _submit_and_approve(
                client,
                predicate="custodian_mnpi_note",
                value=f"Custodian legal diligence: {custodian_canary}",
                groups=["custodian-legal-docs"],
            )

            # Confirm user:fund-steward (lacks mnpi-project-cobalt) CANNOT read the cobalt claim directly
            r_claims_fs = await client.get(
                "/api/v1/claims",
                params={"subject_id": "ent:issuer-cinder-logistics"},
                headers=steward_hdrs,
            )
            assert r_claims_fs.status_code == 200
            assert cobalt_canary not in r_claims_fs.text

            # 2. Run private_side curator pass (as fund-steward to also test response filtering)
            r_run_fs = await client.post(
                "/api/v1/curator/run",
                headers=steward_hdrs,
                json={"wall_side": "private_side", "create_change_sets": False},
            )
            assert r_run_fs.status_code == 200, r_run_fs.text
            assert cobalt_canary not in r_run_fs.text

            # 3. user:fund-steward gets ZERO cobalt patches and ZERO canary bytes on GET /api/v1/curator/patches?status=all
            r_patches_fs = await client.get("/api/v1/curator/patches", params={"status": "all"}, headers=steward_hdrs)
            assert r_patches_fs.status_code == 200, r_patches_fs.text
            assert cobalt_canary not in r_patches_fs.text
            fs_cinder_patches = [
                p for p in r_patches_fs.json()["patches"] if p["target_id"] == "ent:issuer-cinder-logistics"
            ]
            assert len(fs_cinder_patches) == 1
            assert "custodian-legal-docs" in fs_cinder_patches[0]["read_acl_groups"]
            assert "mnpi-project-cobalt" not in fs_cinder_patches[0]["read_acl_groups"]
            assert "firm-all" not in fs_cinder_patches[0]["read_acl_groups"]
            assert custodian_canary in json.dumps(fs_cinder_patches[0])

            # 4. user:private-deal-team and user:overage-director see TWO separate, non-merged patches
            #    preserving exact compartment ACLs and zero "firm-all".
            for authorized_hdrs in (priv_hdrs, overage_hdrs):
                r_patches_auth = await client.get(
                    "/api/v1/curator/patches",
                    params={"status": "all"},
                    headers=authorized_hdrs,
                )
                assert r_patches_auth.status_code == 200, r_patches_auth.text
                cinder_patches = [
                    p for p in r_patches_auth.json()["patches"] if p["target_id"] == "ent:issuer-cinder-logistics"
                ]
                assert len(cinder_patches) == 2, f"Expected 2 non-merged compartment patches, got {cinder_patches}"

                cobalt_patches = [p for p in cinder_patches if cobalt_canary in json.dumps(p)]
                custodian_patches = [p for p in cinder_patches if custodian_canary in json.dumps(p)]
                assert len(cobalt_patches) == 1
                assert len(custodian_patches) == 1

                cp = cobalt_patches[0]
                assert cp["wall_side"] == "private_side"
                assert "mnpi-project-cobalt" in cp["read_acl_groups"]
                assert "custodian-legal-docs" not in cp["read_acl_groups"]
                assert "firm-all" not in cp["read_acl_groups"]
                assert custodian_canary not in json.dumps(cp)

                lp = custodian_patches[0]
                assert lp["wall_side"] == "private_side"
                assert "custodian-legal-docs" in lp["read_acl_groups"]
                assert "mnpi-project-cobalt" not in lp["read_acl_groups"]
                assert "firm-all" not in lp["read_acl_groups"]
                assert cobalt_canary not in json.dumps(lp)

            # 5. Public analyst sees zero leaked patches / canary bytes
            r_patches_pub = await client.get("/api/v1/curator/patches", params={"status": "all"}, headers=pub_hdrs)
            assert r_patches_pub.status_code == 200
            assert cobalt_canary not in r_patches_pub.text
            assert custodian_canary not in r_patches_pub.text

    # 6. Verify curator_routes._require_steward symmetry with curator._is_steward
    fund_steward = build_principal_from_fixture("user:fund-steward")
    for ws in (WallSide.public_side, WallSide.private_side, WallSide.above_the_wall):
        with pytest.raises(AuthorizationError):
            api_curator_routes._require_steward(make_curator_service_principal(ws))
        forged = fund_steward.model_copy(update={"user_id": f"agent:curator:{ws.value}", "actor_mode": "obo"})
        with pytest.raises(AuthorizationError):
            api_curator_routes._require_steward(forged)


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_defect8b_raw_store_diff_staleness_respects_principal_compartment_acls(
    store_kind: str,
    tmp_path: Path,
) -> None:
    """DEFECT-8B: raw StorePort.diff_staleness(), stale patch synthesis, and staleness_report enforce compartment ACLs."""
    policy = PolicyEngine()
    if store_kind == "sqlite_bitemporal":
        raw_store: Any = SqliteBitemporalStore(
            tmp_path / "raw_defect8b.sqlite3",
            policy=policy,
            repo_root=REPO_ROOT,
        )
    else:
        raw_store = OkfMarkdownVaultStore(
            tmp_path / "raw_defect8b_okf",
            policy=policy,
            repo_root=REPO_ROOT,
        )
    assert isinstance(raw_store, StalenessCheckable)

    fund_steward = build_principal_from_fixture("user:fund-steward")
    overage_director = build_principal_from_fixture("user:overage-director")
    priv_curator = make_curator_service_principal(WallSide.private_side)

    try:
        await seed_store_from_fixtures(raw_store, repo_root=REPO_ROOT)

        # 1. Seed a restricted private-credit-deal-team-only stale Claim (unreadable by BOTH
        #    agent:curator:private_side AND user:fund-steward).
        solis_claim_id = "clm-probe-solis-raw-stale"
        solis_canary = "CANARY_RAW_9922"
        solis_uri = f"fixtures/secret_solis_tlb_{solis_canary}.pdf"
        await raw_store.write_claim(
            ClaimCreateInput(
                claim_id=solis_claim_id,
                subject_id="ent:issuer-solis-medtech",
                predicate="tlb_pricing_memo",
                object_value=f"Restricted Solis TLB terms ({solis_canary})",
                epistemic_status="approved_fact",
                source_system="deal_room",
                evidence_uri=solis_uri,
                content_sha256="c" * 64,
                wall_side=WallSide.private_side,
                read_acl_groups=["private-credit-deal-team"],
                write_acl_groups=["private-credit-deal-team"],
            ),
            principal=overage_director,
        )

        # 2. Seed a mnpi-project-cobalt-only stale Claim (readable by agent:curator:private_side
        #    and overage_director, NOT readable by user:fund-steward) to verify caller-scoped staleness_report.
        cobalt_claim_id = "clm-probe-cobalt-caller-filter"
        cobalt_canary = "CANARY_CALLER_FILTER_9923"
        cobalt_uri = f"fixtures/secret_cobalt_{cobalt_canary}.pdf"
        await raw_store.write_claim(
            ClaimCreateInput(
                claim_id=cobalt_claim_id,
                subject_id="ent:proj-project-cobalt-lme",
                predicate="lme_covenant_memo",
                object_value=f"Cobalt covenant addendum ({cobalt_canary})",
                epistemic_status="approved_fact",
                source_system="deal_room",
                evidence_uri=cobalt_uri,
                content_sha256="d" * 64,
                wall_side=WallSide.private_side,
                read_acl_groups=["mnpi-project-cobalt"],
                write_acl_groups=["private-credit-deal-team"],
            ),
            principal=overage_director,
        )

        # Confirm raw store diff_staleness() itself sees the restricted Solis claim (precondition)
        raw_diff = await raw_store.diff_staleness(wall_side="private_side")
        assert any(s.claim_id == solis_claim_id for s in raw_diff.stale_items)

        curator = BackgroundCurator(store=raw_store, policy=policy, repo_root=REPO_ROOT)
        result = await curator.run_wall_pass(
            wall_side=WallSide.private_side,
            caller_principal=fund_steward,
            create_change_sets=False,
        )

        # 3. Assert ZERO leakage of clm-probe-solis-raw-stale / CANARY_RAW_9922
        stale_blob = json.dumps([s.model_dump(mode="json") for s in result.staleness_report.stale_items])
        assert solis_claim_id not in stale_blob
        assert solis_canary not in stale_blob
        assert cobalt_claim_id not in stale_blob
        assert cobalt_canary not in stale_blob

        created_blob = json.dumps([p.model_dump(mode="json") for p in result.created_patches])
        assert solis_claim_id not in created_blob
        assert solis_canary not in created_blob
        assert cobalt_claim_id not in created_blob
        assert cobalt_canary not in created_blob

        fs_patches = await raw_store.list_curator_patches(principal=fund_steward, status="all")
        fs_blob = json.dumps([p.model_dump(mode="json") for p in fs_patches])
        assert solis_claim_id not in fs_blob
        assert solis_canary not in fs_blob
        assert cobalt_claim_id not in fs_blob
        assert cobalt_canary not in fs_blob

        # Even overage_director must see ZERO patches for solis_claim_id (agent:curator:private_side lacks access),
        # while seeing the properly compartmentalized cobalt_claim_id patch.
        ov_patches = await raw_store.list_curator_patches(principal=overage_director, status="all")
        assert not any(p.target_id == solis_claim_id for p in ov_patches)
        cobalt_stored = [p for p in ov_patches if p.target_id == cobalt_claim_id]
        assert len(cobalt_stored) == 1
        assert "mnpi-project-cobalt" in cobalt_stored[0].read_acl_groups
        assert "firm-all" not in cobalt_stored[0].read_acl_groups
        assert "compliance-oversight" not in cobalt_stored[0].read_acl_groups

        # 4. Direct fail-closed check on _synthesize_draft_patches with unauthorized/orphan StalenessItems
        synthetic_report = StalenessReport(
            checked_count=3,
            stale_items=[
                StalenessItem(
                    claim_id=solis_claim_id,
                    evidence_path=solis_uri,
                    expected_sha256="c" * 64,
                    actual_sha256=None,
                    reason="missing_source",
                    wall_side=WallSide.private_side,
                ),
                StalenessItem(
                    item_id="kf:nonexistent-unauthorized-item",
                    evidence_path="fixtures/secret_ki.md",
                    expected_sha256="e" * 64,
                    actual_sha256=None,
                    reason="missing_source",
                    wall_side=WallSide.private_side,
                ),
                StalenessItem(
                    claim_id=None,
                    item_id=None,
                    evidence_path="fixtures/orphan_no_owner.md",
                    expected_sha256="f" * 64,
                    actual_sha256=None,
                    reason="missing_source",
                    wall_side=WallSide.private_side,
                ),
            ],
            wall_side=WallSide.private_side,
        )
        synth_patches = await curator._synthesize_draft_patches(
            principal=priv_curator,
            staleness=synthetic_report,
            target_ws=WallSide.private_side,
        )
        assert not any(
            p.target_id in {solis_claim_id, "kf:nonexistent-unauthorized-item", "fixtures/orphan_no_owner.md"}
            for p in synth_patches
        )
    finally:
        await raw_store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_defect9a_narrow_compartment_nugget_not_widened_into_broader_ki(
    store_kind: str,
    tmp_path: Path,
) -> None:
    """DEFECT-9A: narrower-compartment private_side nugget is NEVER widened into a broader same-wall KnowledgeItem."""
    temp_repo = tmp_path / f"repo-defect9a-{store_kind}"
    shutil.copytree(REPO_ROOT / "fixtures", temp_repo / "fixtures")
    app = create_app(
        runtime_dir=tmp_path / f"rt-defect9a-{store_kind}",
        repo_root=temp_repo,
        active_store=store_kind,
        active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    priv_hdrs = mock_headers("user:private-deal-team")
    steward_hdrs = mock_headers("user:fund-steward")
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)

    canary = f"CANARY_COBALT_NUGGET_COMP_LEAK_{store_kind}"
    shared_ki_id = f"kf:priv-shared-guide-{store_kind}"
    shared_body = (
        "# Shared Private Operations Guide\n\n"
        "## Procedure\n\n"
        "Follow dual-compartment private handling controls.\n"
    )

    async with app.router.lifespan_context(app):
        # Seed a private_side KnowledgeItem readable by BOTH custodian-legal-docs AND mnpi-project-cobalt
        shared_rel = f"fixtures/knowledge_factory/domain_knowledge/priv-shared-guide-{store_kind}.md"
        shared_src = temp_repo / shared_rel
        shared_src.write_text(shared_body, encoding="utf-8", newline="\n")
        shared_ki = KnowledgeItem(
            item_id=shared_ki_id,
            knowledge_kind="domain_knowledge",
            display_name="Shared Private Operations Guide",
            slug=f"priv-shared-guide-{store_kind}",
            source_path=shared_rel,
            body_markdown=shared_body,
            wall_side=WallSide.private_side,
            read_acl_groups=["custodian-legal-docs", "mnpi-project-cobalt"],
            write_acl_groups=["fund-stewards"],
            content_sha256=lf_sha256_text(shared_body),
        )
        await app.state.runtime.registry.store.upsert_knowledge_item(shared_ki)

        cobalt_only_ki_id = f"kf:cobalt-only-guide-{store_kind}"
        cobalt_only_body = "# Cobalt Operations Guide\n\n## Procedure\n\nProject Cobalt protocol.\n"
        cobalt_rel = f"fixtures/knowledge_factory/domain_knowledge/cobalt-only-guide-{store_kind}.md"
        cobalt_src = temp_repo / cobalt_rel
        cobalt_src.write_text(cobalt_only_body, encoding="utf-8", newline="\n")
        await app.state.runtime.registry.store.upsert_knowledge_item(
            KnowledgeItem(
                item_id=cobalt_only_ki_id,
                knowledge_kind="domain_knowledge",
                display_name="Cobalt Operations Guide",
                slug=f"cobalt-only-guide-{store_kind}",
                source_path=cobalt_rel,
                body_markdown=cobalt_only_body,
                wall_side=WallSide.private_side,
                read_acl_groups=["mnpi-project-cobalt"],
                write_acl_groups=["fund-stewards"],
                content_sha256=lf_sha256_text(cobalt_only_body),
            )
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. user:private-deal-team posts a narrower-compartment (mnpi-project-cobalt ONLY) nugget
            #    targeting the broader private_side KnowledgeItem with auto_propose=False.
            r_post = await client.post(
                "/api/v1/knowledge/nuggets",
                headers=priv_hdrs,
                json={
                    "kind": "correction",
                    "title": "Cobalt restricted update",
                    "knowledge_item_id": shared_ki_id,
                    "section_id": "procedure",
                    "snippet_excerpt": f"Observed secret: {canary}",
                    "suggested_fix": f"Apply cobalt control ({canary})",
                    "wall_side": "private_side",
                    "read_acl_groups": ["mnpi-project-cobalt"],
                    "auto_propose": False,
                },
            )
            assert r_post.status_code == 201, f"{store_kind}: {r_post.status_code} {r_post.text}"
            nug_data = r_post.json()["nugget"]
            nug_id = nug_data["nugget_id"]
            assert nug_data["status"] == "ingested"
            assert nug_data["read_acl_groups"] == ["mnpi-project-cobalt"]

            # 2. Confirm user:fund-steward (custodian-legal-docs, NOT mnpi-project-cobalt) gets 404 on direct GET
            r_nug_fs = await client.get(f"/api/v1/knowledge/nuggets/{nug_id}", headers=steward_hdrs)
            assert r_nug_fs.status_code == 404, r_nug_fs.text

            # 3. Execute private_side curator run with create_change_sets=True as user:fund-steward
            r_run_fs = await client.post(
                "/api/v1/curator/run",
                headers=steward_hdrs,
                json={"wall_side": "private_side", "create_change_sets": True},
            )
            assert r_run_fs.status_code == 200, r_run_fs.text
            assert canary not in r_run_fs.text
            assert nug_id not in r_run_fs.json()["processed_nugget_ids"]

            # 4. Confirm the restricted nugget was NOT widened into a ChangeSet and remains status="ingested"
            r_nug_priv = await client.get(f"/api/v1/knowledge/nuggets/{nug_id}", headers=priv_hdrs)
            assert r_nug_priv.status_code == 200, r_nug_priv.text
            assert r_nug_priv.json()["nugget"]["status"] == "ingested"
            assert r_nug_priv.json()["nugget"]["change_set_id"] is None

            # 5. Confirm user:fund-steward sees ZERO ChangeSets containing the canary
            r_cs_fs = await client.get("/api/v1/change-sets", headers=steward_hdrs)
            assert r_cs_fs.status_code == 200, r_cs_fs.text
            assert canary not in r_cs_fs.text
            for cs_summary in r_cs_fs.json().get("change_sets", []):
                r_detail = await client.get(f"/api/v1/change-sets/{cs_summary['change_id']}", headers=steward_hdrs)
                assert r_detail.status_code == 200
                assert canary not in r_detail.text

            # 6. Even when triggered by user:overage-director, the narrower nugget must NOT be widened
            #    into the broader shared KI, whereas a same-compartment cobalt nugget IS batched cleanly.
            r_post_same = await client.post(
                "/api/v1/knowledge/nuggets",
                headers=priv_hdrs,
                json={
                    "kind": "correction",
                    "title": "Cobalt same-compartment guide update",
                    "knowledge_item_id": cobalt_only_ki_id,
                    "section_id": "procedure",
                    "snippet_excerpt": "Same-compartment cobalt nuance",
                    "suggested_fix": "Verify Project Cobalt waiver checklist before commit.",
                    "wall_side": "private_side",
                    "read_acl_groups": ["mnpi-project-cobalt"],
                    "auto_propose": False,
                },
            )
            assert r_post_same.status_code == 201, r_post_same.text
            same_nug_id = r_post_same.json()["nugget"]["nugget_id"]

            r_run_ov = await client.post(
                "/api/v1/curator/run",
                headers=overage_hdrs,
                json={"wall_side": "private_side", "create_change_sets": True},
            )
            assert r_run_ov.status_code == 200, r_run_ov.text
            assert canary not in r_run_ov.text
            assert nug_id not in r_run_ov.json()["processed_nugget_ids"]
            assert same_nug_id in r_run_ov.json()["processed_nugget_ids"]

            r_nug_still = await client.get(f"/api/v1/knowledge/nuggets/{nug_id}", headers=priv_hdrs)
            assert r_nug_still.status_code == 200
            assert r_nug_still.json()["nugget"]["status"] == "ingested"
            assert r_nug_still.json()["nugget"]["change_set_id"] is None

            r_nug_same_after = await client.get(f"/api/v1/knowledge/nuggets/{same_nug_id}", headers=priv_hdrs)
            assert r_nug_same_after.status_code == 200
            assert r_nug_same_after.json()["nugget"]["status"] == "proposed"
            assert r_nug_same_after.json()["nugget"]["change_set_id"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_defect9b_checked_count_scoped_to_caller_principal_without_oracle(
    store_kind: str,
    tmp_path: Path,
) -> None:
    """DEFECT-9B + evidence_redacted defense-in-depth: checked_count and stale items have zero count oracle."""
    steward_hdrs = mock_headers("user:fund-steward")
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)
    fund_steward = build_principal_from_fixture("user:fund-steward")
    overage_director = build_principal_from_fixture("user:overage-director")

    # Create a real non-stale repo-relative source file inside a temp repo copy so we test BOTH non-stale and stale cobalt items
    temp_repo = tmp_path / f"repo-defect9b-{store_kind}"
    shutil.copytree(REPO_ROOT / "fixtures", temp_repo / "fixtures")
    non_stale_rel = f"fixtures/knowledge_factory/domain_knowledge/cobalt_non_stale_{store_kind}.md"
    non_stale_file = temp_repo / non_stale_rel
    non_stale_body = "# Cobalt Non-Stale Guidance\n\nVerified content.\n"
    non_stale_file.write_text(non_stale_body, encoding="utf-8", newline="\n")
    non_stale_sha = lf_sha256_text(non_stale_body)

    # ------------------------------------------------------------------
    # Part A: Sanctioned REST API (POST /api/v1/curator/run)
    # ------------------------------------------------------------------
    app = create_app(
        runtime_dir=tmp_path / f"rt-defect9b-{store_kind}",
        repo_root=temp_repo,
        active_store=store_kind,
        active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_base_fs = await client.post(
                "/api/v1/curator/run",
                headers=steward_hdrs,
                json={"wall_side": "private_side", "create_change_sets": False},
            )
            assert r_base_fs.status_code == 200, r_base_fs.text
            base_fs_checked = r_base_fs.json()["staleness_report"]["checked_count"]

            r_base_ov = await client.post(
                "/api/v1/curator/run",
                headers=overage_hdrs,
                json={"wall_side": "private_side", "create_change_sets": False},
            )
            assert r_base_ov.status_code == 200, r_base_ov.text
            base_ov_checked = r_base_ov.json()["staleness_report"]["checked_count"]

            # Seed: (1) non-stale cobalt KI, (2) stale cobalt KI, (3) stale cobalt Claim,
            # (4) evidence_redacted Claim (readable claim by fund-steward, cobalt-only evidence_acl_groups).
            await app.state.runtime.registry.store.upsert_knowledge_item(
                KnowledgeItem(
                    item_id=f"kf:cobalt-nonstale-oracle-{store_kind}",
                    knowledge_kind="domain_knowledge",
                    display_name="Cobalt Non-Stale Oracle Guard",
                    slug=f"cobalt-nonstale-oracle-{store_kind}",
                    source_path=non_stale_rel,
                    body_markdown=non_stale_body,
                    wall_side=WallSide.private_side,
                    read_acl_groups=["mnpi-project-cobalt"],
                    write_acl_groups=["fund-stewards"],
                    content_sha256=non_stale_sha,
                )
            )
            stale_ki_id = f"kf:cobalt-stale-oracle-{store_kind}"
            await app.state.runtime.registry.store.upsert_knowledge_item(
                KnowledgeItem(
                    item_id=stale_ki_id,
                    knowledge_kind="domain_knowledge",
                    display_name="Cobalt Stale Oracle Guard",
                    slug=f"cobalt-stale-oracle-{store_kind}",
                    source_path=f"fixtures/cobalt_stale_CANARY_9B_KI_{store_kind}.md",
                    body_markdown="# Stale Cobalt Item\n",
                    wall_side=WallSide.private_side,
                    read_acl_groups=["mnpi-project-cobalt"],
                    write_acl_groups=["fund-stewards"],
                    content_sha256="a" * 64,
                )
            )
            cobalt_clm_id = f"clm-cobalt-oracle-{store_kind}"
            await app.state.runtime.registry.store.write_claim(
                ClaimCreateInput(
                    claim_id=cobalt_clm_id,
                    subject_id="ent:proj-project-cobalt-lme",
                    predicate="cobalt_oracle_check",
                    object_value="Restricted cobalt oracle fact",
                    epistemic_status="approved_fact",
                    source_system="deal_room",
                    evidence_uri=f"fixtures/cobalt_clm_CANARY_9B_CLM_{store_kind}.pdf",
                    content_sha256="b" * 64,
                    wall_side=WallSide.private_side,
                    read_acl_groups=["mnpi-project-cobalt"],
                    write_acl_groups=["private-credit-deal-team"],
                ),
                principal=overage_director,
            )
            ev_redacted_clm_id = f"clm-ev-redacted-oracle-{store_kind}"
            await app.state.runtime.registry.store.write_claim(
                ClaimCreateInput(
                    claim_id=ev_redacted_clm_id,
                    subject_id="ent:proj-project-cobalt-lme",
                    predicate="cobalt_split_evidence_check",
                    object_value="Summary readable by legal steward; evidence restricted to cobalt",
                    epistemic_status="approved_fact",
                    source_system="deal_room",
                    evidence_uri=f"fixtures/cobalt_ev_CANARY_9B_EV_{store_kind}.pdf",
                    content_sha256="c" * 64,
                    wall_side=WallSide.private_side,
                    read_acl_groups=["custodian-legal-docs", "mnpi-project-cobalt"],
                    evidence_acl_groups=["mnpi-project-cobalt"],
                    write_acl_groups=["private-credit-deal-team"],
                ),
                principal=overage_director,
            )

            # Re-run as user:fund-steward -> strict zero existence-count oracle!
            r_after_fs = await client.post(
                "/api/v1/curator/run",
                headers=steward_hdrs,
                json={"wall_side": "private_side", "create_change_sets": False},
            )
            assert r_after_fs.status_code == 200, r_after_fs.text
            fs_rep = r_after_fs.json()["staleness_report"]
            assert fs_rep["checked_count"] == base_fs_checked
            assert fs_rep["stale_items"] == []
            assert "CANARY_9B_KI" not in r_after_fs.text
            assert "CANARY_9B_CLM" not in r_after_fs.text
            assert "CANARY_9B_EV" not in r_after_fs.text

            # Stale-claim patch for ev_redacted_clm must NOT be readable by user:fund-steward
            r_patches_fs = await client.get("/api/v1/curator/patches", params={"status": "all"}, headers=steward_hdrs)
            assert r_patches_fs.status_code == 200, r_patches_fs.text
            assert "CANARY_9B_KI" not in r_patches_fs.text
            assert "CANARY_9B_CLM" not in r_patches_fs.text
            assert "CANARY_9B_EV" not in r_patches_fs.text

            # Re-run as user:overage-director -> sees all 4 authorized cobalt records counted accurately
            r_after_ov = await client.post(
                "/api/v1/curator/run",
                headers=overage_hdrs,
                json={"wall_side": "private_side", "create_change_sets": False},
            )
            assert r_after_ov.status_code == 200, r_after_ov.text
            ov_rep = r_after_ov.json()["staleness_report"]
            assert ov_rep["checked_count"] == base_ov_checked + 4
            ov_stale_ids = {s.get("item_id") or s.get("claim_id") for s in ov_rep["stale_items"]}
            assert {stale_ki_id, cobalt_clm_id, ev_redacted_clm_id}.issubset(ov_stale_ids)

            # Verify evidence_acl_groups narrowed the stale-claim patch ACL on ev_redacted_clm
            r_patches_ov = await client.get("/api/v1/curator/patches", params={"status": "all"}, headers=overage_hdrs)
            assert r_patches_ov.status_code == 200, r_patches_ov.text
            ev_patches = [p for p in r_patches_ov.json()["patches"] if p["target_id"] == ev_redacted_clm_id]
            assert len(ev_patches) == 1
            assert "mnpi-project-cobalt" in ev_patches[0]["read_acl_groups"]
            assert "custodian-legal-docs" not in ev_patches[0]["read_acl_groups"]

    # ------------------------------------------------------------------
    # Part B: Raw StalenessCheckable stores (SqliteBitemporalStore & OkfMarkdownVaultStore)
    # ------------------------------------------------------------------
    policy = PolicyEngine()
    if store_kind == "sqlite_bitemporal":
        raw_store: Any = SqliteBitemporalStore(
            tmp_path / "raw_defect9b.sqlite3",
            policy=policy,
            repo_root=temp_repo,
        )
    else:
        raw_store = OkfMarkdownVaultStore(
            tmp_path / "raw_defect9b_okf",
            policy=policy,
            repo_root=temp_repo,
        )
    assert isinstance(raw_store, StalenessCheckable)

    try:
        await seed_store_from_fixtures(raw_store, repo_root=temp_repo)
        curator = BackgroundCurator(store=raw_store, policy=policy, repo_root=temp_repo)

        raw_base_fs = (
            await curator.run_wall_pass(
                wall_side=WallSide.private_side,
                caller_principal=fund_steward,
                create_change_sets=False,
            )
        ).staleness_report.checked_count
        raw_base_ov = (
            await curator.run_wall_pass(
                wall_side=WallSide.private_side,
                caller_principal=overage_director,
                create_change_sets=False,
            )
        ).staleness_report.checked_count

        await raw_store.upsert_knowledge_item(
            KnowledgeItem(
                item_id=f"kf:raw-cobalt-nonstale-{store_kind}",
                knowledge_kind="domain_knowledge",
                display_name="Raw Cobalt Non-Stale",
                slug=f"raw-cobalt-nonstale-{store_kind}",
                source_path=non_stale_rel,
                body_markdown=non_stale_body,
                wall_side=WallSide.private_side,
                read_acl_groups=["mnpi-project-cobalt"],
                write_acl_groups=["fund-stewards"],
                content_sha256=non_stale_sha,
            )
        )
        raw_stale_ki_id = f"kf:raw-cobalt-stale-{store_kind}"
        await raw_store.upsert_knowledge_item(
            KnowledgeItem(
                item_id=raw_stale_ki_id,
                knowledge_kind="domain_knowledge",
                display_name="Raw Cobalt Stale",
                slug=f"raw-cobalt-stale-{store_kind}",
                source_path=f"fixtures/raw_cobalt_CANARY_9B_RAW_KI_{store_kind}.md",
                body_markdown="# Raw Stale\n",
                wall_side=WallSide.private_side,
                read_acl_groups=["mnpi-project-cobalt"],
                write_acl_groups=["fund-stewards"],
                content_sha256="d" * 64,
            )
        )
        raw_cobalt_clm_id = f"clm-raw-cobalt-9b-{store_kind}"
        await raw_store.write_claim(
            ClaimCreateInput(
                claim_id=raw_cobalt_clm_id,
                subject_id="ent:proj-project-cobalt-lme",
                predicate="raw_cobalt_oracle",
                object_value="Raw cobalt oracle fact",
                epistemic_status="approved_fact",
                source_system="deal_room",
                evidence_uri=f"fixtures/raw_cobalt_CANARY_9B_RAW_CLM_{store_kind}.pdf",
                content_sha256="e" * 64,
                wall_side=WallSide.private_side,
                read_acl_groups=["mnpi-project-cobalt"],
                write_acl_groups=["private-credit-deal-team"],
            ),
            principal=overage_director,
        )
        raw_ev_redacted_id = f"clm-raw-ev-redacted-9b-{store_kind}"
        await raw_store.write_claim(
            ClaimCreateInput(
                claim_id=raw_ev_redacted_id,
                subject_id="ent:proj-project-cobalt-lme",
                predicate="raw_split_evidence",
                object_value="Raw claim readable by steward, evidence restricted to cobalt",
                epistemic_status="approved_fact",
                source_system="deal_room",
                evidence_uri=f"fixtures/raw_ev_CANARY_9B_RAW_EV_{store_kind}.pdf",
                content_sha256="f" * 64,
                wall_side=WallSide.private_side,
                read_acl_groups=["custodian-legal-docs", "mnpi-project-cobalt"],
                evidence_acl_groups=["mnpi-project-cobalt"],
                write_acl_groups=["private-credit-deal-team"],
            ),
            principal=overage_director,
        )

        # Direct run_staleness_prepass for fund_steward must also block evidence_redacted claim
        # even when raw store diff_staleness() detects it.
        raw_diff = await raw_store.diff_staleness(wall_side="private_side")
        assert any(s.claim_id == raw_ev_redacted_id for s in raw_diff.stale_items)
        prepass_fs = await curator.run_staleness_prepass(
            principal=fund_steward,
            wall_side=WallSide.private_side,
        )
        assert prepass_fs.stale_items == []
        assert prepass_fs.checked_count == raw_base_fs

        # run_wall_pass for fund_steward -> checked_count == raw_base_fs, zero leaks
        res_fs = await curator.run_wall_pass(
            wall_side=WallSide.private_side,
            caller_principal=fund_steward,
            create_change_sets=False,
        )
        assert res_fs.staleness_report.checked_count == raw_base_fs
        assert res_fs.staleness_report.stale_items == []
        assert res_fs.created_patches == []

        # run_wall_pass for overage_director -> accurately counts all 4 authorized cobalt records
        res_ov = await curator.run_wall_pass(
            wall_side=WallSide.private_side,
            caller_principal=overage_director,
            create_change_sets=False,
        )
        assert res_ov.staleness_report.checked_count == raw_base_ov + 4
        ov_ids = {s.item_id or s.claim_id for s in res_ov.staleness_report.stale_items}
        assert {raw_stale_ki_id, raw_cobalt_clm_id, raw_ev_redacted_id}.issubset(ov_ids)
    finally:
        await raw_store.close()


def _cobalt_only_jwt_headers() -> dict[str, str]:
    secret = os.environ.get("LOCAL_JWT_HS256_SECRET", "meridian-local-dev-jwt-secret")
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": "user:cobalt-only",
            "name": "Cobalt Only Analyst (JWT)",
            "email": "cobalt-only@meridian.local",
            "roles": ["analyst"],
            "groups": ["firm-all", "mnpi-project-cobalt"],
            "wall_side": "private_side",
            "iat": now,
            "exp": now + 3600,
        },
        secret,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["sqlite_bitemporal", "okf_markdown_vault"])
async def test_defect11a_disjoint_read_and_evidence_acl_stale_claim_fails_closed(
    tmp_path: Path,
    store_kind: str,
) -> None:
    """DEFECT-11A: Stale Claim with disjoint read_acl_groups & evidence_acl_groups must fail closed."""
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)
    steward_hdrs = mock_headers("user:fund-steward")
    cobalt_only_hdrs = _cobalt_only_jwt_headers()
    overage_principal = build_principal_from_fixture("user:overage-director")

    app = create_app(
        runtime_dir=tmp_path / f"rt-defect11a-{store_kind}",
        active_store=store_kind,
        active_retrieval="lexical_manifest" if store_kind == "sqlite_bitemporal" else "facet_graph",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Create a stale private_side Claim with disjoint read_acl_groups and evidence_acl_groups
            r_claim = await client.post(
                "/api/v1/claims",
                headers=overage_hdrs,
                json={
                    "subject_id": "ent:proj-project-cobalt-lme",
                    "predicate": "disjoint_acl_stale_evidence",
                    "object_value": "Disjoint ACL private claim summary",
                    "epistemic_status": "approved_fact",
                    "source_system": "deal_room",
                    "evidence_uri": "fixtures/CANARY_REST_DISJOINT_PRIV.pdf",
                    "content_sha256": "a" * 64,
                    "wall_side": "private_side",
                    "read_acl_groups": ["custodian-legal-docs"],
                    "evidence_acl_groups": ["mnpi-project-cobalt"],
                    "write_acl_groups": ["private-credit-deal-team"],
                },
            )
            assert r_claim.status_code == 201, r_claim.text
            claim_id = r_claim.json()["claim"]["claim_id"]

            # Sanity check: user:cobalt-only cannot read the claim; user:fund-steward has evidence redacted
            r_claims_cobalt = await client.get(
                "/api/v1/claims",
                params={"subject_id": "ent:proj-project-cobalt-lme"},
                headers=cobalt_only_hdrs,
            )
            assert r_claims_cobalt.status_code == 200, r_claims_cobalt.text
            assert all(c["claim_id"] != claim_id for c in r_claims_cobalt.json()["claims"])

            r_claims_steward = await client.get(
                "/api/v1/claims",
                params={"subject_id": "ent:proj-project-cobalt-lme"},
                headers=steward_hdrs,
            )
            assert r_claims_steward.status_code == 200, r_claims_steward.text
            steward_claim = next(
                (c for c in r_claims_steward.json()["claims"] if c["claim_id"] == claim_id),
                None,
            )
            assert steward_claim is not None
            assert steward_claim["evidence_redacted"] is True
            assert steward_claim["provenance"]["evidence_uri"] is None

            # 2. Run private_side curator pass as user:overage-director
            r_run = await client.post(
                "/api/v1/curator/run",
                headers=overage_hdrs,
                json={"wall_side": "private_side", "create_change_sets": False},
            )
            assert r_run.status_code == 200, r_run.text
            run_body = r_run.json()
            assert [p for p in run_body["created_patches"] if p["target_id"] == claim_id] == []

            # 3. Verify user:cobalt-only (no custodian-legal-docs) sees 0 patches & zero canary leakage
            r_patches_cobalt = await client.get(
                "/api/v1/curator/patches",
                params={"status": "all"},
                headers=cobalt_only_hdrs,
            )
            assert r_patches_cobalt.status_code == 200, r_patches_cobalt.text
            assert [p for p in r_patches_cobalt.json()["patches"] if p["target_id"] == claim_id] == []
            assert "CANARY_REST_DISJOINT_PRIV" not in r_patches_cobalt.text

            # 4. Verify user:fund-steward (no mnpi-project-cobalt) ALSO sees 0 patches & zero canary leakage
            r_patches_steward = await client.get(
                "/api/v1/curator/patches",
                params={"status": "all"},
                headers=steward_hdrs,
            )
            assert r_patches_steward.status_code == 200, r_patches_steward.text
            assert [p for p in r_patches_steward.json()["patches"] if p["target_id"] == claim_id] == []
            assert "CANARY_REST_DISJOINT_PRIV" not in r_patches_steward.text

            # 5. Verify zero widening patches persisted in the underlying store
            all_stored_patches = await app.state.runtime.registry.store.list_curator_patches(
                principal=overage_principal,
                status="all",
            )
            assert [p for p in all_stored_patches if p.target_id == claim_id] == []


@pytest.mark.asyncio
async def test_defect12a_rest_enabled_scheduler_uses_detached_context_for_otel_and_attribution(
    tmp_path: Path,
) -> None:
    """DEFECT-12A: REST-enabled CuratorScheduler must run in a detached contextvars.Context()."""
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)

    class _ToggleableSpanSpy(ct.SpanProcessor):  # type: ignore[misc]
        def __init__(self) -> None:
            self.enabled = True
            self.spans: list[Any] = []

        def on_start(self, span: Any, parent_context: Any = None) -> None:
            return None

        def on_end(self, span: Any) -> None:
            if self.enabled:
                self.spans.append(span)

        def shutdown(self) -> None:
            self.enabled = False

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            return True

    sink = ct.get_dynamic_otlp_sink()
    provider = ct._ensure_dynamic_sink_attached(sink)
    assert provider is not None
    spy = _ToggleableSpanSpy()
    provider.add_span_processor(spy)
    sink.disable(reset_counters=True)

    observed_attributions: list[Any] = []

    app = create_app(
        runtime_dir=tmp_path / "rt-defect12a",
        active_store="sqlite_bitemporal",
        active_retrieval="lexical_manifest",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    async with app.router.lifespan_context(app):
        ctx = app.state.runtime
        ctx.curator_scheduler._interval_override_seconds = 0.05
        orig_hook = ctx.curator_scheduler._on_pass_completed

        async def _capture_attribution_hook(pass_res: Any) -> None:
            observed_attributions.append(current_attribution.get())
            if orig_hook is not None:
                res = orig_hook(pass_res)
                if asyncio.iscoroutine(res):
                    await res

        ctx.curator_scheduler._on_pass_completed = _capture_attribution_hook

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                put_headers = {
                    **overage_hdrs,
                    "X-Change-Source": "ui",
                    "X-Agent-Id": "leaked-put-agent",
                    "X-Run-Id": "leaked-put-run-999",
                }
                r_put = await client.put(
                    "/api/v1/curator/config",
                    headers=put_headers,
                    json={
                        "enabled": True,
                        "interval_minutes": 1,
                        "wall_sides": ["public_side", "private_side"],
                        "otlp": {
                            "enabled": True,
                            "otlp_endpoint": "https://otel.example.com/v1/traces",
                            "allow_content": False,
                        },
                    },
                )
                assert r_put.status_code == 200, r_put.text

                # Wait until at least 1 full multi-wall scheduled cycle (public_side + private_side) completes
                for _ in range(100):
                    st = ctx.curator_scheduler.status()
                    walls_seen = {p["wall_side"] for p in st["last_passes"]}
                    if st["total_runs"] >= 2 and {"public_side", "private_side"}.issubset(walls_seen):
                        break
                    await asyncio.sleep(0.03)

                st_final = ctx.curator_scheduler.status()
                walls_seen = {p["wall_side"] for p in st_final["last_passes"]}
                assert st_final["total_runs"] >= 2, f"Expected >= 2 scheduled passes, got {st_final}"
                assert {"public_side", "private_side"}.issubset(walls_seen)

                # Stop scheduler promptly before inspecting spans/counters to avoid races
                r_stop = await client.put(
                    "/api/v1/curator/config",
                    headers=overage_hdrs,
                    json={"enabled": False},
                )
                assert r_stop.status_code == 200, r_stop.text

                # 1. Verify OTel sink flushed & exported scheduled public_side passes AND dropped private_side
                sink_status = sink.status()
                assert sink_status["active"] is True
                assert sink_status["wall_filter_enforced"] is True
                assert sink_status["exported_traces"] >= 1, f"Expected exported_traces >= 1, got {sink_status}"
                assert sink_status["dropped_traces"] >= 1, f"Expected dropped_traces >= 1, got {sink_status}"
                if sink._active_filter is not None:
                    buffered_curator_spans = [
                        sp
                        for spans in sink._active_filter._buffers.values()
                        for sp in spans
                        if sp.name == "curator.run"
                    ]
                    assert buffered_curator_spans == [], (
                        f"Expected zero stuck unflushed curator.run spans in WallSideExportFilter._buffers, "
                        f"got {buffered_curator_spans}"
                    )

                # 2. Verify every scheduled curator.run span is a fresh root span with distinct trace_id
                finished = list(spy.spans)
                put_trace_ids = {
                    s.context.trace_id for s in finished if s.name == "PUT /api/v1/curator/config"
                }
                assert put_trace_ids, "Expected PUT /api/v1/curator/config root span to be recorded"

                run_spans = [s for s in finished if s.name == "curator.run"]
                assert len(run_spans) >= 2
                pub_trace_ids: set[int] = set()
                priv_trace_ids: set[int] = set()
                for sp in run_spans:
                    assert sp.parent is None, (
                        f"Scheduled curator.run span must be a local root (parent=None), got parent={sp.parent}"
                    )
                    assert sp.context.trace_id not in put_trace_ids, (
                        "Scheduled curator.run span inherited PUT /api/v1/curator/config trace_id!"
                    )
                    ws_attr = (sp.attributes or {}).get("curator.wall_side")
                    if ws_attr == "public_side":
                        pub_trace_ids.add(sp.context.trace_id)
                    elif ws_attr == "private_side":
                        priv_trace_ids.add(sp.context.trace_id)

                assert pub_trace_ids and priv_trace_ids
                assert pub_trace_ids.isdisjoint(priv_trace_ids)
                assert len({sp.context.trace_id for sp in run_spans}) == len(run_spans)

                # 3. Verify current_attribution inside scheduled ticks never leaked from PUT headers
                assert len(observed_attributions) >= 2
                for attr in observed_attributions:
                    if attr is not None:
                        assert attr.agent_id != "leaked-put-agent"
                        assert attr.run_id != "leaked-put-run-999"
                        assert attr.source != "ui"
                    assert attr is None
            finally:
                spy.enabled = False
                spy.spans.clear()
                await ctx.curator_scheduler.stop()
                sink.disable(reset_counters=True)


@pytest.mark.asyncio
async def test_scheduler_stop_gracefully_drains_in_flight_pass_without_corrupting_in_memory_sqlite(
    tmp_path: Path,
) -> None:
    """CuratorScheduler.stop() must gracefully drain in-flight passes on :memory: SQLite and fall back to cancel if hung."""
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)

    # Default :memory: SQLite (NO db_path -> StaticPool, same configuration as test_defect12a)
    app = create_app(
        runtime_dir=tmp_path / "rt-scheduler-drain",
        active_store="sqlite_bitemporal",
        active_retrieval="lexical_manifest",
        llm_mode="deterministic",
        compile_initial_snapshots=False,
    )
    async with app.router.lifespan_context(app):
        ctx = app.state.runtime
        assert ctx.registry.store._is_memory is True
        ctx.curator_scheduler._interval_override_seconds = 0.01

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            try:
                # ------------------------------------------------------------------
                # Phase 1: Deterministic mid-pass drain via PUT {"enabled": False}
                # ------------------------------------------------------------------
                pass_entered = asyncio.Event()
                allow_pass_finish = asyncio.Event()
                pass_finished = asyncio.Event()
                walls_started: list[str] = []
                orig_run = BackgroundCurator.run_wall_pass

                async def _gated_run(self: BackgroundCurator, **kwargs: Any) -> Any:
                    ws = kwargs.get("wall_side")
                    walls_started.append(ws.value if isinstance(ws, WallSide) else str(ws))
                    if not pass_entered.is_set():
                        pass_entered.set()
                        await allow_pass_finish.wait()
                        res = await orig_run(self, **kwargs)
                        pass_finished.set()
                        return res
                    return await orig_run(self, **kwargs)

                BackgroundCurator.run_wall_pass = _gated_run  # type: ignore[method-assign]
                try:
                    r_on = await client.put(
                        "/api/v1/curator/config",
                        headers=overage_hdrs,
                        json={
                            "enabled": True,
                            "interval_minutes": 1,
                            "wall_sides": ["public_side", "private_side"],
                        },
                    )
                    assert r_on.status_code == 200, r_on.text
                    assert r_on.json()["scheduler"]["running"] is True

                    # Deterministically catch the scheduler mid-pass (holding _run_lock)
                    await asyncio.wait_for(pass_entered.wait(), timeout=5.0)
                    assert ctx.curator_scheduler.status()["in_progress"] is True

                    # Issue PUT {"enabled": False} while the pass is actively in flight
                    stop_req = asyncio.create_task(
                        client.put(
                            "/api/v1/curator/config",
                            headers=overage_hdrs,
                            json={"enabled": False},
                        )
                    )
                    # Yield so PUT reaches apply_config_update / graceful drain wait
                    await asyncio.sleep(0.05)
                    assert not stop_req.done(), (
                        "CuratorScheduler.stop() cancelled immediately instead of draining in-flight pass"
                    )

                    # Release in-flight pass so real :memory: SQLite queries complete cleanly
                    allow_pass_finish.set()
                    r_stop = await asyncio.wait_for(stop_req, timeout=5.0)
                    assert r_stop.status_code == 200, r_stop.text
                    assert pass_finished.is_set(), "In-flight pass did not drain to completion"
                    assert r_stop.json()["scheduler"]["running"] is False
                    assert r_stop.json()["scheduler"]["in_progress"] is False
                    assert r_stop.json()["scheduler"]["next_run_at"] is None
                    assert ctx.curator_scheduler.status()["running"] is False
                    assert ctx.curator_scheduler.status()["next_run_at"] is None
                    assert ctx.curator_scheduler._task is None
                    # Verify scheduled stop prevented queued second wall from starting after drain
                    assert walls_started == ["public_side"], (
                        f"Expected scheduled cycle to stop before next wall after drain, got {walls_started}"
                    )

                    # Verify :memory: SQLite schema & tables remain 100% intact (no StaticPool reset)
                    epochs = await ctx.registry.store.get_epochs()
                    assert epochs.data_epoch >= 1
                finally:
                    allow_pass_finish.set()
                    BackgroundCurator.run_wall_pass = orig_run  # type: ignore[method-assign]

                # ------------------------------------------------------------------
                # Phase 2: Rapid enable/disable cycles during uninstrumented live
                #          aiosqlite queries on :memory: SQLite
                # ------------------------------------------------------------------
                ctx.curator_scheduler._interval_override_seconds = 0.005
                runs_before_stress = ctx.curator_scheduler.status()["total_runs"]
                stagger_delays = [
                    0.004, 0.008, 0.012, 0.016, 0.020, 0.025, 0.006, 0.010,
                    0.014, 0.018, 0.022, 0.030, 0.005, 0.011, 0.017, 0.024,
                ]
                for delay in stagger_delays:
                    r_en = await client.put(
                        "/api/v1/curator/config",
                        headers=overage_hdrs,
                        json={
                            "enabled": True,
                            "interval_minutes": 1,
                            "wall_sides": ["public_side", "private_side"],
                        },
                    )
                    assert r_en.status_code == 200, r_en.text
                    await asyncio.sleep(delay)

                    r_dis = await client.put(
                        "/api/v1/curator/config",
                        headers=overage_hdrs,
                        json={"enabled": False},
                    )
                    assert r_dis.status_code == 200, r_dis.text
                    assert r_dis.json()["scheduler"]["running"] is False
                    assert r_dis.json()["scheduler"]["next_run_at"] is None
                    assert ctx.curator_scheduler.status()["running"] is False
                    assert ctx.curator_scheduler._task is None
                    epochs = await ctx.registry.store.get_epochs()
                    assert epochs.data_epoch >= 1

                assert ctx.curator_scheduler.status()["total_runs"] > runs_before_stress, (
                    "Expected real scheduled passes to execute during rapid enable/disable stress cycles"
                )

                # ------------------------------------------------------------------
                # Phase 3: Fallback timeout cancellation when a pass hangs past drain_timeout
                # ------------------------------------------------------------------
                hung_scheduler = CuratorScheduler(
                    get_store=lambda: ctx.registry.store,
                    get_policy=lambda: ctx.registry.policy,
                    get_versions=lambda: ctx.registry.versions,
                    get_skills=lambda: ctx.skills,
                    get_nuggets=lambda: ctx.nuggets,
                    repo_root=ctx.repo_root,
                    interval_override_seconds=0.01,
                    stop_drain_timeout=0.08,
                )
                hung_started = asyncio.Event()
                never_set = asyncio.Event()
                hung_cancelled = False

                async def _hanging_run(self: BackgroundCurator, **kwargs: Any) -> Any:
                    nonlocal hung_cancelled
                    hung_started.set()
                    try:
                        await never_set.wait()
                    except asyncio.CancelledError:
                        hung_cancelled = True
                        raise
                    raise AssertionError("unreachable")

                BackgroundCurator.run_wall_pass = _hanging_run  # type: ignore[method-assign]
                try:
                    await hung_scheduler.start(
                        CuratorConfig(enabled=True, interval_minutes=1, wall_sides=[WallSide.public_side])
                    )
                    await asyncio.wait_for(hung_started.wait(), timeout=2.0)
                    assert hung_scheduler.status()["in_progress"] is True

                    t0 = time.monotonic()
                    await hung_scheduler.stop()
                    elapsed = time.monotonic() - t0

                    assert elapsed >= 0.05, (
                        f"Expected stop() to wait for drain_timeout before cancelling, elapsed={elapsed:.3f}s"
                    )
                    assert elapsed < 1.0, f"Fallback timeout cancellation took too long: {elapsed:.3f}s"
                    assert hung_cancelled is True, "Hung pass was not cancelled after drain_timeout expired"
                    st_hung = hung_scheduler.status()
                    assert st_hung["running"] is False
                    assert st_hung["in_progress"] is False
                    assert st_hung["active_wall_side"] is None
                    assert st_hung["next_run_at"] is None
                    assert hung_scheduler._task is None
                    assert hung_scheduler._run_lock.locked() is False
                finally:
                    never_set.set()
                    BackgroundCurator.run_wall_pass = orig_run  # type: ignore[method-assign]
                    await hung_scheduler.stop()

                # Final DB health check after all 3 phases
                final_epochs = await ctx.registry.store.get_epochs()
                assert final_epochs.data_epoch >= 1
            finally:
                await ctx.curator_scheduler.stop()


@pytest.mark.asyncio
async def test_curator_routes_concurrent_put_and_get_reads_serialized_on_memory_and_file_sqlite(
    tmp_path: Path,
) -> None:
    """DEFECT-15A M3 surface: curator route reads serialize via run_serialized_read on :memory: SQLite."""
    overage_hdrs = mock_headers("user:overage-director", groups_overage=True)
    overage_principal = build_principal_from_fixture("user:overage-director")

    for mode, db_path, expected_is_memory in (
        ("memory", None, True),
        ("file", tmp_path / "conc.db", False),
    ):
        app = create_app(
            runtime_dir=tmp_path / f"rt-conc-{mode}",
            db_path=db_path,
            active_store="sqlite_bitemporal",
            active_retrieval="lexical_manifest",
            llm_mode="deterministic",
            compile_initial_snapshots=False,
        )
        async with app.router.lifespan_context(app):
            ctx = app.state.runtime
            # Verify VersionedStore-wrapped _is_memory detection works accurately in both modes
            assert isinstance(ctx.registry.store, VersionedStore)
            assert getattr(ctx.registry.store, "_is_memory", False) is expected_is_memory
            assert ctx.curator_scheduler._is_memory_sqlite_store() is expected_is_memory

            # Verify locking behavior: serialized on :memory:, lock-free on file-backed SQLite
            async with ctx.curator_scheduler._run_lock:
                read_task = asyncio.create_task(
                    ctx.curator_scheduler.run_serialized_read(
                        lambda: ctx.registry.store.get_curator_config()
                    )
                )
                if expected_is_memory:
                    await asyncio.sleep(0.02)
                    assert not read_task.done(), "Expected run_serialized_read to wait on _run_lock for :memory:"
                else:
                    cfg_probe = await asyncio.wait_for(read_task, timeout=2.0)
                    assert isinstance(cfg_probe, CuratorConfig)
            if expected_is_memory:
                cfg_probe = await asyncio.wait_for(read_task, timeout=2.0)
                assert isinstance(cfg_probe, CuratorConfig)

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                try:
                    # 1. 15 concurrent HTTP rounds of PUT /config + GET /config + GET /status + GET /patches
                    for i in range(15):
                        desired_enabled = (i % 2) == 0
                        desired_instr = f"concurrent-http-round-{mode}-{i}"
                        r_put, r_cfg, r_status, r_patches = await asyncio.gather(
                            client.put(
                                "/api/v1/curator/config",
                                headers=overage_hdrs,
                                json={
                                    "enabled": desired_enabled,
                                    "interval_minutes": 60,
                                    "instructions": desired_instr,
                                },
                            ),
                            client.get("/api/v1/curator/config", headers=overage_hdrs),
                            client.get("/api/v1/curator/status", headers=overage_hdrs),
                            client.get("/api/v1/curator/patches", headers=overage_hdrs),
                        )
                        assert r_put.status_code == 200, f"{mode} round {i} PUT failed: {r_put.text}"
                        assert r_cfg.status_code == 200, f"{mode} round {i} GET /config failed: {r_cfg.text}"
                        assert r_status.status_code == 200, f"{mode} round {i} GET /status failed: {r_status.text}"
                        assert r_patches.status_code == 200, f"{mode} round {i} GET /patches failed: {r_patches.text}"

                        persisted = await ctx.curator_scheduler.run_serialized_read(
                            lambda: ctx.registry.store.get_curator_config()
                        )
                        assert persisted.enabled is desired_enabled, (
                            f"{mode} round {i}: silent rollback desync persisted.enabled={persisted.enabled} "
                            f"!= desired={desired_enabled}"
                        )
                        assert persisted.instructions == desired_instr
                        assert ctx.curator_scheduler.status()["running"] == persisted.enabled
                        epochs = await ctx.curator_scheduler.run_serialized_read(
                            lambda: ctx.registry.store.get_epochs()
                        )
                        assert epochs.data_epoch >= 1

                    # 2. Direct 25-round concurrency stress on :memory: SQLite proving 0/25 IntegrityError
                    #    and 0/25 silent rollback desync across apply_config_update + run_serialized_read.
                    if expected_is_memory:
                        prev_epoch = (
                            await ctx.curator_scheduler.run_serialized_read(
                                lambda: ctx.registry.store.get_epochs()
                            )
                        ).data_epoch
                        for j in range(25):
                            target_enabled = (j % 2) == 1
                            target_instr = f"direct-serialized-round-{j}"

                            async def _persist(
                                _enabled: bool = target_enabled,
                                _instr: str = target_instr,
                            ) -> tuple[CuratorConfig, Any]:
                                cur = await ctx.registry.store.get_curator_config()
                                updated = cur.model_copy(
                                    update={
                                        "enabled": _enabled,
                                        "instructions": _instr,
                                        "updated_by": overage_principal.user_id,
                                    }
                                )
                                saved = await ctx.registry.store.put_curator_config(updated)
                                ep = await ctx.registry.store.get_epochs()
                                return saved, ep

                            (saved_cfg, saved_ep), read_cfg, read_patches, read_ep = await asyncio.gather(
                                ctx.curator_scheduler.apply_config_update(_persist),
                                ctx.curator_scheduler.run_serialized_read(
                                    lambda: ctx.registry.store.get_curator_config()
                                ),
                                ctx.curator_scheduler.run_serialized_read(
                                    lambda: ctx.registry.store.list_curator_patches(
                                        principal=overage_principal,
                                        status="all",
                                    )
                                ),
                                ctx.curator_scheduler.run_serialized_read(
                                    lambda: ctx.registry.store.get_epochs()
                                ),
                            )
                            assert isinstance(read_cfg, CuratorConfig)
                            assert isinstance(read_patches, list)
                            assert read_ep.data_epoch >= 1
                            assert saved_ep.data_epoch > prev_epoch
                            prev_epoch = saved_ep.data_epoch

                            persisted_after = await ctx.curator_scheduler.run_serialized_read(
                                lambda: ctx.registry.store.get_curator_config()
                            )
                            assert saved_cfg.enabled is target_enabled
                            assert persisted_after.enabled is target_enabled, (
                                f"Direct round {j}: silent rollback desync persisted={persisted_after.enabled} "
                                f"!= target={target_enabled}"
                            )
                            assert persisted_after.instructions == target_instr
                            assert ctx.curator_scheduler.status()["running"] == persisted_after.enabled

                        # 3. DEFECT-18A regression: 3 continuous background GET hammer tasks
                        #    running alongside 30 sequential PUT /api/v1/curator/config toggles
                        #    so staggered Depends(_curator_principal) auth reads collide with
                        #    in-flight :memory: SQLite writes unless serialized.
                        stop_hammer = asyncio.Event()
                        get_count = 0
                        hammer_errors: list[str] = []

                        async def _reader_hammer(path: str) -> None:
                            nonlocal get_count
                            while not stop_hammer.is_set():
                                try:
                                    resp = await client.get(path, headers=overage_hdrs)
                                    get_count += 1
                                    if resp.status_code != 200:
                                        hammer_errors.append(
                                            f"GET {path} status={resp.status_code}: {resp.text}"
                                        )
                                except asyncio.CancelledError:
                                    raise
                                except Exception as exc:
                                    hammer_errors.append(
                                        f"GET {path} exc={type(exc).__name__}: {exc}"
                                    )
                                await asyncio.sleep(0)

                        reader_tasks = [
                            asyncio.create_task(_reader_hammer("/api/v1/curator/config")),
                            asyncio.create_task(_reader_hammer("/api/v1/curator/status")),
                            asyncio.create_task(_reader_hammer("/api/v1/curator/patches")),
                        ]
                        desyncs: list[str] = []
                        try:
                            await asyncio.sleep(0)
                            for k in range(30):
                                desired = (k % 2) == 0
                                desired_instr = f"hammer-round-{k}"
                                try:
                                    r_put = await client.put(
                                        "/api/v1/curator/config",
                                        headers=overage_hdrs,
                                        json={
                                            "enabled": desired,
                                            "interval_minutes": 60,
                                            "instructions": desired_instr,
                                        },
                                    )
                                    if r_put.status_code != 200:
                                        hammer_errors.append(
                                            f"PUT round {k} status={r_put.status_code}: {r_put.text}"
                                        )
                                except Exception as exc:
                                    hammer_errors.append(
                                        f"PUT round {k} exc={type(exc).__name__}: {exc}"
                                    )
                                persisted_h = await ctx.curator_scheduler.run_serialized_read(
                                    lambda: ctx.registry.store.get_curator_config()
                                )
                                running_h = ctx.curator_scheduler.status()["running"]
                                if (
                                    persisted_h.enabled != desired
                                    or persisted_h.instructions != desired_instr
                                    or running_h != persisted_h.enabled
                                ):
                                    desyncs.append(
                                        f"round {k}: desired=({desired}, {desired_instr!r}) "
                                        f"persisted=({persisted_h.enabled}, {persisted_h.instructions!r}) "
                                        f"running={running_h}"
                                    )
                        finally:
                            stop_hammer.set()
                            try:
                                await asyncio.wait_for(
                                    asyncio.gather(*reader_tasks, return_exceptions=True),
                                    timeout=2.0,
                                )
                            except TimeoutError:
                                pass
                            for t in reader_tasks:
                                if not t.done():
                                    t.cancel()
                            await asyncio.gather(*reader_tasks, return_exceptions=True)

                        assert get_count >= 30, f"Expected >= 30 background GETs, got {get_count}"
                        assert hammer_errors == [], (
                            f"Hammer errors ({len(hammer_errors)}): {hammer_errors[:5]}"
                        )
                        assert desyncs == [], (
                            f"Silent rollback desyncs ({len(desyncs)}): {desyncs[:5]}"
                        )

                    assert ctx.curator_scheduler._lifecycle_lock.locked() is False
                    assert ctx.curator_scheduler._run_lock.locked() is False
                finally:
                    await ctx.curator_scheduler.stop()
