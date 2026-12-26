"""`lila auth --views`: every combination must work without links or routes to what was left out."""
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from typer.testing import CliRunner

from lila.cli import auth
from lila.cli._prompts import ask_many, parse_many

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "lila" / "cli" / "auth"
PASSWORD = "Test-Password-123"
# Path of each view; it may only appear in projects that include it.
PATHS = {
    "register": ["/register"],
    "password": ["/forgot-password", "/change-password"],
    "dashboard": ["/dashboard"],
    "profile": ["/profile"],
}

FLOW = r'''
import re, sys
import main
from starlette.testclient import TestClient

password, views = sys.argv[1], sys.argv[2].split(",")
home = "/dashboard" if "dashboard" in views else "/profile" if "profile" in views else "/"
client = TestClient(main.app, follow_redirects=False)
client.__enter__()
page = client.get("/login")
assert page.status_code == 200, page.text[:500]
for name, path in {"register": "/register", "password": "/forgot-password"}.items():
    assert (client.get(path).status_code == 200) == (name in views), path
    assert (f'href="{path}"' in page.text) == (name in views), path
for name in ("dashboard", "profile"):  # private: redirects to the login, or does not exist
    assert client.get(f"/{name}").status_code == (303 if name in views else 404), name
assert f'data-redirect="{home}"' in page.text, "wrong page after signing in"
assert client.get("/api/auth/me").json()["register_enabled"] == ("register" in views)
token = re.search(r'name="csrf-token" content="([^"]+)"', page.text).group(1)
body = {"email": "ana@example.com", "password": password}
answer = client.post("/login", json=body, headers={"X-CSRF-Token": token})
assert answer.status_code == 200, answer.text
assert client.get("/login").headers["location"] == home
landing = client.get(home)
assert landing.status_code == 200, landing.text[:500]
for link in set(re.findall(r'(?:href|action)="(/[a-z-]+)', landing.text)):
    if link in ("/dashboard", "/profile", "/register", "/logout", "/login", "/delete-account"):
        assert client.get(link).status_code != 404 or link == "/delete-account", f"dead link {link}"
client.__exit__(None, None, None)
print("FLOW OK")
'''


def combinations():
    optional = [v for v in auth.ALL_VIEWS if v != "login"]
    for size in range(len(optional) + 1):
        for chosen in itertools.combinations(optional, size):
            yield ["login", *chosen]


class ChoiceTests(unittest.TestCase):
    def test_what_can_be_typed(self):
        self.assertEqual(auth.parse_views(None), auth.ALL_VIEWS)
        self.assertEqual(auth.parse_views("all"), auth.ALL_VIEWS)
        for raw in ("login,dashboard,profile", "profile / dashboard", "4 5", "Dashboard, 5"):
            self.assertEqual(auth.parse_views(raw), ["login", "dashboard", "profile"], raw)
        self.assertEqual(auth.parse_views("login"), ["login"])
        with self.assertRaises(ValueError):
            parse_many("login,nope", auth.ALL_VIEWS)
        with self.assertRaises(ValueError):
            parse_many("9", auth.ALL_VIEWS)

    def test_the_menu_asks_again_after_a_mistake(self):
        with mock.patch("lila.cli._prompts.ask_text", side_effect=["nope", "1,4"]):
            self.assertEqual(ask_many("Views", auth.VIEWS), ["login", "dashboard"])


class GeneratedFilesTests(unittest.TestCase):
    def test_no_combination_mentions_a_view_that_was_left_out(self):
        files = [p for p in SOURCES.rglob("*") if p.suffix in (".py", ".jinja", ".tsx") and "models" not in p.parts]
        self.assertGreater(len(files), 20)
        for views in combinations():
            private = {"dashboard", "profile"} & set(views)
            for path in files:
                if not auth.is_included(path.name, views):
                    continue
                if not private and path.name in ("AppShell.tsx", "authenticated_init.py"):
                    continue  # not generated
                text = auth.adapt_to_views(path.read_text(encoding="utf-8"), views)
                where = f"{path.name} with {views}"
                self.assertNotRegex(text, r"(?m)^\s*(#|//|\{#|\{/\*)\s*/?view\b", where)
                for view, urls in PATHS.items():
                    if view not in views:
                        for url in urls:
                            self.assertNotRegex(text, rf"[\"']{re.escape(url)}[\"'/#]", where)
                if path.suffix == ".py":
                    compile(text, where, "exec")
                    auth.reactify_route(path.name, text)

    def test_all_the_views_change_nothing_but_the_marks(self):
        for path in SOURCES.rglob("*.jinja"):
            source = path.read_text(encoding="utf-8")
            kept = [line for line in source.splitlines() if not re.search(r"\{# /?view", line)]
            self.assertEqual(auth.adapt_to_views(source, auth.ALL_VIEWS).splitlines(), kept, path.name)


class NewProjectTests(unittest.TestCase):
    def run_in(self, project, *args, code=0):
        drop = {"SECRET_KEY", "DB_TYPE", "DB_NAME", "CACHE_DRIVER", "DEBUG"}
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env.update(PYTHONPATH=str(ROOT), PYTHONUTF8="1")
        result = subprocess.run(
            [sys.executable, "-W", "ignore", *args], cwd=project, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(result.returncode, code, result.stdout[-3000:] + result.stderr[-3000:])
        return result.stdout

    def project(self, views):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        cli = ("-m", "lila.cli.main")
        self.run_in(folder, *cli, "init", "--yes")
        self.run_in(folder, *cli, "auth", "--yes", "--views", views)
        user = (*cli, "auth", "user", "--email", "Ana@example.com")
        self.run_in(folder, *user, "--password", "First-Password-1")
        self.run_in(folder, *user, "--password", PASSWORD, code=1)  # it exists: not overwritten
        self.run_in(folder, *user, "--password", PASSWORD, "--reset")
        self.assertIn("FLOW OK", self.run_in(folder, "-c", FLOW, PASSWORD, views))

    def test_sign_in_and_home_page(self):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.project, ["login", "login,dashboard,profile", "login,password,profile", "login,register,dashboard"]))

    def test_unknown_view_writes_nothing(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder)
        Path("main.py").touch()
        Path("app").mkdir()
        result = CliRunner().invoke(auth.app, ["--views", "login,nope", "--yes"])
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(sorted(os.listdir(".")), ["app", "main.py"])


class OAuthSignUpTests(unittest.TestCase):
    def test_without_sign_up_a_new_email_does_not_create_a_user(self):
        from starlette.testclient import TestClient

        from lila.core.app import App
        from lila.core.oauth import OAuth
        from lila.core.routing import Router

        created = []

        class Users:
            @classmethod
            async def get_all_async(cls, **_):
                return []

            @classmethod
            async def insert_async(cls, **values):
                created.append(values)
                return {"id": 1, **values}

        async def profile(*_, **__):
            return {"id": "1", "email": "new@example.com", "email_verified": True, "name": "New"}

        for allow, target in ((False, "/login?error=account_not_found"), (True, "/home")):
            router = Router()
            OAuth.mount_routes(router, user_model=Users, redirect_to="/home", allow_signup=allow)
            client = TestClient(App(routes=[router], debug=False, rate_limit=None), follow_redirects=False)
            client.cookies.set("_oauth_state_google", "abc.verifier")
            with mock.patch.object(OAuth, "exchange_code", side_effect=profile):
                answer = client.get("/auth/google/callback?code=x&state=abc")
            self.assertEqual(answer.headers["location"], target)
            self.assertEqual(len(created), int(allow))


if __name__ == "__main__":
    unittest.main()
