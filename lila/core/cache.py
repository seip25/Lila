"""Lila Framework v2.3.x Cache.

Drivers:
- ``auto`` (default): ``mmap`` with 2+ workers; ``memory`` with one worker and
  in desktop apps, where there is nobody to share with.
- ``memory``: in-process LRU + TTL, fastest for single-worker apps.
- ``mmap``: memory shared by the workers of one machine, standard library only
  (``lila.core.shared_cache``). Falls back to ``memory`` if it cannot be used.
- ``sqlite``: shared cache on disk (SQLite WAL, atomic counters, writes grouped
  in one transaction). It survives restarts.
- ``redis``: used only when the package is installed AND the server is reachable.
  If Redis is configured but offline, Lila logs once and falls back to memory.
- ``file``: persistent JSON cache (``app/cache/data``).

No pickle is used for mmap/Redis/SQLite/file values: cache poisoning cannot become RCE.
"""

import asyncio
import copy
import fnmatch
import os
import json
import sqlite3
import time
import inspect
import hashlib
import threading
import weakref
from collections import OrderedDict
from functools import wraps
from typing import Any, Optional, Union

from lila.core.config import ENV_CONFIG, get_data_path, has_multiple_workers
from lila.core.desktop import is_desktop
from lila.core.logger import Logger
from lila.core.responses import orjson_dumps, orjson_loads
from lila.core.system_db import open_sqlite

try:  # optional; the actual import happens in has_redis() to keep `import lila` light
    import importlib.util

    HAS_REDIS_PKG = importlib.util.find_spec("redis") is not None
except Exception:
    HAS_REDIS_PKG = False

_redis_module = None

# Kept for backwards compatibility; use has_redis() before touching Redis.
_REDIS_IMPORTED = False


def has_redis() -> bool:
    global _REDIS_IMPORTED, HAS_REDIS_PKG, _redis_module
    if _REDIS_IMPORTED:
        return HAS_REDIS_PKG
    _REDIS_IMPORTED = True
    try:
        import redis as redis_module  # noqa: F401

        _redis_module = redis_module
        HAS_REDIS_PKG = True
    except ImportError:
        HAS_REDIS_PKG = False
    return HAS_REDIS_PKG


def _estimate_size(value: Any) -> int:
    """Approximate bytes kept in RAM for a cached value (cheap, not exact)."""
    if isinstance(value, (bytes, bytearray)):
        return len(value) + 33
    if isinstance(value, str):
        return len(value) + 49
    if isinstance(value, (int, float, bool)) or value is None:
        return 28
    try:
        # Python objects take roughly 2-3x their JSON size in memory.
        return len(orjson_dumps(value)) * 3
    except Exception:
        return 512


class _SizedLRU(OrderedDict):
    """OrderedDict that keeps a running total of the approximate entry sizes."""

    def __init__(self, *args, **kwargs):
        self.sizes: dict = {}
        self.total_bytes = 0
        super().__init__(*args, **kwargs)

    def __setitem__(self, key, item):
        size = _estimate_size(item[0]) + len(key) + 64
        self.total_bytes += size - self.sizes.get(key, 0)
        self.sizes[key] = size
        super().__setitem__(key, item)

    def __delitem__(self, key):
        super().__delitem__(key)
        self.total_bytes -= self.sizes.pop(key, 0)

    def pop(self, key, *default):
        if key in self:
            self.total_bytes -= self.sizes.pop(key, 0)
        return super().pop(key, *default)

    def popitem(self, last=True):
        key, item = super().popitem(last=last)
        self.total_bytes -= self.sizes.pop(key, 0)
        return key, item

    def clear(self):
        super().clear()
        self.sizes.clear()
        self.total_bytes = 0


class Cache:
    """Zero-infra cache: in-process or shared memory, SQLite, Redis or files."""

    _driver: str = "memory"
    _configured: bool = False
    _options: dict = {}
    _swept_at: float = 0.0  # last time the expired entries were dropped
    _DATA: "_SizedLRU" = _SizedLRU()
    _MAX_ITEMS: int = 10000
    _MAX_BYTES: int = 64 * 1024 * 1024
    _DEFAULT_TTL: int = 300

    _redis_sync = None
    _redis_async = None
    _redis_failed_until: float = 0.0
    _redis_warned: bool = False
    _file_dir: Optional[str] = None
    _sqlite_path: Optional[str] = None
    _sqlite_local = threading.local()
    _sqlite_ops: int = 0
    _sqlite_write_lock = threading.Lock()
    _sqlite_queues: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # event loop -> pending batches
    _shared = None
    _shared_options: dict = {}
    _shared_paused_until: float = 0.0
    _shared_warned: bool = False
    _lock = threading.RLock()

    _REDIS_INCR_LUA = (
        "local v = redis.call('INCR', KEYS[1])\n"
        "local ttl = tonumber(ARGV[1])\n"
        "if ttl and ttl > 0 then\n"
        "  local cur = redis.call('TTL', KEYS[1])\n"
        "  if v == 1 or cur == -1 then\n"
        "    redis.call('EXPIRE', KEYS[1], ttl)\n"
        "  end\n"
        "end\n"
        "return v\n"
    )

    _SQLITE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS lila_cache (
        key TEXT PRIMARY KEY,
        value BLOB NOT NULL,
        expires_at REAL
    );
    CREATE INDEX IF NOT EXISTS ix_lila_cache_exp ON lila_cache (expires_at);
    """

    # --------------------------------------------------------------------------
    # Configuration
    # --------------------------------------------------------------------------
    @classmethod
    def configure(cls, driver: Optional[str] = None, options: Optional[dict] = None) -> None:
        if driver is None:
            driver = ENV_CONFIG.get("CACHE_DRIVER", "auto")
        driver = str(driver or "auto").lower().strip()
        if driver == "auto":
            driver = "mmap" if has_multiple_workers() else "memory"
        if driver == "mmap" and is_desktop():  # one process: nothing to share
            driver = "memory"
        if driver not in ("memory", "mmap", "redis", "file", "sqlite"):
            driver = "memory"

        cls._options = options or {}
        cls._MAX_ITEMS = max(
            1, int(cls._options.get("max_items", ENV_CONFIG.get("CACHE_MAX_ITEMS", 10000)) or 10000)
        )
        # RAM budget of the memory driver (approximate), CACHE_MAX_MB=64 by default.
        max_mb = float(cls._options.get("max_mb", ENV_CONFIG.get("CACHE_MAX_MB", 64)) or 64)
        cls._MAX_BYTES = max(1024, int(max_mb * 1024 * 1024))
        cls._DEFAULT_TTL = max(0, int(cls._options.get("default_ttl", ENV_CONFIG.get("CACHE_DEFAULT_TTL", 300)) or 300))

        if driver == "redis" and not has_redis():
            print(
                "[Lila Cache] Package 'redis' is not installed "
                "(run: pip install lila-framework[redis]). Falling back to in-memory cache."
            )
            driver = "memory"

        if driver == "file":
            raw_dir = str(cls._options.get("dir") or ENV_CONFIG.get("CACHE_DIR", "app/cache/data"))
            cls._file_dir = raw_dir if os.path.isabs(raw_dir) else get_data_path(raw_dir)
            try:
                os.makedirs(cls._file_dir, exist_ok=True)
            except Exception:
                driver = "memory"
                cls._file_dir = None
        else:
            cls._file_dir = None

        if driver == "sqlite":
            raw_path = str(
                cls._options.get("path")
                or ENV_CONFIG.get("CACHE_SQLITE_PATH")
                or os.getenv("CACHE_SQLITE_PATH")
                or os.getenv("SQLITE_CACHE_PATH")
                or "app/cache/lila_cache.db"
            )
            cls._sqlite_path = raw_path if os.path.isabs(raw_path) else get_data_path(raw_path)
            try:
                os.makedirs(os.path.dirname(cls._sqlite_path) or ".", exist_ok=True)
            except Exception:
                driver = "memory"
                cls._sqlite_path = None
        else:
            cls._sqlite_path = None

        shared_options = {
            "max_mb": max_mb,
            "max_items": cls._MAX_ITEMS,
            "path": str(cls._options.get("path") or ENV_CONFIG.get("CACHE_MMAP_PATH") or os.getenv("CACHE_MMAP_PATH") or ""),
        }
        if driver != "mmap" or shared_options != cls._shared_options:
            cls._close_shared()
        cls._shared_options = shared_options
        cls._shared_paused_until = 0.0

        cls._driver = driver
        cls._configured = True
        cls._redis_sync = None
        cls._redis_async = None
        cls._redis_failed_until = 0.0

    @classmethod
    def _get_driver(cls) -> str:
        if not cls._configured:
            cls.configure()
        return cls._driver

    # --------------------------------------------------------------------------
    # Redis helpers (lazy import, one warning, no event-loop stalls on retry)
    # --------------------------------------------------------------------------
    @classmethod
    def _redis_settings(cls) -> dict:
        host = cls._options.get("host") or ENV_CONFIG.get("REDIS_HOST", "127.0.0.1")
        try:
            port = int(cls._options.get("port") or ENV_CONFIG.get("REDIS_PORT", 6379))
        except (TypeError, ValueError):
            port = 6379
        password = cls._options.get("password") or ENV_CONFIG.get("REDIS_PASSWORD", None) or None
        url = cls._options.get("url") or ENV_CONFIG.get("REDIS_URL", None) or None
        db = int(cls._options.get("db", 0) or 0)
        timeout = float(cls._options.get("socket_timeout", 0.75))
        return {"host": host, "port": port, "password": password, "url": url, "db": db, "timeout": timeout}

    @classmethod
    def _mark_redis_down(cls, exc: Exception) -> None:
        cls._redis_failed_until = time.time() + 60.0
        if not cls._redis_warned:
            cls._redis_warned = True
            Logger.warning(f"[Lila Cache] Redis unavailable ({exc}); using in-memory cache.")
        if cls._redis_sync is not None:
            try:
                cls._redis_sync.close()
            except Exception:
                pass
        if cls._redis_async is not None:
            stale = cls._redis_async
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(stale.aclose())
            except Exception:
                pass
        cls._redis_sync = None
        cls._redis_async = None

    @classmethod
    def _get_redis_pubsub_sync(cls):
        """Returns a dedicated synchronous Redis client with no read timeout for pub/sub."""
        if cls._get_driver() != "redis" or not has_redis():
            return None
        if time.time() < cls._redis_failed_until:
            return None
        settings = cls._redis_settings()
        try:
            if settings["url"]:
                client = _redis_module.from_url(
                    settings["url"],
                    socket_timeout=None,
                    socket_connect_timeout=settings["timeout"],
                    decode_responses=False,
                    retry=None,
                )
            else:
                client = _redis_module.Redis(
                    host=settings["host"],
                    port=settings["port"],
                    password=settings["password"],
                    db=settings["db"],
                    socket_timeout=None,
                    socket_connect_timeout=settings["timeout"],
                    decode_responses=False,
                    retry=None,
                )
            client.ping()
            return client
        except Exception as exc:
            cls._mark_redis_down(exc)
            return None

    @classmethod
    def _get_redis_sync(cls):
        if cls._get_driver() != "redis" or not has_redis():
            return None
        if cls._redis_sync is not None:
            return cls._redis_sync
        if time.time() < cls._redis_failed_until:
            return None

        settings = cls._redis_settings()
        try:
            if settings["url"]:
                client = _redis_module.from_url(
                    settings["url"],
                    socket_timeout=settings["timeout"],
                    socket_connect_timeout=settings["timeout"],
                    decode_responses=False,
                    retry=None,
                )
            else:
                client = _redis_module.Redis(
                    host=settings["host"],
                    port=settings["port"],
                    password=settings["password"],
                    db=settings["db"],
                    socket_timeout=settings["timeout"],
                    socket_connect_timeout=settings["timeout"],
                    decode_responses=False,
                    retry=None,
                )
            client.ping()
            cls._redis_sync = client
            return client
        except Exception as exc:
            cls._mark_redis_down(exc)
            return None

    @classmethod
    async def _get_redis_async(cls):
        if cls._get_driver() != "redis" or not has_redis():
            return None
        if cls._redis_async is not None:
            return cls._redis_async
        if time.time() < cls._redis_failed_until:
            return None

        settings = cls._redis_settings()
        try:
            import redis.asyncio as aioredis

            if settings["url"]:
                client = aioredis.from_url(
                    settings["url"],
                    socket_timeout=settings["timeout"],
                    socket_connect_timeout=settings["timeout"],
                    decode_responses=False,
                    retry=None,
                )
            else:
                client = aioredis.Redis(
                    host=settings["host"],
                    port=settings["port"],
                    password=settings["password"],
                    db=settings["db"],
                    socket_timeout=settings["timeout"],
                    socket_connect_timeout=settings["timeout"],
                    decode_responses=False,
                    retry=None,
                )
            await client.ping()
            cls._redis_async = client
            return client
        except Exception as exc:
            cls._mark_redis_down(exc)
            return None

    @classmethod
    def redis_client(cls):
        """Public sync Redis client (or None). Used by the background worker."""
        return cls._get_redis_sync()

    @classmethod
    async def redis_client_async(cls):
        """Public async Redis client (or None)."""
        return await cls._get_redis_async()

    # --------------------------------------------------------------------------
    # Serialization / file helpers
    # --------------------------------------------------------------------------
    @staticmethod
    def _serialize(value: Any) -> bytes:
        return orjson_dumps(value)

    @staticmethod
    def _deserialize(raw: bytes) -> Any:
        return orjson_loads(raw)

    @staticmethod
    def _file_namespace(key: str) -> str:
        """First two ``:`` segments (``model:products``) hashed into the file
        name, so ``delete("model:products:*")`` only touches that table."""
        parts = key.split(":")
        ns = ":".join(parts[:2]) if len(parts) > 2 else parts[0]
        return hashlib.sha256(ns.encode("utf-8")).hexdigest()[:12]

    @classmethod
    def _file_path(cls, key: str) -> Optional[str]:
        if not cls._file_dir:
            return None
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return os.path.join(cls._file_dir, f"{cls._file_namespace(key)}-{digest}.json")

    @classmethod
    def _sqlite_conn(cls) -> Optional[sqlite3.Connection]:
        path = cls._sqlite_path
        if not path:
            return None
        conns = getattr(cls._sqlite_local, "conns", None)
        if conns is None:
            conns = {}
            cls._sqlite_local.conns = conns
        conn = conns.get(path)
        if conn is None:
            conn = open_sqlite(path, cls._SQLITE_SCHEMA)
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA mmap_size=67108864")
            conns[path] = conn
        return conn

    @classmethod
    def _sqlite_read(cls, keys: list) -> list:
        """Serialized value (or None) of each key."""
        conn = cls._sqlite_conn()
        if conn is None:
            return [None] * len(keys)
        now = time.time()
        found = {}
        for key in set(keys):
            row = conn.execute("SELECT value, expires_at FROM lila_cache WHERE key = ?", (key,)).fetchone()
            # Expired rows are left to the pruning of _sqlite_write: deleting here
            # could remove the value another worker has just written.
            if row is not None and (row[1] is None or row[1] > now):
                found[key] = row[0]
        return [found.get(key) for key in keys]

    @classmethod
    def _sqlite_get(cls, key: str) -> Any:
        try:
            raw = cls._sqlite_read([key])[0]
            return None if raw is None else cls._sqlite_value(raw)
        except Exception:
            return None

    @classmethod
    async def _sqlite_get_async(cls, key: str) -> Any:
        try:
            raw = await cls._sqlite_submit("_sqlite_read", key)
            return None if raw is None else cls._sqlite_value(raw)
        except Exception:
            return None

    @classmethod
    def _sqlite_value(cls, raw: Any) -> Any:
        return cls._deserialize(raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8"))

    @classmethod
    def _sqlite_put(cls, conn: sqlite3.Connection, key: str, raw: bytes, expiry: Optional[float]) -> None:
        conn.execute(
            "INSERT INTO lila_cache (key, value, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, expires_at=excluded.expires_at",
            (key, sqlite3.Binary(raw), expiry),
        )

    @classmethod
    def _sqlite_apply(cls, conn: sqlite3.Connection, op: tuple, now: float) -> Any:
        """Runs one ``(action, key, argument, ttl)`` inside the open transaction."""
        action, key, argument, ttl = op
        expiry = now + ttl if ttl > 0 else None
        if action == "set":
            cls._sqlite_put(conn, key, argument, expiry)
            return True
        if action == "incr":
            row = conn.execute("SELECT value, expires_at FROM lila_cache WHERE key = ?", (key,)).fetchone()
            count = 1
            if row is not None and (row[1] is None or row[1] > now):
                expiry = row[1]
                try:
                    count = int(cls._sqlite_value(row[0])) + 1
                except Exception:
                    count = 1
            cls._sqlite_put(conn, key, cls._serialize(count), expiry)
            return count
        if action == "delete":
            is_glob = "*" in key or "?" in key or "[" in key
            conn.execute(f"DELETE FROM lila_cache WHERE key {'GLOB' if is_glob else '='} ?", (key,))
        elif argument:  # clear, sessions included
            conn.execute("DELETE FROM lila_cache")
        else:
            conn.execute("DELETE FROM lila_cache WHERE key NOT LIKE 'session:%'")
        return None

    @classmethod
    def _sqlite_write(cls, ops: list) -> list:
        """Runs every op in one transaction (all or nothing) and returns their results.

        One writer per process: threads wait here, on a cheap lock, instead of
        inside SQLite, where waiting means sleeping between retries.
        """
        with cls._sqlite_write_lock:
            conn = cls._sqlite_conn()
            if conn is None:
                raise sqlite3.OperationalError("the SQLite cache is not configured")
            now = time.time()
            conn.execute("BEGIN IMMEDIATE")
            try:
                results = [cls._sqlite_apply(conn, op, now) for op in ops]
                cls._sqlite_ops += len(ops)
                if cls._sqlite_ops >= 500:
                    cls._sqlite_ops = 0
                    conn.execute("DELETE FROM lila_cache WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return results

    @classmethod
    async def _sqlite_submit(cls, run: str, op: Any) -> Any:
        """Queues one op for ``_sqlite_read`` or ``_sqlite_write``. Those that
        arrive while a batch is running travel together in the next one, so N
        requests cost one thread hop and, when writing, one commit."""
        loop = asyncio.get_running_loop()
        queue = cls._sqlite_queues.setdefault(loop, {}).setdefault(run, {"ops": [], "task": None})
        future = loop.create_future()
        queue["ops"].append((op, future))
        if queue["task"] is None or queue["task"].done():
            queue["task"] = loop.create_task(cls._sqlite_drain(getattr(cls, run), queue))
        return await future

    @classmethod
    async def _sqlite_drain(cls, run: Any, queue: dict) -> None:
        batch: list = []
        try:
            while queue["ops"]:
                batch, queue["ops"] = queue["ops"][:500], queue["ops"][500:]
                try:
                    results = await asyncio.to_thread(run, [op for op, _ in batch])
                except Exception as exc:
                    for _, future in batch:
                        if not future.done():  # done = the client left
                            future.set_exception(exc)
                else:
                    for (_, future), result in zip(batch, results):
                        if not future.done():
                            future.set_result(result)
        finally:
            queue["task"] = None  # it would keep a closed loop alive
            # Only when the loop is closing: never leave a request waiting.
            for _, future in batch + queue["ops"]:
                if not future.done():
                    future.cancel()

    @classmethod
    def _sqlite_set(cls, key: str, value: Any, ttl: int) -> bool:
        try:
            return cls._sqlite_write([("set", key, cls._serialize(value), ttl)])[0]
        except Exception:
            return False

    @classmethod
    async def _sqlite_set_async(cls, key: str, value: Any, ttl: int) -> bool:
        try:
            return await cls._sqlite_submit("_sqlite_write", ("set", key, cls._serialize(value), ttl))
        except Exception:
            return False

    @classmethod
    def _sqlite_incr(cls, key: str, ttl: int) -> int:
        try:
            return cls._sqlite_write([("incr", key, None, ttl)])[0]
        except Exception:
            return cls._memory_incr(key, ttl)

    @classmethod
    async def _sqlite_incr_async(cls, key: str, ttl: int) -> int:
        try:
            return await cls._sqlite_submit("_sqlite_write", ("incr", key, None, ttl))
        except Exception:
            return cls._memory_incr(key, ttl)

    @classmethod
    def _sqlite_delete(cls, key: str) -> None:
        try:
            cls._sqlite_write([("delete", key, None, 0)])
        except Exception:
            pass

    @classmethod
    async def _sqlite_delete_async(cls, key: str) -> None:
        try:
            await cls._sqlite_submit("_sqlite_write", ("delete", key, None, 0))
        except Exception:
            pass

    @classmethod
    def _sqlite_clear(cls, include_sessions: bool = False) -> None:
        try:
            cls._sqlite_write([("clear", "", include_sessions, 0)])
        except Exception:
            pass

    # --------------------------------------------------------------------------
    # Shared memory helpers (CACHE_DRIVER=mmap, see lila/core/shared_cache.py)
    # --------------------------------------------------------------------------
    @classmethod
    def _shared_call(cls, name: str, *args) -> tuple:
        """``(True, result)``, or ``(False, None)`` when the caller must use the
        memory of this process because the shared one is not available."""
        try:
            if cls._shared_paused_until:
                if time.monotonic() < cls._shared_paused_until:
                    return False, None
                cls._shared_paused_until = 0.0
            shared = cls._shared
            if shared is None or shared.closed:
                from lila.core.shared_cache import SharedCache

                shared = cls._shared = SharedCache.open(get_data_path(), **cls._shared_options)
            return True, getattr(shared, name)(*args)
        except Exception as exc:
            if isinstance(exc, (OSError, RuntimeError)):  # locked, no space, no permission...
                cls._shared_paused_until = time.monotonic() + 5.0
            if not cls._shared_warned:
                cls._shared_warned = True
                Logger.warning(f"[Lila Cache] Shared memory unavailable ({exc!r}); each worker uses its own memory.")
            return False, None

    @classmethod
    def _close_shared(cls) -> None:
        shared, cls._shared = cls._shared, None
        if shared is not None:
            shared.close()

    @classmethod
    def _file_delete_pattern(cls, pattern: str) -> None:
        """Deletes file-cache entries whose key matches glob ``pattern``."""
        if not cls._file_dir or not os.path.isdir(cls._file_dir):
            return
        prefix = pattern.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0]
        parts = prefix.split(":")
        name_prefix = ""
        if len(parts) > 2:
            name_prefix = cls._file_namespace(prefix) + "-"
        for name in os.listdir(cls._file_dir):
            if not name.endswith(".json") or (name_prefix and not name.startswith(name_prefix)):
                continue
            path = os.path.join(cls._file_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    stored_key = str(json.load(fh).get("key", ""))
            except Exception:
                continue
            if fnmatch.fnmatchcase(stored_key, pattern):
                try:
                    os.remove(path)
                except Exception:
                    pass

    @classmethod
    def _file_get(cls, key: str) -> Any:
        path = cls._file_path(key)
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                record = json.load(fh)
            exp = record.get("exp")
            if exp is not None and float(exp) <= time.time():
                try:
                    os.remove(path)
                except Exception:
                    pass
                return None
            return cls._deserialize(record["data"].encode("utf-8"))
        except Exception:
            return None

    @classmethod
    def _file_set(cls, key: str, value: Any, ttl: int) -> bool:
        path = cls._file_path(key)
        if not path:
            return False
        expiry = time.time() + ttl if ttl > 0 else None
        try:
            payload = {"exp": expiry, "data": cls._serialize(value).decode("utf-8"), "key": key}
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, path)
            return True
        except Exception:
            return False

    @classmethod
    def _file_incr(cls, key: str, ttl: int) -> int:
        path = cls._file_path(key)
        if not path:
            return cls._memory_incr(key, ttl)
        with cls._lock:
            now = time.time()
            new_value = 1
            expiry = now + ttl if ttl > 0 else None
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        record = json.load(fh)
                    existing_exp = record.get("exp")
                    if existing_exp is None or float(existing_exp) > now:
                        val = cls._deserialize(record["data"].encode("utf-8"))
                        new_value = (int(val) if val is not None else 0) + 1
                        expiry = existing_exp
                except Exception:
                    pass
            try:
                payload = {"exp": expiry, "data": cls._serialize(new_value).decode("utf-8"), "key": key}
                tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, path)
            except Exception:
                pass
            return new_value

    @classmethod
    def _file_delete(cls, key: str) -> None:
        path = cls._file_path(key)
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass

    @classmethod
    def _memory_get(cls, key: str) -> Any:
        now = time.time()
        with cls._lock:
            if key in cls._DATA:
                val, expiry = cls._DATA[key]
                if expiry > now:
                    cls._DATA.move_to_end(key)
                    return val
                del cls._DATA[key]
        return None

    @classmethod
    def _memory_make_room(cls, now: float, incoming: int = 0) -> None:
        """Evicts entries (caller holds the lock).

        Expired entries are dropped at most once per second, also when there is
        room: otherwise reads cached for 5 seconds stayed in memory until the
        LRU was full. When it is full the oldest *non-session* entries go, so a
        burst of route/model cache writes never logs users out. Sessions are
        evicted only when nothing else is left.
        """
        if not 0 <= now - cls._swept_at < 1.0:
            cls._swept_at = now
            for k in [k for k, (_, exp) in cls._DATA.items() if exp <= now]:
                cls._DATA.pop(k, None)

        def full() -> bool:
            return len(cls._DATA) >= cls._MAX_ITEMS or cls._DATA.total_bytes + incoming > cls._MAX_BYTES

        if not full():
            return
        need_items = len(cls._DATA) - cls._MAX_ITEMS + 1
        need_bytes = cls._DATA.total_bytes + incoming - cls._MAX_BYTES
        victims = []
        freed = 0
        for k in cls._DATA:  # oldest first, sessions are skipped
            if k.startswith("session:"):
                continue
            victims.append(k)
            freed += cls._DATA.sizes.get(k, 0)
            if len(victims) >= need_items and freed >= need_bytes:
                break
        for k in victims:
            cls._DATA.pop(k, None)
        while cls._DATA and full():
            cls._DATA.popitem(last=False)

    @classmethod
    def _memory_set(cls, key: str, value: Any, ttl: int) -> bool:
        now = time.time()
        expiry = now + ttl if ttl > 0 else float("inf")
        entry_size = _estimate_size(value) + len(key) + 64
        with cls._lock:
            if key not in cls._DATA:
                cls._memory_make_room(now, entry_size)
            else:
                delta = max(0, entry_size - cls._DATA.sizes.get(key, 0))
                if delta > 0:
                    cls._memory_make_room(now, delta)
            cls._DATA[key] = (value, expiry)
            cls._DATA.move_to_end(key)
        return True

    @classmethod
    def _memory_incr(cls, key: str, ttl: int) -> int:
        with cls._lock:
            now = time.time()
            current = cls._DATA.get(key)
            if current is not None and current[1] > now:
                new_value = int(current[0]) + 1
                cls._DATA[key] = (new_value, current[1])
                cls._DATA.move_to_end(key)
                return new_value
            if current is None:
                # Bounded: many distinct IPs cannot grow the dict forever.
                cls._memory_make_room(now)
            cls._DATA[key] = (1, now + ttl if ttl > 0 else float("inf"))
            cls._DATA.move_to_end(key)
            return 1

    # --------------------------------------------------------------------------
    # Sync operations
    # --------------------------------------------------------------------------
    @classmethod
    def get(cls, key: str, default: Any = None) -> Any:
        driver = cls._get_driver()
        if driver == "redis":
            r = cls._get_redis_sync()
            if r is not None:
                try:
                    raw = r.get(f"lila:cache:{key}")
                    if raw is not None:
                        return cls._deserialize(raw)
                except Exception as exc:
                    cls._mark_redis_down(exc)
            if cls._file_dir:
                value = cls._file_get(key)
                if value is not None:
                    return value
        if driver == "mmap":
            done, value = cls._shared_call("get", key)
            if done:
                return default if value is None else value
        if driver == "sqlite":
            value = cls._sqlite_get(key)
            return default if value is None else value
        if driver == "file":
            value = cls._file_get(key)
            return default if value is None else value
        value = cls._memory_get(key)
        return default if value is None else value

    @classmethod
    def set(cls, key: str, value: Any, ttl: Optional[int] = None) -> bool:
        ttl = ttl if ttl is not None else cls._DEFAULT_TTL
        driver = cls._get_driver()
        if driver == "redis":
            r = cls._get_redis_sync()
            if r is not None:
                try:
                    serialized = cls._serialize(value)
                except Exception:
                    return cls._memory_set(key, value, ttl)
                try:
                    r.set(f"lila:cache:{key}", serialized, ex=ttl if ttl > 0 else None)
                    return True
                except Exception as exc:
                    cls._mark_redis_down(exc)
            if cls._file_dir and cls._file_set(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        if driver == "mmap" and cls._shared_call("set", key, value, ttl)[0]:
            return True
        if driver == "sqlite":
            if cls._sqlite_set(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        if driver == "file":
            if cls._file_set(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        return cls._memory_set(key, value, ttl)

    @classmethod
    def delete(cls, key: str) -> None:
        driver = cls._get_driver()
        is_glob = any(ch in key for ch in ("*", "?", "["))
        if driver == "redis":
            r = cls._get_redis_sync()
            if r is not None:
                try:
                    if is_glob:
                        cursor = 0
                        while True:
                            cursor, keys = r.scan(cursor=cursor, match=f"lila:cache:{key}", count=100)
                            if keys:
                                r.delete(*keys)
                            if cursor == 0:
                                break
                    else:
                        r.delete(f"lila:cache:{key}")
                except Exception as exc:
                    cls._mark_redis_down(exc)
        if is_glob:
            with cls._lock:
                for k in [k for k in cls._DATA if fnmatch.fnmatchcase(k, key)]:
                    cls._DATA.pop(k, None)
        else:
            with cls._lock:
                cls._DATA.pop(key, None)
        if driver == "mmap":
            cls._shared_call("delete_pattern" if is_glob else "delete", key)
        if cls._sqlite_path:
            cls._sqlite_delete(key)
        if cls._file_dir:
            if is_glob:
                cls._file_delete_pattern(key)
            else:
                cls._file_delete(key)

    @classmethod
    def clear(cls, include_sessions: bool = False) -> None:
        driver = cls._get_driver()
        if driver == "redis":
            r = cls._get_redis_sync()
            if r is not None:
                try:
                    cursor = 0
                    while True:
                        cursor, keys = r.scan(cursor=cursor, match="lila:cache:*", count=100)
                        if keys:
                            to_delete = [
                                k for k in keys
                                if include_sessions or not k.startswith(b"lila:cache:session:")
                            ]
                            if to_delete:
                                r.delete(*to_delete)
                        if cursor == 0:
                            break
                except Exception as exc:
                    cls._mark_redis_down(exc)
        with cls._lock:
            if include_sessions:
                cls._DATA.clear()
            else:
                for k in [k for k in cls._DATA if not k.startswith("session:")]:
                    cls._DATA.pop(k, None)
        if driver == "mmap":
            cls._shared_call("clear", include_sessions)
        if cls._sqlite_path:
            cls._sqlite_clear(include_sessions=include_sessions)
        cls._file_clear(include_sessions=include_sessions)

    @classmethod
    def _file_clear(cls, include_sessions: bool = True) -> None:
        if not cls._file_dir or not os.path.isdir(cls._file_dir):
            return
        for name in os.listdir(cls._file_dir):
            if not name.endswith((".json", ".tmp")):
                continue
            path = os.path.join(cls._file_dir, name)
            if not include_sessions and name.endswith(".json"):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        record = json.load(fh)
                    if str(record.get("key", "")).startswith("session:"):
                        continue
                except Exception:
                    pass
            try:
                os.remove(path)
            except Exception:
                pass

    @classmethod
    def incr(cls, key: str, ttl: int = 60) -> int:
        driver = cls._get_driver()
        if driver == "redis":
            r = cls._get_redis_sync()
            if r is not None:
                try:
                    rk = f"lila:cache:{key}"
                    value = r.eval(cls._REDIS_INCR_LUA, 1, rk, int(ttl or 0))
                    return int(value)
                except Exception as exc:
                    cls._mark_redis_down(exc)
        if driver == "mmap":
            done, value = cls._shared_call("incr", key, ttl)
            if done:
                return value
        if driver == "sqlite":
            return cls._sqlite_incr(key, ttl)
        if driver == "file":
            return cls._file_incr(key, ttl)
        return cls._memory_incr(key, ttl)

    # --------------------------------------------------------------------------
    # Async operations
    # --------------------------------------------------------------------------
    @classmethod
    async def get_async(cls, key: str, default: Any = None) -> Any:
        driver = cls._get_driver()
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    raw = await r.get(f"lila:cache:{key}")
                    if raw is not None:
                        return cls._deserialize(raw)
                except Exception as exc:
                    cls._mark_redis_down(exc)
            if cls._file_dir:
                value = await asyncio.to_thread(cls._file_get, key)
                if value is not None:
                    return value
        if driver == "mmap":  # microseconds: cheaper than any thread hop
            done, value = cls._shared_call("get", key)
            if done:
                return default if value is None else value
        if driver == "sqlite":
            value = await cls._sqlite_get_async(key)
            return default if value is None else value
        if driver == "file":
            value = await asyncio.to_thread(cls._file_get, key)
            return default if value is None else value
        value = cls._memory_get(key)
        return default if value is None else value

    @classmethod
    async def set_async(cls, key: str, value: Any, ttl: Optional[int] = None) -> bool:
        ttl = ttl if ttl is not None else cls._DEFAULT_TTL
        driver = cls._get_driver()
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    serialized = cls._serialize(value)
                except Exception:
                    return cls._memory_set(key, value, ttl)
                try:
                    await r.set(f"lila:cache:{key}", serialized, ex=ttl if ttl > 0 else None)
                    return True
                except Exception as exc:
                    cls._mark_redis_down(exc)
            if cls._file_dir and await asyncio.to_thread(cls._file_set, key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        if driver == "mmap" and cls._shared_call("set", key, value, ttl)[0]:
            return True
        if driver == "sqlite":
            if await cls._sqlite_set_async(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        if driver == "file":
            if await asyncio.to_thread(cls._file_set, key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        return cls._memory_set(key, value, ttl)

    @classmethod
    async def delete_async(cls, key: str) -> None:
        driver = cls._get_driver()
        is_glob = any(ch in key for ch in ("*", "?", "["))
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    if is_glob:
                        cursor = 0
                        while True:
                            cursor, keys = await r.scan(cursor=cursor, match=f"lila:cache:{key}", count=100)
                            if keys:
                                await r.delete(*keys)
                            if cursor == 0:
                                break
                    else:
                        await r.delete(f"lila:cache:{key}")
                except Exception as exc:
                    cls._mark_redis_down(exc)
        with cls._lock:
            if is_glob:
                for k in [k for k in cls._DATA if fnmatch.fnmatchcase(k, key)]:
                    cls._DATA.pop(k, None)
            else:
                cls._DATA.pop(key, None)
        if driver == "mmap":
            if is_glob and not (key.startswith("model:") and key.endswith(":*") and key.count(":") == 2):
                await asyncio.to_thread(cls._shared_call, "delete_pattern", key)  # scans the index
            else:
                cls._shared_call("delete_pattern" if is_glob else "delete", key)
        if cls._sqlite_path:
            await cls._sqlite_delete_async(key)
        if cls._file_dir:
            if is_glob:
                await asyncio.to_thread(cls._file_delete_pattern, key)
            else:
                await asyncio.to_thread(cls._file_delete, key)

    @classmethod
    async def clear_async(cls, include_sessions: bool = False) -> None:
        driver = cls._get_driver()
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    cursor = 0
                    while True:
                        cursor, keys = await r.scan(cursor=cursor, match="lila:cache:*", count=100)
                        if keys:
                            to_delete = [
                                k for k in keys
                                if include_sessions or not k.startswith(b"lila:cache:session:")
                            ]
                            if to_delete:
                                await r.delete(*to_delete)
                        if cursor == 0:
                            break
                except Exception as exc:
                    cls._mark_redis_down(exc)
        with cls._lock:
            if include_sessions:
                cls._DATA.clear()
            else:
                for k in [k for k in cls._DATA if not k.startswith("session:")]:
                    cls._DATA.pop(k, None)
        if driver == "mmap":
            await asyncio.to_thread(cls._shared_call, "clear", include_sessions)
        if cls._sqlite_path:
            await asyncio.to_thread(cls._sqlite_clear, include_sessions)
        if cls._file_dir:
            await asyncio.to_thread(cls._file_clear, include_sessions)

    @classmethod
    async def incr_async(cls, key: str, ttl: int = 60) -> int:
        driver = cls._get_driver()
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    rk = f"lila:cache:{key}"
                    value = await r.eval(cls._REDIS_INCR_LUA, 1, rk, int(ttl or 0))
                    return int(value)
                except Exception as exc:
                    cls._mark_redis_down(exc)
        if driver == "mmap":
            done, value = cls._shared_call("incr", key, ttl)
            if done:
                return value
        if driver == "sqlite":
            return await cls._sqlite_incr_async(key, ttl)
        if driver == "file":
            return await asyncio.to_thread(cls._file_incr, key, ttl)
        return cls._memory_incr(key, ttl)

    @classmethod
    def _close_sqlite_local(cls) -> None:
        conns = getattr(cls._sqlite_local, "conns", None)
        if not conns:
            return
        for conn in list(conns.values()):
            try:
                conn.close()
            except Exception:
                pass
        conns.clear()

    @classmethod
    async def close_async(cls) -> None:
        if cls._redis_async is not None:
            try:
                await cls._redis_async.aclose()
            except Exception:
                pass
            cls._redis_async = None
        if cls._redis_sync is not None:
            try:
                cls._redis_sync.close()
            except Exception:
                pass
            cls._redis_sync = None
        cls._close_sqlite_local()
        cls._close_shared()

    @classmethod
    def close(cls) -> None:
        if cls._redis_sync is not None:
            try:
                cls._redis_sync.close()
            except Exception:
                pass
            cls._redis_sync = None
        cls._close_sqlite_local()
        cls._close_shared()

    @classmethod
    def stats(cls) -> dict:
        now = time.time()
        with cls._lock:
            valid_items = sum(1 for _, exp in cls._DATA.values() if exp > now)
        driver = cls._get_driver()
        shared = (cls._shared_call("stats")[1] or {}) if driver == "mmap" else {}
        active_backend = (
            "mmap" if shared
            else "redis" if cls._redis_sync is not None or cls._redis_async is not None
            else "sqlite" if cls._driver == "sqlite" and cls._sqlite_path
            else "file" if cls._driver == "file"
            else "memory"
        )
        return {
            "driver": driver,
            "active_backend": active_backend,
            "memory_items": shared.get("items", valid_items),
            "max_items": cls._MAX_ITEMS,
            "memory_mb": round(shared.get("bytes", cls._DATA.total_bytes) / (1024 * 1024), 2),
            "max_mb": round(cls._MAX_BYTES / (1024 * 1024), 2),
            "redis_available": has_redis(),
            "multi_worker_shared": active_backend in ("mmap", "redis", "sqlite", "file"),
        }


def cached(ttl: int = 300, key_prefix: str = "route"):
    """Decorator to cache endpoint/function results.

    Only JSON-friendly results are cached. ``Response``/streaming objects are
    returned as-is. Cache keys include the request identity to avoid leaks, and
    returned containers are copied so callers cannot mutate cached entries.
    """
    def decorator(fn):
        def _cache_key(args, kwargs) -> str:
            req = kwargs.get("request") or (args[0] if args and hasattr(args[0], "url") else None)
            path_str = str(req.url.path) if req else fn.__name__
            query_str = str(req.url.query) if req else ""
            identity = ""
            if req is not None:
                fingerprint_src = f"{req.headers.get('cookie', '')}|{req.headers.get('authorization', '')}"
                identity = hashlib.sha256(fingerprint_src.encode("utf-8", errors="ignore")).hexdigest()[:16]
            return f"{key_prefix}:{fn.__module__}.{fn.__qualname__}:{path_str}:{query_str}:{identity}"

        @wraps(fn)
        async def async_wrapper(*args, **kwargs):
            key = _cache_key(args, kwargs)
            cached_res = await Cache.get_async(key)
            if cached_res is not None:
                return copy.deepcopy(cached_res) if isinstance(cached_res, (dict, list)) else cached_res
            res = fn(*args, **kwargs)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, (dict, list, str, int, float, bool)):
                await Cache.set_async(key, copy.deepcopy(res) if isinstance(res, (dict, list)) else res, ttl=ttl)
            return res

        @wraps(fn)
        def sync_wrapper(*args, **kwargs):
            key = _cache_key(args, kwargs)
            cached_res = Cache.get(key)
            if cached_res is not None:
                return copy.deepcopy(cached_res) if isinstance(cached_res, (dict, list)) else cached_res
            res = fn(*args, **kwargs)
            if isinstance(res, (dict, list, str, int, float, bool)):
                Cache.set(key, copy.deepcopy(res) if isinstance(res, (dict, list)) else res, ttl=ttl)
            return res

        return async_wrapper if inspect.iscoroutinefunction(fn) else sync_wrapper
    return decorator

