"""Regression tests for the bugs fixed in Lila 2.2.9."""

import importlib.util
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import Column, Integer, String
from starlette.testclient import TestClient

from lila.core import templates as tpl
from lila.core.app import App
from lila.core.base_model import BaseModel
from lila.core.database import Database
from lila.core.responses import Response
from lila.core.routing import Router
from lila.core.static import LilaStaticFiles
from lila.core.templates import render
from lila.core.typescript import discover_routes

tpl.jinja_env.loader.inner = ChoiceLoader([
    DictLoader({
        "components/v229_probe.jinja": "<section{{ attrs }}><h3>{{ title }}</h3>{{ slot }}</section>",
        "components/v229_plain.jinja": "<span{{ attrs }}>{{ slot }}</span>",
        "v229/titles.jinja": (
            '<div id="card"><x-card title="Report">Body</x-card></div>'
            '<div id="modal"><x-modal id="m1" title="Confirm">Body</x-modal></div>'
            '<div id="probe"><x-v229_probe title="Hello {{ name }}" data-k="id-{{ n }}">x</x-v229_probe></div>'
            '<div id="plain"><x-v229_plain title="Tooltip">y</x-v229_plain></div>'
            '<div id="dyn"><x-card :title="name">z</x-card></div>'
        ),
        "v229/form.jinja": (
            '<x-form action="/a" class="space-y-6"><x-input name="pwd" type="password" password-toggle /></x-form>'
            '<x-form action="/b"></x-form>'
        ),
    }),
    tpl.jinja_env.loader.inner,
])
tpl.jinja_env.cache.clear()
if tpl.jinja_env.bytecode_cache is not None:
    tpl.jinja_env.bytecode_cache.clear()


def _app(router):
    return App(routes=[router], debug=False, rate_limit=None, csp=False, gzip=False)


class ComponentTitleTests(unittest.TestCase):
    def setUp(self):
        router = Router()

        @router.get("/titles")
        async def titles(request):
            return render(request, "v229/titles", {"name": "Ana", "n": 7})

        @router.get("/form")
        async def form(request):
            return render(request, "v229/form")

        self.client = TestClient(_app(router))

    def _section(self, html, anchor):
        start = html.index(f'<div id="{anchor}">')
        return html[start:html.index("</div>", start + 1)]

    def test_title_is_a_prop_when_the_component_uses_it(self):
        html = self.client.get("/titles").text
        card = self._section(html, "card")
        self.assertIn(">Report</h3>", card)
        self.assertNotIn('title="Report"', card)
        modal = html[html.index('<div id="modal">'):html.index("</dialog>")]
        self.assertIn(">Confirm</h3>", modal)
        self.assertNotIn('title="Confirm"', modal)
        self.assertIn(">Ana</h3>", self._section(html, "dyn"))

    def test_title_stays_an_html_attribute_otherwise(self):
        html = self.client.get("/titles").text
        self.assertIn('<span title="Tooltip">y</span>', html)

    def test_literal_props_and_attrs_interpolate_jinja(self):
        html = self.client.get("/titles").text
        probe = self._section(html, "probe")
        self.assertIn("<h3>Hello Ana</h3>", probe)
        self.assertIn('data-k="id-7"', probe)

    def test_password_toggle_and_form_classes(self):
        html = self.client.get("/form").text
        self.assertIn("data-password-toggle", html)
        self.assertIn('class="space-y-6"', html)
        self.assertNotIn("space-y-4 space-y-6", html)
        self.assertIn('class="space-y-4"', html)  # default kept without a caller class

    def test_client_toggle_falls_back_to_the_sibling_input(self):
        path = os.path.join(os.path.dirname(__file__), "..", "lila", "public", "js", "lila-client.js")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn('lilaTargets(pwd.getAttribute("data-password-toggle"), sibling)', source)


class RouteCacheResponseTests(unittest.TestCase):
    def test_binary_body_status_and_headers_survive_the_cache(self):
        router = Router()
        payload = bytes(range(256))
        calls = []

        @router.get("/img", cache=60, cache_public=True)
        async def img(request):
            calls.append(1)
            return Response(
                payload,
                media_type="image/png",
                headers={"Content-Disposition": "attachment; filename=x.png", "X-Custom": "1"},
            )

        with TestClient(_app(router)) as client:
            first = client.get("/img")
            second = client.get("/img")
        self.assertEqual(len(calls), 1)
        for res in (first, second):
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, payload)
            self.assertEqual(res.headers.get("content-disposition"), "attachment; filename=x.png")
            self.assertEqual(res.headers.get("x-custom"), "1")
            self.assertEqual(res.headers.get("content-type"), "image/png")


class SyncSoftDeleteFilterTests(unittest.TestCase):
    def test_explicit_active_filters_on_sync_connections(self):
        tmp = tempfile.mkdtemp()
        db = Database({"type": "sqlite", "database": os.path.join(tmp, "sync229"), "is_async": False})
        db.connect()

        class SyncItem229(BaseModel):
            __tablename__ = "sync_items_229"
            id = Column(Integer, primary_key=True, autoincrement=True)
            name = Column(String(50))
            active = Column(Integer, nullable=False, default=1)

        SyncItem229._connection = db
        SyncItem229.__table__.create(db.engine, checkfirst=True)
        SyncItem229.insert(name="a")
        SyncItem229.insert(name="b")
        SyncItem229.delete(1)

        self.assertEqual([r["id"] for r in SyncItem229.get_all()], [2])
        self.assertEqual([r["id"] for r in SyncItem229.get_all(active=0)], [1])
        self.assertEqual(sorted(r["id"] for r in SyncItem229.get_all(active__in=[0, 1])), [1, 2])


class RouteNamesTests(unittest.TestCase):
    def test_colliding_route_names_are_never_dropped(self):
        def make(path):
            async def api_list(request):
                return []
            return api_list

        router = Router()
        for model in ("users", "products", "orders", "invoices"):
            router.get(f"/admin/api/{model}")(make(model))
            router.get(f"/admin/api/{model}/{{id:int}}")(make(model))
        app = _app(router)
        items = discover_routes(app)
        paths = sorted(i["path"] for i in items if i["path"].startswith("/admin/api/"))
        self.assertEqual(len(paths), 8)
        names = [i["name"] for i in items]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("api_list", names)
        self.assertIn("api_list.admin_api_orders", names)


class StaticMissingDirectoryTests(unittest.TestCase):
    def test_mount_without_directory_answers_404(self):
        tmp = tempfile.mkdtemp()
        missing = os.path.join(tmp, "css")
        from starlette.applications import Starlette
        from starlette.routing import Mount

        app = Starlette(routes=[Mount("/css", app=LilaStaticFiles(directory=missing, check_dir=False))])
        with TestClient(app, raise_server_exceptions=True) as client:
            self.assertEqual(client.get("/css/lila.css").status_code, 404)
            os.makedirs(missing)
            with open(os.path.join(missing, "lila.css"), "w", encoding="utf-8") as fh:
                fh.write("body{}")
            self.assertEqual(client.get("/css/lila.css").status_code, 200)


class FaviconEtagTests(unittest.TestCase):
    def test_favicon_honours_if_none_match(self):
        with TestClient(_app(Router())) as client:
            first = client.get("/favicon.ico")
            self.assertEqual(first.status_code, 200)
            etag = first.headers.get("etag")
            self.assertTrue(etag)
            self.assertEqual(client.get("/favicon.ico", headers={"If-None-Match": etag}).status_code, 304)


class CrudScaffoldBodyTests(unittest.TestCase):
    def test_generated_api_requires_body_and_not_null_columns(self):
        from lila.cli.scaffold_crud import generate_api_route_file, generate_html_template

        source = generate_api_route_file(
            "Product", "product", "products", ["id", "name", "sku", "active"],
            {"id": int, "name": str, "sku": str, "active": int}, required={"name"},
        )
        self.assertIn("    name: str\n", source)
        self.assertIn("    sku: Optional[str] = None", source)
        self.assertIn("data: ProductCreate):", source)
        self.assertIn("data: ProductUpdate):", source)
        self.assertNotIn("request.state.data.model_dump", source)
        self.assertIn("Nothing to update", source)
        compile(source, "product.py", "exec")

        html = generate_html_template("Product", "product", ["id", "name", "sku"], required={"name"})
        self.assertIn('<x-input name="name" id="field_name" type="text" label="Name" required />', html)
        self.assertIn('<x-input name="sku" id="field_sku" type="text" label="Sku" />', html)

    def test_required_columns_detection(self):
        from sqlalchemy import TIMESTAMP, func

        from lila.cli.scaffold_crud import get_required_columns

        class Req229(BaseModel):
            __tablename__ = "req_229"
            id = Column(Integer, primary_key=True)
            name = Column(String(10), nullable=False)
            note = Column(String(10))
            active = Column(Integer, nullable=False, default=1)
            created_at = Column(TIMESTAMP, nullable=False, server_default=func.now())

        self.assertEqual(get_required_columns(Req229), {"name"})

    def test_empty_body_returns_422_not_500(self):
        from pydantic import BaseModel as PydanticBaseModel

        class Create229(PydanticBaseModel):
            name: str

        router = Router()

        @router.post("/items", model=Create229)
        async def create(request, data: Create229):
            return {"name": data.name}

        with TestClient(_app(router)) as client:
            self.assertEqual(client.post("/items", json={}).status_code, 422)
            self.assertEqual(client.post("/items", json={"name": "x"}).json(), {"name": "x"})


class AuthScaffoldCsrfOrderTests(unittest.TestCase):
    def test_model_routes_check_csrf_on_the_route(self):
        base = os.path.join(os.path.dirname(__file__), "..", "lila", "cli", "auth", "routes")
        for name in ("login.py", "register.py", "profile.py"):
            with open(os.path.join(base, name), encoding="utf-8") as fh:
                source = fh.read()
            self.assertNotIn("@csrf", source, name)
            for line in source.splitlines():
                if line.startswith("@router.post(") and "model=" in line:
                    self.assertIn("csrf=True", line, f"{name}: {line}")


class DesktopBuildPathsTests(unittest.TestCase):
    def test_pyinstaller_receives_absolute_data_sources(self):
        from typer.testing import CliRunner

        from lila.cli import desktop as desktop_cli

        tmp = tempfile.mkdtemp()
        for folder in ("public", "resources", os.path.join("app", "locales")):
            os.makedirs(os.path.join(tmp, folder))
        captured = {}

        def fake_run(cmd, *a, **k):
            if isinstance(cmd, list) and "PyInstaller" in cmd:
                captured["cmd"] = cmd
            return SimpleNamespace(returncode=1)

        real_find_spec = importlib.util.find_spec
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            with mock.patch.object(desktop_cli.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(desktop_cli, "_load_project_routes", return_value=([], [])), \
                    mock.patch("importlib.util.find_spec",
                               side_effect=lambda n, *a: object() if n == "PyInstaller" else real_find_spec(n, *a)):
                CliRunner().invoke(desktop_cli.app, ["build", "--no-react", "--onedir", "--name", "T229"])
        finally:
            os.chdir(cwd)

        cmd = captured.get("cmd")
        self.assertIsNotNone(cmd, "PyInstaller was not invoked")
        sep = ";" if sys.platform == "win32" else ":"
        sources = [cmd[i + 1].rsplit(sep, 1)[0] for i, v in enumerate(cmd) if v == "--add-data"]
        self.assertGreaterEqual(len(sources), 3)
        for src in sources:
            self.assertTrue(os.path.isabs(src), src)
        self.assertTrue(os.path.isabs(cmd[-1]), cmd[-1])


if __name__ == "__main__":
    unittest.main()
