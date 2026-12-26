"""Fast SQLite reads for async code (used by ``Database.read_async``).

``aiosqlite`` runs every connection in its own thread, and each query crosses
threads several times. Under concurrency those threads fight the event loop for
the GIL: 30 simultaneous reads were ~8x slower on 4 cores than on 1. A typical
indexed read takes far less than one of those hops, so it runs here directly in
the event loop thread.

What keeps the event loop safe:

- Every read has a time budget (``DB_INLINE_READ_MS``). SQLite aborts it when
  the budget is spent and the caller repeats it through ``aiosqlite``, in a
  thread. That statement then goes straight to the thread for a while.
- The connections are read-only (``query_only``) and never wait for a lock.
- Any error returns ``None``: the caller repeats the read on the regular
  engine, which raises the real error or has the functions the app registered.
"""

import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from sqlalchemy import create_engine, event

_PROGRESS_STEPS = 2000  # SQLite instructions between two looks at the clock
_SLOW_SECONDS = 60.0  # how long a slow statement skips the inline attempt
_SLOW_MAX = 256


class _SlowStatement(Exception):
    """The statement spent its budget recently: do not try it inline."""


class InlineReader:
    def __init__(self, path: str, budget_ms: float):
        self.budget = budget_ms / 1000.0
        self._slow: "OrderedDict[str, float]" = OrderedDict()
        # Reads never overlap inside a thread: one pooled connection is enough,
        # the overflow only serves other threads (tests, desktop, sync code).
        self.engine = create_engine(
            f"sqlite:///{path}",
            connect_args={"timeout": 0, "check_same_thread": False},
            isolation_level="AUTOCOMMIT",  # no BEGIN: a read never pins the WAL
            pool_size=1,
            max_overflow=8,
            pool_reset_on_return=None,  # nothing to roll back
        )

        @event.listens_for(self.engine, "connect")
        def _setup(dbapi_connection, record):
            for pragma in ("busy_timeout=0", "cache_size=-4000", "temp_store=MEMORY",
                           "mmap_size=67108864", "query_only=ON"):
                dbapi_connection.execute(f"PRAGMA {pragma}")

        @event.listens_for(self.engine, "before_cursor_execute")
        def _skip_slow(conn, cursor, statement, parameters, context, executemany):
            until = self._slow.get(statement)
            if until is not None:
                if time.monotonic() < until:
                    raise _SlowStatement()
                self._slow.pop(statement, None)

    def _remember_slow(self, statement: Optional[str]) -> None:
        if not statement:
            return
        self._slow[statement] = time.monotonic() + _SLOW_SECONDS
        self._slow.move_to_end(statement)
        while len(self._slow) > _SLOW_MAX:
            self._slow.popitem(last=False)

    def fetch(
        self, stmt: Any, params: Optional[dict] = None, first: bool = False
    ) -> Optional[List[Dict[str, Any]]]:
        """Rows as dicts, or ``None`` when the caller must use the async engine."""
        expired = False
        deadline = time.perf_counter() + self.budget

        def _tick() -> int:
            nonlocal expired
            expired = time.perf_counter() > deadline
            return 1 if expired else 0

        try:
            with self.engine.connect() as conn:
                raw = conn.connection.driver_connection
                raw.set_progress_handler(_tick, _PROGRESS_STEPS)
                try:
                    result = conn.execute(stmt, params) if params else conn.execute(stmt)
                    if not result.returns_rows:
                        return None
                    if first:
                        row = result.mappings().first()
                        return [dict(row)] if row is not None else []
                    return [dict(row) for row in result.mappings().all()]
                finally:
                    raw.set_progress_handler(None, 0)
        except Exception as exc:
            if expired:
                self._remember_slow(getattr(exc, "statement", None))
            return None

    def close(self) -> None:
        self.engine.dispose()
