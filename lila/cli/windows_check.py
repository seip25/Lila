"""Windows part of ``lila doctor``: PATH, permissions and desktop tools.

The usual problem: Python installed for all users (``C:\\Python314``) is read
only without an administrator, so ``pip`` puts ``lila.exe`` in a folder of the
user that is not in PATH and the terminal answers "lila is not recognized".
The next step is worse: a terminal opened as administrator leaves files in the
cache of pip that later the user cannot read ("Permission denied").
``python -m lila doctor --fix`` adds that folder to the PATH of the user, which
never needs an administrator.
"""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple


@dataclass
class Check:
    ok: bool
    en: str
    es: str
    fix: Optional[Callable[[], object]] = None  # only for changes that need no administrator
    fix_en: str = ""
    fix_es: str = ""
    after_en: str = ""
    after_es: str = ""


def in_virtualenv() -> bool:
    return sys.prefix != sys.base_prefix


def scripts_dir() -> str:
    """Folder where pip put ``lila.exe`` for this Python."""
    system = sysconfig.get_path("scripts")
    if in_virtualenv() or os.path.isfile(os.path.join(system, "lila.exe")):
        return system
    user = sysconfig.get_path("scripts", f"{os.name}_user")
    return user if os.path.isfile(os.path.join(user, "lila.exe")) else system


def _same(a: str, b: str) -> bool:
    def norm(value: str) -> str:
        return os.path.normcase(os.path.normpath(os.path.expandvars(value.strip().strip('"'))))

    return bool(a.strip()) and norm(a) == norm(b)


def path_has(folder: str, value: str) -> bool:
    return any(_same(entry, folder) for entry in value.split(";"))


def read_user_path(key: str = "Environment") -> Tuple[str, int]:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            value, kind = winreg.QueryValueEx(handle, "Path")
            return str(value or ""), kind
    except OSError:
        return "", winreg.REG_EXPAND_SZ


def add_to_user_path(folder: str, key: str = "Environment") -> bool:
    """Adds ``folder`` at the end of the PATH of the user, keeping what it has."""
    import winreg

    value, kind = read_user_path(key)
    if path_has(folder, value):
        return False
    updated = f"{value.rstrip(';')};{folder}" if value.strip(";") else folder
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as handle:
        winreg.SetValueEx(handle, "Path", 0, kind if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_EXPAND_SZ, updated)
    if key == "Environment":
        import ctypes

        # New terminals see the change without signing out.
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 3000, None)
    return True


def _writable(folder: str) -> bool:
    probe = os.path.join(folder, f".lila-check-{os.getpid()}")
    try:
        with open(probe, "x"):
            pass
        os.remove(probe)
        return True
    except OSError:
        return False


def pip_cache_dir() -> str:
    return os.environ.get("PIP_CACHE_DIR") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "pip", "cache")


def locked_files(folder: str) -> List[str]:
    """Files that this user cannot read: left by a pip that ran as administrator."""
    locked = []
    for current, _dirs, names in os.walk(folder):
        for name in names:
            path = os.path.join(current, name)
            try:
                with open(path, "rb"):
                    pass
            except PermissionError:
                locked.append(path)
            except OSError:
                pass
    return locked


def _remove_all(paths: List[str]) -> None:
    for path in paths:
        os.remove(path)


def execution_policy() -> str:
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "foreach ($s in 'MachinePolicy','UserPolicy','CurrentUser','LocalMachine') { $p = Get-ExecutionPolicy -Scope $s; if ($p -ne 'Undefined') { \"$p\"; exit } }; 'Restricted'"],
            capture_output=True, text=True, timeout=20)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _check_command() -> Check:
    folder = scripts_dir()
    if in_virtualenv():
        return Check(True, f"Virtual environment: {sys.prefix}", f"Entorno virtual: {sys.prefix}")
    if path_has(folder, os.environ.get("PATH", "")):
        return Check(True, "The `lila` command is in PATH", "El comando `lila` está en PATH")
    if path_has(folder, read_user_path()[0]):
        return Check(False, "The `lila` command is in PATH, but this terminal is older: open a new one",
                     "El comando `lila` está en PATH, pero esta terminal es anterior: abre una nueva")
    return Check(
        False,
        f"The terminal does not find `lila`: it is in {folder}, which is not in PATH. Meanwhile `python -m lila` works the same",
        f"La terminal no encuentra `lila`: está en {folder}, que no está en PATH. Mientras tanto `python -m lila` hace lo mismo",
        fix=lambda: add_to_user_path(folder),
        fix_en="Add that folder to the PATH of your user (no administrator needed)?",
        fix_es="¿Agregar esa carpeta al PATH de tu usuario (no pide administrador)?",
        after_en="Open a new terminal",
        after_es="Abre una terminal nueva",
    )


def run_checks(project_dir: str = ".") -> List[Check]:
    checks = [_check_command()]
    if not in_virtualenv():
        if _writable(sysconfig.get_path("purelib")):
            checks.append(Check(True, "pip can write in this Python", "pip puede escribir en este Python"))
        else:
            checks.append(Check(
                False,
                f"{sys.base_prefix} can only be changed by an administrator. Use one environment per project: python -m venv .venv",
                f"{sys.base_prefix} solo lo puede cambiar un administrador. Usa un entorno por proyecto: python -m venv .venv"))
    locked = locked_files(pip_cache_dir())
    if locked:
        names = ", ".join(sorted({os.path.basename(path) for path in locked})[:3])
        checks.append(Check(
            False,
            f"pip answers \"Permission denied\": {len(locked)} file(s) of its cache belong to an administrator ({names}). "
            "It happens after using pip in a terminal opened as administrator. Without deleting them: pip install --no-cache-dir ...",
            f"pip responde \"Permission denied\": {len(locked)} archivo(s) de su caché son de un administrador ({names}). "
            "Pasa después de usar pip en una terminal abierta como administrador. Sin borrarlos: pip install --no-cache-dir ...",
            fix=lambda: _remove_all(locked),
            fix_en="Delete those copies (pip downloads them again)?",
            fix_es="¿Borrar esas copias (pip las vuelve a descargar)?",
        ))
    policy = execution_policy()
    if policy in ("Restricted", "AllSigned"):
        checks.append(Check(
            False,
            f"PowerShell does not run scripts ({policy}), so .venv\\Scripts\\Activate.ps1 fails. Allow local ones: "
            "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned. Or use .venv\\Scripts\\activate.bat in cmd",
            f"PowerShell no ejecuta scripts ({policy}), por eso falla .venv\\Scripts\\Activate.ps1. Permite los locales: "
            "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned. O usa .venv\\Scripts\\activate.bat en cmd"))
    elif policy:
        checks.append(Check(True, f"PowerShell runs local scripts ({policy})", f"PowerShell ejecuta scripts locales ({policy})"))
    project = os.path.normcase(os.path.abspath(project_dir))
    cloud = [os.environ.get(name) for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
    if any(folder and project.startswith(os.path.normcase(folder) + os.sep) for folder in cloud):
        checks.append(Check(
            False,
            "The project is inside OneDrive, which locks files while it syncs (SQLite, node_modules, builds). Move it, for example to C:\\projects",
            "El proyecto está dentro de OneDrive, que bloquea archivos al sincronizar (SQLite, node_modules, compilaciones). Muévelo, por ejemplo a C:\\proyectos"))
    return checks


def desktop_checks() -> List[Check]:
    """Only advice: none of this is needed for a web project."""
    import importlib.util

    from lila.cli import installers
    from lila.core import webview2

    version = webview2.installed_version()
    missing = [name for name, module in (("pywebview", "webview"), ("pyinstaller", "PyInstaller")) if not importlib.util.find_spec(module)]
    return [
        Check(bool(version), f"WebView2 {version}" if version else f"WebView2 is missing: {webview2.DOWNLOAD_PAGE}",
              f"WebView2 {version}" if version else f"Falta WebView2: {webview2.DOWNLOAD_PAGE}"),
        Check(not missing, "pywebview and PyInstaller", "pywebview y PyInstaller") if not missing else
        Check(False, f"Missing {', '.join(missing)}: pip install \"lila-framework[desktop]\"",
              f"Falta {', '.join(missing)}: pip install \"lila-framework[desktop]\""),
        Check(bool(installers.find_wix()), "WiX (.msi)" if installers.find_wix() else "WiX is missing (.msi): dotnet tool install --global wix",
              "WiX (.msi)" if installers.find_wix() else "Falta WiX (.msi): dotnet tool install --global wix"),
        Check(bool(installers.find_makeappx()),
              "Windows SDK (.msix)" if installers.find_makeappx() else "The Windows SDK is missing (.msix for Microsoft Store): winget install Microsoft.WindowsSDK.10.0.26100",
              "Windows SDK (.msix)" if installers.find_makeappx() else "Falta el SDK de Windows (.msix para Microsoft Store): winget install Microsoft.WindowsSDK.10.0.26100"),
    ]


def report(fix: bool = False, lang: str = "en", desktop: bool = False) -> bool:
    """Prints the checks and, with ``fix``, repairs what it can. ``True`` if nothing is left to fix."""
    import typer

    from lila.cli._prompts import ask_confirm, is_interactive

    es = lang[:2] == "es"
    typer.echo("Windows")
    healthy = True
    for check in run_checks():
        if check.ok:
            typer.secho(f"  ✅ {check.es if es else check.en}", fg=typer.colors.GREEN)
            continue
        typer.secho(f"  ⚠️ {check.es if es else check.en}", fg=typer.colors.YELLOW)
        if check.fix and (fix or is_interactive()) and (not is_interactive() or ask_confirm(f"     {check.fix_es if es else check.fix_en}", default=True)):
            try:
                check.fix()
                typer.secho("  ✅ " + ("Listo" if es else "Done") + (f". {check.after_es if es else check.after_en}" if check.after_en else ""), fg=typer.colors.GREEN)
                continue
            except OSError as exc:
                typer.secho(f"  ❌ {exc}", fg=typer.colors.RED)
        elif check.fix:
            typer.echo("     python -m lila doctor --fix")
        healthy = False
    if desktop:
        typer.echo("\n" + ("Apps de escritorio" if es else "Desktop apps"))
        for check in desktop_checks():
            typer.secho(f"  {'✅' if check.ok else 'ℹ️'} {check.es if es else check.en}", fg=typer.colors.GREEN if check.ok else None)
    typer.echo("")
    return healthy
