"""Lila Framework v2.0.x Database Engine.

SQLAlchemy 2.0 async/sync with SQLite WAL mode by default, safe driver
validation, transactions, raw queries and a lightweight schema sync that adds
missing columns (``lila migrate`` no longer reports success while the app is
one column behind).
"""

import os
import re
import asyncio
import weakref
from functools import lru_cache
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Union
from contextlib import contextmanager, asynccontextmanager

from sqlalchemy import create_engine, MetaData, text, event, inspect as sa_inspect
from sqlalchemy.engine import URL
from sqlalchemy.schema import CreateColumn
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Session
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

from lila.core.config import ConfigLoader, ENV_CONFIG, get_data_path
from lila.core.logger import Logger


_WRITE_SQL = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER|TRUNCATE|VACUUM|ATTACH|DETACH|PRAGMA)\b"
    r"|^\s*WITH\b[\s\S]*?\b(?:INSERT|UPDATE|DELETE|REPLACE)\b",
    re.IGNORECASE,
)


_WRITTEN_TABLE = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+|IGNORE\s+)?INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)"
    r"\s+(?:ONLY\s+)?[\"`\[]?(\w+)",
    re.IGNORECASE,
)
_INSERT_SQL = re.compile(r"^\s*(?:INSERT|REPLACE)\b", re.IGNORECASE)
# Quoted text, comments and ``?`` placeholders of a statement.
_SQL_TOKENS = re.compile(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`[^`]*`|--[^\n]*|/\*[\s\S]*?\*/|\?)")

SqlParams = Union[Sequence[Any], Dict[str, Any], None]


@lru_cache(maxsize=512)
def _named_sql(sql: str) -> Any:
    """``text()`` of a statement with ``:name`` parameters."""
    return text(sql)


@lru_cache(maxsize=512)
def _positional_sql(sql: str) -> tuple:
    """``(text(), count)`` of a statement with ``?``; quoted text is left alone."""
    count = 0
    parts = []
    for token in _SQL_TOKENS.split(sql):
        if token == "?":
            parts.append(f":p{count}")
            count += 1
        else:
            parts.append(token.replace(":", "\\:"))
    return text("".join(parts)), count


def _bind(sql: str, params: SqlParams) -> tuple:
    """``(statement, values)`` for SQLAlchemy from ``?`` + list or ``:name`` + dict."""
    if not isinstance(sql, str):  # a select()/insert() of SQLAlchemy
        return sql, params or None
    if params is None or isinstance(params, dict):
        return _named_sql(sql), params or None
    if isinstance(params, (str, bytes)) or not isinstance(params, (list, tuple)):
        raise TypeError("SQL parameters go in a list (?) or a dict (:name)")
    statement, count = _positional_sql(sql)
    if params and all(isinstance(row, (list, tuple)) for row in params):  # many rows
        rows = params
    elif params and all(isinstance(row, dict) for row in params):
        return _named_sql(sql), list(params)
    else:
        rows = [params]
    for row in rows:
        if len(row) != count:
            raise ValueError(f"the SQL has {count} '?' but got {len(row)} values")
    values = [{f"p{i}": value for i, value in enumerate(row)} for row in rows]
    return statement, (values if rows is params else values[0]) or None


class Written(NamedTuple):
    """What ``run()`` did: ``id`` of the inserted row and ``count`` of rows changed."""

    id: Any
    count: int


def _written(result: Any, sql: Any) -> Written:
    if result.returns_rows:  # INSERT ... RETURNING id
        rows = result.fetchall()
        return Written(rows[0][0] if rows else None, len(rows))
    count = max(0, int(result.rowcount or 0))
    new_id = None
    if count == 1:
        try:
            if not isinstance(sql, str):
                new_id = result.inserted_primary_key[0]
            elif _INSERT_SQL.match(sql):
                new_id = result.lastrowid
        except Exception:  # not an insert, or a driver without it (PostgreSQL): use RETURNING
            pass
    return Written(new_id or None, count)


class DatabaseSession(AsyncSession):
    """Session of ``transaction()``: also reads and writes plain SQL."""

    async def all(self, sql: Any, params: SqlParams = None) -> List[Dict[str, Any]]:
        statement, values = _bind(sql, params)
        return [dict(row) for row in (await self.execute(statement, values)).mappings().all()]

    async def one(self, sql: Any, params: SqlParams = None) -> Optional[Dict[str, Any]]:
        statement, values = _bind(sql, params)
        row = (await self.execute(statement, values)).mappings().first()
        return dict(row) if row is not None else None

    async def run(self, sql: Any, params: SqlParams = None) -> Written:
        statement, values = _bind(sql, params)
        written = _written(await self.execute(statement, values), sql)
        if isinstance(sql, str):
            self.info.setdefault("lila_tables", set()).update(_WRITTEN_TABLE.findall(sql))
        return written


# Every Database of this process, so the server can close them before a fork.
_DATABASES: "weakref.WeakSet" = weakref.WeakSet()


class Base(DeclarativeBase):
    pass


def _scalar_default(column) -> Any:
    default = getattr(column, "default", None)
    if default is None:
        return None
    value = getattr(default, "arg", None)
    if callable(value):
        return None
    return value


def _column_ddl(column, dialect) -> Optional[str]:
    """Compiles an ALTER TABLE ADD COLUMN definition, including scalar defaults."""
    default_value = _scalar_default(column)
    try:
        sql = str(CreateColumn(column).compile(dialect=dialect))
    except Exception:
        return None
    if "DEFAULT" not in sql.upper() and default_value is not None:
        if isinstance(default_value, bool):
            dialect_name = getattr(dialect, "name", "").lower()
            if dialect_name in ("postgresql", "postgres"):
                literal = "TRUE" if default_value else "FALSE"
            else:
                literal = "1" if default_value else "0"
        elif isinstance(default_value, (int, float)):
            literal = str(default_value)
        elif isinstance(default_value, str):
            literal = "'" + default_value.replace("'", "''") + "'"
        else:
            literal = None
        if literal is not None:
            sql += f" DEFAULT {literal}"
    return sql


class Database:
    def __init__(self, config: Optional[dict] = None) -> None:
        self._explicit_config = config is not None
        if config is None:
            # Resolved lazily in connect() so App()/ConfigLoader can load .env first.
            config = {"type": "sqlite", "database": "lila", "is_async": True}
        self.config = config
        self.type = str(config.get("type", "sqlite")).lower().strip()
        self.is_async = bool(config.get("is_async", True))
        self.metadata = MetaData()
        self.tables: list = []
        self.engine = None
        self.SessionLocal = None
        self._connected: bool = False
        self._sync_loop = None
        self._write_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._reader = None
        self._reader_engine = None
        _DATABASES.add(self)

    def _resolve_default_config(self) -> None:
        if self._explicit_config:
            return
        db_type = str(ENV_CONFIG.get("DB_TYPE", "sqlite")).lower().strip()
        self.type = db_type
        self.config = {
            "type": db_type,
            "database": ENV_CONFIG.get("DB_NAME", ENV_CONFIG.get("DB_DATABASE", "lila")),
            "is_async": True,
        }
        self.is_async = True

    @classmethod
    def from_env(cls, **overrides: Any) -> "Database":
        """Connected database from the ``DB_*`` variables of ``.env`` (SQLite by default).

        ``overrides`` win over ``.env``: ``Database.from_env(database="reports")``.
        """
        ConfigLoader.load()
        kind = str(overrides.get("type") or ENV_CONFIG.get("DB_TYPE", "sqlite") or "sqlite").lower().strip()
        config: Dict[str, Any] = {
            "type": kind,
            "database": ENV_CONFIG.get("DB_NAME", ENV_CONFIG.get("DB_DATABASE", "lila")) or "lila",
            "is_async": True,
        }
        database = cls(config={**config, **overrides})  # host, user... are read from DB_* on connect
        database.connect()
        return database

    def run_sync(self, coro):
        """Runs an async DB coroutine from sync code on a persistent loop.

        The loop is reused because asyncio DB drivers bind pooled connections to
        the loop that created them. Calling ``asyncio.run`` repeatedly would
        leave the pool pointing at closed loops.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Use the *_async variants inside an event loop.")

        if self._sync_loop is None or self._sync_loop.is_closed():
            self._sync_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._sync_loop)
        return self._sync_loop.run_until_complete(coro)

    # --------------------------------------------------------------------------
    # Connection management
    # --------------------------------------------------------------------------
    def connect(self) -> bool:
        """Establish the database engine and session maker."""
        if self._connected and self.engine is not None:
            return True

        self._resolve_default_config()

        if self.type in ("mysql", "mariadb"):
            self._connect_mysql()
        elif self.type in ("postgresql", "postgres", "psgr"):
            self._connect_postgres()
        else:
            self._connect_sqlite()

        try:
            from lila.core import telemetry

            telemetry.register_engine(self.engine)  # SQL spans once telemetry is enabled
        except Exception:
            pass
        self._connected = True
        return True

    def _connect_sqlite(self) -> None:
        raw_db_name = str(self.config.get("database") or "lila")
        if raw_db_name.endswith((".sqlite", ".sqlite3", ".db")):
            db_filename = raw_db_name
        else:
            db_filename = f"{raw_db_name}.sqlite"

        db_path = get_data_path(db_filename).replace("\\", "/")
        try:
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        except Exception:
            pass

        connect_args = {"timeout": 30}
        pool_kwargs = {}
        if self.is_async:
            url = f"sqlite+aiosqlite:///{db_path}"
            self.engine = create_async_engine(
                url,
                connect_args=connect_args,
                # No pre-ping: a local file never drops the connection, and the
                # ping costs one more thread round trip per transaction.
                pool_size=int(self.config.get("pool_size", 5)),
                max_overflow=int(self.config.get("max_overflow", 10)),
            )
            self.SessionLocal = async_sessionmaker(
                bind=self.engine,
                class_=DatabaseSession,
                autoflush=False,
                expire_on_commit=False,
            )
            target_engine = self.engine.sync_engine
        else:
            url = f"sqlite:///{db_path}"
            self.engine = create_engine(
                url,
                connect_args=connect_args,
                pool_pre_ping=True,
                **pool_kwargs,
            )
            self.SessionLocal = sessionmaker(
                bind=self.engine,
                autoflush=False,
            )
            target_engine = self.engine

        @event.listens_for(target_engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, connection_record):
            try:
                cursor = dbapi_connection.cursor()
                pragmas = (
                    "PRAGMA journal_mode=WAL;",
                    "PRAGMA synchronous=NORMAL;",
                    "PRAGMA busy_timeout=30000;",
                    "PRAGMA cache_size=-4000;",
                    "PRAGMA foreign_keys=ON;",
                    "PRAGMA temp_store=MEMORY;",
                    "PRAGMA mmap_size=67108864;",
                    "PRAGMA journal_size_limit=67108864;",
                    "PRAGMA wal_autocheckpoint=1000;",
                )
                for statement in pragmas:
                    try:
                        cursor.execute(statement)
                    except Exception:
                        pass
                cursor.close()
            except Exception:
                pass

    def _build_url(self, drivername: str, default_user: str, default_port: int) -> URL:
        user = self.config.get("user") or ENV_CONFIG.get("DB_USER", default_user)
        password = self.config.get("password") or ENV_CONFIG.get("DB_PASSWORD", "")
        host = self.config.get("host") or ENV_CONFIG.get("DB_HOST", "127.0.0.1")
        raw_port = self.config.get("port") or ENV_CONFIG.get("DB_PORT", 0)
        try:
            port = int(raw_port) or default_port
        except (TypeError, ValueError):
            port = default_port
        database = self.config.get("database") or ENV_CONFIG.get(
            "DB_NAME", ENV_CONFIG.get("DB_DATABASE", "lila")
        )
        return URL.create(
            drivername=drivername,
            username=str(user) if user else None,
            password=str(password) if password else None,
            host=str(host),
            port=port,
            database=str(database),
        )

    def _connect_mysql(self) -> None:
        if self.is_async:
            try:
                import aiomysql  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "[Lila Database] Package 'aiomysql' is required for async MySQL.\n"
                    "Install it using: pip install \"lila-framework[mysql]\""
                )
            url = self._build_url("mysql+aiomysql", "root", 3306)
            self.engine = create_async_engine(
                url,
                pool_size=int(self.config.get("pool_size", 10)),
                max_overflow=int(self.config.get("max_overflow", 20)),
                pool_recycle=int(self.config.get("pool_recycle", 1800)),
                pool_pre_ping=True,
            )
            self.SessionLocal = async_sessionmaker(
                bind=self.engine,
                class_=DatabaseSession,
                autoflush=False,
                expire_on_commit=False,
            )
        else:
            try:
                import pymysql  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "[Lila Database] Package 'pymysql' is required for sync MySQL.\n"
                    "Install it using: pip install \"lila-framework[mysql]\""
                )
            url = self._build_url("mysql+pymysql", "root", 3306)
            self.engine = create_engine(
                url,
                pool_size=int(self.config.get("pool_size", 10)),
                max_overflow=int(self.config.get("max_overflow", 20)),
                pool_recycle=int(self.config.get("pool_recycle", 1800)),
                pool_pre_ping=True,
            )
            self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False)

    def _connect_postgres(self) -> None:
        if self.is_async:
            try:
                import asyncpg  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "[Lila Database] Package 'asyncpg' is required for async PostgreSQL.\n"
                    "Install it using: pip install \"lila-framework[postgres]\""
                )
            url = self._build_url("postgresql+asyncpg", "postgres", 5432)
            self.engine = create_async_engine(
                url,
                pool_size=int(self.config.get("pool_size", 10)),
                max_overflow=int(self.config.get("max_overflow", 20)),
                pool_pre_ping=True,
            )
            self.SessionLocal = async_sessionmaker(
                bind=self.engine,
                class_=DatabaseSession,
                autoflush=False,
                expire_on_commit=False,
            )
        else:
            try:
                import psycopg  # noqa: F401
            except ImportError:
                raise RuntimeError(
                    "[Lila Database] Package 'psycopg' is required for sync PostgreSQL.\n"
                    "Install it using: pip install \"lila-framework[postgres]\""
                )
            url = self._build_url("postgresql+psycopg", "postgres", 5432)
            self.engine = create_engine(
                url,
                pool_size=int(self.config.get("pool_size", 10)),
                max_overflow=int(self.config.get("max_overflow", 20)),
                pool_pre_ping=True,
            )
            self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False)

    def get_session(self) -> Union[Session, AsyncSession]:
        if not self._connected or self.SessionLocal is None:
            self.connect()
        return self.SessionLocal()

    # --------------------------------------------------------------------------
    # Reads
    # --------------------------------------------------------------------------
    def _inline_reader(self):
        """Reader for short SQLite reads, or ``None`` when it does not apply."""
        if self.type != "sqlite" or not self.is_async or self.engine is None:
            return None
        if self._reader_engine is self.engine:
            return self._reader
        self._close_reader()
        engine = self.engine
        self._reader_engine = engine
        path = engine.url.database
        budget = float(ENV_CONFIG.get("DB_INLINE_READ_MS", 15) or 0)
        if budget <= 0 or not path or path == ":memory:" or path.startswith("file:"):
            return None
        from lila.core.sqlite_reads import InlineReader

        reader = self._reader = InlineReader(path, budget)
        try:
            from lila.core import telemetry

            telemetry.register_engine(reader.engine)
        except Exception:
            pass

        # ``engine.dispose()`` must release the file too (Windows locks it).
        @event.listens_for(engine.sync_engine, "engine_disposed")
        def _dispose(_engine):
            reader.close()

        return reader

    def _close_reader(self) -> None:
        reader, self._reader, self._reader_engine = self._reader, None, None
        if reader is not None:
            reader.close()

    async def all(self, sql: Any, params: SqlParams = None) -> List[Dict[str, Any]]:
        """Rows of a SELECT as dicts::

            rows = await db.all("SELECT * FROM products WHERE price > ?", [10])
            rows = await db.all("SELECT * FROM products WHERE price > :min", {"min": 10})
        """
        statement, values = _bind(sql, params)
        return await self.read_async(statement, values)

    async def one(self, sql: Any, params: SqlParams = None) -> Optional[Dict[str, Any]]:
        """First row of a SELECT as a dict, or ``None``."""
        statement, values = _bind(sql, params)
        rows = await self.read_async(statement, values, _first=True)
        return rows[0] if rows else None

    async def run(self, sql: Any, params: SqlParams = None) -> Written:
        """INSERT/UPDATE/DELETE in its own transaction. Returns ``id`` and ``count``::

            new = await db.run("INSERT INTO products (name) VALUES (?)", ["Tea"])
            new.id

        A list of lists writes many rows. For several statements that must
        succeed together use ``async with db.write_transaction() as tx`` and
        ``tx.run(...)``, ``tx.one(...)``, ``tx.all(...)``.
        """
        async with self.write_transaction() as session:
            return await session.run(sql, params)

    async def _forget_cached(self, tables: Any) -> None:
        """Raw SQL changed these tables: the models must not serve old rows."""
        from lila.core.base_model import invalidate_tables_async

        await invalidate_tables_async(tables)

    async def read_async(self, stmt: Any, params: Optional[dict] = None, *, _first: bool = False
    ) -> List[Dict[str, Any]]:
        """Runs a SELECT (SQLAlchemy Core/ORM columns or ``text()``) and returns dicts.

        The fastest way to read: on SQLite short queries run without changing
        threads, long ones move to a thread by themselves. It sees committed
        data only; inside a transaction read with its own ``session``.
        """
        if not self._connected or self.engine is None:
            self.connect()
        reader = self._inline_reader()
        if reader is not None:
            rows = reader.fetch(stmt, params, first=_first)
            if rows is not None:
                return rows
        async with self.engine.connect() as conn:
            found = (await conn.execute(stmt, params or {})).mappings()
            if _first:
                row = found.first()
                return [dict(row)] if row is not None else []
            return [dict(row) for row in found.all()]

    # --------------------------------------------------------------------------
    # Transactions
    # --------------------------------------------------------------------------
    @asynccontextmanager
    async def transaction(self):
        """Async context manager managing commit/rollback lifecycle."""
        session = self.get_session()
        if not isinstance(session, AsyncSession):
            raise RuntimeError("transaction() requires an async database; use transaction_sync().")
        try:
            yield session
            await session.commit()
        except Exception as exc:
            await session.rollback()
            raise exc
        else:
            if session.info.get("lila_tables"):
                await self._forget_cached(session.info["lila_tables"])
        finally:
            await session.close()

    @asynccontextmanager
    async def write_transaction(self):
        """Transaction for writes. On SQLite, writes of this process are queued
        behind an asyncio lock (SQLite has a single writer): no "database is
        locked" retries under bursts, while reads stay concurrent (WAL)."""
        if not self._connected:
            self.connect()
        if self.type != "sqlite":
            async with self.transaction() as session:
                yield session
            return
        loop = asyncio.get_running_loop()
        lock = self._write_locks.get(loop)
        if lock is None:
            lock = self._write_locks[loop] = asyncio.Lock()
        async with lock:
            async with self.transaction() as session:
                yield session

    @contextmanager
    def transaction_sync(self):
        """Sync context manager managing commit/rollback lifecycle."""
        session = self.get_session()
        if isinstance(session, AsyncSession):
            raise RuntimeError("transaction_sync() cannot be used with an async database; use transaction().")
        try:
            yield session
            session.commit()
        except Exception as exc:
            session.rollback()
            raise exc
        finally:
            session.close()

    # --------------------------------------------------------------------------
    # Migrations / schema sync
    # --------------------------------------------------------------------------
    async def migrate_async(self, use_base: bool = True, add_columns: bool = True) -> Dict[str, Any]:
        """Creates missing tables and (by default) adds missing columns."""
        if not self._connected or self.engine is None:
            self.connect()
        metadata = Base.metadata if use_base else self.metadata
        async with self.engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            report = {"tables": sorted(metadata.tables.keys()), "added_columns": []}
            if add_columns:
                report["added_columns"] = await self._sync_columns_async(conn, metadata)
        return report

    async def _sync_columns_async(self, conn, metadata) -> List[str]:
        added: List[str] = []

        def _collect(sync_conn):
            inspector = sa_inspect(sync_conn)
            existing_tables = set(inspector.get_table_names())
            dialect = sync_conn.dialect
            pending = []
            for table in metadata.sorted_tables:
                if table.name not in existing_tables:
                    continue
                existing_cols = {col["name"] for col in inspector.get_columns(table.name)}
                for column in table.columns:
                    if column.name in existing_cols:
                        continue
                    if column.primary_key:
                        continue
                    # SQLite/MySQL cannot add NOT NULL columns without a scalar default.
                    if (
                        not column.nullable
                        and column.server_default is None
                        and _scalar_default(column) is None
                    ):
                        pending.append((table, column, "skipped_not_null"))
                        continue
                    pending.append((table, column, None))
            return pending, dialect

        pending, dialect = await conn.run_sync(_collect)
        preparer = dialect.identifier_preparer
        for table, column, skip_reason in pending:
            if skip_reason:
                Logger.warning(
                    f"[Lila migrate] Skipped non-null column '{table.name}.{column.name}' "
                    "without a default; add it manually or provide a server_default."
                )
                continue
            try:
                column_sql = _column_ddl(column, dialect)
                if not column_sql:
                    continue
                table_sql = preparer.quote(table.name)
                await conn.execute(text(f"ALTER TABLE {table_sql} ADD COLUMN {column_sql}"))
                added.append(f"{table.name}.{column.name}")
            except Exception as exc:
                Logger.error(f"[Lila migrate] Could not add column {table.name}.{column.name}: {exc}")
        return added

    def migrate(self, use_base: bool = True) -> None:
        """Synchronous migration helper (safe to call outside a running loop)."""
        if not self._connected or self.engine is None:
            self.connect()

        if self.is_async:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self.run_sync(self.migrate_async(use_base))
                return
            raise RuntimeError(
                "migrate() cannot run inside an active event loop. Use 'await db.migrate_async()'."
            )

        metadata = Base.metadata if use_base else self.metadata
        metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            # Best effort for sync engines: reuse the same inspection logic.
            inspector = sa_inspect(conn)
            dialect = conn.dialect
            existing_tables = set(inspector.get_table_names())
            preparer = dialect.identifier_preparer
            for table in metadata.sorted_tables:
                if table.name not in existing_tables:
                    continue
                existing_cols = {col["name"] for col in inspector.get_columns(table.name)}
                for column in table.columns:
                    if column.name in existing_cols or column.primary_key:
                        continue
                    if (
                        not column.nullable
                        and column.server_default is None
                        and _scalar_default(column) is None
                    ):
                        continue
                    try:
                        column_sql = _column_ddl(column, dialect)
                        if not column_sql:
                            continue
                        conn.execute(text(f"ALTER TABLE {preparer.quote(table.name)} ADD COLUMN {column_sql}"))
                    except Exception as exc:
                        Logger.error(f"[Lila migrate] Could not add {table.name}.{column.name}: {exc}")

    async def drop_all_async(self, use_base: bool = True) -> None:
        if not self._connected or self.engine is None:
            self.connect()
        metadata = Base.metadata if use_base else self.metadata
        async with self.engine.begin() as conn:
            await conn.run_sync(metadata.drop_all)

    def drop_all(self, use_base: bool = True) -> None:
        if not self._connected or self.engine is None:
            self.connect()
        metadata = Base.metadata if use_base else self.metadata
        if self.is_async:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self.run_sync(self.drop_all_async(use_base))
                return
            raise RuntimeError("drop_all() cannot run inside an active event loop. Use 'await db.drop_all_async()'.")
        metadata.drop_all(self.engine)

    # --------------------------------------------------------------------------
    # Raw queries
    # --------------------------------------------------------------------------
    async def query_async(
        self,
        query: str,
        params: Optional[dict] = None,
        return_rows: bool = False,
        return_row: bool = False,
    ) -> Any:
        """Execute raw SQL asynchronously. Returns rows as dicts when requested."""
        if not self._connected:
            self.connect()
        is_write = bool(_WRITE_SQL.match(query))
        if is_write and self.type == "sqlite" and self.is_async:
            async with self.write_transaction() as session:
                result = await session.execute(text(query), params or {})
                rows = result.fetchall() if (return_rows and getattr(result, "returns_rows", False)) else None
                row = result.fetchone() if (return_row and getattr(result, "returns_rows", False)) else None
                if return_rows:
                    return [dict(getattr(r, "_mapping", {})) for r in (rows or [])]
                if return_row:
                    return dict(getattr(row, "_mapping", {})) if row else None
                return result

        if not is_write and (return_rows or return_row):
            reader = self._inline_reader()
            found = reader.fetch(text(query), params) if reader is not None else None
            if found is not None:
                return found if return_rows else (found[0] if found else None)

        async with self.engine.connect() as conn:
            result = await conn.execute(text(query), params or {})
            rows = None
            row = None
            if return_rows and getattr(result, "returns_rows", False):
                rows = result.fetchall()
            elif return_row and getattr(result, "returns_rows", False):
                row = result.fetchone()
            if is_write or not getattr(result, "returns_rows", False):
                await conn.commit()
            if return_rows:
                return [dict(getattr(r, "_mapping", {})) for r in (rows or [])]
            if return_row:
                return dict(getattr(row, "_mapping", {})) if row else None
            return result

    def query(
        self,
        query: str,
        params: Optional[dict] = None,
        return_rows: bool = False,
        return_row: bool = False,
    ) -> Any:
        """Execute raw SQL synchronously."""
        if not self._connected:
            self.connect()
        if self.is_async:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return self.run_sync(
                    self.query_async(query, params, return_rows=return_rows, return_row=return_row)
                )
            raise RuntimeError("Use query_async() inside a running event loop.")

        is_write = bool(_WRITE_SQL.match(query))
        with self.engine.connect() as conn:
            result = conn.execute(text(query), params or {})
            rows = result.fetchall() if (return_rows and getattr(result, "returns_rows", False)) else None
            row = result.fetchone() if (return_row and getattr(result, "returns_rows", False)) else None
            if is_write or not getattr(result, "returns_rows", False):
                conn.commit()
            if return_rows:
                return [dict(getattr(r, "_mapping", {})) for r in (rows or [])]
            if return_row:
                return dict(getattr(row, "_mapping", {})) if row else None
            return result

    async def close_async(self) -> None:
        """Closes connections and disposes async/sync engines."""
        try:
            if self.engine is not None and self.type == "sqlite" and self.is_async and self._connected:
                # Refresh the query planner statistics (cheap, recommended on close).
                try:
                    from sqlalchemy import text as sa_text

                    async with self.engine.connect() as conn:
                        await conn.execute(sa_text("PRAGMA optimize"))
                except Exception:
                    pass
            if self.engine is not None:
                if self.is_async:
                    await self.engine.dispose()
                elif hasattr(self.engine, "dispose"):
                    self.engine.dispose()
        finally:
            self._close_reader()
            self._connected = False
            self.SessionLocal = None
            if self._sync_loop is not None and not self._sync_loop.is_closed():
                try:
                    self._sync_loop.close()
                except Exception:
                    pass
                self._sync_loop = None


# Default database instance (lazy: no connection is opened until used).
db = Database()
