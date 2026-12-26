import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

from typer.testing import CliRunner

from lila.cli import deploy_ssh
from lila.cli.deploy import app
from lila.cli.deploy_ssh import DeployError, Target, collect_files, first_env, is_safe_path, remote_script, validate


def _write(path, text=""):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _target(**changes):
    values = dict(host="203.0.113.5", user="root", path="/var/www/shop", domain="shop.example.org",
                  service="shop", port=3010, email="a@example.org")
    values.update(changes)
    return Target(**values)


def _t(en, es):
    return en


class ProjectCase(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.dir = tempfile.mkdtemp()
        os.chdir(self.dir)
        for name in ("main.py", "app/routes/web.py", "public/js/x.js", "public/build/assets/a.js", ".env.example",
                     "resources/html/index.jinja", "deploy_notes.md", "app/build/keep.py", "start.sh"):
            _write(name, "x")
        for name in (".env", ".env.local", "lila.sqlite", "lila.sqlite-wal", "data/shop.db", "app/data/t.db", "app/logs/a.log",
                     "public/uploads/me.png", ".git/config", "node_modules/a/i.js", "app/__pycache__/a.pyc", ".lila_secret",
                     "deploy/start_lila.sh", "dist/a.whl", "my-env/pyvenv.cfg", "my-env/lib/a.py", "server.pem", "backups/b.sqlite",
                     "public/build/hot"):
            _write(name, "private")

    def tearDown(self):
        os.chdir(self.old)
        shutil.rmtree(self.dir, ignore_errors=True)


class PackageTests(ProjectCase):
    def test_only_code_travels(self):
        package = collect_files(".")
        self.assertEqual(sorted(package.files), sorted([
            "main.py", "app/routes/web.py", "public/js/x.js", "public/build/assets/a.js", ".env.example",
            "resources/html/index.jinja", "deploy_notes.md", "app/build/keep.py", "start.sh"]))
        self.assertEqual(sorted(package.data), ["app/data/", "backups/", "data/shop.db", "lila.sqlite", "lila.sqlite-wal", "public/uploads/"])

    def test_deployignore(self):
        _write(".deployignore", "# notes\n*.md\nresources/html\n!data/shop.db\n!.env\n")
        files = collect_files(".").files
        self.assertNotIn("deploy_notes.md", files)
        self.assertNotIn("resources/html/index.jinja", files)
        self.assertIn("data/shop.db", files)
        self.assertNotIn(".env", files)

    def test_archive_has_linux_permissions(self):
        package = collect_files(".")
        deploy_ssh.write_archive(".", package, "out.tgz")
        with tarfile.open("out.tgz") as tar:
            modes = {m.name: (m.mode, m.uid, m.isfile()) for m in tar}
        self.assertEqual(modes["main.py"], (0o644, 0, True))
        self.assertEqual(modes["start.sh"], (0o755, 0, True))

    def test_first_env_has_no_secrets_of_this_computer(self):
        _write(".env", 'SECRET_KEY="local-key"\nDEBUG=True\nPORT=8000\nTITLE_PROJECT="Shop"\n# SMTP_PASSWORD="old-one"\n'
                       'SMTP_PASSWORD="hush"\nREDIS_URL="redis://:pw@host"\nCUSTOM="https://u:pw@host"\nOPENAI_API_KEY=""\nKEYWORDS_DEFAULT="a, b"\n')
        empty = first_env(".", _target(), False, "out.env")
        with open("out.env", encoding="utf-8") as fh:
            text = fh.read()
        for secret in ("local-key", "old-one", "hush", "pw@"):
            self.assertNotIn(secret, text)
        self.assertEqual(empty, ["SMTP_PASSWORD", "REDIS_URL", "CUSTOM"])
        for line in ('DEBUG="False"', 'HOST="127.0.0.1"', 'PORT="3010"', 'APP_URL="https://shop.example.org"', 'TITLE_PROJECT="Shop"', 'KEYWORDS_DEFAULT="a, b"'):
            self.assertIn(line, text)
        first_env(".", _target(), True, "all.env")
        with open("all.env", encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("hush", text)
        self.assertNotIn("local-key", text)


class ValidationTests(unittest.TestCase):
    def test_folders(self):
        for path in ("/var/www/shop", "/home/ana/shop", "/opt/shop", "/srv/a/b"):
            self.assertTrue(is_safe_path(path), path)
        for path in ("", "/", "/var/www", "/var/www/", "/home/ana", "/etc/nginx", "/usr/share/x", "/opt", "shop", "/var/www/../etc/x",
                     "/var/www/a b", "/var/www/a;ls", "/var//www/x", "/var/www/$(id)"):
            self.assertFalse(is_safe_path(path), path)

    def test_values_that_reach_the_shell(self):
        validate(_target(), _t)
        for bad in (dict(host="-oProxyCommand=x"), dict(host=""), dict(user="-l"), dict(domain="a b.com"), dict(domain="x;ls.com"),
                    dict(service="a;b"), dict(run_user="$(id)"), dict(nginx="other"), dict(port=0), dict(email=""), dict(email="-x@a.com")):
            with self.assertRaises(DeployError, msg=bad):
                validate(_target(**bad), _t)
        validate(_target(email="", https=False), _t)

    def test_script_quotes_its_variables(self):
        script = remote_script({"A": "it's; rm $x", "B": True, "C": 3})
        self.assertIn("""A='it'"'"'s; rm $x'\nB=1\nC=3\n""", script)
        self.assertNotIn("\r", script)

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
    def test_script_syntax(self):
        script = remote_script(deploy_ssh.script_values(_target(), "deploy", "en", ".lila-deploy-x"))
        self.assertEqual(subprocess.run(["bash", "-n"], input=script.encode()).returncode, 0)

    def test_every_variable_of_the_script_is_sent(self):
        values = deploy_ssh.script_values(_target(), "deploy", "en", ".lila-deploy-x")
        with open(deploy_ssh.REMOTE_SCRIPT, encoding="utf-8") as fh:
            body = fh.read()
        for name in values:
            self.assertIn(f"${name}", body.replace("${", "$"), name)
        self.assertNotRegex(body, r"rm\s+-[a-zA-Z]*r")  # it never deletes folders with their contents


class CommandTests(ProjectCase):
    def setUp(self):
        super().setUp()
        _write(".env", 'TITLE_PROJECT="Shop"\nAPP_URL="https://shop.example.org"\nPORT=3010\nLANG_DEFAULT="en"\n')
        _write(".gitignore", "x\n")
        self.calls = []

        def run(args, **kwargs):
            sent = kwargs.get("stdin")
            content = {}
            if hasattr(sent, "read"):
                with tarfile.open(fileobj=io.BytesIO(sent.read())) as tar:
                    content = {m.name: tar.extractfile(m).read() for m in tar}
            self.calls.append((args, content))
            return mock.Mock(returncode=self.codes.pop(0) if self.codes else 0)

        self.codes = []
        for patch in (mock.patch.object(deploy_ssh.subprocess, "run", run), mock.patch.object(deploy_ssh.shutil, "which", lambda n: n)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_uploads_and_runs(self):
        result = CliRunner().invoke(app, ["ssh", "ana@203.0.113.5", "--email", "a@example.org", "-P", "2200", "--yes"])
        self.assertEqual(result.exit_code, 0, result.output)
        (upload, files), (run, _) = self.calls
        self.assertEqual(sorted(files), ["env", "release.tar.gz", "run.sh"])
        self.assertEqual(upload[-2], "ana@203.0.113.5")
        self.assertIn("BatchMode=yes", upload)
        self.assertEqual(upload[upload.index("-p") + 1], "2200")
        self.assertTrue(run[-1].endswith("/run.sh"))
        self.assertIn(b"SERVICE=shop\n", files["run.sh"])
        with open(deploy_ssh.CONFIG_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual((saved["host"], saved["user"], saved["path"], saved["port"]), ("203.0.113.5", "ana", "/var/www/shop", 3010))
        with open(".gitignore", encoding="utf-8") as fh:
            self.assertIn(".lila/", fh.read())

        self.calls.clear()  # the second time it remembers everything
        self.assertEqual(CliRunner().invoke(app, ["ssh", "--yes"]).exit_code, 0)
        self.assertEqual(self.calls[0][0][-2], "ana@203.0.113.5")
        self.calls.clear()
        result = CliRunner().invoke(app, ["rollback", "--to", "20260101-000000-v1", "--yes"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(b"TARGET_RELEASE=20260101-000000-v1\n", self.calls[0][1]["run.sh"])

    def test_failures_are_clear_and_do_not_save(self):
        self.codes = [255]
        result = CliRunner().invoke(app, ["ssh", "ana@203.0.113.5", "--no-https", "--yes"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("ssh ana@203.0.113.5", result.output)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(os.path.exists(deploy_ssh.CONFIG_PATH))
        self.assertEqual(CliRunner().invoke(app, ["rollback", "--yes"]).exit_code, 1)
        self.assertEqual(CliRunner().invoke(app, ["ssh", "--yes"]).exit_code, 1)  # no server

    def test_dry_run_does_not_connect(self):
        result = CliRunner().invoke(app, ["ssh", "ana@203.0.113.5", "--no-https", "--dry-run", "--yes"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("+ main.py", result.output)
        self.assertEqual(self.calls, [])

    def test_plain_deploy_leads_to_ssh_in_a_terminal(self):
        answers = "\n".join(["1", "ana@203.0.113.5", "22", "", "", "n", "", "", "", "1", "y", "a@example.org", "y", "n"]) + "\n"
        with mock.patch("lila.cli._prompts.is_interactive", lambda yes=False: not yes):
            result = CliRunner().invoke(app, [], input=answers)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("-t", self.calls[1][0])
        self.assertNotIn("BatchMode=yes", self.calls[1][0])


if __name__ == "__main__":
    unittest.main()
