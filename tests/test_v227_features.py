import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from jinja2 import ChoiceLoader, DictLoader
from starlette.responses import RedirectResponse
from starlette.testclient import TestClient

from lila.core import templates as tpl
from lila.core.app import App
from lila.core.components import preprocess_components
from lila.core.desktop_bridge import DesktopBridge, load_window_geometry, save_window_geometry
from lila.core.routing import Router
from lila.core.templates import render
from lila.core.typescript import generate_routes


tpl.jinja_env.loader.inner = ChoiceLoader([
    DictLoader({
        "components/stat_box.jinja": (
            '<div{{ attrs.merge("box") }}>'
            '<strong>{{ label }}</strong>: <span>{{ value }}</span>'
            '{% if slots.hint %}<small>{{ slots.hint }}</small>{% endif %}'
            '{{ slot }}'
            "</div>"
        ),
        "v227/components.jinja": (
            '<x-card title="Report" class="extra-cls">'
            '<x-alert type="success" dismissible>Saved <x-badge color="green">{{ count }}</x-badge></x-alert>'
            '<x-stat_box label="Total" :value="total" data-id="9"><x-slot name="hint">USD</x-slot></x-stat_box>'
            '<x-slot name="footer"><button>OK</button></x-slot>'
            "</x-card>"
        ),
        "v227/flash_page.jinja": "<p>Flashes: {{ flashes | length }}</p>",
        "v227/partial_page.jinja": "<section id='p'>Hello {{ name }}</section>",
    }),
    tpl.jinja_env.loader.inner,
])
tpl.jinja_env.cache.clear()
if tpl.jinja_env.bytecode_cache is not None:
    tpl.jinja_env.bytecode_cache.clear()


class V227FeaturesTests(unittest.TestCase):
    def test_jinjax_components_slots_and_attrs(self):
        src = '<x-card title="A" class="mt-2" :count="n"><p>Hi</p>{# <x-fake /> #}</x-card>'
        compiled = preprocess_components(src)
        self.assertIn("_lila_component('card'", compiled)
        self.assertIn("{# <x-fake /> #}", compiled)

        router = Router()

        @router.get("/comp")
        async def comp_page(request):
            return render(request, "v227/components", {"count": 4, "total": 150})

        with TestClient(App(routes=[router], debug=False, rate_limit=None, csp=False)) as client:
            html = client.get("/comp").text
            self.assertIn("Report", html)
            self.assertIn("extra-cls", html)
            self.assertIn('role="status"', html)
            self.assertIn('data-removable="true"', html)
            self.assertIn(">4</span>", html)
            self.assertIn('data-id="9"', html)
            self.assertIn("<span>150</span>", html)
            self.assertIn("<small>USD</small>", html)
            self.assertIn("<button>OK</button>", html)

    def test_flash_messages_across_redirect_and_single_use(self):
        router = Router()

        @router.post("/save", csrf=False)
        async def save(request):
            request.flash("Invoice saved", "success")
            return RedirectResponse("/done", status_code=303)

        @router.get("/done")
        async def done(request):
            return render(request, "v227/flash_page")

        app = App(routes=[router], debug=False, rate_limit=None, csp=False)
        with TestClient(app) as client:
            res = client.post("/save", follow_redirects=True)
            self.assertEqual(res.status_code, 200)
            self.assertIn("Flashes: 1", res.text)
            self.assertIn("data-lila-flashes=", res.text)
            self.assertIn("Invoice saved", res.text)

            # Second visit must have consumed the flash cookie
            again = client.get("/done")
            self.assertIn("Flashes: 0", again.text)
            self.assertNotIn("data-lila-flashes=", again.text)

    def test_real_partial_rendering_skips_base_layout(self):
        router = Router()

        @router.get("/partial")
        async def partial_page(request):
            return render(request, "v227/partial_page", {"name": "Lila"})

        with TestClient(App(routes=[router], debug=False, rate_limit=None, csp=False)) as client:
            full = client.get("/partial")
            self.assertIn("<!DOCTYPE html>", full.text)

            part = client.get("/partial", headers={"X-Lila-Partial": "1"})
            self.assertEqual(part.status_code, 200)
            self.assertEqual(part.headers.get("x-lila-partial"), "1")
            self.assertNotIn("<!DOCTYPE html>", part.text)
            self.assertIn("<section id='p'>Hello Lila</section>", part.text)

    def test_desktop_geometry_print_and_clean_build_paths(self):
        tmp = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(tmp)
            with mock.patch("lila.core.desktop_reports.get_data_path", side_effect=lambda *p: os.path.join(tmp, *p)):
                self.assertTrue(save_window_geometry(1024, 700, 100, 50))
                self.assertEqual(load_window_geometry(), {"width": 1024, "height": 700, "x": 100, "y": 50})
                self.assertFalse(save_window_geometry(10, 10))

            fake_win = mock.MagicMock()
            with mock.patch("lila.core.desktop_bridge._windows", return_value=[fake_win]):
                self.assertTrue(DesktopBridge().print_page())
                fake_win.evaluate_js.assert_called_once_with("window.print()")

            # Verify desktop build uses .lila/build/ and --onedir by default with --installer
            os.makedirs("app/routes/web", exist_ok=True)
            with open("main.py", "w", encoding="utf-8") as fh:
                fh.write("from lila.core.app import App\napp = App()\n")

            from lila.cli.desktop import build as desktop_build

            captured_cmd = {}

            def fake_run(cmd, *args, **kwargs):
                captured_cmd["cmd"] = cmd
                return SimpleNamespace(returncode=0)

            with mock.patch("importlib.util.find_spec", return_value=object()), mock.patch(
                "lila.cli.desktop.subprocess.run", side_effect=fake_run
            ), mock.patch("lila.cli.installers.build_msi", return_value=(True, "dist/MyApp.msi")) as m_msi:
                desktop_build(
                    name="MyApp",
                    onefile=None,
                    clean=False,
                    icon=None,
                    windowed=True,
                    exclude=None,
                    auto_exclude=False,
                    react=False,
                    width=1200,
                    height=800,
                    installer="msi" if os.name == "nt" else "none",
                    version="1.0.0",
                    publisher="Acme",
                    bundle_id="com.acme.app",
                    update_url=None,
                    sign_identity=None,
                    notary_profile=None,
                    sign_cert=None,
                    sign_thumbprint=None,
                    menu=True,
                    preferences_url=None,
                    help_file=None,
                    help_editable=True,
                    about=None,
                    report_url=None,
                    report_token=None,
                    telemetry_interval=None,
                    lan=False,
                    lan_port=None,
                    lan_otp_ttl=None,
                )
                cmd = captured_cmd["cmd"]
                self.assertIn(os.path.join(".lila", "build", "work"), cmd)
                self.assertIn(os.path.join(".lila", "build", "spec"), cmd)
                self.assertNotIn("--clean", cmd)
                self.assertFalse(os.path.exists("_desktop_entry.py"))
                if os.name == "nt":
                    self.assertIn("--onedir", cmd)
                    self.assertIn(os.path.join(".lila", "build", "stage"), cmd)
                    self.assertTrue(m_msi.called)
        finally:
            os.chdir(cwd)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_client_side_react_route_types_generation(self):
        router = Router(prefix="/api")

        @router.get("/invoices/{id:int}", name="invoices.show")
        async def show_invoice(request, id: int):
            return {"id": id}

        app = App(routes=[router], debug=False, rate_limit=None, csp=False)
        ts, count = generate_routes(app)
        self.assertGreaterEqual(count, 1)
        self.assertIn('"invoices.show": "/api/invoices/{id:int}"', ts)
        self.assertIn("export function apiRoute", ts)
        self.assertIn("id: string | number", ts)


if __name__ == "__main__":
    unittest.main()
