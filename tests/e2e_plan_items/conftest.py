"""Pytest fixtures for Plan Items 1-3 E2E tests.

Reuses root `tests/conftest.py` fixtures (`api_app`, `api_client`, `enforce_offline_env`)
while providing isolated dual-store app factories and global-provider-safe OTel capture.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx
import pytest

from ._helpers import (
    DEFAULT_PRIVATE_SKILL_BODY_CANARY,
    FIXTURES_DIR,
    REPO_ROOT,
    IsolatedOtelCapture,
    as_mcp_principal,
    assert_no_crlf,
    assert_pointer_only_events,
    auth_headers,
    build_principal,
    lf_sha256_bytes,
    lf_sha256_text,
    public_steward_jwt_headers,
    seed_private_skill,
    span_blob,
)

__all__ = [
    "DEFAULT_PRIVATE_SKILL_BODY_CANARY",
    "FIXTURES_DIR",
    "REPO_ROOT",
    "IsolatedOtelCapture",
    "as_mcp_principal",
    "assert_no_crlf",
    "assert_pointer_only_events",
    "auth_headers",
    "build_principal",
    "lf_sha256_bytes",
    "lf_sha256_text",
    "public_steward_jwt_headers",
    "seed_private_skill",
    "span_blob",
]


@pytest.fixture(autouse=True)
def _reset_trace_walls_guard():
    """Clear TRACE_WALLS before and after every E2E test without touching global OTel provider."""
    from context_core import tracing as ct

    ct.TRACE_WALLS.clear()
    try:
        yield
    finally:
        ct.TRACE_WALLS.clear()


@pytest.fixture
def isolated_otel_capture(monkeypatch: pytest.MonkeyPatch):
    """Capture OTel spans via a local TracerProvider + WallSideExportFilter.

    Safe Pattern B: NEVER calls `opentelemetry.trace.set_tracer_provider(...)` and
    NEVER mutates `context_core.tracing._CONFIGURED_PROVIDER`, preserving full
    session compatibility with `tests/test_tracing_wall_routing.py`.
    """
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from context_api import tracing_middleware
    from context_core import tracing as ct

    exported = InMemorySpanExporter()
    internal = InMemorySpanExporter()
    wall_filter = ct.WallSideExportFilter(
        SimpleSpanProcessor(exported),
        allow_content=False,
    )
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(internal))
    provider.add_span_processor(wall_filter)

    monkeypatch.setattr(ct._otel_trace, "get_tracer", provider.get_tracer)
    monkeypatch.setattr(tracing_middleware.trace, "get_tracer", provider.get_tracer)
    ct.TRACE_WALLS.clear()

    capture = IsolatedOtelCapture(
        provider=provider,
        exported=exported,
        internal=internal,
        wall_filter=wall_filter,
        _monkeypatch=monkeypatch,
    )
    try:
        yield capture
    finally:
        ct.TRACE_WALLS.clear()
        capture.provider.shutdown()


@pytest.fixture
def app_client_factory(tmp_path: Path):
    """Async context-manager factory for isolated FastAPI + HTTPX instances on either store."""
    from context_api.app import create_app

    counter = {"n": 0}

    @asynccontextmanager
    async def _factory(
        *,
        active_store: str = "sqlite_bitemporal",
        active_retrieval: str = "lexical_manifest",
        seed_fixtures: bool = True,
    ) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
        counter["n"] += 1
        run_dir = tmp_path / f"store_{active_store}_{counter['n']}"
        run_dir.mkdir(parents=True, exist_ok=True)
        db_path = run_dir / "context_lake_test.sqlite3"
        okf_dir = run_dir / "okf_vault"
        snap_dir = run_dir / "snapshots"
        upload_dir = run_dir / "uploads"

        sig = inspect.signature(create_app)
        kwargs: dict[str, Any] = {}
        param_map = {
            "db_path": db_path,
            "runtime_dir": run_dir,
            "repo_root": REPO_ROOT,
            "active_store": active_store,
            "active_retrieval": active_retrieval,
            "llm_mode": "deterministic",
            "auth_mode": "mock",
            "seed_fixtures": seed_fixtures,
            "compile_initial_snapshots": False,
        }
        for key, val in param_map.items():
            if key in sig.parameters:
                kwargs[key] = val

        env_keys = (
            "CONTEXT_LAKE_DB_PATH",
            "CONTEXT_LAKE_DATA_DIR",
            "CONTEXT_LAKE_SNAPSHOT_DIR",
            "CONTEXT_LAKE_VAULT_DIR",
            "CONTEXT_LAKE_UPLOAD_DIR",
        )
        prev_env = {k: os.environ.get(k) for k in env_keys}
        stop = asyncio.Event()
        lifespan_task: asyncio.Task[None] | None = None
        try:
            os.environ["CONTEXT_LAKE_DB_PATH"] = str(db_path)
            os.environ["CONTEXT_LAKE_DATA_DIR"] = str(run_dir)
            os.environ["CONTEXT_LAKE_SNAPSHOT_DIR"] = str(snap_dir)
            os.environ["CONTEXT_LAKE_VAULT_DIR"] = str(okf_dir)
            os.environ["CONTEXT_LAKE_UPLOAD_DIR"] = str(upload_dir)

            app = create_app(**kwargs)
            ready = asyncio.Event()
            startup_err: list[BaseException] = []

            async def _run_lifespan() -> None:
                try:
                    async with app.router.lifespan_context(app):
                        ready.set()
                        await stop.wait()
                except BaseException as exc:
                    startup_err.append(exc)
                    ready.set()

            lifespan_task = asyncio.create_task(_run_lifespan())
            await ready.wait()
            if startup_err:
                raise startup_err[0]

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                yield app, client
        finally:
            if lifespan_task is not None:
                stop.set()
                await lifespan_task
            for k, v in prev_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    return _factory


@pytest.fixture
async def okf_api_client(
    app_client_factory: Callable[..., Any],
) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """Convenience fixture yielding `(app, client)` backed by `okf_markdown_vault`."""
    async with app_client_factory(
        active_store="okf_markdown_vault",
        active_retrieval="facet_graph",
    ) as pair:
        yield pair
