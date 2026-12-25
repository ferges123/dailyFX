"""Runs Studio effect modules without blocking the API event loop."""

from __future__ import annotations

import asyncio
import inspect
import threading
from typing import Any

from starlette.concurrency import run_in_threadpool

# Builtin effects are pure PIL/OpenCV work: a single 4 MP preview costs seconds of CPU.
# Two slots bound peak memory (container limit is 2g) while keeping the loop free for
# /api/health, the generation queue and SSE.
CPU_BOUND_PREVIEW_SLOT_COUNT = 2
CPU_BOUND_PREVIEW_SLOTS = threading.BoundedSemaphore(CPU_BOUND_PREVIEW_SLOT_COUNT)

# Safety net: only reachable if the owning loop stops serving (shutdown mid-preview).
BRIDGED_CALL_TIMEOUT_SECONDS = 120.0


class LoopBridgedClient:
    """Delegates async asset calls back to the event loop that owns the real client.

    Worker threads run their own event loop, and pooled connections (httpx) belong to the
    loop that opened them, so the module's asset calls have to hop back to the caller loop.
    """

    __slots__ = ("_target", "_loop")

    def __init__(self, target: Any, loop: asyncio.AbstractEventLoop) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_loop", loop)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if not inspect.iscoroutinefunction(attr):
            return attr

        loop = self._loop

        async def _call(*args: Any, **kwargs: Any) -> Any:
            future = asyncio.run_coroutine_threadsafe(attr(*args, **kwargs), loop)
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=BRIDGED_CALL_TIMEOUT_SECONDS)

        return _call


def is_cpu_bound_module(module: Any) -> bool:
    from app.services.generation.modules import LOCAL_MODULE_GROUPS

    return getattr(module, "name", None) in LOCAL_MODULE_GROUPS


async def run_module(module: Any, page_items: list, config: dict, client: Any, settings: Any) -> Any:
    """Await ``module.run``, moving CPU-bound builtin effects onto a worker thread."""
    if not is_cpu_bound_module(module):
        return await module.run(page_items, config, client, settings)

    loop = asyncio.get_running_loop()
    bridged_client = LoopBridgedClient(client, loop)

    def _render() -> Any:
        with CPU_BOUND_PREVIEW_SLOTS:
            return asyncio.run(module.run(page_items, config, bridged_client, settings))

    return await run_in_threadpool(_render)
