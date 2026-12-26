# Lila Framework v2.3.1 — Agent & Developer Reference

Lila is a lightweight full-stack Python web framework built on **Starlette**,
**Pydantic v2**, **SQLAlchemy 2.0 Async** and **Jinja2**. It targets 1–2 worker
deployments with SQLite WAL + memory cache by default, optional Redis when
reachable, and a file-cache fallback.

Requires **Python 3.10+**.

---

## 1. Project Structure

```text
Lila/
├── pyproject.toml           # Packaging, dependencies, CLI entry points
├── README.md
├── AGENTS.md
├── SECURITY.md
├── CHANGELOG.md
├── .github/workflows/tests.yml
├── lila/
│   ├── main.py              # Scaffold entrypoint
│   ├── core/                # Framework core
│   │   ├── app.py           # App, static mounts, OpenAPI, debug dashboard
│   │   ├── routing.py       # Router, typed params, cache, CSRF, SEO
│   │   ├── cache.py         # auto / memory / mmap / sqlite / redis / file drivers, counters
│   │   ├── shared_cache.py  # shared memory between workers behind CACHE_DRIVER=mmap (stdlib)
│   │   ├── depends.py       # Lightweight FastAPI-style Depends() dependency injection
│   │   ├── signed_url.py    # HMAC-SHA256 expiring signed URLs (SignedURL)
│   │   ├── webhooks.py      # HMAC-SHA256 webhook sign & verify (Lila/Stripe/GitHub)
│   │   ├── database.py      # Async engine, transactions, schema sync
│   │   ├── base_model.py    # ActiveRecord CRUD, hooks, bulk ops, cursor pagination
│   │   ├── config.py        # ConfigLoader, typed ENV_CONFIG, secret handling
│   │   ├── session.py       # signed-cookie sessions (never stores credentials)
│   │   ├── csrf.py          # signed double-submit + form/JSON support
│   │   ├── auth.py          # JWT + Argon2id/scrypt (with transparent needs_rehash)
│   │   ├── middleware.py    # Pure ASGI middlewares + decorators + X-RateLimit-*
│   │   ├── admin.py         # Admin 2.0 (project DB, default-on Google Auth 2FA, soft-delete trash)
│   │   ├── templates.py     # Jinja render, CSRF meta, partials, assets, 403/404/405/500 pages
│   │   ├── translate.py     # Pydantic error + UI localization (en/es/pt/zh)
│   │   ├── ia.py            # OpenAI/DeepSeek/Gemini (2.5-flash) + PII masking + streaming
│   │   ├── oauth.py         # Google/GitHub/Discord OAuth
│   │   ├── websocket.py     # WebSocketHub (rooms, broadcast to every worker)
│   │   ├── local_bus.py     # SSE/WebSocket messages between workers (mmap + Unix socket)
│   │   ├── errors.py        # abort(status, message): error answers without try/except
│   │   ├── files.py         # streaming uploads + WebP
│   │   ├── mailer.py        # SMTP/TLS/SSL mailer
│   │   ├── seo.py           # @seo decorator + SEO_CONFIG
│   │   ├── react.py         # react_render, router.spa meta tree
│   │   ├── vite.py          # Vite dev server / manifest tags
│   │   ├── desktop.py       # desktop/web route targeting
│   │   ├── typescript.py    # Pydantic/models -> TypeScript interfaces
│   │   ├── csp.py           # Content-Security-Policy with nonces
│   │   ├── storage.py       # local / S3-compatible file storage
│   │   ├── telemetry.py     # optional OpenTelemetry tracing
│   │   ├── desktop_bridge.py  # window.pywebview.api (dialogs, notify, updates, reports, backup, LAN)
│   │   ├── desktop_lan.py     # opt-in 0.0.0.0 LAN proxy with 6-digit OTP pairing (HTTP/SSE/WS)
│   │   ├── desktop_menu.py    # native menu bar, About, Preferences, Manual, Bug Report
│   │   ├── desktop_reports.py # opt-in desktop bug reports & telemetry
│   │   ├── controller.py    # RequestParser (v1 compatibility)
│   │   ├── exporter.py      # CSV (formula-safe, BOM)
│   │   ├── background.py    # Redis JSON tasks / Starlette fallback
│   │   ├── logger.py        # buffered date-based logs
│   │   ├── debug.py         # in-memory request history
│   │   └── ...              # security (TRUSTED_PROXIES), responses, request, two_factor (TOTP + QR SVG)
│   ├── cli/                  # Commands + interactive TTY wizards (_prompts.py) + scaffolds
│   └── resources/            # Bundled templates (incl. 403/404/405/500 & admin/two_factor.jinja)
└── docs/                     # GitHub Pages documentation
```

---

## 2. Application

```python
from app.config import DEBUG, HOST, PORT, WORKERS
from lila.core.app import App

app = App(
    routes=[router],
    debug=DEBUG,          # bool, not a string
    security=True,        # headers + traversal shield
    rate_limit=300,       # global per-IP; static assets excluded
    logging=False,
    cors=True,            # credentials are OFF by default
    gzip=True,
    openapi=True,
    debug_html=DEBUG,     # mounts /debug (GET / DELETE)
    csrf=False,           # global JSON/header CSRF; prefer route csrf=True
    csp=True,             # Content-Security-Policy with nonces (scaffold default)
    telemetry=None,       # OpenTelemetry (True / OTEL_ENABLED=true, extra [otel])
    desktop_reports=False, # opt-in bug/telemetry ingestion (web-only, app/desktop/database/reports.db)
)
```

- When `DEBUG=False`, `App._configure_server_logging()` silences `uvicorn.access`
  and raises `uvicorn`/`uvicorn.error`/`uvicorn.asgi` to `WARNING` unless
  `LILA_ACCESS_LOG=True` or `LILA_LOG_LEVEL` (or `lila run --access-log --log-level`)
  is explicitly set. Granian inherits the same `server_logging_options()`.

- `csp=True|"report-only"|{"img-src": [...], "script-src!": [...], "report-uri": ...}`:
  HTML responses get `script-src 'nonce-…' 'strict-dynamic'` (+ CSP2
  fallbacks), `object-src 'none'`, `frame-ancestors 'none'`, `base-uri 'self'`.
  Templates use `<script{{ nonce_attr }}>` / `nonce="{{ csp_nonce }}"` (a
  placeholder the middleware swaps per response, so caches/ETags stay valid;
  HTML responses lose their ETag). Inline handlers are blocked: use
  `data-onclick="globalFn"`, `data-onchange`, `data-oninput` (lila-client) or
  `addEventListener`. The Vite dev origin is allowed automatically in dev.

`App` calls `ConfigLoader.load()` itself, so importing `App` directly still reads
`.env`. `include_router(router, prefix=...)` supports prefixes and raw route lists;
list routes also appear in `/openapi.json`.

- **Error pages**: `403`, `404`, `405`, and `500` render themed HTML templates
  (`resources/html/lila/{403,404,405,500}.jinja`, overridable in project
  `resources/html/{code}.jinja`) for browsers and clean JSON payloads for
  API/AJAX requests (`_wants_json()` checks `Accept`, `X-Requested-With`,
  `X-Lila-React`, and `/api/` paths).
- **Proxy-aware real IP (`get_client_ip`)**: Trusts `X-Forwarded-For` /
  `X-Real-IP` **only** when the direct peer matches `TRUSTED_PROXIES` (defaults
  to `127.0.0.1,::1` for standard Nginx/Caddy reverse proxies; Desktop mode runs
  locally on loopback). Spoofed headers from untrusted peers are ignored.
- **Rate-limit headers**: `RateLimitMiddleware` emits `X-RateLimit-Limit`,
  `X-RateLimit-Remaining`, `X-RateLimit-Reset`, and `Retry-After` on `429`.

---

## 3. Routing

```python
from lila.core.routing import Router, seo
from lila.core.request import Request

router = Router(prefix="/api", default_cache_ttl=60)

@router.get("/items/{id:int}")
async def item(request: Request, id: int, page: int = 1, q: str | None = None):
    return {"id": id, "page": page}

@router.get("/legacy")
@seo(title="Legacy", description="...")
async def legacy(request): ...

@router.route("/old-style", methods=["GET", "POST"])   # v1 compatibility
async def old(request): ...
```

- `dict`/`list` → JSON, `str` → HTML, Pydantic → JSON, `None` → `{"success": true}`.
- Path/query values are cast from annotations (`int`, `float`, `bool`, `Enum`,
  `Literal`, lists, `Optional`, `Annotated`). Invalid values return **422**.
- Missing required query params return **422** instead of a 500.
- `model=Model` validates JSON/form bodies; the model is injected into the
  matching parameter and available at `request.state.data` (supports modules
  using `from __future__ import annotations`).
- `csrf=True`/`@csrf` accepts `X-CSRF-Token`, JSON `_csrf` or a form `_csrf`.
  Route `csrf=True` is checked before body validation.
- `cache=N` is **per identity** (cookie/Authorization fingerprint) and per
  concrete path + query; use `cache_public=True` only for public content.
- **Per-route HTTP caching (`etag`, `max_age`, `cache_control`)**: Composes
  cleanly with `cache=` / `cache_public=`. Setting `etag=True` computes a weak
  `ETag` and returns `304 Not Modified` on matching `If-None-Match` (skipped on
  CSP-nonced HTML responses). `max_age=N` or `cache_control="..."` emits
  `Cache-Control` (auto-choosing `public` vs `private` from `cache_public`).
- **Dependency injection (`lila.core.depends.Depends`)**: FastAPI-style sync,
  async, or generator/async-generator dependencies with automatic teardown and
  per-request caching (`use_cache=True`). Works seamlessly alongside typed
  params and `model=`.
- **Custom rate-limit keys**: Pass `rate_limit=(limit, window)` and optional
  `rate_limit_key=lambda req: ...` per route (defaults to proxy-aware client IP).
- **Signed URLs (`lila.core.signed_url.SignedURL`)** & **Webhooks (`lila.core.webhooks.Webhook`)**:
  HMAC-SHA256 expiring URLs (`SignedURL.sign` / `verify`) and webhook
  signing/verification supporting Lila, Stripe, and GitHub signatures with
  replay-window enforcement.
- **Rich OpenAPI 3.1**: Auto-documents `model=` request bodies, Pydantic
  `response_model=` schemas, typed path/query params, and security schemes
  (`CookieAuth`, `BearerAuth`, `ApiKeyAuth`) at `/openapi.json` & `/docs`.
- `q: Optional[str]` without a default receives `None` when missing.
- `auth=True` requires a session; API paths get 401, pages get a 303 redirect.
- On a prefixed router (`Router(prefix="/api/todos")`), `@router.get("")`
  registers `/api/todos` without a trailing slash (no 307 redirect), while
  `@router.get("/")` keeps `/api/todos/`.
- **Errors**: `abort(404, "Unknown company")` (`lila.core.errors`) ends the route:
  JSON `{"success": false, "message"}` for APIs, themed page for browsers;
  `errors=[{"field": "text"}]` fills form fields and other keywords are added to
  the JSON. `row = await db.one(...) or abort(404)`. Do not wrap routes in
  `try/except Exception`: `App` logs unexpected errors and answers a generic 500;
  an uncaught `IntegrityError` answers 409.

---

## 4. Database & Models

```python
from sqlalchemy import Column, Integer, String, func, TIMESTAMP
from lila.core.base_model import BaseModel

class Product(BaseModel):
    __tablename__ = "products"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False)
    active = Column(Integer, nullable=False, default=1)
    created_at = Column(TIMESTAMP, server_default=func.now())
```

- Async: `insert_async`, `bulk_insert_async`, `upsert_async`, `bulk_update_async`,
  `get_all_async(limit, offset, order_by, desc, select=...)`,
  `get_by_id_async`, `update_async`, `delete_async`, `count_async`,
  `paginate_async(page, per_page, order_by, ...)` → `{items, page, per_page, total,
  pages, has_prev, has_next, prev_page, next_page}` (`{{ pagination(page) }}`),
  and keyset `cursor_paginate_async(cursor, limit, order_by, desc)` → `{items,
  next_cursor, has_more}`.
- `update_if_async(id, expected, values)`: atomic compare-and-set (updates only
  while the row still holds `expected`) for single-use codes, stock, balances.
- **Model lifecycle hooks**: Override `before_insert`, `after_insert`,
  `before_update`, `after_update`, `before_delete`, `after_delete` (sync or
  async) on any `BaseModel` subclass.
- Filters: `name="x"`, `price__gte=10`, `id__in=[...]`, `name__contains="x"`,
  `__ne/__gt/__lt/__lte/__not_in/__like/__ilike/__startswith/__endswith/__isnull`.
  `search="ana"` (+ `search_fields=[...]`) ORs case-insensitive LIKEs over text
  columns (wildcards escaped, private columns never searched).
- `rest_crud_generate` / admin API lists: `?page=&per_page=&search=&sort=&order=`
  → `paginate_async` dict; without `page` a plain list (v2.0 behaviour).
- Reads use SQLAlchemy Core (dicts, no ORM objects) and never select
  `__private_fields__`. SQLite writes go through `db.write_transaction()` (one
  writer per process, no "database is locked" bursts).
- `to_dict()` returns **only loaded columns** and skips `__private_fields__`.
- Set `__private_fields__ = ("password", "token")` on models with credentials.
- Sync methods work outside an event loop (persistent loop); inside async code use
  the `_async` variants.
- `lila migrate` creates tables, adds columns, renames columns declared with
  `__renamed_columns__ = {"new": "old"}` and creates indexes; `--plan` shows the
  diff (type/NULL changes and NOT NULL columns without default are reported, not
  applied); `--drop-columns` drops removed columns; `lila migrate history`.
  `--refresh` drops tables (confirmation required unless `--yes`). Each run is
  a batch: `lila migrate rollback [--steps N] [--dry-run] [--yes]` undoes index
  and rename steps; added columns/tables only with confirmation; dropped
  columns cannot be restored. `lila.core.migrations.auto_migrate_async()` and
  `discover_and_import_models()` run safe additive migrations automatically at
  `App` startup when frozen (`sys.frozen`) or when `LILA_AUTO_MIGRATE=1`.
- Plain SQL: `await db.all(sql, [..])` → list of dicts, `await db.one(sql, [..])` →
  dict or `None`, `await db.run(sql, [..])` → `.id` / `.count` (own transaction;
  a list of lists writes many rows). `?` + list or `:name` + dict, never
  f-strings. Several writes together: `async with db.write_transaction() as tx`
  + `tx.run/one/all`. `run` also invalidates the model cache of the table. On
  PostgreSQL add `RETURNING id` to get `.id`. For reads prefer them to
  `transaction()` + `session.execute(text(...))` (many times faster on SQLite).
- `Database.from_env(**overrides)` → connected database from `DB_*`.
- SQLAlchemy SELECTs in async code: `await db.read_async(stmt, params=None)` → list of
  dicts (Core/ORM columns or `text()`), the path every model read uses. On
  SQLite short reads run in the event loop (`DB_INLINE_READ_MS=15`, read-only
  connection) and long ones move to a thread by themselves; `0` = always a
  thread. It sees committed data only: inside `transaction()` use its session.
- Cache invalidation is per process and also sent to Redis when configured; the
  model read cache defaults to `MODEL_CACHE_TTL=5` (`0` = off). Cached reads are returned as
  copies (mutating a result never changes the cache).
- Filters, `order_by` and `select` accept only table columns; an unknown filter
  raises `ValueError`. Reads default to `active=1` unless the caller explicitly
  filters on `active` (`active=0`, `active__in=[0, 1]`, etc.);
  `get_by_id_async(id, include_deleted=True)` fetches soft-deleted rows too.
  `update_async` skips soft-deleted rows unless the payload sets the active
  field (`update_async(id, active=1)` restores).
- `router.rest_crud_generate(Model, auth=True, max_limit=500)` only writes table
  columns (never the primary key or `__private_fields__`).
- **Recommendation (SQLite vs MySQL/PostgreSQL)**: keep SQLite WAL (`DB_TYPE=sqlite`)
  for desktop apps, local-first tools, and 1–2 worker sites; move to
  PostgreSQL/MySQL (`DB_TYPE=postgresql|mysql`) + `CACHE_DRIVER=redis` when
  scaling to multiple web workers (`WORKERS > 1`), high write concurrency, or
  cross-worker shared sessions/SSE/WebSockets (where complex schema changes may
  also call for SQL scripts / dedicated DB migrations).

---

## 5. Cache

- `CACHE_DRIVER=auto|memory|mmap|sqlite|redis|file`:
  - `auto` (default): `memory` with one worker and in desktop apps, `mmap` with
    more (`has_multiple_workers()`: `LILA_WORKERS` set by `lila run`/`lila dev`,
    `WORKERS`, `WEB_CONCURRENCY`, gunicorn, or being a worker process).
  - `memory`: in-process LRU, fastest for single-worker apps.
  - `mmap`: memory shared by the workers of one machine (`/dev/shm` or the temp
    folder, `CACHE_MMAP_PATH`): entries, counters, sessions and model
    invalidation. No pickle: values JSON cannot reproduce exactly (`datetime`,
    `Decimal`, tuples) and values over 1 MB stay in each worker, but their
    invalidation is shared. Emptied when the last worker stops; falls back to
    `memory` with one warning. Desktop apps never use it.
  - `sqlite`: shared cache across workers kept on disk (`CACHE_SQLITE_PATH`,
    default `app/cache/lila_cache.db`), with atomic `incr`. Async reads and
    writes that arrive together are grouped in one batch/transaction.
  - `redis`: used **only if reachable**, otherwise Lila logs once and falls back
    to memory. Best for multi-server horizontal scaling & pub/sub.
  - `file`: persistent JSON fallback (`CACHE_DIR=app/cache/data`).
- `Cache.stats()`, `incr/incr_async`, `clear(include_sessions=False)`.
- Route caches include the request identity, so authenticated pages do not leak.
- `Session` payloads over ~3 KB are stored server-side (Redis, SQLite, or
  memory) with a signed `sid:` cookie. The memory LRU evicts expired and
  non-session keys first.
- `Session.get` honours the `max_age` given to `Session.set` (stored in the signed
  cookie); pass `max_age` to `get` only to enforce a shorter lifetime.
- `CACHE_MAX_MB=64` bounds the memory driver by approximate size (sessions last).

---

## 6. Auth, Sessions, 2FA & CSRF

- `SECRET_KEY` is mandatory. If it is empty/placeholder, Lila generates a
  persistent `.lila_secret` (0600) and warns; it never signs with an empty key.
- Cookies are signed, not encrypted: **never put passwords/tokens in a session**.
  `Session.set_async` strips password-like keys and `User.to_dict` hides
  `__private_fields__`.
- `secure` cookies are enabled automatically when `APP_URL` starts with `https://`.
- `login_required`, `session_active`, `admin_required`, `rate_limit`,
  `csrf_protect`, `validate_token` and `create_decorator` are exported from
  `lila.core.middleware`.
- `PasswordHasher.needs_rehash()` transparently upgrades legacy password hashes
  on successful login (in both `lila auth` and Admin 2.0).
- Login attempts are locked after 5 failures for 5 minutes (using proxy-aware
  `get_client_ip()`); login/register/reset have per-IP throttles.
- Password reset stores only the SHA-256 hash of the token and sends email when
  SMTP is configured; in debug the URL is printed to the console.
- **Google Authenticator 2FA (`lila.core.two_factor`)**:
  - Pure-Python RFC 6238 TOTP + **offline pure-Python QR Code SVG generator**
    (zero external dependencies), replay-window protection (`verify_code_async`
    with `subject=` stored in shared `Cache`), and 8 single-use hashed recovery
    backup codes (`generate_backup_codes`; sign in with
    `use_backup_code_async(row, code)`, which spends the code atomically).
  - **Admin 2.0 (`/admin/`)**: **Enabled by default (`ADMIN_2FA=true`)**. On
    first login an admin enrolls Google Authenticator (QR SVG + backup codes)
    and verifies a 6-digit code; subsequent logins prompt for TOTP or a backup
    code. Dashboard also includes full 2FA management, soft-delete trash view
    (`?show_deleted=1` + restore), and CSRF-protected `POST /admin/logout`.
  - **User Auth (`lila auth`)**: Built directly into both Jinja2 and React
    templates (`login` -> `/login/2fa` challenge, `dashboard` 2FA security
    status badge, and `profile` Google Authenticator enroll/disable/regenerate
    backup codes).
- Admin login uses the project database and an `admins` table created through
  migrations; `/debug` is only mounted with `debug=True, debug_html=True`.
- Roles/permissions (`lila.core.permissions`): `define_roles({"admin": ["*"],
  "editor": ["posts.*"]})`, router `roles=[...]` / `permissions=[...]`,
  `@require_role`, `@require_permission`, `set_role_loader`, Jinja `can()` /
  `has_role()`. Roles come from the session user (`role`/`roles`).
- API keys (`lila.core.api_keys`): import `ApiKey` in `app/models/` so migrate
  creates `api_keys`; `ApiKeys.create_async(user_id, name, scopes, expires_days)`
  returns the token once (only SHA-256 stored); router `api_key=True|[scopes]`
  (Bearer or `X-API-Key`); `revoke_async` is immediate.
- JWT pairs: `JWT.issue_pair(payload)`, `JWT.refresh_async(token)` (rotation;
  reuse revokes the family), `JWT.revoke`, `JWT.revoke_user`; state in
  `app/data/lila_system.db`. `@validate_token`, `get_token()`, and
  `get_user_id_by_token()` reject refresh tokens.
- Global `App(csrf=True)` verifies `X-CSRF-Token`, JSON `_csrf`, and HTML form
  bodies (`application/x-www-form-urlencoded` / `multipart/form-data`) via
  `CSRF.verify_async()`.

---

## 7. Templates & Client

Page templates contain **only their HTML**. `render()` wraps them in the
default layout (`lila/base.jinja`) and builds the `<head>`:

```python
return render(
    request, "authenticated/dashboard", {"user": user},
    title="dashboard",                 # translation key or text -> "Dashboard - <TITLE_PROJECT>"
    description="Your panel",
    image="img/og.png", canonical=True, robots="noindex",
    jsonld={"@context": "https://schema.org", "@type": "WebPage"},
    meta={"theme-color": "#1a73e8"}, styles=["css/app.css"], scripts=["js/chart.js"],
    head='<link rel="preconnect" href="https://cdn.example">',   # raw, trusted
    layout=None,                       # None = default, "x/layout.jinja", False = fragment
)
```

```jinja
{# resources/html/authenticated/dashboard.jinja — no extends/blocks needed #}
<main class="max-w-7xl mx-auto p-8">
  <h1>{{ translate['welcome'] }}, {{ user.name }}!</h1>
  {{ datatable(rows, ["id", "name", ("email", "E-mail")], edit="onEdit") }}
  {{ carousel(slides, autoplay=5000) }}
</main>
```

- Precedence: `.env` defaults < `SEO_CONFIG`/`@seo` < `context` < `render()` kwargs.
  `TITLE_TEMPLATE="{title} - {project}"` formats `<title>`.
- A page may still declare `{% block head %}`/`{% block scripts %}`; they are moved
  to the layout. Templates with `{% extends %}` or `<html>` are not wrapped (v2.0.0
  templates keep working). Includes/macros are never wrapped.
- Custom layouts: `{% include "lila/head.jinja" %}` in `<head>`, `data-layout` on
  `<body>`, `[data-lila-outlet]` around `{% block content %}`.
- Head tags from `styles=`/`scripts=`/`jsonld=` carry `data-lila-head`; the SPA
  router swaps them (and `<html lang>`) on navigation and runs scripts in order.
- Every render sets a CSRF cookie and `<meta name="csrf-token">`; `Http()` reads it.
- SEO data is exposed as `page_meta` (the name `page` is free for pagination).
- `{{ form(PydanticModel, action=..., snackbar=True, redirect=...) }}` renders a
  `data-lila-form` whose inputs mirror the model rules (`EmailStr`, `min_length`,
  `ge/le`, `Literal`/`Enum`, `bool`, dates; `json_schema_extra={"ui": {...}}`).
- `ui.input/select/textarea/checkbox/button/link/alert/badge/modal`,
  `{{ pagination(page) }}`, `{{ image("img/x.jpg", widths=[480, 960]) }}`
  (WebP variants via Pillow in `public/img/_r/`).
- `datatable(data | url=..., columns, id=None, rows_per_page, search, pagination,
  edit="fnName", delete="fnName", exclude=("password","token","hash"))` — unique
  id, rows embedded as escaped JSON (or loaded with `Http(url)`), auto-initialized.
- `carousel(slides, autoplay=0, loop=True, arrows=True, indicators=True,
  item_class="basis-full")` — scroll-snap, swipe, keyboard, pauses on hover.
  Plain HTML: `<div data-carousel data-carousel-autoplay="4000">` with
  `<div data-carousel-slide>` children (track/arrows/dots generated); JS:
  `lila('carousel', {el, autoplay})` → `.next()/.prev()/.go(i)/.stop()`.
- Declarative forms: `<form action="/api/x" method="post" data-lila-form
  data-snackbar|data-toast="Title" data-redirect="/next" data-reset>` — HTML5
  validation (+ `data-match`), buttons disabled with spinner
  (`data-loading-text`, re-enabled after `data-timeout`), CSRF via `Http()`,
  `[data-message]` box, 422 `errors` under each field, `data-target`/`data-swap`,
  `data-refresh="#table"`, `data-callback="fn"`. Buttons/links:
  `data-action="/api/x" data-method="DELETE" data-confirm data-body='{...}'`.
  `data-toggle-hidden="#el"` shows/hides. APIs answer `{"success", "message"|"msg",
  "errors"?, "redirect"?, "html"?}`.
- Links inside `data-persist` elements take the server's `class`/`aria-current`
  after each navigation (active menu items stay correct).
- UI attributes (no JS needed): `data-drawer="#id"` + `data-drawer-panel
  data-orientation="left|right|top|bottom"` (`data-size`, `data-drawer-close`),
  `data-dropdown="#menu"`, `data-toggle-class` (+`data-toggle-target`),
  `data-toggle-hidden`, `data-remove`, `data-password-toggle`, `data-tab-target`,
  `data-scroll`, `data-copy` (+`data-copy-message`), `data-confirm`,
  `data-autosubmit`, `form[data-navigate]`, `data-char-count`, `data-filter`,
  `<time data-local-time data-format="relative">`, `data-toggle="theme"`,
  `data-modal-target`/`data-close-modal`. Escape closes drawers/dropdowns; SPA
  navigation closes them too. JS: `Lila.drawer(el, "open")`, `Lila.copy(text)`.
- `lila-client.js`: View Transitions, prefetch, `data-persist`, toast/snackbar,
  command palette, drawer, tabs, carousel and `ResponsiveDataTable`. Detects
  target pages with `data-layout="react"` or `[data-lila-react]` and falls back
  to full navigation so Jinja → React transitions work without `data-no-router`.
  Page scripts re-run on SPA navigation: use `var`/functions (not top-level
  `let`/`const`) and call init code directly instead of `DOMContentLoaded`.
- SSE channels and WebSocket broadcasts reach the clients of **every worker of the
  machine** without Redis (`lila.core.local_bus`, Linux/macOS, started by `App`
  with 2+ workers; messages up to 512 KB). Hubs are matched by creation order at
  import time; give `WebSocketHub("name")` to hubs created later. Several servers:
  `CACHE_DRIVER=redis`.
- `ws.js`: `lilaWS("/ws")` (relative URLs ok), auto reconnect with backoff, rooms,
  bounded offline queue; closed automatically when the SPA leaves the page unless
  `{ persist: true }`. Server side: `@hub.can_join` authorizes room joins.
- `/js/lila-client.js` and `/js/ws.js` are always served from the installed package
  (minified + compressed + ETag). The default layout loads `lila-client.js` in
  `<head>`, so inline page scripts can call `lila()`, `Http()`, `lilaSSE()`.
- SSE (`lila.core.sse`): `EventStream(request, async_gen)`, `Channel(name, history=50)`
  `.stream(request, key=None)` / `.publish(data, event, to=None)` with bounded
  `Last-Event-ID` replay on reconnect (plus Redis fan-out when configured);
  browser `lilaSSE(url).on(event, fn)` or `data-sse`, `data-sse-event`,
  `data-sse-swap`, `data-sse-toast`.
- `data-partial-target` sends `X-Lila-Partial: 1`; when `layout=None`, `render()` skips the outer layout and renders only the page fragment.
- **JinjaX-style components (`lila.core.components`)**: built-in `<x-card>`, `<x-alert>`, `<x-badge>`, `<x-button>` (variants, `href`, `action`/`method`/`confirm`), `<x-form>` (`:model` or declarative `data-lila-form`), `<x-input>`, `<x-textarea>`, `<x-select>`, `<x-checkbox>`, `<x-datatable>`, `<x-carousel>`, `<x-pagination>`, `<x-modal>`, `<x-drawer>`, `<x-theme-toggle>`, `<x-spinner>`, `<x-skeleton>`, plus custom project components in `resources/html/components/*.jinja` (with `:prop="expr"`, `attrs.merge(...)`, `slot`, `slots.<name>`), or `{{ component("card", ...) }}`. Literal values interpolate (`title="Hi {{ user.name }}"`, `data-id="{{ row.id }}"`); `title` is a prop when the component template reads `title` (`<x-card>`, `<x-modal>`, `<x-drawer>`) and an HTML attribute otherwise. Used by default in `lila auth` and `lila crud` Jinja templates.
- **Design**: use the tokens that follow the theme by themselves (`text-ink`, `text-dim`, `border-line`, `bg-soft`, `bg-surface`; no `dark:` variants), `.btn .btn-{primary,secondary,outline,ghost,danger}` (+ `btn-sm|lg|icon`), `.card`, `.form-control`, `.nav-link`, `.table-lila`. Purple only for actions and the active item; no gradients or emojis: `{{ icon("home") }}` / `<x-icon name="home" class="w-5 h-5" />` (`lila/core/icons.py`, `ICONS`). Page pieces: `<x-page-header title subtitle>buttons</x-page-header>`, `<x-app-shell :nav="[{href, label, icon}, {section}]" user logout>` (side menu, drawer on phones), `<x-auth-card title subtitle>`; `lila auth` writes the menu of the private pages in `resources/html/components/user-shell.jinja` (`<x-user-shell :user="user">`). React kit: `AppShell`, `PageHeader`, `Icon`, `TwoFactorSetup`, `RecoveryCodes`. `tailwind.jinja` and `ui.css` share the palette (`tests/test_design.py`). `window.LILA_TEXTS` overrides the texts of `lila-client.js` widgets.
- **Flash messages (`lila.core.flash`)**: `request.flash("Saved", "success")` persists via signed `_lila_flash` cookie across redirects, is consumed into `{{ flashes }}` on the next `render()`, and auto-displays as toasts in `lila-client.js`.
- **Desktop builds**: intermediate PyInstaller/icon/WiX artifacts live under `.lila/build/` and are **auto-pruned** after a successful build (unless `--keep-build` is passed), leaving only the final executable/installer in `dist/`. `lila desktop clean` removes `.lila/build/` and legacy root artifacts. Unfrozen dev preferences live in `.lila/desktop_preferences.json` instead of cluttering the project root. `DesktopBridge` also exposes `print_page()` and persists window geometry.
- **Client-side React helpers**: `lila react routes` generates `resources/react/types/routes.ts` (`ROUTES` + `apiRoute()`), and `@lila` exposes `setApiBaseUrl()` / `getApiBaseUrl()` (`VITE_API_URL`) for standalone client builds (web, mobile, desktop) pointing at a Lila API server.
- `Http(url, method, body, bodyForm, headers)` attaches CSRF via `X-CSRF-Token` header (without mutating JSON bodies/arrays), parses JSON/text and exposes `error.status`/`error.data`.
- Assets: `public()` maps `lila optimize` output and appends `?v=mtime`.

---

## 7b. React (Vite)

- `lila react init [--install] [--js]` — TypeScript by default (`tsconfig.json`,
  `vite.config.ts`, `resources/react/{main,spa}.tsx`); `--js` writes `.jsx`.
  Both get `resources/react/lila/index.tsx` (typed client) and
  `app/routes/web/react_pages.py` (never overwrites without `--force`).
  `lila react types` writes `resources/react/types/lila.ts` from Pydantic
  schemas and table models in `app/` (also run by `react dev/build` in TS projects).
  `lila react dev` runs Vite + `lila dev`; `lila react build` → `public/build`.
- `react_render(request, "Users/Show", props, title=..., description=...,
  jsonld=..., meta=..., canonical=True, robots=..., entry=None, root_id="app",
  tailwind=False, skeleton=None)` renders `resources/react/pages/Users/Show.jsx`.
  Props are public (page source): never secrets. `X-Lila-React: 1` returns the
  JSON page (`component, props, url, version, csrf, desktop, unavailable,
  head`); a different `X-Lila-Version` returns 409 + `X-Lila-Location`.
- `router.spa("/app", meta={"*": {...}, "users/:id": fn, "docs/*": {...}},
  entry=None, root_id="root", **route_kwargs)` — static segments beat `:params`
  beat `*`; values may be `fn(request, params)` (sync/async) and may set
  `props`/`status`. `X-Lila-Head: 1` returns `{head, props, url}`. SPA
  catch-alls (and fallback static mounts) are always matched last.
- Client (`@lila`): `createLilaApp({pages: import.meta.glob(...)})`,
  `createLilaSpa(App)`, `Link`, `visit`, `http` (CSRF), `useLila()`,
  `usePage()`, `useT()`, `useForm(initial)` (`field(name)`, `errors.<field>`,
  `errors._form`, `processing`, `message`, `handleSubmit(url, {redirect,
  transform, onSuccess, reset})`), `useLilaHead(pathname)`, `DesktopOnly`,
  `WebOnly`, `desktopApi()`. `react_render(translations=True|[keys])` feeds `useT()`.
- UI kit (`resources/react/components/ui`, import from `@/components/ui`;
  copied files, `lila react ui [--force]` adds/updates): `Button` (`variant`
  primary|secondary|outline|ghost|danger|success|warning|info|light|dark|link,
  `size` sm|md|lg|icon, `loading`, `href`, `url`+`method`+`confirm`),
  `buttonVariants()`, `Form` (`action`, `initial`, `redirect`, `validate`,
  `transform`, `successToast`, `form={useForm()}`) with `Input`/`Textarea`/
  `Select`/`Checkbox` bound by `name`, `SubmitButton`, `FormError`,
  `FormMessage`; `Card`, `Badge`, `Modal`, `Drawer`, `Carousel`, `Toaster` +
  `toast.success/error/info/warning`, `ThemeToggle`/`useTheme` (`lila-theme`,
  `data-theme`), `Spinner`, `Skeleton`, `PageSkeleton`, `ProgressBar`,
  `DataTable` (`rows` or `url` → `page/per_page/limit/offset/search/sort/order`,
  accepts `{items,total}`, `{data,total}` or a list; `onEdit`/`onDelete` may be
  URL patterns like `/api/users/:id`). Styles: `components/ui/ui.css` (Lila
  tokens and `.btn-*`, `.card`, `.form-control`, `.badge`, `.nav-link`, `.table-lila`).
- `@lila/auth`: `AuthProvider` (GET `/api/auth/me`, POST `/login`, `/register`,
  `/logout`), `useAuth()`, `RequireAuth` (`roles`, `redirectTo`, `page` for the
  server login page with `?next=`), `GuestOnly`; guards render only — protect
  APIs on the server. `@lila/router`: `createRouter(routes, {mode, basename})`
  (basename = `router.spa` mount), `page(() => import(...))`, `<LilaHead />`.
- `lila auth --react` — React pages `Auth/{Login,Register,ForgotPassword,
  ChangePassword,InvalidToken}` and `Account/{Dashboard,Profile}`; the route
  files are the Jinja ones with page handlers switched to `react_render`
  (`lila.cli.auth.REACT_PAGE_REPLACEMENTS`); Jinja templates are skipped. Every
  `lila auth` also adds `GET /api/auth/me` (`app/routes/web/auth/me.py`).
  `Page.layout = (page) => <Layout>{page}</Layout>` for persistent layouts.
- Dev assets come from `public/build/hot` (written by the Lila Vite plugin)
  **only when DEBUG=True**; otherwise `public/build/.vite/manifest.json` is
  required (missing → logged 500 with instructions). `VITE_DEV_SERVER`,
  `VITE_BASE`, `ASSET_URL`, `ASSET_VERSION` override the defaults.
- Jinja: `{{ vite("resources/react/islands.jsx") }}`.
- `@lila/realtime`: `useSSE(url, {events: {name: fn}})` for `Channel(...).stream`,
  `useWebSocket(url, {rooms, events})` → `{connected, emit, join, leave, on}` for
  `router.ws_hub(...)` (`{event, data}` protocol, heartbeat, backoff, offline queue).
- `@lila/desktop`: `desktop.notify/openExternal/openFile/saveFile/selectFolder/
  appInfo/checkUpdate/installUpdate/setTitle/openHelp/openAbout/openPreferences/
  openBugReport/getReportSettings/setTelemetryOptIn/sendBugReport/sendTelemetryNow/
  createBackup/lanStatus/startLan/stopLan/rotateLanOtp/revokeLanSessions`
  (no-ops on the web), `useDesktopUpdate()`.
- `lila crud --model X --react [--auth]` → `resources/react/pages/Crud/X.tsx`
  (DataTable server mode + Modal form) and a paginated API that logs errors
  (never `str(exc)`) and honours `__private_fields__`. `lila admin --react` →
  `Admin(models=[...], react=True)` with `pages/Admin/{Login,Panel}.tsx`.

## 7c. Desktop targets

- `desktop=None|True` (both), `False` (web only), `"only"` (desktop only) on
  `@router.get/post/...`, `router.websocket`, `ws_hub`, `spa` and
  `Router(desktop=...)`. Desktop mode = `LILA_DESKTOP=1` or a desktop token.
- `DESKTOP_EXCLUDE` (.env) / `LILA_DESKTOP_EXCLUDE` (baked by `lila desktop
  build --exclude/--auto-exclude`): `/payments` (path and children),
  globs `/api/*/upload`, `name:stripe_*`. Framework assets are never excluded.
- Removed routes are absent (404), not in `/openapi.json`; `App._lila_all_routes`
  keeps the full list. `lila desktop routes` previews and suggests exclusions.
- Jinja `is_desktop()`, `route_available(path)`; React `useLila().desktop`,
  `isAvailable(href)`, `<Link>` hides unavailable targets.
- Native menu bar (`lila.core.desktop_menu`, enabled by default, `--no-menu` /
  `DESKTOP_MENU=False`): File (Preferences / `DESKTOP_PREFERENCES_URL`, with
  opt-in `Anonymous diagnostics` toggle when report URL is configured; Quit),
  Edit (Undo, Redo, Cut, Copy, Paste, Select All), View (Back, Forward, Reload,
  Zoom, Fullscreen), Help (Markdown `resources/manual.md` modal with view/edit
  via `DESKTOP_HELP_FILE` / `DESKTOP_HELP_EDITABLE`, Report Bug / Issue...
  modal when `DESKTOP_REPORT_URL` / `--report-url` is configured, Updates,
  About / `DESKTOP_ABOUT`). Extend via `app/desktop_menu.py`
  (`extra_menus` / `get_menu`) or cancelable
  `lila:desktop-{about,preferences,help,report-bug}` events.
- Frozen builds (`lila desktop build`) bake `LILA_AUTO_MIGRATE="1"`,
  discovered `LILA_DESKTOP_MODELS`, and `LILA_DESKTOP_MIGRATIONS` so SQLite
  tables in the OS app-data directory are backed up (`LILA_MIGRATE_BACKUP=True`
  -> `backups/pre_migrate/`) and updated safely at startup (including versioned
  `app/migrations/*.py` scripts with `upgrade(db)` tracked in
  `lila_script_migrations`).
- **Opt-in Desktop LAN Gateway (`lila.core.desktop_lan`)**:
  - Disabled by default (`DESKTOP_LAN=False`). Enable via `--lan` on
    `lila desktop dev|build`, `.env` `DESKTOP_LAN=True` (`DESKTOP_LAN_PORT`,
    `DESKTOP_LAN_OTP_TTL`, `DESKTOP_LAN_ALLOW`, `DESKTOP_LAN_DENY`), or
    runtime `desktop.startLan()`.
  - Main desktop server stays on `127.0.0.1` + `LILA_DESKTOP_TOKEN`. The LAN
    gateway listens on `0.0.0.0`, pairs mobile/LAN devices at `/_lila/lan/pair`
    with a 6-digit OTP PIN (5-attempt lockout -> 429), issues signed
    `HttpOnly` `lila_lan` cookies tied to revocable sessions, strips client
    forwarding headers, injects `X-Forwarded-For` + `request.state.is_lan` /
    `lan_client_ip()`, and proxies HTTP, SSE, and WebSockets.
- **Desktop Bug Reports & Telemetry (`lila.core.desktop_reports`)**:
  - Disabled by default (`App(..., desktop_reports=False)`). Enable with `True`
    or dict `{prefix="/api/desktop", max_body_bytes=262144, rate_limit=(10, 60),
    retention_days=90, token=None, db_path=None, admin_auth=True}`.
  - Web-only (`desktop=False`) routes: `POST {prefix}/bug`,
    `POST {prefix}/telemetry`, `GET {prefix}/reports` (`kind`, `app_version`,
    `period_key`, `limit`, `offset`), `GET {prefix}/reports/stats` (GET routes
    require admin session or `X-Lila-Report-Token`).
  - Isolated SQLite WAL DB at `app/desktop/database/reports.db`; deduplicates
    on `UNIQUE(kind, app_version, install_id, period_key, content_hash)`
    (`201 stored` vs `200 duplicate`); streaming body cap (`413`), per-IP rate
    limit (`429`), optional `X-Lila-Report-Token` (`401`), Pydantic v2 (`422`),
    `redact_pii()`, and `BackgroundTask(prune_old_reports, ...)` deleting rows
    older than `retention_days` (default 90 days) on every upload (+ `@task`
    `prune_old_reports_task`).
  - Client: `--report-url`, `--report-token`, `--telemetry-interval` (default
    `3600`s, min `60`s) on `lila desktop dev|build` (or `.env`
    `DESKTOP_REPORT_URL`, `DESKTOP_REPORT_TOKEN`, `DESKTOP_TELEMETRY_INTERVAL`).
    Persists `anonymous_telemetry=False` (opt-in), random `install_id`, and
    `sent_hashes` in `get_data_path("desktop_preferences.json")`.

---

## 8. CLI

- **Interactive CLI Wizards (`lila/cli/_prompts.py`)**: All generator and build
  commands (`init`, `auth`, `admin`, `model`, `crud`, `react init`, `backup`,
  `seo`, `desktop build`, `deploy setup`) guide developers interactively when
  invoked in a TTY without explicit flags, and skip prompts automatically in CI,
  non-TTY tests, or when `--yes` / `-y` is passed.
- `lila init [--template web|react|auth|react-auth|full|desktop] [--yes] [--install]`
  — scaffold (+ the generators of the template); **never overwrites existing files/.env**.
- `lila dev` / `lila run` — read `.env` HOST/PORT; `run` supports `-w`,
  `--access-log/--no-access-log --log-level <level>` (silences access logs when
  `DEBUG=False` unless opted in), and `--graceful-timeout`
  (`LILA_GRACEFUL_TIMEOUT`, default `5`s so open SSE/WS tabs never block exit).
  With `-w 2` or more on Linux the app is imported once and the workers are
  forked (`lila.core.prefork`), sharing that memory: open connections and
  threads in `on_startup`, not at import time. `--no-preload` /
  `LILA_PRELOAD=False` starts separate processes. `app.run()` at the end of
  `main.py` is the same server for `python main.py` (`HOST`, `PORT`, `WORKERS`,
  `DEBUG` from `.env`; reload with `DEBUG=True`; other options go to Uvicorn).
  `lila dev` forces development mode and enables Jinja auto-reload plus an SSE
  watcher for templates/static/locales (works without `watchfiles`).
- `lila doctor`, `lila routes` — health and route introspection. On Windows `doctor` also
  checks PATH, permissions, files that pip left as administrator, the PowerShell policy and OneDrive
  (`lila/cli/windows_check.py`); `--fix` repairs without an administrator, `--desktop` adds WebView2, WiX
  and the Windows SDK. `python -m lila ...` is the same command when `lila` is not in PATH.
- `lila auth [--views all|login,register,password,dashboard,profile] [--react] [--yes]` —
  generates only the chosen views (login always); the rest has no route, file or link, and
  without `register` OAuth only accepts existing users. `lila auth user --email X
  [--reset] [--disable-2fa]` creates a user or gives access back. In `lila/cli/auth/`
  optional blocks are marked with comment lines `view:name` / `view:!name` ... `/view`.
- `lila auth`, `lila admin`, `lila model [--fields ...]`, `lila crud` — interactive
  wizards (model picker, column builder, UI stack & auth choices) + safe `main.py`
  patching (`lila/cli/_patch.py`) with backups for overwritten scaffold files.
- `lila desktop clean [--dist]` — removes `.lila/build/` and legacy root build/spec
  artifacts (`lila desktop build` also auto-prunes scratch folders unless `--keep-build`).
- `lila migrate` — tables, columns, renames, indexes; `--plan`, `--drop-columns`,
  `history`; `--refresh --yes` to drop.
- `lila optimize` — manifest consumed by `public()`; requires `rjsmin`/`rcssmin`
  for JS/CSS (otherwise it skips instead of corrupting assets).
- `lila seo` — discovers public GET routes, writes `public/sitemap.xml` and
  `public/robots.txt`; served at the site root.
- `lila worker` — SQLite task queue by default, Redis JSON tasks with
  `CACHE_DRIVER=redis` (`LILA_TASK_MODULES` allowlist, retries, dead tasks).
- `lila deploy ssh [user@host]` (`lila/cli/deploy_ssh.py` + `deploy_remote.sh`) — what
  plain `lila deploy` offers first in a terminal. Packs the project (never `.env`, databases,
  `app/data|logs|cache`, `public/uploads`, `backups`, virtualenvs; `.deployignore` adds
  patterns, `!pattern` sends one that is left out), uploads it with the system `ssh` and runs
  the script on the server: requirements in `.venv`, SQLite backup, `lila migrate`, systemd
  (created, or restarted if it exists), health check with automatic return to the earlier
  release, Nginx (`--nginx auto|update|edit|no`: `auto` keeps an existing site) and Certbot.
  Files live directly in `/var/www/<service>`; releases in `.lila/releases/`. Answers are
  remembered in `.lila/deploy.json` (no passwords). `--dry-run`, `--yes` (CI, needs a key),
  `--with-env`, `--no-migrate`, `--update-service`. `lila deploy rollback [--list|--to X]`
  does not touch the database. Real-server test: `tests/e2e/deploy_ssh.sh` (CI).
- `lila deploy --domain X` — generates systemd app/worker units, Nginx static+proxy config
  and Windows Server starter scripts in `deploy/` (`SERVICE_NAME` from `.env`).
- `sudo "$(which lila)" deploy setup` — interactive Linux install: asks (S/N)
  to set `DEBUG=False`, `HOST=127.0.0.1`, `APP_URL` (never rotates `SECRET_KEY`,
  only warns); offers `chown`/`chmod` fixes for the project, `public/` and `.env`;
  installs the systemd service, the Nginx site (rolled back if `nginx -t` fails)
  and Certbot HTTPS; health-checks the port. `--dry-run`, `--yes`.
- `lila backup [--compress]` — online SQLite backup with retention; refuses non-SQLite DBs.
- `lila css build [--watch]` / `lila css clean` — official Tailwind standalone
  binary (SHA-256 verified, no Node) → `public/css/lila.css`; used in production
  (`TAILWIND_MODE=auto|build|play`).
- `lila run --server granian [--max-rss MB]` (or `LILA_SERVER=granian`).
- `lila bench URL -c 50 -d 10 --pid N` — req/s, latency, server RSS.
- `lila worker --driver sqlite|redis`, `lila tasks stats|list|retry|purge`,
  `lila schedule list|run`, `lila i18n check [--strict]`; `lila doctor` also
  validates `.env` values, translations and the compiled CSS.
- Desktop signing/updates: `--sign-identity`/`MACOS_SIGN_IDENTITY` (+
  `--notary-profile`/`MACOS_NOTARY_PROFILE`), `--sign-cert`/`WINDOWS_SIGN_CERT`
  (password only in `WINDOWS_SIGN_PASSWORD`) or `--sign-thumbprint`;
  `--update-url https://…/latest.json` (or `DESKTOP_UPDATE_URL`) and
  `lila desktop release --version X --base-url https://…` (SHA-256 manifest,
  platforms merged). Updates are https-only and checksum-verified.
- `lila desktop build --installer auto|dmg|msi|msix [--version --publisher --bundle-id]`
  — `.dmg` via hdiutil (macOS only), `.msi` via WiX v4+ (`wix` CLI, Windows
  only; the `.wxs` is kept in `.lila/build/installer/`). The `.msi` installs for the current
  user without an administrator (`--scope user`, the default) or in Program Files (`--scope machine`,
  `DESKTOP_INSTALL_SCOPE`); Windows does not replace one with the other, so keep the scope of an app
  that is already distributed. `msix` is the package for the Microsoft Store (`makeappx` of the
  Windows SDK, `--onedir`, version 1.0.0 or more, no in-app updates) with the identity of Partner
  Center: `--store-identity`/`DESKTOP_STORE_IDENTITY`, `--store-publisher`/`DESKTOP_STORE_PUBLISHER`
  (`CN=...`), publisher name from `--publisher`/`AUTHOR_DEFAULT`. Icons: `--icon` or
  `public/icon.*`, `public/favicon.ico`, Lila logo; PNG → ICO/ICNS with Pillow.
- `lila desktop routes` — desktop/web route preview; `lila desktop dev/build
  --exclude PATTERN --auto-exclude --report-url URL --report-token TOK
  --telemetry-interval SECS` (build runs `lila react build` when
  `vite.config.js` exists; `--no-react` skips it).
- `lila react init|dev|build|status` — see 7b.
- `lila desktop dev/build` — bundles `main`, `app` (+ `app/locales`), Lila templates/assets;
  binds to `127.0.0.1`, enforces `LILA_DESKTOP_TOKEN`, enables auto-migrations in
  frozen builds, and stores data under the OS app-data directory when frozen.
  On Windows the app checks WebView2 before opening the window (`lila.core.webview2`) and offers
  the installer of Microsoft if it is missing (only run with a valid Microsoft signature).
  If `pip install "lila-framework[desktop]"` hits a write error use a project `venv`, never a
  terminal opened as administrator: it leaves files that later the user cannot read.

---

## 8b. Background work, observability & performance

- Tasks (`lila.core.tasks`): `@task(retries, timeout, backoff)` + `await fn.delay(...,
  _in=seconds)`; queue in `app/data/lila_tasks.db` (separate SQLite), atomic claim,
  backoff, dead tasks; consumed in-process (`TASKS_IN_PROCESS`, `TASK_CONCURRENCY`)
  or by `lila worker --driver sqlite`. Only `LILA_TASK_MODULES` can run by name.
- Scheduler (`lila.core.scheduler`): `@every(minutes=10)`, `@cron("0 3 * * *")`,
  `queue=True`; one leader per machine (file lock), no overlap, last runs stored.
- Emails: `Mailer.send_template(to, "welcome", ctx, queue=True)` renders
  `resources/html/emails/<name>.jinja` (extends `emails/base.jinja`, `{% set subject %}`)
  plus a text part; `Mailer.render_template` for previews/tests.
- `App(health=True)` mounts `/health` (status only) and `/health/details`;
  `App(metrics=True)` adds `/metrics` (Prometheus, no path/user labels). Details
  and metrics need `METRICS_TOKEN` (Bearer) or a direct loopback request without
  proxy headers; `METRICS_OTP=true` adds single-use codes printed in the terminal.
- Performance defaults: `App(etag=True)` (weak ETag/304 for HTML/JSON), GZip level
  5 only for dynamic responses, static text assets compressed once (or `.br/.gz`
  siblings), Jinja bytecode cache in production, `LOG_RETENTION_DAYS=30`.
- `.env` is validated (`validate_settings()`); errors are printed at startup.
- Storage (`lila.core.storage`): `STORAGE_DRIVER=local|s3` (`S3_BUCKET`,
  `S3_REGION`, `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`,
  `S3_PREFIX`, `S3_PUBLIC_URL` or presigned `S3_PRESIGN_SECONDS`); `upload(...,
  folder="avatars")` returns `url` + `key`; `storage().put_bytes_async/url_async/
  delete_async`. Extra `[s3]` (boto3).
- Telemetry (`lila.core.telemetry`): `App(telemetry=True)`/`OTEL_ENABLED=true`,
  standard `OTEL_*` variables; spans `GET /route/{template}`, SQL without
  parameters, `task <name>`; continues `traceparent`. Extra `[otel]`.
- `websockets` is a core dependency (uvicorn needs it for `ws_hub`).
- `lila.testing`: `TestClient()` (main:app), `login(client, user)`,
  `csrf_headers(client)`, `temp_database(*models)`, `override_env(**values)`.

---

## 9. Testing

```bash
python -m unittest discover -s tests -v
```

`python tests/e2e/browser_forms.py URL` types in the forms of a project (`lila auth`, and
`lila crud --model Product`) with Chrome or Edge: HTTP tests do not see a field that loses its text.

Tests cover tasks/scheduler/SSE, permissions, API keys, refresh tokens,
health/metrics access, static compression/ETag, migrations plan, UI helpers,
routing/422, cache isolation, CSRF forms, sessions, seed secrets,
schema column additions, admin coercion, deploy/backup generation, the deploy
setup wizard, auto-layout templates and component helpers, WebSocketHub,
REST CRUD, locale parity, native metrics, desktop locking/bridge/menu/reports/telemetry,
auto-migrations, quiet production logging, prefixed empty routes, soft-delete
filters and safe `main.py` patching.

---

## 10. Conventions

- Never use `bool(os.getenv("X"))`; use `ENV_CONFIG.get_bool` or `is_debug()`.
- Never search `main.py` with `find(")")`; use `lila.cli._patch.patch_main`.
- Never cache authenticated responses without an identity fingerprint.
- Never return `str(exc)` from database/admin endpoints to clients; log it.
- Never expose `password`, `token` or absolute upload paths in JSON.
- Docs must match code: examples are expected to run against the current API.
