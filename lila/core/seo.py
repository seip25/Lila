"""SEO helpers for Lila.

Usage::

    from lila.core.routing import seo

    @router.get("/")
    @seo(title="Home", description="Welcome", canonical="https://example.com/")
    async def home(request): ...

    # Or centrally:
    SEO_CONFIG = {"/": {"title": "Home", "description": "..."}}
"""

from functools import wraps
from typing import Any, Callable, Dict, Optional

SEO_CONFIG: Dict[str, dict] = {}


def _request_from(args, kwargs):
    req = kwargs.get("request")
    if req is not None:
        return req
    for arg in args:
        if hasattr(arg, "url") and hasattr(arg, "headers"):
            return arg
    return None


_NON_LOCALE_DICT_KEYS = frozenset({"jsonld", "json_ld", "meta", "extra_meta"})


def _is_locale_map(key: str, value: Any) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    if key in _NON_LOCALE_DICT_KEYS:
        return False
    if "@context" in value or "@type" in value:
        return False
    return all(
        isinstance(k, str) and 2 <= len(k) <= 5 and k.replace("-", "").replace("_", "").isalpha()
        and isinstance(v, str)
        for k, v in value.items()
    )


def seo(**metadata):
    """Decorator injecting ``request.state.seo`` and the template ``seo`` object."""

    def decorator(fn: Callable):
        @wraps(fn)
        async def wrapper(*args, **kwargs):
            request = _request_from(args, kwargs)
            merged: Dict[str, Any] = {}
            if request is not None:
                try:
                    path = request.url.path
                    merged.update(SEO_CONFIG.get(path, {}))
                except Exception:
                    pass
            merged.update(metadata)
            if request is not None:
                # Resolve per-language dictionaries at request time without flattening jsonld/meta.
                try:
                    from lila.core.translate import Translate

                    lang = Translate.lang(request)
                    for key, value in list(merged.items()):
                        if _is_locale_map(key, value):
                            merged[key] = value.get(lang) or value.get("en") or next(iter(value.values()), "")
                except Exception:
                    pass
                request.state.seo = merged
            result = fn(*args, **kwargs)
            if hasattr(result, "__await__"):
                result = await result
            return result

        return wrapper

    return decorator
