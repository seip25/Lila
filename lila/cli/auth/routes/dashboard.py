from lila.core.routing import Router
from lila.core.request import Request
from lila.core.templates import render
from lila.core.session import Session
from lila.core.middleware import login_required
# view:profile
from lila.core.two_factor import TwoFactor
from app.models.user import User
# /view

router = Router(middlewares=[login_required])


@router.get("/dashboard")
async def dashboard_page(request: Request):
    session_data = await Session.get(request, "auth")
    # view:profile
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
    # /view
    # view:!profile
    context = {"user": session_data}
    # /view
    return render(request=request, template="authenticated/dashboard", context=context, title="dashboard", robots="noindex")


routes = router.get_routes()
