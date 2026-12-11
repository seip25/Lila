"""Expiring HMAC-signed URLs for downloads, email verification and magic links.

    from lila.core.signed_url import SignedURL, signed_url_required

    url = SignedURL.sign("/files/invoice-42.pdf", expires_in=900, params={"user": 7})

    @router.get("/files/{name}")
    @signed_url_required()
    async def download(request: Request, name: str):
        ...
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import time
from functools import wraps
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from lila.core.config import ENV_CONFIG, get_secret_key
from lila.core.responses import JSONResponse


def _canonical_payload(path: str, query_items: list[Tuple[str, str]], expires: str) -> bytes:
    filtered = sorted((k, v) for k, v in query_items if k not in ("signature", "expires"))
    canonical_query = urlencode(filtered, doseq=True)
    return f"{path}?{canonical_query}&expires={expires}".encode("utf-8")


def _sign_bytes(payload: bytes, secret: Optional[str] = None) -> str:
    key = (secret or get_secret_key()).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


class SignedURL:
    """Create and verify tamper-proof expiring URLs."""

    @staticmethod
    def sign(
        path: str,
        expires_in: int = 3600,
        *,
        params: Optional[Dict[str, Any]] = None,
        secret: Optional[str] = None,
        base_url: Optional[str] = None,
        now: Optional[float] = None,
    ) -> str:
        """Signs ``path`` with an expiration timestamp and HMAC-SHA256 ``signature``."""
        parsed = urlsplit(str(path))
        query_items = list(parse_qsl(parsed.query, keep_blank_values=True))
        if params:
            for k, v in params.items():
                if v is not None:
                    query_items.append((str(k), str(v)))
        query_items = [(k, v) for k, v in query_items if k not in ("signature", "expires")]
        expires_ts = str(int((time.time() if now is None else now) + max(1, int(expires_in))))
        norm_path = parsed.path or "/"
        sig = _sign_bytes(_canonical_payload(norm_path, query_items, expires_ts), secret=secret)
        full_query = urlencode([*query_items, ("expires", expires_ts), ("signature", sig)], doseq=True)

        if parsed.scheme and parsed.netloc:
            return urlunsplit((parsed.scheme, parsed.netloc, norm_path, full_query, ""))
        prefix = (base_url if base_url is not None else str(ENV_CONFIG.get("APP_URL", "") or "")).rstrip("/")
        rel = f"{norm_path}?{full_query}"
        return f"{prefix}{rel}" if prefix and base_url is not None else rel

    @staticmethod
    def verify(
        url_or_request: Any,
        *,
        secret: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Returns True iff signature matches and URL has not expired."""
        if hasattr(url_or_request, "url"):
            raw_url = str(url_or_request.url)
        else:
            raw_url = str(url_or_request or "")
        if not raw_url:
            return False
        parsed = urlsplit(raw_url)
        query_items = parse_qsl(parsed.query, keep_blank_values=True)
        query_dict = dict(query_items)
        expires_str = query_dict.get("expires", "")
        signature = query_dict.get("signature", "")
        if not expires_str or not signature:
            return False
        try:
            expires_ts = int(expires_str)
        except ValueError:
            return False
        current = time.time() if now is None else now
        if expires_ts < current:
            return False
        expected = _sign_bytes(_canonical_payload(parsed.path or "/", query_items, expires_str), secret=secret)
        return hmac.compare_digest(signature, expected)


def signed_url_required(secret: Optional[str] = None, message: str = "Invalid or expired signed URL"):
    """Decorator enforcing a valid, unexpired ``SignedURL`` on the request."""

    def decorator(fn: Callable):
        @wraps(fn)
        async def wrapper(*args, **kwargs):
            request = kwargs.get("request") or (args[0] if args else None)
            if request is None or not SignedURL.verify(request, secret=secret):
                return JSONResponse({"success": False, "message": message}, status_code=403)
            res = fn(*args, **kwargs)
            if inspect.isawaitable(res):
                return await res
            return res

        return wrapper

    return decorator
