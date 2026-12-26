"""Windows: `lila doctor`, WebView2, installer without administrator and Store package."""

import os
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from lila.cli import installers, windows_check
from lila.core import webview2

APPX = "{http://schemas.microsoft.com/appx/manifest/foundation/windows10}"
WIX = "{http://wixtoolset.org/schemas/v4/wxs}"


class MsiScopeTest(unittest.TestCase):
    def _package(self, **kwargs):
        source = installers.wix_source("Facturas", "dist/Facturas.exe", "1.2.0", "Acme", None, "com.acme.facturas", **kwargs)
        return ET.fromstring(source).find(f"{WIX}Package"), source

    def test_default_needs_no_administrator(self):
        package, source = self._package()
        self.assertEqual(package.get("Scope"), "perUser")
        self.assertIn("PerUserProgramFilesFolder", source)
        self.assertNotIn("ProgramFiles64Folder", source)

    def test_machine_scope_uses_program_files(self):
        package, source = self._package(scope="machine")
        self.assertEqual(package.get("Scope"), "perMachine")
        self.assertIn("ProgramFiles64Folder", source)

    def test_both_scopes_share_the_upgrade_code(self):
        self.assertEqual(self._package()[0].get("UpgradeCode"), self._package(scope="machine")[0].get("UpgradeCode"))


class StorePackageTest(unittest.TestCase):
    def test_manifest_uses_the_identity_of_partner_center(self):
        root = ET.fromstring(installers.msix_manifest(
            "Mi_App", "1.4", "12345Acme.MiApp", "CN=ABCD-1234", "Acme & Hijos", 'Facturas "fáciles"', "es").encode("utf-8"))
        identity = root.find(f"{APPX}Identity")
        self.assertEqual((identity.get("Name"), identity.get("Publisher"), identity.get("Version")),
                         ("12345Acme.MiApp", "CN=ABCD-1234", "1.4.0.0"))
        self.assertEqual(root.find(f"{APPX}Properties/{APPX}PublisherDisplayName").text, "Acme & Hijos")
        self.assertEqual(root.find(f"{APPX}Properties/{APPX}DisplayName").text, "Mi App")
        self.assertEqual(root.find(f"{APPX}Resources/{APPX}Resource").get("Language"), "es-ES")
        self.assertEqual(root.find(f"{APPX}Applications/{APPX}Application").get("Executable"), "Mi_App.exe")

    def test_logos_of_the_manifest_exist(self):
        manifest = installers.msix_manifest("App", "1.0.0", "a.b", "CN=x", "x")
        paths = set(re.findall(r"Assets\\+([\w.]+png)", manifest))
        self.assertTrue(paths)
        self.assertLessEqual(paths, set(installers.STORE_IMAGES))
        self.assertNotIn("\\\\", manifest)

    def test_version_rules_of_the_store(self):
        self.assertEqual(installers.msix_version("2.3.1"), "2.3.1.0")
        with self.assertRaises(ValueError):
            installers.msix_version("0.9.0")

    def test_identity_only_has_valid_characters(self):
        self.assertEqual(installers.msix_identity("com.lila.mi_app ñ"), "com.lila.mi-app")
        self.assertRegex(installers.msix_identity("ñ"), r"^[A-Za-z0-9.-]{3,50}$")

    def test_images_have_the_exact_size(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        with tempfile.TemporaryDirectory() as folder:
            icon = os.path.join(folder, "wide.png")
            Image.new("RGBA", (90, 30), (120, 60, 200, 255)).save(icon)
            installers.store_images(icon, os.path.join(folder, "Assets"))
            for name, side in installers.STORE_IMAGES.items():
                with Image.open(os.path.join(folder, "Assets", name)) as image:
                    self.assertEqual(image.size, (side, side), name)


class WebView2Test(unittest.TestCase):
    def _ensure(self, installed, answer=False, installs=False):
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.object(webview2, "installed_version", return_value=installed), \
             mock.patch.object(webview2, "_message", return_value=answer) as message, \
             mock.patch.object(webview2, "install", return_value=installs) as install:
            return webview2.ensure("App", "es"), message, install

    def test_nothing_is_asked_when_it_is_installed(self):
        ok, message, _ = self._ensure("120.0")
        self.assertTrue(ok)
        message.assert_not_called()

    def test_installs_only_after_a_yes(self):
        ok, message, install = self._ensure(None, answer=False)
        self.assertFalse(ok)
        install.assert_not_called()
        self.assertIn(webview2.DOWNLOAD_PAGE, message.call_args[0][0])
        ok, message, install = self._ensure(None, answer=True, installs=True)
        self.assertTrue(ok)
        install.assert_called_once()
        self.assertEqual(message.call_count, 1)

    def test_a_download_without_the_signature_of_microsoft_is_never_run(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = [b"MZ fake", b""]
        with mock.patch.object(webview2.urllib.request, "urlopen", return_value=response), \
             mock.patch.object(webview2, "signed_by_microsoft", return_value=False), \
             mock.patch.object(webview2.subprocess, "run") as run:
            self.assertFalse(webview2.install())
        run.assert_not_called()

    def test_other_systems_do_not_need_it(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertTrue(webview2.ensure("App"))

    def test_the_app_checks_it_before_opening_the_window(self):
        with open(os.path.join(os.path.dirname(installers.__file__), "desktop.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertLess(source.index("_ensure_webview2({app_name!r}"), source.index("server_thread.start()", source.index("_ensure_webview2({app_name!r}")))


class DoctorTest(unittest.TestCase):
    def test_path_comparison(self):
        value = r'C:\Windows;"C:\Tools\";C:\Python\Scripts\\'
        if os.name == "nt":
            self.assertTrue(windows_check.path_has(r"c:\python\scripts", value))
            self.assertTrue(windows_check.path_has(r"C:\Tools", value))
        self.assertFalse(windows_check.path_has(r"C:\Python", value))
        self.assertFalse(windows_check.path_has(r"C:\Python", ";;"))

    def test_locked_files_of_the_pip_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("ok.whl", "locked.whl"):
                open(os.path.join(folder, name), "w").close()
            real = open

            def fake(path, *args, **kwargs):
                if str(path).endswith("locked.whl"):
                    raise PermissionError(13, "denied")
                return real(path, *args, **kwargs)

            with mock.patch("builtins.open", fake):
                found = windows_check.locked_files(folder)
            self.assertEqual([os.path.basename(p) for p in found], ["locked.whl"])

    def _report(self, fix, interactive, answer=True):
        action = mock.Mock()
        check = windows_check.Check(False, "problem", "problema", fix=action, fix_en="Fix?", fix_es="¿Arreglar?")
        with mock.patch.object(windows_check, "run_checks", return_value=[check]), \
             mock.patch("lila.cli._prompts.is_interactive", return_value=interactive), \
             mock.patch("lila.cli._prompts.ask_confirm", return_value=answer), mock.patch("typer.secho"), mock.patch("typer.echo"):
            return windows_check.report(fix=fix), action

    def test_nothing_changes_without_permission(self):
        healthy, action = self._report(fix=False, interactive=False)
        self.assertFalse(healthy)
        action.assert_not_called()
        healthy, action = self._report(fix=True, interactive=True, answer=False)
        self.assertFalse(healthy)
        action.assert_not_called()

    def test_fix_repairs(self):
        self.assertTrue(self._report(fix=True, interactive=False)[0])
        self.assertTrue(self._report(fix=False, interactive=True)[0])

    @unittest.skipUnless(sys.platform == "win32", "Windows registry")
    def test_path_of_the_user_keeps_what_it_has(self):
        import winreg

        key = f"Software\\LilaTest{os.getpid()}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as handle:
            winreg.SetValueEx(handle, "Path", 0, winreg.REG_EXPAND_SZ, r"%USERPROFILE%\bin;C:\x;")
        try:
            self.assertTrue(windows_check.add_to_user_path(r"C:\New", key))
            self.assertFalse(windows_check.add_to_user_path("c:\\new\\", key))
            self.assertEqual(windows_check.read_user_path(key), ("%USERPROFILE%\\bin;C:\\x;C:\\New", winreg.REG_EXPAND_SZ))
        finally:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


if __name__ == "__main__":
    unittest.main()
