"""Messages between the workers of one machine, without Redis (Linux, macOS).

``Channel.publish`` and ``WebSocketHub.broadcast`` only know the clients of
their own worker. Here each message is written once in a small ring of shared
memory (``mmap``) and every other worker gets a one-byte wake-up on a Unix
socket. The event loop waits on that socket, so there are no threads and no
polling. If a worker already has wake-ups waiting, one more is not needed: it
reads everything new in the ring, so bursts do not lose messages.

The app starts it by itself when there are several workers and the cache driver
is not Redis. Everything lives in a private folder (0700) that the last worker
removes. Reads and writes hold a kernel lock for a few microseconds; the kernel
frees it if a worker is killed.
"""

from __future__ import annotations

import hashlib
import mmap
import os
import shutil
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from lila.core.logger import Logger
from lila.core.responses import orjson_dumps, orjson_loads
from lila.core.shared_cache import SharedCacheError, _reserve, _unlock, _wait_lock

SIZE = 2 * 1024 * 1024
MAX_MESSAGE = 512 * 1024
_HEAD = struct.Struct("<Q")  # bytes written since the ring was created
_RECORD = struct.Struct("<I16s")  # length, id of the worker that wrote it
_WARN_EVERY = 60.0

# kind ("sse", "ws") -> function that hands a message to the local clients
_handlers: Dict[str, Callable[[dict], None]] = {}
_bus: "Optional[LocalBus]" = None
_serving = False  # the app of this process has started


def on_message(kind: str, handler: Callable[[dict], None]) -> None:
    _handlers[kind] = handler


def _default_folder() -> str:
    base = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else tempfile.gettempdir()
    digest = hashlib.sha256(f"{os.path.realpath(os.getcwd())}|1".encode()).hexdigest()[:16]
    return os.path.join(base, f"lila-{os.getuid()}-{digest}.bus")


class LocalBus:
    def __init__(self, folder: Optional[str] = None):
        self.folder = folder or _default_folder()
        self.me = uuid.uuid4()
        self._mutex = threading.Lock()  # kernel locks do not exclude threads of one process
        self._fd = -1
        self._map: Any = None
        self._tail = 0
        self._loop: Any = None
        self._warned: Dict[str, float] = {}

    # ── Start / stop ────────────────────────────────────────────────────────
    def _open_ring(self) -> int:
        try:
            os.mkdir(self.folder, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(self.folder)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SharedCacheError(f"{self.folder} belongs to another user or is readable by others")
        return os.open(os.path.join(self.folder, "ring"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)

    def start(self, loop: Any) -> None:
        """Joins the ring. Only messages written from now on are received."""
        ring = os.path.join(self.folder, "ring")
        for _ in range(50):
            try:
                fd = self._open_ring()
            except FileNotFoundError:  # the last worker is removing the folder
                continue
            try:
                _wait_lock(fd, 0, 5.0)
                try:
                    current = os.stat(ring).st_ino == os.fstat(fd).st_ino
                except FileNotFoundError:
                    current = False
                if not current:
                    os.close(fd)
                    continue
                size = _HEAD.size + SIZE
                if os.fstat(fd).st_size != size:
                    _reserve(fd, 0, size)  # real pages: a full disk fails here, not later
                self._map = mmap.mmap(fd, size)
                self._tail = _HEAD.unpack_from(self._map, 0)[0]
                self._inbox = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                self._inbox.setblocking(False)
                self._path = os.path.join(self.folder, f"{self.me.hex[:12]}.sock")
                self._inbox.bind(self._path)  # under the lock: see stop()
                _unlock(fd, 0)
            except BaseException:
                os.close(fd)
                raise
            self._fd = fd
            self._outbox = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self._outbox.setblocking(False)
            self._loop = loop
            loop.add_reader(self._inbox.fileno(), self._on_wake)
            return
        raise SharedCacheError(f"could not open {self.folder}")

    def stop(self) -> None:
        with self._mutex:
            if self._fd < 0:
                return
            fd, self._fd = self._fd, -1
            try:
                self._loop.remove_reader(self._inbox.fileno())
            except Exception:
                pass
            try:
                _wait_lock(fd, 0, 2.0)
                os.unlink(self._path)
                if not self._wake_others():
                    shutil.rmtree(self.folder, ignore_errors=True)
            except (OSError, SharedCacheError):
                pass
            finally:
                self._inbox.close()
                self._outbox.close()
                self._map.close()
                os.close(fd)  # frees the lock

    # ── Send ────────────────────────────────────────────────────────────────
    def _others(self) -> List[str]:
        mine = os.path.basename(self._path)
        return [
            os.path.join(self.folder, name) for name in os.listdir(self.folder)
            if name.endswith(".sock") and name != mine
        ]

    def _wake_others(self) -> int:
        alive = 0
        for path in self._others():
            try:
                self._outbox.sendto(b"!", path)
            except BlockingIOError:
                pass  # it already has wake-ups waiting
            except (ConnectionRefusedError, FileNotFoundError):
                try:
                    os.unlink(path)  # left by a killed worker
                except OSError:
                    pass
                continue
            except OSError:
                pass
            alive += 1
        return alive

    def _warn(self, message: str) -> None:
        now = time.monotonic()
        if now - self._warned.get(message, -_WARN_EVERY) >= _WARN_EVERY:
            self._warned[message] = now
            Logger.warning(f"[Lila] {message}")

    def _write(self, at: int, data: bytes) -> None:
        at %= SIZE
        first = min(len(data), SIZE - at)
        base = _HEAD.size
        self._map[base + at:base + at + first] = data[:first]
        if first < len(data):
            self._map[base:base + len(data) - first] = data[first:]

    def _read(self, at: int, length: int) -> bytes:
        at %= SIZE
        base = _HEAD.size
        data = self._map[base + at:base + min(SIZE, at + length)]
        return data if len(data) == length else data + self._map[base:base + length - len(data)]

    def send(self, kind: str, message: dict) -> None:
        """Hands ``message`` to the other workers (never raises)."""
        try:
            with self._mutex:
                if self._fd < 0 or not self._others():
                    return
                raw = orjson_dumps({"kind": kind, **message})
                if len(raw) > MAX_MESSAGE:
                    self._warn(f"a real-time message over {MAX_MESSAGE // 1024} KB only reached the clients of one worker")
                    return
                _wait_lock(self._fd, 0)
                try:
                    head = _HEAD.unpack_from(self._map, 0)[0]
                    self._write(head, _RECORD.pack(len(raw), self.me.bytes) + raw)
                    _HEAD.pack_into(self._map, 0, head + _RECORD.size + len(raw))
                finally:
                    _unlock(self._fd, 0)
                self._wake_others()
        except Exception as exc:
            self._warn(f"a real-time message did not reach the other workers ({type(exc).__name__})")

    # ── Receive ─────────────────────────────────────────────────────────────
    def _new_messages(self) -> List[bytes]:
        found = []
        with self._mutex:
            if self._fd < 0:
                return found
            _wait_lock(self._fd, 0)
            try:
                head = _HEAD.unpack_from(self._map, 0)[0]
                if not 0 <= head - self._tail <= SIZE:
                    self._warn("this worker was too busy and missed real-time messages from the others")
                    self._tail = head
                while self._tail < head:
                    length, author = _RECORD.unpack(self._read(self._tail, _RECORD.size))
                    if length > MAX_MESSAGE:  # cannot happen unless the memory was damaged
                        self._tail = head
                        break
                    if author != self.me.bytes:
                        found.append(self._read(self._tail + _RECORD.size, length))
                    self._tail += _RECORD.size + length
            finally:
                _unlock(self._fd, 0)
        return found

    def _on_wake(self) -> None:
        try:
            for _ in range(1024):  # empty the socket first: later wake-ups run this again
                self._inbox.recv(16)
        except BlockingIOError:
            pass
        except OSError:
            return
        try:
            messages = self._new_messages()
        except Exception as exc:
            self._warn(f"could not read the messages of the other workers ({type(exc).__name__})")
            return
        for raw in messages:
            try:
                message = orjson_loads(raw)
                handler = _handlers.get(message.pop("kind", ""))
                if handler is not None:
                    handler(message)
            except Exception as exc:
                Logger.error(f"[Lila] real-time message from another worker failed: {exc}", exception=exc)


def _wanted() -> bool:
    if sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
        return False
    from lila.core.cache import Cache
    from lila.core.config import has_multiple_workers
    from lila.core.desktop import is_desktop

    return has_multiple_workers() and not is_desktop() and Cache._get_driver() != "redis"


def start() -> None:
    """Called by ``App`` when each worker starts."""
    global _bus, _serving
    _serving = True
    if _bus is not None or not _wanted():
        return
    import asyncio

    # Register the handlers even if the project has not imported them yet.
    import lila.core.sse  # noqa: F401
    import lila.core.websocket  # noqa: F401

    bus = LocalBus()
    try:
        bus.start(asyncio.get_running_loop())
    except Exception as exc:
        Logger.warning(f"[Lila] SSE/WebSocket messages stay in each worker: {exc}")
        return
    _bus = bus


def stop() -> None:
    global _bus, _serving
    _serving = False
    bus, _bus = _bus, None
    if bus is not None:
        bus.stop()


def is_serving() -> bool:
    return _serving


def publish(kind: str, message: dict) -> None:
    if _bus is not None:
        _bus.send(kind, message)
