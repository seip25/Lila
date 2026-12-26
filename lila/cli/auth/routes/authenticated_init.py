# view:dashboard
from .dashboard import routes as _dashboard_routes
# /view
# view:profile
from .profile import routes as _profile_routes
# /view
import itertools

# English: All authenticated routes collected in a single list for easy import in main.py
# Español: Todas las rutas autenticadas recolectadas en una lista para importar fácilmente en main.py
routes = list(itertools.chain(
    # view:dashboard
    _dashboard_routes,
    # /view
    # view:profile
    _profile_routes,
    # /view
))
