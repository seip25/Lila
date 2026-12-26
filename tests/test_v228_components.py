import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

from jinja2 import ChoiceLoader, DictLoader, PrefixLoader
from pydantic import BaseModel as PydanticBaseModel, EmailStr
from starlette.testclient import TestClient

from lila.cli.auth import ALL_VIEWS, adapt_to_views
from lila.core import templates as tpl
from lila.core.app import App
from lila.core.routing import Router
from lila.core.templates import render


class SampleUser(PydanticBaseModel):
    name: str
    email: EmailStr


tpl.jinja_env.loader.inner = ChoiceLoader([
    DictLoader({
        "v228/all_components.jinja": (
            '<x-form action="/api/save" method="post" toast="Saved" redirect="/ok" :message="true">'
            '<x-input name="email" type="email" label="Email" placeholder="a@b.com" required />'
            '<x-input name="pwd" type="password" label="Password" password-toggle />'
            '<x-textarea name="bio" label="Bio" char-count>Hello</x-textarea>'
            '<x-select name="role" label="Role" :options="roles" value="admin" />'
            '<x-checkbox name="terms" label="Accept" checked />'
            '<x-button type="submit" variant="primary" size="sm">Save</x-button>'
            '<x-button variant="danger" action="/api/items/1" method="DELETE" confirm="Delete?">Del</x-button>'
            "</x-form>"
            '<x-form :model="model_cls" action="/api/u" />'
            '<x-datatable :data="rows" :columns="cols" />'
            '<x-carousel :slides="slides" autoplay="3000" />'
            '<x-pagination :page="page_info" />'
            '<x-modal id="m1" title="Confirm">Body<x-slot name="footer"><x-button data-close-modal>Close</x-button></x-slot></x-modal>'
            '<x-drawer id="d1" title="Menu" orientation="left">Nav</x-drawer>'
            '<x-theme-toggle />'
            '<x-spinner />'
            '<x-skeleton class="h-6" />'
        ),
    }),
    tpl.jinja_env.loader.inner,
])
tpl.jinja_env.cache.clear()
if tpl.jinja_env.bytecode_cache is not None:
    tpl.jinja_env.bytecode_cache.clear()


class V228ComponentsTests(unittest.TestCase):
    def test_all_builtin_x_components_render(self):
        router = Router()

        @router.get("/all")
        async def all_page(request):
            return render(
                request,
                "v228/all_components",
                {
                    "roles": [("admin", "Admin"), ("user", "User")],
                    "model_cls": SampleUser,
                    "rows": [{"id": 1, "name": "Ana"}],
                    "cols": ["id", "name"],
                    "slides": ["Slide 1", "Slide 2"],
                    "page_info": {"page": 1, "pages": 2},
                },
            )

        with TestClient(App(routes=[router], debug=False, rate_limit=None, csp=False)) as client:
            res = client.get("/all")
            self.assertEqual(res.status_code, 200)
            html = res.text
            self.assertIn("data-lila-form", html)
            self.assertIn('data-toast="Saved"', html)
            self.assertIn('data-redirect="/ok"', html)
            self.assertIn('data-password-toggle', html)
            self.assertIn('data-char-count', html)
            self.assertIn('<option value="admin" selected>Admin</option>', html)
            self.assertIn('type="checkbox" name="terms"', html)
            self.assertIn('data-action="/api/items/1"', html)
            self.assertIn('data-method="DELETE"', html)
            self.assertIn('data-confirm="Delete?"', html)
            self.assertIn("data-lila-datatable", html)
            self.assertIn("data-lila-carousel", html)
            self.assertIn('aria-label="Pagination"', html)
            self.assertIn('<dialog id="m1"', html)
            self.assertIn('data-drawer-panel data-orientation="left"', html)
            self.assertIn('data-toggle="theme"', html)
            self.assertIn('aria-label="Loading"', html)
            self.assertIn("animate-pulse", html)

    def test_auth_cli_templates_compile_with_x_components(self):
        auth_tpl_dir = os.path.join(os.path.dirname(__file__), "..", "lila", "cli", "auth", "templates")
        # As `lila auth` writes them: without view marks, user-shell.jinja among the components.
        sources = {}
        for name in os.listdir(auth_tpl_dir):
            with open(os.path.join(auth_tpl_dir, name), encoding="utf-8") as fh:
                sources[name] = adapt_to_views(fh.read(), ALL_VIEWS)
        loader = ChoiceLoader([
            DictLoader(sources),
            PrefixLoader({"components": DictLoader(sources)}),
            tpl.jinja_env.loader.inner,
        ])
        saved = tpl.jinja_env.loader.inner
        tpl.jinja_env.loader.inner = loader
        tpl.jinja_env.cache.clear()
        try:
            router = Router()
            user = {"name": "Ana", "email": "ana@example.com"}

            @router.get("/t-login")
            async def t_login(request):
                return render(request, "login")

            @router.get("/t-register")
            async def t_register(request):
                return render(request, "register")

            @router.get("/t-dash")
            async def t_dash(request):
                return render(request, "dashboard", {"user": user})

            @router.get("/t-prof")
            async def t_prof(request):
                return render(request, "profile", {"user": user})

            @router.get("/t-forgot")
            async def t_forgot(request):
                return render(request, "forgot-password")

            @router.get("/t-change")
            async def t_change(request):
                return render(request, "change-password", {"token": "tok"})

            @router.get("/t-invalid")
            async def t_invalid(request):
                return render(request, "invalid-token")

            with TestClient(App(routes=[router], debug=False, rate_limit=None, csp=False)) as client:
                for path in ("/t-login", "/t-register", "/t-dash", "/t-prof", "/t-forgot", "/t-change", "/t-invalid"):
                    r = client.get(path)
                    self.assertEqual(r.status_code, 200, f"{path} failed: {r.text}")
                    self.assertNotIn("<x-", r.text, f"Unprocessed <x- tag in {path}")
        finally:
            tpl.jinja_env.loader.inner = saved
            tpl.jinja_env.cache.clear()


if __name__ == "__main__":
    unittest.main()
