"""CACHE_DRIVER=sqlite: grouped transactions and start-up with several workers."""
import asyncio
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from lila.core import desktop_reports, system_db
from lila.core.cache import Cache


class SQLiteCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "cache.db")
        self.addCleanup(Cache.configure, "memory")
        self.addCleanup(Cache._close_sqlite_local)
        Cache.configure("sqlite", {"path": self.path})

    def test_parallel_requests_share_transactions_and_stay_exact(self):
        batches = []
        write = Cache._sqlite_write

        def counting(ops):
            batches.append(len(ops))
            return write(ops)

        async def run():
            counts = await asyncio.gather(*[Cache.incr_async("n", 60) for _ in range(400)])
            await asyncio.gather(*[Cache.set_async(f"k{n}", {"n": n}, 60) for n in range(100)])
            values = await asyncio.gather(*[Cache.get_async(f"k{n}") for n in range(100)])
            return counts, values

        with mock.patch.object(Cache, "_sqlite_write", side_effect=counting):
            counts, values = asyncio.run(run())
        self.assertEqual(sorted(counts), list(range(1, 401)))
        self.assertEqual(values, [{"n": n} for n in range(100)])
        self.assertEqual(sum(batches), 500)
        self.assertLess(len(batches), 20)  # it was one transaction per request

    def test_operations_keep_their_order_and_results(self):
        async def run():
            results = await asyncio.gather(
                Cache.set_async("model:t:1", "a", 60), Cache.incr_async("c", 60), Cache.delete_async("model:t:*"),
                Cache.incr_async("c", 60), Cache.set_async("session:1", "s", 60), Cache.delete_async("c"),
                Cache.incr_async("c", 60),
            )
            await Cache.clear_async()
            return results, await Cache.get_async("model:t:1"), await Cache.get_async("c"), await Cache.get_async("session:1")

        self.assertEqual(asyncio.run(run()), ([True, 1, None, 2, True, None, 1], None, None, "s"))

    def test_a_client_that_leaves_does_not_affect_the_others(self):
        async def run():
            tasks = [asyncio.ensure_future(Cache.incr_async("n", 60)) for _ in range(30)]
            await asyncio.sleep(0)
            for task in tasks[::3]:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            return [value for value in results if isinstance(value, int)], await Cache.incr_async("n", 60)

        counts, after = asyncio.run(run())
        self.assertEqual(len(counts), 20)
        self.assertEqual(len(set(counts)), 20)
        self.assertEqual(after, 31)  # a request that arrived counts, even if the client left

    def test_a_failed_transaction_answers_everyone_from_memory(self):
        async def run():
            counts = await asyncio.gather(*[Cache.incr_async("broken", 60) for _ in range(5)])
            await Cache.set_async("key", "value", 60)
            return counts

        self.addCleanup(Cache.clear)
        with mock.patch.object(Cache, "_sqlite_write", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertEqual(sorted(asyncio.run(run())), [1, 2, 3, 4, 5])
        self.assertEqual(Cache._memory_get("key"), "value")

    def test_threads_are_exact_and_expired_rows_are_pruned(self):
        threads = [
            threading.Thread(target=lambda: [Cache.incr("t", 60) for _ in range(100)] and Cache._close_sqlite_local())
            for _ in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(Cache.get("t"), 600)
        Cache.set("old", 1, 1)
        with mock.patch("lila.core.cache.time.time", return_value=time.time() + 5):
            self.assertIsNone(Cache.get("old"))
            Cache._sqlite_ops = 500
            Cache.set("new", 1, 60)
        rows = Cache._sqlite_conn().execute("SELECT key FROM lila_cache ORDER BY key").fetchall()
        self.assertEqual(rows, [("new",), ("t",)])


class ColdStartTests(unittest.TestCase):
    """SQLite answers "database is locked" at once, ignoring its timeout, when
    two processes switch a new file to WAL together."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "new.db")
        other = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        other.execute("CREATE TABLE other_worker (id)")
        other.execute("BEGIN IMMEDIATE")
        release = threading.Timer(0.3, lambda: (other.execute("COMMIT"), other.close()))
        release.start()
        self.addCleanup(release.join)

    def test_cache(self):
        self.addCleanup(Cache.configure, "memory")
        self.addCleanup(Cache._close_sqlite_local)
        Cache.configure("sqlite", {"path": self.path})
        self.assertTrue(Cache.set("key", "value", 60))
        self.assertEqual(Cache._sqlite_get("key"), "value")

    def test_tasks_and_tokens_database(self):
        self.addCleanup(system_db.close_all)
        with mock.patch.object(system_db, "system_db_path", return_value=self.path):
            conn = system_db.connect("any", "CREATE TABLE IF NOT EXISTS jobs (id);")
        self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_desktop_reports_database(self):
        conn = desktop_reports._connect_db(self.path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT count(*) FROM desktop_reports").fetchone()[0], 0)

    def test_a_lock_that_never_ends_is_still_an_error(self):
        started = time.monotonic()
        with self.assertRaises(sqlite3.OperationalError):
            system_db.open_sqlite(self.path, timeout=0.1)
        self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__":
    unittest.main()
