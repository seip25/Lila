from lila.core.routing import Router
from lila.core.responses import JSONResponse
from lila.core.request import Request
from lila.core.templates import render
from lila.core.session import Session
from lila.core.translate import Translate
from lila.core.auth import PasswordHasher
from lila.core.config import ENV_CONFIG
from lila.core.middleware import login_required
from lila.core.logger import Logger
from lila.core.two_factor import TwoFactor
from app.models.user import User
from pydantic import BaseModel, Field

router = Router(middlewares=[login_required])

_SETUP_2FA_COOKIE = "auth_2fa_setup"
_PENDING_KEY = "setup_key"  # Session drops keys such as "secret"


class UpdateProfileModel(BaseModel):
    name: str = Field(..., min_length=2, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)  # current password
    password_2: str | None = Field(default=None, min_length=8, max_length=128)


class DeleteAccountModel(BaseModel):
    password: str = Field(..., min_length=1, max_length=128)


class EnableTwoFactorModel(BaseModel):
    code: str = Field(..., min_length=6, max_length=16)


class ManageTwoFactorModel(BaseModel):
    password: str = Field(..., min_length=1, max_length=128)
    code: str = Field(..., min_length=6, max_length=32)


def _issuer_name() -> str:
    return str(ENV_CONFIG.get("TITLE_PROJECT", "LilaApp") or "LilaApp").strip()


@router.get("/profile")
async def profile_page(request: Request):
    session_data = await Session.get(request, "auth")
    two_factor = {"enabled": False, "backup_codes_remaining": 0}
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if user_id:
        user = await User.get_by_id_with_password_async(user_id)
        if user:
            two_factor = {
                "enabled": bool(getattr(user, "totp_enabled", 0) and getattr(user, "totp_secret", None)),
                "backup_codes_remaining": TwoFactor.count_backup_codes(getattr(user, "totp_backup_codes", None)),
            }
    context = {"user": session_data, "two_factor": two_factor}
    return render(request=request, template="authenticated/profile", context=context, csrf=True, title="profile", robots="noindex")


@router.post("/profile", model=UpdateProfileModel, csrf=True)
async def update_profile(request: Request):
    input_data = request.state.data
    session_data = await Session.get(request, "auth")
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if not user_id:
        return JSONResponse({"success": False, "msg": Translate.t(key="Authentication required", request=request)}, status_code=401)

    user = await User.get_by_id_with_password_async(user_id)
    if not user:
        return JSONResponse({"success": False, "msg": Translate.t(key="Error updating profile", request=request)}, status_code=404)

    if not await PasswordHasher.verify_async(user.password or "", input_data.password):
        return JSONResponse({"success": False, "msg": Translate.t(key="Incorrect password", request=request)}, status_code=403)

    try:
        name = input_data.name.strip()
        if input_data.password_2:
            new_hash = await PasswordHasher.hash_async(input_data.password_2)
            await User.update_async(user_id, name=name, password=new_hash)
        else:
            await User.update_async(user_id, name=name)

        response = JSONResponse(
            {"success": True, "msg": Translate.t(key="Profile updated successfully", request=request)}
        )
        await Session.set_async(
            {
                "user_id": user.id,
                "email": user.email,
                "name": name,
                "totp_enabled": bool(getattr(user, "totp_enabled", 0)),
            },
            response,
            key="auth",
        )
        return response
    except Exception as exc:
        Logger.error(f"Profile update error: {exc}", exception=exc)
        return JSONResponse({"success": False, "msg": "Profile update unavailable"}, status_code=500)


# ──────────────────────────────────────────────────────────────────────────────
# Google Authenticator (TOTP) 2FA Management
# ──────────────────────────────────────────────────────────────────────────────
@router.post("/profile/2fa/setup", csrf=True)
async def setup_2fa(request: Request):
    session_data = await Session.get(request, "auth")
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if not user_id:
        return JSONResponse({"success": False, "msg": Translate.t(key="Authentication required", request=request)}, status_code=401)

    secret = TwoFactor.generate_secret()
    email = session_data.get("email") or f"user-{user_id}"
    uri = TwoFactor.get_otpauth_url(secret, email, issuer=_issuer_name())
    qr_svg = TwoFactor.generate_qr_svg(uri)

    response = JSONResponse({
        "success": True,
        "secret": secret,
        "otpauth_uri": uri,
        "qr_svg": qr_svg,
    })
    await Session.set_async(
        {"user_id": user_id, _PENDING_KEY: secret},
        response,
        cookie_name=_SETUP_2FA_COOKIE,
        max_age=600,
    )
    return response


@router.post("/profile/2fa/enable", model=EnableTwoFactorModel, csrf=True)
async def enable_2fa(request: Request):
    session_data = await Session.get(request, "auth")
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if not user_id:
        return JSONResponse({"success": False, "msg": Translate.t(key="Authentication required", request=request)}, status_code=401)

    pending = await Session.get(request, cookie_name=_SETUP_2FA_COOKIE, max_age=600)
    if not isinstance(pending, dict) or pending.get("user_id") != user_id or not pending.get(_PENDING_KEY):
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="2FA setup session expired. Start setup again.", request=request)},
            status_code=400,
        )

    code = request.state.data.code.strip()
    secret = str(pending[_PENDING_KEY])
    if not await TwoFactor.verify_code_async(secret, code, subject=f"user-setup:{user_id}"):
        return JSONResponse(
            {"success": False, "msg": Translate.t(key="Invalid 6-digit code from Google Authenticator", request=request)},
            status_code=400,
        )

    backup_codes = TwoFactor.generate_backup_codes(8)
    await User.update_async(
        user_id,
        totp_secret=secret,
        totp_enabled=1,
        totp_backup_codes=TwoFactor.hash_backup_codes(backup_codes),
    )

    response = JSONResponse({
        "success": True,
        "backup_codes": backup_codes,
        "msg": Translate.t(key="Two-factor authentication enabled", request=request),
    })
    await Session.delete_async(request, response, cookie_name=_SETUP_2FA_COOKIE)
    await Session.set_async(
        {
            "user_id": user_id,
            "email": session_data.get("email"),
            "name": session_data.get("name"),
            "totp_enabled": True,
        },
        response,
        key="auth",
    )
    return response


@router.post("/profile/2fa/backup-codes", model=ManageTwoFactorModel, csrf=True)
async def regenerate_backup_codes(request: Request):
    input_data = request.state.data
    session_data = await Session.get(request, "auth")
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if not user_id:
        return JSONResponse({"success": False, "msg": Translate.t(key="Authentication required", request=request)}, status_code=401)

    user = await User.get_by_id_with_password_async(user_id)
    if not user or not getattr(user, "totp_enabled", 0) or not getattr(user, "totp_secret", None):
        return JSONResponse({"success": False, "msg": Translate.t(key="2FA is not enabled", request=request)}, status_code=400)

    if not await PasswordHasher.verify_async(user.password or "", input_data.password):
        return JSONResponse({"success": False, "msg": Translate.t(key="Incorrect password", request=request)}, status_code=403)

    if not await TwoFactor.verify_code_async(user.totp_secret, input_data.code, subject=f"user-regen:{user_id}"):
        return JSONResponse({"success": False, "msg": Translate.t(key="Invalid 6-digit code", request=request)}, status_code=401)

    backup_codes = TwoFactor.generate_backup_codes(8)
    await User.update_async(user_id, totp_backup_codes=TwoFactor.hash_backup_codes(backup_codes))
    return JSONResponse({
        "success": True,
        "backup_codes": backup_codes,
        "msg": Translate.t(key="Recovery codes regenerated", request=request),
    })


@router.post("/profile/2fa/disable", model=ManageTwoFactorModel, csrf=True)
async def disable_2fa(request: Request):
    input_data = request.state.data
    session_data = await Session.get(request, "auth")
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if not user_id:
        return JSONResponse({"success": False, "msg": Translate.t(key="Authentication required", request=request)}, status_code=401)

    user = await User.get_by_id_with_password_async(user_id)
    if not user or not getattr(user, "totp_enabled", 0) or not getattr(user, "totp_secret", None):
        return JSONResponse({"success": False, "msg": Translate.t(key="2FA is not enabled", request=request)}, status_code=400)

    if not await PasswordHasher.verify_async(user.password or "", input_data.password):
        return JSONResponse({"success": False, "msg": Translate.t(key="Incorrect password", request=request)}, status_code=403)

    valid = await TwoFactor.verify_code_async(user.totp_secret, input_data.code, subject=f"user-disable:{user_id}")
    if not valid:
        ok_backup, _ = TwoFactor.verify_backup_code(input_data.code, getattr(user, "totp_backup_codes", None))
        valid = ok_backup
    if not valid:
        return JSONResponse({"success": False, "msg": Translate.t(key="Invalid authenticator or recovery code", request=request)}, status_code=401)

    await User.update_async(user_id, totp_secret=None, totp_enabled=0, totp_backup_codes=None)
    response = JSONResponse({
        "success": True,
        "msg": Translate.t(key="Two-factor authentication disabled", request=request),
    })
    await Session.set_async(
        {
            "user_id": user.id,
            "email": user.email,
            "name": user.name,
            "totp_enabled": False,
        },
        response,
        key="auth",
    )
    return response


@router.post("/delete-account", model=DeleteAccountModel, csrf=True)
async def delete_account(request: Request):
    input_data = request.state.data
    session_data = await Session.get(request, "auth")
    user_id = session_data.get("user_id") if isinstance(session_data, dict) else None
    if not user_id:
        return JSONResponse({"success": False, "msg": Translate.t(key="Authentication required", request=request)}, status_code=401)

    user = await User.get_by_id_with_password_async(user_id)
    if not user:
        return JSONResponse({"success": False, "msg": Translate.t(key="Error deleting account", request=request)}, status_code=404)

    if not await PasswordHasher.verify_async(user.password or "", input_data.password):
        return JSONResponse({"success": False, "msg": Translate.t(key="Incorrect password", request=request)}, status_code=403)

    try:
        await User.delete_async(user_id)
        response = JSONResponse(
            {"success": True, "msg": Translate.t(key="Account deleted successfully", request=request)}
        )
        await Session.delete_async(request, response, key="auth")
        return response
    except Exception as exc:
        Logger.error(f"Delete-account error: {exc}", exception=exc)
        return JSONResponse({"success": False, "msg": "Account deletion unavailable"}, status_code=500)


routes = router.get_routes()
