"""``lila deploy ssh``: uploads the project to a Linux server and starts it.

On this computer: packs the project (never its data), uploads it with the
system ``ssh`` and runs ``deploy_remote.sh`` on the server, which installs the
requirements, copies the database, migrates, restarts the systemd service,
checks that the app answers (and returns to the earlier release if it does
not) and takes care of Nginx and HTTPS.

The answers are kept in ``.lila/deploy.json`` (ignored by git, no passwords),
so from the second time on ``lila deploy ssh`` only asks for confirmation.
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Dict, List, Optional, Tuple

import typer

from lila.cli.deploy_setup import _domain_from, _pick_lang, _slug, read_env_file, update_env_file

CONFIG_PATH = os.path.join(".lila", "deploy.json")
IGNORE_FILE = ".deployignore"
REMOTE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy_remote.sh")

# Folders that never travel: tools, caches and generated files...
SKIP_DIRS = {
    ".git", ".github", ".hg", ".svn", ".lila", ".idea", ".vscode", ".claude", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox", "htmlcov",
}
SKIP_ROOT_DIRS = {"build", "dist", "deploy"}
SKIP_FILES = (
    "*.pyc", "*.pyo", "*.log", "*.bak", ".DS_Store", "Thumbs.db", ".lila_secret", ".coverage",
    "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*",
)
# ...and data, which belongs to the server.
DATA_DIRS = ("app/data", "app/logs", "app/cache", "app/desktop/database", "public/uploads", "backups")
DATA_FILES = ("*.sqlite", "*.sqlite-*", "*.sqlite3", "*.sqlite3-*", "*.db", "*.db-*")

_SECRET_KEYS = re.compile(r"SECRET|PASSW|TOKEN|PRIVATE|CREDENTIAL|DSN|(^|_)KEY(_|$)|CLIENT_ID|_URL$|_USER$", re.I)
_PLAIN_KEYS = {"APP_URL"}

_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_USER = re.compile(r"[A-Za-z_][A-Za-z0-9._-]*")
_DOMAIN = re.compile(r"(?=.{4,253}$)([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}")
_EMAIL = re.compile(r"[^@\s'\"-][^@\s'\"]*@[^@\s'\"]+\.[^@\s'\"]+")
_SYSTEM_DIRS = ("bin", "boot", "dev", "etc", "lib", "lib64", "proc", "run", "sbin", "sys", "tmp", "usr")
_SHARED_DIRS = {"/var/www", "/var/lib", "/var/log", "/var/cache", "/var/spool", "/var/backups"}


class DeployError(Exception):
    """A message for the person at the terminal."""


@dataclass
class Target:
    """What is remembered between deploys (no passwords or keys, only paths)."""

    host: str = ""
    user: str = ""
    ssh_port: int = 22
    key: str = ""
    path: str = ""
    domain: str = ""
    www: bool = False
    service: str = ""
    port: int = 3002
    workers: int = 1
    worker: bool = False
    run_user: str = ""
    nginx: str = "auto"
    https: bool = True
    email: str = ""
    install_packages: bool = True

    @property
    def login(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host


@dataclass
class Package:
    files: List[str] = field(default_factory=list)
    data: List[str] = field(default_factory=list)
    size: int = 0


# ── Checks ───────────────────────────────────────────────────────────────────
def is_safe_path(path: str) -> bool:
    """An absolute folder of its own, never a system or shared one."""
    if not re.fullmatch(r"/[A-Za-z0-9._/-]+", path or "") or "//" in path:
        return False
    parts = path.strip("/").split("/")
    if any(part in ("", ".", "..") for part in parts) or parts[0] in _SYSTEM_DIRS:
        return False
    return len(parts) >= (3 if parts[0] in ("var", "home") else 2) and path.rstrip("/") not in _SHARED_DIRS


def validate(target: Target, t) -> None:
    checks = (
        (_HOST.fullmatch(target.host or ""), t("The server (--host) is missing or not valid.", "Falta el servidor (--host) o no es válido.")),
        (not target.user or _USER.fullmatch(target.user), t("The SSH user is not valid.", "El usuario de SSH no es válido.")),
        (is_safe_path(target.path), t(
            f"{target.path!r} is not a folder of its own: use one like /var/www/my-app.",
            f"{target.path!r} no es una carpeta propia del proyecto: usa una como /var/www/mi-app.")),
        (_DOMAIN.fullmatch(target.domain or ""), t("The domain (--domain) is missing or not valid.", "Falta el dominio (--domain) o no es válido.")),
        (target.service and target.service == _slug(target.service), t("The service name is not valid.", "El nombre del servicio no es válido.")),
        (1 <= target.port <= 65535 and 1 <= target.ssh_port <= 65535, t("The port is not valid.", "El puerto no es válido.")),
        (not target.run_user or _USER.fullmatch(target.run_user), t("--run-user is not valid.", "--run-user no es válido.")),
        (target.nginx in ("auto", "update", "edit", "no"), "--nginx: auto | update | edit | no"),
        (not target.key or os.path.isfile(os.path.expanduser(target.key)), t(f"The key {target.key} does not exist.", f"La llave {target.key} no existe.")),
        (not (target.https and target.nginx != "no") or _EMAIL.fullmatch(target.email or ""), t(
            "Let's Encrypt needs an e-mail: --email, or --no-https.", "Let's Encrypt necesita un correo: --email, o --no-https.")),
    )
    for ok, message in checks:
        if not ok:
            raise DeployError(message)


# ── Package ──────────────────────────────────────────────────────────────────
def _ignore_rules(root: str) -> Tuple[List[str], List[str]]:
    """``.deployignore``: one pattern per line; ``!pattern`` sends a file that would be left out."""
    skip: List[str] = []
    keep: List[str] = []
    path = os.path.join(root, IGNORE_FILE)
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                rule = line.strip().replace("\\", "/")
                if rule and not rule.startswith("#"):
                    (keep if rule.startswith("!") else skip).append(rule.lstrip("!").strip("/"))
    return skip, keep


def _matches(rel: str, patterns) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(
        fnmatch.fnmatchcase(rel, p) or rel.startswith(f"{p}/") or ("/" not in p and fnmatch.fnmatchcase(name, p))
        for p in patterns
    )


def _is_env(name: str) -> bool:
    return (name == ".env" or name.startswith(".env.")) and name != ".env.example"


def collect_files(root: str = ".") -> Package:
    """Files of the project that go to the server, and the data that stays out."""
    skip, keep = _ignore_rules(root)
    package = Package()
    for folder, dirs, names in os.walk(root):
        rel_dir = os.path.relpath(folder, root).replace(os.sep, "/")
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        kept_dirs = []
        for name in sorted(dirs):
            rel = prefix + name
            if name in SKIP_DIRS or (not prefix and name in SKIP_ROOT_DIRS) or _matches(rel, skip):
                continue
            if os.path.isfile(os.path.join(folder, name, "pyvenv.cfg")) or os.path.islink(os.path.join(folder, name)):
                continue
            if rel in DATA_DIRS and not any(p.startswith(f"{rel}/") for p in keep):
                if rel not in ("app/logs", "app/cache") and any(files for _, _, files in os.walk(os.path.join(folder, name))):
                    package.data.append(f"{rel}/")
                continue
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in sorted(names):
            rel = prefix + name
            if _is_env(name) or os.path.islink(os.path.join(folder, name)) or rel == "public/build/hot":
                continue
            if not _matches(rel, keep):
                if rel.startswith(tuple(f"{d}/" for d in DATA_DIRS)) or _matches(name, DATA_FILES):
                    package.data.append(rel)
                    continue
                if _matches(name, SKIP_FILES) or _matches(rel, skip):
                    continue
            package.files.append(rel)
            package.size += os.path.getsize(os.path.join(folder, name))
    return package


def write_archive(root: str, package: Package, dest: str) -> None:
    """tar.gz with plain Linux permissions, whatever system it is made on."""
    with tarfile.open(dest, "w:gz") as tar:
        for rel in package.files:
            full = os.path.join(root, rel)
            info = tarfile.TarInfo(rel)
            stat = os.stat(full)
            info.size, info.mtime = stat.st_size, int(stat.st_mtime)
            info.mode = 0o755 if rel.endswith(".sh") else 0o644
            with open(full, "rb") as fh:
                tar.addfile(info, fh)


def first_env(root: str, target: Target, with_secrets: bool, dest: str) -> List[str]:
    """``.env`` for a server that has none yet. Returns the secrets left empty.

    It always has its own ``SECRET_KEY``: the one of this computer is not sent.
    """
    source = os.path.join(root, ".env")
    lines: List[str] = []
    empty: List[str] = []
    if os.path.isfile(source):
        with open(source, "r", encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
    kept: List[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") and "=" in stripped:
            continue  # may be an old value that was commented out
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
        if match and not with_secrets:
            key, value = match.group(1), match.group(2).split(" #", 1)[0].strip().strip("'\"")
            private = (_SECRET_KEYS.search(key) and key not in _PLAIN_KEYS) or re.search(r"://[^/\s]*@", value)
            if private and value:
                line = f'{key}=""'
                if key != "SECRET_KEY":
                    empty.append(key)
        kept.append(line)
    with open(dest, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(kept) + "\n")
    scheme = "https" if target.https and target.nginx != "no" else "http"
    update_env_file(dest, {
        "SECRET_KEY": secrets.token_urlsafe(48),
        "DEBUG": "False",
        "HOST": "127.0.0.1",
        "PORT": str(target.port),
        "WORKERS": str(target.workers),
        "APP_URL": f"{scheme}://{target.domain}",
        "SERVICE_NAME": target.service,
    }, backup=False)
    return empty


def remote_script(values: Dict[str, object]) -> str:
    """``deploy_remote.sh`` with its variables, always with Linux line endings."""
    with open(REMOTE_SCRIPT, "r", encoding="utf-8") as fh:
        body = fh.read().replace("\r\n", "\n")
    header = []
    for key, value in values.items():
        text = ("1" if value else "0") if isinstance(value, bool) else str(value)
        header.append(f"{key}={shlex.quote(text)}")
    return "#!/usr/bin/env bash\n" + "\n".join(header) + "\n\n" + body


def script_values(target: Target, mode: str, lang: str, incoming: str, **extra: object) -> Dict[str, object]:
    from lila import __version__

    values: Dict[str, object] = {
        "MODE": mode, "MSG_LANG": lang, "INCOMING": incoming, "APP": target.path.rstrip("/"),
        "SERVICE": target.service, "PORT": target.port, "RUN_USER": target.run_user, "DOMAIN": target.domain,
        "WWW": target.www, "WORKERS": target.workers, "WITH_WORKER": target.worker, "NGINX_MODE": target.nginx,
        "USE_HTTPS": target.https, "EMAIL": target.email, "INSTALL_PACKAGES": target.install_packages,
        "LILA_VERSION": __version__, "RELEASE": "", "TARGET_RELEASE": "", "RUN_MIGRATIONS": True,
        "UPDATE_SERVICE": False, "KEEP": 5,
    }
    values.update(extra)
    return values


# ── SSH ──────────────────────────────────────────────────────────────────────
def ssh_args(target: Target, terminal: bool, interactive: bool) -> List[str]:
    binary = shutil.which("ssh")
    if not binary:
        raise DeployError(
            "`ssh` was not found. Windows: Settings → Optional features → OpenSSH Client. Linux: install openssh-client."
        )
    args = [binary, "-o", "ServerAliveInterval=30"]
    if not interactive:
        args += ["-o", "BatchMode=yes"]  # never wait for an answer in CI
    if target.ssh_port != 22:
        args += ["-p", str(target.ssh_port)]
    if target.key:
        args += ["-i", os.path.expanduser(target.key)]
    if terminal:
        args.append("-t")
    return args + ["--", target.login]


def send_and_run(target: Target, members: Dict[str, bytes], interactive: bool, t) -> int:
    """Uploads the files to a private folder in the home of the user and runs ``run.sh``.

    One connection uploads (through stdin, so ``scp`` is not needed) and
    another one runs the script with a terminal, for the password of sudo.
    """
    incoming = str(next(iter(members))).split("/", 1)[0]
    with tempfile.TemporaryFile() as bundle:
        with tarfile.open(fileobj=bundle, mode="w") as tar:
            for name, content in members.items():
                info = tarfile.TarInfo(name.split("/", 1)[1])
                info.size, info.mode, info.mtime = len(content), 0o600, int(time.time())
                tar.addfile(info, io.BytesIO(content))
        bundle.seek(0)
        upload = subprocess.run(
            ssh_args(target, False, interactive)
            + [f"umask 077 && cd && mkdir {incoming} && cat > {incoming}/bundle.tar && tar -xf {incoming}/bundle.tar -C {incoming}"],
            stdin=bundle,
        )
    if upload.returncode != 0:
        raise DeployError(t(
            f"Could not upload to {target.login}. Check that `ssh {target.login}` works from this terminal.",
            f"No se pudo subir a {target.login}. Revisa que `ssh {target.login}` funcione desde esta terminal."))
    run = subprocess.run(
        ssh_args(target, interactive, interactive) + [f"cd && bash {incoming}/run.sh"],
        stdin=None if interactive else subprocess.DEVNULL,
    )
    return run.returncode


# ── Saved answers ────────────────────────────────────────────────────────────
def load_target(root: str = ".") -> Target:
    try:
        with open(os.path.join(root, CONFIG_PATH), "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        known = {f.name: f.type for f in fields(Target)}
        return Target(**{k: v for k, v in saved.items() if k in known})
    except (OSError, ValueError, TypeError, AttributeError):
        return Target()


def save_target(target: Target, root: str = ".") -> None:
    from lila.cli._prompts import ensure_gitignore_entry

    path = os.path.join(root, CONFIG_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(asdict(target), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    ensure_gitignore_entry(".lila/", root)


def project_defaults(target: Target, env: Dict[str, str], root: str) -> Target:
    """Fills what is still empty from ``.env`` and the folder name."""
    if not target.service:
        title = env.get("TITLE_PROJECT", "")
        name = os.path.basename(os.path.abspath(root)) if title in ("", "Lila", "Mi Proyecto") else title
        target.service = _slug(env.get("SERVICE_NAME") or name)
        try:
            target.port = int(env.get("PORT") or 3002)
        except ValueError:
            pass
        if str(env.get("CACHE_DRIVER", "")).lower() == "redis":
            target.workers = 2
    target.domain = target.domain or _domain_from(env.get("APP_URL", ""))
    target.path = target.path or f"/var/www/{target.service}"
    return target


# ── Commands ─────────────────────────────────────────────────────────────────
def _translator(root: str):
    lang = _pick_lang(read_env_file(os.path.join(root, ".env")))
    return lang, (lambda en, es: es if lang == "es" else en)


def _split_login(value: str, target: Target) -> None:
    user, _, host = value.strip().rpartition("@")
    target.host = host
    if user:
        target.user = user


def _ask(target: Target, t) -> None:
    from lila.cli._prompts import ask_choice, ask_confirm, ask_int, ask_text

    login = target.login if target.host else ""
    _split_login(ask_text(t("Server (user@host)", "Servidor (usuario@host)"), login, required=True), target)
    if not target.user:
        target.user = ask_text(t("SSH user", "Usuario de SSH"), "root")
    target.ssh_port = ask_int(t("SSH port", "Puerto de SSH"), target.ssh_port, min_value=1, max_value=65535)
    target.key = ask_text(
        t("SSH key file (Enter: your usual key or password)", "Archivo de llave SSH (Enter: tu llave de siempre o contraseña)"),
        target.key).strip()
    target.domain = ask_text(t("Domain", "Dominio"), target.domain, required=True).strip().lower()
    target.domain = re.sub(r"^https?://", "", target.domain).strip("/")
    if target.domain.count(".") == 1:
        target.www = ask_confirm(t(f"Also www.{target.domain}?", f"¿También www.{target.domain}?"), target.www)
    target.service = _slug(ask_text(t("Name of the service", "Nombre del servicio"), target.service))
    target.path = ask_text(t("Folder on the server", "Carpeta en el servidor"), target.path).strip().rstrip("/")
    target.port = ask_int(t("Internal port of the app", "Puerto interno de la app"), target.port, min_value=1, max_value=65535)
    target.nginx = ask_choice(t("Nginx", "Nginx"), [
        ("auto", t("Create the site; if it already exists, leave it as it is", "Crear el sitio; si ya existe, dejarlo como está")),
        ("update", t("Write it again (keeps a copy of the earlier one)", "Escribirlo de nuevo (guarda copia del anterior)")),
        ("edit", t("Open the existing one in the editor", "Abrir el existente en el editor")),
        ("no", t("Do not touch Nginx", "No tocar Nginx")),
    ], target.nginx)
    target.https = target.nginx != "no" and ask_confirm(
        t("Free HTTPS certificate (Let's Encrypt)?", "¿Certificado HTTPS gratis (Let's Encrypt)?"), target.https)
    if target.https:
        target.email = ask_text(
            t("E-mail for Let's Encrypt (you accept its terms)", "Correo para Let's Encrypt (aceptas sus condiciones)"),
            target.email, required=True).strip()
    target.install_packages = ask_confirm(
        t("Install what is missing on the server (python3-venv, nginx, certbot)?",
          "¿Instalar lo que falte en el servidor (python3-venv, nginx, certbot)?"), target.install_packages)


def _summary(target: Target, t) -> None:
    rows = (
        (t("Server", "Servidor"), target.login + (f":{target.ssh_port}" if target.ssh_port != 22 else "")),
        (t("Folder", "Carpeta"), target.path),
        (t("Domain", "Dominio"), target.domain + (f" + www.{target.domain}" if target.www else "")),
        (t("Service", "Servicio"), f"{target.service} ({t('port', 'puerto')} {target.port})"),
        ("Nginx", target.nginx),
        ("HTTPS", t("yes", "sí") if target.https and target.nginx != "no" else "no"),
    )
    for label, value in rows:
        typer.echo(f"  {label:<9} {value}")


def _build_assets(t) -> None:
    from lila.cli.react import is_react_project, run_build

    if is_react_project():
        typer.secho(t("Building React…", "Compilando React…"), fg=typer.colors.CYAN)
        if not run_build(install=True):
            raise DeployError(t("The React build failed. Nothing was uploaded.", "Falló la compilación de React. No se subió nada."))
    if os.path.isfile(os.path.join("public", "css", "lila.css")):
        typer.secho(t("Building the CSS…", "Compilando el CSS…"), fg=typer.colors.CYAN)
        if subprocess.run([sys.executable, "-m", "lila.cli.main", "css", "build"]).returncode != 0:
            raise DeployError(t("The CSS build failed. Nothing was uploaded.", "Falló la compilación del CSS. No se subió nada."))


def run_ssh_deploy(
    overrides: Optional[Dict[str, object]] = None,
    *,
    version: str = "",
    with_env: Optional[bool] = None,
    build: bool = True,
    migrate: bool = True,
    update_service: bool = False,
    keep: int = 5,
    yes: bool = False,
    dry_run: bool = False,
) -> int:
    """The whole ``lila deploy ssh``. Returns the exit code."""
    from lila.cli._prompts import ask_choice, ask_confirm, banner, is_interactive
    from lila.cli.react import is_react_project

    root = "."
    lang, t = _translator(root)
    interactive = is_interactive(yes)
    env = read_env_file(".env")
    if not os.path.isfile("main.py"):
        raise DeployError(t("There is no main.py here: run this in the folder of the project.",
                            "Acá no hay main.py: usa el comando en la carpeta del proyecto."))
    target = load_target(root)
    known = bool(target.host)
    overrides = {k: v for k, v in (overrides or {}).items() if v is not None}
    login = str(overrides.pop("login", "") or "")
    if login:
        _split_login(login, target)
    for key, value in overrides.items():
        setattr(target, key, value)
    # Git Bash turns /var/www/app into C:/Program Files/Git/var/www/app.
    target.path = re.sub(r"^[A-Za-z]:[\\/].*?[\\/]Git(?=/)", "", target.path or "")
    project_defaults(target, env, root)
    if target.nginx == "no":
        target.https = False

    if interactive:
        banner("Lila Deploy", t("Uploads this project to your server by SSH.", "Sube este proyecto a tu servidor por SSH."))
        if known and target.host:
            _summary(target, t)
            typer.echo("")
            action = ask_choice(t("Continue?", "¿Seguimos?"), [
                ("yes", t("Yes, upload", "Sí, subir")),
                ("change", t("Change something", "Cambiar algo")),
                ("no", t("Cancel", "Cancelar")),
            ])
            if action == "no":
                return 0
            if action == "change":
                _ask(target, t)
        elif not (target.host and target.domain):
            _ask(target, t)
    validate(target, t)

    if interactive and with_env is None and not known:
        with_env = ask_confirm(t(
            "If the server has no .env yet, send the passwords and API keys of yours too? (No: they are left empty to fill in there)",
            "Si el servidor todavía no tiene .env, ¿mandar también las contraseñas y claves del tuyo? (No: quedan vacías para completarlas allá)"),
            default=False)
    if build and not dry_run:
        _build_assets(t)

    package = collect_files(root)
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", version or env.get("VERSION_PROJECT", "") or "0").strip(".-") or "0"
    release = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-v{label.lstrip('v')}"
    typer.echo("")
    typer.echo(t(f"Release {release}: {len(package.files)} files, {package.size / 1048576:.1f} MB.",
                 f"Versión {release}: {len(package.files)} archivos, {package.size / 1048576:.1f} MB."))
    if package.data:
        shown = ", ".join(package.data[:6]) + ("…" if len(package.data) > 6 else "")
        typer.secho(t(f"Data that stays on this computer: {shown}", f"Datos que no se suben: {shown}"), fg=typer.colors.CYAN)

    incoming = f".lila-deploy-{secrets.token_hex(6)}"
    script = remote_script(script_values(
        target, "deploy", lang, incoming, RELEASE=release, RUN_MIGRATIONS=migrate, UPDATE_SERVICE=update_service, KEEP=max(2, keep)))
    if dry_run:
        _summary(target, t)
        for name in package.files:
            typer.echo(f"  + {name}")
        typer.secho(t("Dry run: nothing was uploaded.", "Prueba: no se subió nada."), fg=typer.colors.CYAN)
        return 0

    if interactive:
        save_target(target, root)  # do not ask everything again if the connection fails
    with tempfile.TemporaryDirectory() as tmp:
        archive, env_file = os.path.join(tmp, "release.tar.gz"), os.path.join(tmp, "env")
        write_archive(root, package, archive)
        empty = first_env(root, target, bool(with_env), env_file)
        with open(archive, "rb") as fh:
            release_bytes = fh.read()
        with open(env_file, "rb") as fh:
            env_bytes = fh.read()
    typer.secho(t(f"Uploading to {target.login} ({len(release_bytes) / 1048576:.1f} MB)…",
                  f"Subiendo a {target.login} ({len(release_bytes) / 1048576:.1f} MB)…"), fg=typer.colors.CYAN)
    code = send_and_run(target, {
        f"{incoming}/release.tar.gz": release_bytes, f"{incoming}/env": env_bytes, f"{incoming}/run.sh": script.encode("utf-8"),
    }, interactive, t)
    if code != 0:
        raise DeployError(t("The deploy did not finish (see above).", "El deploy no terminó (mira arriba)."))
    save_target(target, root)
    scheme = "https" if target.https else "http"
    if target.nginx != "no":
        typer.secho(f"  {scheme}://{target.domain}", bold=True)
    if not os.path.isfile(os.path.join("public", "css", "lila.css")) and not is_react_project():
        typer.echo(t("Tip: run `lila css build` once and the pages load faster (deploy keeps it up to date).",
                     "Consejo: usa una vez `lila css build` y las páginas cargan más rápido (el deploy lo mantiene al día)."))
    if empty and not known and not with_env:
        typer.secho(t(f"If the server had no .env, fill these in {target.path}/.env: {', '.join(empty)}",
                      f"Si el servidor no tenía .env, completa esto en {target.path}/.env: {', '.join(empty)}"), fg=typer.colors.YELLOW)
    typer.echo(t("To return to the earlier release: lila deploy rollback", "Para volver a la versión anterior: lila deploy rollback"))
    return 0


def run_ssh_rollback(to: str = "", show_list: bool = False, yes: bool = False) -> int:
    from lila.cli._prompts import ask_confirm, is_interactive

    lang, t = _translator(".")
    target = load_target()
    if not target.host:
        raise DeployError(t("There is no saved server: use `lila deploy ssh` first.", "No hay un servidor guardado: usa primero `lila deploy ssh`."))
    validate(target, t)
    if to and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", to):
        raise DeployError(t("That release name is not valid.", "Ese nombre de versión no es válido."))
    interactive = is_interactive(yes)
    if interactive and not show_list and not ask_confirm(t(
            f"Return {target.domain} to {to or 'the earlier release'}? The database is not changed.",
            f"¿Volver {target.domain} a {to or 'la versión anterior'}? La base de datos no se toca.")):
        return 0
    incoming = f".lila-deploy-{secrets.token_hex(6)}"
    script = remote_script(script_values(target, "list" if show_list else "rollback", lang, incoming, TARGET_RELEASE=to))
    return send_and_run(target, {f"{incoming}/run.sh": script.encode("utf-8")}, interactive, t)
