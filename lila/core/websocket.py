"""Lila Framework v2.0.0 Simplified WebSocket Engine.
Event-driven WebSocketHub with declarative decorators, rooms and broadcast.
Broadcasts reach the clients of every worker of the machine
(``lila.core.local_bus``); ``CACHE_DRIVER=redis`` also reaches other servers.
"""

import asyncio
import itertools
import time
import threading
import uuid
import weakref
from typing import Set, Dict, Callable, Optional, Any
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from lila.core import local_bus
from lila.core.logger import Logger
from lila.core.responses import orjson_dumps, orjson_loads
from lila.core.cache import Cache, has_redis


MAX_ROOM_NAME = 128
MAX_ROOMS_PER_CLIENT = 50


class WebSocketHub:
    """Core WebSocket Hub supporting declarative events and rooms.

    Client-initiated ``join`` requests go through :meth:`can_join` (allow all
    by default). Protect private rooms such as ``user:42``::

        @hub.can_join
        async def allow(websocket, room):
            user = websocket.scope.get("session_user")
            return not room.startswith("user:") or room == f"user:{user['id']}"

    A hub is matched with the same hub of the other workers by ``name``. Without
    one, by the order in which the app creates its hubs at import time. A hub
    created later (inside a route) needs a ``name`` to be shared.
    """

    _hubs: "weakref.WeakValueDictionary[str, WebSocketHub]" = weakref.WeakValueDictionary()
    _numbers = itertools.count()

    def __init__(self, name: Optional[str] = None):
        if name is None:
            # The order is only the same in every worker while the app is imported.
            name = f"!{uuid.uuid4().hex}" if local_bus.is_serving() else f"#{next(WebSocketHub._numbers)}"
        self.name = name
        WebSocketHub._hubs[self.name] = self
        self.active_connections: Set[WebSocket] = set()
        self.rooms: Dict[str, Set[WebSocket]] = {}
        self.client_rooms: Dict[WebSocket, Set[str]] = {}
        self.event_handlers: Dict[str, Callable] = {}
        self.connect_handlers: list = []
        self.disconnect_handlers: list = []
        self.loop = None
        self._pubsub_started = False
        self._send_locks: Dict[WebSocket, asyncio.Lock] = {}
        self._bg_tasks: Set[asyncio.Task] = set()
        self.join_guard: Optional[Callable] = None

    @property
    def worker_id(self) -> str:
        from lila.core.sse import process_id

        return process_id()

    @classmethod
    def _from_worker(cls, packet: dict) -> None:
        """Broadcast made in another worker of this machine."""
        hub = cls._hubs.get(packet["hub"])
        if hub is None or not hub.active_connections:
            return
        task = asyncio.get_running_loop().create_task(
            hub._local_broadcast(packet["event"], packet["data"], room=packet["room"])
        )
        hub._bg_tasks.add(task)
        task.add_done_callback(hub._bg_tasks.discard)

    def _ensure_pubsub(self) -> None:
        """Starts the Redis listener lazily (Redis may be configured after import)."""
        if self._pubsub_started or not has_redis():
            return
        from lila.core.config import ConfigLoader

        ConfigLoader.load()
        if Cache._get_driver() != "redis":
            return

        def _listener():
            from lila.core.sse import is_shutting_down

            while not is_shutting_down():
                r = Cache._get_redis_pubsub_sync()
                if not r:
                    time.sleep(5)
                    continue
                ps = None
                try:
                    ps = r.pubsub()
                    ps.subscribe("lila:ws:pubsub")
                    while not is_shutting_down():
                        msg = ps.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        if not msg or msg.get("type") != "message":
                            continue
                        try:
                            payload = orjson_loads(msg["data"])
                            if (
                                payload.get("worker_id") != self.worker_id
                                and payload.get("hub", self.name) == self.name
                                and self.loop
                                and self.loop.is_running()
                            ):
                                asyncio.run_coroutine_threadsafe(
                                    self._handle_pubsub_msg(payload), self.loop
                                )
                        except Exception:
                            pass
                except Exception:
                    time.sleep(2)
                finally:
                    if ps is not None:
                        try:
                            ps.close()
                        except Exception:
                            pass
                    try:
                        r.close()
                    except Exception:
                        pass

        self._pubsub_started = True
        threading.Thread(target=_listener, daemon=True).start()

    async def _handle_pubsub_msg(self, payload: dict) -> None:
        event = payload.get("event")
        data = payload.get("data")
        room = payload.get("room")
        await self._local_broadcast(event, data, room=room)

    def on(self, event_name: str):
        """Decorator to register event handler: @ws.on('chat:message')"""
        def decorator(fn: Callable):
            self.event_handlers[event_name] = fn
            return fn
        return decorator

    def on_connect(self, fn: Callable):
        """Decorator for connect lifecycle hook."""
        self.connect_handlers.append(fn)
        return fn

    def on_disconnect(self, fn: Callable):
        """Decorator for disconnect lifecycle hook."""
        self.disconnect_handlers.append(fn)
        return fn

    def can_join(self, fn: Callable):
        """Decorator: ``fn(websocket, room) -> bool`` authorizes client joins."""
        self.join_guard = fn
        return fn

    async def _client_join(self, websocket: WebSocket, room_name: str) -> bool:
        if not room_name or len(room_name) > MAX_ROOM_NAME:
            return False
        rooms = self.client_rooms.get(websocket, set())
        if room_name not in rooms and len(rooms) >= MAX_ROOMS_PER_CLIENT:
            return False
        if self.join_guard is not None:
            try:
                allowed = self.join_guard(websocket, room_name)
                if asyncio.iscoroutine(allowed):
                    allowed = await allowed
            except Exception as err:
                Logger.error(f"WebSocket can_join guard error: {err}")
                allowed = False
            if not allowed:
                return False
        self.join_room(websocket, room_name)
        return True

    async def connect(self, websocket: WebSocket, room: Optional[str] = None) -> None:
        """Accepts connection and tracks in active set."""
        await websocket.accept()
        self.active_connections.add(websocket)
        self.client_rooms[websocket] = set()
        self._send_locks[websocket] = asyncio.Lock()

        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self._ensure_pubsub()

        if room:
            self.join_room(websocket, room)

        for handler in self.connect_handlers:
            try:
                res = handler(websocket)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as e:
                Logger.error(f"WebSocket on_connect handler error: {e}")

    def disconnect(self, websocket: WebSocket) -> None:
        """Removes websocket from active connections and rooms (idempotent:
        on_disconnect handlers run once even if a failed send already
        disconnected the client)."""
        if websocket not in self.active_connections:
            return
        self.active_connections.discard(websocket)
        self._send_locks.pop(websocket, None)
        rooms_to_leave = set(self.client_rooms.pop(websocket, set()))
        for r_name in rooms_to_leave:
            self.leave_room(websocket, r_name)

        for handler in self.disconnect_handlers:
            try:
                res = handler(websocket)
                if asyncio.iscoroutine(res):
                    # Schedule task if event loop is alive
                    if self.loop and self.loop.is_running():
                        task = self.loop.create_task(res)
                        self._bg_tasks.add(task)

                        def _done(t: asyncio.Task) -> None:
                            self._bg_tasks.discard(t)
                            if not t.cancelled():
                                exc = t.exception()
                                if exc is not None:
                                    Logger.error(f"WebSocket on_disconnect task error: {exc}")

                        task.add_done_callback(_done)
            except Exception as e:
                Logger.error(f"WebSocket on_disconnect handler error: {e}")

    def join_room(self, websocket: WebSocket, room: str) -> None:
        """Adds connection to specified room."""
        if room not in self.rooms:
            self.rooms[room] = set()
        self.rooms[room].add(websocket)
        if websocket in self.client_rooms:
            self.client_rooms[websocket].add(room)

    def leave_room(self, websocket: WebSocket, room: str) -> None:
        """Removes connection from room."""
        if room in self.rooms:
            self.rooms[room].discard(websocket)
            if not self.rooms[room]:
                del self.rooms[room]
        if websocket in self.client_rooms:
            self.client_rooms[websocket].discard(room)

    async def _send(self, websocket: WebSocket, payload: str, timeout: float = 2.0) -> bool:
        lock = self._send_locks.get(websocket)
        if lock is None:
            if websocket not in self.active_connections:
                return False
            lock = asyncio.Lock()
            self._send_locks[websocket] = lock
        try:
            async with lock:
                if websocket.client_state != WebSocketState.CONNECTED:
                    return False
                await asyncio.wait_for(websocket.send_text(payload), timeout=timeout)
                return True
        except Exception:
            return False

    async def emit(self, websocket: WebSocket, event: str, data: Any = None) -> bool:
        """Sends an event packet to a specific websocket client."""
        payload = orjson_dumps({"event": event, "data": data}).decode("utf-8")
        sent = await self._send(websocket, payload)
        if not sent:
            self.disconnect(websocket)
        return sent

    async def _local_broadcast(
        self, event: str, data: Any = None, room: Optional[str] = None, exclude: Optional[WebSocket] = None
    ) -> int:
        targets = list(self.rooms.get(room, set()) if room else self.active_connections)
        if not targets:
            return 0

        payload = orjson_dumps({"event": event, "data": data, "room": room}).decode("utf-8")
        clients = [
            client for client in targets
            if client is not exclude and client.client_state == WebSocketState.CONNECTED
        ]
        if not clients:
            return 0

        results = await asyncio.gather(
            *(self._send(client, payload) for client in clients), return_exceptions=True
        )
        sent_count = 0
        for client, result in zip(clients, results):
            if result is True:
                sent_count += 1
            else:
                self.disconnect(client)
        return sent_count

    async def broadcast(
        self, event: str, data: Any = None, room: Optional[str] = None, exclude: Optional[WebSocket] = None
    ) -> int:
        """Broadcasts event to a room or globally to all clients across workers."""
        self._ensure_pubsub()
        # 1. Broadcast locally
        count = await self._local_broadcast(event, data, room=room, exclude=exclude)

        # 2. The other workers of this machine
        local_bus.publish("ws", {"hub": self.name, "event": event, "data": data, "room": room})

        # 3. Publish to Redis if available
        if Cache._get_driver() == "redis":
            r = await Cache._get_redis_async()
            if r is not None:
                try:
                    pubsub_payload = orjson_dumps({
                        "worker_id": self.worker_id,
                        "hub": self.name,
                        "event": event,
                        "data": data,
                        "room": room,
                    })
                    await r.publish("lila:ws:pubsub", pubsub_payload)
                except Exception:
                    pass

        return count

    # Alias for backward compatibility
    emit_to = emit
    broadcast_to_room = broadcast

    async def handle_connection(self, websocket: WebSocket, default_room: Optional[str] = None) -> None:
        """Automated connection loop handling ping/pong and event dispatch."""
        await self.connect(websocket, room=default_room)
        try:
            while True:
                msg = await websocket.receive_text()
                if len(msg) > 1_048_576:
                    await websocket.close(code=1009)
                    break
                # Heartbeat ping check
                if msg == "ping":
                    await self._send(websocket, "pong")
                    continue

                try:
                    parsed = orjson_loads(msg)
                    if not isinstance(parsed, dict):
                        continue
                except Exception:
                    continue

                event = parsed.get("event")
                data = parsed.get("data")

                if event == "ping":
                    await self._send(websocket, '{"event": "pong"}')
                    continue

                if event == "join":
                    room_name = str(data or "")
                    if not await self._client_join(websocket, room_name):
                        await self.emit(websocket, "join:denied", room_name[:MAX_ROOM_NAME])
                    continue

                if event == "leave":
                    room_name = str(data or "")
                    if room_name:
                        self.leave_room(websocket, room_name)
                    continue

                if event in self.event_handlers:
                    handler = self.event_handlers[event]
                    try:
                        res = handler(websocket, data)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as err:
                        Logger.error(f"WebSocket event '{event}' handler error: {err}")
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            self.disconnect(websocket)


# Global default hub instance
ws = WebSocketHub("default")
WebSocketManager = WebSocketHub

local_bus.on_message("ws", WebSocketHub._from_worker)

