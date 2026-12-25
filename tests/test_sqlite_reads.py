"""Inline SQLite reads: same results as the async engine, never blocking."""

import asyncio
import datetime
import os
import sqlite3
import time
import unittest

os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")

from sqlalchemy import Column, DateTime, Integer, String, event, func, select, text

from lila.core.base_model import BaseModel
from lila.core.database import Database
from lila.testing import override_env, temp_database

SLOW = (
    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000000) "
    "SELECT count(*) AS total FROM n"
)


class ReadItem(BaseModel):
    __tablename__ = "read_items"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), nullable=False)
    created = Column(DateTime, nullable=True)
    active = Column(Integer, nullable=False, default=1)


class InlineReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_reads_keep_types_and_see_writes_at_once(self):
        when = datetime.datetime(2026, 1, 2, 3, 4, 5)
        async with temp_database(ReadItem) as db:
            row = await ReadItem.insert_async(name="a", created=when)
            self.assertEqual((await ReadItem.get_by_id_async(row["id"]))["created"], when)
            self.assertIsNotNone(db._reader)  # the fast path really ran
            self.assertEqual(await ReadItem.count_async(), 1)
            self.assertTrue(await ReadItem.exists_async(name="a"))
            await ReadItem.update_async(row["id"], name="b")
            self.assertEqual((await ReadItem.get_by_id_async(row["id"]))["name"], "b")
            await ReadItem.delete_async(row["id"])
            self.assertEqual(await ReadItem.count_async(), 0)
            self.assertEqual(await ReadItem.count_async(active=0), 1)
            self.assertIsNone(await ReadItem.get_by_id_async(999))

    async def test_long_query_leaves_the_event_loop_free(self):
        async with temp_database(ReadItem) as db:
            worst = 0.0
            stop = False

            async def heartbeat():
                nonlocal worst
                while not stop:
                    start = time.perf_counter()
                    await asyncio.sleep(0.005)
                    worst = max(worst, time.perf_counter() - start - 0.005)

            beat = asyncio.create_task(heartbeat())
            start = time.perf_counter()
            rows = await db.query_async(SLOW, return_rows=True)
            took = time.perf_counter() - start
            stop = True
            await beat
            self.assertEqual(rows, [{"total": 3000000}])
            self.assertLess(worst, max(0.12, took / 2))
            self.assertIn(SLOW, db._reader._slow)  # the next one skips the attempt

    async def test_functions_registered_by_the_app_still_work(self):
        async with temp_database(ReadItem) as db:
            await db.engine.dispose()

            @event.listens_for(db.engine.sync_engine, "connect")
            def _functions(conn, record):
                conn.create_function("shout", 1, lambda value: value.upper() + "!")

            row = await db.query_async("SELECT shout('hi') AS x", return_row=True)
            self.assertEqual(row, {"x": "HI!"})

    async def test_real_errors_are_raised(self):
        async with temp_database(ReadItem) as db:
            with self.assertRaises(Exception) as caught:
                await db.query_async("SELECT * FROM missing_table", return_rows=True)
            self.assertIn("missing_table", str(caught.exception))

    async def test_reader_cannot_write(self):
        async with temp_database(ReadItem) as db:
            await ReadItem.count_async()
            self.assertIsNone(db._reader.fetch(text("INSERT INTO read_items (name, active) VALUES ('x', 1) RETURNING id")))
            self.assertEqual(await ReadItem.count_async(), 0)

    async def test_locked_database_waits_in_a_thread(self):
        async with temp_database(ReadItem) as db:
            await ReadItem.insert_async(name="a")
            await db.query_async("PRAGMA journal_mode=DELETE")
            path = db.engine.url.database
            await db.engine.dispose()
            other = sqlite3.connect(path, isolation_level=None)
            other.execute("PRAGMA journal_mode=DELETE")
            other.execute("BEGIN EXCLUSIVE")
            try:
                self.assertIsNone(db._inline_reader().fetch(text("SELECT 1 FROM read_items")))
            finally:
                other.execute("COMMIT")
                other.close()

    async def test_read_async_and_switch_off(self):
        async with temp_database(ReadItem) as db:
            await ReadItem.insert_async(name="a")
            stmt = select(ReadItem.name, func.length(ReadItem.name).label("size")).where(ReadItem.active == 1)
            expected = [{"name": "a", "size": 1}]
            self.assertEqual(await db.read_async(stmt), expected)
            self.assertEqual(await db.read_async(text("SELECT :n AS n"), {"n": 3}), [{"n": 3}])
        with override_env(DB_INLINE_READ_MS="0"):
            async with temp_database(ReadItem) as db:
                await ReadItem.insert_async(name="a")
                self.assertEqual(await db.read_async(stmt), expected)
                self.assertIsNone(db._reader)

    async def test_file_is_released_on_dispose_and_close(self):
        async with temp_database(ReadItem) as db:
            await ReadItem.count_async()
            path = db.engine.url.database
            await db.engine.dispose()
            os.replace(path, path + ".moved")  # fails on Windows while a handle is open
            os.replace(path + ".moved", path)
            self.assertEqual(await ReadItem.count_async(), 0)
            await db.close_async()
            self.assertIsNone(db._reader)

    async def test_model_cache_can_be_turned_off(self):
        with override_env(MODEL_CACHE_TTL="0"):
            async with temp_database(ReadItem) as db:
                await ReadItem.insert_async(name="a")
                self.assertEqual(len(await ReadItem.get_all_async()), 1)
                async with db.transaction() as session:
                    await session.execute(text("INSERT INTO read_items (name, active) VALUES ('b', 1)"))
                self.assertEqual(len(await ReadItem.get_all_async()), 2)


    async def test_a_read_that_overlaps_a_write_is_not_reused(self):
        async with temp_database(ReadItem) as db:
            row = await ReadItem.insert_async(name="old")
            real = db.read_async

            async def slow(stmt, params=None):
                rows = await real(stmt, params)
                await asyncio.sleep(0.1)
                return rows

            db.read_async = slow
            started_before = asyncio.create_task(ReadItem.get_by_id_async(row["id"]))
            await asyncio.sleep(0.03)
            await ReadItem.update_async(row["id"], name="new")
            self.assertEqual((await ReadItem.get_by_id_async(row["id"]))["name"], "new")
            await started_before
            self.assertEqual((await ReadItem.get_by_id_async(row["id"]))["name"], "new")


class SyncUseTests(unittest.TestCase):
    def test_sync_helpers_share_the_reader(self):
        import tempfile

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if os.name == "nt" else tempfile.TemporaryDirectory() as folder:
            db = Database(config={"type": "sqlite", "database": os.path.join(folder, "s"), "is_async": True})
            db.query("CREATE TABLE t (id INTEGER)")
            db.query("INSERT INTO t VALUES (7)")
            self.assertEqual(db.query("SELECT id FROM t", return_rows=True), [{"id": 7}])
            asyncio.run(db.close_async())


if __name__ == "__main__":
    unittest.main()
