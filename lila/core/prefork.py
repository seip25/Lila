"""Production server start: loads the app once and forks the workers (Linux).

Uvicorn starts every worker from zero, so each one keeps its own copy of
Python, SQLAlchemy, Pydantic and the app. Here the parent imports everything,
freezes it (``gc.freeze``) and forks: the workers share those pages and only
pay for what they change. Two workers of an empty project go from ~190 MB to
~100 MB of real memory (PSS).

``run_server`` falls back to ``uvicorn.run`` with one worker, outside Linux,
with ``LILA_PRELOAD=False`` or when importing the app left threads running
(a forked process does not keep them).
"""

import atexit
import gc
import os
import signal
import sys
import threading
import time
from typing import Any, Dict, Optional

_STARTUP_FAILURE = 3  # same exit code as uvicorn
_QUICK_DEATH = 2.0  # a worker that lives less than this counts as a failed start
_MAX_QUICK_DEATHS = 5


def _say(message: str) -> None:
    print(f"[Lila] {message}", file=sys.stderr, flush=True)


def _can_preload(preload: Optional[bool]) -> bool:
    if preload is None:
        from lila.core.config import ENV_CONFIG

        preload = ENV_CONFIG.get_bool("LILA_PRELOAD", True)
    return bool(preload) and sys.platform.startswith("linux") and hasattr(os, "fork")


def _release_before_fork() -> None:
    """Closes what must never be shared with a child: SQLite handles and loops."""
    import asyncio

    from lila.core import system_db
    from lila.core.cache import Cache
    from lila.core.database import _DATABASES

    Cache._close_sqlite_local()
    system_db.close_all()

    for database in list(_DATABASES):
        if not database._connected:
            continue
        try:
            if database.is_async:
                # On the loop that opened the connections (import-time queries).
                database.run_sync(database.engine.dispose())
                loop, database._sync_loop = database._sync_loop, None
                loop.close()
                asyncio.set_event_loop(None)
            else:
                database.engine.dispose()
        except Exception as exc:
            _say(f"could not close {database.type} before starting the workers: {exc}")


def _die_with_parent(parent: int) -> None:
    """The kernel stops this worker if the parent is killed (no orphans)."""
    try:
        import ctypes

        ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        return
    if os.getppid() != parent:
        os._exit(0)


def _worker(config: Any, sock: Any, parent: int) -> None:
    code = 1
    try:
        signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        os.setpgrp()  # Ctrl+C reaches the parent only, which stops the workers in order
        # Uvicorn repeats the signal after its clean shutdown: ignore that one.
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: None)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        _die_with_parent(parent)
        import uvicorn

        server = uvicorn.Server(config)
        server.run(sockets=[sock])
        code = 0 if server.started else _STARTUP_FAILURE
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    except BaseException:
        import traceback

        traceback.print_exc()
    finally:
        try:
            atexit._run_exitfuncs()  # flushes logs, leaves the shared cache
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            os._exit(code)


class _Supervisor:
    def __init__(self, config: Any, sock: Any, workers: int, grace: float):
        self.config = config
        self.sock = sock
        self.workers = workers
        self.grace = grace
        self.children: Dict[int, float] = {}
        self.stopping = False

    def _spawn(self) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        parent = os.getpid()
        pid = os.fork()
        if pid == 0:
            _worker(self.config, self.sock, parent)
        self.children[pid] = time.monotonic()

    def _signal_all(self, number: int) -> None:
        for pid in list(self.children):
            try:
                os.kill(pid, number)
            except ProcessLookupError:
                pass

    def _reap(self) -> list:
        """(pid, exit code, seconds alive) of the workers that ended."""
        ended = []
        for pid, born in list(self.children.items()):
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                done, status = pid, 0
            if done:
                del self.children[pid]
                ended.append((pid, os.waitstatus_to_exitcode(status), time.monotonic() - born))
        return ended

    def _stop(self, *_: Any) -> None:
        self.stopping = True

    def run(self) -> int:
        previous = {number: signal.signal(number, self._stop) for number in (signal.SIGTERM, signal.SIGINT)}
        # Only here to interrupt the wait below as soon as a worker ends.
        previous[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, lambda *_: None)
        quick, code = 0, 0
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_w, False)
        old_fd = signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
        import select

        try:
            for _ in range(self.workers):
                self._spawn()
            while not self.stopping:
                if select.select([wake_r], [], [], 5.0)[0]:
                    os.read(wake_r, 4096)
                for pid, exit_code, alive in self._reap():
                    if self.stopping:
                        break
                    if exit_code == _STARTUP_FAILURE:
                        _say("the application failed to start")
                        self.stopping, code = True, _STARTUP_FAILURE
                        break
                    quick = quick + 1 if alive < _QUICK_DEATH else 0
                    if quick >= _MAX_QUICK_DEATHS:
                        _say("the workers keep ending right after they start; giving up")
                        self.stopping, code = True, 1
                        break
                    _say(f"worker {pid} ended (code {exit_code}); starting another one")
                    self._spawn()
        finally:
            self._signal_all(signal.SIGTERM)
            deadline = time.monotonic() + self.grace + 5
            while self.children and time.monotonic() < deadline:
                self._reap()
                time.sleep(0.02)
            self._signal_all(signal.SIGKILL)
            while self.children:
                self._reap()
                time.sleep(0.01)
            signal.set_wakeup_fd(old_fd)
            os.close(wake_r)
            os.close(wake_w)
            for number, handler in previous.items():
                signal.signal(number, handler)
        return code


def run_server(app: Any = "main:app", *, workers: int = 1, preload: Optional[bool] = None, **options: Any) -> None:
    """``uvicorn.run`` for production, sharing memory between workers when possible.

    ``options`` are Uvicorn's (``host``, ``port``, ``log_level``...).
    """
    import uvicorn

    workers = max(1, int(workers or 1))
    os.environ["LILA_WORKERS"] = str(workers)  # tells CACHE_DRIVER=auto whether it must share
    if workers == 1 or not _can_preload(preload):
        uvicorn.run(app, workers=workers, **options)
        return

    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    threads = threading.active_count()
    config = uvicorn.Config(app, workers=workers, **options)
    config.load()
    _release_before_fork()
    if threading.active_count() > threads:
        names = ", ".join(t.name for t in threading.enumerate() if t is not threading.main_thread())
        _say(f"the app starts threads when it is imported ({names}): each worker loads its own copy")
        uvicorn.run(app, workers=workers, **options)
        return

    sock = config.bind_socket()
    gc.collect()
    gc.freeze()  # keeps the collector from touching (and copying) the shared pages
    try:
        code = _Supervisor(config, sock, workers, float(options.get("timeout_graceful_shutdown") or 5)).run()
    finally:
        sock.close()
        gc.unfreeze()
    if code:
        sys.exit(code)


if __name__ == "__main__":  # ``lila run`` replaces itself with this process
    import json

    from lila.core.prefork import run_server as _run_server

    _run_server(**json.loads(sys.argv[1]))
