"""Microsoft Edge WebView2, the runtime that draws the window on Windows.

Windows 11 and updated Windows 10 already have it. Without it pywebview falls
back to the Internet Explorer engine, which cannot show a modern page, so
desktop builds call :func:`ensure` before opening the window: it offers the
official installer of Microsoft (it does not need an administrator).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import urllib.request
from typing import Optional

CLIENT_ID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
INSTALLER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"  # Evergreen bootstrapper (~2 MB)
DOWNLOAD_PAGE = "https://developer.microsoft.com/microsoft-edge/webview2/"

_TEXTS = {
    "en": (
        "{app} needs Microsoft Edge WebView2, a free component of Windows that is missing on this computer.\n\n"
        "Download it from Microsoft and install it now?",
        "WebView2 could not be installed, so {app} cannot open.\n\nInstall it from:\n{url}",
    ),
    "es": (
        "{app} necesita Microsoft Edge WebView2, un componente gratuito de Windows que falta en este equipo.\n\n"
        "¿Descargarlo de Microsoft e instalarlo ahora?",
        "No se pudo instalar WebView2, por eso {app} no puede abrirse.\n\nInstálalo desde:\n{url}",
    ),
    "pt": (
        "{app} precisa do Microsoft Edge WebView2, um componente gratuito do Windows que falta neste computador.\n\n"
        "Baixar da Microsoft e instalar agora?",
        "Não foi possível instalar o WebView2, por isso {app} não pode abrir.\n\nInstale em:\n{url}",
    ),
    "zh": (
        "{app} 需要 Microsoft Edge WebView2（Windows 的免费组件），此电脑尚未安装。\n\n现在从 Microsoft 下载并安装吗？",
        "无法安装 WebView2，因此 {app} 无法打开。\n\n请从此处安装：\n{url}",
    ),
}


def installed_version() -> Optional[str]:
    """Version of the runtime, or ``None``. Same registry values that Microsoft documents."""
    if sys.platform != "win32":
        return None
    import winreg

    places = (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{CLIENT_ID}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{CLIENT_ID}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{CLIENT_ID}"),
    )
    for root, path in places:
        try:
            with winreg.OpenKey(root, path) as key:
                version = str(winreg.QueryValueEx(key, "pv")[0] or "")
        except OSError:
            continue
        if version and version != "0.0.0.0":
            return version
    return None


def _message(text: str, title: str, question: bool) -> bool:
    import ctypes

    flags = (0x04 | 0x20) if question else 0x10  # Yes/No + question, or OK + error
    return ctypes.windll.user32.MessageBoxW(None, text, title, flags | 0x10000) == 6


def signed_by_microsoft(path: str) -> bool:
    """The download is only executed with a valid signature of Microsoft."""
    command = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:LILA_CHECK_FILE;"
        "if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match 'O=Microsoft Corporation(,|$)') { 'yes' }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, timeout=60, env={**os.environ, "LILA_CHECK_FILE": path},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == "yes"


def download_installer() -> str:
    """Path of the verified installer. Raises ``RuntimeError``/``OSError``."""
    fd, path = tempfile.mkstemp(prefix="webview2-", suffix=".exe")
    try:
        with urllib.request.urlopen(INSTALLER_URL, timeout=60) as response, os.fdopen(fd, "wb") as fh:  # nosec - fixed https URL
            while chunk := response.read(1 << 16):
                fh.write(chunk)
        if not signed_by_microsoft(path):
            raise RuntimeError("the download is not signed by Microsoft")
    except Exception:
        os.unlink(path)
        raise
    return path


def install() -> bool:
    """Downloads and runs the installer of Microsoft (it shows its own progress)."""
    try:
        path = download_installer()
    except Exception:
        return False
    try:
        subprocess.run([path, "/install"], timeout=900)
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    return installed_version() is not None


def ensure(app_name: str, lang: str = "en") -> bool:
    """``True`` when the window can open. Asks to install the runtime if it is missing."""
    if sys.platform != "win32" or installed_version():
        return True
    question, failed = _TEXTS.get(str(lang or "en")[:2].lower(), _TEXTS["en"])
    if _message(question.format(app=app_name), app_name, True) and install():
        return True
    _message(failed.format(app=app_name, url=DOWNLOAD_PAGE), app_name, False)
    return False
