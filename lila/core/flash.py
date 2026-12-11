"""Signed single-use flash messages for Jinja SSR + PRG redirects.

Usage in a route handler::

    request.flash("Invoice saved", "success")
    return RedirectResponse("/invoices", status_code=303)

``render()`` automatically consumes flashes into ``{{ flashes }}``, and
``lila/base.jinja`` + ``lila-client.js`` show them as toasts.
"""

from __future__ import annotations

from http.cookies import SimpleCookie
from typing import Any, Dict, List

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from starlette.types import ASGIApp, Receive, Scope, Send

from lila.core.config import ENV_CONFIG, get_secret_key

FLASH_COOKIE_NAME = "_lila_flash"
FLASH_MAX_AGE = 300
MAX_FLASHES = 20


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_secret_key(), salt="lila-flash-salt")


def _cookie_value_from_scope(scope: Scope, name: str) -> str:
    raw_cookie = ""
    for k, v in scope.get("headers", []):
        if k.lower() == b"cookie":
            part = v.decode("latin-1")
            raw_cookie = f"{raw_cookie}; {part}" if raw_cookie else part
    if not raw_cookie:
        return ""
    parsed = SimpleCookie()
    try:
        parsed.load(raw_cookie)
    except Exception:
        return ""
    morsel = parsed.get(name)
    return morsel.value if morsel is not None else ""


def _decode_flashes(raw: str) -> List[Dict[str, str]]:
    if not raw:
        return []
    try:
        items = _serializer().loads(raw, max_age=FLASH_MAX_AGE)
    except (BadSignature, SignatureExpired, Exception):
        return []
    if not isinstance(items, list):
        return []
    out: List[Dict[str, str]] = []
    for item in items[:MAX_FLASHES]:
        if isinstance(item, dict) and item.get("message"):
            out.append({
                "message": str(item["message"])[:500],
                "category": str(item.get("category") or "info")[:32],
            })
    return out


def flash(request: Any, message: str, category: str = "info") -> None:
    """Queues a flash message to be shown on the next HTML render."""
    msg = str(message or "").strip()
    if not msg:
        return
    out = getattr(request.state, "_lila_flashes_out", None)
    if not isinstance(out, list):
        out = []
        request.state._lila_flashes_out = out
    if len(out) < MAX_FLASHES:
        out.append({"message": msg[:500], "category": str(category or "info")[:32]})


def _is_prefetch_request(request: Any) -> bool:
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    if str(headers.get("x-lila-prefetch", "")).strip() == "1":
        return True
    purpose = str(headers.get("sec-purpose") or headers.get("purpose") or "").lower()
    return "prefetch" in purpose


def _is_prefetch_scope(scope: Scope) -> bool:
    for k, v in scope.get("headers", []):
        kl = k.lower()
        if kl == b"x-lila-prefetch" and v.strip() == b"1":
            return True
        if kl in (b"sec-purpose", b"purpose") and b"prefetch" in v.lower():
            return True
    return False


def get_flashes(request: Any, consume: bool = True) -> List[Dict[str, str]]:
    """Reads queued flashes from the signed flash cookie and current request state."""
    if request is None:
        return []
    if _is_prefetch_request(request):
        return []
    items: List[Dict[str, str]] = []
    cookies = getattr(request, "cookies", None)
    if isinstance(cookies, dict) or hasattr(cookies, "get"):
        raw_cookie = cookies.get(FLASH_COOKIE_NAME, "")
        if raw_cookie:
            items.extend(_decode_flashes(raw_cookie))
    pending = getattr(request.state, "_lila_flashes_out", None)
    if isinstance(pending, list) and pending:
        items.extend(pending)
    if consume and hasattr(request, "state"):
        request.state._lila_flashes_consumed = True
        request.state._lila_flashes_out = []
    return items[:MAX_FLASHES]


def _flash_cookie_header(value: str, max_age: int) -> bytes:
    secure = "; Secure" if str(ENV_CONFIG.get("APP_URL", "") or "").lower().startswith("https://") else ""
    return f"{FLASH_COOKIE_NAME}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}".encode("latin-1")


class PureASGIFlashMiddleware:
    """Persists ``request.flash()`` across redirects and clears consumed flashes."""

    __slots__ = ("app",)

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or _is_prefetch_scope(scope):
            await self.app(scope, receive, send)
            return

        had_flash_cookie = bool(_cookie_value_from_scope(scope, FLASH_COOKIE_NAME))

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                state = scope.get("state")
                if not isinstance(state, dict):
                    state = getattr(state, "__dict__", {}) if state is not None else {}
                out = state.get("_lila_flashes_out") or []
                consumed = bool(state.get("_lila_flashes_consumed"))
                if out:
                    headers = list(message.get("headers", []))
                    signed = _serializer().dumps(out[:MAX_FLASHES])
                    headers.append((b"set-cookie", _flash_cookie_header(signed, FLASH_MAX_AGE)))
                    message = {**message, "headers": headers}
                elif consumed and had_flash_cookie:
                    headers = list(message.get("headers", []))
                    headers.append((b"set-cookie", _flash_cookie_header("", 0)))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)
