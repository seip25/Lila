"""Lila Framework v2.0.x High-Performance Router.

- Automatic response casting (dict/list/Pydantic -> JSON, str -> HTML)
- Typed path/query parameter injection with pre-compiled TypeAdapter (Rust-speed) and real 422 validation
- Pydantic v2 body validation with localized errors
- Per-route options: rate_limit, cache, cache_public, csrf, auth, sanitize_xss
- Vary: Accept, X-Lila-Partial, Cookie headers for safe SPA caching
- OpenAPI-friendly metadata and WebSocketHub integration
"""

import base64
import hashlib
import inspect
import asyncio
import types
from functools import wraps
from enum import Enum
from typing import (
    Optional,
    Callable,
    Any,
    List,
    Dict,
    Type,
    Union,
    Annotated,
    Literal,
    get_args,
    get_origin,
    get_type_hints,
)

from pydantic import BaseModel as PydanticBaseModel, ValidationError, TypeAdapter
from starlette.exceptions import HTTPException
from starlette.routing import Route, WebSocketRoute
from starlette.responses import Response

try:
    import email_validator  # noqa: F401
    from pydantic import EmailStr
except ImportError:
    from pydantic import Field

    EmailStr = Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]

from lila.core.request import Request
from lila.core.responses import JSONResponse, HTMLResponse
from lila.core.cache import Cache
from lila.core.csrf import CSRF
from lila.core.depends import Depends, close_dependencies, resolve_dependencies
from lila.core.security import Security, get_client_ip
from lila.core.translate import Translate
from lila.core.session import Session
from lila.core.logger import Logger

# v1-compatible SEO decorator (also available as lila.core.seo.seo).
from lila.core.seo import seo, SEO_CONFIG  # noqa: E402


def _append_vary(response: Response, *values: str) -> None:
    existing = [v.strip() for v in response.headers.get("vary", "").split(",") if v.strip()]
    seen = {v.lower() for v in existing}
    for val in values:
        if val.lower() not in seen:
            existing.append(val)
            seen.add(val.lower())
    if existing:
        response.headers["Vary"] = ", ".join(existing)


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    target = etag.removeprefix("W/").strip()
    for part in if_none_match.split(","):
        cand = part.strip()
        if cand == "*" or cand == etag or cand.removeprefix("W/").strip() == target:
            return True
    return False


# Headers recomputed per response (or per identity) are never replayed from
# the route cache.
_UNCACHED_HEADERS = frozenset({"set-cookie", "content-length", "content-encoding", "vary", "etag", "date"})


def _snapshot_response(response: Response) -> dict:
    """Serializable copy of a Response body + headers for the route cache.

    The body is stored base64-encoded so binary payloads (images, PDFs,
    CSV with a BOM...) survive any cache driver byte-for-byte.
    """
    body = response.body
    if isinstance(body, str):
        body = body.encode("utf-8")
    headers = [
        [k, v] for k, v in response.headers.items() if k.lower() not in _UNCACHED_HEADERS
    ]
    return {
        "__lila_cached_response__": True,
        "body_b64": base64.b64encode(bytes(body or b"")).decode("ascii"),
        "status": response.status_code,
        "headers": headers,
        "media_type": response.media_type,
    }


def _restore_cached_response(cached: dict) -> Response:
    if "body_b64" in cached:
        content: Any = base64.b64decode(cached.get("body_b64") or "")
    else:  # entries written by Lila 2.2.8
        content = cached.get("body", b"")
    response = Response(
        content=content,
        status_code=int(cached.get("status") or 200),
        media_type=cached.get("media_type"),
    )
    for key, value in cached.get("headers") or []:
        if key.lower() == "content-type":
            response.headers["content-type"] = value
        elif key.lower() not in _UNCACHED_HEADERS:
            response.headers.append(key, value)
    return response


def _unwrap_annotation(annotation: Any) -> Any:
    """Unwraps Annotated and single-member Optional/Union annotations."""
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    origin = get_origin(annotation)
    if origin is Union or (hasattr(types, "UnionType") and origin is types.UnionType):
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(members) == 1:
            return _unwrap_annotation(members[0])
    return annotation


def _is_pydantic_model(annotation: Any) -> bool:
    annotation = _unwrap_annotation(annotation)
    return inspect.isclass(annotation) and issubclass(annotation, PydanticBaseModel)


def _is_optional(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin is Union or (hasattr(types, "UnionType") and origin is types.UnionType):
        return type(None) in get_args(annotation)
    return False


def _cast_param(val: Any, target_type: Type) -> Any:
    """Casts a path/query value according to the handler annotation (backward-compatibility)."""
    if val is None:
        return None
    if target_type in (inspect.Parameter.empty, Any):
        return val

    target = _unwrap_annotation(target_type)
    origin = get_origin(target)
    members = get_args(target)

    if target is str:
        return str(val)
    if target is int:
        if isinstance(val, bool):
            return int(val)
        return int(str(val).strip())
    if target is float:
        return float(str(val).strip())
    if target is bool:
        return str(val).strip().lower() in ("true", "1", "yes", "on")
    if origin is Literal:
        text = str(val)
        if text not in [str(member) for member in members]:
            raise ValueError(f"Input should be one of: {', '.join(str(m) for m in members)}")
        for member in members:
            if str(member) == text:
                return member
        return text
    if isinstance(target, type) and issubclass(target, Enum):
        try:
            return target(val)
        except Exception:
            return target[str(val)]
    if origin in (list, tuple, set):
        inner = members[0] if members else str
        values = val if isinstance(val, (list, tuple, set)) else [val]
        return origin(_cast_param(item, inner) for item in values)  # type: ignore[operator]
    if target is dict:
        return val if isinstance(val, dict) else dict(val)

    try:
        return TypeAdapter(target).validate_python(val)
    except Exception:
        if isinstance(target, type):
            return target(val)
        return val


def _param_error(field: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"success": False, "errors": [{field: message}], "msg": f"{field}: {message}"},
        status_code=422,
    )


class RouteParam:
    """Pre-compiled metadata for a single path/query parameter."""

    __slots__ = (
        "name",
        "annotation",
        "adapter",
        "default",
        "required",
        "is_optional",
        "is_list",
    )

    def __init__(
        self,
        name: str,
        annotation: Any,
        adapter: Optional[TypeAdapter],
        default: Any,
        required: bool,
        is_optional: bool,
        is_list: bool,
    ):
        self.name = name
        self.annotation = annotation
        self.adapter = adapter
        self.default = default
        self.required = required
        self.is_optional = is_optional
        self.is_list = is_list


def _build_param_adapter(annotation: Any) -> Optional[TypeAdapter]:
    """Pre-compiles a Pydantic TypeAdapter once during route registration."""
    if annotation in (inspect.Parameter.empty, Any):
        return None
    try:
        return TypeAdapter(annotation)
    except Exception:
        return None


class RouteInspector:
    """Pre-analyzes route handlers once during registration for fast dispatch."""

    __slots__ = (
        "handler",
        "is_async",
        "sig",
        "has_write_method",
        "wants_request",
        "request_param_name",
        "body_param_name",
        "body_model",
        "body_optional",
        "query_model_name",
        "query_model",
        "query_model_optional",
        "query_model_default",
        "path_params",
        "query_params",
        "params_map",
        "dependencies",
    )

    def __init__(self, handler: Callable, methods: Optional[List[str]] = None):
        self.handler = handler
        self.is_async = inspect.iscoroutinefunction(handler)
        self.sig = inspect.signature(handler)
        methods = [m.upper() for m in (methods or ["GET"])]
        self.has_write_method = any(m in ("POST", "PUT", "PATCH", "DELETE") for m in methods)

        self.wants_request = False
        self.request_param_name: Optional[str] = None
        self.body_param_name: Optional[str] = None
        self.body_model: Optional[Type[PydanticBaseModel]] = None
        self.body_optional = False
        self.query_model_name: Optional[str] = None
        self.query_model: Optional[Type[PydanticBaseModel]] = None
        self.query_model_optional = False
        self.query_model_default: Any = inspect.Parameter.empty
        self.path_params: Dict[str, Type] = {}
        self.query_params: Dict[str, tuple] = {}
        self.params_map: Dict[str, RouteParam] = {}
        self.dependencies: Dict[str, Depends] = {}

        try:
            resolved_hints = get_type_hints(handler, include_extras=True)
        except Exception:
            resolved_hints = {}

        for name, param in self.sig.parameters.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if isinstance(param.default, Depends):
                self.dependencies[name] = param.default
                continue
            ann = resolved_hints.get(name, param.annotation)
            default = param.default
            required = default is inspect.Parameter.empty

            if ann is Request or ann == "Request" or (name == "request" and not _is_pydantic_model(ann)):
                self.wants_request = True
                self.request_param_name = name
                continue

            if _is_pydantic_model(ann):
                if not self.has_write_method:
                    # GET-only handlers interpret a Pydantic annotation as a query model.
                    self.query_model_name = name
                    self.query_model = _unwrap_annotation(ann)
                    self.query_model_optional = _is_optional(ann) or not required
                    self.query_model_default = default
                    continue
                self.body_param_name = name
                self.body_model = _unwrap_annotation(ann)
                self.body_optional = _is_optional(ann) or not required
                continue

            unwrapped = _unwrap_annotation(ann) if ann is not inspect.Parameter.empty else str
            if isinstance(unwrapped, str):
                adapter = None
                is_list = False
            else:
                is_list = get_origin(unwrapped) in (list, tuple, set)
                adapter = _build_param_adapter(ann if ann is not inspect.Parameter.empty else str)

            route_param = RouteParam(
                name=name,
                annotation=ann,
                adapter=adapter,
                default=None if required else default,
                required=required,
                is_optional=_is_optional(ann),
                is_list=is_list,
            )
            self.params_map[name] = route_param
            self.path_params[name] = unwrapped
            self.query_params[name] = (
                unwrapped,
                None if required else default,
                required,
                _is_optional(ann),
            )


class Router:
    """Ergonomic route collection with FastAPI-style conveniences."""

    def __init__(
        self,
        prefix: str = "",
        tags: Optional[List[str]] = None,
        middlewares: Optional[List[Callable]] = None,
        openapi: bool = True,
        default_cache_ttl: Optional[int] = None,
        cache_cookie_keys: Optional[List[str]] = None,
        desktop: Any = None,
    ):
        """``desktop``: default target of every route in this router —
        ``None``/``True`` (web + desktop), ``False`` (web only, removed from
        desktop builds) or ``"only"`` (desktop app only)."""
        self.prefix = prefix.rstrip("/")
        self.desktop = desktop
        self.tags = tags or []
        self.middlewares = middlewares or []
        self.openapi = openapi
        self.default_cache_ttl = default_cache_ttl
        self.cache_cookie_keys = list(cache_cookie_keys) if cache_cookie_keys is not None else None
        self.routes: List[Union[Route, WebSocketRoute]] = []
        self.openapi_routes: List[dict] = []

    def _normalize_path(self, path: str) -> str:
        p = path.strip()
        if self.prefix:
            if not p:
                return self.prefix
            full = f"{self.prefix}/{p.lstrip('/')}"
        else:
            full = p
        if not full.startswith("/"):
            full = f"/{full}"
        return full or "/"

    def get_routes(self) -> List[Union[Route, WebSocketRoute]]:
        return self.routes

    def add_route(
        self,
        path: str,
        handler: Callable,
        methods: List[str],
        name: Optional[str] = None,
        model: Optional[Type[PydanticBaseModel]] = None,
        rate_limit: Optional[Union[int, tuple]] = None,
        rate_limit_key: str = "ip",
        cache: Optional[int] = None,
        cache_ttl: Optional[int] = None,
        cache_public: bool = False,
        etag: Optional[bool] = None,
        max_age: Optional[int] = None,
        cache_control: Optional[str] = None,
        csrf: bool = False,
        auth: bool = False,
        sanitize_xss: bool = False,
        summary: Optional[str] = None,
        openapi: Optional[bool] = None,
        roles: Optional[List[str]] = None,
        permissions: Optional[List[str]] = None,
        api_key: Union[bool, List[str]] = False,
        desktop: Any = None,
        response_model: Optional[Type[PydanticBaseModel]] = None,
    ) -> None:
        norm_path = self._normalize_path(path)
        methods = [m.upper() for m in methods]
        inspector = RouteInspector(handler, methods=methods)
        active_model = model or inspector.body_model
        body_param_name = inspector.body_param_name
        if model is not None and body_param_name is None and any(m in ("POST", "PUT", "PATCH", "DELETE") for m in methods):
            model_name = getattr(model, "__name__", "")
            for pname, rparam in list(inspector.params_map.items()):
                raw_ann = str(rparam.annotation).strip() if isinstance(rparam.annotation, str) else ""
                if raw_ann and (
                    raw_ann == model_name
                    or raw_ann == f"Optional[{model_name}]"
                    or raw_ann.startswith(f"{model_name} |")
                    or raw_ann.endswith(f"| {model_name}")
                ):
                    body_param_name = pname
                    inspector.body_optional = ("None" in raw_ann) or ("Optional" in raw_ann) or (not rparam.required)
                    inspector.params_map.pop(pname, None)
                    inspector.path_params.pop(pname, None)
                    inspector.query_params.pop(pname, None)
                    break
        if cache is None:
            cache = cache_ttl if cache_ttl is not None else self.default_cache_ttl

        # Precompute HTTP Cache-Control directive when max_age or cache_control is provided.
        http_cache_control = cache_control
        if http_cache_control is None and max_age is not None:
            scope_dir = "public" if cache_public else "private"
            http_cache_control = f"{scope_dir}, max-age={max(0, int(max_age))}"

        wrapped_handler = handler
        for mw in reversed(self.middlewares):
            if callable(mw):
                wrapped_handler = mw(wrapped_handler)
        is_wrapped_async = inspect.iscoroutinefunction(wrapped_handler)
        cookie_keys = self.cache_cookie_keys

        def _apply_http_cache(request: Request, response: Response) -> Response:
            if http_cache_control and "cache-control" not in response.headers:
                response.headers["Cache-Control"] = http_cache_control
            if etag is True and request.method in ("GET", "HEAD") and response.status_code == 200:
                ctype = (response.headers.get("content-type") or "").lower()
                # Never attach an ETag to CSP-nonced HTML (each request has a fresh nonce).
                has_csp_nonce = "text/html" in ctype and bool(getattr(request.state, "csp_nonce", None))
                if not has_csp_nonce and getattr(response, "body", None) is not None:
                    tag = response.headers.get("etag")
                    if not tag:
                        raw_body = response.body.encode("utf-8") if isinstance(response.body, str) else bytes(response.body)
                        tag = f'W/"{hashlib.blake2b(raw_body, digest_size=10).hexdigest()}"'
                        response.headers["ETag"] = tag
                    if _etag_matches(request.headers.get("if-none-match", ""), tag):
                        hdrs = {"ETag": tag}
                        if "cache-control" in response.headers:
                            hdrs["Cache-Control"] = response.headers["cache-control"]
                        if "vary" in response.headers:
                            hdrs["Vary"] = response.headers["vary"]
                        return Response(status_code=304, headers=hdrs)
            return response

        @wraps(handler)
        async def endpoint_wrapper(request: Request):
            rl_headers: Dict[str, str] = {}

            # 1. Auth check (before user-keyed rate limits if needed, or after IP rate limit)
            if rate_limit and rate_limit_key == "ip":
                max_req, win = (rate_limit, 60) if isinstance(rate_limit, int) else rate_limit
                client_ip = get_client_ip(request)
                rl_key = f"rl:r:{handler.__module__}.{handler.__qualname__}:ip:{client_ip}"
                cnt = await Cache.incr_async(rl_key, ttl=int(win))
                rl_headers = {
                    "X-RateLimit-Limit": str(int(max_req)),
                    "X-RateLimit-Remaining": str(max(0, int(max_req) - cnt)),
                    "X-RateLimit-Reset": str(int(win)),
                }
                if cnt > int(max_req):
                    return JSONResponse(
                        {"success": False, "error": "rate_limit_exceeded", "message": "Rate limit exceeded."},
                        status_code=429,
                        headers={"Retry-After": str(win), **rl_headers},
                    )

            # 2. Auth check
            if auth:
                user = await Session.get_async(request)
                if not user:
                    if request.headers.get("accept", "").lower().startswith("application/json") or request.url.path.startswith("/api/"):
                        return JSONResponse({"success": False, "message": "Unauthorized"}, status_code=401)
                    from starlette.responses import RedirectResponse

                    return RedirectResponse("/login", status_code=303)
                request.state.user = user

            # 2b. API keys (Authorization: Bearer lila_... / X-API-Key) and roles/permissions
            if api_key:
                from lila.core.api_keys import authenticate_request

                scopes = api_key if isinstance(api_key, (list, tuple)) else []
                denied = await authenticate_request(request, scopes)
                if denied is not None:
                    return denied
            if roles or permissions:
                from lila.core.permissions import check_access

                denied = await check_access(request, roles or (), permissions or ())
                if denied is not None:
                    return denied

            # 2c. User or API-key scoped rate limiting
            if rate_limit and rate_limit_key != "ip":
                max_req, win = (rate_limit, 60) if isinstance(rate_limit, int) else rate_limit
                subject = get_client_ip(request)
                if rate_limit_key == "user":
                    u = getattr(request.state, "user", None)
                    if isinstance(u, dict) and u.get("id") is not None:
                        subject = f"u:{u['id']}"
                elif rate_limit_key == "api_key":
                    ak = getattr(request.state, "api_key", None)
                    if isinstance(ak, dict) and ak.get("id") is not None:
                        subject = f"ak:{ak['id']}"
                rl_key = f"rl:r:{handler.__module__}.{handler.__qualname__}:{rate_limit_key}:{subject}"
                cnt = await Cache.incr_async(rl_key, ttl=int(win))
                rl_headers = {
                    "X-RateLimit-Limit": str(int(max_req)),
                    "X-RateLimit-Remaining": str(max(0, int(max_req) - cnt)),
                    "X-RateLimit-Reset": str(int(win)),
                }
                if cnt > int(max_req):
                    return JSONResponse(
                        {"success": False, "error": "rate_limit_exceeded", "message": "Rate limit exceeded."},
                        status_code=429,
                        headers={"Retry-After": str(win), **rl_headers},
                    )

            # 3. Response cache (per identity by default)
            cache_key = None
            if cache and request.method == "GET":
                identity = ""
                if not cache_public:
                    if cookie_keys is not None:
                        selected = "|".join(f"{ck}={request.cookies.get(ck, '')}" for ck in cookie_keys)
                        fingerprint_src = f"{selected}|{request.headers.get('authorization', '')}"
                    else:
                        fingerprint_src = f"{request.headers.get('cookie', '')}|{request.headers.get('authorization', '')}"
                    identity = hashlib.sha256(fingerprint_src.encode("utf-8", errors="ignore")).hexdigest()[:16]
                lang = request.headers.get("accept-language", "")[:24]
                accept = request.headers.get("accept", "")[:48]
                partial = request.headers.get("x-lila-partial", "")[:8]
                react_hdr = request.headers.get("x-lila-react", "")[:8]
                # Use the concrete path (not the route pattern) so /items/1 and
                # /items/2 never share a cache entry.
                cache_key = (
                    f"route:{request.method}:{request.url.path}:{request.url.query}"
                    f":{identity}:{lang}:{accept}:{partial}:{react_hdr}"
                )
                cached = await Cache.get_async(cache_key)
                if cached is not None:
                    if isinstance(cached, dict) and cached.get("__lila_cached_response__"):
                        cached_res = _restore_cached_response(cached)
                    elif isinstance(cached, (dict, list)):
                        cached_res = JSONResponse(cached)
                    elif isinstance(cached, str):
                        cached_res = HTMLResponse(cached)
                    else:
                        cached_res = cached
                    _append_vary(cached_res, "Accept", "X-Lila-Partial", "Cookie")
                    for hk, hv in rl_headers.items():
                        cached_res.headers.setdefault(hk, hv)
                    return _apply_http_cache(request, cached_res)

            # 4. Extract and cast arguments (using pre-compiled TypeAdapter)
            kwargs: Dict[str, Any] = {}
            if inspector.wants_request:
                kwargs[inspector.request_param_name or "request"] = request

            path_params = request.path_params
            for k, val in path_params.items():
                if k in inspector.params_map:
                    param = inspector.params_map[k]
                    if param.adapter is not None:
                        try:
                            kwargs[k] = param.adapter.validate_python(val)
                        except ValidationError as err:
                            translated = Translate.format_errors(err, request=request)
                            msg = next(iter(translated[0].values()), "Invalid value") if translated else "Invalid value"
                            return _param_error(k, msg)
                        except Exception as err:
                            return _param_error(k, str(err) or "Invalid value")
                    else:
                        kwargs[k] = val
                elif k in inspector.sig.parameters:
                    target_t = inspector.sig.parameters[k].annotation
                    try:
                        kwargs[k] = _cast_param(val, target_t)
                    except (ValueError, TypeError) as err:
                        return _param_error(k, str(err) or "Invalid value")

            query_params = request.query_params
            for qk, param in inspector.params_map.items():
                if qk in kwargs or qk in path_params:
                    continue
                if qk in query_params:
                    try:
                        if param.is_list:
                            raw_val = query_params.getlist(qk)
                        else:
                            raw_val = query_params[qk]

                        if param.adapter is not None:
                            val = param.adapter.validate_python(raw_val)
                        else:
                            val = raw_val

                        if sanitize_xss and isinstance(val, str):
                            val = Security.sanitize_str(val)
                        kwargs[qk] = val
                    except ValidationError as err:
                        translated = Translate.format_errors(err, request=request)
                        msg = next(iter(translated[0].values()), "Invalid value") if translated else "Invalid value"
                        return _param_error(qk, msg)
                    except Exception as err:
                        return _param_error(qk, str(err) or "Invalid value")
                elif param.required and not param.is_optional:
                    return _param_error(qk, Translate.t("required", request=request, default="Field required"))
                elif param.required:
                    # ``q: Optional[str]`` without a default: inject None
                    # instead of failing with a TypeError (500).
                    kwargs[qk] = None
                elif param.default is not None:
                    kwargs[qk] = param.default
                # Missing optional/None params fall back to the Python default.

            # 5. CSRF verification BEFORE body validation, so requests without a
            # token never receive validation details (Starlette caches the
            # parsed JSON/form, the body is read only once).
            if csrf and request.method in ("POST", "PUT", "DELETE", "PATCH"):
                if not await CSRF.verify_async(request):
                    return JSONResponse(
                        {"success": False, "message": "Invalid or missing CSRF token"}, status_code=403
                    )

            # 6. Body parsing and Pydantic validation
            if active_model is not None:
                content_type = request.headers.get("content-type", "").lower()
                data: Any = {}
                try:
                    if "application/json" in content_type:
                        raw_body = await request.body()
                        if not raw_body.strip():
                            data = None if inspector.body_optional else {}
                        else:
                            data = await request.json()
                    elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
                        form = await request.form()
                        data = dict(form)
                    elif request.method in ("GET", "HEAD", "DELETE"):
                        data = dict(query_params)
                    else:
                        raw_body = await request.body()
                        if raw_body:
                            try:
                                data = await request.json()
                            except Exception:
                                data = {}
                        else:
                            data = {}

                    if sanitize_xss and data is not None:
                        data = Security.sanitize_data(data)

                    request.state.raw_data = data
                    request.state.data = data
                    if not data and inspector.body_optional:
                        request.state.data = None
                        if body_param_name:
                            kwargs[body_param_name] = None
                    else:
                        validated_body = active_model.model_validate(data)
                        request.state.data = validated_body
                        if body_param_name:
                            kwargs[body_param_name] = validated_body
                except ValidationError as val_err:
                    translated = Translate.format_errors(val_err, request=request)
                    return JSONResponse.validation_error(val_err, translated_errors=translated)
                except Exception as err:
                    Logger.warning(f"Malformed payload on {norm_path}: {err}")
                    return JSONResponse(
                        {"success": False, "message": "Malformed payload"}, status_code=400
                    )

            # 7. Query model (GET only)
            if inspector.query_model is not None and inspector.query_model_name:
                try:
                    if not query_params and inspector.query_model_optional:
                        if inspector.query_model_default is inspect.Parameter.empty:
                            kwargs[inspector.query_model_name] = None
                    else:
                        query_data = dict(query_params)
                        if sanitize_xss:
                            query_data = Security.sanitize_data(query_data)
                        kwargs[inspector.query_model_name] = inspector.query_model.model_validate(query_data)
                except ValidationError as val_err:
                    translated = Translate.format_errors(val_err, request=request)
                    return JSONResponse.validation_error(val_err, translated_errors=translated)

            # 7b. Resolve Depends(...) parameters
            dep_cleanups: List[Callable[[], Any]] = []
            if inspector.dependencies:
                dep_values, dep_cleanups, short_res = await resolve_dependencies(request, inspector.dependencies)
                if short_res is not None:
                    return short_res
                kwargs.update(dep_values)

            # 8. Execute handler (offload sync handlers to threadpool so the loop stays responsive)
            try:
                if is_wrapped_async:
                    result = await wrapped_handler(**kwargs)
                else:
                    result = await asyncio.to_thread(wrapped_handler, **kwargs)
                    if asyncio.iscoroutine(result):
                        result = await result
            except HTTPException:  # abort(): an answer, not a failure
                raise
            except Exception as e:
                Logger.error(f"Error handling route {norm_path}: {e}", exception=e)
                raise
            finally:
                if dep_cleanups:
                    await close_dependencies(dep_cleanups)

            # 9. Automatic return value casting
            if isinstance(result, Response):
                final_res = result
            elif isinstance(result, PydanticBaseModel):
                final_res = JSONResponse(result.model_dump())
            elif isinstance(result, (dict, list)):
                final_res = JSONResponse(result)
            elif isinstance(result, str):
                final_res = HTMLResponse(result)
            elif result is None:
                final_res = JSONResponse({"success": True})
            else:
                final_res = JSONResponse(result)

            for hk, hv in rl_headers.items():
                final_res.headers.setdefault(hk, hv)

            if cache_key and final_res.status_code == 200:
                _append_vary(final_res, "Accept", "X-Lila-Partial", "Cookie")
                if isinstance(result, PydanticBaseModel):
                    await Cache.set_async(cache_key, result.model_dump(), ttl=cache)
                elif isinstance(result, (dict, list, str)):
                    await Cache.set_async(cache_key, result, ttl=cache)
                elif (
                    isinstance(final_res, Response)
                    and getattr(final_res, "body", None) is not None
                    and not final_res.headers.getlist("set-cookie")
                ):
                    await Cache.set_async(cache_key, _snapshot_response(final_res), ttl=cache)

            return _apply_http_cache(request, final_res)

        route_obj = Route(norm_path, endpoint=endpoint_wrapper, methods=methods, name=name)
        self._tag_desktop(route_obj, desktop)
        self.routes.append(route_obj)

        is_in_openapi = openapi if openapi is not None else self.openapi
        if is_in_openapi:
            self.openapi_routes.append({
                "path": norm_path,
                "methods": methods,
                "summary": summary or handler.__name__.replace("_", " ").title(),
                "description": inspect.getdoc(handler) or "",
                "inspector": inspector,
                "model": active_model,
                "response_model": response_model,
                "auth": bool(auth),
                "api_key": bool(api_key),
                "roles": list(roles or ()),
                "permissions": list(permissions or ()),
                "tags": self.tags,
            })

    # Method decorators
    def get(self, path: str, **kwargs):
        def decorator(fn: Callable):
            self.add_route(path, fn, methods=["GET"], **kwargs)
            return fn
        return decorator

    def post(self, path: str, **kwargs):
        def decorator(fn: Callable):
            self.add_route(path, fn, methods=["POST"], **kwargs)
            return fn
        return decorator

    def put(self, path: str, **kwargs):
        def decorator(fn: Callable):
            self.add_route(path, fn, methods=["PUT"], **kwargs)
            return fn
        return decorator

    def delete(self, path: str, **kwargs):
        def decorator(fn: Callable):
            self.add_route(path, fn, methods=["DELETE"], **kwargs)
            return fn
        return decorator

    def patch(self, path: str, **kwargs):
        def decorator(fn: Callable):
            self.add_route(path, fn, methods=["PATCH"], **kwargs)
            return fn
        return decorator

    def route(self, path: Optional[str] = None, methods: Optional[List[str]] = None, **kwargs):
        """v1-compatible alias: ``@router.route('/x', methods=['GET', 'POST'])``."""
        def decorator(fn: Callable):
            self.add_route(path or "/", fn, methods=methods or ["GET"], **kwargs)
            return fn

        # Support ``@router.route`` without parentheses (defaults to GET).
        if callable(path):
            fn = path
            self.add_route("/", fn, methods=methods or ["GET"], **kwargs)
            return fn
        return decorator

    def _tag_desktop(self, route: Any, desktop: Any = None) -> Any:
        """Stores the desktop/web target on the route (read by lila.core.desktop)."""
        value = self.desktop if desktop is None else desktop
        if isinstance(value, str):
            value = value.strip().lower()
            if value not in ("only", "web"):
                raise ValueError("desktop must be True, False, None, 'only' or 'web'")
            value = False if value == "web" else "only"
        route.lila_desktop = value
        return route

    def websocket(self, path: str, desktop: Any = None):
        """Standard Starlette WebSocket route decorator."""
        def decorator(fn: Callable):
            norm_path = self._normalize_path(path)
            self.routes.append(self._tag_desktop(WebSocketRoute(norm_path, endpoint=fn), desktop))
            return fn
        return decorator

    ws = websocket

    def ws_hub(self, path: str, hub: Any, desktop: Any = None):
        """Mounts a WebSocketHub automatically on this path."""
        norm_path = self._normalize_path(path)

        async def _endpoint(websocket):
            await hub.handle_connection(websocket)

        self.routes.append(self._tag_desktop(WebSocketRoute(norm_path, endpoint=_endpoint), desktop))

    def spa(
        self,
        mount: str = "/app",
        meta: Optional[Dict[str, Any]] = None,
        entry: Any = None,
        root_id: str = "root",
        tailwind: bool = False,
        skeleton: Optional[str] = None,
        defaults: Optional[Dict[str, Any]] = None,
        **route_kwargs: Any,
    ) -> None:
        """Serves a React (Vite) SPA under ``mount`` with per-route SEO.

        ``meta`` keys are relative to the mount (``"login"``, ``"users/:id"``,
        ``"docs/*"``) plus ``"*"`` for defaults; values are dicts or
        ``fn(request, params)`` (sync/async) returning ``title``,
        ``description``, ``jsonld``, ``meta``, ``robots``, ``canonical``,
        ``image``, ``props``, ``status``... Route options such as ``auth=True``,
        ``roles=[...]``, ``desktop=False`` or ``cache=60`` are passed through.
        The catch-all is always matched after every other route.
        """
        from lila.core.react import make_spa_handler

        base = "/" + mount.strip("/") if mount.strip("/") else ""
        handler = make_spa_handler(
            self._normalize_path(base or "/"), meta=meta, entry=entry, root_id=root_id, tailwind=tailwind,
            skeleton=skeleton, **(defaults or {}),
        )
        route_kwargs.setdefault("openapi", False)
        before = len(self.routes)
        self.add_route(base or "/", handler, methods=["GET"], name=handler.__name__, **route_kwargs)
        self.add_route(f"{base}/{{lila_spa_path:path}}", handler, methods=["GET"],
                       name=f"{handler.__name__}_path", **route_kwargs)
        for route in self.routes[before:]:
            route.lila_catch_all = True

    def rest_crud_generate(
        self,
        model_sql: Any,
        base_route: Optional[str] = None,
        auth: bool = False,
        csrf: Optional[bool] = None,
        max_limit: int = 500,
    ):
        """Generates clean, full async REST endpoints for an ActiveRecord model.

        Writes only accept real table columns (never the primary key nor
        ``__private_fields__``), list endpoints clamp ``limit`` and database
        errors are logged instead of being returned to the client.
        When ``auth=True`` and ``csrf`` is not explicitly overridden, CSRF is
        enforced on write routes (POST/PUT/DELETE).
        """
        use_csrf = bool(auth) if csrf is None else bool(csrf)
        route_name = base_route or model_sql.__tablename__
        route_prefix = f"/{route_name.strip('/')}"
        pk_name = getattr(model_sql, "_primary_key", "id")
        private = set(getattr(model_sql, "__private_fields__", ()) or ())
        writable = {
            col.name
            for col in model_sql.__table__.columns
            if col.name != pk_name and not col.primary_key and col.name not in private
        }

        async def _payload(request: Request):
            try:
                data = await request.json()
            except Exception:
                return None, JSONResponse({"success": False, "message": "Invalid JSON body"}, status_code=400)
            if not isinstance(data, dict):
                return None, JSONResponse({"success": False, "message": "JSON object expected"}, status_code=400)
            unknown = sorted(k for k in data if k not in writable)
            if unknown:
                return None, JSONResponse(
                    {"success": False, "message": f"Unknown or read-only field(s): {', '.join(unknown)}"},
                    status_code=422,
                )
            return data, None

        readable = {
            col.name for col in model_sql.__table__.columns if col.name not in private
        }

        @self.get(route_prefix, auth=auth)
        async def list_records(
            request: Request,
            limit: int = 100,
            offset: int = 0,
            page: Optional[int] = None,
            per_page: Optional[int] = None,
            search: Optional[str] = None,
            sort: Optional[str] = None,
            order: Literal["asc", "desc"] = "asc",
        ):
            """``?page=2&per_page=20&search=ana&sort=name&order=desc`` returns
            ``paginate_async`` ({items, total, pages...}); without ``page`` a
            plain list (``limit``/``offset``) like before."""
            if sort is not None and sort not in readable:
                return JSONResponse({"success": False, "errors": [{"sort": "Unknown column"}]}, status_code=422)
            if search is not None and len(search) > 200:
                return JSONResponse({"success": False, "errors": [{"search": "Too long"}]}, status_code=422)
            if page is not None:
                size = per_page if per_page is not None else limit
                return await model_sql.paginate_async(
                    page=page, per_page=max(1, int(size)), max_per_page=int(max_limit),
                    order_by=sort, desc=order == "desc", search=search,
                )
            limit = max(1, min(int(limit), int(max_limit)))
            offset = max(0, int(offset))
            return await model_sql.get_all_async(
                limit=limit, offset=offset, order_by=sort, desc=order == "desc", search=search,
            )

        @self.get(f"{route_prefix}/{{id:int}}", auth=auth)
        async def get_record(request: Request, id: int):
            rec = await model_sql.get_by_id_async(id)
            if not rec:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return rec

        @self.post(route_prefix, auth=auth, csrf=use_csrf)
        async def create_record(request: Request):
            data, error = await _payload(request)
            if error is not None:
                return error
            try:
                created = await model_sql.insert_async(**data)
            except Exception as exc:
                Logger.error(f"REST create on {route_prefix} failed: {exc}", exception=exc)
                return JSONResponse({"success": False, "message": "Could not create record"}, status_code=400)
            return JSONResponse({"success": True, "data": created}, status_code=201)

        @self.put(f"{route_prefix}/{{id:int}}", auth=auth, csrf=use_csrf)
        async def update_record(request: Request, id: int):
            data, error = await _payload(request)
            if error is not None:
                return error
            if not data:
                return JSONResponse({"success": False, "message": "Empty payload"}, status_code=422)
            try:
                ok = await model_sql.update_async(id, **data)
            except Exception as exc:
                Logger.error(f"REST update on {route_prefix} failed: {exc}", exception=exc)
                return JSONResponse({"success": False, "message": "Could not update record"}, status_code=400)
            if not ok:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return {"success": True, "id": id}

        @self.delete(f"{route_prefix}/{{id:int}}", auth=auth, csrf=use_csrf)
        async def delete_record(request: Request, id: int):
            ok = await model_sql.delete_async(id)
            if not ok:
                return JSONResponse({"success": False, "message": "Record not found"}, status_code=404)
            return {"success": True, "deleted": True}
