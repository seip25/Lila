import asyncio
import os
import shutil
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from lila.core import two_factor
from lila.core.cache import Cache
from lila.core.two_factor import TwoFactor


class _OtherWorkers(dict):
    """Per-process replay memory that never remembers: every request behaves as
    if it reached a different worker, so only the shared Cache can stop a replay."""

    def __setitem__(self, key, value):
        pass


class TotpReplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.secret = TwoFactor.generate_secret(32)
        self.code = TwoFactor.get_totp_code(self.secret)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(Cache.configure, "memory")
        self.addCleanup(Cache._close_sqlite_local)

    async def _accepted(self, times=20, subject="user:1"):
        results = await asyncio.gather(
            *(TwoFactor.verify_code_async(self.secret, self.code, subject=subject) for _ in range(times))
        )
        return sum(results)

    async def test_concurrent_replays_on_other_workers_are_rejected(self):
        # Regression: get + set was not atomic, so parallel requests reused one code.
        Cache.configure("sqlite", {"path": os.path.join(self.tmp, "cache.db")})
        with mock.patch.object(two_factor, "_REPLAY_USED", _OtherWorkers()):
            self.assertEqual(await self._accepted(), 1)
            self.assertEqual(await self._accepted(times=1), 0)

    async def test_concurrent_replays_in_the_same_process_are_rejected(self):
        Cache.configure("memory")
        self.assertEqual(await self._accepted(subject=f"mem:{self.tmp}"), 1)

    async def test_the_process_guard_holds_when_the_shared_cache_fails(self):
        with mock.patch.object(Cache, "incr_async", side_effect=RuntimeError("cache down")):
            self.assertEqual(await self._accepted(subject=f"down:{self.tmp}"), 1)

    async def test_codes_are_tracked_per_subject_and_wrong_codes_use_nothing(self):
        Cache.configure("memory")
        wrong = "000000" if self.code != "000000" else "111111"
        self.assertFalse(await TwoFactor.verify_code_async(self.secret, wrong, subject=f"a:{self.tmp}"))
        self.assertTrue(await TwoFactor.verify_code_async(self.secret, self.code, subject=f"a:{self.tmp}"))
        self.assertTrue(await TwoFactor.verify_code_async(self.secret, self.code, subject=f"b:{self.tmp}"))


if __name__ == "__main__":
    unittest.main()
