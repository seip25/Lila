import os
import sys
import time
import socket
import threading
import subprocess
import shutil
import tempfile
import secrets
import typer
from typing import Annotated, Optional, Any, List

app = typer.Typer(help="Lila Desktop CLI - Run and bundle full-stack Python apps as native desktop applications.")

# The native bridge (window.pywebview.api) lives in lila.core.desktop_bridge so
# `lila desktop dev` and the frozen bootstrap share one implementation.
from lila.core.desktop_bridge import DesktopBridge  # noqa: E402,F401


def acquire_single_instance_lock(app_name: str) -> Optional[Any]:
    """Ensures only one instance of the desktop application runs at a time."""
    clean_name = "".join(c for c in app_name if c.isalnum() or c in ("_", "-")) or "LilaDesktop"
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            mutex = kernel32.CreateMutexW(None, True, f"Local\\LilaDesktop_{clean_name}")
            last_err = ctypes.get_last_error()
            if last_err == 183:  # ERROR_ALREADY_EXISTS
                if mutex:
                    kernel32.CloseHandle(mutex)
                return None
            return mutex
        except Exception:
            return True
    else:
        try:
            import fcntl
            lock_path = os.path.join(tempfile.gettempdir(), f"lila_{clean_name}.lock")
            lock_fd = open(lock_path, "w")
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock_fd
        except (IOError, OSError):
            return None


def find_free_port(preferred_port: int = 8000) -> int:
    """Finds a free port on 127.0.0.1 starting with the preferred port."""
    if preferred_port > 0:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", preferred_port))
                return preferred_port
        except OSError:
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_uvicorn_thread(host: str, port: int, server_holder: list, error_holder: list):
    """Runs uvicorn in a background thread with signal handlers disabled."""
    try:
        cwd = os.getcwd()
        if cwd not in sys.path:
            sys.path.insert(0, cwd)
        elif sys.path[0] != cwd:
            sys.path.remove(cwd)
            sys.path.insert(0, cwd)

        import uvicorn
        import main as app_module

        config = uvicorn.Config(
            app_module.app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            reload=False,
            log_config=None,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None
        server_holder.append(server)
        server.run()
    except Exception as exc:
        error_holder.append(exc)


def launch_native_browser(url: str, width: int = 1200, height: int = 800) -> Optional[subprocess.Popen]:
    """Fallback mode: launches Edge, Chrome, or Brave in standalone app mode."""
    candidates = []
    if sys.platform == "win32":
        candidates = [
            os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe"),
            os.path.expandvars(r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe"),
            "msedge",
            "chrome",
            "brave"
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"
        ]
    else:
        candidates = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"]

    executable = None
    for cand in candidates:
        if os.path.isabs(cand) and os.path.isfile(cand):
            executable = cand
            break
        elif shutil.which(cand):
            executable = shutil.which(cand)
            break

    if not executable:
        return None

    user_data_dir = tempfile.mkdtemp(prefix="lila_desktop_")
    cmd = [
        executable,
        f"--app={url}",
        f"--window-size={width},{height}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check"
    ]
    proc = subprocess.Popen(cmd)
    proc._lila_user_data_dir = user_data_dir  # type: ignore[attr-defined]
    return proc


def _load_project_routes(patterns: List[str]):
    """Imports main:app in desktop mode and returns ``(all_routes, statuses)``."""
    import importlib
    from lila.core import desktop as desktop_mod

    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    previous = os.environ.get("LILA_DESKTOP")
    os.environ["LILA_DESKTOP"] = "1"
    try:
        module = sys.modules.get("main") or importlib.import_module("main")
    finally:
        if previous is None:
            os.environ.pop("LILA_DESKTOP", None)
        else:
            os.environ["LILA_DESKTOP"] = previous
    app_obj = getattr(module, "app", None)
    routes = list(getattr(app_obj, "_lila_all_routes", None) or getattr(app_obj, "routes", []))
    all_patterns = list(dict.fromkeys(desktop_mod.exclude_patterns() + list(patterns)))
    statuses = []
    for route in routes:
        path = getattr(route, "path", "")
        if not path:
            continue
        enabled, reason = desktop_mod.route_status(route, desktop=True, patterns=all_patterns)
        methods = getattr(route, "methods", None)
        kind = ",".join(sorted(m for m in methods if m != "HEAD")) if methods else type(route).__name__.replace("Route", "") or "MOUNT"
        statuses.append((path, kind, enabled, reason))
    return routes, statuses


def _resolve_patterns(exclude: Optional[List[str]], auto_exclude: bool, routes=None) -> List[str]:
    from lila.core import desktop as desktop_mod

    patterns: List[str] = []
    for item in exclude or []:
        patterns.extend(p.strip() for p in str(item).split(",") if p.strip())
    if auto_exclude:
        if routes is None:
            try:
                routes, _ = _load_project_routes(patterns)
            except Exception as exc:
                typer.secho(f"⚠️ Could not inspect routes for --auto-exclude: {exc}", fg=typer.colors.YELLOW)
                routes = []
        for path, reason in desktop_mod.suggest_exclusions(routes):
            typer.echo(f"   auto-exclude {path} ({reason})")
            patterns.append(path)
    return list(dict.fromkeys(patterns))


def _print_route_table(statuses) -> None:
    kept = [s for s in statuses if s[2]]
    removed = [s for s in statuses if not s[2]]
    for path, kind, _enabled, reason in sorted(kept):
        typer.secho(f"  ✅ {kind:<16} {path}" + (f"  ({reason})" if reason and reason != "framework" else ""), fg=typer.colors.GREEN)
    for path, kind, _enabled, reason in sorted(removed):
        typer.secho(f"  ⛔ {kind:<16} {path}  ({reason})", fg=typer.colors.RED)
    typer.echo(f"\n{len(kept)} route(s) in the desktop app, {len(removed)} web-only.")


def _discover_model_names() -> List[str]:
    models_dir = os.path.join(os.getcwd(), "app", "models")
    if not os.path.isdir(models_dir):
        return []
    names: List[str] = []
    for fname in sorted(os.listdir(models_dir)):
        if fname.endswith(".py") and fname != "__init__.py":
            names.append(f"app.models.{fname[:-3]}")
    return names


def _discover_migration_names() -> List[str]:
    mig_dir = os.path.join(os.getcwd(), "app", "migrations")
    if not os.path.isdir(mig_dir):
        return []
    names: List[str] = []
    for fname in sorted(os.listdir(mig_dir)):
        if fname.endswith(".py") and fname != "__init__.py" and not fname.startswith("_"):
            names.append(f"app.migrations.{fname[:-3]}")
    return names


@app.command("routes")
def routes_command(
    exclude: Optional[List[str]] = typer.Option(None, "--exclude", "-x", help="Extra pattern(s) to exclude: /payments*, name:checkout"),
    auto_exclude: bool = typer.Option(False, "--auto-exclude", help="Also exclude routes detected as web-only."),
):
    """Preview which routes ship in the desktop app (and suggestions)."""
    from lila.core.config import ConfigLoader
    from lila.core import desktop as desktop_mod

    ConfigLoader.load()
    try:
        routes, _ = _load_project_routes([])
    except Exception as exc:
        typer.secho(f"❌ Could not import main:app: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    patterns = _resolve_patterns(exclude, auto_exclude, routes)
    _, statuses = _load_project_routes(patterns)
    _print_route_table(statuses)
    if not auto_exclude:
        suggestions = [
            (path, reason) for path, reason in desktop_mod.suggest_exclusions(routes)
            if desktop_mod.route_status(next(r for r in routes if getattr(r, "path", "") == path),
                                        desktop=True, patterns=desktop_mod.exclude_patterns() + patterns)[0]
        ]
        if suggestions:
            typer.secho("\n💡 These look web-only (use desktop=False, DESKTOP_EXCLUDE or --auto-exclude):", fg=typer.colors.YELLOW)
            for path, reason in suggestions:
                typer.echo(f"   {path}  ({reason})")


@app.callback(invoke_without_command=True)
def default_desktop(
    ctx: typer.Context,
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Window title (default: TITLE_PROJECT from .env)"),
    width: int = typer.Option(1200, "--width", "-w", help="Initial window width"),
    height: int = typer.Option(800, "--height", "-h", help="Initial window height"),
    port: int = typer.Option(0, "--port", "-p", help="Server port (0 = autodetect free port)"),
    menu: Optional[bool] = typer.Option(None, "--menu/--no-menu", help="Show native menu bar (File, Edit, View, Help)"),
    preferences_url: Optional[str] = typer.Option(None, "--preferences-url", help="URL opened by File -> Preferences"),
    help_file: Optional[str] = typer.Option(None, "--help-file", help="Markdown file shown in Help -> Manual / Help"),
    about: Optional[str] = typer.Option(None, "--about", help="Extra description shown in Help -> About"),
):
    """Runs Lila desktop app locally by default or supports build subcommand."""
    if ctx.invoked_subcommand is None:
        dev(title=title, width=width, height=height, port=port, resizable=True, fullscreen=False,
            debug=False, exclude=None, auto_exclude=False, menu=menu,
            preferences_url=preferences_url, help_file=help_file, about=about)


@app.command("dev")
@app.command("run")
def dev(
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Window title (default: TITLE_PROJECT from .env)"),
    width: int = typer.Option(1200, "--width", "-w", help="Initial window width"),
    height: int = typer.Option(800, "--height", "-h", help="Initial window height"),
    resizable: bool = typer.Option(True, "--resizable/--no-resizable", help="Whether window is resizable"),
    fullscreen: bool = typer.Option(False, "--fullscreen", help="Start window in fullscreen"),
    port: int = typer.Option(0, "--port", "-p", help="Server port (0 = autodetect free port)"),
    debug: bool = typer.Option(False, "--debug", help="Enable webview developer tools"),
    exclude: Optional[List[str]] = typer.Option(None, "--exclude", "-x", help="Route pattern(s) left out of the desktop app"),
    auto_exclude: bool = typer.Option(False, "--auto-exclude", help="Exclude routes detected as web-only (payments, uploads...)"),
    menu: Optional[bool] = typer.Option(None, "--menu/--no-menu", help="Show native menu bar (File, Edit, View, Help)"),
    preferences_url: Optional[str] = typer.Option(None, "--preferences-url", help="URL opened by File -> Preferences"),
    help_file: Optional[str] = typer.Option(None, "--help-file", help="Markdown file shown in Help -> Manual / Help"),
    about: Optional[str] = typer.Option(None, "--about", help="Extra description shown in Help -> About"),
    report_url: Optional[str] = typer.Option(None, "--report-url", help="Base URL for desktop bug reports & opt-in telemetry (default DESKTOP_REPORT_URL)"),
    report_token: Optional[str] = typer.Option(None, "--report-token", help="Optional X-Lila-Report-Token header (default DESKTOP_REPORT_TOKEN)"),
    telemetry_interval: Optional[int] = typer.Option(None, "--telemetry-interval", help="Opt-in anonymous telemetry upload interval in seconds (default 3600)"),
    lan: Optional[bool] = typer.Option(None, "--lan/--no-lan", help="Expose local desktop app on LAN with OTP pairing (default DESKTOP_LAN=False)"),
    lan_port: Optional[int] = typer.Option(None, "--lan-port", help="Preferred port for LAN gateway (0 = auto)"),
    lan_otp_ttl: Optional[int] = typer.Option(None, "--lan-otp-ttl", help="LAN OTP pairing TTL in seconds (default 300)"),
):
    """
    Runs the Lila application inside a native ultra-lightweight desktop window.
    Uses pywebview (WebView2 on Windows, WebKit on macOS/Linux) or fallback App Mode.
    """
    from lila.core.config import ConfigLoader, ENV_CONFIG
    from lila.core.desktop_lan import set_desktop_local_port, start_lan_gateway, stop_lan_gateway
    from lila.core.desktop_menu import DesktopMenuConfig, build_desktop_menu
    from lila.core.desktop_reports import DesktopTelemetryScheduler, is_valid_report_url

    ConfigLoader.load()
    window_title = title or ENV_CONFIG.get("TITLE_PROJECT", "Lila Desktop")
    menu_enabled = ENV_CONFIG.get_bool("DESKTOP_MENU", True) if menu is None else bool(menu)
    os.environ.setdefault("LILA_APP_VERSION", str(ENV_CONFIG.get("VERSION_PROJECT", "1.0.0") or "1.0.0"))
    os.environ["DESKTOP_MENU"] = "True" if menu_enabled else "False"
    if preferences_url is not None:
        os.environ["DESKTOP_PREFERENCES_URL"] = preferences_url
    if help_file is not None:
        os.environ["DESKTOP_HELP_FILE"] = help_file
    if about is not None:
        os.environ["DESKTOP_ABOUT"] = about
    resolved_report_url = str(ENV_CONFIG.get("DESKTOP_REPORT_URL", "") or "") if report_url is None else report_url
    if resolved_report_url and not is_valid_report_url(resolved_report_url):
        typer.secho("❌ --report-url must use https (or http://127.0.0.1 / localhost).", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if resolved_report_url:
        os.environ["DESKTOP_REPORT_URL"] = resolved_report_url
    if report_token is not None:
        os.environ["DESKTOP_REPORT_TOKEN"] = report_token
    if telemetry_interval is not None:
        os.environ["DESKTOP_TELEMETRY_INTERVAL"] = str(max(60, int(telemetry_interval)))

    # 1. Single Instance Lock
    lock_handle = acquire_single_instance_lock(window_title)
    if lock_handle is None:
        typer.secho(f"⚠️ {window_title} is already running in another window.", fg=typer.colors.YELLOW, bold=True)
        return

    try:
        preferred_port = int(ENV_CONFIG.get("PORT", 8000) or 8000)
    except (TypeError, ValueError):
        preferred_port = 8000
    target_port = port if port > 0 else find_free_port(preferred_port)

    # 2. Local Session Security Token (blocks external callers on same machine)
    desktop_token = secrets.token_hex(20)
    os.environ["LILA_DESKTOP_TOKEN"] = desktop_token
    os.environ["LILA_DESKTOP"] = "1"
    patterns = _resolve_patterns(exclude, auto_exclude)
    if patterns:
        os.environ["LILA_DESKTOP_EXCLUDE"] = ",".join(patterns)
        typer.echo(f"🧩 Web-only routes excluded: {', '.join(patterns)}")

    typer.echo(f"🚀 Starting Lila Desktop on http://127.0.0.1:{target_port} ...")

    # Start uvicorn strictly bound to 127.0.0.1
    server_holder = []
    error_holder = []
    server_thread = threading.Thread(
        target=run_uvicorn_thread,
        args=("127.0.0.1", target_port, server_holder, error_holder),
        daemon=True,
    )
    server_thread.start()

    # Load the window library while the server starts (both take a while).
    has_webview = False
    try:
        import webview
        has_webview = True
        from lila.core import webview2
        if sys.platform == "win32" and not webview2.installed_version():
            typer.secho(f"⚠️ WebView2 is missing: the window would use the Internet Explorer engine. Install it: {webview2.DOWNLOAD_PAGE}", fg=typer.colors.YELLOW)
    except ImportError:
        pass

    from lila.core.desktop_server import release_instance_lock, stop_server, wait_until_ready

    if not wait_until_ready(server_holder, error_holder, server_thread):
        typer.secho("❌ Failed to start background Lila server.", fg=typer.colors.RED)
        if error_holder:
            import traceback
            err = error_holder[0]
            tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
            typer.secho(tb, fg=typer.colors.RED)
        raise typer.Exit(code=1)

    url = f"http://127.0.0.1:{target_port}/?_dt={desktop_token}"

    bridge = DesktopBridge()
    set_desktop_local_port(target_port)
    lan_enabled = ENV_CONFIG.get_bool("DESKTOP_LAN", False) if lan is None else bool(lan)
    if lan_enabled:
        lan_info = start_lan_gateway(port=lan_port, otp_ttl=lan_otp_ttl, target_port=target_port)
        typer.secho(f"📡 LAN Gateway active: {lan_info['url']} (PIN: {lan_info['otp']}, pair: {lan_info['pair_url']})", fg=typer.colors.CYAN)
    telemetry_scheduler = DesktopTelemetryScheduler()
    telemetry_scheduler.start()

    try:
        if has_webview:
            from lila.core.desktop_bridge import load_window_geometry, save_window_geometry

            typer.secho("🖥️ Launching with pywebview native window (window.pywebview.api enabled)...", fg=typer.colors.GREEN)
            geom = load_window_geometry() or {}
            win = webview.create_window(
                title=window_title,
                url=url,
                width=geom.get("width", width),
                height=geom.get("height", height),
                x=geom.get("x"),
                y=geom.get("y"),
                resizable=resizable,
                fullscreen=fullscreen,
                js_api=bridge,
                text_select=True,
                zoomable=True,
            )

            def _save_geom():
                try:
                    save_window_geometry(win.width, win.height, getattr(win, "x", None), getattr(win, "y", None))
                except Exception:
                    pass

            try:
                win.events.closing += _save_geom
            except Exception:
                pass
            menu_cfg = DesktopMenuConfig.from_env(app_name=window_title, enabled=menu_enabled)
            menu_items = build_desktop_menu(lambda: win, menu_cfg) if menu_cfg.enabled else []
            webview.start(debug=debug, menu=menu_items)
        else:
            typer.secho("ℹ️ pywebview not found. Falling back to native App-Mode window.", fg=typer.colors.YELLOW)
            proc = launch_native_browser(url, width=width, height=height)
            if proc:
                typer.echo("🖥️ Application opened in standalone app mode. Close the window to exit.")
                try:
                    proc.wait()
                except KeyboardInterrupt:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        pass
                finally:
                    tmp_dir = getattr(proc, "_lila_user_data_dir", None)
                    if tmp_dir:
                        shutil.rmtree(tmp_dir, ignore_errors=True)
            else:
                typer.secho("⚠️ No suitable browser or pywebview found. Opening default web browser.", fg=typer.colors.YELLOW)
                import webbrowser
                webbrowser.open(url)
                try:
                    while True:
                        time.sleep(1)
                except KeyboardInterrupt:
                    pass
    finally:
        telemetry_scheduler.stop()
        try:
            stop_lan_gateway()
        except Exception:
            pass
        try:
            from lila.core.sse import signal_shutdown
            signal_shutdown()
        except Exception:
            pass
        stop_server(server_holder, server_thread)
        release_instance_lock(lock_handle)

    typer.echo("🛑 Lila Desktop closed.")


@app.command("build")
def build(
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Executable name"),
    onefile: Optional[bool] = typer.Option(None, "--onefile/--onedir", help="Package into a single executable (default: --onedir with --installer, else --onefile)"),
    clean: bool = typer.Option(False, "--clean/--no-clean", help="Force a clean PyInstaller cache rebuild"),
    icon: Optional[str] = typer.Option(None, "--icon", "-i", help="App icon (.ico/.icns/.png). Default: public/icon.*, public/favicon.ico or the Lila logo"),
    windowed: bool = typer.Option(True, "--windowed/--console", help="Hide console window on execution"),
    exclude: Optional[List[str]] = typer.Option(None, "--exclude", "-x", help="Route pattern(s) left out of the build: /payments*, /upload*, name:checkout"),
    auto_exclude: bool = typer.Option(False, "--auto-exclude", help="Exclude routes detected as web-only (payments, uploads, webhooks...)"),
    react: Optional[bool] = typer.Option(None, "--react/--no-react", help="Run `lila react build` first (default: auto when vite.config.js exists)"),
    width: int = typer.Option(1200, "--width", help="Initial window width"),
    height: int = typer.Option(800, "--height", help="Initial window height"),
    installer: str = typer.Option("none", "--installer", help="none | auto | dmg (macOS) | msi (Windows, WiX Toolset) | msix (Microsoft Store, Windows SDK)"),
    scope: Annotated[Optional[str], typer.Option("--scope", help="Windows .msi: user (default, no administrator) | machine (Program Files, for everybody)")] = None,
    store_identity: Annotated[Optional[str], typer.Option("--store-identity", help="Package/Identity/Name of Partner Center (default DESKTOP_STORE_IDENTITY)")] = None,
    store_publisher: Annotated[Optional[str], typer.Option("--store-publisher", help="Package/Identity/Publisher of Partner Center, CN=... (default DESKTOP_STORE_PUBLISHER)")] = None,
    version: Optional[str] = typer.Option(None, "--version", help="App version (default: VERSION_PROJECT from .env)"),
    publisher: Optional[str] = typer.Option(None, "--publisher", help="Publisher/manufacturer shown by the installer"),
    bundle_id: Optional[str] = typer.Option(None, "--bundle-id", help="Reverse-DNS id, e.g. com.acme.invoices (macOS bundle id, MSI upgrade code seed)"),
    update_url: Optional[str] = typer.Option(None, "--update-url", help="https URL of latest.json (lila desktop release) for in-app updates; default DESKTOP_UPDATE_URL"),
    sign_identity: Optional[str] = typer.Option(None, "--sign-identity", help="macOS: 'Developer ID Application: ...' (default MACOS_SIGN_IDENTITY)"),
    notary_profile: Optional[str] = typer.Option(None, "--notary-profile", help="macOS: notarytool keychain profile (default MACOS_NOTARY_PROFILE)"),
    sign_cert: Optional[str] = typer.Option(None, "--sign-cert", help="Windows: .pfx path (password in WINDOWS_SIGN_PASSWORD; default WINDOWS_SIGN_CERT)"),
    sign_thumbprint: Optional[str] = typer.Option(None, "--sign-thumbprint", help="Windows: certificate thumbprint in the store (default WINDOWS_SIGN_THUMBPRINT)"),
    menu: Optional[bool] = typer.Option(None, "--menu/--no-menu", help="Include native menu bar (File, Edit, View, Help)"),
    preferences_url: Optional[str] = typer.Option(None, "--preferences-url", help="URL opened by File -> Preferences"),
    help_file: Optional[str] = typer.Option(None, "--help-file", help="Markdown file bundled for Help -> Manual / Help"),
    help_editable: Optional[bool] = typer.Option(None, "--help-editable/--no-help-editable", help="Allow users to edit the Markdown manual in-app"),
    about: Optional[str] = typer.Option(None, "--about", help="Extra description shown in Help -> About"),
    report_url: Optional[str] = typer.Option(None, "--report-url", help="Base URL for desktop bug reports & opt-in telemetry (default DESKTOP_REPORT_URL)"),
    report_token: Optional[str] = typer.Option(None, "--report-token", help="Optional X-Lila-Report-Token header (default DESKTOP_REPORT_TOKEN)"),
    telemetry_interval: Optional[int] = typer.Option(None, "--telemetry-interval", help="Opt-in anonymous telemetry upload interval in seconds (default 3600)"),
    lan: Optional[bool] = typer.Option(None, "--lan/--no-lan", help="Enable opt-in LAN gateway with OTP pairing (default DESKTOP_LAN=False)"),
    lan_port: Optional[int] = typer.Option(None, "--lan-port", help="Preferred port for LAN gateway (0 = auto)"),
    lan_otp_ttl: Optional[int] = typer.Option(None, "--lan-otp-ttl", help="LAN OTP pairing TTL in seconds (default 300)"),
    keep_build: bool = typer.Option(False, "--keep-build", help="Keep intermediate PyInstaller/WiX scratch directories under .lila/build/"),
    interactive: bool = typer.Option(False, "--interactive", help="Force interactive configuration wizard"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive prompts and use defaults/flags"),
):
    """
    Bundles the Lila application into a standalone native executable (.exe / .app) using PyInstaller.

    ``--installer auto`` also creates ``dist/<name>.dmg`` on macOS (hdiutil) or
    ``dist/<name>.msi`` on Windows (WiX Toolset: ``dotnet tool install --global wix``).
    ``--installer msix`` creates the package for the Microsoft Store.

    Routes declared with ``desktop=False``, matched by ``DESKTOP_EXCLUDE`` or by
    ``--exclude`` are removed from the build (404, hidden from React links).
    """
    import importlib.util
    if not importlib.util.find_spec("PyInstaller"):
        typer.secho("❌ PyInstaller is not installed.", fg=typer.colors.RED)
        typer.echo("Install it using: pip install pyinstaller OR pip install \"lila-framework[desktop]\"")
        raise typer.Exit(code=1)

    from lila.cli._prompts import ask_choice, ask_confirm, ask_text, banner, ensure_gitignore_entry, is_interactive
    from lila.cli.react import is_react_project
    from lila.core.config import ConfigLoader, ENV_CONFIG

    ConfigLoader.load()
    ensure_gitignore_entry(".lila/")

    no_explicit_flags = (
        name is None
        and onefile is None
        and installer == "none"
        and version is None
        and react is None
        and menu is None
        and lan is None
        and not exclude
        and not auto_exclude
    )
    if (interactive or no_explicit_flags) and is_interactive(yes):
        banner("Lila Desktop Build Wizard", "Press Enter to accept defaults; pass --yes to skip.")
        default_name = str(ENV_CONFIG.get("TITLE_PROJECT", "LilaApp") or "LilaApp")
        name = ask_text("Application name", default=name or default_name, required=True)
        default_ver = str(ENV_CONFIG.get("VERSION_PROJECT", "1.0.0") or "1.0.0")
        version = ask_text("Version", default=version or default_ver, required=True)

        installer_choices = [
            ("none", "Standalone executable only (dist/)"),
            ("auto", "Native OS installer (.msi on Windows, .dmg on macOS)"),
        ]
        if sys.platform == "win32":
            installer_choices[1] = ("msi", "Windows installer .msi (WiX Toolset)")
            installer_choices.append(("msix", "Package for the Microsoft Store, .msix (Windows SDK)"))
        elif sys.platform == "darwin":
            installer_choices.append(("dmg", "macOS DMG disk image (hdiutil)"))
        installer = ask_choice("Output package", installer_choices, default=installer)

        if installer == "msi" and scope is None:
            scope = ask_choice("Install for", [
                ("user", "Only the user who installs it: no administrator, also for updates"),
                ("machine", "Everybody on the computer (Program Files): asks for an administrator"),
            ], default=str(ENV_CONFIG.get("DESKTOP_INSTALL_SCOPE", "") or "user"))
        if installer != "msix":
            default_onefile = installer == "none"
            pkg_mode = ask_choice(
                "Bundle layout",
                [
                    ("onefile", "Single self-contained executable (--onefile)"),
                    ("onedir", "Directory bundle (--onedir, faster startup & ideal for installers)"),
                ],
                default="onefile" if (onefile if onefile is not None else default_onefile) else "onedir",
            )
            onefile = pkg_mode == "onefile"

        if react is None:
            detected_react = is_react_project()
            react = ask_confirm("Build React frontend before packaging?", default=detected_react)
        if menu is None:
            menu = ask_confirm("Include native application menu bar (File, Edit, View, Help)?", default=ENV_CONFIG.get_bool("DESKTOP_MENU", True))
        if not auto_exclude and not exclude:
            auto_exclude = ask_confirm("Auto-exclude web-only routes (payments, webhooks, uploads)?", default=False)
        if lan is None:
            lan = ask_confirm("Enable opt-in LAN gateway (with 6-digit OTP pairing)?", default=ENV_CONFIG.get_bool("DESKTOP_LAN", False))
        keep_build = not ask_confirm("Clean intermediate .lila/build/ files after build succeeds?", default=not keep_build)

    app_name = (name or ENV_CONFIG.get("TITLE_PROJECT", "LilaApp")).replace(" ", "_")
    app_name = "".join(ch for ch in app_name if ch.isalnum() or ch in ("_", "-")) or "LilaApp"

    from lila.cli import installers

    installer = (installer or "none").lower()
    if installer == "auto":
        installer = installers.default_installer() or "none"
        if installer == "none":
            typer.secho("ℹ️ No native installer for this OS (.dmg on macOS, .msi on Windows).", fg=typer.colors.YELLOW)
    if installer not in ("none", "dmg", "msi", "msix"):
        typer.secho("❌ --installer must be none, auto, dmg, msi or msix.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if installer == "dmg" and sys.platform != "darwin":
        typer.secho("❌ .dmg images can only be built on macOS.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if installer in ("msi", "msix") and sys.platform != "win32":
        typer.secho(f"❌ .{installer} installers can only be built on Windows.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    chosen_scope = scope or str(ENV_CONFIG.get("DESKTOP_INSTALL_SCOPE", "") or "")
    scope = (chosen_scope or "user").lower()
    if scope not in ("user", "machine"):
        typer.secho("❌ --scope must be user or machine.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if installer == "msi" and not chosen_scope:
        typer.secho(
            "ℹ️ The .msi installs for the current user, without an administrator. If your users already have this app in Program Files "
            "(Lila 2.2 and earlier), build with --scope machine (or DESKTOP_INSTALL_SCOPE=machine): Windows does not replace one with the other.",
            fg=typer.colors.YELLOW)
    if installer == "dmg" and not windowed:
        windowed = True  # hdiutil packs the .app bundle, which needs --windowed
    use_onefile = (installer == "none") if onefile is None else bool(onefile)
    app_version = version or str(ENV_CONFIG.get("VERSION_PROJECT", "1.0.0") or "1.0.0")
    if installer == "msix":
        # Checked before compiling, which takes minutes.
        use_onefile, windowed = False, True
        try:
            installers.msix_version(app_version)
        except ValueError as exc:
            typer.secho(f"❌ {exc}", fg=typer.colors.RED)
            raise typer.Exit(code=1)
        if not installers.find_makeappx() or not importlib.util.find_spec("PIL"):
            typer.secho("❌ .msix needs the Windows SDK (winget install Microsoft.WindowsSDK.10.0.26100) and Pillow (pip install pillow).", fg=typer.colors.RED)
            raise typer.Exit(code=1)
    # The Store delivers the updates of its own packages.
    update_url = None if installer == "msix" else update_url or str(ENV_CONFIG.get("DESKTOP_UPDATE_URL", "") or "") or None
    if update_url and not update_url.startswith("https://"):
        typer.secho("❌ --update-url must use https.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    store_identity = store_identity or str(ENV_CONFIG.get("DESKTOP_STORE_IDENTITY", "") or "")
    store_publisher = store_publisher or str(ENV_CONFIG.get("DESKTOP_STORE_PUBLISHER", "") or "")
    if store_publisher and not store_publisher.upper().startswith("CN="):
        typer.secho("❌ --store-publisher starts with CN=: copy it from Partner Center → Product identity.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    sign_identity = sign_identity or os.environ.get("MACOS_SIGN_IDENTITY") or None
    notary_profile = notary_profile or os.environ.get("MACOS_NOTARY_PROFILE") or None
    sign_cert = sign_cert or os.environ.get("WINDOWS_SIGN_CERT") or None
    sign_thumbprint = sign_thumbprint or os.environ.get("WINDOWS_SIGN_THUMBPRINT") or None
    app_publisher = publisher or str(ENV_CONFIG.get("AUTHOR_DEFAULT", "") or app_name)
    app_id = bundle_id or f"com.lila.{app_name.lower()}"
    menu_enabled = ENV_CONFIG.get_bool("DESKTOP_MENU", True) if menu is None else bool(menu)
    menu_lang = str(ENV_CONFIG.get("DESKTOP_MENU_LANG", "") or "")
    prefs_url = str(ENV_CONFIG.get("DESKTOP_PREFERENCES_URL", "") or "") if preferences_url is None else preferences_url
    resolved_help_file = str(ENV_CONFIG.get("DESKTOP_HELP_FILE", "resources/manual.md") or "resources/manual.md") if help_file is None else help_file
    editable_help = ENV_CONFIG.get_bool("DESKTOP_HELP_EDITABLE", True) if help_editable is None else bool(help_editable)
    resolved_about = str(ENV_CONFIG.get("DESKTOP_ABOUT", "") or "") if about is None else about
    resolved_report_url = str(ENV_CONFIG.get("DESKTOP_REPORT_URL", "") or "") if report_url is None else report_url
    if resolved_report_url:
        from lila.core.desktop_reports import is_valid_report_url

        if not is_valid_report_url(resolved_report_url):
            typer.secho("❌ --report-url must use https (or http://127.0.0.1 / localhost).", fg=typer.colors.RED)
            raise typer.Exit(code=1)
    resolved_report_token = str(ENV_CONFIG.get("DESKTOP_REPORT_TOKEN", "") or "") if report_token is None else report_token
    resolved_telemetry_interval = max(
        60,
        int(
            ENV_CONFIG.get("DESKTOP_TELEMETRY_INTERVAL", 3600) or 3600
            if telemetry_interval is None
            else telemetry_interval
        ),
    )
    discovered_models = _discover_model_names()
    discovered_migrations = _discover_migration_names()
    lan_enabled = ENV_CONFIG.get_bool("DESKTOP_LAN", False) if lan is None else bool(lan)
    resolved_lan_port = int(ENV_CONFIG.get_int("DESKTOP_LAN_PORT", 0) if lan_port is None else lan_port)
    resolved_lan_ttl = max(30, int(ENV_CONFIG.get_int("DESKTOP_LAN_OTP_TTL", 300) if lan_otp_ttl is None else lan_otp_ttl))
    resolved_lan_allow = str(ENV_CONFIG.get("DESKTOP_LAN_ALLOW", "") or "")
    resolved_lan_deny = str(ENV_CONFIG.get("DESKTOP_LAN_DENY", "") or "")
    app_desc = str(ENV_CONFIG.get("DESCRIPTION_PROJECT", "") or "")
    app_lang = str(ENV_CONFIG.get("LANG_DEFAULT", "en") or "en")
    db_name = str(ENV_CONFIG.get("DB_NAME") or ENV_CONFIG.get("DB_DATABASE") or "")
    build_root = os.path.join(".lila", "build")
    icon_path = installers.convert_icon(installers.find_icon(icon), sys.platform, work_dir=os.path.join(build_root, "icons"))
    if icon and not icon_path:
        typer.secho(f"⚠️ Icon {icon} not found; using the default.", fg=typer.colors.YELLOW)
        icon_path = installers.convert_icon(installers.find_icon(None), sys.platform, work_dir=os.path.join(build_root, "icons"))

    from lila.cli.react import is_react_project, run_build

    if react is None:
        react = is_react_project()
    if react:
        if not run_build(install=True):
            raise typer.Exit(code=1)

    from lila.core.desktop import exclude_patterns

    # .env is not bundled: bake DESKTOP_EXCLUDE together with --exclude.
    patterns = list(dict.fromkeys(exclude_patterns() + _resolve_patterns(exclude, auto_exclude)))
    try:
        _, statuses = _load_project_routes(patterns)
        removed = [s for s in statuses if not s[2]]
        if removed:
            typer.secho("🧩 Web-only routes left out of the desktop build:", fg=typer.colors.CYAN)
            for path, kind, _enabled, reason in sorted(removed):
                typer.echo(f"   ⛔ {kind:<14} {path}  ({reason})")
    except Exception as exc:
        typer.secho(f"⚠️ Could not preview routes ({exc}); exclusions still apply at runtime.", fg=typer.colors.YELLOW)

    bootstrap_code = f'''import html as _html, os, sys, threading, socket, time, secrets, tempfile

# PyInstaller --windowed sets stdout/stderr to None on Windows, which crashes
# uvicorn's default logging formatter (isatty check) and print().
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# 1. Ensure runtime directories are correctly registered on sys.path
meipass = getattr(sys, '_MEIPASS', None)
if meipass:
    if meipass not in sys.path:
        sys.path.insert(0, meipass)
else:
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

if getattr(sys, 'frozen', False):
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    try:
        os.chdir(exe_dir)
    except Exception:
        pass
    if exe_dir not in sys.path:
        sys.path.insert(1, exe_dir)

def acquire_lock(app_name):
    clean = "".join(c for c in app_name if c.isalnum() or c in ("_", "-")) or "LilaApp"
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            mutex = kernel32.CreateMutexW(None, True, f"Local\\\\LilaDesktop_{{clean}}")
            if ctypes.get_last_error() == 183:
                if mutex:
                    kernel32.CloseHandle(mutex)
                return None
            return mutex
        except Exception:
            return True
    else:
        try:
            import fcntl
            lock_path = os.path.join(tempfile.gettempdir(), f"lila_{{clean}}.lock")
            fd = open(lock_path, "w")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except Exception:
            return None

_instance_lock = acquire_lock({app_name!r})
if _instance_lock is None:
    sys.exit(0)

from lila.core.webview2 import ensure as _ensure_webview2
if not _ensure_webview2({app_name!r}.replace("_", " "), {app_lang!r}):
    sys.exit(1)

from lila.core.desktop_bridge import DesktopBridge

desktop_token = secrets.token_hex(20)
os.environ["LILA_DESKTOP_TOKEN"] = desktop_token
os.environ["LILA_DESKTOP"] = "1"
os.environ["LILA_DESKTOP_EXCLUDE"] = {",".join(patterns)!r}
os.environ["LILA_APP_VERSION"] = {app_version!r}
os.environ["LILA_UPDATE_URL"] = {(update_url or "")!r}
os.environ.setdefault("TITLE_PROJECT", {app_name!r})
os.environ.setdefault("DESCRIPTION_PROJECT", {app_desc!r})
os.environ.setdefault("AUTHOR_DEFAULT", {app_publisher!r})
os.environ.setdefault("LANG_DEFAULT", {app_lang!r})
if {db_name!r}:
    os.environ.setdefault("DB_NAME", {db_name!r})
os.environ["DESKTOP_MENU"] = {("True" if menu_enabled else "False")!r}
os.environ["DESKTOP_MENU_LANG"] = {menu_lang!r}
os.environ["DESKTOP_PREFERENCES_URL"] = {prefs_url!r}
os.environ["DESKTOP_HELP_FILE"] = {resolved_help_file!r}
os.environ["DESKTOP_HELP_EDITABLE"] = {("True" if editable_help else "False")!r}
os.environ["DESKTOP_ABOUT"] = {resolved_about!r}
os.environ["DESKTOP_REPORT_URL"] = {resolved_report_url!r}
os.environ["DESKTOP_REPORT_TOKEN"] = {resolved_report_token!r}
os.environ["DESKTOP_TELEMETRY_INTERVAL"] = {str(resolved_telemetry_interval)!r}
os.environ["LILA_AUTO_MIGRATE"] = "1"
os.environ["LILA_DESKTOP_MODELS"] = {",".join(discovered_models)!r}
os.environ["LILA_DESKTOP_MIGRATIONS"] = {",".join(discovered_migrations)!r}
os.environ["DESKTOP_LAN"] = {("True" if lan_enabled else "False")!r}
os.environ["DESKTOP_LAN_PORT"] = {str(resolved_lan_port)!r}
os.environ["DESKTOP_LAN_OTP_TTL"] = {str(resolved_lan_ttl)!r}
os.environ["DESKTOP_LAN_ALLOW"] = {resolved_lan_allow!r}
os.environ["DESKTOP_LAN_DENY"] = {resolved_lan_deny!r}
os.environ.setdefault("DEBUG", "False")

def find_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

port = find_port()
server_holder = []
error_holder = []

def run_server():
    try:
        import uvicorn
        import main as app_module

        config = uvicorn.Config(
            app_module.app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            reload=False,
            log_config=None,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None
        server_holder.append(server)
        server.run()
    except Exception as e:
        error_holder.append(e)
        try:
            from lila.core.logger import Logger
            Logger.error(f"Desktop server failed to start: {{e}}", exception=e)
        except Exception:
            pass

server_thread = threading.Thread(target=run_server, daemon=True)
server_thread.start()

try:
    import webview  # loaded while the server starts (both take a while)
except ImportError:
    pass

from lila.core.desktop_server import release_instance_lock, stop_server, wait_until_ready
server_ready = wait_until_ready(server_holder, error_holder, server_thread)

url = f"http://127.0.0.1:{{port}}/?_dt={{desktop_token}}"
err_html = None
if not server_ready:
    detail = _html.escape(repr(error_holder[0])) if error_holder else "Server startup timed out."
    try:
        from lila.core.config import get_data_path
        log_hint = _html.escape(get_data_path("app", "logs"))
    except Exception:
        log_hint = ""
    err_html = (
        "<!doctype html><html><body style='font-family:system-ui,sans-serif;padding:2rem;color:#1e293b'>"
        "<h2>Could not start application server</h2>"
        f"<pre style='background:#f8fafc;padding:1rem;border-radius:8px;overflow:auto'>{{detail}}</pre>"
        f"<p style='color:#64748b'>Logs: {{log_hint}}</p></body></html>"
    )

from lila.core.desktop_lan import set_desktop_local_port, start_lan_gateway, stop_lan_gateway
from lila.core.desktop_reports import DesktopTelemetryScheduler
telemetry_scheduler = DesktopTelemetryScheduler()
if server_ready:
    set_desktop_local_port(port)
    telemetry_scheduler.start()
    if os.environ.get("DESKTOP_LAN") == "True":
        try:
            start_lan_gateway(target_port=port)
        except Exception:
            pass

try:
    import webview
    from lila.core.desktop_bridge import load_window_geometry, save_window_geometry
    from lila.core.desktop_menu import DesktopMenuConfig, build_desktop_menu

    if err_html is not None:
        webview.create_window({app_name!r}, html=err_html, width={int(width)}, height={int(height)})
        webview.start()
    else:
        geom = load_window_geometry() or {{}}
        win = webview.create_window(
            {app_name!r},
            url,
            width=geom.get("width", {int(width)}),
            height=geom.get("height", {int(height)}),
            x=geom.get("x"),
            y=geom.get("y"),
            js_api=DesktopBridge(),
            text_select=True,
            zoomable=True,
        )
        def _save_geom():
            try:
                save_window_geometry(win.width, win.height, getattr(win, "x", None), getattr(win, "y", None))
            except Exception:
                pass
        try:
            win.events.closing += _save_geom
        except Exception:
            pass
        menu_cfg = DesktopMenuConfig.from_env(app_name={app_name!r}, enabled={bool(menu_enabled)!r})
        menu_items = build_desktop_menu(lambda: win, menu_cfg) if menu_cfg.enabled else []
        webview.start(menu=menu_items)
except ImportError:
    if err_html is None:
        import webbrowser
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
finally:
    telemetry_scheduler.stop()
    try:
        stop_lan_gateway()
    except Exception:
        pass
    try:
        from lila.core.sse import signal_shutdown
        signal_shutdown()
    except Exception:
        pass
    stop_server(server_holder, server_thread)
    release_instance_lock(_instance_lock)
'''

    work_dir = os.path.join(build_root, "work")
    spec_dir = os.path.join(build_root, "spec")
    stage_dir = os.path.join(build_root, "stage")
    pyinstaller_dist = stage_dir if installer != "none" else "dist"
    for folder in (build_root, work_dir, spec_dir, pyinstaller_dist):
        os.makedirs(folder, exist_ok=True)

    bootstrap_file = os.path.join(build_root, "_desktop_entry.py")
    with open(bootstrap_file, "w", encoding="utf-8") as f:
        f.write(bootstrap_code)

    import lila
    lila_pkg_dir = os.path.dirname(os.path.abspath(lila.__file__))
    lila_root = os.path.dirname(lila_pkg_dir)

    pyinstaller_cmd = [
        sys.executable, "-m", "PyInstaller",
        "--name", app_name,
        "--noconfirm",
        "--workpath", work_dir,
        "--specpath", spec_dir,
        "--distpath", pyinstaller_dist,
        "--hidden-import", "main",
        "--hidden-import", "aiosqlite",
        "--collect-all", "lila",
        "--collect-submodules", "app",
        "--collect-submodules", "uvicorn",
        "--paths", os.path.abspath("."),
    ]
    if os.path.basename(lila_root).lower() not in ("site-packages", "dist-packages"):
        # Lila installed with `pip install -e`. PyInstaller finds the installed ones by itself
        # and version 7 will not accept that folder here.
        pyinstaller_cmd.extend(["--paths", lila_root])
    for mod_excl in ("tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6", "pytest", "ruff", "mypy", "pip", "setuptools"):
        pyinstaller_cmd.extend(["--exclude-module", mod_excl])
    if clean:
        pyinstaller_cmd.append("--clean")

    try:
        import webview
        pyinstaller_cmd.extend(["--collect-submodules", "webview"])
    except ImportError:
        pass

    if use_onefile:
        pyinstaller_cmd.append("--onefile")
    else:
        pyinstaller_cmd.append("--onedir")

    if windowed:
        pyinstaller_cmd.append("--windowed")

    if icon_path:
        pyinstaller_cmd.extend(["--icon", os.path.abspath(icon_path)])
    if sys.platform == "darwin":
        pyinstaller_cmd.extend(["--osx-bundle-identifier", app_id])

    sep = ";" if sys.platform == "win32" else ":"

    def _add_data(src: str, dest: str) -> None:
        # PyInstaller resolves relative --add-data sources against --specpath
        # (.lila/build/spec), not the project: always pass absolute sources.
        pyinstaller_cmd.extend(["--add-data", f"{os.path.abspath(src)}{sep}{dest}"])

    if os.path.isdir("public"):
        _add_data("public", "public")
    res_stage = None
    if os.path.isdir("resources"):
        if os.path.isdir(os.path.join("resources", "react")) and os.path.isdir(os.path.join("public", "build")):
            res_stage = os.path.join(build_root, "resources_stage")
            shutil.rmtree(res_stage, ignore_errors=True)
            shutil.copytree("resources", res_stage, ignore=shutil.ignore_patterns("react", "__pycache__"))
            _add_data(res_stage, "resources")
        else:
            _add_data("resources", "resources")
    if resolved_help_file and os.path.isfile(resolved_help_file):
        norm_help = os.path.normpath(resolved_help_file)
        res_root = os.path.normpath("resources") + os.sep
        if not norm_help.startswith(res_root):
            dest_dir = "." if os.path.isabs(resolved_help_file) else (os.path.dirname(norm_help) or ".")
            _add_data(resolved_help_file, dest_dir)
    # Project translations are JSON data, not Python modules: bundle them too
    # (otherwise the build silently falls back to the framework's locales).
    if os.path.isdir(os.path.join("app", "locales")):
        _add_data(os.path.join("app", "locales"), os.path.join("app", "locales"))

    pyinstaller_cmd.append(os.path.abspath(bootstrap_file))

    typer.secho(f"📦 Compiling {app_name} with PyInstaller...", fg=typer.colors.CYAN)
    result = None
    try:
        result = subprocess.run(pyinstaller_cmd)
    finally:
        if os.path.exists(bootstrap_file):
            os.remove(bootstrap_file)
        if res_stage and os.path.isdir(res_stage):
            shutil.rmtree(res_stage, ignore_errors=True)

    if result is not None and result.returncode == 0:
        if installer == "none":
            if sys.platform == "win32" and use_onefile:
                out_path = f"dist/{app_name}.exe"
            elif sys.platform == "darwin":
                out_path = f"dist/{app_name}.app"
            else:
                out_path = f"dist/{app_name}"
            typer.secho(f"✅ Desktop application built successfully! Output in {out_path}", fg=typer.colors.GREEN)
    else:
        typer.secho("❌ PyInstaller build failed.", fg=typer.colors.RED)
        raise typer.Exit(code=result.returncode if result else 1)

    def _sign(commands, what: str) -> None:
        ok, detail = installers.run_commands(commands)
        if ok:
            typer.secho(f"🔏 Signed {what}", fg=typer.colors.GREEN)
        else:
            typer.secho(f"❌ Signing {what} {detail}", fg=typer.colors.RED)
            raise typer.Exit(code=1)

    def _prune_scratch() -> None:
        if keep_build:
            return
        for folder in (stage_dir, os.path.join(build_root, "installer"), os.path.join(build_root, "icons"), work_dir, spec_dir):
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)
        try:
            if os.path.isdir(build_root) and not os.listdir(build_root):
                os.rmdir(build_root)
        except OSError:
            pass

    # 1. Sign the app itself (before it goes into an installer).
    if sys.platform == "darwin" and sign_identity and os.path.isdir(os.path.join(pyinstaller_dist, f"{app_name}.app")):
        _sign([installers.macos_sign_command(os.path.join(pyinstaller_dist, f"{app_name}.app"), sign_identity)], f"{app_name}.app")
    if sys.platform == "win32" and (sign_cert or sign_thumbprint):
        exe = os.path.join(pyinstaller_dist, f"{app_name}.exe") if use_onefile else os.path.join(pyinstaller_dist, app_name, f"{app_name}.exe")
        tool = installers.find_signtool() or "signtool"
        _sign([installers.windows_sign_command(exe, sign_cert, sign_thumbprint, signtool=tool)], os.path.basename(exe))

    # 2. Installer, then sign (and notarize) it.
    if installer == "dmg":
        ok, detail = installers.build_dmg(app_name, stage_dir=pyinstaller_dist)
    elif installer == "msi":
        ok, detail = installers.build_msi(
            app_name, app_version, app_publisher, icon_path, app_id, use_onefile,
            stage_dir=pyinstaller_dist, work_dir=os.path.join(build_root, "installer"), scope=scope,
        )
    elif installer == "msix":
        ok, detail = installers.build_msix(
            app_name, app_version, store_identity or app_id, store_publisher or f"CN={app_name}", app_publisher, installers.find_icon(icon),
            stage_dir=pyinstaller_dist, description=app_desc, language=app_lang,
        )
    else:
        _prune_scratch()
        if sys.platform in ("darwin", "win32") and not (sign_identity or sign_cert or sign_thumbprint):
            typer.secho("ℹ️ Unsigned build: Gatekeeper/SmartScreen will warn users (see --sign-identity / --sign-cert).", fg=typer.colors.YELLOW)
        return
    if not ok:
        typer.secho(f"❌ Installer not created: {detail}", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    if installer == "dmg" and sign_identity:
        _sign([installers.macos_sign_command(detail, sign_identity)], os.path.basename(detail))
        if notary_profile:
            _sign(installers.macos_notarize_commands(detail, notary_profile), f"{os.path.basename(detail)} (notarized + stapled)")
    if installer in ("msi", "msix") and (sign_cert or sign_thumbprint):
        tool = installers.find_signtool() or "signtool"
        _sign([installers.windows_sign_command(detail, sign_cert, sign_thumbprint, signtool=tool)], os.path.basename(detail))
    _prune_scratch()
    if installer == "msix":
        typer.secho(f"💿 Package ready: {detail}", fg=typer.colors.GREEN)
        if store_identity and store_publisher:
            typer.echo("   Upload it in Partner Center → Packages. The Store signs it and delivers the updates.")
        else:
            typer.secho(
                "⚠️ The identity is a placeholder. Reserve the name in https://partner.microsoft.com/dashboard and copy its Product identity to "
                ".env: DESKTOP_STORE_IDENTITY, DESKTOP_STORE_PUBLISHER (and AUTHOR_DEFAULT as the publisher name).", fg=typer.colors.YELLOW)
        return
    if not (sign_identity or sign_cert or sign_thumbprint):
        typer.secho("ℹ️ Unsigned installer: Gatekeeper/SmartScreen will warn users (see --sign-identity / --sign-cert).", fg=typer.colors.YELLOW)
    typer.secho(f"💿 Installer ready: {detail}", fg=typer.colors.GREEN)
    if update_url:
        typer.echo(f"   Publish it and update the manifest: lila desktop release --version {app_version} --base-url <download folder URL>")


@app.command("clean")
def clean_build(
    dist: bool = typer.Option(False, "--dist", help="Also delete dist/ binaries and installers"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation"),
):
    """Remove intermediate desktop build artifacts (.lila/build/ and legacy *.spec/build/)."""
    from lila.cli._prompts import ask_confirm, is_interactive

    targets: List[str] = []
    build_root = os.path.join(".lila", "build")
    if os.path.exists(build_root):
        targets.append(build_root)
    if os.path.isdir("build") and not os.path.isfile(os.path.join("build", "__init__.py")):
        targets.append("build")
    for entry in sorted(os.listdir(".")):
        if entry.endswith(".spec") or entry == "_desktop_entry.py":
            targets.append(entry)
    if dist and os.path.exists("dist"):
        targets.append("dist")

    if not targets:
        typer.secho("✅ Workspace is already clean (no desktop build artifacts found).", fg=typer.colors.GREEN)
        return

    typer.secho("🧹 Artifacts to remove:", fg=typer.colors.CYAN)
    for t in targets:
        typer.echo(f"   • {t}")
    if is_interactive(yes) and not ask_confirm("Proceed with cleanup?", default=True):
        typer.echo("Cancelled.")
        return

    removed = 0
    for t in targets:
        try:
            if os.path.isdir(t):
                shutil.rmtree(t)
            elif os.path.exists(t):
                os.remove(t)
            removed += 1
        except OSError as exc:
            typer.secho(f"⚠️ Could not remove {t}: {exc}", fg=typer.colors.YELLOW)
    typer.secho(f"✅ Removed {removed} desktop build artifact(s).", fg=typer.colors.GREEN)


@app.command("release")
def release(
    version: str = typer.Option(..., "--version", help="Version being published (must match the build)"),
    base_url: str = typer.Option(..., "--base-url", help="https folder URL where the installers are uploaded"),
    notes: str = typer.Option("", "--notes", help="Release notes shown by the app"),
    dist: str = typer.Option("dist", "--dist", help="Folder with the installers"),
    output: str = typer.Option("dist/latest.json", "--output", "-o", help="Manifest to write (upload it to --update-url)"),
):
    """Write latest.json (version, URLs, SHA-256) for in-app updates.

    Run it on each OS after `lila desktop build --installer auto`; entries for
    the other platform of the same version are kept.
    """
    import json as _json
    from lila.cli import installers

    if not base_url.startswith("https://"):
        typer.secho("❌ --base-url must use https.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    files = [os.path.join(dist, f) for f in sorted(os.listdir(dist))] if os.path.isdir(dist) else []
    files = [f for f in files if os.path.splitext(f)[1].lower() in installers.INSTALLER_PLATFORMS]
    if not files:
        typer.secho(f"❌ No .msi/.dmg/.exe in {dist}/. Build with --installer auto first.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    previous = None
    if os.path.isfile(output):
        try:
            with open(output, "r", encoding="utf-8") as fh:
                previous = _json.load(fh)
        except Exception:
            previous = None
    manifest = installers.build_update_manifest(version, base_url, files, notes, previous)
    os.makedirs(os.path.dirname(output) or ".", exist_ok=True)
    with open(output, "w", encoding="utf-8") as fh:
        _json.dump(manifest, fh, indent=2)
    for key, entry in manifest["files"].items():
        typer.echo(f"   {key:<8} {entry['url']}  sha256:{entry['sha256'][:12]}…")
    typer.secho(f"✅ {output} written. Upload the installers to {base_url} and the manifest to your --update-url.", fg=typer.colors.GREEN)


if __name__ == "__main__":
    app()
