"""CACHE_DRIVER=mmap: one cache for every worker, without a service.

The scenarios come from what breaks shared memory in production: killed or
frozen workers, a full /dev/shm, a deleted file, damaged bytes.
"""
import asyncio
import datetime
import decimal
import errno
import hashlib
import multiprocessing
import os
import random
import shutil
import signal
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from lila.core import cache as cache_module, shared_cache
from lila.core.cache import Cache
from lila.core.config import has_multiple_workers
from lila.core.shared_cache import SEGMENT_SIZE, SharedCacheError, encode
from lila.testing import override_env

spawn = multiprocessing.get_context("spawn")
POSIX = os.name == "posix"


def _use(path, **options):
    Cache.configure("mmap", {"path": path, **options})


def _signed(key, body):
    return {"key": key, "body": body, "md5": hashlib.md5((key + body).encode()).hexdigest()}


def _is_intact(key, value):
    return value["key"] == key and value["md5"] == hashlib.md5((key + value["body"]).encode()).hexdigest()


# ---- code that runs in the other workers (module level: Windows spawns) ----
def _worker(path, conn):
    """Runs Cache calls on request: ("get", "key") -> value."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _use(path)
    while True:
        try:
            name, *args = conn.recv()
        except EOFError:  # the test is over
            return Cache.close()
        if name == "hold":  # takes the lock of a key and never gives it back
            Cache.get(args[0])
            shared = Cache._shared
            shared_cache._lock(shared._fd, shared_cache._LOCK_SETS + shared._begin(args[0])[3])
            conn.send(None)
            time.sleep(60)
        conn.send(getattr(Cache, name)(*args))


def _count(path, times, start, results):
    _use(path)
    Cache.get("warm")
    start.wait()
    results.put([Cache.incr("shared", 60) for _ in range(times)])


def _write_forever(path, seed):
    _use(path, max_mb=4)
    rng = random.Random(seed)
    while True:
        key = f"{rng.choice(['session', 'page'])}:{rng.randrange(60)}"
        if rng.random() < 0.8:
            Cache.set(key, _signed(key, "x" * rng.choice([50, 5000, 60000]) + str(rng.random())), 60)
        else:
            Cache.delete(key)
        Cache.incr("writes", 60)


class SharedCacheCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "cache.mmap")
        self.addCleanup(Cache.configure, "memory")
        patched = mock.patch.object(Cache, "_shared_warned", False)
        patched.start()
        self.addCleanup(patched.stop)

    def worker(self):
        """Another process on the same file; returns call(name, *args)."""
        mine, theirs = spawn.Pipe()
        process = spawn.Process(target=_worker, args=(self.path, theirs), daemon=True)
        process.start()

        def call(name, *args):
            mine.send((name, *args))
            self.assertTrue(mine.poll(30), f"{name} did not answer")
            return mine.recv()

        call.process = process
        theirs.close()
        self.addCleanup(process.join, 10)
        self.addCleanup(process.kill)
        self.assertIsNone(call("get", "warm"))
        return call


class SingleProcessTests(SharedCacheCase):
    def setUp(self):
        super().setUp()
        _use(self.path)

    def test_values_keep_their_type_like_the_memory_driver(self):
        shareable = ["", "ñandú", b"", b"\x00\xff", {"a": [1, 2.5, None, True, {"b": []}]}, [], 0, -7, 2**62, 1.5, True]
        private = [(1, 2), {1: 2}, {1, 2}, datetime.datetime.now(), decimal.Decimal("1.5"), 2**70, "\ud800",
                   [{"at": datetime.date(2025, 1, 1)}], [(1,)], {"n": float("inf")}]
        for value in shareable + private:
            with self.subTest(value=value):
                Cache.set("key", value, 60)
                found = Cache.get("key")
                self.assertEqual(found, value)
                self.assertIs(type(found), type(value))
                self.assertEqual(encode(value) is None, any(value is item for item in private))

    def test_random_operations_match_the_memory_driver(self):
        rng = random.Random(7)
        clock = [1_000_000.0]
        fake = types.SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic, sleep=time.sleep)
        values = [5, "text", b"\x00", {"a": [1]}, (1, 2), datetime.date(2025, 1, 1), "x" * 5000]
        patterns = ["model:t0:*", "model:*", "rl:*", "rl:[1-3]", "session:?", "*"]
        with mock.patch.object(cache_module, "time", fake), mock.patch.object(shared_cache, "time", fake):
            for step in range(6000):
                number = rng.randrange(9)
                key = rng.choice([f"model:t{number % 2}:id:{number}", f"rl:{number}", f"session:{number}", f"k{number}"])
                action = rng.choices(
                    ["get", "set", "incr", "delete", "pattern", "clear", "wait"], [40, 25, 20, 6, 3, 0.5, 6])[0]
                call = {
                    "get": lambda: Cache.get(key),
                    "set": lambda value=rng.choice(values), ttl=rng.choice([0, 1, 60]): Cache.set(key, value, ttl),
                    "incr": lambda ttl=rng.choice([1, 60]): Cache.incr(f"count:{key}", ttl),
                    "delete": lambda: Cache.delete(key),
                    "pattern": lambda pattern=rng.choice(patterns): Cache.delete(pattern),
                    "clear": lambda sessions=rng.random() < 0.5: Cache.clear(sessions),
                }.get(action)
                if call is None:
                    clock[0] += rng.choice([0.3, 1, 3])
                    continue
                results = []
                for driver in ("memory", "mmap"):
                    with mock.patch.object(Cache, "_driver", driver):
                        results.append(call())
                self.assertEqual(results[0], results[1], (step, action, key))
                self.assertIs(type(results[0]), type(results[1]), (step, action, key))

    def test_full_storage_reuses_space_and_never_logs_out_live_sessions(self):
        _use(self.path + "2", max_mb=4)  # three segments of 1 MB
        for number in range(100):
            Cache.set(f"session:{number}", f"user {number} " * 400, 600)
        for number in range(3000):  # about 24 MB: every segment is reused many times
            Cache.set(f"page:{number}", str(number) * 2000, 60)
        Cache._shared._forget_all()  # read what is really shared, not this worker's copies
        self.assertEqual(sum(Cache.get(f"session:{n}") == f"user {n} " * 400 for n in range(100)), 100)
        self.assertEqual(Cache.get("page:2999"), "2999" * 2000)
        self.assertIsNone(Cache.get("page:0"))
        self.assertLessEqual(os.path.getsize(self.path + "2"), Cache._shared._size)

    def test_only_sessions_bigger_than_the_storage_drop_the_oldest_ones(self):
        _use(self.path + "2", max_mb=2)
        for number in range(1500):
            Cache.set(f"session:{number}", str(number) * 2000, 600)
        Cache._shared._forget_all()
        self.assertEqual(Cache.get("session:1499"), "1499" * 2000)
        self.assertIsNone(Cache.get("session:0"))

    def test_the_index_makes_room_without_losing_counters_first(self):
        _use(self.path + "2", max_items=100)  # 4096 slots
        for number in range(500):
            Cache.incr(f"rl:{number}", 600)
        for number in range(12000):
            Cache.set(f"item:{number}", {"n": number}, 60)
        self.assertGreaterEqual(sum(Cache.get(f"rl:{n}") == 1 for n in range(500)), 499)
        self.assertLessEqual(Cache.stats()["memory_items"], 4096)

    def test_big_values_stay_in_the_worker(self):
        big = "x" * (SEGMENT_SIZE + 10)
        Cache.set("big", big, 60)
        self.assertEqual(Cache.get("big"), big)
        Cache.delete("big")
        self.assertIsNone(Cache.get("big"))

    def test_damaged_bytes_are_never_returned(self):
        rng = random.Random(3)
        survivors = 0
        for turn in range(60):
            for number in range(60):
                key = f"session:{number}"
                Cache.set(key, _signed(key, rng.randbytes(300).hex()), 60)
            shared = Cache._shared
            shared._forget_all()
            # Values in one turn and index in the next: damage in one must not hide the other.
            start, length = (shared._data_at, SEGMENT_SIZE) if turn % 2 else (shared._index_at, shared._sets * 2048)
            for _ in range(3000):
                shared._map[start + rng.randrange(length)] = rng.randrange(256)
            for number in range(60):
                value = Cache.get(f"session:{number}")
                if value is not None:
                    survivors += 1
                    self.assertTrue(_is_intact(f"session:{number}", value))
        self.assertGreater(survivors, 100)
        self.assertGreater(Cache.incr("still works", 60), 0)

    def test_no_space_left_keeps_working_with_what_it_has(self):
        Cache.set("first", "x" * 1000, 60)
        with mock.patch.object(shared_cache, "_reserve", side_effect=OSError(errno.ENOSPC, "full")):
            for number in range(300):
                Cache.set(f"page:{number}", "y" * 9000, 60)
                self.assertEqual(Cache.incr("count", 60), number + 1)
        self.assertEqual(Cache.get("page:299"), "y" * 9000)
        self.assertFalse(Cache._shared_warned)

    def test_falls_back_to_process_memory_when_it_cannot_open(self):
        with mock.patch.object(shared_cache, "_reserve", side_effect=OSError(errno.ENOSPC, "full")):
            _use(self.path + "2")
            with mock.patch.object(cache_module.Logger, "warning") as warning:
                Cache.set("key", (1, 2), 60)
                self.assertEqual(Cache.get("key"), (1, 2))
                self.assertEqual([Cache.incr("count", 60) for _ in range(3)], [1, 2, 3])
            self.assertEqual(warning.call_count, 1)
            self.assertEqual(Cache.stats()["active_backend"], "memory")
        self.assertEqual(sum(os.path.getsize(os.path.join(self.tmp, name)) for name in os.listdir(self.tmp)), 0)

    @unittest.skipUnless(POSIX, "POSIX permissions")
    def test_refuses_files_that_others_could_read_or_plant(self):
        opened = os.path.join(self.tmp, "open")
        with open(opened, "wb"):
            pass
        os.chmod(opened, 0o644)
        with self.assertRaises(SharedCacheError):
            shared_cache.SharedCache.open(self.tmp, path=opened)
        os.symlink(opened, os.path.join(self.tmp, "link"))
        with self.assertRaises(OSError):
            shared_cache.SharedCache.open(self.tmp, path=os.path.join(self.tmp, "link"))
        Cache.get("open it")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_threads_share_exact_counters(self):
        def add():
            for _ in range(2000):
                Cache.incr("threads", 60)

        threads = [threading.Thread(target=add) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(Cache.get("threads"), 16000)

    def test_async_api(self):
        async def run():
            counts = await asyncio.gather(*[Cache.incr_async("a", 60) for _ in range(50)])
            await Cache.set_async("model:t:1", {"x": 1}, 60)
            await Cache.set_async("route:GET:/a", "page", 60)
            before = [await Cache.get_async("model:t:1"), await Cache.get_async("route:GET:/a")]
            await Cache.delete_async("model:t:*")
            await Cache.delete_async("route:*")
            after = [await Cache.get_async("model:t:1", "gone"), await Cache.get_async("route:GET:/a")]
            await Cache.set_async("session:1", b"data", 60)
            await Cache.clear_async()
            return sorted(counts), before, after, await Cache.get_async("a"), await Cache.get_async("session:1")

        self.assertEqual(asyncio.run(run()), (list(range(1, 51)), [{"x": 1}, "page"], ["gone", None], None, b"data"))

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_works_after_a_fork(self):
        Cache.incr("forked", 60)
        pid = os.fork()
        if pid == 0:
            try:
                for _ in range(500):
                    Cache.incr("forked", 60)
            finally:
                os._exit(0)
        for _ in range(500):
            Cache.incr("forked", 60)
        self.assertEqual(os.waitpid(pid, 0)[1], 0)
        self.assertEqual(Cache.get("forked"), 1001)


class SeveralWorkersTests(SharedCacheCase):
    def test_values_counters_and_deletes_reach_the_other_worker(self):
        _use(self.path)
        other = self.worker()
        Cache.set("session:a", b"signed payload", 60)
        self.assertEqual(other("get", "session:a"), b"signed payload")
        self.assertEqual([Cache.incr("n", 60), other("incr", "n", 60), Cache.incr("n", 60)], [1, 2, 3])
        other("set", "page", {"v": 2}, 60)
        self.assertEqual(Cache.get("page"), {"v": 2})
        other("delete", "page")
        self.assertIsNone(Cache.get("page"))
        self.assertIsNone(other("clear", True))
        self.assertIsNone(Cache.get("session:a"))
        self.assertEqual(Cache.incr("n", 60), 1)

    def test_invalidating_a_model_reaches_copies_that_cannot_be_shared(self):
        # Rows with dates stay in each worker, but a write in one must reach all.
        _use(self.path)
        other = self.worker()
        rows = [{"id": 1, "created_at": datetime.datetime(2025, 1, 1)}]
        for call in (Cache.set, lambda *args: other("set", *args)):
            call("model:users:all", rows, 60)
        for _ in range(3):  # filling both does not make them expel each other
            self.assertEqual(Cache.get("model:users:all"), rows)
            self.assertEqual(other("get", "model:users:all"), rows)
        other("delete", "model:users:*")
        self.assertIsNone(Cache.get("model:users:all"))
        self.assertIsNone(other("get", "model:users:all"))

    def test_counters_are_exact_with_several_processes(self):
        start, results = spawn.Barrier(4), spawn.Queue()
        processes = [spawn.Process(target=_count, args=(self.path, 3000, start, results)) for _ in range(4)]
        for process in processes:
            process.start()
        values = sorted(value for _ in processes for value in results.get(timeout=60))
        for process in processes:
            process.join(30)
        self.assertEqual(values, list(range(1, 12001)))
        self.assertFalse(os.path.exists(self.path), "the last process must delete the file")

    def test_killed_workers_leave_no_damage_and_no_locks(self):
        _use(self.path, max_mb=4)
        Cache.get("warm")
        writers = [spawn.Process(target=_write_forever, args=(self.path, seed), daemon=True) for seed in range(3)]
        for process in writers:
            process.start()
        self.addCleanup(lambda: [process.kill() for process in writers])
        deadline = time.monotonic() + 30
        while (Cache.get("writes") or 0) < 300 and time.monotonic() < deadline:
            time.sleep(0.01)
        hits, killed = 0, []
        for turn in range(12):
            until = time.monotonic() + 0.1
            while time.monotonic() < until:
                key = f"{random.choice(['session', 'page'])}:{random.randrange(60)}"
                value = Cache.get(key)
                if value is not None:
                    hits += 1
                    self.assertTrue(_is_intact(key, value), key)
            if turn in (4, 7, 10):
                killed.append(writers.pop())
                killed[-1].kill()
                killed[-1].join(10)
        self.assertGreater(hits, 50)
        self.assertEqual([Cache.incr("after", 60) for _ in range(500)], list(range(1, 501)))
        self.assertFalse(Cache._shared_warned)

    @unittest.skipUnless(hasattr(signal, "SIGSTOP"), "needs SIGSTOP")
    def test_a_frozen_worker_does_not_stop_the_others(self):
        _use(self.path)
        Cache.incr("key", 60)
        other = self.worker()
        other("hold", "key")
        os.kill(other.process.pid, signal.SIGSTOP)
        started = time.monotonic()
        with mock.patch.object(cache_module.Logger, "warning"):
            self.assertEqual([Cache.incr("key", 60) for _ in range(200)], list(range(1, 201)))
        self.assertLess(time.monotonic() - started, 3)
        other.process.kill()
        other.process.join(10)
        Cache._shared_paused_until = 0.0
        self.assertEqual(Cache.incr("key", 60), 2)

    @unittest.skipUnless(POSIX, "Windows does not delete open files")
    def test_a_deleted_file_is_written_back_with_its_data(self):
        # systemd-logind empties /dev/shm of a user that closes its last session.
        _use(self.path)
        other = self.worker()
        Cache.set("session:a", "kept" * 1000, 60)
        Cache.incr("n", 60)
        os.unlink(self.path)
        time.sleep(shared_cache._CHECK_EVERY + 0.1)
        self.assertEqual(other("get", "session:a"), "kept" * 1000)
        self.assertEqual([other("incr", "n", 60), Cache.incr("n", 60), other("incr", "n", 60)], [2, 3, 4])
        self.assertTrue(Cache._shared._same_file(Cache._shared._fd))
        self.assertEqual(self.worker()("get", "n"), 4)  # and new workers join them

    def test_a_restart_begins_empty_even_after_a_crash(self):
        other = self.worker()
        other("set", "old", "page of the previous version", 600)
        other.process.kill()
        other.process.join(10)
        self.assertTrue(os.path.exists(self.path))
        _use(self.path)
        self.assertIsNone(Cache.get("old"))
        Cache.close()
        self.assertFalse(os.path.exists(self.path))


class DriverChoiceTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(Cache.configure, "memory")

    def driver(self, name=None, **env):
        clean = {"LILA_WORKERS": "", "WEB_CONCURRENCY": "", "SERVER_SOFTWARE": "", "LILA_DESKTOP": "",
                 "LILA_DESKTOP_TOKEN": "", "WORKERS": "1", "CACHE_DRIVER": "auto"}
        with override_env(**{**clean, **env}):
            Cache.configure(name)
            return Cache._get_driver()

    def test_auto_shares_only_when_there_is_someone_to_share_with(self):
        self.assertEqual(self.driver(), "memory")
        self.assertEqual(self.driver(LILA_WORKERS="1", WORKERS="4"), "memory")  # lila run -w 1 wins
        for env in ({"LILA_WORKERS": "2"}, {"WORKERS": "4"}, {"WORKERS": "max"}, {"WEB_CONCURRENCY": "3"},
                    {"SERVER_SOFTWARE": "gunicorn/22.0"}):
            self.assertEqual(self.driver(**env), "mmap", env)
        with override_env(LILA_WORKERS="", WEB_CONCURRENCY="", WORKERS="1"):
            with mock.patch.object(multiprocessing, "parent_process", return_value=object()):
                self.assertTrue(has_multiple_workers())  # uvicorn --workers, granian

    def test_an_explicit_driver_is_respected(self):
        self.assertEqual(self.driver(CACHE_DRIVER="memory", WORKERS="4"), "memory")
        self.assertEqual(self.driver(CACHE_DRIVER="mmap"), "mmap")
        self.assertEqual(self.driver("sqlite", WORKERS="4"), "sqlite" if self._sqlite_ok() else "memory")

    def _sqlite_ok(self):
        return Cache._sqlite_path is not None

    def test_desktop_apps_always_use_process_memory(self):
        for env in ({"LILA_DESKTOP": "1"}, {"LILA_DESKTOP_TOKEN": "t"}):
            for driver in ("auto", "mmap"):
                self.assertEqual(self.driver(CACHE_DRIVER=driver, WORKERS="4", **env), "memory", (env, driver))
        self.assertIsNone(Cache._shared)


if __name__ == "__main__":
    unittest.main()
