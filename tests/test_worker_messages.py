"""SSE and WebSocket messages between the workers of one machine, and app.run()."""

import asyncio
import glob
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MAIN = '''
import os
from lila.core.app import App
from lila.core.routing import Router
from lila.core.sse import Channel, process_id
from lila.core.websocket import WebSocketHub

router = Router()
news = Channel("news", max_queue=5000)
chat, admin = WebSocketHub(), WebSocketHub()
router.ws_hub("/chat", chat)
router.ws_hub("/admin", admin)

@router.get("/pid")
async def pid(request):
    return {"pid": os.getpid(), "id": process_id(), "main": __name__}

@router.get("/news")
async def stream(request):
    return news.stream(request)

@router.get("/order/history")
async def order_history(request):
    channel = Channel._channels.get("order:1")
    return {"pid": os.getpid(), "n": len(channel._history) if channel else 0}

@router.get("/order/publish")
async def order_publish(request):
    await Channel("order:1", history=20).publish("paid")
    return {}

@router.get("/publish")
async def publish(request, n: int = 1, size: int = 10):
    for number in range(n):
        await news.publish({"n": number, "text": "x" * size})
        await chat.broadcast("m", number)
    return {}

app = App(routes=[router], debug=False, gzip=False)
if __name__ == "__main__":
    app.run()
'''


@unittest.skipUnless(sys.platform.startswith("linux"), "uses forked workers and Unix sockets")
class WorkerMessagesTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        with open(os.path.join(self.folder, "main.py"), "w", encoding="utf-8") as fh:
            fh.write(MAIN)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k not in ("CACHE_DRIVER", "WORKERS", "LILA_WORKERS")}
        env.update(PYTHONPATH=ROOT, SECRET_KEY="0123456789abcdef0123456789abcdef", DEBUG="False", WORKERS="3",
                   HOST="127.0.0.1", PORT=str(self.port), CACHE_MMAP_PATH=os.path.join(self.folder, "cache.mmap"))
        self.log = open(os.path.join(self.folder, "log"), "w+", encoding="utf-8")
        self.addCleanup(self.log.close)
        self.server = subprocess.Popen([sys.executable, "main.py"], cwd=self.folder, env=env,
                                       stdout=self.log, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop)
        self.until(lambda: len(self.pids()) > 1, "the workers did not answer")

    def stop(self):
        if self.server.poll() is None:
            self.server.terminate()
            self.server.wait(15)

    def until(self, check, what, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and self.server.poll() is None:
            try:
                if check():
                    return
            except OSError:
                pass
            time.sleep(0.05)
        self.log.seek(0)
        self.fail(f"{what}: {self.log.read()}")

    def get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as response:
            return json.load(response)

    def pids(self, count=40):
        return {info["pid"]: info for info in (self.get("/pid") for _ in range(count))}

    async def clients(self, ws_path, publish, expected):
        """12 SSE + 12 WebSocket clients; returns what each one received."""
        import websockets

        got_sse, got_ws, writers = [[] for _ in range(12)], [[] for _ in range(12)], []

        async def sse(box):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port, limit=4 << 20)
            writers.append(writer)
            writer.write(b"GET /news HTTP/1.1\r\nHost: x\r\n\r\n")
            while line := await reader.readline():
                if line.startswith(b'data: {"n"'):
                    box.append(json.loads(line[6:])["n"])

        async def ws(box):
            async with websockets.connect(f"ws://127.0.0.1:{self.port}{ws_path}", max_queue=None) as client:
                async for raw in client:
                    box.append(json.loads(raw)["data"])

        tasks = [asyncio.create_task(sse(b)) for b in got_sse] + [asyncio.create_task(ws(b)) for b in got_ws]
        await asyncio.sleep(1)
        await asyncio.gather(*(asyncio.to_thread(self.get, path) for path in publish))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and any(len(box) < expected for box in got_sse + got_ws):
            await asyncio.sleep(0.05)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for writer in writers:
            writer.close()
        return got_sse, got_ws

    def test_every_client_gets_every_message(self):
        workers = self.pids()
        self.assertEqual({info["main"] for info in workers.values()}, {"__main__"})  # the app was built once
        self.assertEqual(len({info["id"] for info in workers.values()}), len(workers))  # forked, but own id
        got_sse, got_ws = asyncio.run(self.clients("/chat", ["/publish?n=100"] * 4, 400))
        for box in got_sse + got_ws:
            self.assertEqual(sorted(box), sorted(list(range(100)) * 4))

    def test_messages_keep_their_order(self):
        got_sse, got_ws = asyncio.run(self.clients("/chat", ["/publish?n=200"], 200))
        for box in got_sse + got_ws:
            self.assertEqual(box, list(range(200)))

    def test_another_hub_receives_nothing(self):
        got_sse, got_ws = asyncio.run(self.clients("/admin", ["/publish?n=5"], 5))
        self.assertEqual(got_ws, [[] for _ in range(12)])
        self.assertEqual(got_sse, [list(range(5)) for _ in range(12)])

    def test_big_messages_go_around_the_ring(self):
        async def run():
            return await self.clients("/chat", ["/publish?n=1&size=200000"] * 6 , 6)

        for _ in range(3):  # ~3.6 MB through a 2 MB ring
            got_sse, _ = asyncio.run(run())
            self.assertEqual(got_sse, [[0] * 6 for _ in range(12)])

    def test_history_is_kept_in_every_worker(self):
        for _ in range(3):
            self.get("/order/publish")
        self.until(lambda: {i["n"] for i in (self.get("/order/history") for _ in range(40))} == {3}, "missing history", 5)

    def test_the_shared_folder_is_private_and_removed(self):
        digest = hashlib.sha256(f"{os.path.realpath(self.folder)}|1".encode()).hexdigest()[:16]
        folder, = glob.glob(f"/dev/shm/lila-*-{digest}.bus")
        self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
        self.assertEqual(len(glob.glob(folder + "/*.sock")), 3)
        os.kill(next(iter(self.pids())), signal.SIGKILL)  # its socket stays behind
        self.until(lambda: len(glob.glob(folder + "/*.sock")) == 4, "the worker was not replaced", 8)
        self.get("/publish")
        self.assertEqual(len(glob.glob(folder + "/*.sock")), 3)
        self.server.send_signal(signal.SIGTERM)
        self.assertEqual(self.server.wait(15), 0)
        self.assertFalse(os.path.exists(folder))


if __name__ == "__main__":
    unittest.main()
