from app.config import DEBUG
from app.routes.web.index import router as web_router
from app.routes.api.index import router as api_router
from app.routes.api.example import router as example_api_router
from lila.core.app import App

# lila:imports
# api_marker
# auth_marker
# admin_marker

app = App(
    routes=[web_router, api_router, example_api_router],
    debug=DEBUG,
    security=True,       # Security headers and traversal shield
    rate_limit=300,      # 300 req/min per IP (None to disable)
    logging=False,       # True to log requests in app/logs/
    cors=True,           # Enable CORS
    gzip=True,           # Compress HTML/JSON/JS responses
    openapi=True,        # Mount /openapi.json and Swagger UI at /docs
    debug_html=DEBUG,    # Mount /debug dashboard in debug mode
    csp=True,            # Content-Security-Policy with nonces: <script{{ nonce_attr }}>
)
# lila:includes:start
# lila:includes:end


if __name__ == "__main__":
    app.run()  # HOST, PORT, WORKERS and DEBUG from .env
