import os
import sys
from typing import Optional
import typer

# Ensure UTF-8 output on Windows consoles and redirected streams.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
from lila.cli.scaffold import main as scaffold_main
from lila.cli.dev import start as dev_start
from lila.cli.desktop import app as desktop_app
from lila.cli.auth import app as auth_app
from lila.cli.create_panel_admin import app as admin_app
from lila.cli.migrations import app as migrations_app
from lila.cli.model import app as model_app
from lila.cli.scaffold_crud import app as crud_app
from lila.cli.optimize import main as optimize_main
from lila.cli.secret_key import app as secret_key_app
from lila.cli.seo import app as seo_app
from lila.cli.worker import app as worker_app
from lila.cli.deploy import app as deploy_app
from lila.cli.css import app as css_app
from lila.cli.bench import bench as bench_command
from lila.cli.backup import app as backup_app
from lila.cli.react import app as react_app

app = typer.Typer(
    name="lila",
    help="Lila Framework CLI — full-stack Python: Jinja SPA, React (Vite), desktop apps, AI helper.",
    add_completion=False
)

# Attach subcommands
@app.command("init")
def init(
    template: Optional[str] = typer.Option(None, "--template", "-t", help="web (default) | react | auth | react-auth | full | desktop"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Use the defaults, no questions (CI, scripts)"),
    install: bool = typer.Option(False, "--install", help="npm install for React templates"),
):
    """Scaffold a new Lila project in the current directory (never overwrites files)."""
    scaffold_main(template=template, yes=yes, install=install)

@app.command("dev")
def dev(
    host: str = typer.Option(None, "--host", "-h", help="Host address"),
    port: int = typer.Option(None, "--port", "-p", help="Port number"),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Hot-reload"),
):
    """Run local development server with auto-reload."""
    dev_start(host=host, port=port, reload=reload)


@app.command("run")
def run(
    host: str = typer.Option(None, "--host", "-h", help="Bind address"),
    port: int = typer.Option(None, "--port", "-p", help="Port"),
    workers: int = typer.Option(1, "--workers", "-w", help="Number of worker processes"),
    proxy_headers: bool = typer.Option(True, "--proxy-headers/--no-proxy-headers", help="Enable X-Forwarded-* proxy headers"),
    forwarded_allow_ips: str = typer.Option("127.0.0.1", "--forwarded-allow-ips", help="Allowed IPs for proxy headers (comma-separated or '*')"),
    server: str = typer.Option("", "--server", help="uvicorn (default) or granian (pip install granian). Also LILA_SERVER in .env."),
    max_rss: int = typer.Option(0, "--max-rss", help="granian only: restart a worker above this RSS in MB (0 = off)."),
    access_log: Optional[bool] = typer.Option(None, "--access-log/--no-access-log", help="Print HTTP access logs (default: off when DEBUG=False)."),
    log_level: str = typer.Option("", "--log-level", help="Server log level: debug|info|warning|error|critical (default: warning when DEBUG=False)."),
    graceful_timeout: Optional[int] = typer.Option(None, "--graceful-timeout", help="Seconds to wait for open connections (SSE/WS) on shutdown (default: 5 or LILA_GRACEFUL_TIMEOUT)."),
    preload: Optional[bool] = typer.Option(None, "--preload/--no-preload", help="Linux, 2+ workers: load the app once and share its memory (default: on or LILA_PRELOAD)."),
):
    """Run the production server (no reload)."""
    from lila.core.config import (
        ConfigLoader, ENV_CONFIG, server_graceful_timeout, server_logging_options, unshared_cache_driver,
    )

    if not os.path.exists("main.py"):
        typer.secho("❌ main.py not found. Run this command inside your project root.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    ConfigLoader.load()
    bind_host = host or ENV_CONFIG.get("HOST", "127.0.0.1")
    bind_port = int(port or ENV_CONFIG.get("PORT", 8000) or 8000)
    use_access_log, resolved_log_level = server_logging_options(
        access_log=access_log,
        log_level=log_level,
    )
    if access_log is not None:
        os.environ["LILA_ACCESS_LOG"] = "1" if use_access_log else "0"
        ConfigLoader._data["LILA_ACCESS_LOG"] = use_access_log
    if log_level:
        os.environ["LILA_LOG_LEVEL"] = resolved_log_level
        ConfigLoader._data["LILA_LOG_LEVEL"] = resolved_log_level
    unshared = unshared_cache_driver(workers, ENV_CONFIG.get("CACHE_DRIVER", "auto"))
    if unshared:
        typer.secho(
            f"⚠️ Multiple workers with CACHE_DRIVER={unshared}: rate limits and server-side sessions are not "
            "reliably shared. Use CACHE_DRIVER=auto (no extra service) or CACHE_DRIVER=redis.",
            fg=typer.colors.YELLOW,
        )
    os.environ["LILA_WORKERS"] = str(workers)  # tells each worker whether CACHE_DRIVER=auto must share
    server = (server or str(ENV_CONFIG.get("LILA_SERVER", "uvicorn") or "uvicorn")).lower()
    if server == "granian":
        try:
            from granian import Granian
            from granian.constants import Interfaces
        except ImportError:
            typer.secho("❌ granian is not installed: pip install granian", fg=typer.colors.RED)
            raise typer.Exit(code=1)
        os.environ["LILA_PROXY_HEADERS"] = "1" if proxy_headers else "0"
        os.environ["LILA_FORWARDED_ALLOW_IPS"] = forwarded_allow_ips
        typer.secho(f"🚀 Lila on http://{bind_host}:{bind_port} (granian, {workers} worker(s))", fg=typer.colors.CYAN)
        options = dict(
            address=bind_host,
            port=bind_port,
            interface=Interfaces.ASGI,
            workers=workers,
            log_access=use_access_log,
        )
        try:
            from granian.log import LogLevels

            options["log_level"] = LogLevels(resolved_log_level)
        except Exception:
            pass
        if max_rss:
            options["workers_max_rss"] = max_rss
        Granian("lila.core.granian_entry:app", **options).serve()
        return

    from lila.core.prefork import run_server
    from lila.core.sse import signal_shutdown

    shutdown_timeout = server_graceful_timeout(graceful_timeout if isinstance(graceful_timeout, int) else None)
    typer.secho(f"🚀 Lila v{__import__('lila').__version__} on http://{bind_host}:{bind_port} ({workers} worker(s))", fg=typer.colors.CYAN)
    options = dict(
        app="main:app",
        host=bind_host,
        port=bind_port,
        workers=workers,
        preload=preload if isinstance(preload, bool) else None,
        proxy_headers=proxy_headers,
        forwarded_allow_ips=forwarded_allow_ips,
        access_log=use_access_log,
        log_level=resolved_log_level,
        timeout_graceful_shutdown=shutdown_timeout,
    )
    if os.name == "posix" and sys.argv[1:2] == ["run"]:
        # Same process id, without the ~8 MB of the command line tools.
        import json

        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, "-m", "lila.core.prefork", json.dumps(options)])
    try:
        run_server(**options)
    finally:
        signal_shutdown()


@app.command("routes")
def routes():
    """List the registered routes of main:app."""
    if not os.path.exists("main.py"):
        typer.secho("❌ main.py not found.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        import importlib

        main_module = importlib.import_module("main")
        app_obj = main_module.app
    except Exception as exc:
        typer.secho(f"❌ Could not import main:app: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    rows = []
    for route in getattr(app_obj, "routes", []):
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None)
        if not path:
            continue
        rows.append((path, ",".join(sorted(methods)) if methods else "WS/MOUNT"))
    for path, methods in sorted(rows):
        typer.echo(f"  {methods:<20} {path}")
    typer.echo(f"\n{len(rows)} routes.")


i18n_app = typer.Typer(help="Translation tools.")


@i18n_app.command("check")
def i18n_check(
    strict: bool = typer.Option(False, "--strict", help="Exit with code 1 when keys are missing (CI)."),
    limit: int = typer.Option(15, "--limit", help="Max keys listed per language."),
):
    """List translation keys used in templates/code that a language lacks."""
    from lila.core.i18n_check import check

    report = check(".")
    typer.secho(f"🌍 {report['used']} keys used · languages: {', '.join(report['languages'])}", fg=typer.colors.CYAN)
    problems = 0
    for lang, keys in report["missing"].items():
        problems += len(keys)
        typer.secho(f"  ❌ {lang}: {len(keys)} missing", fg=typer.colors.RED)
        for key in keys[:limit]:
            typer.echo(f"     - {key}")
        if len(keys) > limit:
            typer.echo(f"     … +{len(keys) - limit}")
    for lang, keys in report["parity"].items():
        typer.secho(f"  ⚠️  {lang}: {len(keys)} keys exist in other app/locales files but not here", fg=typer.colors.YELLOW)
        for key in keys[:limit]:
            typer.echo(f"     - {key}")
    if not report["missing"] and not report["parity"]:
        typer.secho("  ✅ Every used key exists in every language.", fg=typer.colors.GREEN)
    if strict and problems:
        raise typer.Exit(code=1)


app.add_typer(i18n_app, name="i18n", help="Translation tools (lila i18n check).")

tasks_app = typer.Typer(help="SQLite task queue (app/data/lila_tasks.db).")


@tasks_app.command("stats")
def tasks_stats():
    """Count tasks by status."""
    from lila.core.config import ConfigLoader
    from lila.core import tasks as lila_tasks

    ConfigLoader.load()
    data = lila_tasks.stats()
    typer.echo("  " + ("  ".join(f"{k}: {v}" for k, v in sorted(data.items())) or "queue is empty"))


@tasks_app.command("list")
def tasks_list(status: str = typer.Option("", "--status", "-s", help="queued|running|done|dead"),
               limit: int = typer.Option(30, "--limit", "-n")):
    """List recent tasks."""
    import datetime as _dt
    from lila.core.config import ConfigLoader
    from lila.core import tasks as lila_tasks

    ConfigLoader.load()
    for row in lila_tasks.list_tasks(status or None, limit):
        when = _dt.datetime.fromtimestamp(row["run_at"]).strftime("%Y-%m-%d %H:%M:%S")
        error = (row["last_error"] or "").splitlines()[0][:60] if row["last_error"] else ""
        typer.echo(f"  #{row['id']:<6} {row['status']:<8} {row['attempts']}/{row['max_attempts']}  {when}  {row['name']}  {error}")


@tasks_app.command("retry")
def tasks_retry(task_id: int):
    """Queue a dead (or done) task again."""
    from lila.core.config import ConfigLoader
    from lila.core import tasks as lila_tasks

    ConfigLoader.load()
    typer.echo("✅ queued again" if lila_tasks.retry(task_id) else "❌ task not found or still pending")


@tasks_app.command("purge")
def tasks_purge(status: str = typer.Option("done", "--status", "-s")):
    """Delete finished tasks (default: done)."""
    from lila.core.config import ConfigLoader
    from lila.core import tasks as lila_tasks

    ConfigLoader.load()
    typer.echo(f"🧹 removed {lila_tasks.purge(status)} task(s)")


schedule_app = typer.Typer(help="Scheduled jobs (@every / @cron).")


def _load_schedule():
    import importlib
    from lila.core.config import ConfigLoader

    ConfigLoader.load()
    os.environ["SCHEDULER_ENABLED"] = "false"
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    importlib.import_module("main")
    from lila.core import scheduler

    return scheduler


@schedule_app.command("list")
def schedule_list():
    """Show registered jobs, their schedule and last run."""
    import datetime as _dt

    scheduler = _load_schedule()
    runs = scheduler.last_runs()
    if not scheduler.jobs():
        typer.echo("No @every/@cron jobs registered (import their module from main.py).")
    for job in scheduler.jobs():
        info = runs.get(job.name) or {}
        last = _dt.datetime.fromtimestamp(info["last_run"]).strftime("%Y-%m-%d %H:%M") if info.get("last_run") else "never"
        typer.echo(f"  {job.name:<45} {job.describe():<28} last: {last} ({info.get('last_status') or '-'})")


@schedule_app.command("run")
def schedule_run(name: str):
    """Run one job now (name as shown by `lila schedule list`)."""
    import asyncio

    scheduler = _load_schedule()
    job = next((j for j in scheduler.jobs() if j.name == name or j.name.endswith(f":{name}")), None)
    if job is None:
        typer.secho(f"❌ job '{name}' not found", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.echo(f"▶️  {job.name}: {asyncio.run(scheduler.run_job(job))}")


app.add_typer(tasks_app, name="tasks", help="SQLite task queue: stats, list, retry, purge.")
app.add_typer(schedule_app, name="schedule", help="Scheduled jobs: list, run.")


@app.command("doctor")
def doctor(
    fix: bool = typer.Option(False, "--fix", help="Repair what needs no administrator (Windows: adds `lila` to the PATH of your user)"),
    desktop: bool = typer.Option(False, "--desktop", help="Windows: also check WebView2 and the tools for .msi and .msix"),
):
    """Check this computer (Windows) and the project: configuration, secret, database and templates.

    If the terminal does not find `lila`: python -m lila doctor --fix
    """
    import asyncio
    from lila.core.config import ConfigLoader, ENV_CONFIG, get_secret_key

    if sys.platform == "win32":
        import locale

        from lila.cli.deploy_setup import read_env_file
        from lila.cli.windows_check import report

        language = read_env_file(".env").get("LANG_DEFAULT") or (locale.getlocale()[0] or "en")
        report(fix=fix, lang="es" if language[:2].lower() == "es" or language.lower().startswith("spanish") else "en", desktop=desktop)

    if not os.path.exists("main.py") or not os.path.exists("app"):
        typer.secho("❌ Not a Lila project root (main.py/app missing).", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    ok = True
    typer.echo("🩺 Lila doctor\n")

    if sys.version_info < (3, 10):
        typer.secho("  ❌ Python >=3.10 is required.", fg=typer.colors.RED)
        ok = False
    else:
        typer.secho(f"  ✅ Python {sys.version.split()[0]}", fg=typer.colors.GREEN)

    if os.path.exists(".env"):
        typer.secho("  ✅ .env found", fg=typer.colors.GREEN)
    else:
        typer.secho("  ⚠️ .env not found; defaults will be used.", fg=typer.colors.YELLOW)

    ConfigLoader.load()
    secret = get_secret_key()
    if len(secret) >= 32:
        typer.secho("  ✅ SECRET_KEY is set (>=32 chars)", fg=typer.colors.GREEN)
    else:
        typer.secho("  ⚠️ SECRET_KEY is short; rotate it with 'lila secret-key'.", fg=typer.colors.YELLOW)

    try:
        from app.connections import connection

        async def _check_db():
            return await connection.query_async("SELECT 1 AS ok", return_row=True)

        row = asyncio.run(_check_db())
        typer.secho(f"  ✅ Database reachable ({connection.type})", fg=typer.colors.GREEN)
        if row is None:
            ok = False
    except Exception as exc:
        typer.secho(f"  ❌ Database check failed: {exc}", fg=typer.colors.RED)
        ok = False

    project_templates = os.path.isdir(os.path.join("resources", "html"))
    package_templates = os.path.isdir(os.path.join(os.path.dirname(__file__), "..", "resources", "html"))
    if project_templates or package_templates:
        typer.secho("  ✅ Templates available", fg=typer.colors.GREEN)
    else:
        typer.secho("  ❌ No templates found.", fg=typer.colors.RED)
        ok = False

    if os.path.isdir("public"):
        typer.secho("  ✅ public/ found", fg=typer.colors.GREEN)
    else:
        typer.secho("  ⚠️ public/ not found; bundled assets will be used.", fg=typer.colors.YELLOW)

    if ENV_CONFIG.get_bool("DEBUG", False):
        typer.secho("  ⚠️ DEBUG=True. Disable it in production.", fg=typer.colors.YELLOW)

    from lila.core.config import validate_settings

    cfg_errors, cfg_warnings = validate_settings()
    for message in cfg_errors:
        typer.secho(f"  ❌ .env: {message}", fg=typer.colors.RED)
        ok = False
    for message in cfg_warnings:
        typer.secho(f"  ⚠️ .env: {message}", fg=typer.colors.YELLOW)
    if not cfg_errors:
        typer.secho("  ✅ .env values are valid", fg=typer.colors.GREEN)

    try:
        from lila.core.i18n_check import check as i18n_report

        report = i18n_report(".")
        missing = sum(len(v) for v in report["missing"].values())
        if missing:
            langs = ", ".join(f"{k} ({len(v)})" for k, v in report["missing"].items())
            typer.secho(f"  ⚠️ Translations: missing keys in {langs}. Run `lila i18n check`.", fg=typer.colors.YELLOW)
        else:
            typer.secho(f"  ✅ Translations complete ({report['used']} keys used)", fg=typer.colors.GREEN)
    except Exception as exc:
        typer.secho(f"  ⚠️ Could not check translations: {exc}", fg=typer.colors.YELLOW)

    if os.path.isfile(os.path.join("public", "css", "lila.css")):
        typer.secho("  ✅ Compiled Tailwind CSS found (public/css/lila.css)", fg=typer.colors.GREEN)
    elif not ENV_CONFIG.get_bool("DEBUG", False):
        typer.secho("  ⚠️ No compiled CSS: run `lila css build` (pages load the 270 KB Tailwind runtime).", fg=typer.colors.YELLOW)

    import importlib.util as _ilu

    if _ilu.find_spec("websockets") or _ilu.find_spec("wsproto"):
        typer.secho("  ✅ WebSocket support (websockets/wsproto)", fg=typer.colors.GREEN)
    else:
        typer.secho("  ⚠️ No WebSocket library: ws_hub/useWebSocket return 404. pip install websockets", fg=typer.colors.YELLOW)

    from lila.cli.react import is_react_project

    if is_react_project():
        from lila.core.vite import hot_file, status as vite_status

        mode, detail = vite_status()
        if mode == "build":
            typer.secho("  ✅ React assets built (public/build manifest)", fg=typer.colors.GREEN)
        elif mode == "dev":
            typer.secho(f"  ✅ React pages use the Vite dev server ({detail})", fg=typer.colors.GREEN)
        else:
            level = typer.colors.YELLOW if ENV_CONFIG.get_bool("DEBUG", False) else typer.colors.RED
            typer.secho("  ⚠️ React assets missing: run `lila react build` (or `lila react dev`).", fg=level)
            if not ENV_CONFIG.get_bool("DEBUG", False):
                ok = False
        if os.path.isfile(hot_file()) and not ENV_CONFIG.get_bool("DEBUG", False):
            typer.secho("  ⚠️ public/build/hot exists but DEBUG=False (ignored); delete it before deploying.", fg=typer.colors.YELLOW)

    from lila.core.desktop import exclude_patterns

    patterns = exclude_patterns()
    if patterns:
        typer.secho(f"  ✅ Desktop builds exclude: {', '.join(patterns)}", fg=typer.colors.GREEN)

    if not ok:
        raise typer.Exit(code=1)
    typer.secho("\n✅ Project looks healthy.", fg=typer.colors.GREEN)


app.add_typer(desktop_app, name="desktop", help="Desktop mode: run locally in native window or build .exe bundle.")
app.add_typer(auth_app, name="auth", help="Generate Auth 2.0 (OAuth 2.0, login, register, dashboard).")
app.add_typer(admin_app, name="admin", help="Setup Admin Panel 2.0 and superuser credentials.")
app.add_typer(migrations_app, name="migrate", help="Run database migrations.")
app.add_typer(migrations_app, name="migrations", help="Run database migrations (alias).")
app.add_typer(model_app, name="model", help="Generate and inspect ActiveRecord models.")
app.add_typer(crud_app, name="crud", help="Generate full CRUD routes, schemas, and DataTable view.")

@app.command("optimize")
def optimize():
    """Minify JS/CSS assets and convert PNG/JPG images to WebP."""
    optimize_main()

app.add_typer(secret_key_app, name="secret-key", help="Generate and rotate SECRET_KEY in .env.")
app.add_typer(seo_app, name="seo", help="Generate sitemap.xml and robots.txt.")
app.add_typer(worker_app, name="worker", help="Run background task worker process.")
app.add_typer(deploy_app, name="deploy", help="Generate production deployment configurations (systemd, Nginx, Windows).")
app.command("bench", help="Benchmark a running server (req/s, latency, RSS).")(bench_command)
app.add_typer(css_app, name="css", help="Compile Tailwind CSS for production (no Node.js).")
app.add_typer(backup_app, name="backup", help="Hot atomic SQLite database backup using sqlite3.backup().")
app.add_typer(react_app, name="react", help="React + Vite: init, dev (HMR), build (public/build), status.")

if __name__ == "__main__":
    app()
