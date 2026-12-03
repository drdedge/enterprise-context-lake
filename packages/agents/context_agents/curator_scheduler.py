"""Opt-in wall-isolated Background Curator scheduler (ADR-003, ADR-006, ADR-007)."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, TypeVar

from context_core.compression import format_utc, utc_now
from context_core.exceptions import AuthorizationError
from context_core.models import (
    CuratorConfig,
    Principal,
    StalenessReport,
    WallSide,
)
from context_core.policy import wall_allows
from context_core.ports import PolicyPort, StorePort
from context_core.tracing import mark_trace_wall_side, traced

from context_agents.curator import (
    CURATOR_SERVICE_USER_IDS,
    BackgroundCurator,
    CuratorPassResult,
    _is_steward,
    make_curator_service_principal,
)

__all__ = [
    "CURATOR_SERVICE_USER_IDS",
    "CuratorPassResult",
    "CuratorScheduler",
    "make_curator_service_principal",
]


_T = TypeVar("_T")


class _SchedulerStopped(Exception):
    """Internal sentinel raised when a queued scheduled pass aborts before starting."""


class CuratorScheduler:
    """Opt-in asyncio scheduler executing strictly one wall_side Curator pass at a time.

    Guarantees:
    - Disabled by default (`enabled=False`): spawns zero background tasks in offline tests.
    - All scheduled and manual passes serialize through a single `asyncio.Lock`.
    - Each pass executes under its own least-privilege wall-scoped service principal
      (`agent:curator:<wall_side>`) and its own wall-marked OpenTelemetry span.
    - Dynamic getters ensure live `AdapterRegistry.swap()` (SQLite <-> OKF) takes effect
      immediately without restarting the scheduler.
    """

    def __init__(
        self,
        *,
        get_store: Callable[[], StorePort],
        get_policy: Callable[[], PolicyPort],
        get_versions: Callable[[], Any] | None = None,
        get_skills: Callable[[], Any] | None = None,
        get_nuggets: Callable[[], Any] | None = None,
        get_llm_mode: Callable[[], str] | None = None,
        repo_root: Path | None = None,
        on_pass_completed: Callable[[CuratorPassResult], Awaitable[None] | None] | None = None,
        max_history: int = 50,
        interval_override_seconds: float | None = None,
        stop_drain_timeout: float = 5.0,
    ) -> None:
        self._get_store = get_store
        self._get_policy = get_policy
        self._get_versions = get_versions or (lambda: None)
        self._get_skills = get_skills or (lambda: None)
        self._get_nuggets = get_nuggets or (lambda: None)
        self._get_llm_mode = get_llm_mode or (lambda: "deterministic")
        self._repo_root = repo_root
        self._on_pass_completed = on_pass_completed
        self._interval_override_seconds = interval_override_seconds
        self._stop_drain_timeout: float = max(0.0, float(stop_drain_timeout))

        # Lock hierarchy: Level 1 (outer) _lifecycle_lock -> Level 2 (inner) _run_lock.
        self._lifecycle_lock: asyncio.Lock = asyncio.Lock()
        self._run_lock: asyncio.Lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._wake_event: asyncio.Event | None = None
        self._config: CuratorConfig = CuratorConfig()
        self._running: bool = False
        self._in_progress: bool = False
        self._active_wall_side: str | None = None
        self._last_run_at: str | None = None
        self._next_run_at: str | None = None
        self._total_runs: int = 0
        self._runs_by_wall: dict[str, int] = {}
        self._last_run_at_by_wall: dict[str, str] = {}
        self._last_passes: deque[dict[str, Any]] = deque(maxlen=max_history)

    def _effective_interval_seconds(self) -> float:
        if self._interval_override_seconds is not None and self._interval_override_seconds > 0:
            return float(self._interval_override_seconds)
        return float(max(1, int(self._config.interval_minutes))) * 60.0

    def _is_memory_sqlite_store(self) -> bool:
        """Return True when the active store (unwrapping decorators like VersionedStore) is `:memory:` SQLite."""
        store = self._get_store()
        seen: set[int] = set()
        current: Any = store
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if getattr(current, "_is_memory", False) is True:
                return True
            next_store = getattr(current, "_inner", None)
            if next_store is None:
                next_store = getattr(current, "_store", None)
            current = next_store
        return False

    async def run_serialized_read(self, op: Callable[[], Awaitable[_T]]) -> _T:
        """Run a store read serialized under `_run_lock` when the backing store is `:memory:` SQLite.

        On `:memory:` SQLite (`StaticPool`), concurrent `connect()` reads share the single
        DBAPI connection and trigger `reset_on_return='rollback'` against in-flight curator
        transactions. On file-backed SQLite and OKF vaults, runs immediately without locking.
        """
        if self._is_memory_sqlite_store():
            async with self._run_lock:
                return await op()
        return await op()

    @asynccontextmanager
    async def exclusive_run_guard(self) -> AsyncIterator[None]:
        """Serialize an external operation (e.g. live adapter hot-swap) against curator passes and config writes."""
        async with self._run_lock:
            yield

    async def start(self, config: CuratorConfig | None = None) -> None:
        async with self._lifecycle_lock:
            await self._start_locked(config)

    async def stop(self, *, drain_timeout: float | None = None) -> None:
        async with self._lifecycle_lock:
            await self._stop_locked(drain_timeout=drain_timeout)

    async def reconfigure(
        self,
        config: CuratorConfig,
        *,
        drain_timeout: float | None = None,
    ) -> None:
        async with self._lifecycle_lock:
            await self._reconfigure_locked(config, drain_timeout=drain_timeout)

    async def apply_config_update(
        self,
        persist_and_apply_sink: Callable[[], Awaitable[tuple[CuratorConfig, Any]]],
        *,
        drain_timeout: float | None = None,
    ) -> tuple[CuratorConfig, Any]:
        """Serialize config persistence + OTel sink update against in-flight passes, then reconfigure scheduler."""
        async with self._lifecycle_lock:
            async with self._run_lock:
                saved, extra = await persist_and_apply_sink()
                if not saved.enabled:
                    self._running = False
                    self._next_run_at = None
                    if self._wake_event is not None:
                        self._wake_event.set()
            # _run_lock is now RELEASED -> safe to drain/stop or start/wake _loop() without deadlock.
            await self._reconfigure_locked(saved, drain_timeout=drain_timeout)
            return saved, extra

    async def _reconfigure_locked(
        self,
        config: CuratorConfig,
        *,
        drain_timeout: float | None = None,
    ) -> None:
        self._config = config
        if config.enabled:
            await self._start_locked(config)
        else:
            await self._stop_locked(drain_timeout=drain_timeout)

    async def _start_locked(self, config: CuratorConfig | None = None) -> None:
        if config is not None:
            self._config = config
        if not self._config.enabled:
            await self._stop_locked()
            return
        if self._task is not None and not self._task.done():
            self._running = True
            self._next_run_at = format_utc(
                utc_now() + timedelta(seconds=self._effective_interval_seconds())
            )
            if self._wake_event is not None:
                self._wake_event.set()
            return
        if self._task is not None and self._task.done():
            if not self._task.cancelled():
                try:
                    self._task.exception()
                except Exception:
                    pass
            self._task = None
        wake_event = asyncio.Event()
        self._wake_event = wake_event
        self._running = True
        interval_sec = self._effective_interval_seconds()
        self._next_run_at = format_utc(utc_now() + timedelta(seconds=interval_sec))
        self._task = asyncio.create_task(
            self._loop(wake_event),
            name="curator-scheduler",
            context=contextvars.Context(),
        )

    async def _stop_locked(self, *, drain_timeout: float | None = None) -> None:
        self._running = False
        self._next_run_at = None
        wake = self._wake_event
        self._wake_event = None
        if wake is not None:
            wake.set()
        task = self._task
        if task is None:
            return
        timeout = (
            self._stop_drain_timeout
            if drain_timeout is None
            else max(0.0, float(drain_timeout))
        )
        try:
            if not task.done():
                try:
                    _, pending = await asyncio.wait({task}, timeout=timeout)
                except asyncio.CancelledError:
                    if not task.done():
                        task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                    raise
                if pending and not task.done():
                    task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            else:
                if not task.cancelled():
                    try:
                        task.exception()
                    except Exception:
                        pass
        finally:
            if self._task is task:
                self._task = None

    async def _loop(self, wake_event: asyncio.Event) -> None:
        # Sleep-first loop so enabling the scheduler never races with immediate caller writes.
        try:
            while self._running:
                interval_sec = self._effective_interval_seconds()
                self._next_run_at = format_utc(utc_now() + timedelta(seconds=interval_sec))
                wake_event.clear()
                if not self._running:
                    break
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=interval_sec)
                    # Woken by reconfigure() or stop(); re-evaluate loop state and updated interval.
                    continue
                except asyncio.TimeoutError:
                    if not self._running:
                        break
                    try:
                        await self.run_once(_stop_if_disabled=True)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        continue
        finally:
            if not self._running:
                self._next_run_at = None

    async def run_wall_pass(
        self,
        wall_side: WallSide | str,
        *,
        config: CuratorConfig | None = None,
        skills: Sequence[str] | None = None,
        instructions: str | None = None,
        create_change_sets: bool | None = None,
        caller_principal: Principal | None = None,
        _stop_if_disabled: bool = False,
    ) -> CuratorPassResult:
        """Execute a single serialized, wall-isolated Curator pass."""
        ws = wall_side if isinstance(wall_side, WallSide) else WallSide(str(wall_side))
        if caller_principal is not None:
            if not _is_steward(caller_principal):
                raise AuthorizationError("Steward authorization required to run background curator")
            if not wall_allows(caller_principal.wall_side, ws):
                raise AuthorizationError(f"Caller lacks clearance to run curator on wall_side '{ws.value}'")

        async with self._run_lock:
            if _stop_if_disabled and not self._running:
                raise _SchedulerStopped()
            store = self._get_store()
            eff_config = config or await store.get_curator_config()
            pass_principal = make_curator_service_principal(ws)
            curator = BackgroundCurator(
                store=store,
                policy=self._get_policy(),
                repo_root=self._repo_root,
                versions=self._get_versions(),
                skills=self._get_skills(),
                nuggets=self._get_nuggets(),
                config=eff_config,
                llm_mode=self._get_llm_mode(),
            )
            self._in_progress = True
            self._active_wall_side = ws.value
            started_at = format_utc(utc_now()) or ""
            try:
                with traced(
                    "curator.run",
                    principal=pass_principal,
                    attributes={"curator.wall_side": ws.value},
                ):
                    mark_trace_wall_side(ws)
                    result = await curator.run_wall_pass(
                        wall_side=ws,
                        principal=pass_principal,
                        config=eff_config,
                        skills=skills,
                        instructions=instructions,
                        create_change_sets=create_change_sets,
                        caller_principal=caller_principal,
                    )
            except Exception:
                finished_at = format_utc(utc_now()) or ""
                self._last_run_at = finished_at
                self._total_runs += 1
                self._runs_by_wall[ws.value] = self._runs_by_wall.get(ws.value, 0) + 1
                if finished_at:
                    self._last_run_at_by_wall[ws.value] = finished_at
                self._last_passes.append(
                    {
                        "wall_side": ws.value,
                        "started_at": started_at,
                        "finished_at": finished_at,
                        "stale_count": 0,
                        "patches_created": 0,
                        "change_sets_created": 0,
                        "nuggets_processed": 0,
                        "status": "error",
                    }
                )
                raise
            finally:
                self._in_progress = False
                self._active_wall_side = None

            self._last_run_at = result.finished_at
            self._total_runs += 1
            self._runs_by_wall[ws.value] = self._runs_by_wall.get(ws.value, 0) + 1
            if result.finished_at:
                self._last_run_at_by_wall[ws.value] = result.finished_at
            self._last_passes.append(result.summary())

            if self._on_pass_completed is not None:
                try:
                    hook_res = self._on_pass_completed(result)
                    if inspect.isawaitable(hook_res):
                        await hook_res
                except Exception:
                    pass

            return result

    async def run_once(
        self,
        *,
        wall_side: WallSide | str | None = None,
        wall_sides: Sequence[WallSide | str] | None = None,
        skills: Sequence[str] | None = None,
        instructions: str | None = None,
        create_change_sets: bool | None = None,
        caller_principal: Principal | None = None,
        _stop_if_disabled: bool = False,
    ) -> dict[str, Any]:
        """Run one isolated pass per target wall sequentially (NEVER wraps multiple walls in one span)."""
        if caller_principal is not None and not _is_steward(caller_principal):
            raise AuthorizationError("Steward authorization required to run background curator")

        async with self._run_lock:
            if _stop_if_disabled and not self._running:
                empty_report = StalenessReport(
                    checked_count=0,
                    stale_items=[],
                    wall_side=None,
                    checked_at=utc_now(),
                )
                return {
                    "staleness_report": empty_report.model_dump(mode="json"),
                    "created_patches": [],
                    "created_change_sets": [],
                    "processed_nugget_ids": [],
                    "passes": [],
                }
            cfg = await self._get_store().get_curator_config()

        if wall_side is not None:
            ws = wall_side if isinstance(wall_side, WallSide) else WallSide(str(wall_side))
            if caller_principal is not None and not wall_allows(caller_principal.wall_side, ws):
                raise AuthorizationError(f"Caller lacks clearance to run curator on wall_side '{ws.value}'")
            target_walls = [ws]
        elif wall_sides is not None:
            target_walls = list(
                dict.fromkeys(w if isinstance(w, WallSide) else WallSide(str(w)) for w in wall_sides)
            )
            if not target_walls:
                raise AuthorizationError("No valid wall_sides specified for curator run")
            if caller_principal is not None:
                for ws in target_walls:
                    if not wall_allows(caller_principal.wall_side, ws):
                        raise AuthorizationError(
                            f"Caller lacks clearance to run curator on wall_side '{ws.value}'"
                        )
        else:
            configured = list(dict.fromkeys(cfg.wall_sides))
            if caller_principal is not None:
                target_walls = [w for w in configured if wall_allows(caller_principal.wall_side, w)]
                if not target_walls:
                    raise AuthorizationError("Caller lacks clearance for all configured curator wall_sides")
            else:
                target_walls = configured or [WallSide.public_side]

        pass_results: list[CuratorPassResult] = []
        for ws in target_walls:
            if _stop_if_disabled and not self._running:
                break
            try:
                pass_results.append(
                    await self.run_wall_pass(
                        ws,
                        config=cfg,
                        skills=skills,
                        instructions=instructions,
                        create_change_sets=create_change_sets,
                        caller_principal=caller_principal,
                        _stop_if_disabled=_stop_if_disabled,
                    )
                )
            except _SchedulerStopped:
                break

        if len(pass_results) == 1:
            staleness_report = pass_results[0].staleness_report
        else:
            staleness_report = StalenessReport(
                checked_count=sum(r.staleness_report.checked_count for r in pass_results),
                stale_items=[item for r in pass_results for item in r.staleness_report.stale_items],
                wall_side=None,
                checked_at=utc_now(),
            )

        processed_ids = list(
            dict.fromkeys(nid for r in pass_results for nid in r.processed_nugget_ids)
        )
        return {
            "staleness_report": staleness_report.model_dump(mode="json"),
            "created_patches": [
                p.model_dump(mode="json") for r in pass_results for p in r.created_patches
            ],
            "created_change_sets": [cs for r in pass_results for cs in r.created_change_sets],
            "processed_nugget_ids": processed_ids,
            "passes": [r.summary() for r in pass_results],
        }

    def status(self, *, principal: Principal | None = None) -> dict[str, Any]:
        active = self._running and self._task is not None and not self._task.done()
        if principal is None:
            return {
                "running": active,
                "in_progress": self._in_progress,
                "active_wall_side": self._active_wall_side,
                "last_run_at": self._last_run_at,
                "next_run_at": self._next_run_at if active else None,
                "total_runs": self._total_runs,
                "last_passes": list(reversed(self._last_passes)),
            }

        visible_passes = [
            p
            for p in reversed(self._last_passes)
            if wall_allows(principal.wall_side, p["wall_side"])
        ]
        active_wall = self._active_wall_side
        if active_wall is not None and wall_allows(principal.wall_side, active_wall):
            in_progress = self._in_progress
            visible_active_wall: str | None = active_wall
        else:
            in_progress = False
            visible_active_wall = None

        total_runs = sum(
            cnt
            for ws, cnt in self._runs_by_wall.items()
            if wall_allows(principal.wall_side, ws)
        )
        last_run_at = max(
            (
                ts
                for ws, ts in self._last_run_at_by_wall.items()
                if wall_allows(principal.wall_side, ws)
            ),
            default=None,
        )
        return {
            "running": active,
            "in_progress": in_progress,
            "active_wall_side": visible_active_wall,
            "last_run_at": last_run_at,
            "next_run_at": self._next_run_at if active else None,
            "total_runs": total_runs,
            "last_passes": visible_passes,
        }
