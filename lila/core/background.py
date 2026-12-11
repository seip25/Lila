"""Lila Framework v2.0.x Background Tasks.

Queues JSON tasks in Redis when available; otherwise falls back to Starlette's
in-process BackgroundTask. No pickle is used.
"""

import asyncio
from typing import Any

from starlette.background import BackgroundTask as StarletteBackgroundTask
from starlette.background import BackgroundTasks

from lila.core.cache import Cache
from lila.core.logger import Logger
from lila.core.responses import orjson_dumps

QUEUE_KEY = "lila:tasks"


class BackgroundTask:
    """Dispatches background work to a Redis worker or Starlette execution."""

    def __init__(self, func, *args, **kwargs):
        self.func = func
        self.args = args
        self.kwargs = kwargs
        self._starlette_task = StarletteBackgroundTask(func, *args, **kwargs)

    def _enqueue_redis_sync(self) -> bool:
        if Cache._get_driver() != "redis":
            return False
        client = Cache.redis_client()
        if client is None:
            return False
        try:
            payload = {
                "func_path": f"{self.func.__module__}:{self.func.__qualname__}",
                "args": list(self.args),
                "kwargs": self.kwargs,
            }
            client.lpush(QUEUE_KEY, orjson_dumps(payload))
            return True
        except Exception as exc:
            Logger.warning(f"[Lila Background] Could not enqueue task in Redis: {exc}")
            return False

    async def __call__(self) -> None:
        if await asyncio.to_thread(self._enqueue_redis_sync):
            return
        await self._starlette_task()
