"""Server-Sent Events: simple real-time updates over plain HTTP.

One-way server → browser streams (notifications, progress, dashboards) with
automatic reconnection in the browser, no WebSocket server needed.

    from lila.core.sse import Channel, EventStream

    notifications = Channel("notifications")

    @router.get("/events")
    async def events(request: Request):
        user = await Session.get_async(request, "auth")
        return notifications.stream(request, key=f"user:{user['id']}")   # + broadcasts

    await notifications.publish({"message": "Saved"}, event="notice")                  # everyone
    await notifications.publish({"message": "Hi"}, event="notice", to="user:7")        # one user

    @router.get("/progress")
    async def progress(request: Request):
        async def steps():
            for pct in range(0, 101, 10):
                yield {"event": "progress", "data": {"pct": pct}}
                await asyncio.sleep(0.2)
        return EventStream(request, steps())

In the browser: ``lilaSSE("/events").on("notice", data => ...)`` or
``<div data-sse="/events" data-sse-event="notice" data-sse-toast>``.
Messages reach the subscribers of every worker of the machine
(``lila.core.local_bus``, Linux and macOS). ``CACHE_DRIVER=redis`` also reaches
other servers.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import threading
import uuid
import weakref
from collections import OrderedDict
from typing import Any, AsyncIterator, Optional, Set

from starlette.responses import StreamingResponse

from lila.core import local_bus
from lila.core.responses import orjson_dumps, orjson_loads

HEARTBEAT_SECONDS = 15.0
_PROCESS_ID = uuid.uuid4().hex  # skips our own Redis echoes


def process_id() -> str:
    return _PROCESS_ID


def _new_process_id() -> None:
    global _PROCESS_ID
    _PROCESS_ID = uuid.uuid4().hex


if hasattr(os, "register_at_fork"):  # forked workers must not share it
    os.register_at_fork(after_in_child=_new_process_id)

_SHUTDOWN = threading.Event()
_ACTIVE_SIGNALS: Set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
_SIGNALS_LOCK = threading.Lock()


def signal_shutdown() -> None:
    """Wake all active SSE streams so servers exit without waiting for idle tabs."""
    _SHUTDOWN.set()
    with _SIGNALS_LOCK:
        targets = list(_ACTIVE_SIGNALS)
    for loop, ev in targets:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(ev.set)
        except Exception:
            pass


def reset_shutdown() -> None:
    """Clear the global SSE shutdown flag (used on app startup / tests)."""
    _SHUTDOWN.clear()


def is_shutting_down() -> bool:
    return _SHUTDOWN.is_set()


def format_event(data: Any = None, event: Optional[str] = None, id: Optional[str] = None,
                 retry: Optional[int] = None) -> bytes:
    lines = []
    if event:
        clean_event = str(event).replace("\r", " ").replace("\n", " ")
        lines.append(f"event: {clean_event}")
    if id is not None:
        clean_id = str(id).replace("\r", " ").replace("\n", " ")
        lines.append(f"id: {clean_id}")
    if retry is not None:
        lines.append(f"retry: {int(retry)}")
    payload = data if isinstance(data, str) else orjson_dumps(data).decode("utf-8")
    for line in payload.splitlines() or [""]:
        lines.append(f"data: {line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class EventStream(StreamingResponse):
    """Streams events from an async iterator; sends heartbeats and stops when
    the client disconnects. Items may be dicts ``{"event", "data", "id", "retry"}``
    or plain values (sent as ``data``)."""

    def __init__(self, request, source: AsyncIterator[Any], heartbeat: float = HEARTBEAT_SECONDS,
                 retry: int = 3000, headers: Optional[dict] = None):
        self._request = request
        self._source = source
        self._heartbeat = heartbeat
        self._retry = retry
        base_headers = {
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",  # Nginx: do not buffer the stream
            "Connection": "keep-alive",
        }
        base_headers.update(headers or {})
        super().__init__(self._generate(), media_type="text/event-stream", headers=base_headers)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except asyncio.CancelledError:
            return

    async def _generate(self):
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        if _SHUTDOWN.is_set():
            stop_event.set()
        sig = (loop, stop_event)
        with _SIGNALS_LOCK:
            _ACTIVE_SIGNALS.add(sig)

        yield format_event(event="ready", data={"ok": True}, retry=self._retry)
        iterator = self._source.__aiter__()
        pending: Optional[asyncio.Task] = None
        stop_task: Optional[asyncio.Task] = None
        try:
            while not stop_event.is_set() and not _SHUTDOWN.is_set():
                if pending is None:
                    pending = asyncio.ensure_future(iterator.__anext__())
                if stop_task is None:
                    stop_task = asyncio.ensure_future(stop_event.wait())
                done, _ = await asyncio.wait(
                    {pending, stop_task},
                    timeout=self._heartbeat,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_event.is_set() or _SHUTDOWN.is_set() or await self._request.is_disconnected():
                    break
                if not done:
                    yield b": ping\n\n"
                    continue
                if stop_task in done:
                    break
                try:
                    item = pending.result()
                except StopAsyncIteration:
                    break
                finally:
                    pending = None
                if isinstance(item, dict) and ("data" in item or "event" in item):
                    yield format_event(item.get("data"), item.get("event"), item.get("id"), item.get("retry"))
                else:
                    yield format_event(item)
        except (asyncio.CancelledError, GeneratorExit):
            return
        finally:
            with _SIGNALS_LOCK:
                _ACTIVE_SIGNALS.discard(sig)
            for task in (pending, stop_task):
                if task is not None and not task.done():
                    task.cancel()
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except (Exception, asyncio.CancelledError):
                    pass


class Channel:
    """Named pub/sub channel for SSE subscribers (optionally addressed by key).

    Pass ``history=N`` (e.g. ``Channel("notifications", history=50)``) to keep
    the last *N* events in a ring buffer so reconnecting clients sending
    ``Last-Event-ID`` automatically receive missed messages.
    """

    # Weak: a channel per user or order must not stay in memory for ever. The
    # app's variables and the open streams keep theirs alive; ``_recent`` keeps
    # the last ones that hold history for clients that will reconnect.
    _channels: "weakref.WeakValueDictionary[str, Channel]" = weakref.WeakValueDictionary()
    _recent: "OrderedDict[str, Channel]" = OrderedDict()
    MAX_RECENT = 1000
    _ids = itertools.count(1)  # shared: a channel created again never repeats an id

    def __new__(cls, name: str, max_queue: int = 100, history: int = 0):
        existing = cls._channels.get(name)
        if existing is not None:
            if history > 0 and existing.history_size < history:
                existing._resize_history(history)
            return existing
        obj = super().__new__(cls)
        cls._channels[name] = obj
        return obj

    def __init__(self, name: str, max_queue: int = 100, history: int = 0):
        if getattr(self, "_ready", False):
            return
        from collections import deque

        self.name = name
        self.max_queue = max_queue
        self.history_size = max(0, int(history))
        self._history = deque(maxlen=self.history_size) if self.history_size > 0 else None
        self._subscribers: Set[tuple] = set()  # (queue, key)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._redis_started = False
        self._ready = True

    def _resize_history(self, size: int) -> None:
        from collections import deque

        self.history_size = max(0, int(size))
        existing = list(self._history) if self._history is not None else []
        self._history = deque(existing, maxlen=self.history_size) if self.history_size > 0 else None

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)

    def _next_id(self) -> str:
        return f"{_PROCESS_ID[:8]}-{next(Channel._ids)}"

    def _record_history(self, message: dict) -> None:
        if self._history is not None and message.get("id") is not None:
            self._history.append(message)
            recent = Channel._recent
            recent[self.name] = self
            recent.move_to_end(self.name)
            while len(recent) > self.MAX_RECENT:
                recent.popitem(last=False)

    def _replay_since(self, last_id: str, key: Optional[str]) -> list:
        if not last_id or self._history is None:
            return []
        items = list(self._history)
        idx = -1
        for i, msg in enumerate(items):
            if str(msg.get("id")) == last_id:
                idx = i
                break
        if idx < 0:
            return []
        replayed = []
        for msg in items[idx + 1:]:
            to = msg.get("to")
            if to is not None and key != to:
                continue
            replayed.append(msg)
        return replayed

    def _deliver(self, message: dict) -> int:
        self._record_history(message)
        delivered = 0
        to = message.get("to")
        for queue, key in list(self._subscribers):
            if to is not None and key != to:
                continue
            if queue.full():
                try:
                    queue.get_nowait()  # slow client: drop its oldest message
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(message)
            delivered += 1
        return delivered

    async def publish(
        self,
        data: Any = None,
        event: Optional[str] = None,
        to: Optional[str] = None,
        event_id: Optional[str] = None,
    ) -> int:
        """Sends to every subscriber (or only to ``key == to``). Returns local deliveries."""
        eid = event_id
        if eid is None and self._history is not None:
            eid = self._next_id()
        message = {"event": event, "data": data, "to": to, "id": eid}
        delivered = self._deliver(message)
        local_bus.publish("sse", {"channel": self.name, "history": self.history_size, "message": message})
        await self._publish_redis(message)
        return delivered

    @classmethod
    def _from_worker(cls, packet: dict) -> None:
        """Message published in another worker of this machine."""
        channel = cls._channels.get(packet["channel"])
        if channel is None:
            if not packet["history"]:
                return  # nobody listens to it here
            channel = cls(packet["channel"], history=packet["history"])
        channel._deliver(packet["message"])

    def stream(self, request, key: Optional[str] = None, heartbeat: float = HEARTBEAT_SECONDS) -> EventStream:
        self._loop = asyncio.get_running_loop()
        self._ensure_redis()
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.max_queue)
        entry = (queue, key)
        last_event_id = ""
        try:
            last_event_id = (
                request.headers.get("last-event-id")
                or request.query_params.get("last_event_id")
                or ""
            ).strip()
        except Exception:
            pass
        missed = self._replay_since(last_event_id, key) if last_event_id else []

        async def source():
            self._subscribers.add(entry)
            try:
                for old in missed:
                    yield {"event": old.get("event"), "data": old.get("data"), "id": old.get("id")}
                while True:
                    message = await queue.get()
                    yield {
                        "event": message.get("event"),
                        "data": message.get("data"),
                        "id": message.get("id"),
                    }
            finally:
                self._subscribers.discard(entry)

        return EventStream(request, source(), heartbeat=heartbeat)

    # Redis fan-out (only when CACHE_DRIVER=redis and Redis answers)
    async def _publish_redis(self, message: dict) -> None:
        from lila.core.cache import Cache

        if Cache._get_driver() != "redis":
            return
        client = await Cache._get_redis_async()
        if client is None:
            return
        try:
            await client.publish(f"lila:sse:{self.name}", orjson_dumps({**message, "origin": _PROCESS_ID}))
        except Exception:
            pass

    def _ensure_redis(self) -> None:
        from lila.core.cache import Cache, has_redis

        if self._redis_started or not has_redis() or Cache._get_driver() != "redis":
            return
        self._redis_started = True
        me = _PROCESS_ID
        topic = f"lila:sse:{self.name}"
        channel = weakref.ref(self)  # the thread ends when nobody uses the channel

        def deliver(message):
            target = channel()
            if target is not None:
                target._deliver(message)

        def loop_of():
            target = channel()
            return target._loop if target is not None else None

        def listen():
            import time

            while not is_shutting_down() and channel() is not None:
                client = Cache._get_redis_pubsub_sync()
                if client is None:
                    time.sleep(5)
                    continue
                pubsub = None
                try:
                    pubsub = client.pubsub()
                    pubsub.subscribe(topic)
                    while not is_shutting_down() and channel() is not None:
                        raw = pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        if not raw or raw.get("type") != "message":
                            continue
                        message = orjson_loads(raw["data"])
                        loop = loop_of()
                        if message.get("origin") == me or loop is None:
                            continue
                        loop.call_soon_threadsafe(deliver, message)
                except Exception:
                    time.sleep(2)
                finally:
                    if pubsub is not None:
                        try:
                            pubsub.close()
                        except Exception:
                            pass
                    try:
                        client.close()
                    except Exception:
                        pass

        threading.Thread(target=listen, daemon=True, name=f"lila-sse-{self.name}").start()


local_bus.on_message("sse", Channel._from_worker)
