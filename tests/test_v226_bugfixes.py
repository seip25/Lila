import asyncio
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from pydantic import BaseModel as PydanticBaseModel
from sqlalchemy import Column, Integer, String
from starlette.testclient import TestClient

from lila.core.app import App
from lila.core.auth import JWT, get_token
from lila.core.base_model import BaseModel
from lila.core.cache import Cache
from lila.core.config import get_data_path
from lila.core.database import Database
from lila.core.desktop_bridge import download_verified, notify
from lila.core.desktop_lan import DesktopLanGateway
from lila.core.migrations import apply_async, plan_async
from lila.core.react import _head_payload, make_spa_handler
from lila.core.routing import Router
from lila.core.security import Security
from lila.core.session import Session
from lila.core.sse import format_event
from lila.core.static import LilaStaticFiles, _encoded_etag
from lila.core.templates import _wrap_page_source, asset, clear_asset_cache, public
from lila.core.ui import render_form, render_pagination
from lila.testing import temp_database


class V226BugfixesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Cache.configure("memory")
        Cache.clear(include_sessions=True)

    def test_security_is_safe_path_blocks_traversal_cross_platform(self):
        self.assertFalse(Security.is_safe_path("../secret.txt"))
        self.assertFalse(Security.is_safe_path("..\\secret.txt"))
        self.assertFalse(Security.is_safe_path("a/../../secret.txt"))
        self.assertFalse(Security.is_safe_path("/etc/passwd"))
        self.assertTrue(Security.is_safe_path("uploads/avatar.png"))

    def test_get_token_rejects_refresh_tokens(self):
        pair = JWT.issue_pair({"user_id": 42}, access_minutes=5, refresh_days=1)
        access_data = get_token(f"Bearer {pair['access_token']}")
        self.assertIsInstance(access_data, dict)
        self.assertEqual(access_data["user_id"], 42)
        refresh_res = get_token(f"Bearer {pair['refresh_token']}")
        self.assertEqual(getattr(refresh_res, "status_code", None), 401)

    def test_global_csrf_middleware_enforces_form_posts(self):
        router = Router()

        @router.post("/submit")
        async def submit(request):
            return {"ok": True}

        @router.get("/token")
        async def get_tok(request):
            from lila.core.csrf import CSRF

            tok = CSRF.generate(request)
            from lila.core.responses import JSONResponse

            res = JSONResponse({"csrf": tok})
            res.set_cookie("_csrf", CSRF.sign(tok), httponly=True, path="/")
            return res

        app = App(routes=[router], debug=False, csrf=True, rate_limit=None, csp=False)
        with TestClient(app) as client:
            blocked = client.post(
                "/submit",
                data={"name": "alice"},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(blocked.status_code, 403)

            tok = client.get("/token").json()["csrf"]
            allowed = client.post("/submit", data={"name": "alice", "_csrf": tok})
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.json(), {"ok": True})

    async def test_session_zero_max_age_expires_and_delete_clears_auth_fallback(self):
        from lila.core.responses import JSONResponse

        router = Router()

        @router.get("/set-zero")
        async def set_zero(request):
            res = JSONResponse({"ok": True})
            await Session.set_async({"id": 1}, res, max_age=0)
            return res

        @router.get("/set-auth")
        async def set_auth(request):
            res = JSONResponse({"ok": True})
            await Session.set_async({"id": 9}, res, cookie_name="auth")
            return res

        @router.get("/read")
        async def read(request):
            return {"user": await Session.get_async(request)}

        @router.post("/logout")
        async def logout(request):
            res = JSONResponse({"ok": True})
            await Session.delete_async(request, res)
            return res

        app = App(routes=[router], debug=False, rate_limit=None, csp=False)
        with TestClient(app) as client:
            client.get("/set-zero")
            self.assertIsNone(client.get("/read").json()["user"])

            client.get("/set-auth")
            self.assertEqual(client.get("/read").json()["user"], {"id": 9})
            client.post("/logout")
            self.assertIsNone(client.get("/read").json()["user"])

    def test_health_not_shadowed_by_root_spa(self):
        router = Router()
        router.spa("/")
        app = App(routes=[router], debug=False, rate_limit=None, csp=False)
        with TestClient(app) as client:
            res = client.get("/health")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"status": "ok"})

    def test_static_encoded_etag_and_304(self):
        self.assertEqual(_encoded_etag('"abc123"', "gzip"), '"abc123-gzip"')
        self.assertEqual(_encoded_etag('W/"abc123"', "br"), 'W/"abc123-br"')
        tmp = tempfile.mkdtemp()
        try:
            js_path = os.path.join(tmp, "app.js")
            with open(js_path, "wb") as fh:
                fh.write(b"console.log('hello');\n" * 60)
            router = Router()
            app = App(routes=[router], debug=False, rate_limit=None, csp=False)
            app.mount("/assets", LilaStaticFiles(directory=tmp), name="assets")
            with TestClient(app) as client:
                first = client.get("/assets/app.js", headers={"Accept-Encoding": "gzip"})
                self.assertEqual(first.status_code, 200)
                etag = first.headers["etag"]
                self.assertTrue(etag.startswith('"') and etag.endswith('-gzip"'))
                second = client.get(
                    "/assets/app.js",
                    headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
                )
                self.assertEqual(second.status_code, 304)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cache_file_incr_preserves_ttl_and_memory_overwrite_evicts(self):
        tmp = tempfile.mkdtemp()
        try:
            Cache.configure("file", {"dir": tmp})
            self.assertEqual(Cache.incr("rl:ip", ttl=60), 1)
            path = Cache._file_path("rl:ip")
            import json

            with open(path, "r", encoding="utf-8") as fh:
                exp1 = json.load(fh)["exp"]
            self.assertEqual(Cache.incr("rl:ip", ttl=60), 2)
            with open(path, "r", encoding="utf-8") as fh:
                exp2 = json.load(fh)["exp"]
            self.assertEqual(exp1, exp2)
        finally:
            Cache.configure("memory")
            shutil.rmtree(tmp, ignore_errors=True)

        old_max = Cache._MAX_BYTES
        try:
            Cache.clear(include_sessions=True)
            Cache._MAX_BYTES = 350
            Cache.set("k1", "a" * 50, ttl=60)
            Cache.set("k2", "b" * 50, ttl=60)
            Cache.set("k2", "c" * 160, ttl=60)
            self.assertLessEqual(Cache._DATA.total_bytes, 350)
            self.assertIsNone(Cache.get("k1"))
        finally:
            Cache._MAX_BYTES = old_max
            Cache.clear(include_sessions=True)

    def test_sse_format_event_strips_cr_and_lf(self):
        raw = format_event("ok", event="ev\r\ndata: evil", id="1\r\n2")
        text = raw.decode("utf-8")
        self.assertNotIn("\r", text)
        self.assertIn("event: ev  data: evil\n", text)
        self.assertIn("id: 1  2\n", text)

    async def test_basemodel_sync_get_by_id_and_escaped_contains(self):
        class Product(BaseModel):
            __tablename__ = "v226_products"
            id = Column(Integer, primary_key=True, autoincrement=True)
            name = Column(String(100), nullable=False)
            active = Column(Integer, nullable=False, default=1)

        tmp = tempfile.mkdtemp()
        try:
            db_path = os.path.join(tmp, "sync.sqlite")
            sync_db = Database({"type": "sqlite", "database": db_path, "is_async": False})
            sync_db.connect()
            Product.metadata.create_all(sync_db.engine)
            Product._connection = sync_db
            inserted = Product.insert(name="100% pure_item")
            fetched = Product.get_by_id(inserted["id"])
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched["name"], "100% pure_item")
            sync_db.engine.dispose()
        finally:
            Product._connection = None
            shutil.rmtree(tmp, ignore_errors=True)

        async with temp_database(Product):
            await Product.insert_async(name="100% cotton")
            await Product.insert_async(name="1000 items")
            matches = await Product.get_all_async(name__contains="100%")
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["name"], "100% cotton")

    async def test_migrations_apply_async_auto_connects(self):
        tmp = tempfile.mkdtemp()
        try:
            db_path = os.path.join(tmp, "auto_mig.sqlite")
            db = Database({"type": "sqlite", "database": db_path, "is_async": True})
            from sqlalchemy import MetaData, Table

            meta = MetaData()
            Table("v226_items", meta, Column("id", Integer, primary_key=True))
            ops = await plan_async(db, metadata=meta)
            # Simulate unconnected db before apply_async
            await db.engine.dispose()
            db.engine = None
            db._connected = False
            applied = await apply_async(db, ops, metadata=meta)
            self.assertTrue(any(op["kind"] == "create_table" for op in applied))
            await db.engine.dispose()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_templates_public_cache_asset_markup_and_wrap_page_source(self):
        tmp = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(tmp)
            os.makedirs("public/css", exist_ok=True)
            os.makedirs("app/cache", exist_ok=True)
            with open("public/css/app.min.css", "w", encoding="utf-8") as fh:
                fh.write("body{}")
            with open("app/cache/assets_manifest.json", "w", encoding="utf-8") as fh:
                fh.write('{"css/app.css": "css/app.min.css"}')
            clear_asset_cache()
            first = public("css/app.css")
            self.assertIn("/css/app.min.css", first)
            os.remove("public/css/app.min.css")
            # Cache hit under original key returns same URL without re-statting
            self.assertEqual(public("css/app.css"), first)
            tag = asset("css/app.css")
            self.assertTrue(hasattr(tag, "__html__"))
            self.assertIn('<link rel="stylesheet"', str(tag))
        finally:
            os.chdir(cwd)
            clear_asset_cache()
            shutil.rmtree(tmp, ignore_errors=True)

        wrapped = _wrap_page_source("{# <html> #}<p>Example: <code>&lt;html&gt;</code><html></p>")
        self.assertTrue(wrapped.startswith("{% extends layout %}"))

    def test_ui_form_unique_ids_static_grid_and_multivalue_pagination(self):
        class Demo(PydanticBaseModel):
            email: str

        html_a = str(render_form(Demo, id="a", columns=3))
        html_b = str(render_form(Demo, id="b", columns=3))
        self.assertIn('id="a-email"', html_a)
        self.assertIn('id="b-email"', html_b)
        self.assertIn("md:grid-cols-3", html_a)

        from starlette.datastructures import QueryParams

        req = SimpleNamespace(
            query_params=QueryParams([("tag", "a"), ("tag", "b"), ("page", "1")]),
            url=SimpleNamespace(path="/items"),
        )
        pag = str(render_pagination({"page": 1, "pages": 2}, req))
        self.assertIn("tag=a&amp;tag=b&amp;page=2", pag)

    def test_react_spa_allows_dotted_paths_and_head_includes_assets(self):
        head = _head_payload({"title": "T", "styles": ["a.css"], "scripts": ["b.js"]}, None, "en")
        self.assertEqual(head["styles"], ["a.css"])
        self.assertEqual(head["scripts"], ["b.js"])

        router = Router()
        router.spa("/app")
        app = App(routes=[router], debug=False, rate_limit=None, csp=False)
        with mock.patch("lila.core.react.react_render", return_value={"spa": True}) as mocked:
            handler = make_spa_handler("/app")
            req_user = SimpleNamespace(
                url=SimpleNamespace(path="/app/users/john.doe", query=""),
                headers={"accept": "text/html"},
            )
            res_user = asyncio.run(handler(req_user))
            self.assertEqual(res_user, {"spa": True})
            self.assertTrue(mocked.called)

            req_asset = SimpleNamespace(
                url=SimpleNamespace(path="/app/missing.js", query=""),
                headers={"accept": "text/html"},
            )
            res_asset = asyncio.run(handler(req_asset))
            self.assertEqual(res_asset.status_code, 404)

    def test_desktop_fixes_notify_download_lan_and_xdg_data_dir(self):
        with mock.patch("lila.core.desktop_bridge.sys.platform", "win32"), mock.patch(
            "lila.core.desktop_bridge.subprocess.Popen"
        ) as popen:
            self.assertTrue(notify("Test $(calc)", "It's $env:SECRET"))
            cmd = popen.call_args[0][0]
            ps_script = cmd[-1]
            self.assertIn("'Test $(calc)'", ps_script)
            self.assertIn("'It''s $env:SECRET'", ps_script)

        with self.assertRaises(ValueError):
            download_verified("ftp://example.com/a.msi", "0" * 64)
        with mock.patch("lila.core.desktop_bridge._open_url", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                download_verified("http://localhost:8000/a.msi", "0" * 64)

        gw = DesktopLanGateway(target_port=8000, deny=["/admin"])
        self.assertFalse(gw._path_allowed("/public/../admin"))
        self.assertFalse(gw._path_allowed("/public/%2e%2e/admin"))
        self.assertTrue(gw._path_allowed("/public/app.css"))

        import lila.core.config as cfg

        old_base = cfg._FROZEN_DATA_BASE
        old_loaded = cfg.ConfigLoader._loaded
        old_data = dict(cfg.ConfigLoader._data)
        try:
            cfg._FROZEN_DATA_BASE = None
            cfg.ConfigLoader._loaded = True
            cfg.ConfigLoader._data["TITLE_PROJECT"] = "MyAccounting"
            with mock.patch.object(cfg.sys, "frozen", True, create=True), mock.patch.object(
                cfg.sys, "platform", "linux"
            ), mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/tmp/xdg-root"}, clear=False), mock.patch(
                "lila.core.config.os.makedirs"
            ):
                path = get_data_path("app.sqlite")
                self.assertTrue(path.startswith(os.path.join("/tmp/xdg-root", "MyAccounting")))
        finally:
            cfg._FROZEN_DATA_BASE = old_base
            cfg.ConfigLoader._loaded = old_loaded
            cfg.ConfigLoader._data = old_data


if __name__ == "__main__":
    unittest.main()
