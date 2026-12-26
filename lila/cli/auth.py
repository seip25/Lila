import sys
import os
import re
import shutil
from pathlib import Path
from typing import Any, List, Optional, Sequence
import typer

if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

from lila.cli._patch import patch_main

app = typer.Typer(help="Generate complete Auth 2.0 system (login, register, forgot-password, dashboard, OAuth).")

package_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
user_project_root = os.getcwd()


def _write_with_backup(path: Path, content: str) -> None:
    """Writes a generated file, backing up a differing existing file."""
    try:
        if path.exists():
            existing = path.read_text(encoding="utf-8")
            if existing != content:
                shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except Exception as exc:
        typer.secho(f"  ⚠️ Could not write {path}: {exc}", fg=typer.colors.YELLOW)

def read_file(rel_path: str) -> str:
    path = os.path.join(package_root, rel_path)
    with open(path, "r", encoding="utf-8") as f:
        return f.read()

# `lila auth --views`: what can be left out. Login (with its 2FA step) and logout are always generated.
VIEWS = [
    ("login", "Sign in, 2FA code and sign out (always included)"),
    ("register", "Anyone can create an account"),
    ("password", "Forgot password: reset link by email (needs SMTP)"),
    ("dashboard", "Private home page"),
    ("profile", "Name, password and Google Authenticator (2FA)"),
]
ALL_VIEWS = [key for key, _ in VIEWS]

# File of cli/auth/ -> the view it belongs to (files that are not here are always generated).
_VIEW_OF = {
    "register": "register", "Register": "register",
    "forgot-password": "password", "forgot_password": "password", "ForgotPassword": "password",
    "change-password": "password", "change_password": "password", "ChangePassword": "password",
    "invalid-token": "password", "InvalidToken": "password",
    "dashboard": "dashboard", "Dashboard": "dashboard",
    "profile": "profile", "Profile": "profile",
}
_MARK_OPEN = re.compile(r"^\s*(?:#|//|\{#|\{/\*)\s*view:(!?)([a-z|]+)\s*(?:#\}|\*/\})?\s*$")
_MARK_CLOSE = re.compile(r"^\s*(?:#|//|\{#|\{/\*)\s*/view\s*(?:#\}|\*/\})?\s*$")


def parse_views(raw: Any) -> List[str]:
    """``"login,dashboard"``, ``"all"`` or None (all) to a list; login is always in it."""
    from lila.cli._prompts import parse_many

    if not isinstance(raw, str):  # called from Python without the argument
        return list(ALL_VIEWS)
    chosen = parse_many(raw, ALL_VIEWS)
    return [v for v in ALL_VIEWS if v == "login" or v in chosen]


def home_of(views: Sequence[str]) -> str:
    """Where a person lands after signing in."""
    return "/dashboard" if "dashboard" in views else "/profile" if "profile" in views else "/"


def is_included(filename: str, views: Sequence[str]) -> bool:
    return _VIEW_OF.get(Path(filename).stem, "login") in views


def adapt_to_views(content: str, views: Sequence[str]) -> str:
    """
    Removes from a generated file what belongs to views that were not chosen. Blocks are marked in
    cli/auth/ with a comment line ``view:name`` (``view:!name`` = without it, ``a|b`` = any) and ``/view``.
    """
    out, keep = [], True
    for line in content.splitlines(keepends=True):
        mark = _MARK_OPEN.match(line)
        if mark:
            keep = any(v in views for v in mark[2].split("|")) != bool(mark[1])
        elif _MARK_CLOSE.match(line):
            keep = True
        elif keep:
            out.append(line)
    content = "".join(out)
    home = home_of(views)
    if home != "/dashboard":
        content = content.replace('"/dashboard"', f'"{home}"').replace("@session_active\n", f'@session_active("{home}")\n')
    if "register" not in views:
        content = content.replace('"register_enabled": True', '"register_enabled": False')
    return content


def _create_templates(views: Sequence[str] = tuple(ALL_VIEWS)):
    for folder, names in (
        ("auth", ("login", "two-factor", "register", "forgot-password", "change-password", "invalid-token")),
        ("authenticated", ("dashboard", "profile")),
        ("components", ("user-shell",)),
    ):
        for name in names:
            if not is_included(name, views):
                continue
            if name == "user-shell" and not {"dashboard", "profile"} & set(views):
                continue
            file_path = Path("resources/html") / folder / f"{name}.jinja"
            _write_with_backup(file_path, adapt_to_views(read_file(f"cli/auth/templates/{name}.jinja"), views))
            typer.echo(f"  📄 Template created: {file_path}")


def _create_routes(views: Sequence[str] = tuple(ALL_VIEWS)):
    main_file = os.path.join(user_project_root, "main.py")

    if not os.path.exists(main_file):
        typer.secho("❌ main.py not found.", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    import_stmt = "from app.routes.web.auth import routes as auth_routes"
    include_stmt = "app.include_router(auth_routes)"
    if {"dashboard", "profile"} & set(views):
        import_stmt += "\nfrom app.routes.web.authenticated import routes as authenticated_routes"
        include_stmt += "\napp.include_router(authenticated_routes)"

    if patch_main(main_file, import_stmt, include_stmt):
        typer.echo("  ✨ Auth routes linked in main.py.")
    else:
        typer.echo("ℹ️ Auth routes already present (or main.py could not be patched safely).")


# `lila auth --react`: page handlers render React pages instead of Jinja. The
# JSON endpoints (POST /login, /register, ...) are shared by both versions.
_REACT_IMPORT = "from lila.core.react import react_render"
_RT = "robots=\"noindex\", translations=True"
REACT_PAGE_REPLACEMENTS = {
    "login.py": [
        (
            'return render(request=request, template="auth/login", csrf=True, title="sign_in")',
            f'return react_render(request, "Auth/Login", {{"providers": OAuth.configured_providers()}}, title="sign_in", {_RT})',
        ),
        (
            """return render(
        request=request,
        template="auth/two-factor",
        context={"email": pending.get("email", "")},
        csrf=True,
        title="two_factor_auth",
        robots="noindex",
    )""",
            f'return react_render(request, "Auth/Login", {{"providers": [], "requires_2fa": True, "email": pending.get("email", "")}}, title="two_factor_auth", {_RT})',
        ),
    ],
    "register.py": [
        (
            'return render(request=request, template="auth/register", csrf=True, title="register")',
            f'return react_render(request, "Auth/Register", {{"providers": OAuth.configured_providers()}}, title="register", {_RT})',
        ),
    ],
    "forgot_password.py": [
        (
            'return render(request=request, template="auth/forgot-password", csrf=True, title="recover_password")',
            f'return react_render(request, "Auth/ForgotPassword", {{}}, title="recover_password", {_RT})',
        ),
    ],
    "change_password.py": [
        (
            'return render(request=request, template="auth/invalid-token", status_code=400, title="invalid or expired token", robots="noindex")',
            f'return react_render(request, "Auth/InvalidToken", {{}}, status_code=400, title="invalid or expired token", {_RT})',
        ),
        (
            """return render(
        request=request,
        template="auth/change-password",
        context={"token": token},
        csrf=True,
        title="reset_password",
        robots="noindex",
    )""",
            f'return react_render(request, "Auth/ChangePassword", {{"token": token}}, title="reset_password", {_RT})',
        ),
    ],
    "dashboard.py": [
        (
            'return render(request=request, template="authenticated/dashboard", context=context, title="dashboard", robots="noindex")',
            f'return react_render(request, "Account/Dashboard", context, title="dashboard", {_RT})',
        ),
    ],
    "profile.py": [
        (
            'return render(request=request, template="authenticated/profile", context=context, csrf=True, title="profile", robots="noindex")',
            f'return react_render(request, "Account/Profile", context, title="profile", {_RT})',
        ),
    ],
}


def reactify_route(filename: str, content: str) -> str:
    """Returns the React version of a generated route file (exact, checked replacements)."""
    replacements = REACT_PAGE_REPLACEMENTS.get(filename)
    if not replacements:
        return content
    for old, new in replacements:
        if old not in content:
            raise RuntimeError(f"lila auth --react: page handler not found in {filename}")
        content = content.replace(old, new)
    content = content.replace(
        "from lila.core.templates import render\n",
        f"{_REACT_IMPORT}\n",
        1,
    )
    if "OAuth.configured_providers" in content and "from lila.core.oauth import OAuth" not in content:
        content = content.replace(f"{_REACT_IMPORT}\n", f"{_REACT_IMPORT}\nfrom lila.core.oauth import OAuth\n", 1)
    return content


def _create_react_pages(views: Sequence[str] = tuple(ALL_VIEWS)):
    """Copies the React auth pages; sets up React (TypeScript) when missing."""
    from lila.cli.react import copy_ui, init as react_init, is_react_project

    if not is_react_project():
        typer.secho("  ⚛️  React is not set up yet: running `lila react init --no-routes`...", fg=typer.colors.CYAN)
        react_init(install=False, force=False, routes=False, js=False, yes=True)
    else:
        copy_ui(quiet=True)  # the pages use components/ui and @lila (missing files only)
    base = Path(package_root) / "cli" / "auth" / "react"
    for src in sorted(base.rglob("*.tsx")):
        rel = src.relative_to(base)
        if not is_included(src.name, views):
            continue
        if src.name == "AppShell.tsx" and not {"dashboard", "profile"} & set(views):
            continue
        target = Path("resources/react") / rel
        _write_with_backup(target, adapt_to_views(src.read_text(encoding="utf-8"), views))
        typer.echo(f"  ⚛️  {target}")
    main_jsx = Path("resources/react/main.jsx")
    if main_jsx.exists() and "tsx" not in main_jsx.read_text(encoding="utf-8"):
        typer.secho(
            '  ⚠️ resources/react/main.jsx only globs .jsx: use import.meta.glob("./pages/**/*.{jsx,tsx}")',
            fg=typer.colors.YELLOW,
        )


def _create_auth_files(views: Sequence[str] = tuple(ALL_VIEWS), react: bool = False):
    auth_dir = Path(os.path.join(user_project_root, "app/routes/web/auth"))
    auth_dir.mkdir(parents=True, exist_ok=True)

    files = {
        "__init__.py":        read_file("cli/auth/routes/auth_init.py"),
        "login.py":           read_file("cli/auth/routes/login.py"),
        "register.py":        read_file("cli/auth/routes/register.py"),
        "logout.py":          read_file("cli/auth/routes/logout.py"),
        "forgot_password.py": read_file("cli/auth/routes/forgot_password.py"),
        "change_password.py": read_file("cli/auth/routes/change_password.py"),
        "me.py":              read_file("cli/auth/routes/me.py"),
    }
    for filename, content in files.items():
        if not is_included(filename, views):
            continue
        content = adapt_to_views(content, views)
        if react:
            content = reactify_route(filename, content)
        _write_with_backup(auth_dir / filename, content)

    typer.echo("  📁 Route files created in app/routes/web/auth/")


def _create_authenticated_files(views: Sequence[str] = tuple(ALL_VIEWS), react: bool = False):
    if not {"dashboard", "profile"} & set(views):
        return
    auth_dir = Path(os.path.join(user_project_root, "app/routes/web/authenticated"))
    auth_dir.mkdir(parents=True, exist_ok=True)

    files = {
        "__init__.py":  read_file("cli/auth/routes/authenticated_init.py"),
        "dashboard.py": read_file("cli/auth/routes/dashboard.py"),
        "profile.py":   read_file("cli/auth/routes/profile.py"),
    }
    for filename, content in files.items():
        if not is_included(filename, views):
            continue
        content = adapt_to_views(content, views)
        if react:
            content = reactify_route(filename, content)
        _write_with_backup(auth_dir / filename, content)

    typer.echo("  📁 Route files created in app/routes/web/authenticated/")


def _overwrite_user_model():
    user_model_path = Path(user_project_root) / "app/models/user.py"
    content = read_file("cli/auth/models/user.py")
    if user_model_path.exists() and user_model_path.read_text(encoding="utf-8") == content:
        typer.echo("  👤 User model already up to date.")
        return
    _write_with_backup(user_model_path, content)
    typer.echo("  👤 User model updated with OAuth and Argon2/PasswordHasher (previous file backed up).")


def _create_auth_model(run_migrations: bool = True):
    model_path = Path(user_project_root) / "app/models/auth.py"
    content = read_file("cli/auth/models/auth.py")
    _write_with_backup(model_path, content)

    if run_migrations:
        # Plain migrations: never --refresh (that would drop existing users).
        import subprocess

        result = subprocess.run([sys.executable, "-m", "lila.cli.migrations"], cwd=user_project_root)
        if result.returncode != 0:
            typer.secho(
                "  ⚠️ Migrations did not finish successfully; run 'lila migrate' manually.",
                fg=typer.colors.YELLOW,
            )
    typer.echo("  🔐 LoginAttempt & PasswordResetToken models registered.")

_TEMPLATES_HELP = "Generate Jinja2 auth templates (default: yes, no with --react)"
_VIEWS_HELP = (
    "Views to generate: all (default) or a list such as login,dashboard,profile. "
    "Available: " + ", ".join(ALL_VIEWS)
)
_REACT_HELP = "React (TypeScript) pages for login, register, forgot/reset password, dashboard and profile"


@app.callback(invoke_without_command=True)
def default_auth(
    ctx: typer.Context,
    template: Optional[bool] = typer.Option(None, "--templates/--no-templates", help=_TEMPLATES_HELP),
    routes: Optional[bool] = typer.Option(None, "--routes/--no-routes", help="Generate auth and dashboard routes"),
    views: Optional[str] = typer.Option(None, "--views", "-v", help=_VIEWS_HELP),
    react: Optional[bool] = typer.Option(None, "--react/--no-react", help=_REACT_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive prompts and use defaults/flags"),
):
    """Scaffold authentication system with OAuth 2.0, Google Authenticator 2FA, Argon2, and dashboard."""
    if ctx.invoked_subcommand is None:
        generate(template=template, routes=routes, views=views, react=react, yes=yes)


@app.command()
def generate(
    template: Optional[bool] = typer.Option(None, "--templates/--no-templates", help=_TEMPLATES_HELP),
    routes: Optional[bool] = typer.Option(None, "--routes/--no-routes", help="Generate auth and dashboard routes"),
    views: Optional[str] = typer.Option(None, "--views", "-v", help=_VIEWS_HELP),
    react: Optional[bool] = typer.Option(None, "--react/--no-react", help=_REACT_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive prompts and use defaults/flags"),
):
    """
    Scaffold authentication system with OAuth 2.0, Google Authenticator 2FA, Argon2, and dashboard.
    """
    if not os.path.exists("main.py") or not os.path.exists("app"):
        typer.secho("❌ Error: Must run inside a Lila project root directory.", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    from lila.cli._prompts import ask_choice, ask_confirm, ask_many, banner, is_interactive
    from lila.cli.react import is_react_project

    try:
        chosen = parse_views(views)
    except ValueError as exc:
        typer.secho(f"❌ --views: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    run_migrations = True
    interactive = is_interactive(yes)
    if interactive and template is None and routes is None and react is None:
        banner("Lila Auth 2.0 Wizard", "Login, register, OAuth, profile and Google Authenticator 2FA: choose what this project needs.")
        if views is None:
            chosen = parse_views(",".join(ask_many("Views to generate", VIEWS)))
        default_ui = "react" if is_react_project() else "jinja"
        ui_choice = ask_choice(
            "Frontend views to generate",
            [
                ("jinja", "Jinja2 server-rendered templates (resources/html/auth & authenticated)"),
                ("react", "React TypeScript pages (resources/react/pages/Auth & Account)"),
                ("both", "Both Jinja2 templates and React pages (routes will serve React)"),
            ],
            default=default_ui,
        )
        react = ui_choice in ("react", "both")
        template = ui_choice in ("jinja", "both")
        routes = ask_confirm("Generate auth routes, models, and link them in main.py?", default=True)
        if routes:
            run_migrations = ask_confirm("Run `lila migrate` now to sync user/2FA tables?", default=True)

    react_enabled = bool(react)
    routes_enabled = True if routes is None else bool(routes)
    if template is None:
        template = not react_enabled

    typer.secho("🔐 Generating Lila Auth 2.0 (with Google Authenticator 2FA)...", fg=typer.colors.CYAN)

    if template:
        _create_templates(chosen)

    if react_enabled:
        _create_react_pages(chosen)

    if routes_enabled:
        _create_auth_files(chosen, react=react_enabled)
        _create_authenticated_files(chosen, react=react_enabled)
        _overwrite_user_model()
        _create_auth_model(run_migrations=run_migrations)
        _create_routes(chosen)

    typer.secho(f"✅ Auth 2.0 generated: {', '.join(chosen)}.", fg=typer.colors.GREEN)
    if "profile" not in chosen:
        typer.echo("   Google Authenticator (2FA) is turned on from the profile view, which you left out.")
    if react_enabled:
        typer.echo("   React pages: resources/react/pages/Auth/* and Account/* — run `lila react dev`.")
    if routes_enabled and not run_migrations:
        typer.echo("   Next step: run `lila migrate` to create/update auth tables.")
    if routes_enabled and "register" not in chosen:
        if interactive and run_migrations and ask_confirm("There is no sign-up page. Create the first user now?", default=True):
            create_user(email=None, name=None, password=None, reset=False, disable_2fa=False)
        else:
            typer.echo("   There is no sign-up page: create users with `lila auth user`.")


@app.command("user")
def create_user(
    email: Optional[str] = typer.Option(None, "--email", "-e", help="Email used to sign in"),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Name shown in the app"),
    password: Optional[str] = typer.Option(None, "--password", "-p", help="Password, 8+ characters (generated if omitted)"),
    reset: bool = typer.Option(False, "--reset", help="The user exists: set a new password"),
    disable_2fa: bool = typer.Option(False, "--disable-2fa", help="The user exists: turn off 2FA (lost phone and codes)"),
):
    """Create a user, or give an existing one access again (--reset, --disable-2fa)."""
    import asyncio
    import secrets

    from pydantic import TypeAdapter, ValidationError
    from lila.cli._prompts import ask_password, ask_text, is_interactive
    from lila.core.config import ConfigLoader
    from lila.core.routing import EmailStr

    def fail(message: str):
        typer.secho(f"❌ {message}", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    ConfigLoader.load()
    try:
        from app.connections import connection
        from app.models.user import User
    except ImportError:
        fail("app/models/user.py not found. Run `lila auth` first, inside the project.")

    existing = reset or disable_2fa
    interactive = is_interactive()
    if not email and interactive:
        email = ask_text("Email", required=True)
    try:
        email = str(TypeAdapter(EmailStr).validate_python(str(email or "").strip())).lower()
    except ValidationError:
        fail("Use a valid --email.")
    if not name and not existing and interactive:
        name = ask_text("Name", default=email.split("@")[0])
    needs_password = reset or not existing
    while interactive and needs_password and not password:
        password = ask_password("Password (leave blank to generate one)", allow_empty=True) or None
        if password is None or len(password) >= 8:
            break
        typer.secho("  ⚠️ Use at least 8 characters.", fg=typer.colors.YELLOW)
        password = None
    if password and len(password) < 8:
        fail("The password needs at least 8 characters.")
    generated = needs_password and not password
    password = password or secrets.token_urlsafe(12)

    async def save():
        user = await User.get_by_email_async(email) or await User.get_by_email_async(email, 0)
        if user and not existing:
            fail(f"{email} already exists. Use --reset for a new password or --disable-2fa.")
        if existing and not user:
            fail(f"{email} does not exist.")
        if not existing:
            await User.insert_async(name=(name or email.split("@")[0])[:50], email=email, password=password, active=1)
            return
        changes = {"password": password} if reset else {}
        if disable_2fa:
            changes.update(totp_enabled=0, totp_secret=None, totp_backup_codes=None)
        await User.update_async(user.id, **changes)

    async def run():
        try:
            await save()
        finally:
            await connection.close_async()

    asyncio.run(run())
    typer.secho(f"✅ {email} {'updated' if existing else 'created'}.", fg=typer.colors.GREEN)
    if generated:
        typer.echo(f"   🔑 Password: {password}")

def main():
    app()

if __name__ == "__main__":
    app()

