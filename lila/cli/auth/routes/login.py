from lila.core.routing import Router, EmailStr
from lila.core.responses import JSONResponse, RedirectResponse
from lila.core.request import Request
from lila.core.templates import render
from lila.core.session import Session
from lila.core.translate import Translate
from lila.core.oauth import OAuth
from lila.core.auth import PasswordHasher
from lila.core.cache import Cache
from lila.core.logger import Logger
from lila.core.security import get_client_ip
from lila.core.two_factor import TwoFactor
from app.models.user import User
from lila.core.middleware import session_active
from pydantic import BaseModel, Field
from app.connections import connection

try:
    from app.config import DEBUG
except ImportError:
    DEBUG = False


_TWO_FACTOR_COOKIE = "auth_2fa_pending"


class LoginModel(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=6, max_length=128)


class TwoFactorCodeModel(BaseModel):
    code: str = Field(..., min_length=6, max_length=32)


router = Router()

# Auto-mount OAuth routes (/auth/{provider} & /auth/{provider}/callback)
# view:register
OAuth.mount_routes(router, user_model=User, redirect_to="/dashboard", login_url="/login")
# /view
# view:!register
# There is no sign-up here: Google/GitHub/Discord only let existing users in.
OAuth.mount_routes(router, user_model=User, redirect_to="/dashboard", login_url="/login", allow_signup=False)
# /view


@router.get("/login")
@session_active
async def login_page(request: Request):
    return render(request=request, template="auth/login", csrf=True, title="sign_in")


@router.post("/login", model=LoginModel, csrf=True)
async def login(request: Request):
    from app.models.auth import LoginAttempt

    input_data = request.state.data
    email = str(input_data.email).strip().lower()
    client_ip = get_client_ip(request)

    # Per-IP throttle (shared across workers with CACHE_DRIVER=sqlite or redis).
    count = await Cache.incr_async(f"rl:login:{client_ip}", ttl=60)
    if count > 20:
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="Too many attempts", request=request)},
            status_code=429,
            headers={"Retry-After": "60"},
        )

    lock_seconds = await LoginAttempt.get_lock_seconds_async(email)
    if lock_seconds > 0:
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="Account temporarily locked", request=request)},
            status_code=429,
            headers={"Retry-After": str(lock_seconds)},
        )

    user = await User.get_by_email_async(email)
    password_ok = False
    if user is not None and user.password:
        password_ok = await PasswordHasher.verify_async(user.password, input_data.password)

    if not user or not password_ok:
        try:
            async with connection.transaction() as db:
                await LoginAttempt.record_attempt(db, email, client_ip, False)
        except Exception as exc:
            Logger.error(f"Could not record failed login attempt: {exc}", exception=exc)
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="Invalid email or password", request=request)},
            status_code=401,
        )

    if not user.active:
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="User is inactive", request=request)},
            status_code=403,
        )

    try:
        if PasswordHasher.needs_rehash(user.password):
            new_hash = await PasswordHasher.hash_async(input_data.password)
            await User.update_async(user.id, password=new_hash)
    except Exception:
        pass

    try:
        async with connection.transaction() as db:
            await LoginAttempt.record_attempt(db, email, client_ip, True)

        # If the user enabled Google Authenticator 2FA, challenge before issuing the auth session.
        if getattr(user, "totp_enabled", 0) and getattr(user, "totp_secret", None):
            response = JSONResponse(
                {
                    "success": True,
                    "requires_2fa": True,
                    "redirect": "/login/2fa",
                    "msg": Translate.t(key="Two-factor verification required", request=request),
                }
            )
            await Session.set_async(
                {"user_id": user.id, "email": user.email, "name": user.name},
                response,
                cookie_name=_TWO_FACTOR_COOKIE,
                max_age=300,
            )
            return response

        response = JSONResponse(
            {"success": True, "msg": Translate.t(key="Login successful", request=request)}
        )
        await Session.set_async(
            {"user_id": user.id, "email": user.email, "name": user.name, "totp_enabled": False},
            response,
            key="auth",
        )
        return response
    except Exception as exc:
        Logger.error(f"Login error: {exc}", exception=exc)
        return JSONResponse({"success": False, "msg": "Login unavailable"}, status_code=500)


@router.get("/login/2fa")
@session_active
async def login_2fa_page(request: Request):
    pending = await Session.get(request, cookie_name=_TWO_FACTOR_COOKIE, max_age=300)
    if not isinstance(pending, dict) or not pending.get("user_id"):
        return RedirectResponse("/login", status_code=303)
    return render(
        request=request,
        template="auth/two-factor",
        context={"email": pending.get("email", "")},
        csrf=True,
        title="two_factor_auth",
        robots="noindex",
    )


@router.post("/login/2fa", model=TwoFactorCodeModel, csrf=True)
async def verify_login_2fa(request: Request):
    client_ip = get_client_ip(request)
    count = await Cache.incr_async(f"rl:login-2fa:{client_ip}", ttl=60)
    if count > 15:
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="Too many attempts", request=request)},
            status_code=429,
            headers={"Retry-After": "60"},
        )

    pending = await Session.get(request, cookie_name=_TWO_FACTOR_COOKIE, max_age=300)
    if not isinstance(pending, dict) or not pending.get("user_id"):
        return JSONResponse(
            {
                "success": False,
                "redirect": "/login",
                "msg": Translate.t(key="Session expired, please sign in again", request=request),
            },
            status_code=401,
        )

    code = request.state.data.code.strip()
    user = await User.get_by_id_with_password_async(pending["user_id"])
    if not user or not getattr(user, "totp_enabled", 0) or not getattr(user, "totp_secret", None):
        return JSONResponse(
            {"success": False, "redirect": "/login", "msg": Translate.t(key="Invalid credentials", request=request)},
            status_code=401,
        )

    valid = await TwoFactor.verify_code_async(
        user.totp_secret, code, subject=f"user:{user.id}"
    )
    if not valid:
        valid = await TwoFactor.use_backup_code_async(user, code)

    if not valid:
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="Invalid authenticator or recovery code", request=request)},
            status_code=401,
        )

    response = JSONResponse(
        {
            "success": True,
            "redirect": "/dashboard",
            "msg": Translate.t(key="Login successful", request=request),
        }
    )
    await Session.delete_async(request, response, cookie_name=_TWO_FACTOR_COOKIE)
    await Session.set_async(
        {"user_id": user.id, "email": user.email, "name": user.name, "totp_enabled": True},
        response,
        key="auth",
    )
    return response


routes = router.get_routes()
