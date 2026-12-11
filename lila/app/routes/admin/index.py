from typing import Optional
from lila.core.routing import Router
from lila.core.admin import admin_routes
from app.models.user import User

router = Router()

def Admin(
    models: list,
    default_route: str = "admin",
    react: bool = False,
    require_2fa: Optional[bool] = None,
) -> Router:
    """
    Register Admin 2.0 routes for the given models (react=True: React panel).
    Google Authenticator 2FA is enabled by default via ADMIN_2FA=true (override with require_2fa=False).
    """
    return admin_routes(
        models=models,
        router=router,
        default_route=default_route,
        react=react,
        require_2fa=require_2fa,
    )

# Auto-register User model in Admin Panel
Admin(models=[User])

routes = router.get_routes()
