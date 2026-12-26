"""``abort()``: stop a route and answer with an error, without ``try/except``.

    from lila.core.errors import abort

    company = await db.one("SELECT * FROM companies WHERE id = ?", [id]) or abort(404, "Unknown company")

API clients get ``{"success": false, "message": "Unknown company"}`` and
browsers the themed page. Any other exception is logged by ``App`` and answered
with a generic 500, so routes do not need to catch it.
"""

from http import HTTPStatus
from typing import Any, Mapping, NoReturn, Optional

from starlette.exceptions import HTTPException


class HTTPError(HTTPException):
    """Raised by :func:`abort`. ``extra`` is added to the JSON answer."""

    def __init__(
        self,
        status_code: int,
        message: Optional[str] = None,
        *,
        errors: Any = None,
        headers: Optional[Mapping[str, str]] = None,
        extra: Optional[dict] = None,
    ):
        super().__init__(status_code, detail=message, headers=dict(headers) if headers else None)
        self.errors = errors
        self.extra = extra or {}


def abort(
    status_code: int,
    message: Optional[str] = None,
    *,
    errors: Any = None,
    headers: Optional[Mapping[str, str]] = None,
    **extra: Any,
) -> NoReturn:
    """Ends the request with ``status_code``. ``message`` is shown to the client.

    ``errors`` fills the messages under each field of a form
    (``errors=[{"email": "Already registered"}]``); other keyword arguments are
    added to the JSON answer.
    """
    raise HTTPError(status_code, message, errors=errors, headers=headers, extra=extra)


def error_message(exc: Any) -> Optional[str]:
    """The message written by the project, or None for Starlette's default text."""
    detail = getattr(exc, "detail", None)
    if not detail:
        return None
    try:
        if detail == HTTPStatus(exc.status_code).phrase:
            return None
    except ValueError:
        pass
    return str(detail)


def error_payload(exc: Any, default: str) -> dict:
    payload = {**getattr(exc, "extra", {}), "success": False, "message": error_message(exc) or default}
    if getattr(exc, "errors", None):
        payload["errors"] = exc.errors
    return payload
