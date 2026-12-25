"""Start and stop of the local server behind a desktop window.

Used by ``lila desktop dev`` and by the packaged executable.
"""

import sys
import threading
import time
from typing import Any, Optional


def wait_until_ready(servers: list, errors: list, thread: threading.Thread, timeout: float = 15.0) -> bool:
    """True as soon as Uvicorn accepts connections; False if it failed or timed out.

    Asks the server object instead of the port: on Windows a refused connection
    takes as long as its timeout, which delayed the window.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if errors:
            return False
        if servers and servers[0].started:
            return True
        if not thread.is_alive():
            return False
        time.sleep(0.005)
    return False


def stop_server(servers: list, thread: Optional[threading.Thread], timeout: float = 5.0) -> bool:
    """Stops Uvicorn and waits for the app to close.

    The server runs in a daemon thread: without waiting, the process ended
    before the ``on_shutdown`` functions ran and the database was closed.
    """
    if servers:
        servers[0].should_exit = True
    if thread is None or not thread.is_alive():
        return True
    thread.join(timeout)
    return not thread.is_alive()


def release_instance_lock(handle: Any) -> None:
    """Lets the user open the app again once it has closed its database.

    The process can take a couple of seconds more to unload the window library,
    and until then a second start was ignored without a message.
    """
    if handle is None or handle is True:
        return
    try:
        if sys.platform == "win32":
            import ctypes

            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
        else:
            handle.close()
    except Exception:
        pass
