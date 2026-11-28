"""Lila Framework v2.0.x Cache.

Drivers:
- ``memory`` (default): in-process LRU + TTL, perfect for 1-2 workers.
- ``redis``: used only when the package is installed AND the server is reachable.
  If Redis is configured but offline, Lila logs once and falls back to memory.
- ``file``: last-resort persistent JSON cache (``app/cache/data``).

No pickle is used for Redis values: cache poisoning cannot become RCE.
"""

import asyncio
import os
import json
import time
import inspect
import hashlib
import threading
from collections import OrderedDict
from functools import wraps
from typing import Any, Optional, Union

from lila.core.config import ENV_CONFIG, get_data_path
from lila.core.logger import Logger
from lila.core.responses import orjson_dumps, orjson_loads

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
    """Zero-infra in-memory LRU cache with optional Redis/file drivers."""

    _driver: str = "memory"
    _configured: bool = False
    _options: dict = {}
    _DATA: "_SizedLRU" = _SizedLRU()
    _MAX_ITEMS: int = 10000
    _MAX_BYTES: int = 64 * 1024 * 1024
    _DEFAULT_TTL: int = 300

    _redis_sync = None
    _redis_async = None
    _redis_failed_until: float = 0.0
    _redis_warned: bool = False
    _file_dir: Optional[str] = None
    _lock = threading.RLock()

    # --------------------------------------------------------------------------
    # Configuration
    # --------------------------------------------------------------------------
    @classmethod
    def configure(cls, driver: Optional[str] = None, options: Optional[dict] = None) -> None:
        if driver is None:
            driver = str(ENV_CONFIG.get("CACHE_DRIVER", "memory")).lower().strip()
        else:
            driver = str(driver).lower().strip()
        if driver not in ("memory", "redis", "file"):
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
    def _file_delete_prefix(cls, prefix: str) -> None:
        """Deletes file-cache entries whose key starts with ``prefix``."""
        if not cls._file_dir or not os.path.isdir(cls._file_dir):
            return
        parts = prefix.split(":")
        # "model:products:" -> namespace known, only scan those files.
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
            if stored_key.startswith(prefix):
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
            if float(record.get("exp", 0)) <= time.time():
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
        expiry = time.time() + ttl if ttl > 0 else float("inf")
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
            expiry = now + ttl if ttl > 0 else float("inf")
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        record = json.load(fh)
                    existing_exp = float(record.get("exp", 0))
                    if existing_exp > now:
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
        """Evicts entries when the LRU is full (caller holds the lock).

        Expired entries go first, then the oldest *non-session* entries, so a
        burst of route/model cache writes never logs users out. Sessions are
        evicted only when nothing else is left.
        """
        def full() -> bool:
            return len(cls._DATA) >= cls._MAX_ITEMS or cls._DATA.total_bytes + incoming > cls._MAX_BYTES

        if not full():
            return
        expired = [k for k, (_, exp) in cls._DATA.items() if exp <= now]
        for k in expired:
            cls._DATA.pop(k, None)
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
        if driver == "file":
            if cls._file_set(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        return cls._memory_set(key, value, ttl)

    @classmethod
    def delete(cls, key: str) -> None:
        driver = cls._get_driver()
        if driver == "redis":
            r = cls._get_redis_sync()
            if r is not None:
                try:
                    if "*" in key:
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
        if "*" in key:
            prefix = key.split("*", 1)[0]
            with cls._lock:
                for k in [k for k in cls._DATA if k.startswith(prefix)]:
                    cls._DATA.pop(k, None)
        else:
            with cls._lock:
                cls._DATA.pop(key, None)
        if cls._file_dir:
            if "*" in key:
                cls._file_delete_prefix(key.split("*", 1)[0])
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
                    value = r.incr(rk)
                    if value == 1 and ttl > 0:
                        r.expire(rk, ttl)
                    return int(value)
                except Exception as exc:
                    cls._mark_redis_down(exc)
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
                value = cls._file_get(key)
                if value is not None:
                    return value
        if driver == "file":
            value = cls._file_get(key)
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
            if cls._file_dir and cls._file_set(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        if driver == "file":
            if cls._file_set(key, value, ttl):
                return True
            return cls._memory_set(key, value, ttl)
        return cls._memory_set(key, value, ttl)

    @classmethod
    async def delete_async(cls, key: str) -> None:
        driver = cls._get_driver()
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    if "*" in key:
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
            if "*" in key:
                prefix = key.split("*", 1)[0]
                for k in [k for k in cls._DATA if k.startswith(prefix)]:
                    cls._DATA.pop(k, None)
            else:
                cls._DATA.pop(key, None)
        if cls._file_dir:
            if "*" in key:
                cls._file_delete_prefix(key.split("*", 1)[0])
            else:
                cls._file_delete(key)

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
        cls._file_clear(include_sessions=include_sessions)

    @classmethod
    async def incr_async(cls, key: str, ttl: int = 60) -> int:
        driver = cls._get_driver()
        if driver == "redis":
            r = await cls._get_redis_async()
            if r is not None:
                try:
                    rk = f"lila:cache:{key}"
                    value = await r.incr(rk)
                    if value == 1 and ttl > 0:
                        await r.expire(rk, ttl)
                    return int(value)
                except Exception as exc:
                    cls._mark_redis_down(exc)
        if driver == "file":
            return await asyncio.to_thread(cls._file_incr, key, ttl)
        return cls._memory_incr(key, ttl)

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

    @classmethod
    def close(cls) -> None:
        if cls._redis_sync is not None:
            try:
                cls._redis_sync.close()
            except Exception:
                pass
            cls._redis_sync = None

    @classmethod
    def stats(cls) -> dict:
        now = time.time()
        with cls._lock:
            valid_items = sum(1 for _, exp in cls._DATA.values() if exp > now)
        return {
            "driver": cls._get_driver(),
            "active_backend": (
                "redis" if cls._redis_sync is not None or cls._redis_async is not None
                else "file" if cls._driver == "file"
                else "memory"
            ),
            "memory_items": valid_items,
            "max_items": cls._MAX_ITEMS,
            "memory_mb": round(cls._DATA.total_bytes / (1024 * 1024), 2),
            "max_mb": round(cls._MAX_BYTES / (1024 * 1024), 2),
            "redis_available": has_redis(),
        }


def cached(ttl: int = 300, key_prefix: str = "route"):
    """Decorator to cache endpoint/function results.

    Only JSON-friendly results are cached. ``Response``/streaming objects are
    returned as-is. Cache keys include the request identity to avoid leaks.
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
                return cached_res
            res = fn(*args, **kwargs)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, (dict, list, str, int, float, bool)):
                await Cache.set_async(key, res, ttl=ttl)
            return res

        @wraps(fn)
        def sync_wrapper(*args, **kwargs):
            key = _cache_key(args, kwargs)
            cached_res = Cache.get(key)
            if cached_res is not None:
                return cached_res
            res = fn(*args, **kwargs)
            if isinstance(res, (dict, list, str, int, float, bool)):
                Cache.set(key, res, ttl=ttl)
            return res

        import asyncio

        return async_wrapper if inspect.iscoroutinefunction(fn) else sync_wrapper
    return decorator

