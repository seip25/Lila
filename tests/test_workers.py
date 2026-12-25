"""``lila run -w 2`` with the default settings: two real processes, one state."""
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
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MAIN = '''
import os
from sqlalchemy import Column, Integer, String, TIMESTAMP, func
from lila.core.app import App
from lila.core.base_model import BaseModel
from lila.core.cache import Cache
from lila.core.database import Database
from lila.core.responses import JSONResponse
from lila.core.routing import Router
from lila.core.session import Session

db = Database(config={"type": "sqlite", "database": "shop", "is_async": True})
db.connect()

class Product(BaseModel):
    __tablename__ = "products"
    _connection = db
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), nullable=False)
    active = Column(Integer, nullable=False, default=1)
    created_at = Column(TIMESTAMP, server_default=func.now())

router = Router()

@router.get("/hit")
async def hit(request):
    return {"pid": os.getpid(), "n": await Cache.incr_async("hits", ttl=600), "driver": Cache.stats()["active_backend"]}

@router.get("/limited", rate_limit=(25, 600))
async def limited(request):
    return {"ok": True}

@router.get("/login")
async def login(request):
    response = JSONResponse({"ok": True})
    await Session.set_async({"user": 7, "notes": "x" * 5000}, response, key="auth")
    return response

@router.get("/me")
async def me(request):
    return {"pid": os.getpid(), "user": (await Session.get(request, "auth") or {}).get("user")}

@router.get("/add/{name}")
async def add(request, name: str):
    await Product.insert_async(name=name)
    return {"pid": os.getpid()}

@router.get("/products")
async def products(request):
    return {"pid": os.getpid(), "names": [row["name"] for row in await Product.get_all_async()]}

app = App(routes=[router], debug=False, rate_limit=100000)
'''


@unittest.skipUnless(hasattr(signal, "SIGTERM") and os.name == "posix", "POSIX process groups")
class TwoWorkersTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        with open(os.path.join(cls.tmp, "main.py"), "w", encoding="utf-8") as fh:
            fh.write(MAIN)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        env = {key: value for key, value in os.environ.items() if key not in ("CACHE_DRIVER", "WORKERS", "LILA_WORKERS")}
        env.update(PYTHONPATH=ROOT, SECRET_KEY="0123456789abcdef0123456789abcdef", DEBUG="False", MODEL_CACHE_TTL="600",
                   CACHE_MMAP_PATH=os.path.join(cls.tmp, "cache.mmap"))
        subprocess.run([sys.executable, "-c", "import main; main.db.run_sync(main.db.migrate_async())"],
                       cwd=cls.tmp, env=env, check=True)
        cls.log = open(os.path.join(cls.tmp, "server.log"), "w+", encoding="utf-8")
        cls.server = subprocess.Popen(
            [sys.executable, "-c", "from lila.cli.main import app; app()", "run", "-w", "2", "--port", str(cls.port)],
            cwd=cls.tmp, env=env, stdout=cls.log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        deadline = time.monotonic() + 30
        while True:
            try:
                cls.get("/me")
                break
            except OSError:
                if time.monotonic() > deadline or cls.server.poll() is not None:
                    cls.log.seek(0)
                    text = cls.log.read()
                    cls.tearDownClass()
                    raise AssertionError(f"the server did not start: {text}")
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        if cls.server.poll() is None:
            os.killpg(cls.server.pid, signal.SIGTERM)
            try:
                cls.server.wait(15)
            except subprocess.TimeoutExpired:
                os.killpg(cls.server.pid, signal.SIGKILL)
                cls.server.wait(5)
        cls.log.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def get(cls, path, cookie=""):
        """A new connection each time, so the kernel spreads them over the workers."""
        request = urllib.request.Request(f"http://127.0.0.1:{cls.port}{path}", headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.load(response), response.headers.get("Set-Cookie", "").split(";")[0]
        except urllib.error.HTTPError as error:
            return error.code, None, ""

    def many(self, path, times, cookie=""):
        with ThreadPoolExecutor(16) as pool:
            return list(pool.map(lambda _: self.get(path, cookie), range(times)))

    def from_both(self, path, times, cookie=""):
        """Answers of at least ``times`` requests, once both workers have taken
        part (the kernel chooses, and it can give a whole batch to one)."""
        answers = []
        for _ in range(50):
            answers += [body for _, body, _ in self.many(path, times, cookie)]
            if len({body["pid"] for body in answers}) == 2:
                return answers
        self.fail("one of the workers never answered")

    def test_counters_are_exact_across_workers(self):
        answers = self.from_both("/hit", 300)
        self.assertEqual({body["driver"] for body in answers}, {"mmap"})
        self.assertEqual(sorted(body["n"] for body in answers), list(range(1, len(answers) + 1)))

    def test_the_rate_limit_is_one_for_all_workers(self):
        statuses = [status for status, _, _ in self.many("/limited", 120)]
        self.assertEqual((statuses.count(200), statuses.count(429)), (25, 95))

    def test_a_server_side_session_is_valid_in_every_worker(self):
        cookie = self.get("/login")[2]
        self.assertLess(len(cookie), 1000)  # it travels by id, the data is on the server
        self.assertEqual({body["user"] for body in self.from_both("/me", 60, cookie)}, {7})

    def test_a_write_in_one_worker_is_seen_by_the_others_at_once(self):
        # MODEL_CACHE_TTL is 600 here: without shared invalidation this would be stale.
        names = []
        for number in range(10):
            self.from_both("/products", 6)  # both workers cache the current list
            names.append(f"p{number}")
            self.get(f"/add/p{number}")
            for body in self.from_both("/products", 6):
                self.assertEqual(sorted(body["names"]), sorted(names))


PRELOAD_MAIN = '''
import asyncio, os, threading, time
from lila.core.app import App
from lila.core.database import Database
from lila.core.routing import Router

IMPORTED_BY = os.getpid()
db = Database(config={"type": "sqlite", "database": "pre", "is_async": True})
try:
    asyncio.get_running_loop()  # uvicorn imports the app of a separate worker inside its loop
except RuntimeError:
    db.query("CREATE TABLE IF NOT EXISTS t (id INTEGER)")  # connections opened at import time
    db.query("SELECT count(*) AS n FROM t", return_row=True)
if os.environ.get("IMPORT_THREAD"):
    threading.Thread(target=time.sleep, args=(600,), daemon=True).start()
if os.environ.get("BROKEN"):
    raise RuntimeError("broken app")

async def boot():
    await db.query_async("CREATE TABLE IF NOT EXISTS t (id INTEGER)")
    if os.environ.get("BROKEN_START"):
        raise RuntimeError("broken start")

router = Router()

@router.get("/pid")
async def pid(request):
    await db.query_async("INSERT INTO t VALUES (1)")
    row = await db.query_async("SELECT count(*) AS n FROM t", return_row=True)
    return {"pid": os.getpid(), "imported_by": IMPORTED_BY, "rows": row["n"]}

app = App(routes=[router], debug=False, on_startup=[boot])
'''


@unittest.skipUnless(sys.platform.startswith("linux"), "workers are forked on Linux only")
class PreloadTests(unittest.TestCase):
    def start(self, *args, **extra):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        with open(os.path.join(folder, "main.py"), "w", encoding="utf-8") as fh:
            fh.write(PRELOAD_MAIN)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k not in ("CACHE_DRIVER", "WORKERS", "LILA_WORKERS")}
        env.update(PYTHONPATH=ROOT, SECRET_KEY="0123456789abcdef0123456789abcdef", DEBUG="False",
                   CACHE_MMAP_PATH=os.path.join(folder, "cache.mmap"), **extra)
        self.log = open(os.path.join(folder, "log"), "w+", encoding="utf-8")
        self.addCleanup(self.log.close)
        server = subprocess.Popen(
            [sys.executable, "-c", "from lila.cli.main import app; app()", "run", "-w", "2", "--port", str(self.port), *args],
            cwd=folder, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: server.poll() is None and (server.kill(), server.wait()))
        return server

    def pid(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/pid", timeout=5) as response:
            return json.load(response)

    def until(self, check, what, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                value = check()
                if value:
                    return value
            except OSError:
                pass
            time.sleep(0.05)
        self.log.seek(0)
        self.fail(f"{what}: {self.log.read()}")

    def pids(self, count=40):
        return {self.pid()["pid"] for _ in range(count)}

    def test_workers_share_the_import_and_dead_ones_are_replaced(self):
        server = self.start()
        first = self.until(self.pid, "no answer")
        self.assertEqual(first["imported_by"], server.pid)
        self.assertNotEqual(first["pid"], server.pid)
        both = self.until(lambda: len(p := self.pids()) == 2 and p, "only one worker answers")
        os.kill(min(both), signal.SIGKILL)
        self.until(lambda: len(p := self.pids()) == 2 and min(both) not in p, "the worker was not replaced")
        alive = self.pids()
        server.send_signal(signal.SIGTERM)
        self.assertEqual(server.wait(15), 0)
        for pid in alive:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_workers_end_when_the_parent_is_killed(self):
        server = self.start()
        self.until(self.pid, "no answer")
        server.kill()
        server.wait()

        def closed():
            try:
                self.pid()
            except OSError:
                return True

        self.until(closed, "orphan workers keep the port")

    def test_failed_starts_are_reported_to_the_service_manager(self):
        for flag in ("BROKEN", "BROKEN_START"):
            with self.subTest(flag):
                self.assertNotEqual(self.start(**{flag: "1"}).wait(20), 0)

    def test_falls_back_to_separate_imports(self):
        for args, extra in ((("--no-preload",), {}), ((), {"LILA_PRELOAD": "False"}), ((), {"IMPORT_THREAD": "1"})):
            with self.subTest(args=args, extra=extra):
                server = self.start(*args, **extra)
                answer = self.until(self.pid, "no answer")
                self.assertEqual(answer["imported_by"], answer["pid"])
                server.send_signal(signal.SIGTERM)
                server.wait(15)


if __name__ == "__main__":
    unittest.main()
