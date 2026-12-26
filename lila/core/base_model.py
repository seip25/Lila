"""Lila Framework v2.0.x ActiveRecord BaseModel.

Async and sync CRUD, safe single-flight deduplication, cache invalidation and
partial-column serialization that never triggers lazy-load errors.
"""

import asyncio
import base64
import inspect
import json
from typing import Optional, List, Dict, Any, Callable, Sequence
from sqlalchemy import select, update, delete, func, insert as sa_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lila.core.config import ENV_CONFIG
from lila.core.database import Base, db as default_db
from lila.core.cache import Cache
from lila.core.logger import Logger


# In-flight queries: cache_key -> asyncio.Task (never a bare Future, so a
# cancelled caller cannot leave waiters hanging forever).
_PENDING_QUERIES: Dict[str, "asyncio.Task"] = {}

# Table prefix -> number of writes. A read that started before a write must not
# be shared with later callers nor stored in the cache (it may be old).
_WRITES: Dict[str, int] = {}


async def invalidate_tables_async(tables: Any) -> None:
    """Forgets the cached reads of these tables (they were written with raw SQL)."""
    for table in tables:
        prefix = f"model:{table}"
        _WRITES[prefix] = _WRITES.get(prefix, 0) + 1
        await Cache.delete_async(f"{prefix}:*")


def _cacheable(value: Any) -> bool:
    return isinstance(value, (dict, list, str, int, float, bool))


def _detached(value: Any) -> Any:
    """Returns a copy of cached rows so callers cannot mutate the shared cache.

    The memory driver stores Python objects by reference; without this, code
    like ``rows[0]["name"] = "x"`` would leak into every other request until
    the TTL expires.
    """
    if isinstance(value, list):
        return [dict(item) if isinstance(item, dict) else item for item in value]
    if isinstance(value, dict):
        return dict(value)
    return value


def _model_cache_ttl() -> int:
    """Seconds a model read stays cached; ``MODEL_CACHE_TTL=0`` turns it off."""
    value = ENV_CONFIG.get("MODEL_CACHE_TTL", 5)
    return max(0, int(5 if value is None or value == "" else value))


async def run_deduplicated(cache_key: Optional[str], fetch_coro: Callable[[], Any], prefix: str = "") -> Any:
    """Runs an async fetch with single-flight deduplication and short TTL caching.

    Cancellation-safe: if one caller disconnects, the shared task keeps running
    for the other waiters instead of leaving them blocked.
    """
    if not cache_key:
        return await fetch_coro()

    ttl = _model_cache_ttl()
    if ttl > 0:
        cached_res = await Cache.get_async(cache_key)
        if cached_res is not None:
            return _detached(cached_res)

    writes = _WRITES.get(prefix, 0)
    pending_key = f"{writes}|{cache_key}"
    existing = _PENDING_QUERIES.get(pending_key)
    if existing is not None and not existing.done():
        return _detached(await asyncio.shield(existing))

    async def _runner():
        res = await fetch_coro()
        if ttl > 0 and _cacheable(res) and _WRITES.get(prefix, 0) == writes:
            await Cache.set_async(cache_key, res, ttl=ttl)
        return res

    task = asyncio.get_running_loop().create_task(_runner())
    _PENDING_QUERIES[pending_key] = task

    def _cleanup_pending(t: asyncio.Task) -> None:
        if _PENDING_QUERIES.get(pending_key) is t:
            _PENDING_QUERIES.pop(pending_key, None)
        if not t.cancelled():
            t.exception()

    task.add_done_callback(_cleanup_pending)
    return _detached(await asyncio.shield(task))


def _escape_like(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class BaseModel(Base):
    __abstract__ = True
    _delete_logic: bool = True
    _active_field: str = "active"
    _primary_key: str = "id"
    _connection: Any = None
    # Columns that must never appear in to_dict()/JSON/session payloads.
    __private_fields__: tuple = ()
    _hooks: Dict[str, List[Callable]] = {}

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        cls._hooks = {}

    @classmethod
    def on(cls, event_name: str, callback: Optional[Callable] = None):
        """Registers a lifecycle hook on this model.

        Events: ``before_insert``, ``after_insert``, ``before_update``,
        ``after_update``, ``before_delete``, ``after_delete``.
        """
        valid = {
            "before_insert", "after_insert",
            "before_update", "after_update",
            "before_delete", "after_delete",
        }
        if event_name not in valid:
            raise ValueError(f"Unknown model hook '{event_name}'. Expected one of: {', '.join(sorted(valid))}")

        def _register(fn: Callable) -> Callable:
            cls._hooks.setdefault(event_name, []).append(fn)
            return fn

        return _register(callback) if callback is not None else _register

    @classmethod
    async def _emit_hook_async(cls, event_name: str, *args: Any) -> Any:
        hooks = cls._hooks.get(event_name)
        if not hooks:
            return args[0] if len(args) == 1 else None
        current = args[0] if args else None
        for fn in list(hooks):
            res = fn(*args) if len(args) != 1 else fn(current)
            if inspect.isawaitable(res):
                res = await res
            if res is not None and len(args) == 1:
                current = res
        return current

    @classmethod
    def _emit_hook_sync(cls, event_name: str, *args: Any) -> Any:
        hooks = cls._hooks.get(event_name)
        if not hooks:
            return args[0] if len(args) == 1 else None
        current = args[0] if args else None
        for fn in list(hooks):
            res = fn(*args) if len(args) != 1 else fn(current)
            if inspect.isawaitable(res):
                raise RuntimeError(f"Async hook '{event_name}' on {cls.__name__} cannot run in sync CRUD.")
            if res is not None and len(args) == 1:
                current = res
        return current

    @classmethod
    def get_connection(cls):
        if cls._connection is not None:
            return cls._connection
        try:
            from app.connections import connection

            return connection
        except ModuleNotFoundError:
            return default_db
        except Exception as exc:  # configuration/import errors must not silently use another DB
            Logger.error(
                "[Lila Model] Could not import app.connections; refusing to fall back to the "
                f"default database: {exc}",
                exception=exc,
            )
            raise

    def to_dict(self, exclude: Optional[set] = None) -> dict:
        """Converts only loaded columns to primitive values.

        Unloaded columns (``load_only``) are skipped instead of being returned as
        ``None`` or triggering an async lazy-load error.
        """
        exclude = set(exclude or set()) | set(getattr(type(self), "__private_fields__", ()))
        data = {}
        for col in self.__table__.columns:
            if col.name in exclude:
                continue
            if col.name in self.__dict__:
                data[col.name] = self.__dict__[col.name]
        return data

    @staticmethod
    def _write(conn):
        """Write transaction (serialized per process on SQLite when supported)."""
        writer = getattr(conn, "write_transaction", None)
        return writer() if writer is not None else conn.transaction()

    @classmethod
    def _cache_prefix(cls) -> str:
        return f"model:{cls.__tablename__}"

    @classmethod
    async def invalidate_cache_async(cls) -> None:
        prefix = cls._cache_prefix()
        _WRITES[prefix] = _WRITES.get(prefix, 0) + 1
        await Cache.delete_async(f"{prefix}:*")

    @classmethod
    def invalidate_cache(cls) -> None:
        prefix = cls._cache_prefix()
        _WRITES[prefix] = _WRITES.get(prefix, 0) + 1
        Cache.delete(f"{prefix}:*")

    @classmethod
    def _column(cls, name: str):
        """Returns the mapped column attribute or None (never methods/properties)."""
        if name not in cls.__table__.columns:
            return None
        attr = getattr(cls, name, None)
        return cls.__table__.columns[name] if attr is None else attr

    _FILTER_OPS = {
        "eq": lambda c, v: c == v,
        "ne": lambda c, v: c != v,
        "gt": lambda c, v: c > v,
        "gte": lambda c, v: c >= v,
        "lt": lambda c, v: c < v,
        "lte": lambda c, v: c <= v,
        "in": lambda c, v: c.in_(list(v)),
        "not_in": lambda c, v: c.not_in(list(v)),
        "like": lambda c, v: c.like(v),
        "ilike": lambda c, v: c.ilike(v),
        "contains": lambda c, v: c.ilike(f"%{_escape_like(v)}%", escape="\\"),
        "startswith": lambda c, v: c.ilike(f"{_escape_like(v)}%", escape="\\"),
        "endswith": lambda c, v: c.ilike(f"%{_escape_like(v)}", escape="\\"),
        "isnull": lambda c, v: c.is_(None) if v else c.is_not(None),
    }

    @classmethod
    def _filter_clauses(cls, filters: Dict[str, Any]):
        """``name="x"``, ``price__gte=10``, ``id__in=[1, 2]``, ``email__contains="@gmail"``...

        Unknown columns or operators raise ``ValueError`` (a typo must never
        turn into "return every row").
        """
        clauses = []
        unknown = []
        for key, value in filters.items():
            name, _, op = key.partition("__")
            op = op or "eq"
            col = cls._column(name)
            builder = cls._FILTER_OPS.get(op)
            if col is None or builder is None:
                unknown.append(key)
                continue
            clauses.append(builder(col, value))
        if unknown:
            raise ValueError(f"Unknown filter(s) for {cls.__name__}: {', '.join(unknown)}")
        return clauses

    @classmethod
    def searchable_columns(cls, fields: Optional[List[str]] = None):
        """Text columns used by ``search=`` (or the given ``fields``), never private ones."""
        private = set(getattr(cls, "__private_fields__", ()) or ())
        if fields:
            cols = []
            for name in fields:
                col = cls._column(name)
                if col is None or name in private:
                    raise ValueError(f"Unknown search field for {cls.__name__}: {name}")
                cols.append(col)
            return cols
        out = []
        for column in cls.__table__.columns:
            if column.name in private:
                continue
            try:
                is_text = column.type.python_type is str
            except Exception:
                is_text = False
            if is_text:
                out.append(cls._column(column.name))
        return out

    @classmethod
    def _search_clause(cls, term: Optional[str], fields: Optional[List[str]] = None):
        """``search="ana"``: OR of case-insensitive LIKEs (``%``/``_`` escaped)."""
        term = str(term or "").strip()
        if not term:
            return None
        from sqlalchemy import or_

        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        cols = cls.searchable_columns(fields)
        if not cols:
            return None
        return or_(*[col.ilike(f"%{escaped}%", escape="\\") for col in cols])

    @classmethod
    def _filter_columns(cls, filters: Dict[str, Any]):
        """Backwards-compatible equality filters as ``(column, value)`` pairs."""
        cols = []
        unknown = []
        for key, value in filters.items():
            col = cls._column(key)
            if col is None:
                unknown.append(key)
            else:
                cols.append((col, value))
        if unknown:
            raise ValueError(f"Unknown filter column(s) for {cls.__name__}: {', '.join(unknown)}")
        return cols

    @classmethod
    def _read_columns(cls, target_select: Optional[str]):
        """Table columns to read: the requested ones, or all non-private columns."""
        private = set(getattr(cls, "__private_fields__", ()) or ())
        if target_select:
            cols = cls._select_columns(target_select)
            selected = [
                cls.__table__.columns[c.key] if hasattr(c, "key") and c.key in cls.__table__.columns else c
                for c in cols if getattr(c, "key", None) not in private
            ]
            if not selected:
                raise ValueError(f"No readable columns selected for {cls.__name__} (private columns excluded).")
            return selected
        return [c for c in cls.__table__.columns if c.name not in private]

    @classmethod
    def _has_active_filter(cls, filters: Optional[Dict[str, Any]]) -> bool:
        if not filters:
            return False
        field = cls._active_field
        return any(k == field or k.startswith(f"{field}__") for k in filters)

    @classmethod
    def _read_stmt(
        cls,
        target_select=None,
        filters=None,
        order_by=None,
        desc=False,
        search=None,
        search_fields=None,
        include_deleted: bool = False,
    ):
        """Core SELECT returning plain rows: no ORM objects, no lazy loads,
        private columns never leave the database."""
        from sqlalchemy import select as sa_select

        stmt = sa_select(*cls._read_columns(target_select))
        if (
            not include_deleted
            and cls._delete_logic
            and cls._column(cls._active_field) is not None
            and not cls._has_active_filter(filters)
        ):
            stmt = stmt.where(getattr(cls, cls._active_field) == 1)
        for clause in cls._filter_clauses(filters or {}):
            stmt = stmt.where(clause)
        search_clause = cls._search_clause(search, search_fields)
        if search_clause is not None:
            stmt = stmt.where(search_clause)
        order_col = cls._column(order_by) if order_by else None
        if order_by and order_col is None:
            raise ValueError(f"Unknown order_by column for {cls.__name__}: {order_by}")
        if order_col is not None:
            stmt = stmt.order_by(order_col.desc() if desc else order_col.asc())
        return stmt

    @classmethod
    def _select_columns(cls, target_select: Optional[str]):
        if not target_select:
            return []
        names = [c.strip() for c in target_select.split(",") if c.strip()]
        cols = []
        unknown = []
        for name in names:
            col = cls._column(name)
            if col is not None:
                cols.append(col)
            else:
                unknown.append(name)
        if unknown:
            raise ValueError(f"Unknown column(s) for {cls.__name__}: {', '.join(unknown)}")
        return cols

    @classmethod
    def _update_stmt(cls, id_val: Any, payload: dict):
        """UPDATE ... WHERE pk = id, skipping soft-deleted rows.

        Soft-deleted rows can still be restored explicitly by including the
        active field in the payload (e.g. ``update_async(id, active=1)``).
        """
        pk_col = getattr(cls, cls._primary_key)
        stmt = update(cls).where(pk_col == id_val)
        if (
            cls._delete_logic
            and cls._column(cls._active_field) is not None
            and cls._active_field not in payload
        ):
            stmt = stmt.where(getattr(cls, cls._active_field) == 1)
        return stmt.values(**payload)

    # ──────────────────────────────────────────────────────────────────────────
    # Async CRUD
    # ──────────────────────────────────────────────────────────────────────────
    @classmethod
    async def get_all_async(
        cls,
        select_cols: Optional[str] = None,
        limit: int = 1000,
        offset: int = 0,
        select: Optional[str] = None,
        order_by: Optional[str] = None,
        desc: bool = False,
        search: Optional[str] = None,
        search_fields: Optional[List[str]] = None,
        **filters,
    ) -> List[Dict[str, Any]]:
        conn = cls.get_connection()
        target_select = select_cols or select
        cache_key = (
            f"{cls._cache_prefix()}:all:{target_select}:{limit}:{offset}:{order_by}:{desc}:"
            f"{tuple(sorted(filters.items()))}:{search!r}:{tuple(search_fields or ())}"
        )

        async def _fetch():
            stmt = cls._read_stmt(target_select, filters, order_by, desc, search, search_fields).offset(offset).limit(limit)
            return await conn.read_async(stmt)

        return await run_deduplicated(cache_key, _fetch, cls._cache_prefix())

    @classmethod
    async def first_async(
        cls,
        select: Optional[str] = None,
        order_by: Optional[str] = None,
        desc: bool = False,
        search: Optional[str] = None,
        search_fields: Optional[List[str]] = None,
        **filters,
    ) -> Optional[Dict[str, Any]]:
        """Returns the first matching row as a dict, or ``None``."""
        rows = await cls.get_all_async(
            select=select,
            limit=1,
            offset=0,
            order_by=order_by,
            desc=desc,
            search=search,
            search_fields=search_fields,
            **filters,
        )
        return rows[0] if rows else None

    @classmethod
    async def exists_async(cls, **filters) -> bool:
        """Returns ``True`` if at least one active row matches ``filters``."""
        conn = cls.get_connection()
        pk_col = getattr(cls, cls._primary_key)
        stmt = select(pk_col).limit(1)
        if cls._delete_logic and hasattr(cls, cls._active_field) and not cls._has_active_filter(filters):
            stmt = stmt.where(getattr(cls, cls._active_field) == 1)
        for clause in cls._filter_clauses(filters):
            stmt = stmt.where(clause)
        return bool(await conn.read_async(stmt))

    @classmethod
    async def paginate_async(
        cls,
        page: int = 1,
        per_page: int = 20,
        order_by: Optional[str] = None,
        desc: bool = False,
        select: Optional[str] = None,
        max_per_page: int = 100,
        search: Optional[str] = None,
        search_fields: Optional[List[str]] = None,
        **filters,
    ) -> Dict[str, Any]:
        """One call for list pages and APIs::

            page = await Product.paginate_async(page=2, per_page=20, order_by="name", price__gte=10)
            # {"items": [...], "page": 2, "per_page": 20, "total": 134, "pages": 7,
            #  "has_prev": True, "has_next": True, "prev_page": 1, "next_page": 3}

        Render links with ``{{ pagination(page) }}`` in Jinja.
        """
        try:
            page = max(1, int(page))
        except (TypeError, ValueError):
            page = 1
        try:
            per_page = max(1, min(int(per_page), int(max_per_page)))
        except (TypeError, ValueError):
            per_page = 20
        total = await cls.count_async(search=search, search_fields=search_fields, **filters)
        pages = max(1, -(-total // per_page))
        page = min(page, pages)
        items = await cls.get_all_async(
            select=select, limit=per_page, offset=(page - 1) * per_page,
            order_by=order_by, desc=desc, search=search, search_fields=search_fields, **filters,
        )
        return {
            "items": items,
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": pages,
            "has_prev": page > 1,
            "has_next": page < pages,
            "prev_page": page - 1 if page > 1 else None,
            "next_page": page + 1 if page < pages else None,
        }

    @classmethod
    async def cursor_paginate_async(
        cls,
        cursor: Optional[str] = None,
        limit: int = 20,
        order_by: Optional[str] = None,
        desc: bool = False,
        select: Optional[str] = None,
        max_limit: int = 100,
        search: Optional[str] = None,
        search_fields: Optional[List[str]] = None,
        **filters,
    ) -> Dict[str, Any]:
        """Keyset/cursor pagination without OFFSET drift on large tables.

        Returns ``{"items": [...], "next_cursor": str | None, "has_next": bool, "limit": int}``.
        """
        try:
            safe_limit = max(1, min(int(limit), int(max_limit)))
        except (TypeError, ValueError):
            safe_limit = 20

        order_field = order_by or cls._primary_key
        order_col = cls._column(order_field)
        if order_col is None:
            raise ValueError(f"Unknown order_by column for {cls.__name__}: {order_field}")

        cursor_val = None
        if cursor:
            try:
                padded = cursor + "=" * (-len(cursor) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
                cursor_val = decoded.get("v")
            except Exception as exc:
                raise ValueError("Invalid pagination cursor") from exc

        conn = cls.get_connection()
        stmt = cls._read_stmt(select, filters, order_field, desc, search, search_fields)
        if cursor_val is not None:
            stmt = stmt.where(order_col < cursor_val if desc else order_col > cursor_val)
        stmt = stmt.limit(safe_limit + 1)

        rows = await conn.read_async(stmt)

        has_next = len(rows) > safe_limit
        items = rows[:safe_limit]
        next_cursor = None
        if has_next and items and order_field in items[-1]:
            raw = json.dumps({"v": items[-1][order_field]}, default=str).encode("utf-8")
            next_cursor = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return {
            "items": items,
            "next_cursor": next_cursor,
            "has_next": has_next,
            "limit": safe_limit,
        }

    @classmethod
    async def get_by_id_async(
        cls,
        id_val: Any,
        select_cols: Optional[str] = None,
        select: Optional[str] = None,
        include_deleted: bool = False,
    ) -> Optional[Dict[str, Any]]:
        conn = cls.get_connection()
        target_select = select_cols or select
        cache_key = f"{cls._cache_prefix()}:id:{id_val}:{target_select}:{int(bool(include_deleted))}"

        async def _fetch():
            pk_col = getattr(cls, cls._primary_key)
            stmt = cls._read_stmt(target_select, include_deleted=include_deleted).where(pk_col == id_val).limit(1)
            rows = await conn.read_async(stmt)
            return rows[0] if rows else None

        return await run_deduplicated(cache_key, _fetch, cls._cache_prefix())

    @classmethod
    async def insert_async(cls, instance: Optional[Any] = None, **values) -> Dict[str, Any]:
        conn = cls.get_connection()
        if instance is None and cls._hooks.get("before_insert"):
            mutated = await cls._emit_hook_async("before_insert", dict(values))
            if isinstance(mutated, dict):
                values = mutated
        elif instance is not None and cls._hooks.get("before_insert"):
            await cls._emit_hook_async("before_insert", instance)
        async with cls._write(conn) as session:
            record = instance if instance is not None else cls(**values)
            session.add(record)
            await session.flush()
            data = record.to_dict()
        await cls.invalidate_cache_async()
        if cls._hooks.get("after_insert"):
            await cls._emit_hook_async("after_insert", data)
        return data

    @classmethod
    async def bulk_insert_async(cls, rows: Sequence[Dict[str, Any]]) -> int:
        """Inserts multiple rows in a single transaction and invalidates model cache."""
        items = [dict(r) for r in rows if isinstance(r, dict)]
        if not items:
            return 0
        if cls._hooks.get("before_insert"):
            processed = []
            for item in items:
                mutated = await cls._emit_hook_async("before_insert", item)
                processed.append(mutated if isinstance(mutated, dict) else item)
            items = processed
        conn = cls.get_connection()
        async with cls._write(conn) as session:
            result = await session.execute(sa_insert(cls.__table__), items)
            count = result.rowcount if result.rowcount and result.rowcount > 0 else len(items)
        await cls.invalidate_cache_async()
        if cls._hooks.get("after_insert"):
            for item in items:
                await cls._emit_hook_async("after_insert", item)
        return count

    @classmethod
    async def bulk_update_async(cls, updates: Sequence[Dict[str, Any]]) -> int:
        """Updates multiple rows in one transaction. Each dict must include the primary key."""
        pk_name = cls._primary_key
        valid_cols = set(cls.__table__.columns.keys())
        updated_count = 0
        if not updates:
            return 0
        conn = cls.get_connection()
        async with cls._write(conn) as session:
            for item in updates:
                if not isinstance(item, dict) or pk_name not in item:
                    continue
                row_id = item[pk_name]
                payload = {k: v for k, v in item.items() if k != pk_name and k in valid_cols}
                if not payload:
                    continue
                if cls._hooks.get("before_update"):
                    await cls._emit_hook_async("before_update", row_id, payload)
                res = await session.execute(cls._update_stmt(row_id, payload))
                if res.rowcount > 0:
                    updated_count += res.rowcount
                    if cls._hooks.get("after_update"):
                        await cls._emit_hook_async("after_update", row_id, payload)
        if updated_count > 0:
            await cls.invalidate_cache_async()
        return updated_count

    @classmethod
    async def update_async(
        cls, id_val: Any, values: Optional[dict] = None, **kwargs
    ) -> bool:
        payload = dict(values or {})
        payload.update(kwargs)
        return await cls._update_row_async(id_val, payload)

    @classmethod
    async def update_if_async(cls, id_val: Any, expected: dict, values: dict) -> bool:
        """Updates the row only while its columns still hold ``expected``.

        One atomic statement, for read-modify-write on data that several
        requests may change at once (single-use codes, stock, balances). On
        False, read the row again and decide.
        """
        return await cls._update_row_async(id_val, dict(values), expected)

    @classmethod
    async def _update_row_async(cls, id_val: Any, payload: dict, expected: Optional[dict] = None) -> bool:
        conn = cls.get_connection()
        if not payload:
            return False

        if cls._hooks.get("before_update"):
            await cls._emit_hook_async("before_update", id_val, payload)

        async with cls._write(conn) as session:
            stmt = cls._update_stmt(id_val, payload)
            for name, value in (expected or {}).items():
                if cls._column(name) is None:
                    raise ValueError(f"Unknown column: {name}")
                stmt = stmt.where(cls._column(name) == value)
            result = await session.execute(stmt)
            updated = result.rowcount > 0

        await cls.invalidate_cache_async()
        if updated and cls._hooks.get("after_update"):
            await cls._emit_hook_async("after_update", id_val, payload)
        return updated

    @classmethod
    async def delete_async(cls, id_val: Any) -> bool:
        conn = cls.get_connection()
        if cls._hooks.get("before_delete"):
            await cls._emit_hook_async("before_delete", id_val)
        async with cls._write(conn) as session:
            pk_col = getattr(cls, cls._primary_key)
            if cls._delete_logic and hasattr(cls, cls._active_field):
                active_col = getattr(cls, cls._active_field)
                stmt = (
                    update(cls)
                    .where(pk_col == id_val)
                    .where(active_col == 1)
                    .values({active_col: 0})
                )
            else:
                stmt = delete(cls).where(pk_col == id_val)
            result = await session.execute(stmt)
            deleted = result.rowcount > 0

        await cls.invalidate_cache_async()
        if deleted and cls._hooks.get("after_delete"):
            await cls._emit_hook_async("after_delete", id_val)
        return deleted

    @classmethod
    async def count_async(cls, search: Optional[str] = None, search_fields: Optional[List[str]] = None, **filters) -> int:
        conn = cls.get_connection()
        pk_col = getattr(cls, cls._primary_key)
        stmt = select(func.count(pk_col).label("total"))
        if cls._delete_logic and hasattr(cls, cls._active_field) and not cls._has_active_filter(filters):
            stmt = stmt.where(getattr(cls, cls._active_field) == 1)
        for clause in cls._filter_clauses(filters):
            stmt = stmt.where(clause)
        search_clause = cls._search_clause(search, search_fields)
        if search_clause is not None:
            stmt = stmt.where(search_clause)
        rows = await conn.read_async(stmt)
        return rows[0]["total"] or 0

    # ──────────────────────────────────────────────────────────────────────────
    # Sync compatibility helpers
    # ──────────────────────────────────────────────────────────────────────────
    @classmethod
    def _run_sync(cls, coro):
        conn = cls.get_connection()
        return conn.run_sync(coro)

    @classmethod
    def get_all(
        cls,
        select_cols: Optional[str] = None,
        limit: int = 1000,
        select: Optional[str] = None,
        offset: int = 0,
        order_by: Optional[str] = None,
        desc: bool = False,
        search: Optional[str] = None,
        search_fields: Optional[List[str]] = None,
        **filters,
    ) -> list:
        conn = cls.get_connection()
        target_select = select_cols or select
        if conn.is_async:
            return cls._run_sync(
                cls.get_all_async(
                    select_cols=target_select,
                    limit=limit,
                    offset=offset,
                    order_by=order_by,
                    desc=desc,
                    search=search,
                    search_fields=search_fields,
                    **filters,
                )
            )
        stmt = cls._read_stmt(target_select, filters, order_by, desc, search, search_fields).offset(offset).limit(limit)
        with conn.get_session() as session:
            result = session.execute(stmt)
            return [dict(row) for row in result.mappings().all()]

    @classmethod
    def get_by_id(cls, id_val: Any, select: Optional[str] = None, include_deleted: bool = False) -> Optional[dict]:
        conn = cls.get_connection()
        if conn.is_async:
            return cls._run_sync(cls.get_by_id_async(id_val, select=select, include_deleted=include_deleted))
        pk_col = getattr(cls, cls._primary_key)
        stmt = cls._read_stmt(select, include_deleted=include_deleted).where(pk_col == id_val).limit(1)
        with conn.get_session() as session:
            row = session.execute(stmt).mappings().first()
            return dict(row) if row else None

    @classmethod
    def insert(cls, instance: Optional[Any] = None, **values) -> dict:
        conn = cls.get_connection()
        if conn.is_async:
            return cls._run_sync(cls.insert_async(instance, **values))
        if instance is None and cls._hooks.get("before_insert"):
            mutated = cls._emit_hook_sync("before_insert", dict(values))
            if isinstance(mutated, dict):
                values = mutated
        elif instance is not None and cls._hooks.get("before_insert"):
            cls._emit_hook_sync("before_insert", instance)
        with conn.transaction_sync() as session:
            record = instance if instance is not None else cls(**values)
            session.add(record)
            session.flush()
            data = record.to_dict()
        cls.invalidate_cache()
        if cls._hooks.get("after_insert"):
            cls._emit_hook_sync("after_insert", data)
        return data

    @classmethod
    def update(cls, id_val: Any, values: Optional[dict] = None, **kwargs) -> bool:
        conn = cls.get_connection()
        if conn.is_async:
            return cls._run_sync(cls.update_async(id_val, values, **kwargs))
        payload = dict(values or {})
        payload.update(kwargs)
        if not payload:
            return False
        if cls._hooks.get("before_update"):
            cls._emit_hook_sync("before_update", id_val, payload)
        with conn.transaction_sync() as session:
            stmt = cls._update_stmt(id_val, payload)
            res = session.execute(stmt)
            ok = res.rowcount > 0
        cls.invalidate_cache()
        if ok and cls._hooks.get("after_update"):
            cls._emit_hook_sync("after_update", id_val, payload)
        return ok

    @classmethod
    def delete(cls, id_val: Any) -> bool:
        conn = cls.get_connection()
        if conn.is_async:
            return cls._run_sync(cls.delete_async(id_val))
        if cls._hooks.get("before_delete"):
            cls._emit_hook_sync("before_delete", id_val)
        with conn.transaction_sync() as session:
            pk_col = getattr(cls, cls._primary_key)
            if cls._delete_logic and hasattr(cls, cls._active_field):
                active_col = getattr(cls, cls._active_field)
                stmt = (
                    update(cls)
                    .where(pk_col == id_val)
                    .where(active_col == 1)
                    .values({active_col: 0})
                )
            else:
                stmt = delete(cls).where(pk_col == id_val)
            res = session.execute(stmt)
            ok = res.rowcount > 0
        cls.invalidate_cache()
        if ok and cls._hooks.get("after_delete"):
            cls._emit_hook_sync("after_delete", id_val)
        return ok
