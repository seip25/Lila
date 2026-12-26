"""Lila Framework Admin 2.0 Engine.

- Uses the project's database connection (not the global default DB).
- Creates the ``admins`` table through the normal model/migration flow.
- Built-in Google Authenticator (TOTP) 2FA enabled by default (``ADMIN_2FA=true``),
  with inline offline QR enrollment and single-use recovery backup codes.
- CSRF-protected logout (``POST {prefix}/logout``) and soft-delete restore.
- No SQL errors are exposed to the browser.
- Server-side sanitized JSON for the CRUD table (no script breakout/XSS).
- Coerces FormData/JSON payloads safely across SQLite and MySQL.
"""

import asyncio
import os
import glob
import datetime
from typing import List, Optional, Any

from sqlalchemy import Column, Integer, String, TIMESTAMP, func, select
from sqlalchemy.sql.sqltypes import (
    BigInteger, SmallInteger, Float, Numeric, Boolean, DateTime, Date
)
from sqlalchemy.exc import IntegrityError, StatementError
from starlette.requests import Request
from starlette.responses import RedirectResponse

from lila.core.responses import JSONResponse, orjson_dumps, orjson_loads
from lila.core.session import Session
from lila.core.templates import render
from lila.core.logger import Logger, DEFAULT_LOG_DIR, clear_logs
from lila.core.cache import Cache
from lila.core.auth import PasswordHasher
from lila.core.exporter import Exporter
from lila.core.middleware import admin_required
from lila.core.base_model import BaseModel
from lila.core.config import ENV_CONFIG
from lila.core.debug import get_system_metrics
from lila.core.security import get_client_ip
from lila.core.two_factor import TwoFactor

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    psutil = None
    HAS_PSUTIL = False


_ADMIN_TABLE_READY = False
_DUMMY_HASH: Optional[str] = None
_ADMIN_2FA_PENDING_COOKIE = "admin_2fa_pending"
_ADMIN_2FA_SETUP_COOKIE = "admin_2fa_reconfig"
# Key of the TOTP secret that is being enrolled: Session drops keys such as "secret". The person has
# it on screen at that moment, and the signed HttpOnly cookie lasts 10 minutes.
_PENDING_KEY = "setup_key"


def _get_dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = PasswordHasher.hash("lila-admin-dummy-timing-guard")
    return _DUMMY_HASH


class Admin(BaseModel):
    """Administrator account stored in the project database."""

    __tablename__ = "admins"
    _delete_logic = True
    _active_field = "active"
    __private_fields__ = ("password", "totp_secret", "totp_backup_codes")

    id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    username = Column(String(length=100), unique=True, nullable=False, index=True)
    password = Column(String(length=255), nullable=False)
    active = Column(Integer, nullable=False, default=1)
    totp_secret = Column(String(length=64), nullable=True)
    totp_enabled = Column(Integer, nullable=False, default=0)
    totp_backup_codes = Column(String(length=1024), nullable=True)
    created_at = Column(TIMESTAMP, nullable=False, server_default=func.now())

    @classmethod
    async def get_by_username_async(cls, username: str):
        conn = cls.get_connection()
        async with conn.transaction() as session:
            stmt = (
                select(cls)
                .where(func.lower(cls.username) == str(username).strip().lower(), cls.active == 1)
                .limit(1)
            )
            result = await session.execute(stmt)
            return result.scalars().first()

    @classmethod
    async def get_orm_by_id_async(cls, admin_id: int):
        conn = cls.get_connection()
        async with conn.transaction() as session:
            stmt = select(cls).where(cls.id == admin_id, cls.active == 1).limit(1)
            result = await session.execute(stmt)
            return result.scalars().first()


async def ensure_admin_table_async(connection=None) -> None:
    """Creates the admins table (and adds any missing 2FA columns) using the project DB."""
    global _ADMIN_TABLE_READY
    if _ADMIN_TABLE_READY:
        return
    conn = connection or Admin.get_connection()
    await conn.migrate_async(use_base=True, add_columns=True)
    _ADMIN_TABLE_READY = True


def pluralize(name: str) -> str:
    """Small English pluralizer used by the admin navigation."""
    lower = name.lower()
    if lower.endswith(("s", "x", "z", "ch", "sh")):
        return f"{lower}es"
    if lower.endswith("y") and len(lower) > 1 and lower[-2] not in "aeiou":
        return f"{lower[:-1]}ies"
    return f"{lower}s"


def get_admin_metrics() -> dict:
    """Returns real process/system metrics with unified keys and cache stats."""
    metrics = get_system_metrics()
    metrics["cache"] = Cache.stats()
    return metrics


def _admin_issuer() -> str:
    project = str(ENV_CONFIG.get("TITLE_PROJECT", "Lila") or "Lila").strip()
    return f"{project} Admin"


def render_admin_menu(
    models: Optional[list] = None,
    request: Optional[Request] = None,
    prefix: str = "/admin",
) -> str:
    """Renders the persistent Admin sidebar."""
    models = models or []
    base = "/" + prefix.strip("/")
    current_path = request.url.path if request else base

    def _link(path: str, label: str, icon: str) -> str:
        # Exact match, or a sub-page of a model ("/admin/users/3"), never a
        # prefix of another name ("/admin/user" must not match "/admin/users").
        active = current_path == path or (path != base and current_path.startswith(path + "/"))
        cls_name = (
            "flex items-center gap-2.5 px-3.5 py-2 rounded-xl text-sm font-semibold transition-all "
            + ("bg-lila-700 text-white dark:bg-lila-300 dark:text-[#140a24] shadow-sm" if active
               else "text-slate-600 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-slate-900 dark:hover:text-slate-100")
        )
        current = ' aria-current="page"' if active else ""
        return f'<a href="{path}" class="{cls_name}"{current}><span>{icon}</span> <span>{label}</span></a>'

    nav_links = [_link(base, "Dashboard", "📊")]
    if models:
        nav_links.append('<div class="text-[10px] font-bold uppercase tracking-wider text-slate-400 dark:text-slate-500 px-3 pt-4 pb-1">Data Models</div>')
        for model in models:
            name = model.__name__
            nav_links.append(_link(f"{base}/{pluralize(name)}", name, "📁"))

    nav_links.append('<div class="text-[10px] font-bold uppercase tracking-wider text-slate-400 dark:text-slate-500 px-3 pt-4 pb-1">System</div>')
    nav_links.append(
        f'<button type="button" data-action="{base}/logout" data-method="POST" '
        f'data-redirect="{base}/login" '
        f'class="w-full text-left flex items-center gap-2.5 px-3.5 py-2 rounded-xl text-sm font-semibold '
        f'text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/20 transition-all cursor-pointer">'
        f'<span>🚪</span> <span>Sign Out</span></button>'
    )
    return (
        # The templates wrap this in <aside id="admin-sidebar" data-persist="true">;
        # a nested element with the same id/persist flag confused the SPA swap.
        '<div class="admin-menu w-full md:w-64 flex-shrink-0 p-4 border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 min-h-screen flex flex-col justify-between">'
        '<div>'
        '<div class="flex items-center gap-3 px-3 py-3 mb-6 border-b border-slate-100 dark:border-slate-800">'
        '<img src="/img/lila-128.webp" alt="Lila" class="w-8 h-8 rounded-lg shadow-sm">'
        '<div><h4 class="font-extrabold text-slate-800 dark:text-slate-100 text-sm m-0">Lila Admin</h4>'
        '<span class="text-[10px] text-slate-400 font-bold uppercase tracking-wider">v2.0 · 2FA</span></div>'
        '</div>'
        f'<nav class="flex flex-col gap-1">{"".join(nav_links)}</nav>'
        '</div>'
        '</div>'
    )


def _collect_logs(limit_files: int = 5, max_lines: int = 120) -> List[dict]:
    log_dir = os.environ.get("LILA_LOG_DIR") or DEFAULT_LOG_DIR
    entries: List[dict] = []
    if not os.path.isdir(log_dir):
        return entries
    folders = sorted(glob.glob(os.path.join(log_dir, "*")), reverse=True)[:limit_files]
    for folder in folders:
        if not os.path.isdir(folder):
            continue
        for log_file in sorted(glob.glob(os.path.join(folder, "*.log")))[:4]:
            try:
                with open(log_file, "r", encoding="utf-8", errors="replace") as fh:
                    lines = fh.readlines()[-max_lines:]
                entries.append({
                    "date": os.path.basename(folder),
                    "file": os.path.basename(log_file),
                    "lines": [line.rstrip("\n") for line in lines],
                })
            except Exception:
                continue
    return entries


def _jsonable(items: List[dict]) -> Any:
    """Converts datetimes/Decimals to JSON-native values for Jinja's tojson."""
    try:
        return orjson_loads(orjson_dumps(items))
    except Exception:
        clean = []
        for item in items:
            clean.append({k: str(v) if not isinstance(v, (str, int, float, bool, type(None))) else v for k, v in item.items()})
        return clean


def _model_fields(model) -> List[str]:
    private = set(getattr(model, "__private_fields__", ()))
    return [col.name for col in model.__table__.columns if col.name not in private]


def _sanitize_record(model, record: dict) -> dict:
    """Never exposes password/hash/TOTP secret fields through the admin API."""
    private = set(getattr(model, "__private_fields__", ())) | {
        "password", "password_hash", "hashed_password", "totp_secret", "totp_backup_codes",
    }
    return {k: v for k, v in (record or {}).items() if k not in private}


def _coerce_payload_for_model(model_cls: Any, payload: dict, is_update: bool = False) -> dict:
    """Whitelists model columns and coerces common scalar types for SQLite/MySQL CRUD."""
    columns = {col.name: col for col in model_cls.__table__.columns}
    private = set(getattr(model_cls, "__private_fields__", ()))
    result: dict = {}

    for key, value in (payload or {}).items():
        if key in ("id", "created_at", "updated_at") or key not in columns:
            continue
        if key in private and key != "password":
            continue

        col = columns[key]
        col_type = col.type
        has_default = col.default is not None or col.server_default is not None
        is_nullable = bool(col.nullable)

        # Empty string handling (e.g. from FormData)
        if value == "":
            if key == "password":
                if is_update:
                    continue
                if has_default:
                    continue
                if is_nullable:
                    result[key] = None
                    continue
                result[key] = ""
                continue

            if has_default:
                if not is_update:
                    continue
                elif is_nullable:
                    result[key] = None
                    continue
                else:
                    continue
            elif is_nullable:
                result[key] = None
                continue
            else:
                result[key] = ""
                continue

        # Handle non-empty password
        if key == "password":
            val_str = str(value)
            if not (val_str.startswith("$argon2") or val_str.startswith("$scrypt$")):
                val_str = PasswordHasher.hash(val_str)
            result[key] = val_str
            continue

        # Type coercion
        if isinstance(col_type, (Integer, BigInteger, SmallInteger)):
            if isinstance(value, str):
                v_clean = value.strip().lower()
                if v_clean in ("true", "yes", "on"):
                    result[key] = 1
                elif v_clean in ("false", "no", "off"):
                    result[key] = 0
                else:
                    try:
                        result[key] = int(value)
                    except (ValueError, TypeError):
                        raise ValueError(f"Invalid integer value for column '{key}': {value}")
            elif isinstance(value, bool):
                result[key] = 1 if value else 0
            else:
                try:
                    result[key] = int(value)
                except (ValueError, TypeError):
                    raise ValueError(f"Invalid integer value for column '{key}': {value}")
        elif isinstance(col_type, (Float, Numeric)):
            try:
                result[key] = float(value)
            except (ValueError, TypeError):
                raise ValueError(f"Invalid float value for column '{key}': {value}")
        elif isinstance(col_type, Boolean):
            if isinstance(value, str):
                result[key] = value.strip().lower() in ("1", "true", "yes", "on")
            else:
                result[key] = bool(value)
        elif isinstance(col_type, (DateTime, TIMESTAMP)):
            if isinstance(value, str):
                try:
                    result[key] = datetime.datetime.fromisoformat(value)
                except Exception:
                    result[key] = value
            else:
                result[key] = value
        elif isinstance(col_type, Date):
            if isinstance(value, str):
                try:
                    result[key] = datetime.date.fromisoformat(value)
                except Exception:
                    result[key] = value
            else:
                result[key] = value
        else:
            result[key] = value

    return result


_coerce_payload = _coerce_payload_for_model


def _form_columns(model: Any) -> List[dict]:
    """Admin form schema: name, input_type, required, nullable, has_default."""
    private = set(getattr(model, "__private_fields__", ()))
    form_columns = []
    for col in model.__table__.columns:
        if col.name in ("id", "created_at", "updated_at"):
            continue
        if col.name in private and col.name != "password":
            continue

        col_type = col.type
        if col.name == "password":
            input_type = "password"
        elif col.name == "active":
            input_type = "active_select"
        elif isinstance(col_type, Boolean):
            input_type = "boolean_select"
        elif isinstance(col_type, (Integer, BigInteger, SmallInteger, Float, Numeric)):
            input_type = "number"
        elif isinstance(col_type, (DateTime, TIMESTAMP)):
            input_type = "datetime-local"
        elif isinstance(col_type, Date):
            input_type = "date"
        else:
            input_type = "text"

        has_default = col.default is not None or col.server_default is not None
        required = not col.nullable and not has_default

        form_columns.append({
            "name": col.name,
            "input_type": input_type,
            "required": required,
            "nullable": bool(col.nullable),
            "has_default": bool(has_default),
        })

    return form_columns


def _model_supports_soft_delete(model: Any) -> bool:
    if not getattr(model, "_delete_logic", False):
        return False
    active_field = getattr(model, "_active_field", "active")
    return active_field in model.__table__.columns


def admin_routes(
    models: list,
    router: Any,
    default_route: str = "admin",
    react: bool = False,
    require_2fa: Optional[bool] = None,
) -> Any:
    """Mounts Admin 2.0 routes on the given router.

    ``react=True`` renders the login, dashboard and model pages with React
    (``resources/react/pages/Admin/{Login,Panel}.tsx``, copied by
    ``lila admin --react``); the JSON API, sessions and CSRF are the same.

    ``require_2fa`` defaults to ``ENV_CONFIG.get_bool("ADMIN_2FA", True)`` so
    Google Authenticator 2FA is enforced by default on the admin panel.
    """
    from lila.core.react import react_render

    prefix = "/" + (str(default_route or "").strip("/") or "admin")
    router.openapi = False

    def _is_2fa_required() -> bool:
        if require_2fa is not None:
            return bool(require_2fa)
        return bool(ENV_CONFIG.get_bool("ADMIN_2FA", True))

    def _menu() -> List[dict]:
        return [{"name": m.__name__, "plural": pluralize(m.__name__)} for m in models]

    def _panel(request: Request, view: str, title: str, **props: Any):
        admin = getattr(request.state, "admin", None) or {}
        payload = {
            "prefix": prefix,
            "models": _menu(),
            "admin": {"username": admin.get("username", "") if isinstance(admin, dict) else ""},
            "view": view,
            **props,
        }
        return react_render(request, "Admin/Panel", payload, title=title, robots="noindex, nofollow")

    async def _load_admin_2fa_status(request: Request) -> dict:
        admin_sess = getattr(request.state, "admin", None) or {}
        admin_id = admin_sess.get("id") if isinstance(admin_sess, dict) else None
        enabled = False
        remaining = 0
        if admin_id:
            try:
                await ensure_admin_table_async()
                rec = await Admin.get_orm_by_id_async(admin_id)
                if rec:
                    enabled = bool(getattr(rec, "totp_enabled", 0) and getattr(rec, "totp_secret", None))
                    remaining = TwoFactor.count_backup_codes(getattr(rec, "totp_backup_codes", None))
            except Exception:
                pass
        return {
            "totp_enabled": enabled,
            "require_2fa": _is_2fa_required(),
            "backup_codes_remaining": remaining,
        }

    # ──────────────────────────────────────────────────────────────────────────
    # Authentication + Google Authenticator 2FA
    # ──────────────────────────────────────────────────────────────────────────
    @router.get(f"{prefix}/login")
    async def admin_login_view(request: Request):
        if react:
            return react_render(request, "Admin/Login", {"prefix": prefix}, title="Admin", robots="noindex, nofollow")
        return render(
            request,
            "admin/login",
            context={"admin_prefix": prefix, "require_2fa": _is_2fa_required()},
            csrf=True,
        )

    @router.post(f"{prefix}/login", csrf=True)
    async def admin_login_action(request: Request):
        client_ip = get_client_ip(request)
        rl_key = f"rl:admin-login:{client_ip}"
        attempts = await Cache.incr_async(rl_key, ttl=60)
        if attempts > 10:
            return JSONResponse(
                {"success": False, "message": "Too many attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"success": False, "message": "Invalid request"}, status_code=400)

        username = str((body or {}).get("username") or (body or {}).get("user") or "").strip()
        password = str((body or {}).get("password") or "")
        if not username or not password:
            return JSONResponse({"success": False, "message": "Invalid credentials"}, status_code=401)

        try:
            await ensure_admin_table_async()
            admin_record = await Admin.get_by_username_async(username)
            if admin_record is not None and admin_record.password:
                valid = await PasswordHasher.verify_async(admin_record.password, password)
            else:
                await PasswordHasher.verify_async(_get_dummy_hash(), password)
                valid = False
        except Exception as exc:
            Logger.error(f"[Lila Admin] Login failed: {exc}", exception=exc)
            return JSONResponse({"success": False, "message": "Admin login unavailable"}, status_code=503)

        if not valid:
            return JSONResponse({"success": False, "message": "Invalid credentials"}, status_code=401)

        # Transparently rehash legacy password hashes on login
        try:
            if PasswordHasher.needs_rehash(admin_record.password):
                new_hash = await PasswordHasher.hash_async(password)
                await Admin.update_async(admin_record.id, password=new_hash)
        except Exception:
            pass

        await Cache.delete_async(rl_key)

        has_2fa = bool(getattr(admin_record, "totp_enabled", 0) and getattr(admin_record, "totp_secret", None))
        enforce = _is_2fa_required()

        if has_2fa:
            response = JSONResponse({
                "success": True,
                "requires_2fa": True,
                "mode": "verify",
                "redirect": f"{prefix}/login/2fa",
            })
            await Session.set_async(
                {"id": admin_record.id, "username": admin_record.username, "mode": "verify"},
                response,
                cookie_name=_ADMIN_2FA_PENDING_COOKIE,
                max_age=300,
            )
            return response

        if enforce:
            secret = TwoFactor.generate_secret()
            uri = TwoFactor.get_otpauth_url(secret, admin_record.username, issuer=_admin_issuer())
            qr_svg = TwoFactor.generate_qr_svg(uri)
            response = JSONResponse({
                "success": True,
                "requires_2fa": True,
                "mode": "setup",
                "redirect": f"{prefix}/login/2fa",
                "qr_svg": qr_svg,
                "secret": secret,
                "otpauth_uri": uri,
            })
            await Session.set_async(
                {
                    "id": admin_record.id,
                    "username": admin_record.username,
                    "mode": "setup",
                    _PENDING_KEY: secret,
                },
                response,
                cookie_name=_ADMIN_2FA_PENDING_COOKIE,
                max_age=600,
            )
            return response

        response = JSONResponse({"success": True, "redirect": prefix})
        await Session.set_async(
            {"id": admin_record.id, "username": admin_record.username},
            response,
            cookie_name="admin_session",
            max_age=43200,
        )
        return response

    @router.get(f"{prefix}/login/2fa")
    async def admin_2fa_view(request: Request):
        pending = await Session.get(request, cookie_name=_ADMIN_2FA_PENDING_COOKIE, max_age=600)
        if not isinstance(pending, dict) or not pending.get("id"):
            return RedirectResponse(f"{prefix}/login", status_code=303)

        mode = pending.get("mode", "verify")
        secret = pending.get(_PENDING_KEY, "")
        qr_svg = ""
        if mode == "setup" and secret:
            uri = TwoFactor.get_otpauth_url(secret, pending.get("username", "admin"), issuer=_admin_issuer())
            qr_svg = TwoFactor.generate_qr_svg(uri)

        return render(
            request,
            "admin/two_factor",
            context={
                "admin_prefix": prefix,
                "mode": mode,
                "username": pending.get("username", "admin"),
                "secret": secret if mode == "setup" else "",
                "qr_svg": qr_svg,
            },
            csrf=True,
        )

    @router.post(f"{prefix}/login/2fa", csrf=True)
    async def admin_2fa_verify(request: Request):
        client_ip = get_client_ip(request)
        rl_key = f"rl:admin-2fa:{client_ip}"
        attempts = await Cache.incr_async(rl_key, ttl=60)
        if attempts > 12:
            return JSONResponse(
                {"success": False, "message": "Too many verification attempts. Try again later."},
                status_code=429,
                headers={"Retry-After": "60"},
            )

        pending = await Session.get(request, cookie_name=_ADMIN_2FA_PENDING_COOKIE, max_age=600)
        if not isinstance(pending, dict) or not pending.get("id"):
            return JSONResponse(
                {"success": False, "message": "2FA session expired. Please sign in again.", "redirect": f"{prefix}/login"},
                status_code=401,
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"success": False, "message": "Invalid request"}, status_code=400)

        code = str((body or {}).get("code") or "").strip()
        if not code:
            return JSONResponse({"success": False, "message": "Enter the 6-digit code from Google Authenticator."}, status_code=400)

        admin_id = pending["id"]
        mode = pending.get("mode", "verify")
        await ensure_admin_table_async()
        admin_record = await Admin.get_orm_by_id_async(admin_id)
        if not admin_record:
            return JSONResponse({"success": False, "message": "Administrator account unavailable."}, status_code=401)

        if mode == "setup":
            secret = str(pending.get(_PENDING_KEY) or "")
            if not secret or not await TwoFactor.verify_code_async(secret, code, subject=f"admin:{admin_id}"):
                return JSONResponse(
                    {"success": False, "message": "Invalid 6-digit code. Check Google Authenticator and try again."},
                    status_code=401,
                )
            backup_codes = TwoFactor.generate_backup_codes(8)
            hashed_backup = TwoFactor.hash_backup_codes(backup_codes)
            await Admin.update_async(
                admin_id,
                totp_secret=secret,
                totp_enabled=1,
                totp_backup_codes=hashed_backup,
            )
            await Cache.delete_async(rl_key)
            response = JSONResponse({
                "success": True,
                "redirect": prefix,
                "backup_codes": backup_codes,
                "message": "Google Authenticator enabled. Save your recovery codes now.",
            })
            await Session.delete_async(request, response, cookie_name=_ADMIN_2FA_PENDING_COOKIE)
            await Session.set_async(
                {"id": admin_record.id, "username": admin_record.username},
                response,
                cookie_name="admin_session",
                max_age=43200,
            )
            return response

        # mode == "verify"
        valid_totp = await TwoFactor.verify_code_async(
            admin_record.totp_secret or "",
            code,
            subject=f"admin:{admin_id}",
        )
        used_backup = False
        if not valid_totp:
            used_backup = await TwoFactor.use_backup_code_async(admin_record, code)
            if not used_backup:
                return JSONResponse(
                    {"success": False, "message": "Invalid authenticator or recovery code."},
                    status_code=401,
                )

        await Cache.delete_async(rl_key)
        response = JSONResponse({
            "success": True,
            "redirect": prefix,
            "used_backup_code": used_backup,
        })
        await Session.delete_async(request, response, cookie_name=_ADMIN_2FA_PENDING_COOKIE)
        await Session.set_async(
            {"id": admin_record.id, "username": admin_record.username},
            response,
            cookie_name="admin_session",
            max_age=43200,
        )
        return response

    @router.post(f"{prefix}/logout", csrf=True)
    async def admin_logout_action(request: Request):
        response = JSONResponse({"success": True, "redirect": f"{prefix}/login"})
        await Session.delete_async(request, response, cookie_name="admin_session")
        await Session.delete_async(request, response, cookie_name=_ADMIN_2FA_PENDING_COOKIE)
        await Session.delete_async(request, response, cookie_name=_ADMIN_2FA_SETUP_COOKIE)
        return response

    # ──────────────────────────────────────────────────────────────────────────
    # Admin Dashboard & 2FA Management
    # ──────────────────────────────────────────────────────────────────────────
    @router.get(prefix)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_dashboard_view(request: Request):
        metrics = get_admin_metrics()
        twofa_status = await _load_admin_2fa_status(request)
        if react:
            return _panel(
                request,
                "dashboard",
                "Admin",
                metrics=_jsonable([metrics])[0],
                logs=_collect_logs(),
                two_factor=twofa_status,
            )
        menu_html = render_admin_menu(models, request, prefix=prefix)
        context = {
            "metrics": metrics,
            "cache_stats": metrics.get("cache", {}),
            "menu": menu_html,
            "logs": _collect_logs(),
            "admin_prefix": prefix,
            "two_factor": twofa_status,
        }
        return render(request, "admin/dashboard", context=context, csrf=True)

    @router.get(f"{prefix}/2fa/status")
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_2fa_status(request: Request):
        return await _load_admin_2fa_status(request)

    @router.post(f"{prefix}/2fa/setup", csrf=True)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_2fa_setup_start(request: Request):
        admin_sess = getattr(request.state, "admin", None) or {}
        username = admin_sess.get("username", "admin")
        secret = TwoFactor.generate_secret()
        uri = TwoFactor.get_otpauth_url(secret, username, issuer=_admin_issuer())
        qr_svg = TwoFactor.generate_qr_svg(uri)
        response = JSONResponse({
            "success": True,
            "secret": secret,
            "otpauth_uri": uri,
            "qr_svg": qr_svg,
        })
        await Session.set_async(
            {"id": admin_sess.get("id"), _PENDING_KEY: secret},
            response,
            cookie_name=_ADMIN_2FA_SETUP_COOKIE,
            max_age=600,
        )
        return response

    @router.post(f"{prefix}/2fa/enable", csrf=True)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_2fa_enable(request: Request):
        admin_sess = getattr(request.state, "admin", None) or {}
        admin_id = admin_sess.get("id")
        pending = await Session.get(request, cookie_name=_ADMIN_2FA_SETUP_COOKIE, max_age=600)
        if not isinstance(pending, dict) or pending.get("id") != admin_id or not pending.get(_PENDING_KEY):
            return JSONResponse({"success": False, "message": "Setup session expired. Start 2FA setup again."}, status_code=400)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"success": False, "message": "Invalid JSON body"}, status_code=400)

        code = str((body or {}).get("code") or "").strip()
        secret = str(pending[_PENDING_KEY])
        if not await TwoFactor.verify_code_async(secret, code, subject=f"admin-setup:{admin_id}"):
            return JSONResponse({"success": False, "message": "Invalid 6-digit authenticator code."}, status_code=400)

        backup_codes = TwoFactor.generate_backup_codes(8)
        await ensure_admin_table_async()
        await Admin.update_async(
            admin_id,
            totp_secret=secret,
            totp_enabled=1,
            totp_backup_codes=TwoFactor.hash_backup_codes(backup_codes),
        )
        response = JSONResponse({
            "success": True,
            "message": "Google Authenticator 2FA is active.",
            "backup_codes": backup_codes,
        })
        await Session.delete_async(request, response, cookie_name=_ADMIN_2FA_SETUP_COOKIE)
        return response

    @router.post(f"{prefix}/2fa/backup-codes", csrf=True)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_2fa_regenerate_backup_codes(request: Request):
        admin_sess = getattr(request.state, "admin", None) or {}
        admin_id = admin_sess.get("id")
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"success": False, "message": "Invalid JSON body"}, status_code=400)
        code = str((body or {}).get("code") or "").strip()
        await ensure_admin_table_async()
        rec = await Admin.get_orm_by_id_async(admin_id)
        if not rec or not rec.totp_enabled or not rec.totp_secret:
            return JSONResponse({"success": False, "message": "2FA is not enabled on this account."}, status_code=400)
        if not await TwoFactor.verify_code_async(rec.totp_secret, code, subject=f"admin-regen:{admin_id}"):
            return JSONResponse({"success": False, "message": "Invalid 6-digit authenticator code."}, status_code=401)
        backup_codes = TwoFactor.generate_backup_codes(8)
        await Admin.update_async(admin_id, totp_backup_codes=TwoFactor.hash_backup_codes(backup_codes))
        return {"success": True, "backup_codes": backup_codes, "message": "Recovery codes regenerated."}

    @router.post(f"{prefix}/2fa/disable", csrf=True)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_2fa_disable(request: Request):
        if _is_2fa_required():
            return JSONResponse(
                {"success": False, "message": "Admin 2FA is enforced by server policy (ADMIN_2FA=true)."},
                status_code=403,
            )
        admin_sess = getattr(request.state, "admin", None) or {}
        admin_id = admin_sess.get("id")
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"success": False, "message": "Invalid JSON body"}, status_code=400)
        code = str((body or {}).get("code") or "").strip()
        await ensure_admin_table_async()
        rec = await Admin.get_orm_by_id_async(admin_id)
        if not rec or not rec.totp_secret:
            return JSONResponse({"success": False, "message": "2FA is not enabled."}, status_code=400)
        if not await TwoFactor.verify_code_async(rec.totp_secret, code, subject=f"admin-disable:{admin_id}"):
            return JSONResponse({"success": False, "message": "Invalid 6-digit authenticator code."}, status_code=401)
        await Admin.update_async(admin_id, totp_secret=None, totp_enabled=0, totp_backup_codes=None)
        return {"success": True, "message": "Admin 2FA disabled."}

    @router.post(f"{prefix}/cache/clear", csrf=True)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_clear_cache(request: Request):
        await Cache.clear_async(include_sessions=False)
        return {"success": True, "message": "Cache cleared (sessions preserved)."}

    @router.delete(f"{prefix}/logs", csrf=True)
    @admin_required(redirect_to=f"{prefix}/login")
    async def admin_delete_logs(request: Request):
        deleted = await asyncio.to_thread(clear_logs)
        return {"success": True, "message": f"Cleared {deleted} log directories."}

    # ──────────────────────────────────────────────────────────────────────────
    # Dynamic model CRUD (with soft-delete trash view & restore)
    # ──────────────────────────────────────────────────────────────────────────
    def _mount_model_crud(current_model: Any):
        current_name = current_model.__name__
        current_plural = pluralize(current_name)
        private = set(getattr(current_model, "__private_fields__", ()))
        supports_soft_delete = _model_supports_soft_delete(current_model)
        active_field = getattr(current_model, "_active_field", "active")

        @router.get(f"{prefix}/{current_plural}")
        @admin_required(redirect_to=f"{prefix}/login")
        async def model_view(request: Request):
            if react:
                headers = [col.name for col in current_model.__table__.columns
                           if col.name not in private and col.name != "password"]
                return _panel(request, "model", f"{current_name} · Admin", model={
                    "name": current_name,
                    "plural": current_plural,
                    "api": f"{prefix}/api/{current_plural}",
                    "headers": headers,
                    "fields": _form_columns(current_model),
                    "soft_delete": supports_soft_delete,
                })
            raw_items = await current_model.get_all_async(limit=500)
            items = [_sanitize_record(current_model, item) for item in raw_items]
            headers = [
                col.name for col in current_model.__table__.columns
                if col.name not in private and col.name != "password"
            ]

            form_columns = _form_columns(current_model)

            context = {
                "model_name": current_name,
                "model_plural": current_plural,
                "headers": headers,
                "form_columns": form_columns,
                "items_json": _jsonable(items),
                "menu": render_admin_menu(models, request, prefix=prefix),
                "admin_prefix": prefix,
                "soft_delete": supports_soft_delete,
            }
            return render(request, "admin/model_table", context=context, csrf=True)

        @router.get(f"{prefix}/api/{current_plural}")
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_list(
            request: Request,
            page: Optional[int] = None,
            per_page: int = 20,
            search: Optional[str] = None,
            sort: Optional[str] = None,
            order: str = "asc",
            show_deleted: bool = False,
        ):
            """Without ``page``: up to 1000 rows (v2.0 behaviour). With ``page``:
            ``{items, total, pages...}`` plus ``search``/``sort``/``order``."""
            extra_filters = {}
            if show_deleted and supports_soft_delete:
                extra_filters[active_field] = 0

            if page is None:
                raw_items = await current_model.get_all_async(limit=1000, **extra_filters)
                return [_sanitize_record(current_model, item) for item in raw_items]
            readable = {c.name for c in current_model.__table__.columns if c.name not in private and c.name != "password"}
            if sort is not None and sort not in readable:
                return JSONResponse({"success": False, "errors": [{"sort": "Unknown column"}]}, status_code=422)
            result = await current_model.paginate_async(
                page=page, per_page=per_page, max_per_page=200, order_by=sort,
                desc=str(order).lower() == "desc", search=(search or "")[:200] or None,
                **extra_filters,
            )
            result["items"] = [_sanitize_record(current_model, item) for item in result["items"]]
            return result

        @router.get(f"{prefix}/api/{current_plural}/{{id:int}}")
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_get(request: Request, id: int):
            rec = await current_model.get_by_id_async(id, include_deleted=supports_soft_delete)
            if not rec:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return _sanitize_record(current_model, rec)

        @router.post(f"{prefix}/api/{current_plural}", csrf=True)
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_create(request: Request):
            try:
                data = await request.json()
            except Exception:
                return JSONResponse({"success": False, "message": "Invalid JSON body"}, status_code=400)
            try:
                payload = await asyncio.to_thread(_coerce_payload_for_model, current_model, data, False)
                created = await current_model.insert_async(**payload)
            except (IntegrityError, StatementError, ValueError, Exception) as exc:
                Logger.error(f"[Lila Admin] Create failed for {current_name}: {exc}", exception=exc)
                msg = (
                    "Database integrity error (duplicate or constraint violation)."
                    if isinstance(exc, IntegrityError)
                    else ("Invalid value provided." if isinstance(exc, ValueError) else "Failed to create record.")
                )
                return JSONResponse({"success": False, "message": msg}, status_code=400)
            return JSONResponse({"success": True, "data": _sanitize_record(current_model, created)}, status_code=201)

        @router.put(f"{prefix}/api/{current_plural}/{{id:int}}", csrf=True)
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_update(request: Request, id: int):
            try:
                data = await request.json()
            except Exception:
                return JSONResponse({"success": False, "message": "Invalid JSON body"}, status_code=400)
            try:
                payload = await asyncio.to_thread(_coerce_payload_for_model, current_model, data, True)
                if not payload:
                    return JSONResponse({"success": False, "message": "No editable fields provided"}, status_code=400)
                ok = await current_model.update_async(id, **payload)
            except (IntegrityError, StatementError, ValueError, Exception) as exc:
                Logger.error(f"[Lila Admin] Update failed for {current_name} #{id}: {exc}", exception=exc)
                msg = (
                    "Database integrity error (duplicate or constraint violation)."
                    if isinstance(exc, IntegrityError)
                    else ("Invalid value provided." if isinstance(exc, ValueError) else "Failed to update record.")
                )
                return JSONResponse({"success": False, "message": msg}, status_code=400)
            if not ok:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return {"success": True, "id": id}

        @router.delete(f"{prefix}/api/{current_plural}/{{id:int}}", csrf=True)
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_delete(request: Request, id: int):
            ok = await current_model.delete_async(id)
            if not ok:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return {"success": True, "deleted": True}

        @router.post(f"{prefix}/api/{current_plural}/{{id:int}}/restore", csrf=True)
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_restore(request: Request, id: int):
            if not supports_soft_delete:
                return JSONResponse({"success": False, "message": "Soft-delete is not enabled on this model."}, status_code=400)
            ok = await current_model.update_async(id, **{active_field: 1})
            if not ok:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return {"success": True, "restored": True, "id": id}

        @router.get(f"{prefix}/api/{current_plural}/export")
        @admin_required(redirect_to=f"{prefix}/login")
        async def api_export(request: Request):
            limit = 10000
            raw_items = await current_model.get_all_async(limit=limit)
            items = [_sanitize_record(current_model, item) for item in raw_items]
            response = Exporter.to_csv_response(items, filename=f"{current_plural}.csv")
            try:
                total = await current_model.count_async()
                if total > limit:
                    response.headers["X-Lila-Truncated"] = "true"
                    response.headers["X-Lila-Total-Rows"] = str(total)
            except Exception:
                pass
            return response

    for model in models:
        _mount_model_crud(model)

    return router
