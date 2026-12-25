"""Things that only show up after days of uptime, or when the app closes."""

import asyncio
import gc
import os
import socket
import threading
import unittest

os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")

from lila.core.app import App
from lila.core.desktop_server import stop_server, wait_until_ready
from lila.core.sse import Channel


class ChannelMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_channels_per_user_do_not_stay_for_ever(self):
        for number in range(200):
            await Channel(f"mem-user-{number}").publish("hi")
        gc.collect()
        self.assertEqual([name for name in Channel._channels if name.startswith("mem-user-")], [])

    async def test_a_channel_in_use_is_always_the_same(self):
        kept = Channel("mem-kept")
        gc.collect()
        self.assertIs(Channel("mem-kept"), kept)

    async def test_history_survives_without_references_and_is_bounded(self):
        await Channel("mem-history", history=5).publish("missed")
        gc.collect()
        self.assertEqual([m["data"] for m in Channel("mem-history")._history], ["missed"])
        limit, Channel.MAX_RECENT = Channel.MAX_RECENT, 10
        try:
            for number in range(50):
                await Channel(f"mem-h-{number}", history=5).publish(number)
        finally:
            Channel.MAX_RECENT = limit
        gc.collect()
        self.assertEqual(len([name for name in Channel._channels if name.startswith("mem-h-")]), 10)

    async def test_ids_are_not_repeated_by_a_new_channel(self):
        ids = set()
        for _ in range(3):
            channel = Channel("mem-ids", history=2)
            await channel.publish("x")
            ids.add(channel._history[-1]["id"])
            Channel._recent.pop("mem-ids")
            del channel
            gc.collect()
        self.assertEqual(len(ids), 3)


class MemoryCacheTests(unittest.TestCase):
    def test_expired_entries_leave_before_the_cache_is_full(self):
        from unittest import mock

        from lila.core import cache

        with mock.patch.object(cache.Cache, "_DATA", cache._SizedLRU()), \
                mock.patch.object(cache.time, "time", return_value=1000.0) as clock:
            for number in range(100):
                cache.Cache._memory_set(f"short:{number}", "x" * 100, 5)
            cache.Cache._memory_set("long", "kept", 600)
            clock.return_value = 1010.0
            cache.Cache._memory_set("new", "y", 5)
            self.assertEqual(sorted(cache.Cache._DATA), ["long", "new"])


class DesktopServerTests(unittest.TestCase):
    def run_app(self, app):
        import uvicorn

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        servers, errors = [], []

        def run():
            try:
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None))
                servers.append(server)
                server.run()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return servers, errors, thread, port

    def test_closing_the_window_runs_on_shutdown(self):
        closed = []

        async def bye():
            await asyncio.sleep(0.1)
            closed.append(True)

        servers, errors, thread, port = self.run_app(App(debug=False, on_shutdown=[bye]))
        self.assertTrue(wait_until_ready(servers, errors, thread))
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        self.assertTrue(stop_server(servers, thread))
        self.assertEqual(closed, [True])

    def test_the_app_can_be_opened_again_after_closing(self):
        from lila.cli.desktop import acquire_single_instance_lock
        from lila.core.desktop_server import release_instance_lock

        name = f"LilaTest{os.getpid()}"
        first = acquire_single_instance_lock(name)
        self.assertIsNotNone(first)
        self.assertIsNone(acquire_single_instance_lock(name))
        release_instance_lock(first)
        again = acquire_single_instance_lock(name)
        self.assertIsNotNone(again)
        release_instance_lock(again)

    def test_a_failed_start_is_reported_at_once(self):
        def broken():
            raise RuntimeError("broken")

        servers, errors, thread, _ = self.run_app(App(debug=False, on_startup=[broken]))
        self.assertFalse(wait_until_ready(servers, errors, thread, timeout=10))
        self.assertTrue(stop_server(servers, thread))
        self.assertTrue(stop_server([], None))


if __name__ == "__main__":
    unittest.main()
