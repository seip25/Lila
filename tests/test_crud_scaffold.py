import unittest

from lila.cli.scaffold_crud import generate_api_route_file, generate_react_page, generate_web_route_file

COLUMNS = ["id", "name", "price", "published", "password", "internal_note", "active", "created_at"]
TYPES = {"id": int, "name": str, "price": float, "published": bool, "password": str, "internal_note": str,
         "active": int, "created_at": str}


class CrudScaffoldTests(unittest.TestCase):
    def test_api_is_valid_safe_and_paginated(self):
        source = generate_api_route_file("Product", "product", "products", COLUMNS, TYPES,
                                         private={"internal_note"}, auth=True)
        compile(source, "product.py", "exec")
        self.assertNotIn("str(e", source)  # never leak database errors
        self.assertIn("paginate_async(", source)
        self.assertIn('"/product/{id:int}"', source)
        self.assertEqual(source.count("auth=True"), 5)
        for secret in ("internal_note", "password"):
            self.assertNotIn(secret, source.split("SORTABLE")[1].split("\n")[0])
            self.assertNotIn(f"    {secret}:", source)

    def test_generated_api_works(self):
        import os
        import sys
        import tempfile
        import types
        from unittest.mock import patch

        from sqlalchemy import Column, Integer, String
        from starlette.testclient import TestClient

        from lila.core.app import App
        from lila.core.base_model import BaseModel
        from lila.core.database import Database
        from lila.testing import csrf_headers

        class CrudTea(BaseModel):
            __tablename__ = "crud_teas"
            id = Column(Integer, primary_key=True, autoincrement=True)
            name = Column(String(50), nullable=False, unique=True)
            active = Column(Integer, nullable=False, default=1)

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = Database(config={"type": "sqlite", "database": os.path.join(folder.name, "crud"), "is_async": True})

        async def boot():
            await db.run("CREATE TABLE crud_teas (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL)")

        source = generate_api_route_file("CrudTea", "tea", "crud_teas", ["id", "name", "active"],
                                         {"id": int, "name": str, "active": int}, required={"name"})
        fake = types.ModuleType("app.models.crud_tea")
        fake.CrudTea = CrudTea
        generated = types.ModuleType("generated_tea")
        with patch.dict(sys.modules, {"app.models.crud_tea": fake, "generated_tea": generated}):
            exec(compile(source, "tea.py", "exec"), generated.__dict__)
        app = App(routes=[generated.router], debug=False, on_startup=[boot], on_shutdown=[db.close_async])
        with patch.object(CrudTea, "get_connection", classmethod(lambda cls: db)), \
                TestClient(app, raise_server_exceptions=False) as client:
            headers = csrf_headers(client)
            created = client.post("/api/tea", json={"name": "Mate"}, headers=headers)
            self.assertEqual((created.status_code, created.json()["id"]), (201, 1))
            self.assertEqual(client.post("/api/tea", json={"name": "Mate"}, headers=headers).status_code, 409)
            self.assertEqual(client.get("/api/tea/1").json()["name"], "Mate")
            self.assertEqual(client.get("/api/tea?page=1").json()["total"], 1)
            self.assertEqual(client.get("/api/tea?sort=password").status_code, 422)
            self.assertEqual(client.put("/api/tea/1", json={}, headers=headers).status_code, 422)
            self.assertEqual(client.put("/api/tea/1", json={"name": "Green"}, headers=headers).status_code, 200)
            self.assertEqual(client.get("/api/tea").json()[0]["name"], "Green")
            self.assertEqual(client.delete("/api/tea/1", headers=headers).status_code, 200)
            for method in ("get", "delete"):
                self.assertEqual(getattr(client, method)("/api/tea/1", headers=headers).json()["message"], "Not found")

    def test_web_routes(self):
        react = generate_web_route_file("Product", "product", react=True, auth=True)
        compile(react, "w.py", "exec")
        self.assertIn('react_render(', react)
        self.assertIn('"Crud/Product"', react)
        jinja = generate_web_route_file("Product", "product")
        compile(jinja, "w.py", "exec")
        self.assertIn('render(request, "product/index"', jinja)
        self.assertNotIn("auth=True", jinja)

    def test_react_page(self):
        page = generate_react_page("Product", "product", COLUMNS, TYPES, {"password", "internal_note"})
        self.assertIn("export default function ProductCrud", page)
        self.assertIn('<Input name="price" type="number"', page)
        self.assertIn('<Checkbox name="published"', page)
        self.assertIn("onDelete={`${api}/:id`}", page)
        for hidden in ("password", "internal_note", '"active"'):
            self.assertNotIn(hidden, page)


if __name__ == "__main__":
    unittest.main()
