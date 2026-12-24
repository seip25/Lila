"""A 2FA recovery code must open one session only, however it is raced."""
import asyncio
import os
import shutil
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")

import httpx

from lila.core import admin as admin_module
from lila.core.admin import Admin, admin_routes
from lila.core.app import App
from lila.core.auth import PasswordHasher
from lila.core.cache import Cache
from lila.core.database import Database
from lila.core.routing import Router
from lila.core.two_factor import TwoFactor
from lila.testing import csrf_headers, login


class BackupCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        Cache.configure("memory")
        Cache.clear(include_sessions=True)
        self.db = Database(config={"type": "sqlite", "database": os.path.join(self.tmp, "a"), "is_async": True})
        self.db.connect()
        self.addCleanup(lambda: asyncio.run(self.db.close_async()))
        for patch in (
            mock.patch.object(Admin, "_connection", self.db, create=True),
            mock.patch.object(admin_module, "_ADMIN_TABLE_READY", True),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.codes = TwoFactor.generate_backup_codes(8)
        self.db.run_sync(self.db.migrate_async())
        self.db.run_sync(Admin.insert_async(
            username="root", password=PasswordHasher.hash("secret"), totp_enabled=1,
            totp_secret=TwoFactor.generate_secret(), totp_backup_codes=TwoFactor.hash_backup_codes(self.codes),
        ))

    def race(self, codes):
        """Posts every code at once from different IPs; returns the status codes."""
        router = Router()
        admin_routes(models=[], router=router, default_route="panel")
        app = App(routes=[router], debug=False, rate_limit=None)

        read_row = Admin.get_orm_by_id_async

        async def attack():
            arrived, everybody = [], asyncio.Event()

            async def read_together(admin_id):  # worst case: all read before anyone writes
                row = await read_row(admin_id)
                arrived.append(1)
                if len(arrived) == len(codes):
                    everybody.set()
                await everybody.wait()
                return row

            clients = []
            for number in range(len(codes)):
                transport = httpx.ASGITransport(app=app, client=(f"10.0.0.{number + 1}", 1234))
                client = httpx.AsyncClient(transport=transport, base_url="http://testserver")
                login(client, {"id": 1, "username": "root", "mode": "verify"},
                      cookie=admin_module._ADMIN_2FA_PENDING_COOKIE, max_age=600)
                clients.append((client, csrf_headers(client)))
            with mock.patch.object(Admin, "get_orm_by_id_async", side_effect=read_together):
                responses = await asyncio.gather(*[
                    client.post("/panel/login/2fa", json={"code": code}, headers=headers)
                    for (client, headers), code in zip(clients, codes)
                ])
            for client, _ in clients:
                await client.aclose()
            return [response.status_code for response in responses]

        return asyncio.run(attack())

    def test_same_code_in_parallel_is_accepted_once(self):
        statuses = self.race([self.codes[0]] * 20)
        self.assertEqual(statuses.count(200), 1, statuses)
        self.assertEqual(statuses.count(401), 19, statuses)
        self.assertEqual(self.race([self.codes[0]]), [401])

    def test_different_codes_in_parallel_are_all_accepted_and_all_spent(self):
        self.assertEqual(self.race(self.codes), [200] * 8)
        self.assertEqual(self.race(self.codes), [401] * 8)


if __name__ == "__main__":
    unittest.main()
