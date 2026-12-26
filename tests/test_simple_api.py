"""abort(), plain SQL helpers, Database.from_env and app.run()."""

import os
import tempfile
import unittest

from starlette.exceptions import HTTPException
from starlette.testclient import TestClient

from lila.core.app import App
from lila.core.base_model import BaseModel
from lila.core.database import Database
from lila.core.depends import Depends
from lila.core.errors import abort
from lila.core.routing import Router
from lila.testing import override_env
from sqlalchemy import Column, Integer, String

closed = []


def resource():
    yield "open"
    closed.append(True)


def refuse():
    abort(403, "Not your company")


def make_client():
    router = Router()

    @router.get("/api/company/{id:int}")
    async def company(request, id: int):
        return None or abort(404, "Unknown company")

    @router.get("/api/plain404")
    async def plain(request):
        raise HTTPException(404)

    @router.get("/api/form")
    async def form(request):
        abort(422, "Check the form", errors=[{"email": "Already registered"}], code="dup")

    @router.get("/api/dep")
    async def dep(request, a: str = Depends(resource), b: str = Depends(refuse)):
        return {"never": True}

    @router.get("/api/crash")
    async def crash(request):
        raise RuntimeError("secret detail")

    @router.get("/page")
    async def page(request):
        abort(404, "Unknown <b>company</b>")

    @router.get("/busy")
    async def busy(request):
        abort(409, "Already closed", headers={"Retry-After": "3"})

    return TestClient(App(routes=[router], debug=False), raise_server_exceptions=False)


class AbortTests(unittest.TestCase):
    def setUp(self):
        self.client = make_client()

    def test_api_answers(self):
        res = self.client.get("/api/company/7")
        self.assertEqual((res.status_code, res.json()), (404, {"success": False, "message": "Unknown company"}))
        self.assertEqual(self.client.get("/api/plain404").json()["message"], "Resource not found")
        res = self.client.get("/api/form")
        self.assertEqual(res.status_code, 422)
        self.assertEqual(res.json(), {"success": False, "message": "Check the form", "code": "dup",
                                      "errors": [{"email": "Already registered"}]})

    def test_other_errors_never_show_their_text(self):
        res = self.client.get("/api/crash")
        self.assertEqual(res.status_code, 500)
        self.assertNotIn("secret", res.text)

    def test_abort_in_a_dependency_closes_the_others(self):
        closed.clear()
        res = self.client.get("/api/dep")
        self.assertEqual((res.status_code, res.json()["message"]), (403, "Not your company"))
        self.assertEqual(closed, [True])

    def test_browsers_get_a_page_with_the_message_escaped(self):
        res = self.client.get("/page", headers={"accept": "text/html"})
        self.assertEqual(res.status_code, 404)
        self.assertIn("Unknown &lt;b&gt;company", res.text)
        res = self.client.get("/busy", headers={"accept": "text/html"})
        self.assertEqual((res.status_code, res.headers["retry-after"]), (409, "3"))
        self.assertIn("Already closed", res.text)
        self.assertIn("409", res.text)


class SimpleTea(BaseModel):
    __tablename__ = "simple_teas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(50), unique=True)
    note = Column(String(50))
    active = Column(Integer, default=1)


class PlainSqlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        with override_env(DB_TYPE="sqlite", DB_NAME=os.path.join(self.folder.name, "teas")):
            self.db = Database.from_env()
        await self.db.run("CREATE TABLE simple_teas (id INTEGER PRIMARY KEY, name TEXT UNIQUE, note TEXT, active INTEGER DEFAULT 1)")

    async def asyncTearDown(self):
        await self.db.close_async()

    async def test_write_and_read(self):
        first = await self.db.run("INSERT INTO simple_teas (name, note) VALUES (?, ?)", ["Mate", "12:30 :x ?"])
        self.assertEqual((first.id, first.count), (1, 1))
        many = await self.db.run("INSERT INTO simple_teas (name) VALUES (?)", [["Black"], ["Green"]])
        self.assertIsNone(many.id)
        self.assertEqual(await self.db.one("SELECT note FROM simple_teas WHERE id = ?", [1]), {"note": "12:30 :x ?"})
        rows = await self.db.all("SELECT name FROM simple_teas WHERE id >= :low ORDER BY id", {"low": 2})
        self.assertEqual([r["name"] for r in rows], ["Black", "Green"])
        changed = await self.db.run("UPDATE simple_teas SET note = ?", ["x"])
        self.assertEqual((changed.id, changed.count), (None, 3))
        ignored = await self.db.run("INSERT OR IGNORE INTO simple_teas (name) VALUES (?)", ["Mate"])
        self.assertEqual((ignored.id, ignored.count), (None, 0))
        self.assertIsNone(await self.db.one("SELECT * FROM simple_teas WHERE id = ?", [99]))
        with_id = await self.db.run("INSERT INTO simple_teas (name) VALUES (?) RETURNING id", ["White"])
        self.assertEqual(with_id.id, 4)

    async def test_question_marks_and_colons_in_text_are_not_parameters(self):
        row = await self.db.one(
            "SELECT 'a ? :b 10:30' AS t, ? AS v, \"name?\" AS q /* ? :c */ FROM (SELECT 1 AS \"name?\") -- ? :d\n", [5])
        self.assertEqual(row, {"t": "a ? :b 10:30", "v": 5, "q": 1})

    async def test_wrong_parameters_are_explained(self):
        with self.assertRaisesRegex(ValueError, "2 '\\?' but got 1"):
            await self.db.all("SELECT ? + ?", [1])
        with self.assertRaises(TypeError):
            await self.db.all("SELECT ?", "abc")

    async def test_transaction_is_all_or_nothing(self):
        with self.assertRaises(RuntimeError):
            async with self.db.write_transaction() as tx:
                new = await tx.run("INSERT INTO simple_teas (name) VALUES (?)", ["Oolong"])
                self.assertEqual((await tx.one("SELECT name FROM simple_teas WHERE id = ?", [new.id]))["name"], "Oolong")
                self.assertEqual(len(await tx.all("SELECT * FROM simple_teas")), 1)
                raise RuntimeError("stop")
        self.assertEqual(await self.db.all("SELECT * FROM simple_teas"), [])

    async def test_models_see_what_plain_sql_wrote(self):
        from unittest.mock import patch

        with patch.object(SimpleTea, "get_connection", classmethod(lambda cls: self.db)):
            await self.db.run("INSERT INTO simple_teas (name) VALUES (?)", ["Old"])
            self.assertEqual((await SimpleTea.get_all_async())[0]["name"], "Old")
            await self.db.run("UPDATE simple_teas SET name = ? WHERE id = ?", ["New", 1])
            self.assertEqual((await SimpleTea.get_all_async())[0]["name"], "New")
            async with self.db.write_transaction() as tx:
                await tx.run("DELETE FROM simple_teas")
            self.assertEqual(await SimpleTea.get_all_async(), [])

    async def test_duplicates_answer_409(self):
        router = Router()

        @router.get("/api/add")
        async def add(request):
            return {"id": (await self.db.run("INSERT INTO simple_teas (name) VALUES (?)", ["Same"])).id}

        import httpx

        app = App(routes=[router], debug=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            self.assertEqual((await client.get("/api/add")).json(), {"id": 1})
            res = await client.get("/api/add")
        self.assertEqual(res.status_code, 409)
        self.assertNotIn("UNIQUE", res.text)


if __name__ == "__main__":
    unittest.main()
