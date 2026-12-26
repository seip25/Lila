"""Lightweight FastAPI-style Dependency Injection for Lila routes.

    from lila.core.depends import Depends

    async def current_user(request: Request):
        user = await Session.get_async(request)
        if not user:
            return JSONResponse({"success": False, "message": "Unauthorized"}, status_code=401)
        return user

    async def get_db():
        async with connection.transaction() as session:
            yield session

    @router.get("/orders")
    async def list_orders(user = Depends(current_user), db = Depends(get_db)):
        ...

Supports:
- sync and async callables
- sync generators and async generators (cleanup after response / on error)
- nested ``Depends(...)`` inside dependencies
- per-request caching (``use_cache=True``, default)
- short-circuiting when a dependency returns a Starlette ``Response``
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable, Dict, List, Optional, Tuple

from starlette.responses import Response


class Depends:
    """Marker used as a default value in route or dependency parameters."""

    __slots__ = ("dependency", "use_cache")

    def __init__(self, dependency: Callable[..., Any], *, use_cache: bool = True):
        if not callable(dependency):
            raise TypeError("Depends(...) requires a callable")
        self.dependency = dependency
        self.use_cache = bool(use_cache)

    def __repr__(self) -> str:
        name = getattr(self.dependency, "__name__", repr(self.dependency))
        return f"Depends({name}, use_cache={self.use_cache})"


def extract_dependencies(handler: Callable) -> Dict[str, Depends]:
    """Extracts ``param_name -> Depends`` from a callable's signature."""
    deps: Dict[str, Depends] = {}
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return deps
    for name, param in sig.parameters.items():
        if isinstance(param.default, Depends):
            deps[name] = param.default
    return deps


async def _resolve_one(
    dep: Depends,
    request: Any,
    cache: Dict[Callable, Any],
    cleanups: List[Callable[[], Any]],
) -> Tuple[Any, Optional[Response]]:
    fn = dep.dependency
    if dep.use_cache and fn in cache:
        return cache[fn], None

    sig = inspect.signature(fn)
    sub_kwargs: Dict[str, Any] = {}
    for pname, param in sig.parameters.items():
        if isinstance(param.default, Depends):
            val, short = await _resolve_one(param.default, request, cache, cleanups)
            if short is not None:
                return None, short
            sub_kwargs[pname] = val
        elif pname == "request" or getattr(param.annotation, "__name__", "") == "Request":
            sub_kwargs[pname] = request

    if inspect.isasyncgenfunction(fn):
        agen = fn(**sub_kwargs)
        value = await agen.__anext__()

        async def _close_agen(g=agen):
            try:
                await g.__anext__()
            except StopAsyncIteration:
                pass
            finally:
                await g.aclose()

        cleanups.append(_close_agen)
    elif inspect.isgeneratorfunction(fn):
        gen = fn(**sub_kwargs)
        value = await asyncio.to_thread(next, gen)

        async def _close_gen(g=gen):
            def _finish():
                try:
                    next(g)
                except StopIteration:
                    pass
                finally:
                    g.close()

            await asyncio.to_thread(_finish)

        cleanups.append(_close_gen)
    elif inspect.iscoroutinefunction(fn):
        value = await fn(**sub_kwargs)
    else:
        value = await asyncio.to_thread(fn, **sub_kwargs)
        if inspect.isawaitable(value):
            value = await value

    if isinstance(value, Response):
        return None, value

    if dep.use_cache:
        cache[fn] = value
    return value, None


async def resolve_dependencies(
    request: Any,
    dep_map: Dict[str, Depends],
) -> Tuple[Dict[str, Any], List[Callable[[], Any]], Optional[Response]]:
    """Resolves all route dependencies, returning ``(values, cleanups, short_circuit_response)``."""
    values: Dict[str, Any] = {}
    cleanups: List[Callable[[], Any]] = []
    cache: Dict[Callable, Any] = {}
    for pname, dep in dep_map.items():
        try:
            val, short = await _resolve_one(dep, request, cache, cleanups)
        except BaseException:  # abort() in a dependency: close the ones already open
            await close_dependencies(cleanups)
            raise
        if short is not None:
            await close_dependencies(cleanups)
            return {}, [], short
        values[pname] = val
    return values, cleanups, None


async def close_dependencies(cleanups: List[Callable[[], Any]]) -> None:
    """Runs generator teardowns in reverse (LIFO) order."""
    for closer in reversed(cleanups):
        try:
            res = closer()
            if inspect.isawaitable(res):
                await res
        except Exception:
            pass
