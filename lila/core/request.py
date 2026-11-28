"""Lila Request Object.

Lila handlers receive Starlette's real ``Request`` instance. Re-exporting the
same class (instead of a subclass) keeps ``isinstance()`` checks in decorators,
middlewares and user code compatible.
"""

from starlette.requests import Request
from lila.core.flash import flash

Request.flash = flash  # type: ignore[attr-defined]

__all__ = ["Request"]
