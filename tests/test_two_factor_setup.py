"""Google Authenticator from zero in a new project: QR code, first code, next sign-in."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "Test-Password-123"

FLOW = r'''
import re, sys
import main
from starlette.testclient import TestClient
from lila.core.two_factor import TwoFactor

PASSWORD = sys.argv[1]
client = TestClient(main.app, follow_redirects=False)
client.__enter__()

def page(path):
    response = client.get(path)
    token = re.search(r'name="csrf-token" content="([^"]+)"', response.text)
    return response, {"X-CSRF-Token": token.group(1) if token else ""}

def post(path, body, headers):
    return client.post(path, json=body, headers=headers)

def check(name, got, expected):
    assert got == expected, f"{name}: {got!r} != {expected!r}"

# Admin: the first sign-in asks to enrol
admin = {"username": "root", "password": PASSWORD}
data = post("/admin/login", admin, page("/admin/login")[1]).json()
check("admin mode", data["mode"], "setup")
screen, headers = page("/admin/login/2fa")
assert "<svg" in screen.text and data["secret"] in screen.text, "the page has no QR code"
check("panel before the code", client.get("/admin").status_code, 303)
check("wrong code", post("/admin/login/2fa", {"code": "000000"}, headers).status_code, 401)
done = post("/admin/login/2fa", {"code": TwoFactor.get_totp_code(data["secret"])}, headers)
check("admin enrol", (done.status_code, len(done.json()["backup_codes"])), (200, 8))
check("panel", client.get("/admin").status_code, 200)
client.cookies.clear()
check("admin next sign-in", post("/admin/login", admin, page("/admin/login")[1]).json()["mode"], "verify")
code = {"code": done.json()["backup_codes"][0]}
check("admin recovery code", post("/admin/login/2fa", code, page("/admin/login/2fa")[1]).status_code, 200)

# Users: optional, from the profile
client.cookies.clear()
user = {"email": "ana@example.com", "password": PASSWORD}
new = {**user, "name": "Ana", "password_2": PASSWORD}
check("register", post("/register", new, page("/register")[1]).status_code, 200)
client.cookies.clear()
check("login", post("/login", user, page("/login")[1]).status_code, 200)
_, headers = page("/profile")
data = post("/profile/2fa/setup", {}, headers).json()
assert data["qr_svg"].startswith("<svg"), "no QR code"
done = post("/profile/2fa/enable", {"code": TwoFactor.get_totp_code(data["secret"])}, headers)
check("user enrol", (done.status_code, len(done.json().get("backup_codes") or [])), (200, 8))
client.cookies.clear()
assert post("/login", user, page("/login")[1]).json().get("requires_2fa"), "the login does not ask for the code"
assert client.get("/dashboard").status_code != 200, "dashboard open without the code"
screen, headers = page("/login/2fa")
check("user recovery code", post("/login/2fa", {"code": done.json()["backup_codes"][0]}, headers).status_code, 200)
check("dashboard", client.get("/dashboard").status_code, 200)
client.__exit__(None, None, None)
print("FLOW OK")
'''


class TwoFactorSetupTests(unittest.TestCase):
    def test_new_project(self):
        project = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, project, True)
        drop = {"SECRET_KEY", "DB_TYPE", "DB_NAME", "ADMIN_2FA", "CACHE_DRIVER", "DEBUG"}
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env.update(PYTHONPATH=str(ROOT), PYTHONUTF8="1")

        def run(*args):
            result = subprocess.run(
                [sys.executable, "-W", "ignore", *args], cwd=project, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout[-3000:] + result.stderr[-3000:])
            return result.stdout

        run("-m", "lila.cli.main", "init", "--yes")
        run("-m", "lila.cli.main", "auth", "--yes")
        run("-m", "lila.cli.main", "admin", "--yes", "-u", "root", "-p", PASSWORD)
        self.assertIn("FLOW OK", run("-c", FLOW, PASSWORD))
        run("-m", "lila.cli.main", "i18n", "check", "--strict")


if __name__ == "__main__":
    unittest.main()
