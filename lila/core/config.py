"""Lila Framework v2.0.x Configuration Engine.

Loads .env variables, provides a typed ENV_CONFIG proxy, manages PyInstaller
desktop paths, validates the SECRET_KEY and exposes safe defaults.

Key guarantees:
- ``ENV_CONFIG.get("DEBUG")`` returns a bool when the framework schema knows the key.
- An empty or placeholder ``SECRET_KEY`` can never be used to sign sessions/CSRF.
- ``ConfigLoader.load()`` loads `.env` once and caches the typed values.
"""

import os
import sys
import secrets
from typing import Any, Optional


FRAMEWORK_SCHEMA = [
    # (env_key,              type,   default_value)
    ("SECRET_KEY",           "str",  ""),
    ("APP_ENV",              "str",  "development"),
    ("PORT",                 "int",  8000),
    ("HOST",                 "str",  "127.0.0.1"),
    ("APP_URL",              "str",  ""),
    ("DEBUG",                "bool", False),
    ("WORKERS",              "str",  "1"),
    ("TITLE_PROJECT",        "str",  "Lila Application"),
    ("VERSION_PROJECT",      "str",  "1.0.0"),
    ("DESCRIPTION_PROJECT",  "str",  "Full-stack lightweight Python application"),
    ("LANG_DEFAULT",         "str",  "es"),
    ("DESCRIPTION_DEFAULT",  "str",  "Lila Framework 2.0 Web App"),
    ("KEYWORDS_DEFAULT",     "str",  "python, lila, spa, fast"),
    ("AUTHOR_DEFAULT",       "str",  "Lila Developer"),
    # Cache
    ("CACHE_DRIVER",         "str",  "auto"),
    ("CACHE_DIR",            "str",  "app/cache/data"),
    ("CACHE_SQLITE_PATH",    "str",  ""),
    ("CACHE_MAX_ITEMS",      "int",  10000),
    ("CACHE_DEFAULT_TTL",    "int",  300),
    ("MODEL_CACHE_TTL",      "int",  5),
    ("DB_INLINE_READ_MS",    "int",  15),
    ("LILA_PRELOAD",         "bool", True),
    ("REDIS_HOST",           "str",  "127.0.0.1"),
    ("REDIS_PORT",           "int",  6379),
    ("REDIS_PASSWORD",       "str",  ""),
    ("REDIS_URL",            "str",  ""),
    # Security, proxy, sessions & admin
    ("TRUSTED_PROXIES",      "str",  "127.0.0.1,::1"),
    ("POWERED_BY_HEADER",    "bool", True),
    ("SESSION_SERVER_SIDE",  "bool", False),
    ("ADMIN_2FA",            "bool", True),
    # Storage (local or S3-compatible)
    ("STORAGE_DRIVER",       "str",  "local"),
    ("S3_BUCKET",            "str",  ""),
    ("S3_REGION",            "str",  ""),
    ("S3_ENDPOINT_URL",      "str",  ""),
    ("S3_ACCESS_KEY_ID",     "str",  ""),
    ("S3_SECRET_ACCESS_KEY", "str",  ""),
    ("S3_PREFIX",            "str",  "uploads/"),
    ("S3_PUBLIC_URL",        "str",  ""),
    ("S3_PRESIGN_SECONDS",   "int",  3600),
    # Static
    ("STATIC_CACHE_MAX_AGE", "int",  86400),
    # Logging & observability
    ("LILA_LOG_DIR",         "str",  ""),
    ("LILA_ACCESS_LOG",      "bool", False),
    ("LILA_LOG_LEVEL",       "str",  ""),
    ("METRICS_TOKEN",        "str",  ""),
    ("METRICS_OTP",          "bool", False),
    ("OTEL_ENABLED",         "bool", False),
    # Tasks & scheduler
    ("TASKS_IN_PROCESS",     "bool", True),
    ("TASK_CONCURRENCY",     "int",  2),
    ("TASK_KEEP_DONE_HOURS", "int",  24),
    ("LILA_TASK_MODULES",    "str",  "app.,lila.,main"),
    ("SCHEDULER_ENABLED",    "bool", True),
    # AI Providers
    ("OPENAI_API_KEY",       "str",  ""),
    ("OPENAI_MODEL",         "str",  "gpt-4o-mini"),
    ("DEEPSEEK_API_KEY",     "str",  ""),
    ("DEEPSEEK_MODEL",       "str",  "deepseek-chat"),
    ("GEMINI_API_KEY",       "str",  ""),
    ("GEMINI_MODEL",         "str",  "gemini-2.5-flash"),
    # Database
    ("DB_TYPE",              "str",  "sqlite"),
    ("DB_NAME",              "str",  "lila"),
    ("DB_DATABASE",          "str",  "lila"),
    ("DB_HOST",              "str",  "127.0.0.1"),
    ("DB_PORT",              "int",  0),
    ("DB_USER",              "str",  "root"),
    ("DB_PASSWORD",          "str",  ""),
    # Mailer
    ("SMTP_HOST",            "str",  "127.0.0.1"),
    ("SMTP_PORT",            "int",  587),
    ("SMTP_USER",            "str",  ""),
    ("SMTP_PASSWORD",        "str",  ""),
    ("SMTP_TLS",             "bool", True),
    ("SMTP_SSL",             "bool", False),
    ("SMTP_FROM",            "str",  "noreply@lila.local"),
    ("MAIL_RETRIES",         "int",  3),
    # OAuth
    ("GOOGLE_CLIENT_ID",     "str",  ""),
    ("GOOGLE_CLIENT_SECRET", "str",  ""),
    ("GITHUB_CLIENT_ID",     "str",  ""),
    ("GITHUB_CLIENT_SECRET", "str",  ""),
    ("DISCORD_CLIENT_ID",    "str",  ""),
    ("DISCORD_CLIENT_SECRET", "str", ""),
    # Performance / runtime
    ("CACHE_MAX_MB",         "int",  64),
    ("TAILWIND_MODE",        "str",  "auto"),
    ("JINJA_BYTECODE_CACHE", "bool", True),
    ("LILA_DEV_RELOAD",      "bool", False),
    ("LOG_RETENTION_DAYS",   "int",  30),
    ("LILA_SERVER",          "str",  "uvicorn"),
    ("TITLE_TEMPLATE",       "str",  "{title} - {project}"),
    ("LILA_GRACEFUL_TIMEOUT", "int",  5),
    ("SERVICE_NAME",         "str",  ""),
    ("LILA_DATA_DIR",        "str",  ""),
    # Desktop menu, migrations, LAN & telemetry
    ("LILA_AUTO_MIGRATE",          "bool", False),
    ("LILA_MIGRATE_BACKUP",        "bool", True),
    ("LILA_MIGRATE_BACKUP_KEEP",   "int",  10),
    ("DESKTOP_EXCLUDE",            "str",  ""),
    ("DESKTOP_MENU",               "bool", True),
    ("DESKTOP_MENU_LANG",          "str",  ""),
    ("DESKTOP_PREFERENCES_URL",    "str",  ""),
    ("DESKTOP_HELP_FILE",          "str",  "resources/manual.md"),
    ("DESKTOP_HELP_EDITABLE",      "bool", True),
    ("DESKTOP_ABOUT",              "str",  ""),
    ("DESKTOP_REPORT_URL",         "str",  ""),
    ("DESKTOP_REPORT_TOKEN",       "str",  ""),
    ("DESKTOP_TELEMETRY_INTERVAL", "int",  3600),
    ("DESKTOP_INSTALL_SCOPE",      "str",  ""),
    ("DESKTOP_STORE_IDENTITY",     "str",  ""),
    ("DESKTOP_STORE_PUBLISHER",    "str",  ""),
    ("DESKTOP_LAN",                "bool", False),
    ("DESKTOP_LAN_PORT",           "int",  0),
    ("DESKTOP_LAN_OTP_TTL",        "int",  300),
    ("DESKTOP_LAN_OTP_SINGLE_USE", "bool", False),
    ("DESKTOP_LAN_ALLOW",          "str",  ""),
    ("DESKTOP_LAN_DENY",           "str",  ""),
]

# Allowed values / formats checked by validate_settings() (and `lila doctor`).
_CHOICES = {
    "CACHE_DRIVER": ("auto", "memory", "mmap", "sqlite", "redis", "file"),
    "DB_TYPE": ("sqlite", "sqlite3", "mysql", "mariadb", "postgresql", "postgres", "psgr"),
    "STORAGE_DRIVER": ("local", "s3"),
    "TAILWIND_MODE": ("auto", "build", "play"),
    "LILA_SERVER": ("uvicorn", "granian"),
    "LILA_LOG_LEVEL": ("debug", "info", "warning", "error", "critical"),
    "APP_ENV": ("development", "production", "testing", "staging"),
}


# Drivers whose counters and server-side sessions are shared by every worker.
# "auto" becomes "mmap" as soon as there is more than one worker.
SHARED_CACHE_DRIVERS = ("auto", "mmap", "sqlite", "redis")


def has_multiple_workers() -> bool:
    """True when this process may be one of several workers of the same app.

    ``lila run -w N`` and ``lila dev`` say it in ``LILA_WORKERS``. Other
    launchers (uvicorn/granian/gunicorn commands) do not, so being a worker
    process at all counts as "may be several".
    """
    told = str(os.environ.get("LILA_WORKERS", "") or "").strip()
    if told.isdigit():
        return int(told) > 1
    concurrency = str(os.environ.get("WEB_CONCURRENCY", "") or "").strip()
    if concurrency.isdigit() and int(concurrency) > 1:
        return True
    if str(ENV_CONFIG.get("WORKERS", "1") or "1").strip() != "1":  # "4", "max", "0" (= max)
        return True
    if "gunicorn" in os.environ.get("SERVER_SOFTWARE", "").lower():
        return True
    import multiprocessing

    return multiprocessing.parent_process() is not None


def unshared_cache_driver(workers: int, driver: Any = None) -> Optional[str]:
    """Cache driver name when ``workers`` processes would not share it, else ``None``."""
    name = str(driver or "auto").strip().lower()
    return name if workers > 1 and name not in SHARED_CACHE_DRIVERS else None


def validate_settings(environ: Optional[dict] = None) -> tuple:
    """Returns ``(errors, warnings)`` with readable messages for the .env values.

    Errors are values Lila cannot use (``PORT="abc"`` would silently become 0);
    warnings are risky but valid combinations.
    """
    env = os.environ if environ is None else environ
    errors = []
    warnings = []
    for key, type_name, _default in FRAMEWORK_SCHEMA:
        raw = env.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        value = str(raw).strip()
        if type_name == "int":
            try:
                int(value)
            except ValueError:
                errors.append(f'{key}="{value}" must be a whole number.')
        elif type_name == "bool" and value.lower() not in ("true", "false", "1", "0", "yes", "no", "on", "off"):
            errors.append(f'{key}="{value}" must be True or False.')
    for key, allowed in _CHOICES.items():
        value = str(env.get(key, "") or "").strip().lower()
        if value and value not in allowed:
            errors.append(f'{key}="{value}" must be one of: {", ".join(allowed)}.')
    port = str(env.get("PORT", "") or "").strip()
    if port.isdigit() and not (1 <= int(port) <= 65535):
        errors.append(f"PORT={port} must be between 1 and 65535.")
    app_url = str(env.get("APP_URL", "") or "").strip()
    if app_url and not app_url.startswith(("http://", "https://")):
        errors.append(f'APP_URL="{app_url}" must start with http:// or https://.')
    if app_url.endswith("/"):
        warnings.append("APP_URL should not end with '/'.")
    template = str(env.get("TITLE_TEMPLATE", "") or "")
    if template and "{title}" not in template:
        errors.append('TITLE_TEMPLATE must contain "{title}" (e.g. "{title} - {project}").')
    debug = str(env.get("DEBUG", "") or "").strip().lower() in ("true", "1", "yes", "on")
    if debug and str(env.get("APP_ENV", "")).strip().lower() == "production":
        warnings.append("DEBUG=True with APP_ENV=production: tracebacks and /debug would be exposed.")
    if app_url.startswith("http://") and not debug and "localhost" not in app_url and "127.0.0.1" not in app_url:
        warnings.append("APP_URL uses http:// in production: cookies will not be marked Secure.")
    workers = str(env.get("WORKERS", "1") or "1").strip()
    driver = str(env.get("CACHE_DRIVER", "auto") or "auto").strip().lower()
    if workers not in ("1", "") and driver == "memory":
        warnings.append(
            f"WORKERS={workers} with CACHE_DRIVER=memory: cache/rate limits are per worker "
            "(use CACHE_DRIVER=auto to share them between workers, or CACHE_DRIVER=redis)."
        )
    return errors, warnings

# Defaults that must never be accepted as a real signing key.
_PLACEHOLDER_SECRET_MARKERS = (
    "change_me",
    "change-me",
    "your-secret",
    "your_secret",
    "your-64",
    "lila-session-secret",
    "lila-auth-secret",
    "lila-fallback-secret",
    "supersecret",
    "secret-key-here",
)

_SECRET_CACHE: Optional[str] = None
_FROZEN_DATA_BASE: Optional[str] = None
_SECRET_WARNED = False


def _cast_value(raw: str, type_name: str) -> Any:
    if type_name == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("true", "1", "yes", "on")
    if type_name == "int":
        try:
            return int(str(raw).strip())
        except (ValueError, TypeError):
            return 0
    return raw


def get_base_path(*subpaths: str) -> str:
    """Returns absolute path respecting PyInstaller sys._MEIPASS for bundled static assets."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = getattr(sys, "_MEIPASS")
    else:
        base = os.getcwd()
    return os.path.join(base, *subpaths) if subpaths else base


def get_data_path(*subpaths: str) -> str:
    """Returns writable directory for databases, cache and logs."""
    global _FROZEN_DATA_BASE
    if getattr(sys, "frozen", False):
        if _FROZEN_DATA_BASE:
            base = _FROZEN_DATA_BASE
        else:
            title = ENV_CONFIG.get("TITLE_PROJECT", "LilaApp")
            clean_title = "".join(c for c in title if c.isalnum() or c in ("-", "_")).strip() or "LilaApp"
            if sys.platform == "win32":
                appdata = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
                base = os.path.join(appdata, clean_title)
            elif sys.platform == "darwin":
                base = os.path.expanduser(f"~/Library/Application Support/{clean_title}")
            else:
                xdg = os.environ.get("XDG_DATA_HOME")
                base = os.path.join(xdg, clean_title) if xdg else os.path.expanduser(f"~/.local/share/{clean_title}")
            try:
                os.makedirs(base, exist_ok=True)
            except Exception:
                base = os.path.dirname(sys.executable)
            _FROZEN_DATA_BASE = base
    else:
        base = os.getcwd()
    return os.path.join(base, *subpaths) if subpaths else base


def _is_placeholder_secret(value: str) -> bool:
    clean = (value or "").strip().lower()
    if not clean:
        return True
    return any(marker in clean for marker in _PLACEHOLDER_SECRET_MARKERS)


def _read_secret_file(filepath: str) -> Optional[str]:
    try:
        if os.path.isfile(filepath):
            with open(filepath, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if value and not _is_placeholder_secret(value):
                return value
    except Exception:
        pass
    return None


def _write_secret_file(filepath: str, value: str) -> bool:
    """Atomically creates the secret file. Returns False if another process won the race."""
    try:
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
        fd = os.open(filepath, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
        return True
    except FileExistsError:
        return False
    except Exception:
        return False


def get_secret_key() -> str:
    """Returns a strong SECRET_KEY, generating a persisted one if necessary.

    This is the only supported way to obtain the signing key. It prevents the
    catastrophic case where sessions/CSRF were signed with an empty key.
    """
    global _SECRET_CACHE, _SECRET_WARNED
    if _SECRET_CACHE:
        return _SECRET_CACHE

    raw = str(os.environ.get("SECRET_KEY", "") or "").strip()
    if raw and not _is_placeholder_secret(raw) and len(raw) >= 16:
        if len(raw) < 32:
            _warn_once("[Lila] SECRET_KEY is shorter than 32 chars; consider rotating it with 'lila secret-key'.")
        _SECRET_CACHE = raw
        return raw

    # Try the persisted dev/prod secret next to the app.
    filepath = os.environ.get("LILA_SECRET_FILE") or get_data_path(".lila_secret")
    persisted = _read_secret_file(filepath)
    if persisted:
        os.environ["SECRET_KEY"] = persisted
        _SECRET_CACHE = persisted
        _warn_once(
            "[Lila] No valid SECRET_KEY in .env. Using the persisted key in "
            f"'{filepath}'. Set SECRET_KEY in .env for production deployments."
        )
        return persisted

    generated = secrets.token_urlsafe(48)
    if not _write_secret_file(filepath, generated):
        # Another worker created it first; use its value.
        persisted = _read_secret_file(filepath)
        if persisted:
            os.environ["SECRET_KEY"] = persisted
            _SECRET_CACHE = persisted
            return persisted
        # Last resort: never fall back to an empty/known key.
        _SECRET_CACHE = generated
        os.environ["SECRET_KEY"] = generated
        _warn_once(
            "[Lila] Could not persist a SECRET_KEY. Generated a temporary one; "
            "sessions will not survive a restart. Set SECRET_KEY in .env."
        )
        return generated

    os.environ["SECRET_KEY"] = generated
    _SECRET_CACHE = generated
    _warn_once(
        f"[Lila] Generated a new SECRET_KEY and stored it in '{filepath}'. "
        "Add SECRET_KEY to .env before deploying to production."
    )
    return generated


def _warn_once(message: str) -> None:
    global _SECRET_WARNED
    if _SECRET_WARNED:
        return
    _SECRET_WARNED = True
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass


class _EnvConfigProxy:
    """Dictionary proxy for environment variables with typed framework defaults."""

    def get(self, key: str, default: Any = None) -> Any:
        # Once ConfigLoader ran, schema keys are returned with their real type.
        if ConfigLoader._loaded and key in ConfigLoader._data:
            value = ConfigLoader._data[key]
            return default if value is None else value
        val = os.environ.get(key)
        if val is not None:
            return val
        return default

    def __getitem__(self, key: str) -> Any:
        if ConfigLoader._loaded and key in ConfigLoader._data:
            return ConfigLoader._data[key]
        return os.environ[key]

    def __contains__(self, key: str) -> bool:
        return (ConfigLoader._loaded and key in ConfigLoader._data) or key in os.environ

    # Typed helpers for code that cannot assume ConfigLoader ran first.
    def get_bool(self, key: str, default: bool = False) -> bool:
        value = self.get(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("true", "1", "yes", "on")

    def get_int(self, key: str, default: int = 0) -> int:
        value = self.get(key, default)
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default

    def get_list(self, key: str, default: Optional[list] = None, sep: str = ",") -> list:
        value = self.get(key, None)
        if value is None or value == "":
            return list(default or [])
        if isinstance(value, (list, tuple)):
            return list(value)
        return [item.strip() for item in str(value).split(sep) if item.strip()]


ENV_CONFIG = _EnvConfigProxy()


def is_debug() -> bool:
    """Typed DEBUG accessor (avoids ``bool("False") is True``)."""
    if ConfigLoader._loaded and "DEBUG" in ConfigLoader._data:
        return bool(ConfigLoader._data["DEBUG"])
    return ENV_CONFIG.get_bool("DEBUG", False)


def server_logging_options(
    debug: Optional[bool] = None,
    access_log: Optional[bool] = None,
    log_level: Optional[str] = None,
) -> tuple[bool, str]:
    """Resolve ``(access_log, log_level)`` for ASGI servers (Uvicorn / Granian).

    When ``DEBUG=False`` (production), HTTP access logs are disabled and the
    server log level defaults to ``"warning"`` unless overridden via
    ``LILA_ACCESS_LOG`` / ``LILA_LOG_LEVEL`` or explicit CLI flags.
    """
    dbg = is_debug() if debug is None else bool(debug)
    if access_log is None:
        use_access_log = True if dbg else ENV_CONFIG.get_bool("LILA_ACCESS_LOG", False)
    else:
        use_access_log = bool(access_log)
    raw_level = (log_level or str(ENV_CONFIG.get("LILA_LOG_LEVEL", "") or "")).strip().lower()
    if raw_level not in _CHOICES["LILA_LOG_LEVEL"]:
        raw_level = "info" if dbg else "warning"
    return use_access_log, raw_level


def worker_count(value: Any = None) -> int:
    """``WORKERS`` as a number; ``max`` or ``0`` picks one from the CPUs (up to 8)."""
    raw = str(ENV_CONFIG.get("WORKERS", 1) if value is None else value).strip().lower()
    if raw in ("max", "0"):
        return min((os.cpu_count() or 1) * 2 + 1, 8)
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def server_graceful_timeout(timeout: Optional[int] = None) -> int:
    """Resolve graceful shutdown timeout (seconds) for open SSE/WS streams."""
    if timeout is not None:
        return max(1, int(timeout))
    raw_env = os.environ.get("LILA_GRACEFUL_TIMEOUT")
    if raw_env is not None and str(raw_env).strip() != "":
        try:
            return max(1, int(str(raw_env).strip()))
        except (TypeError, ValueError):
            pass
    return max(1, ENV_CONFIG.get_int("LILA_GRACEFUL_TIMEOUT", 5))


class ConfigLoader:
    _data: dict = {}
    _loaded: bool = False

    @classmethod
    def load(cls, cache_dir: Optional[str] = None) -> dict:
        """Loads .env + framework defaults once and returns a typed dict."""
        if cls._loaded:
            return dict(cls._data)

        env_path = os.path.join(get_data_path(), ".env")
        if not os.path.exists(env_path):
            env_path = os.path.join(os.getcwd(), ".env")
        cls._load_dotenv_file(env_path)

        data = {}
        for key, type_name, default in FRAMEWORK_SCHEMA:
            raw = os.environ.get(key)
            if raw is None or raw == "":
                data[key] = default
            else:
                data[key] = _cast_value(raw, type_name)

        # SECRET_KEY is special: an empty value is unsafe. Generate a persistent one.
        data["SECRET_KEY"] = get_secret_key()

        cls._data = data
        cls._loaded = True
        cls._warn_insecure_config(data)
        try:
            errors, _ = validate_settings()
            for message in errors:
                print(f"[Lila config] ❌ {message}", file=sys.stderr)
        except Exception:
            pass
        return dict(cls._data)

    @classmethod
    def _warn_insecure_config(cls, data: dict) -> None:
        warnings = []
        if data.get("DEBUG") and str(data.get("APP_URL", "")).startswith("https://"):
            warnings.append("DEBUG=True with an HTTPS APP_URL. Disable DEBUG in production.")
        if data.get("CACHE_DRIVER") == "redis" and str(data.get("WORKERS", "1")) == "max":
            warnings.append("WORKERS=max with in-process state; ensure Redis is reachable for shared sessions/cache.")
        for message in warnings:
            try:
                print(f"[Lila] {message}", file=sys.stderr)
            except Exception:
                pass

    @classmethod
    def _load_dotenv_file(cls, filepath: str) -> None:
        if not os.path.exists(filepath):
            return
        try:
            from dotenv import load_dotenv
            load_dotenv(filepath, override=False)
        except ImportError:
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and k not in os.environ:
                            os.environ[k] = v
            except Exception:
                pass

    @classmethod
    def data(cls) -> dict:
        return dict(cls._data)

    @classmethod
    def reload(cls) -> dict:
        global _SECRET_CACHE
        cls._loaded = False
        cls._data = {}
        _SECRET_CACHE = None
        return cls.load()
