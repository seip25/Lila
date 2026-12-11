"""``lila react`` — React + Vite integration.

    lila react init      # package.json, vite.config.js, resources/react/*, example routes
    lila react dev       # Vite (HMR / Fast Refresh) + Lila dev server together
    lila react build     # vite build -> public/build (+ manifest) for production/desktop
    lila react types     # TypeScript interfaces from Pydantic schemas + models
    lila react ui        # add/update the UI kit (components/ui) in an existing project
    lila react status    # which mode pages use right now (dev / build / missing)

Node.js is only needed to develop and build; production servers and desktop
builds only serve the files in ``public/build``.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import List, Optional

import typer

app = typer.Typer(help="React + Vite: init, dev (HMR) and production build.")

SCAFFOLD_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "resources", "react_scaffold")
IMPORT_STMT = "from app.routes.web.react_pages import router as react_router"
INCLUDE_STMT = "app.include_router(react_router)"
GITIGNORE_LINES = ("node_modules/", "public/build/hot")


def _npm() -> Optional[str]:
    return shutil.which("npm") or shutil.which("npm.cmd")


def _require_npm() -> str:
    npm = _npm()
    if not npm:
        typer.secho("❌ Node.js/npm not found. Install Node.js 20+ (https://nodejs.org) to develop or build React.", fg=typer.colors.RED)
        typer.echo("   Production servers do not need Node: deploy the files in public/build.")
        raise typer.Exit(code=1)
    return npm


def is_react_project(root: str = ".") -> bool:
    """True when the project has a Vite config and a package.json."""
    has_config = any(
        os.path.isfile(os.path.join(root, name))
        for name in ("vite.config.ts", "vite.config.js", "vite.config.mjs", "vite.config.mts")
    )
    return has_config and os.path.isfile(os.path.join(root, "package.json"))


def _ensure_install(npm: str, install: bool) -> None:
    if os.path.isdir("node_modules"):
        return
    if not install:
        typer.secho("❌ node_modules/ is missing: run `npm install` first.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.secho("📦 Installing JavaScript dependencies (npm install)...", fg=typer.colors.CYAN)
    result = subprocess.run([npm, "install"])
    if result.returncode != 0:
        typer.secho("❌ npm install failed.", fg=typer.colors.RED)
        raise typer.Exit(code=result.returncode)


def _scaffold_files(variant: str = "ts", parts: tuple = ("common",)) -> List[tuple]:
    """``(source, relative target)`` pairs for the shared files + ts|js files."""
    pairs = []
    for part in (*parts, variant):
        base = os.path.join(SCAFFOLD_DIR, part)
        for dirpath, _dirs, files in os.walk(base):
            if "__pycache__" in dirpath:
                continue
            for filename in files:
                if filename.endswith(".pyc"):
                    continue
                src = os.path.join(dirpath, filename)
                pairs.append((src, os.path.relpath(src, base)))
    return pairs


def _copy_scaffold(force: bool, variant: str = "ts") -> List[str]:
    written = []
    for src, rel in _scaffold_files(variant):
        if os.path.exists(rel) and not force:
            typer.echo(f"   · kept {rel} (exists)")
            continue
        os.makedirs(os.path.dirname(rel) or ".", exist_ok=True)
        if os.path.exists(rel):
            shutil.copy2(rel, rel + ".bak")
        shutil.copy2(src, rel)
        written.append(rel)
        typer.echo(f"   + {rel}")
    return written


def _update_gitignore() -> None:
    path = ".gitignore"
    try:
        current = open(path, "r", encoding="utf-8").read() if os.path.exists(path) else ""
    except OSError:
        return
    missing = [line for line in GITIGNORE_LINES if line not in current.splitlines()]
    if not missing:
        return
    with open(path, "a", encoding="utf-8") as fh:
        if current and not current.endswith("\n"):
            fh.write("\n")
        fh.write("\n# React / Vite\n" + "\n".join(missing) + "\n")


@app.command("init")
def init(
    install: Optional[bool] = typer.Option(None, "--install/--no-install", help="Run npm install afterwards."),
    force: bool = typer.Option(False, "--force", help="Overwrite existing files (a .bak copy is kept)."),
    routes: Optional[bool] = typer.Option(None, "--routes/--no-routes", help="Register the example routes in main.py."),
    js: Optional[bool] = typer.Option(None, "--js/--ts", help="JavaScript (.jsx) instead of TypeScript (.tsx, default)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive prompts and use defaults/flags."),
):
    """Add React + Vite (TypeScript by default) to the current Lila project.

    Never overwrites existing files without --force."""
    if not os.path.exists("main.py"):
        typer.secho("❌ main.py not found. Run this inside a Lila project (lila init).", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    from lila.cli._prompts import ask_choice, ask_confirm, banner, is_interactive

    if is_interactive(yes) and install is None and routes is None and js is None:
        banner("Lila React + Vite Setup Wizard", "Configure your React frontend integration.")
        lang = ask_choice(
            "Language",
            [
                ("ts", "TypeScript (.tsx) with automatic Pydantic/Model type generation (recommended)"),
                ("js", "JavaScript (.jsx)"),
            ],
            default="ts",
        )
        js = lang == "js"
        routes = ask_confirm("Register example React routes (/react and /app) in main.py?", default=True)
        install = ask_confirm("Run `npm install` now?", default=bool(_npm()))

    use_js = bool(js)
    include_routes = True if routes is None else bool(routes)
    run_install = bool(install)

    variant = "js" if use_js else "ts"
    typer.secho(f"⚛️  Adding React + Vite ({'JavaScript' if use_js else 'TypeScript'}) to this project...", fg=typer.colors.CYAN)
    _copy_scaffold(force, variant)
    _update_gitignore()
    if include_routes:
        from lila.cli._patch import patch_main

        if patch_main("main.py", IMPORT_STMT, INCLUDE_STMT):
            typer.echo("   ~ main.py: react_router included")
    if variant == "ts":
        write_types(quiet=True)
    if run_install:
        _ensure_install(_require_npm(), True)
    typer.secho("\n✅ React is ready.", fg=typer.colors.GREEN)
    typer.echo("   lila react dev     → http://127.0.0.1:8000/react (pages) and /app (SPA), with HMR")
    typer.echo("   lila react build   → public/build for production and `lila desktop build`")


def _stop_process_tree(proc: subprocess.Popen) -> None:
    """Terminates ``proc`` and its descendants (needed for npm.cmd -> node on Windows)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32" and hasattr(signal, "CTRL_BREAK_EVENT"):
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
            proc.wait(timeout=4)
            return
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


@app.command("dev")
def dev(
    host: Optional[str] = typer.Option(None, "--host", "-h", help="Lila host"),
    port: Optional[int] = typer.Option(None, "--port", "-p", help="Lila port"),
    vite_port: int = typer.Option(5173, "--vite-port", help="Vite dev-server port"),
    install: bool = typer.Option(True, "--install/--no-install", help="npm install when node_modules/ is missing."),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Reload Python on changes"),
):
    """Run Vite (HMR, React Fast Refresh) and the Lila dev server together."""
    if not is_react_project():
        typer.secho("❌ No vite.config.js/package.json here. Run `lila react init` first.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    npm = _require_npm()
    _ensure_install(npm, install)
    if os.path.isfile("tsconfig.json") and os.path.isdir("app"):
        write_types(quiet=True)

    env = os.environ.copy()
    env["VITE_PORT"] = str(vite_port)
    typer.secho(f"⚡ Vite dev server on http://127.0.0.1:{vite_port}", fg=typer.colors.CYAN)
    popen_kwargs: dict = {"env": env}
    if sys.platform == "win32":
        # Own process group + DEVNULL stdin avoids cmd.exe's "Terminate batch job (Y/N)?" prompt.
        popen_kwargs["stdin"] = subprocess.DEVNULL
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    vite_proc = subprocess.Popen([npm, "run", "dev", "--", "--port", str(vite_port), "--strictPort"], **popen_kwargs)
    previous_handlers = {}

    def _handle_stop(_signum, _frame):
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                previous_handlers[sig] = signal.signal(sig, _handle_stop)
            except Exception:
                pass
    try:
        # Wait briefly for the hot file so the first page already uses Vite.
        hot = os.path.join("public", "build", "hot")
        for _ in range(50):
            if os.path.exists(hot) or vite_proc.poll() is not None:
                break
            time.sleep(0.1)
        if vite_proc.poll() is not None:
            typer.secho("❌ Vite exited. Check the output above.", fg=typer.colors.RED)
            raise typer.Exit(code=vite_proc.returncode or 1)
        from lila.cli.dev import start as dev_start

        dev_start(host=host, port=port, reload=reload)
    except KeyboardInterrupt:
        pass
    finally:
        for sig, prev in previous_handlers.items():
            try:
                signal.signal(sig, prev)
            except Exception:
                pass
        _stop_process_tree(vite_proc)
        hot = os.path.join("public", "build", "hot")
        if os.path.exists(hot):
            try:
                os.remove(hot)
            except OSError:
                pass


def run_build(install: bool = True, quiet: bool = False) -> bool:
    """Runs ``vite build``; returns True when a manifest was produced."""
    npm = _require_npm()
    _ensure_install(npm, install)
    if os.path.isfile("tsconfig.json") and os.path.isdir("app"):
        write_types(quiet=True)
    hot = os.path.join("public", "build", "hot")
    if os.path.exists(hot):
        os.remove(hot)
    if not quiet:
        typer.secho("📦 Building React assets (vite build)...", fg=typer.colors.CYAN)
    env = os.environ.copy()
    env.setdefault("NODE_ENV", "production")
    result = subprocess.run([npm, "run", "build"], env=env)
    if result.returncode != 0:
        typer.secho("❌ vite build failed.", fg=typer.colors.RED)
        return False
    from lila.core.vite import manifest_path

    path = manifest_path()
    if not os.path.isfile(path):
        typer.secho("❌ Build finished without a manifest. Keep `build.manifest: true` in vite.config.js.", fg=typer.colors.RED)
        return False
    return True


@app.command("build")
def build(
    install: bool = typer.Option(True, "--install/--no-install", help="npm install when node_modules/ is missing."),
):
    """Build production assets into public/build (hashed files + manifest)."""
    if not is_react_project():
        typer.secho("❌ No vite.config.js/package.json here. Run `lila react init` first.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if not run_build(install=install):
        raise typer.Exit(code=1)
    from lila.core.vite import manifest_path

    with open(manifest_path(), "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    entries = [key for key, chunk in manifest.items() if chunk.get("isEntry")]
    total = 0
    for chunk in manifest.values():
        target = os.path.join("public", "build", chunk.get("file", ""))
        if os.path.isfile(target):
            total += os.path.getsize(target)
    typer.secho(f"✅ {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} built ({total / 1024:.1f} KB of JS/CSS):", fg=typer.colors.GREEN)
    for entry in entries:
        typer.echo(f"   {entry} → public/build/{manifest[entry]['file']}")
    typer.echo("   Deploy public/build with the app; Node is not needed on the server.")


UI_PATHS = (
    os.path.join("resources", "react", "components", "ui"),
    os.path.join("resources", "react", "lila"),
)


def copy_ui(force: bool = False, quiet: bool = False) -> List[str]:
    """Copies the UI kit (components/ui) and the @lila client files that are missing."""
    written = []
    for src, rel in _scaffold_files("common", parts=()):
        if not rel.startswith(UI_PATHS):
            continue
        if os.path.exists(rel) and not force:
            continue
        os.makedirs(os.path.dirname(rel), exist_ok=True)
        if os.path.exists(rel):
            shutil.copy2(rel, rel + ".bak")
        shutil.copy2(src, rel)
        written.append(rel)
        if not quiet:
            typer.echo(f"   + {rel}")
    return written


@app.command("ui")
def ui_command(
    force: bool = typer.Option(False, "--force", help="Overwrite existing kit files (a .bak copy is kept)."),
):
    """Add (or update with --force) the UI kit in resources/react/components/ui and the @lila client."""
    if not is_react_project():
        typer.secho("❌ Run `lila react init` first.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    written = copy_ui(force=force)
    css = os.path.join("resources", "react", "app.css")
    if os.path.isfile(css) and "components/ui/ui.css" not in open(css, encoding="utf-8").read():
        typer.secho('   ⚠️ Add  @import "./components/ui/ui.css";  to resources/react/app.css (after @source).', fg=typer.colors.YELLOW)
    typer.secho(f"✅ UI kit ready ({len(written)} file(s) written).", fg=typer.colors.GREEN)


def write_types(quiet: bool = False) -> bool:
    """Regenerates resources/react/types/lila.ts (TypeScript projects)."""
    from lila.core.config import ConfigLoader
    from lila.core.typescript import write

    ConfigLoader.load()
    try:
        path, counts, errors, changed = write()
    except Exception as exc:
        typer.secho(f"⚠️ Could not generate TypeScript types: {exc}", fg=typer.colors.YELLOW)
        return False
    for error in errors:
        typer.secho(f"   ⚠️ skipped {error}", fg=typer.colors.YELLOW)
    if not quiet or changed:
        state = "updated" if changed else "up to date"
        typer.secho(
            f"🧩 {path} {state}: {counts['tables']} model(s), {counts['schemas']} schema(s)",
            fg=typer.colors.GREEN,
        )
    if os.path.isfile("main.py"):
        write_routes(quiet=True)
    return True


@app.command("types")
def types_command():
    """Generate TypeScript interfaces (resources/react/types/lila.ts) from Pydantic schemas and models in app/."""
    if not os.path.isdir("app"):
        typer.secho("❌ app/ not found. Run this in the project root.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if not write_types():
        raise typer.Exit(code=1)
    if os.path.isfile("main.py"):
        write_routes(quiet=True)


def write_routes(quiet: bool = False) -> bool:
    """Regenerates resources/react/types/routes.ts from routes in main:app."""
    from lila.core.config import ConfigLoader
    from lila.core.typescript import write_routes as _write_routes

    ConfigLoader.load()
    try:
        path, count, changed = _write_routes()
    except Exception as exc:
        typer.secho(f"⚠️ Could not generate TypeScript routes: {exc}", fg=typer.colors.YELLOW)
        return False
    if not quiet or changed:
        state = "updated" if changed else "up to date"
        typer.secho(f"🧭 {path} {state}: {count} route(s)", fg=typer.colors.GREEN)
    return True


@app.command("routes")
def routes_command():
    """Generate client-side TypeScript route helpers (resources/react/types/routes.ts) from main:app."""
    if not os.path.isfile("main.py"):
        typer.secho("❌ main.py not found. Run this in the project root.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if not write_routes():
        raise typer.Exit(code=1)


@app.command("status")
def status():
    """Show whether pages load assets from Vite (dev), the build, or nothing."""
    from lila.core.config import ConfigLoader

    ConfigLoader.load()
    from lila.core.vite import status as vite_status

    mode, detail = vite_status()
    color = {"dev": typer.colors.CYAN, "build": typer.colors.GREEN}.get(mode, typer.colors.YELLOW)
    typer.secho(f"  {mode}: {detail}", fg=color)
    if mode == "missing":
        raise typer.Exit(code=1)


def main():  # pragma: no cover - console script
    app()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
