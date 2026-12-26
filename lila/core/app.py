"""Lila Framework v2.0.x Core Application.

Ultra-lightweight Starlette wrapper with:
- Pure ASGI optional middlewares (RateLimit, Logging, SecurityHeaders, CORS, GZip)
- Live-Reload SSE endpoint (``/_lila/dev-reload``)
- Dynamic OpenAPI 3.0 & Swagger documentation
- Automatic Router unpacking and static files mounting
- Root routes for ``/favicon.ico``, ``/sitemap.xml`` and ``/robots.txt``
"""

import os
import sys
import uuid
import hashlib
import asyncio
import logging as py_logging
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Optional, List, Dict, Any, Union, Callable

from sqlalchemy.exc import IntegrityError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.routing import Route, Mount, WebSocketRoute, BaseRoute
from starlette.staticfiles import StaticFiles  # noqa: F401 (re-export)
from lila.core.static import LilaStaticFiles, bundled_js_response
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

from lila.core.config import (
    ENV_CONFIG,
    ConfigLoader,
    get_base_path,
    get_data_path,
    is_debug,
    server_logging_options,
)
from lila.core.errors import error_message, error_payload
from lila.core.routing import Router
from lila.core.responses import JSONResponse, HTMLResponse, StreamingResponse, FileResponse, Response
from lila.core.middleware import (
    PureASGISecurityHeadersMiddleware,
    PureASGIRateLimitMiddleware,
    PureASGILoggingMiddleware,
    PureASGIStaticCacheMiddleware,
    PureASGICSRFMiddleware,
    PureASGIGZipMiddleware,
    PureASGIETagMiddleware,
    PureASGIDesktopGuardMiddleware,
)
from lila.core.debug import PureASGIDebugMiddleware, DebugStore


BOOT_ID = uuid.uuid4().hex


# Optional services (scheduler, SQLite task queue...) register a startup and a
# shutdown hook here when they are imported; the App runs them in its lifespan.
_STARTUP_HOOKS: list = []
_SHUTDOWN_HOOKS: list = []


def register_lifecycle(startup=None, shutdown=None) -> None:
    if startup is not None and startup not in _STARTUP_HOOKS:
        _STARTUP_HOOKS.append(startup)
    if shutdown is not None and shutdown not in _SHUTDOWN_HOOKS:
        _SHUTDOWN_HOOKS.append(shutdown)


def _package_public_dir() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "public"))


_DEV_WATCH_EXTENSIONS = frozenset({
    ".jinja", ".html", ".css", ".js", ".json", ".svg",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2", ".ttf",
})
_DEV_WATCH_SKIP_DIRS = frozenset({"__pycache__", "uploads", "node_modules", ".git", "app/cache"})


def _dev_watch_signature() -> str:
    """Cheap mtime+size fingerprint of edit-able dev assets (templates/static/locales)."""
    roots = [
        get_base_path("resources", "html"),
        get_base_path("public"),
        get_base_path("app", "locales"),
    ]
    parts = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                name for name in dirnames
                if name not in _DEV_WATCH_SKIP_DIRS
                and os.path.join(dirpath, name) not in (
                    os.path.join(get_base_path("public"), "uploads"),
                    os.path.join(get_base_path("app"), "cache"),
                )
            ]
            for filename in filenames:
                ext = os.path.splitext(filename)[1].lower()
                if ext not in _DEV_WATCH_EXTENSIONS:
                    continue
                path = os.path.join(dirpath, filename)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                parts.append(f"{path}:{stat.st_mtime_ns}:{stat.st_size}")
    parts.sort()
    return hashlib.sha256("\n".join(parts).encode("utf-8", "ignore")).hexdigest()


def _openapi_path(path: str) -> str:
    """Convert Starlette ``{id:int}`` segments to OpenAPI ``{id}``."""
    openapi_path = ""
    for segment in path.split("/"):
        if segment.startswith("{") and segment.endswith("}"):
            param_name = segment[1:-1].split(":")[0]
            openapi_path += f"/{{{param_name}}}"
        else:
            openapi_path += f"/{segment}" if segment else ""
    return openapi_path or "/"


def _configure_server_logging(debug: bool) -> None:
    """Silence Uvicorn's terminal INFO/access logs when ``DEBUG=False``.

    This guarantees quiet production output even when an existing project runs
    ``uvicorn.run("main:app", ...)`` or ``uvicorn main:app`` without passing
    ``access_log=False`` / ``log_level="warning"`` explicitly.
    """
    if debug:
        return
    use_access_log, level_name = server_logging_options(debug=False)
    level = getattr(py_logging, level_name.upper(), py_logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.asgi"):
        py_logging.getLogger(name).setLevel(level)
    access_logger = py_logging.getLogger("uvicorn.access")
    if not use_access_log:
        access_logger.handlers.clear()
        access_logger.propagate = False
        access_logger.setLevel(level)
    else:
        access_logger.setLevel(level)


class App(Starlette):
    def __init__(
        self,
        routes: Optional[List[Any]] = None,
        debug: Optional[bool] = None,
        rate_limit: Optional[Union[int, dict]] = None,
        logging: bool = False,
        security: bool = False,
        cors: Optional[Union[bool, dict]] = None,
        gzip: Optional[Union[bool, dict]] = None,
        csrf: bool = False,
        openapi: bool = True,
        public_dir: Optional[str] = None,
        on_startup: Optional[List[Any]] = None,
        on_shutdown: Optional[List[Any]] = None,
        lifespan: Optional[Callable] = None,
        debug_html: bool = False,
        middleware: Optional[List[Any]] = None,
        etag: bool = True,
        health: bool = True,
        metrics: bool = False,
        csp: Any = False,
        telemetry: Optional[bool] = None,
        desktop_reports: Any = False,
    ):
        # Ensure .env is loaded even when users import App directly (not app.config).
        ConfigLoader.load()
        self._is_debug = debug if debug is not None else is_debug()
        _configure_server_logging(self._is_debug)
        self._routers: List[Router] = []
        self._raw_routes: List[BaseRoute] = []
        self._openapi_extra: List[dict] = []
        self._project_public = public_dir or get_base_path("public")
        self._package_public = _package_public_dir()
        self._csrf = bool(csrf)

        # 1. Unpack initial routes
        if routes:
            for item in routes:
                self._register_route_item(item)

        if desktop_reports:
            from lila.core.desktop_reports import create_reports_router

            self._register_route_item(create_reports_router(desktop_reports))

        # 2. Static assets (project first, bundled package as fallback).
        static_path = self._project_public if os.path.isdir(self._project_public) else self._package_public
        if os.path.isdir(static_path):
            self._raw_routes.append(
                Mount("/public", app=LilaStaticFiles(directory=static_path), name="public")
            )

            # Always use the bundled client so projects generated by older Lila
            # versions receive client fixes (and the dev-reload marker/SSE logic).
            # Same for the WebSocket client: scaffolded copies in public/js
            # would otherwise never receive fixes after `pip install -U`.
            for bundled in ("lila-client.js", "ws.js"):
                if os.path.isfile(os.path.join(_package_public_dir(), "js", bundled)):
                    self._raw_routes.append(
                        Route(f"/js/{bundled}", endpoint=self._client_js_endpoint, methods=["GET"])
                    )

            for sub in ("js", "img", "swagger"):
                candidates = [
                    os.path.join(self._project_public, sub),
                    os.path.join(self._package_public, sub),
                ]
                for sub_dir in candidates:
                    if os.path.isdir(sub_dir):
                        self._raw_routes.append(
                            Mount(f"/{sub}", app=LilaStaticFiles(directory=sub_dir), name=f"public_{sub}")
                        )
                        break

            # ``public("css/lila.css")`` and friends resolve to ``/<dir>/...``:
            # serve every other top-level public/ directory there too (the
            # compiled Tailwind CSS used to 404 in production). ``css`` and
            # ``build`` are mounted even before they exist (lila css/react build).
            if os.path.isdir(self._project_public):
                extra = {"css", "build", "fonts"}
                try:
                    extra.update(
                        name for name in os.listdir(self._project_public)
                        if os.path.isdir(os.path.join(self._project_public, name)) and not name.startswith(".")
                    )
                except OSError:
                    pass
                for sub in sorted(extra - {"js", "img", "swagger", "uploads"}):
                    fallback = Mount(
                        f"/{sub}",
                        app=LilaStaticFiles(directory=os.path.join(self._project_public, sub), check_dir=False),
                        name=f"public_{sub}",
                    )
                    # Matched after every application route (never shadows /admin...).
                    fallback.lila_fallback = True
                    self._raw_routes.append(fallback)

        # 3. Uploads (project public/uploads by default, writable app-data in
        # a frozen desktop build). Do not create a bare "public" directory in
        # arbitrary working directories; the upload helper creates the
        # destination on demand and StaticFiles picks it up.
        if getattr(sys, "frozen", False):
            uploads_dir = get_data_path("uploads")
        else:
            uploads_dir = os.path.join(self._project_public, "uploads")
        if getattr(sys, "frozen", False) or os.path.isdir(self._project_public):
            try:
                os.makedirs(uploads_dir, exist_ok=True)
            except Exception:
                pass
        self._raw_routes.append(
            Mount(
                "/uploads",
                app=LilaStaticFiles(directory=uploads_dir, check_dir=False),
                name="uploads",
            )
        )

        # 4. Root SEO/favicon files.
        self._raw_routes.append(Route("/favicon.ico", endpoint=self._favicon_endpoint, methods=["GET"]))
        self._raw_routes.append(Route("/sitemap.xml", endpoint=self._sitemap_endpoint, methods=["GET"]))
        self._raw_routes.append(Route("/robots.txt", endpoint=self._robots_endpoint, methods=["GET"]))

        # 5. Dev-Reload SSE endpoint
        if self._is_debug:
            self._raw_routes.append(
                Route("/_lila/dev-reload", endpoint=self._dev_reload_endpoint, methods=["GET"])
            )
            if debug_html:
                self._raw_routes.append(Route("/debug", endpoint=self._debug_endpoint, methods=["GET", "DELETE"]))
                self._raw_routes.append(Route("/debug/", endpoint=self._debug_endpoint, methods=["GET", "DELETE"]))

        # 6. OpenAPI & Swagger UI
        if openapi:
            self._raw_routes.append(
                Route("/openapi.json", endpoint=self._openapi_json_endpoint, methods=["GET"])
            )
            self._raw_routes.append(
                Route("/docs", endpoint=self._docs_ui_endpoint, methods=["GET"])
            )

        # 7. Middleware stack
        middleware_stack: List[Middleware] = []

        # OpenTelemetry (App(telemetry=True) or OTEL_ENABLED=true): outermost span.
        from lila.core import telemetry as _telemetry

        if _telemetry.requested(telemetry) and _telemetry.enable():
            middleware_stack.append(Middleware(_telemetry.PureASGITelemetryMiddleware))

        self._health = bool(health)
        self._metrics = bool(metrics)
        if self._metrics:
            from lila.core.observability import PureASGIMetricsMiddleware

            middleware_stack.append(Middleware(PureASGIMetricsMiddleware))

        # Desktop mode: gate every request/WebSocket behind the local token
        # before static files or any route can respond. The token is set before
        # ``main`` is imported by lila desktop / the PyInstaller bootstrap.
        if os.environ.get("LILA_DESKTOP_TOKEN"):
            middleware_stack.append(Middleware(PureASGIDesktopGuardMiddleware))

        middleware_stack.append(Middleware(PureASGIStaticCacheMiddleware))

        if self._csrf:
            middleware_stack.append(Middleware(PureASGICSRFMiddleware))

        from lila.core.flash import PureASGIFlashMiddleware

        middleware_stack.append(Middleware(PureASGIFlashMiddleware))

        if cors:
            cors_conf = cors if isinstance(cors, dict) else {
                "allow_origins": ["*"],
                "allow_credentials": False,
                "allow_methods": ["*"],
                "allow_headers": ["*"],
            }
            middleware_stack.append(Middleware(CORSMiddleware, **cors_conf))

        if gzip:
            # Level 5: ~2-3x less CPU than Starlette's default (9) for ~2-4% larger bodies.
            gzip_conf = gzip if isinstance(gzip, dict) else {"minimum_size": 500, "compresslevel": 5}
            middleware_stack.append(Middleware(PureASGIGZipMiddleware, **gzip_conf))

        self._csp = csp
        if csp:
            # Inside GZip (plain body) and outside ETag (hashes the placeholder,
            # so cached HTML stays stable); see lila.core.csp.
            from lila.core.csp import PureASGICSPMiddleware

            middleware_stack.append(Middleware(PureASGICSPMiddleware, csp=csp))

        if etag:
            # Inside GZip: hashes the plain body, a 304 skips compression too.
            middleware_stack.append(Middleware(PureASGIETagMiddleware))

        if security:
            middleware_stack.append(Middleware(PureASGISecurityHeadersMiddleware))

        if rate_limit:
            rl_limit = rate_limit if isinstance(rate_limit, int) else rate_limit.get("max_requests", 300)
            rl_win = 60 if isinstance(rate_limit, int) else rate_limit.get("window", 60)
            middleware_stack.append(
                Middleware(PureASGIRateLimitMiddleware, max_requests=rl_limit, window_seconds=rl_win)
            )

        if logging:
            middleware_stack.append(Middleware(PureASGILoggingMiddleware))

        if self._is_debug:
            middleware_stack.append(Middleware(PureASGIDebugMiddleware))

        for extra in (middleware or []):
            middleware_stack.append(extra)

        exception_handlers = {
            HTTPException: self._http_error_handler,
            IntegrityError: self._conflict_handler,
            403: self._forbidden_handler,
            404: self._not_found_handler,
            405: self._method_not_allowed_handler,
            500: self._server_error_handler,
        }

        startup_list = list(on_startup or [])
        shutdown_list = list(on_shutdown or [])
        shutdown_list.append(self._cleanup_resources)

        @asynccontextmanager
        async def _default_lifespan(app_instance):
            await self._internal_startup()
            for fn in startup_list:
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
            try:
                yield
            finally:
                for fn in shutdown_list:
                    res = fn()
                    if asyncio.iscoroutine(res):
                        await res

        if lifespan is not None:
            user_lifespan = lifespan

            @asynccontextmanager
            async def _combined_lifespan(app_instance):
                await self._internal_startup()
                async with user_lifespan(app_instance) as state:
                    try:
                        yield state
                    finally:
                        await self._cleanup_resources()

            final_lifespan = _combined_lifespan
        else:
            final_lifespan = _default_lifespan

        # Desktop/web targeting (desktop=False / "only", DESKTOP_EXCLUDE) and
        # SPA catch-alls last, so they never shadow static files or APIs.
        self._lila_all_routes: List[BaseRoute] = list(self._raw_routes)
        self._desktop_removed: List[BaseRoute] = []
        self._raw_routes = self._order_routes(self._apply_targets(self._raw_routes))

        super().__init__(
            debug=self._is_debug,
            routes=self._raw_routes,
            middleware=middleware_stack,
            exception_handlers=exception_handlers,
            lifespan=final_lifespan,
        )

    def run(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        workers: Optional[Union[int, str]] = None,
        **options: Any,
    ) -> None:
        """Starts the server; the last line of ``main.py``::

            if __name__ == "__main__":
                app.run()

        ``HOST``, ``PORT``, ``WORKERS`` and ``DEBUG`` come from ``.env``. With
        ``DEBUG=True`` it reloads when a file changes; otherwise it is the
        production server of ``lila run``. ``options`` are Uvicorn's.
        """
        from lila.core.config import server_graceful_timeout, worker_count
        from lila.core.prefork import run_server

        host = host or str(ENV_CONFIG.get("HOST", "127.0.0.1") or "127.0.0.1")
        port = int(port or ENV_CONFIG.get("PORT", 8000) or 8000)
        count = worker_count(workers)
        target = self._import_name()
        grace = server_graceful_timeout()

        if self._is_debug and target:
            import uvicorn

            uvicorn.run(target, **{
                "host": host, "port": port, "reload": True, "timeout_graceful_shutdown": min(grace, 3), **options,
            })
            return

        if count > 1 and not target:
            print("[Lila] app.run() starts one worker: call it from the file that creates the app.", file=sys.stderr)
            count = 1
        access_log, log_level = server_logging_options(debug=self._is_debug)
        print(f"🚀 Lila on http://{host}:{port} ({count} worker(s))", flush=True)
        run_server(target or self, workers=count, **{
            "host": host, "port": port, "access_log": access_log, "log_level": log_level,
            "timeout_graceful_shutdown": grace, **options,
        })

    def _import_name(self) -> Optional[str]:
        """``"main:app"`` when this app was created by the file being run.

        That file is loaded as ``__main__``; registering it under its own name
        too keeps the server from importing it (and building the app) twice.
        """
        main = sys.modules.get("__main__")
        path = getattr(main, "__file__", None)
        name = next((key for key, value in vars(main).items() if value is self), None) if main else None
        if not path or not name:
            return None
        module = os.path.splitext(os.path.basename(path))[0]
        if os.path.dirname(os.path.abspath(path)) != os.getcwd() or not module.isidentifier():
            return None
        sys.modules.setdefault(module, main)
        return f"{module}:{name}"

    # ──────────────────────────────────────────────────────────────────────────
    # Routing helpers
    # ──────────────────────────────────────────────────────────────────────────
    def _apply_targets(self, routes: List[BaseRoute]) -> List[BaseRoute]:
        from lila.core import desktop as desktop_mod

        kept, removed = desktop_mod.filter_routes(routes)
        self._desktop_removed.extend(removed)
        active_paths = {getattr(r, "path", None) for r in getattr(self, "routes", [])}
        active_paths.update(getattr(r, "path", None) for r in kept)
        truly_unavailable = [
            r for r in self._desktop_removed if getattr(r, "path", None) not in active_paths
        ]
        desktop_mod.register_unavailable(truly_unavailable)
        return kept

    @staticmethod
    def _route_rank(route: BaseRoute) -> int:
        if getattr(route, "lila_catch_all", False):
            return 2
        return 1 if getattr(route, "lila_fallback", False) else 0

    @classmethod
    def _order_routes(cls, routes: List[BaseRoute]) -> List[BaseRoute]:
        return sorted(routes, key=cls._route_rank)  # stable: keeps declaration order

    def _append_route(self, route: BaseRoute) -> None:
        """Adds a route after startup wiring (include_router) honouring targets."""
        self._lila_all_routes.append(route)
        if not self._apply_targets([route]):
            return
        rank = self._route_rank(route)
        for index, existing in enumerate(self.routes):
            if self._route_rank(existing) > rank:
                self.routes.insert(index, route)
                return
        self.routes.append(route)

    def _route_removed(self, path: str) -> bool:
        return any(getattr(r, "path", None) == path for r in self._desktop_removed)

    def _register_route_item(self, item: Any, prefix: str = "") -> None:
        if isinstance(item, Router):
            self._routers.append(item)
            for r in item.get_routes():
                self._raw_routes.append(r)
        elif isinstance(item, BaseRoute):
            self._raw_routes.append(item)
            if isinstance(item, Route):
                self._register_raw_openapi(item)
        elif isinstance(item, list):
            for sub in item:
                self._register_route_item(sub, prefix=prefix)

    @staticmethod
    def _clone_route_with_prefix(route: BaseRoute, prefix: str) -> BaseRoute:
        prefix = (prefix or "").rstrip("/")
        if not prefix:
            return route
        path = f"{prefix}{route.path}"
        if isinstance(route, Route):
            clone = Route(
                path,
                endpoint=route.endpoint,
                methods=list(route.methods or ["GET"]),
                name=route.name,
                include_in_schema=False,
            )
        elif isinstance(route, WebSocketRoute):
            clone = WebSocketRoute(path, endpoint=route.endpoint, name=route.name)
        elif isinstance(route, Mount):
            clone = Mount(path, app=route.app, name=route.name)
        else:
            return route
        for attr in ("lila_desktop", "lila_catch_all", "lila_fallback"):
            if hasattr(route, attr):
                setattr(clone, attr, getattr(route, attr))
        return clone

    def include_router(self, router: Union[Router, List[BaseRoute]], prefix: str = "") -> None:
        """Include a Router or a list of Routes, optionally behind an extra prefix."""
        prefix = (prefix or "").rstrip("/")
        if isinstance(router, Router):
            if prefix:
                for r in router.get_routes():
                    self._append_route(self._clone_route_with_prefix(r, prefix))
                if getattr(router, "openapi", True):
                    for info in router.openapi_routes:
                        entry = dict(info)
                        entry["path"] = f"{prefix}{info['path']}"
                        self._openapi_extra.append(entry)
            else:
                self._routers.append(router)
                for r in router.get_routes():
                    self._append_route(r)
        elif isinstance(router, list):
            for r in router:
                if isinstance(r, Router):
                    self.include_router(r, prefix=prefix)
                elif isinstance(r, BaseRoute):
                    cloned = self._clone_route_with_prefix(r, prefix)
                    self._append_route(cloned)
                    self._register_raw_openapi(r, prefix)
        elif isinstance(router, BaseRoute):
            cloned = self._clone_route_with_prefix(router, prefix)
            self._append_route(cloned)
            self._register_raw_openapi(router, prefix)

    def _register_raw_openapi(self, route: BaseRoute, prefix: str = "") -> None:
        """Adds minimal OpenAPI metadata for raw Starlette routes."""
        if not isinstance(route, Route):
            return
        methods = [m.upper() for m in (route.methods or ["GET"]) if m.upper() not in ("HEAD", "OPTIONS")]
        if not methods:
            return
        path = f"{(prefix or '').rstrip('/')}{route.path}"
        self._openapi_extra.append({
            "path": path,
            "methods": methods,
            "summary": (route.name or route.path).replace("_", " ").strip().title(),
            "tags": [],
            "inspector": None,
        })

    # ──────────────────────────────────────────────────────────────────────────
    # Root files
    # ──────────────────────────────────────────────────────────────────────────
    def _first_existing(self, *paths: str) -> Optional[str]:
        for path in paths:
            if path and os.path.isfile(path):
                return path
        return None

    async def _client_js_endpoint(self, request):
        name = "ws.js" if request.url.path.endswith("/ws.js") else "lila-client.js"
        target = os.path.join(_package_public_dir(), "js", name)
        # Minified in production (rjsmin), compressed once, ETag/304.
        return bundled_js_response(request, target, debug=self._is_debug)

    async def _favicon_endpoint(self, request):
        target = self._first_existing(
            os.path.join(self._project_public, "favicon.ico"),
            os.path.join(self._package_public, "favicon.ico"),
        )
        if target:
            response = FileResponse(
                target,
                media_type="image/x-icon",
                headers={"Cache-Control": "public, max-age=86400"},
                stat_result=os.stat(target),
            )
            etag = response.headers.get("etag", "")
            if etag:
                tag = etag.strip().removeprefix("W/").strip('"')
                sent = request.headers.get("if-none-match", "")
                candidates = {c.strip().removeprefix("W/").strip('"').removesuffix("-gzip") for c in sent.split(",") if c.strip()}
                if sent.strip() == "*" or tag in candidates:
                    return Response(status_code=304, headers={"etag": etag, "Cache-Control": "public, max-age=86400"})
            return response
        return Response(status_code=404)

    async def _sitemap_endpoint(self, request):
        target = self._first_existing(
            get_base_path("sitemap.xml"),
            os.path.join(self._project_public, "sitemap.xml"),
        )
        if target:
            return FileResponse(
                target, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"}
            )
        return Response(status_code=404)

    async def _robots_endpoint(self, request):
        target = self._first_existing(
            get_base_path("robots.txt"),
            os.path.join(self._project_public, "robots.txt"),
        )
        if target:
            return FileResponse(
                target, media_type="text/plain", headers={"Cache-Control": "public, max-age=3600"}
            )
        return Response(status_code=404)

    # ──────────────────────────────────────────────────────────────────────────
    # Dev reload / OpenAPI / error handlers
    # ──────────────────────────────────────────────────────────────────────────
    async def _dev_reload_endpoint(self, request):
        """SSE endpoint for server restarts plus Jinja/static edits.

        Uvicorn only watches Python files unless ``watchfiles`` is installed, so
        Lila also fingerprints project templates/static/locales and tells the
        browser to reload when one changes. Jinja's ``auto_reload`` then picks
        up the new template on the next request.
        """

        from lila.core.sse import is_shutting_down

        class _QuietStreamingResponse(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                except asyncio.CancelledError:
                    return

        async def event_generator():
            watch_enabled = ENV_CONFIG.get_bool("LILA_DEV_RELOAD", True)
            last_sig = await asyncio.to_thread(_dev_watch_signature) if watch_enabled else ""
            yield f'data: {{"type": "connected", "bootId": "{BOOT_ID}"}}\n\n'
            ticks = 0
            try:
                while not is_shutting_down():
                    await asyncio.sleep(1)
                    if is_shutting_down() or await request.is_disconnected():
                        return
                    ticks += 1
                    if watch_enabled:
                        current = await asyncio.to_thread(_dev_watch_signature)
                        if current != last_sig:
                            last_sig = current
                            try:
                                from lila.core.templates import clear_asset_cache
                                from lila.core.translate import Translate

                                clear_asset_cache()
                                Translate.clear_cache()
                            except Exception:
                                pass
                            yield f'data: {{"type": "template", "version": "{current[:16]}"}}\n\n'
                            ticks = 0
                    if ticks >= 15:
                        ticks = 0
                        yield 'data: {"type": "ping"}\n\n'
            except (asyncio.CancelledError, GeneratorExit):
                return

        return _QuietStreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def _debug_endpoint(self, request):
        """Debug dashboard/API. Only mounted when debug=True and debug_html=True."""
        from lila.core.debug import DebugStore, get_system_metrics
        from lila.core.templates import render

        if request.method == "DELETE":
            from lila.core.csrf import CSRF

            if not await CSRF.verify_async(request):
                return JSONResponse({"success": False, "message": "Invalid or missing CSRF token"}, status_code=403)
            DebugStore.clear()
            return JSONResponse({"success": True, "message": "Debug history cleared."})
        if request.query_params.get("fetch") in ("1", "true", "True"):
            return JSONResponse({"metrics": get_system_metrics(), "history": DebugStore.get_all()})
        return render(
            request,
            "lila/debug",
            context={"history": DebugStore.get_all(), "metrics": get_system_metrics()},
        )

    @staticmethod
    def _py_type_to_openapi(annotation: Any) -> Dict[str, Any]:
        if annotation is int:
            return {"type": "integer"}
        if annotation is float:
            return {"type": "number"}
        if annotation is bool:
            return {"type": "boolean"}
        return {"type": "string"}

    async def _openapi_json_endpoint(self, request):
        """Generates a rich OpenAPI 3.0.2 schema dynamically from registered routes."""
        import re as _re

        paths: Dict[str, Any] = {}
        tags = set()
        components_schemas: Dict[str, Any] = {}

        def _collect_schema(model_cls) -> Optional[Dict[str, Any]]:
            if model_cls is None or not hasattr(model_cls, "model_json_schema"):
                return None
            try:
                raw = model_cls.model_json_schema(ref_template="#/components/schemas/{model}")
                defs = raw.pop("$defs", None) or {}
                for def_name, def_schema in defs.items():
                    components_schemas[def_name] = def_schema
                name = getattr(model_cls, "__name__", None)
                if name:
                    components_schemas[name] = raw
                    return {"$ref": f"#/components/schemas/{name}"}
                return raw
            except Exception:
                return None

        def add_entry(route_info: dict) -> None:
            p = route_info["path"]
            if self._route_removed(p):
                return
            openapi_path = _openapi_path(p)
            path_param_names = set(_re.findall(r"\{([^}:]+)", p))
            inspector = route_info.get("inspector")
            body_model = route_info.get("model") or (getattr(inspector, "body_model", None) if inspector else None)
            resp_model = route_info.get("response_model")

            params_list: List[Dict[str, Any]] = []
            if inspector is not None:
                for pname, rparam in inspector.params_map.items():
                    in_loc = "path" if pname in path_param_names else "query"
                    schema_t = self._py_type_to_openapi(inspector.path_params.get(pname, str))
                    if rparam.is_list:
                        schema_t = {"type": "array", "items": schema_t}
                    params_list.append({
                        "name": pname,
                        "in": in_loc,
                        "required": True if in_loc == "path" else (bool(rparam.required) and not bool(rparam.is_optional)),
                        "schema": schema_t,
                    })
                if inspector.query_model is not None and hasattr(inspector.query_model, "model_fields"):
                    for fname, fobj in inspector.query_model.model_fields.items():
                        params_list.append({
                            "name": fname,
                            "in": "query",
                            "required": bool(fobj.is_required()),
                            "schema": self._py_type_to_openapi(fobj.annotation),
                        })
            else:
                for pname in sorted(path_param_names):
                    params_list.append({"name": pname, "in": "path", "required": True, "schema": {"type": "string"}})

            paths.setdefault(openapi_path, {})
            for method in route_info.get("methods", []):
                m_lower = method.lower()
                responses: Dict[str, Any] = {
                    "200": {"description": "Successful Response"},
                    "422": {"description": "Validation Error"},
                }
                resp_ref = _collect_schema(resp_model)
                if resp_ref is not None:
                    responses["200"] = {
                        "description": "Successful Response",
                        "content": {"application/json": {"schema": resp_ref}},
                    }
                if route_info.get("auth") or route_info.get("api_key"):
                    responses["401"] = {"description": "Unauthorized"}
                if route_info.get("roles") or route_info.get("permissions"):
                    responses["403"] = {"description": "Forbidden"}

                op: Dict[str, Any] = {
                    "summary": route_info.get("summary", ""),
                    "tags": route_info.get("tags", []),
                    "responses": responses,
                }
                if route_info.get("description"):
                    op["description"] = route_info["description"]
                if params_list:
                    op["parameters"] = params_list
                if body_model is not None and m_lower in ("post", "put", "patch", "delete"):
                    body_ref = _collect_schema(body_model)
                    if body_ref is not None:
                        op["requestBody"] = {
                            "required": not bool(getattr(inspector, "body_optional", False)),
                            "content": {"application/json": {"schema": body_ref}},
                        }
                sec: List[Dict[str, list]] = []
                if route_info.get("auth"):
                    sec.append({"CookieSession": []})
                if route_info.get("api_key"):
                    sec.append({"ApiKeyAuth": []})
                    sec.append({"BearerAuth": []})
                if sec:
                    op["security"] = sec

                paths[openapi_path][m_lower] = op
                for t in route_info.get("tags", []):
                    tags.add(t)

        for router in self._routers:
            if not getattr(router, "openapi", True):
                continue
            for route_info in router.openapi_routes:
                add_entry(route_info)
        for route_info in self._openapi_extra:
            add_entry(route_info)

        schema: Dict[str, Any] = {
            "openapi": "3.0.2",
            "info": {
                "title": ENV_CONFIG.get("TITLE_PROJECT", "Lila Application"),
                "version": ENV_CONFIG.get("VERSION_PROJECT", "2.0"),
                "description": ENV_CONFIG.get("DESCRIPTION_PROJECT", "API documentation powered by Lila Framework"),
            },
            "paths": paths,
            "tags": [{"name": t} for t in sorted(tags)],
            "components": {
                "schemas": components_schemas,
                "securitySchemes": {
                    "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
                    "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                    "CookieSession": {"type": "apiKey", "in": "cookie", "name": "auth"},
                },
            },
        }
        return JSONResponse(schema)

    async def _docs_ui_endpoint(self, request):
        """Renders Swagger UI."""
        from lila.core.csp import nonce_attr

        nonce = str(nonce_attr(request))
        html = """<!DOCTYPE html>
<html>
<head>
    <title>Lila API Documentation</title>
    <meta charset="utf-8"/>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="stylesheet" type="text/css" href="/swagger/swagger-ui.css">
    <link rel="shortcut icon" href="/favicon.ico">
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="/swagger/swagger-ui-bundle.js"__NONCE__></script>
    <script src="/swagger/swagger-ui-standalone-preset.js"__NONCE__></script>
    <script__NONCE__>
    window.onload = function() {
        SwaggerUIBundle({
            url: "/openapi.json",
            dom_id: '#swagger-ui',
            presets: [
                SwaggerUIBundle.presets.apis,
                SwaggerUIStandalonePreset
            ],
            layout: "BaseLayout",
            deepLinking: true
        });
    }
    </script>
</body>
</html>""".replace("__NONCE__", nonce)
        return HTMLResponse(html)

    def _wants_json(self, request) -> bool:
        path = request.url.path
        if path == "/api" or path.startswith("/api/") or path.startswith("/admin/api/"):
            return True
        accept = request.headers.get("accept", "").lower()
        if "text/html" in accept:
            return False
        if "application/json" in accept:
            return True
        if request.headers.get("x-requested-with", "").lower() == "xmlhttprequest":
            return True
        return False

    def _render_error_page(
        self,
        request,
        status_code: int,
        title_key: str,
        fallback_heading: str,
        headers: Optional[dict] = None,
        message: Optional[str] = None,
    ):
        from lila.core.templates import render

        try:
            project_tpl = get_base_path("resources", "html", f"{status_code}.jinja")
            if os.path.isfile(project_tpl):
                template_name = str(status_code)
            else:
                template_name = f"lila/{status_code if status_code in (403, 404, 405, 500) else 'error'}"
            return render(
                request,
                template_name,
                {"status_code": status_code, "heading": fallback_heading, "error_message": message},
                status_code=status_code,
                title=title_key,
                robots="noindex",
                headers=headers,
            )
        except Exception:
            return HTMLResponse(f"<h1>{status_code} - {fallback_heading}</h1>", status_code=status_code, headers=headers)

    async def _http_error_handler(self, request, exc):
        """abort() and HTTPException with any other status."""
        code = exc.status_code
        headers = getattr(exc, "headers", None)
        if code < 200 or code in (204, 304):  # no body allowed
            return Response(status_code=code, headers=headers)
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "Error"
        if self._wants_json(request):
            return JSONResponse(error_payload(exc, phrase), status_code=code, headers=headers)
        return self._render_error_page(request, code, phrase, phrase, headers=headers, message=error_message(exc))

    async def _conflict_handler(self, request, exc):
        """Duplicate keys and broken references the route did not check itself."""
        from lila.core.logger import Logger
        from lila.core.translate import Translate

        Logger.error(f"Data conflict on {request.url.path}: {exc.orig}")
        text = Translate.t(
            "data_conflict", request=request, default="The record already exists or is linked to other data"
        )
        if self._wants_json(request):
            return JSONResponse({"success": False, "message": text}, status_code=409)
        return self._render_error_page(request, 409, "Conflict", "Conflict", message=text)

    async def _forbidden_handler(self, request, exc):
        if self._wants_json(request):
            return JSONResponse(error_payload(exc, "Forbidden"), status_code=403, headers=getattr(exc, "headers", None))
        return self._render_error_page(request, 403, "forbidden", "Forbidden", message=error_message(exc))

    async def _not_found_handler(self, request, exc):
        if self._wants_json(request):
            return JSONResponse(
                error_payload(exc, "Resource not found"), status_code=404, headers=getattr(exc, "headers", None)
            )
        return self._render_error_page(request, 404, "not_found", "Not Found", message=error_message(exc))

    async def _server_error_handler(self, request, exc):
        from lila.core.logger import Logger

        Logger.error(f"Unhandled error on {request.url.path}: {exc}", exception=exc)
        if self._wants_json(request):
            return JSONResponse({"success": False, "message": "Internal server error"}, status_code=500)
        return self._render_error_page(request, 500, "server_error", "Internal Server Error")

    async def _method_not_allowed_handler(self, request, exc):
        allowed = getattr(exc, "headers", None) or {}
        if self._wants_json(request):
            return JSONResponse(
                {"success": False, "message": "Method not allowed"},
                status_code=405,
                headers=allowed,
            )
        return self._render_error_page(request, 405, "method_not_allowed", "Method Not Allowed", headers=allowed)

    def _mount_observability(self) -> None:
        """/health (+ /health/details, /metrics) unless the project defines them."""
        from lila.core import observability as obs

        existing = {getattr(r, "path", None) for r in self.router.routes}
        wanted = []
        if self._health:
            wanted += [("/health", obs.health_endpoint), ("/health/details", obs.health_details_endpoint)]
        if self._metrics:
            wanted.append(("/metrics", obs.metrics_endpoint))
        for path, endpoint in wanted:
            if path not in existing:
                self._append_route(Route(path, endpoint=endpoint, methods=["GET"], include_in_schema=False))

    async def _internal_startup(self):
        """Framework services started with the app (all cheap / optional)."""
        try:
            from lila.core.sse import reset_shutdown

            reset_shutdown()
        except Exception:
            pass
        from lila.core import local_bus

        local_bus.start()  # several workers: SSE/WebSocket messages between them
        try:
            self._mount_observability()
        except Exception:
            pass
        if getattr(sys, "frozen", False) or ENV_CONFIG.get_bool("LILA_AUTO_MIGRATE", False):
            try:
                from lila.core.migrations import auto_migrate_async

                await auto_migrate_async()
            except Exception as exc:
                from lila.core.logger import Logger

                Logger.error(f"[Lila] auto-migrate failed: {exc}", exception=exc)
        # Log retention: LOG_RETENTION_DAYS (default 30, 0 = keep forever).
        try:
            days = int(ENV_CONFIG.get("LOG_RETENTION_DAYS", 30) or 0)
        except (TypeError, ValueError):
            days = 30
        if days > 0:
            try:
                from lila.core.logger import delete_old_logs

                await asyncio.to_thread(delete_old_logs, days)
            except Exception:
                pass
        for hook in list(_STARTUP_HOOKS):
            try:
                res = hook(self)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                from lila.core.logger import Logger

                Logger.error(f"[Lila] startup hook {getattr(hook, '__name__', hook)} failed: {exc}", exception=exc)

    async def _cleanup_resources(self):
        """Stops optional services, then closes database and cache handles."""
        try:
            from lila.core.sse import signal_shutdown

            signal_shutdown()
        except Exception:
            pass
        try:
            from lila.core import local_bus

            local_bus.stop()
        except Exception:
            pass
        for hook in list(_SHUTDOWN_HOOKS):
            try:
                res = hook(self)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass
        try:
            from lila.core.database import db

            await db.close_async()
        except Exception:
            pass
        try:
            from app.connections import connection

            if connection is not db:
                await connection.close_async()
        except Exception:
            pass
        try:
            from lila.core.cache import Cache

            await Cache.close_async()
        except Exception:
            pass
