"""Loop-agnostic async concurrency primitives safe across multiple event loops and threads."""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

__all__ = [
    "CrossLoopAsyncLock",
    "CrossLoopAsyncRWLock",
]


class _MutexWaiter:
    __slots__ = ("loop", "future", "granted")

    def __init__(self, loop: asyncio.AbstractEventLoop, future: asyncio.Future[None]) -> None:
        self.loop = loop
        self.future = future
        self.granted = False


class CrossLoopAsyncLock:
    """Event-loop-agnostic async mutex with optional synchronous pre-handoff release hook.

    Safe when acquired concurrently from multiple threads/event loops (e.g., FastAPI main loop
    plus worker-thread ``asyncio.run`` bridges). Preserves FIFO fairness, recovers ownership
    tokens cleanly on task cancellation or closed waiter loops, and guarantees ``on_release``
    executes while still holding the lock (before the next waiter is woken) without ever
    jamming the lock if ``on_release`` raises.
    """

    def __init__(self, on_release: Callable[[], None] | None = None) -> None:
        self._guard = threading.Lock()
        self._locked = False
        self._waiters: deque[_MutexWaiter] = deque()
        self._on_release = on_release

    def locked(self) -> bool:
        with self._guard:
            return self._locked

    async def acquire(self) -> bool:
        loop = asyncio.get_running_loop()
        with self._guard:
            if not self._locked:
                self._locked = True
                return True
            fut: asyncio.Future[None] = loop.create_future()
            waiter = _MutexWaiter(loop, fut)
            self._waiters.append(waiter)

        try:
            await fut
            return True
        except BaseException:
            need_handoff = False
            with self._guard:
                if waiter.granted:
                    # Ownership token was already transferred to us (either _wake_waiter
                    # has not run yet, or fut.set_result(None) ran right before cancellation).
                    # Reclaim token so _wake_waiter becomes a no-op, and pass ownership onward
                    # WITHOUT running _on_release (we never entered the critical section).
                    waiter.granted = False
                    need_handoff = True
                else:
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
            if need_handoff:
                self._handoff_or_unlock()
            raise

    def release(self) -> None:
        with self._guard:
            if not self._locked:
                raise RuntimeError("Lock is not acquired.")
        try:
            if self._on_release is not None:
                # Runs OUTSIDE _guard (may acquire _version_lock) while _locked is still True
                # so _cache_key() stays invalidated and no next writer starts until re-baselined.
                self._on_release()
        finally:
            # Always hand off or unlock even if _on_release() raises -> never jams the lock.
            self._handoff_or_unlock()

    def _wake_waiter(self, waiter: _MutexWaiter) -> None:
        # Runs on waiter.loop via call_soon_threadsafe.
        need_handoff = False
        with self._guard:
            if not waiter.granted:
                # acquire()'s except handler already reclaimed the token and handed off.
                return
            if waiter.future.done():
                # Future was cancelled on this loop before _wake_waiter ran.
                # Reclaim token now so acquire()'s except handler sees granted=False.
                waiter.granted = False
                need_handoff = True
            else:
                waiter.future.set_result(None)
        if need_handoff:
            self._handoff_or_unlock()

    def _handoff_or_unlock(self) -> None:
        while True:
            with self._guard:
                if not self._waiters:
                    self._locked = False
                    return
                waiter = self._waiters.popleft()
                if waiter.loop.is_closed() or waiter.future.done():
                    continue
                waiter.granted = True
            try:
                waiter.loop.call_soon_threadsafe(self._wake_waiter, waiter)
                return
            except RuntimeError:
                # Waiter's event loop closed between is_closed() check and call_soon_threadsafe.
                with self._guard:
                    if not waiter.granted:
                        # acquire()'s except handler already reclaimed the token and handed off.
                        return
                    waiter.granted = False
                # Continue loop to pass ownership to next live waiter (or unlock).

    async def __aenter__(self) -> None:
        await self.acquire()
        return None

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()

    def __repr__(self) -> str:
        with self._guard:
            status = "locked" if self._locked else "unlocked"
            n_waiters = len(self._waiters)
        return f"<{type(self).__name__} [{status}, waiters={n_waiters}]>"


class _RWWaiter:
    __slots__ = ("loop", "future", "is_writer", "granted")

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        future: asyncio.Future[None],
        *,
        is_writer: bool,
    ) -> None:
        self.loop = loop
        self.future = future
        self.is_writer = is_writer
        self.granted = False


class CrossLoopAsyncRWLock:
    """Writer-preferring, loop-agnostic async RWLock with same-task re-entrant shared()."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._active_readers = 0
        self._writer_active = False
        self._reader_waiters: deque[_RWWaiter] = deque()
        self._writer_waiters: deque[_RWWaiter] = deque()
        self._shared_ctx: ContextVar[tuple[object | None, int]] = ContextVar(
            f"cross_loop_rwlock_shared_{id(self)}", default=(None, 0)
        )
        self._exclusive_ctx: ContextVar[tuple[object | None, int]] = ContextVar(
            f"cross_loop_rwlock_exclusive_{id(self)}", default=(None, 0)
        )

    def _dispatch_locked(self) -> list[_RWWaiter]:
        """Must be called with self._guard held. Returns waiters to wake outside _guard."""
        to_wake: list[_RWWaiter] = []
        if self._writer_active:
            return to_wake
        # Writer preference: if any live writer is waiting, block new readers until readers drain.
        while self._writer_waiters:
            if self._active_readers > 0:
                return to_wake
            w = self._writer_waiters.popleft()
            if w.loop.is_closed() or w.future.done():
                continue
            w.granted = True
            self._writer_active = True
            to_wake.append(w)
            return to_wake
        # No live writers waiting and no writer active -> wake all live waiting readers.
        while self._reader_waiters:
            r = self._reader_waiters.popleft()
            if r.loop.is_closed() or r.future.done():
                continue
            r.granted = True
            self._active_readers += 1
            to_wake.append(r)
        return to_wake

    def _reclaim_if_granted(self, waiter: _RWWaiter) -> list[_RWWaiter]:
        with self._guard:
            if not waiter.granted:
                return []
            waiter.granted = False
            if waiter.is_writer:
                self._writer_active = False
            else:
                self._active_readers -= 1
            return self._dispatch_locked()

    def _wake_all(self, waiters: list[_RWWaiter]) -> None:
        pending: deque[_RWWaiter] = deque(waiters)
        while pending:
            waiter = pending.popleft()
            try:
                waiter.loop.call_soon_threadsafe(self._wake_waiter, waiter)
            except RuntimeError:
                extra = self._reclaim_if_granted(waiter)
                if extra:
                    pending.extend(extra)

    def _wake_waiter(self, waiter: _RWWaiter) -> None:
        to_wake: list[_RWWaiter] = []
        with self._guard:
            if not waiter.granted:
                return
            if waiter.future.done():
                waiter.granted = False
                if waiter.is_writer:
                    self._writer_active = False
                else:
                    self._active_readers -= 1
                to_wake = self._dispatch_locked()
            else:
                waiter.future.set_result(None)
        if to_wake:
            self._wake_all(to_wake)

    async def _acquire_shared_slot(self) -> None:
        loop = asyncio.get_running_loop()
        with self._guard:
            while self._writer_waiters and (
                self._writer_waiters[0].loop.is_closed()
                or self._writer_waiters[0].future.done()
            ):
                self._writer_waiters.popleft()
            if not self._writer_active and not self._writer_waiters:
                self._active_readers += 1
                return
            fut: asyncio.Future[None] = loop.create_future()
            waiter = _RWWaiter(loop, fut, is_writer=False)
            self._reader_waiters.append(waiter)
        try:
            await fut
        except BaseException:
            to_wake: list[_RWWaiter] = []
            with self._guard:
                if waiter.granted:
                    waiter.granted = False
                    self._active_readers -= 1
                    to_wake = self._dispatch_locked()
                else:
                    try:
                        self._reader_waiters.remove(waiter)
                    except ValueError:
                        pass
            if to_wake:
                self._wake_all(to_wake)
            raise

    def _release_shared_slot(self) -> None:
        to_wake: list[_RWWaiter] = []
        with self._guard:
            self._active_readers -= 1
            if self._active_readers == 0:
                to_wake = self._dispatch_locked()
        if to_wake:
            self._wake_all(to_wake)

    async def _acquire_exclusive_slot(self) -> None:
        loop = asyncio.get_running_loop()
        with self._guard:
            if not self._writer_active and self._active_readers == 0:
                self._writer_active = True
                return
            fut: asyncio.Future[None] = loop.create_future()
            waiter = _RWWaiter(loop, fut, is_writer=True)
            self._writer_waiters.append(waiter)
        try:
            await fut
        except BaseException:
            to_wake: list[_RWWaiter] = []
            with self._guard:
                if waiter.granted:
                    waiter.granted = False
                    self._writer_active = False
                    to_wake = self._dispatch_locked()
                else:
                    try:
                        self._writer_waiters.remove(waiter)
                    except ValueError:
                        pass
                    # If this was the only waiting writer, unblock waiting readers.
                    to_wake = self._dispatch_locked()
            if to_wake:
                self._wake_all(to_wake)
            raise

    def _release_exclusive_slot(self) -> None:
        to_wake: list[_RWWaiter] = []
        with self._guard:
            self._writer_active = False
            to_wake = self._dispatch_locked()
        if to_wake:
            self._wake_all(to_wake)

    @asynccontextmanager
    async def shared(self) -> AsyncIterator[None]:
        task = asyncio.current_task()
        ex_owner, ex_depth = self._exclusive_ctx.get()
        if ex_depth > 0 and ex_owner is task:
            # Current task already holds exclusive ownership; safe read-through without self-deadlock.
            yield
            return
        owner_task, depth = self._shared_ctx.get()
        if depth > 0 and owner_task is task:
            token = self._shared_ctx.set((task, depth + 1))
            try:
                yield
            finally:
                self._shared_ctx.reset(token)
            return

        await self._acquire_shared_slot()
        token = self._shared_ctx.set((task, 1))
        try:
            yield
        finally:
            self._shared_ctx.reset(token)
            self._release_shared_slot()

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        task = asyncio.current_task()
        ex_owner, ex_depth = self._exclusive_ctx.get()
        if ex_depth > 0 and ex_owner is task:
            raise RuntimeError(
                "Cannot re-enter exclusive lock while already holding exclusive lock in the same task"
            )
        owner_task, depth = self._shared_ctx.get()
        if depth > 0 and owner_task is task:
            raise RuntimeError(
                "Cannot acquire exclusive swap gate while holding shared gate in the same task"
            )
        await self._acquire_exclusive_slot()
        token = self._exclusive_ctx.set((task, 1))
        try:
            yield
        finally:
            self._exclusive_ctx.reset(token)
            self._release_exclusive_slot()
