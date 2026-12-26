"""Types in the forms of a project with a real browser (Chrome or Edge, headless).

    python tests/e2e/browser_forms.py http://127.0.0.1:8000

Requests over HTTP do not see a field that loses what is typed. Uses only
``websockets``, which Lila already installs. The project needs `lila auth`;
with `lila crud --model Product` (name, price, stock) it also tests the table.
"""

import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

from websockets.sync.client import connect

BROWSERS = (
    "google-chrome", "chromium", "chromium-browser", "chrome", "msedge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


class Browser:
    def __init__(self, port: int = int(os.environ.get("BROWSER_PORT", "9555"))):
        path = next(filter(None, (shutil.which(b) or (b if os.path.isfile(b) else None) for b in BROWSERS)), None)
        if not path:
            raise SystemExit("No Chrome or Edge found")
        self.profile = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.process = subprocess.Popen(
            [path, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={self.profile.name}",
             "--no-first-run", "--no-sandbox", "--window-size=1280,900", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for _ in range(100):
            try:
                pages = json.load(opener.open(f"http://127.0.0.1:{port}/json", timeout=2))
                target = next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page")
                break
            except Exception:
                time.sleep(0.2)
        else:
            raise SystemExit("The browser did not start")
        self.connection = connect(target, max_size=None, origin=None, proxy=None)
        self.socket = self.connection.__enter__()
        self.ids = itertools.count(1)
        self.errors = []
        for domain in ("Runtime", "Log", "Page"):
            self.command(f"{domain}.enable")

    def command(self, method: str, **params):
        number = next(self.ids)
        self.socket.send(json.dumps({"id": number, "method": method, "params": params}))
        while True:
            data = json.loads(self.socket.recv(timeout=30))
            if data.get("method") == "Runtime.exceptionThrown":
                detail = data["params"]["exceptionDetails"]
                self.errors.append(detail.get("exception", {}).get("description") or detail.get("text", ""))
            if data.get("method") == "Log.entryAdded" and data["params"]["entry"]["level"] == "error":
                entry = data["params"]["entry"]
                if entry.get("source") != "network":  # 401/422 are answers that the test provokes
                    self.errors.append(entry["text"])
            if data.get("id") == number:
                return data.get("result", {})

    def js(self, code: str):
        result = self.command("Runtime.evaluate", expression=code, awaitPromise=True, replMode=True, returnByValue=True)
        return result.get("result", {}).get("value")

    def wait(self, code: str, what: str, seconds: float = 12):
        end = time.time() + seconds
        while time.time() < end:
            if self.js(f"!!({code})"):
                return
            time.sleep(0.1)
        raise AssertionError(f"{what}\n  {self.js('location.pathname')}: {(self.js('document.body.innerText') or '')[:400]}")

    def go(self, url: str):
        self.command("Page.navigate", url=url)
        time.sleep(0.3)
        self.wait("document.readyState === 'complete' && document.body.innerText.length > 5", f"{url} did not load")
        time.sleep(0.3)

    def type(self, selector: str, text: str):
        """Clicks the field, types with the keyboard and checks that the text stays."""
        self.wait(f"document.querySelector({selector!r})", f"no field {selector}")
        self.js(f"(e => {{ e.focus(); e.select && e.select(); }})(document.querySelector({selector!r}))")
        self.command("Input.insertText", text=text)
        time.sleep(0.1)
        value = self.js(f"document.querySelector({selector!r}).value")
        assert value == text, f"{self.js('location.pathname')} {selector}: typed {text!r}, the field has {value!r}"

    def click(self, code: str):
        self.wait(code, f"nothing to click: {code}")
        self.js(f"({code}).click()")

    def close(self):
        try:
            self.command("Browser.close")
            self.process.wait(10)
        except Exception:
            self.process.kill()
        self.profile.cleanup()


SUBMIT = "document.querySelector('form [type=submit]')"
LOGOUT = """await (async () => { const t = document.querySelector('meta[name=csrf-token]')?.content || '';
  await fetch('/logout', {method: 'POST', headers: {'X-CSRF-Token': t}}); return true })()"""


def main(base: str) -> None:
    email, password = f"e2e{int(time.time())}@example.com", "Clave-Segura-1"
    browser = Browser()
    try:
        browser.go(f"{base}/register")
        for name, value in (("name", "Ana"), ("email", email), ("password", password), ("password_2", password)):
            browser.type(f"[name={name}]", value)
        browser.click(SUBMIT)
        browser.wait("location.pathname !== '/register'", "sign-up did not finish")
        print("PASS  sign-up")

        browser.js(LOGOUT)
        browser.go(f"{base}/login")
        browser.type("[name=email]", email)
        browser.type("[name=password]", "not-the-password")
        browser.click(SUBMIT)
        time.sleep(1)
        browser.wait("location.pathname === '/login'", "a wrong password was accepted")
        browser.type("[name=password]", password)
        browser.click(SUBMIT)
        browser.wait("location.pathname === '/dashboard'", "sign-in did not finish")
        print("PASS  sign-in")

        browser.go(f"{base}/profile")
        browser.type("[name=name]", "Ana Maria")
        print("PASS  profile")

        browser.js(LOGOUT)
        browser.go(f"{base}/forgot-password")
        browser.type("[name=email]", email)
        browser.click(SUBMIT)
        print("PASS  forgotten password")

        if browser.js("await fetch('/product').then(r => r.status === 200)"):
            browser.go(f"{base}/product")
            browser.click("[...document.querySelectorAll('button')].find(b => /new|nuev/i.test(b.innerText) && b.offsetParent)")
            title = f"Mate {int(time.time())}"
            browser.type("[name=name]", title)
            browser.type("[name=price]", "12.5")
            browser.type("[name=stock]", "3")
            browser.click("[...document.querySelectorAll('form [type=submit]')].find(b => b.offsetParent)")
            found = f"fetch('/api/product?page=1&search=' + encodeURIComponent({title!r})).then(r => r.json()).then(d => d.total === 1)"
            browser.wait(f"await {found}", "the new row was not saved")
            print("PASS  table: new row")
        assert not browser.errors, "Console errors:\n" + "\n".join(browser.errors)
        print("PASS  console without errors")
    finally:
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/"))
