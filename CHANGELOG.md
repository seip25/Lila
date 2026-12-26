# Changelog

All notable changes to Lila Framework. The format follows
[Keep a Changelog](https://keepachangelog.com/).

## [2.3.1] — 2026-12-26

### Fixed

- **React sign-in (`lila auth --react`)**: the email could not be typed. A field of the React kit with its own `onChange` replaced the one of the form, so the text was lost. `Input`, `Textarea`, `Select` and `Checkbox` now run both. Projects have their own copy of the kit: run `lila react ui --force` and `lila react build`.
- **`lila desktop build`** no longer passes the `site-packages` folder to PyInstaller, which version 7 will reject.

## [2.3.0] — 2026-12-25

### Added

- **`lila doctor` finds the usual trouble of Windows**: `lila` is not in PATH, Python installed for all users, files that pip left when it ran as administrator ("Permission denied"), the PowerShell policy and projects inside OneDrive. `--fix` repairs what it can without an administrator, and `--desktop` checks WebView2, WiX and the Windows SDK. `python -m lila` works when the terminal does not find `lila`.
- **`lila desktop build --installer msix`**: the package for the Microsoft Store, with the identity of Partner Center (`DESKTOP_STORE_IDENTITY`, `DESKTOP_STORE_PUBLISHER`) and the logos drawn from the icon. The Store signs it.
- **WebView2 is checked when a desktop app opens**: if it is missing, the app offers to install it from Microsoft (before, the page was drawn by Internet Explorer).
- **`lila deploy ssh`**: uploads the project to a Linux server and starts it. It asks for the server, domain and folder the first time and remembers them (`.lila/deploy.json`, no passwords). On the server it installs the requirements, copies the SQLite database, migrates, creates or restarts the systemd service, and takes care of Nginx (an existing site is kept, or updated with `--nginx update`) and the HTTPS certificate. If the new release does not answer, the earlier one comes back by itself. `.env`, databases and uploads never leave the server or get overwritten. Plain `lila deploy` offers it first.
- **`lila deploy rollback`**: returns to the earlier release, or to another with `--to` (`--list` shows them).
- **`<x-app-shell>`** (side menu that becomes a drawer on phones), **`<x-auth-card>`**, **`<x-page-header>`** and **`<x-icon name="home">`** / `{{ icon("home") }}`: 40 SVG icons that work offline and under the CSP. In React: `AppShell`, `PageHeader`, `Icon`, `TwoFactorSetup` and `RecoveryCodes`.
- **`resources/html/components/user-shell.jinja`** (written by `lila auth`): the menu of the private pages. A link added there shows up on all of them.
- Colors that follow the theme without `dark:` classes: `text-ink`, `text-dim`, `border-line`, `bg-soft` and `bg-surface`.
- `window.LILA_TEXTS` changes the texts of tables and dialogs of `lila-client.js` (English, Spanish, Portuguese and Chinese included).
- **`Database.read_async(stmt, params)`**: runs a SELECT and returns dicts, with the same fast path as the models.
- **Workers that share memory (`lila run -w 2`, Linux)**: the app is loaded once and the workers are forked from it. Two workers of a small project went from 184 to 104 MB of real memory (PSS). Turn it off with `--no-preload` or `LILA_PRELOAD=False`; it is skipped by itself when the app starts threads while it is imported.
- **SSE and WebSocket between workers without Redis**: `Channel.publish` and `WebSocketHub.broadcast` reach the clients of every worker of the machine (Linux, macOS). Messages travel in 2 MB of shared memory and a Unix socket wakes the other workers: no threads and no polling. Before, a client only received what was published in its own worker.
- **`abort(status, message)`** (`lila.core.errors`): ends a route with an error, as JSON for APIs and as a page for browsers.
- **Plain SQL: `db.all`, `db.one`, `db.run`** (and the same methods in `transaction()` / `write_transaction()`), with `?` + list or `:name` + dict. `run` returns `.id` and `.count` and invalidates the model cache of the table. Reads take the fast path: 414 to 9,189 per second against `transaction()` + `execute(text(...))`, with 30 at the same time on SQLite.
- **`lila auth` asks which views the project needs**, or takes them with `--views login,dashboard,profile` (default `all`): `login` (always), `register`, `password` (reset by email), `dashboard`, `profile` (with 2FA). What is left out has no route, file or link, and the sign-in goes to the first private page there is. Without `register`, Google/GitHub/Discord only let existing users in (`OAuth.mount_routes(allow_signup=False)`).
- **`lila auth user`**: creates a user, sets a new password (`--reset`) or turns off 2FA for someone who lost the phone and the codes (`--disable-2fa`).
- **`lila init` and `lila deploy` ask** for what they need in a terminal: template and user views, or domain, port, service and workers. With flags or `--yes` they do not ask.
- **`app.run()`**: `main.py` ends with one line. It reloads with `DEBUG=True` and shares memory between workers in production. Older projects can replace their `main()` function with it.
- **`Database.from_env()`**: replaces the configuration block of `app/connections.py`.

### Changed

- **The `.msi` installs without an administrator**, for the user who opens it, and so do its updates. `--scope machine` (or `DESKTOP_INSTALL_SCOPE=machine`) installs in Program Files as before.
- **New look for everything Lila generates**, the same in Jinja and React: sign-in, sign-up, profile, admin, CRUD, tables, toasts, start page, error pages and `/debug`. Plain titles instead of gradients, icons instead of emojis, visible keyboard focus, and tables that turn into cards on phones.
- The admin panel is translated to the language of the visitor (it was only in English).
- `Continue with Google/GitHub/Discord` appears only when its keys are in `.env`.
- **`lila run` uses about 8 MB less** (82 to 74 MB with one worker, Linux/macOS): it replaces itself with a process without the command line tools.
- **`HTTPException`** with any status answers JSON to API clients and keeps its text on 403/404 (it was replaced by "Resource not found"). An uncaught `IntegrityError` answers 409 instead of 500.
- **`lila crud`** writes shorter API files, without a `try/except` in every route. Duplicates answer 409 (it was 400).
- **SQLite model reads**: short reads run in the event loop instead of crossing to an `aiosqlite` thread, where the threads fought for the GIL. With 30 connections and queries that are not cached: 340 to 2,240 requests per second with one worker, 1,130 to 3,470 with two. A read longer than `DB_INLINE_READ_MS` (15) moves to a thread.
- **Memory cache**: expired entries are dropped once per second, not only when the cache is full.
- **Desktop**: the window opens sooner (0.91 to 0.66 s in a test on Windows): it no longer polls the port, and the window library loads while the server starts.

### Fixed

- **Google Authenticator could not be turned on (admin and `lila auth`)**: the session drops keys named `secret`, so the enrolment page had no QR code and every code was rejected. A new administrator could not get into the panel with `ADMIN_2FA=true`. The admin is fixed by upgrading. Projects created with an earlier `lila auth` have their own copy: in `app/routes/web/authenticated/profile.py` rename the key `"secret"` to `"setup_key"` in the `Session.set_async` call of `setup_2fa` and in the two reads of `pending` in `enable_2fa`.
- **`lila auth` 2FA screens** are translated (en, es, pt, zh); `lila doctor` warned about 25 missing texts in every new project.
- **WebSocket with Redis and several hubs**: a broadcast of one hub also reached the clients of the other hubs.
- **`Depends`**: when a dependency failed, the generators already open were not closed.
- **Desktop shutdown**: closing the window ended the process before `on_shutdown` ran and the database was closed. This applies to `lila desktop dev` and to new builds. The app can also be opened again as soon as it has closed its database; before the process ended, a new start was ignored.
- **Model cache**: a read that started before a write could store its old result after it, and the next reads got it for up to `MODEL_CACHE_TTL` seconds.
- **`MODEL_CACHE_TTL=0`** turns the model cache off; it was treated as 5.
- **SSE `Channel`**: channels created per user or per order (`Channel(f"user:{id}")`) stayed in memory for ever, with one thread each when Redis was used. The last 1,000 with `history` are kept for clients that reconnect.
- **`lila.__version__`** matches the package version, and `lila init` writes that version in `requirements.txt` (it was `>=2.2.0`, which does not have what a new project uses).

### Upgrade notes

- **Desktop apps already distributed as `.msi`**: keep `DESKTOP_INSTALL_SCOPE=machine` in `.env`. Windows does not replace an installation in Program Files with one of the user, and both would stay. The other option is to uninstall the earlier version first; the data is kept.
- Projects keep their own copies of the pages. For the new look run `lila admin` again (it keeps a `.bak` of each file), `lila auth` for the user pages and `lila react ui --force` for the React kit. Without that the old pages keep working.

## [2.2.10] — 2026-12-24

### Added

- **`CACHE_DRIVER=mmap`**: memory shared by the workers of one machine, with the standard library only. Cache entries, rate limits, 2FA replay windows, server-side sessions and model invalidation are one for all of them. Survives killed or frozen workers, a full `/dev/shm` and a deleted file; falls back to per-process memory with one warning.
- **`CACHE_DRIVER=auto`, the new default**: `memory` with one worker and in desktop apps (no change), `mmap` with two or more. Projects with `CACHE_DRIVER="memory"` in `.env` keep it: change it to `auto` to share the cache between workers.
- **`BaseModel.update_if_async(id, expected, values)`**: atomic compare-and-set.
- **`TwoFactor.use_backup_code_async(row, code)`**: verifies and spends a recovery code in one step.

### Changed

- **`CACHE_DRIVER=sqlite`**: async reads and writes that arrive together travel in one batch and one transaction. In a benchmark with 2 workers, requests with a rate limit went from about 4,000 to 12,000-13,000 per second and their p99 from 740 ms to 8-32 ms.

### Fixed

- **2FA recovery codes (admin and `lila auth`)**: parallel requests could use the same code several times, and codes already spent could become valid again when two different ones were used at once. Projects created with an earlier `lila auth` have their own copy of the route: in `app/routes/web/auth/login.py` replace `TwoFactor.verify_backup_code(...)` and the `User.update_async(...)` that follows with `valid = await TwoFactor.use_backup_code_async(user, code)`.
- **SQLite files opened by several workers at once** (cache, tasks and tokens, desktop reports): the first start could fail with `database is locked`, because SQLite does not wait while it switches a new file to WAL.
- **Model cache with several workers**: a write in one worker is visible in the others at once with `auto`/`mmap`; before, they could answer with old data for up to `MODEL_CACHE_TTL` seconds.

- **Admin 2.0 dashboard (`/admin`)**: answers again without `LILA_LOG_DIR`. `DEFAULT_LOG_DIR` was `None`, so reading the logs raised a `TypeError` (500).
- **2FA replay protection (`TwoFactor.verify_code_async`)**: a TOTP code is claimed with one atomic `Cache.incr_async`. Parallel requests on different workers could reuse the same code with `CACHE_DRIVER=redis` or `sqlite`.
- **Worker warnings (`lila run -w N`, `lila deploy`, `lila deploy setup`)**: no warning with `CACHE_DRIVER=sqlite`, which is shared between workers. With `memory` or `file` they suggest `auto` or `redis`.
- **React 2FA setup (`lila auth --react`, `lila admin --react`) and React admin logout**: they called `http.post()`, which the `@lila` client does not have, so the buttons failed and `tsc` reported an error.
- **CI**: the test job installs the `dev` extra; `starlette.testclient` needs `httpx`.
- **Tests**: the S3 upload test sends a valid PNG header, and the React admin tests close the default database they open (it broke the `/health` tests).

## [2.2.9] — 2026-11-28

### Fixed

- **Desktop builds (`lila desktop build`)**: every `--add-data` source (`public`, `resources`, the staged resources, `app/locales`, the help file), `--icon`, `--paths` and the bootstrap script are passed as absolute paths. Since 2.2.7 the spec lives in `.lila/build/spec/` and PyInstaller resolved the relative sources against it, so every build failed with `Unable to find '.lila/build/spec/public'`.
- **`<x-*>` components (`lila.core.components`)**: `title="..."` reaches the component as a prop when its template reads `title` (`<x-card>`, `<x-modal>`, `<x-drawer>` rendered an empty heading and a tooltip on the whole element) and stays an HTML attribute otherwise (`<x-button title="tip">`). Literal props and attributes now interpolate Jinja like plain HTML attributes (`title="Hi {{ user.name }}"`, `data-id="{{ row.id }}"`).
- **`<x-input password-toggle>`**: the 👁 button works; `data-password-toggle` without a selector now toggles the password input next to it (`lila-client.js`).
- **`<x-form class="space-y-6">`** no longer adds the default `space-y-4` next to the caller's spacing.
- **Route cache (`cache=N`)**: cached `Response` objects keep their exact bytes (stored base64; binary bodies were decoded as UTF-8 and lost bytes), status and headers (`Content-Disposition`, `Cache-Control`, custom headers). Entries written by 2.2.8 are still read.
- **Soft-delete filters on sync connections (`BaseModel.get_all`)**: explicit `active=0` / `active__in=[...]` filters are honoured again instead of being combined with `active=1` (regression from 2.2.8).
- **`lila react routes`**: colliding route names are suffixed with the path (`api_list.admin_api_orders`) instead of being silently dropped from `ROUTES` from the third collision on (e.g. `Admin(models=[User, Product, Order])`). The 2.2.8 `get.api_list` keys are renamed.
- **`lila crud` APIs**: the request body is required, so `POST {}` returns 422 instead of a 500 (`AttributeError` on `request.state.data`); NOT NULL columns without default are required fields in `<Model>Create` and `required` inputs in the Jinja form; `PUT {}` answers 422 `Nothing to update`.
- **Static mounts (`LilaStaticFiles`)**: `/css/*`, `/fonts/*` and `/build/*` answer 404 instead of a 500 `RuntimeError` while the folder does not exist yet (React/desktop templates).
- **`lila auth` scaffold**: `login`, `register`, `profile` and `delete-account` use route-level `csrf=True`, so requests without a token get 403 before body validation instead of a 422 with validation details.
- **`/favicon.ico`** answers `304 Not Modified` to a matching `If-None-Match`.
- **`lila init --template full`** no longer leaves `app/routes/admin/index.py.bak` in a fresh project.

## [2.2.8] — 2026-11-28

### Added

- **Full Built-in Jinja `<x-*>` Component Library (`lila/resources/html/lila/components/`)**:
  - Added `<x-button>` (variants, sizes, `href`, `action`/`method`/`confirm`/`loading-text`), `<x-input>` (label, error, `password-toggle`, `match`), `<x-textarea>` (`char-count`), `<x-select>`, `<x-checkbox>`, `<x-form>` (supports both `:model="PydanticModel"` and declarative `data-lila-form` with `toast`/`redirect`/`reset`/`confirm`/`target`), `<x-datatable>`, `<x-carousel>`, `<x-pagination>`, `<x-modal>`, `<x-drawer>`, `<x-theme-toggle>`, `<x-spinner>`, and `<x-skeleton>`.
  - Added hyphenated-to-underscore component filename fallback (`<x-theme-toggle />` -> `theme_toggle.jinja`).
- **Updated Default CLI Scaffolds (`lila auth`, `lila crud`)**:
  - `lila auth` Jinja templates (`login`, `register`, `dashboard`, `profile`, `forgot-password`, `change-password`, `invalid-token`) and `lila crud` HTML views now use `<x-card>`, `<x-form>`, `<x-input>`, `<x-button>`, `<x-modal>`, `<x-badge>`, and `<x-theme-toggle>` out of the box.

## [2.2.7] — 2026-11-28

### Added

- **JinjaX-style Components (`lila.core.components`)**:
  - Use `<x-card>`, `<x-alert>`, `<x-badge>` or custom templates in `resources/html/components/*.jinja` with `:prop="expr"`, boolean flags, `attrs.merge("...")`, default `slot`, named `<x-slot name="footer">...</x-slot>`, and `{{ component("card", ...) }}`.
- **Flash Messages for Jinja (`lila.core.flash`)**:
  - Added `request.flash(message, category="info")` backed by a signed single-use `_lila_flash` cookie (`PureASGIFlashMiddleware`), exposed as `{{ flashes }}` in `render()` and automatically rendered as toasts by `lila-client.js`.
- **Real Partial Rendering**:
  - Requests carrying `X-Lila-Partial: 1` (with `layout=None`) skip rendering `lila/base.jinja` and return only the page fragment.
- **Clean Desktop Build Workspace & UX (`lila.cli.desktop`, `lila.cli.installers`, `lila.core.desktop_bridge`)**:
  - Moved PyInstaller `_desktop_entry.py`, `work/`, `spec/`, `stage/`, `icons/`, and WiX `.wxs` artifacts into `.lila/build/` so project roots stay clean and `dist/` only receives the final installer when `--installer` is used.
  - `--installer msi|dmg|auto` now defaults to `--onedir` (faster startup, fewer AV false positives); added `--clean/--no-clean` for incremental PyInstaller builds; excluded unused GUI/dev toolkits and raw `resources/react/` source when `public/build` exists.
  - Added `DesktopBridge.print_page()` and automatic persistence of desktop window width/height/position across restarts.
- **Client-Side React Route Helpers (`lila react routes`, `@lila`)**:
  - Added `lila react routes` (also updated by `lila react types` / `dev` / `build`) generating `resources/react/types/routes.ts` (`ROUTES` + `apiRoute()`).
  - Added `setApiBaseUrl()` / `getApiBaseUrl()` (`VITE_API_URL`) in `@lila` so standalone client builds (web, mobile, desktop) can point `http()` at a remote Lila API server without mixing React and backend rendering.

## [2.2.6] — 2026-11-28

### Security

- **Global CSRF middleware (`App(csrf=True)`)**: now verifies HTML form submissions (`application/x-www-form-urlencoded` and `multipart/form-data`) via `CSRF.verify_async()` instead of skipping them.
- **JWT access-token helpers (`lila.core.auth`)**: `get_token()` and `get_user_id_by_token()` now reject `typ="refresh"` tokens with HTTP 401.
- **Cross-platform path-traversal check (`Security.is_safe_path`)**: uses `posixpath.normpath` so `../secret.txt` and `..\\secret.txt` are reliably rejected on Windows as well as POSIX.
- **Desktop notifications (`desktop_bridge.notify`)**: formats Windows PowerShell balloon notification strings as escaped single-quoted literals to prevent `$()` / variable expansion.
- **Desktop LAN gateway (`lila.core.desktop_lan`)**: normalizes paths (including URL-encoded `..` and backslashes) before evaluating allow/deny rules, rejects conflicting `Content-Length` headers, bounds pairing body reads with timeouts, and prunes expired LAN sessions.

### Fixed

- **Redis Pub/Sub (`sse.py`, `websocket.py`, `cache.py`)**: pub/sub listeners now use a dedicated client with `socket_timeout=None` and `get_message(timeout=1.0)` plus clean connection teardown, preventing 0.75s timeout drops and leaked sockets.
- **WebSockets (`lila.core.websocket`)**: `ping`/`pong` replies now go through `_send()` under the per-connection lock, `_send()` no longer recreates locks for disconnected clients, and async `on_disconnect` tasks are tracked.
- **Sessions (`lila.core.session`)**: `max_age=0` now expires immediately, and `delete_async("session")` also clears the legacy `"auth"` fallback cookie and its server-side cache entry.
- **Observability & Routing (`app.py`, `routing.py`)**: `/health`, `/health/details`, and `/metrics` are appended ahead of root SPA catch-alls; route `cache=N` now caches `Response` bodies (`render()` / `react_render()`) and includes `Accept`, `X-Lila-Partial`, and `X-Lila-React` in the cache key.
- **Static files & Uploads (`static.py`, `files.py`)**: compressed static responses emit RFC-valid quoted ETags (`"hash-gzip"`) with `304 Not Modified` support; remote uploads validate request method/content-type before creating temp directories and always clean them up on early errors.
- **Cache, DB, BaseModel & Migrations (`cache.py`, `database.py`, `base_model.py`, `migrations.py`)**: fixed `BaseModel.get_by_id()` sync `NameError`, escaped `%`/`_` wildcards in `__contains`/`__startswith`/`__endswith`, fixed `run_deduplicated()` early pop on cancellation, keyed SQLite write locks via `WeakKeyDictionary`, auto-connected in `migrations.apply_async()`, fixed file-cache `incr()` TTL preservation & thread-safe temp files, and enforced memory eviction on oversized overwrites.
- **Jinja, UI & Client-Side React (`templates.py`, `ui.py`, `react.py`, `vite.py`, `lila/index.tsx`)**: fixed `public()` manifest cache key, returned `Markup` from `asset()`, ignored `<html>` inside Jinja comments/inline snippets when auto-wrapping, added `id`-scoped field prefixes and static Tailwind grid classes in `render_form()`, preserved multi-value query params in `render_pagination()`, allowed dotted SPA paths in `make_spa_handler`, included `styles`/`scripts` in `_head_payload`, cached `default_entry()` in production, and added `AbortController` race protection + CSRF meta sync + safe `history.state` fallback in React `PagesApp`.
- **Desktop Mode (`desktop_bridge.py`, `desktop_menu.py`, `desktop_reports.py`, `lila/cli/desktop.py`, `config.py`)**: fixed Linux `XDG_DATA_HOME` app subdirectory, retained frozen single-instance lock handles on Linux/macOS and closed duplicate handles on Windows, baked `DB_NAME` into frozen builds, cleaned fallback browser temp profiles, allowed `http://localhost` in `download_verified`, handled `install_update()` Promise errors in the update modal, offloaded `desktop_reports` admin queries to `asyncio.to_thread`, and fixed build output path reporting.

## [2.2.4] — 2026-11-23

### Added

- **Opt-in Desktop LAN Gateway with OTP Pairing** (`lila.core.desktop_lan`):
  - Keeps desktop servers strictly bound to `127.0.0.1` behind
    `LILA_DESKTOP_TOKEN`, and exposes an opt-in LAN reverse proxy (`0.0.0.0`)
    for mobile/QR pairing or local Three.js/game peers (`--lan`, `--lan-port`,
    `--lan-otp-ttl`, or `.env` `DESKTOP_LAN=True`).
  - Pairs devices via `/_lila/lan/pair` using a time-limited 6-digit OTP PIN
    (with 5-attempt lockout), sets a signed `HttpOnly` `lila_lan` cookie tied to
    revocable sessions, strips client-spoofed forwarding headers, injects
    trusted `X-Forwarded-For`, `request.state.is_lan` / `lan_client_ip()`,
    supports `DESKTOP_LAN_ALLOW` / `DESKTOP_LAN_DENY`, and proxies HTTP, SSE, and
    WebSockets seamlessly.
  - Added runtime controls to `DesktopBridge` and `@lila/desktop`:
    `desktop.lanStatus()`, `desktop.startLan()`, `desktop.stopLan()`,
    `desktop.rotateLanOtp()`, `desktop.revokeLanSessions()`, and
    `desktop.createBackup()`.
- **Pre-Migration Hot SQLite Backups & Versioned Migration Scripts**
  (`lila.core.migrations`):
  - Before applying schema changes or migration scripts on existing SQLite
    databases, `lila migrate` and frozen `auto_migrate_async()` automatically
    take a hot `sqlite3.Connection.backup()` into `backups/pre_migrate/` with
    configurable retention (`LILA_MIGRATE_BACKUP=True`,
    `LILA_MIGRATE_BACKUP_KEEP=10`).
  - Added ordered Python migration scripts in `app/migrations/*.py`
    (`upgrade(db)`, sync or async), tracked in `lila_script_migrations`, shown
    in `lila migrate --plan`, and bundled automatically into desktop builds via
    `LILA_DESKTOP_MIGRATIONS`.

## [2.2.3] — 2026-11-23

### Fixed

- **Clean SSE & Uvicorn shutdown (no hanging process on open browser tabs)**:
  - `lila run`, `lila dev`, scaffolded `main.py`, and `lila desktop dev|build`
    now pass `timeout_graceful_shutdown` (`LILA_GRACEFUL_TIMEOUT`, default
    `5`s, overridable via `--graceful-timeout`) to Uvicorn so open SSE/WebSocket
    tabs never block `Ctrl+C` or service restarts indefinitely.
  - Added cooperative `signal_shutdown()` / `reset_shutdown()` /
    `is_shutting_down()` in `lila.core.sse`, wired into `App` lifecycle and CLI
    runners, and suppressed noisy `asyncio.CancelledError` tracebacks on stream
    close in `EventStream` and `_dev_reload_endpoint`.
- **`from __future__ import annotations` in route modules**: `RouteInspector`
  now resolves postponed string annotations via `typing.get_type_hints()` (with
  fallback promotion when `model=` is explicitly passed), preventing false
  `422 data: Field required` errors on Pydantic body parameters.
- **Dual-targeted routes on the same path**: `App._apply_targets` no longer
  marks a path as unavailable when one handler is `desktop=False` and another
  active handler on the same path is `desktop="only"` (e.g. web `/` vs desktop
  `/`).

## [2.2.2] — 2026-11-23

### Added

- **Opt-in Desktop Bug Reports & Anonymous Telemetry** (`lila.core.desktop_reports`):
  - `App(..., desktop_reports=True | {...})` mounts `POST /api/desktop/bug`,
    `POST /api/desktop/telemetry`, `GET /api/desktop/reports`, and
    `GET /api/desktop/reports/stats` (disabled by default, tagged `desktop=False`
    so `.exe` builds exclude them and `lila desktop routes` shows them).
  - Isolated SQLite WAL database in `app/desktop/database/reports.db` with
    unique deduplication on `(kind, app_version, install_id, period_key, content_hash)`.
  - Security hardening: streaming 256 KB body-size limit (`413`), per-IP rate
    limiting (`429`), strict Pydantic validation (`422`), optional
    `X-Lila-Report-Token` auth (`401`), PII redaction, and automatic
    background retention pruning (`retention_days=90`) on every upload.
  - Native Desktop menu `Help -> Report Bug / Issue...` + opt-in
    `Anonymous diagnostics` toggle in `File -> Preferences...`, `DesktopBridge`
    methods, `@lila/desktop` TypeScript helpers, `--report-url` /
    `--report-token` / `--telemetry-interval` flags on `lila desktop dev|build`,
    and periodic `DesktopTelemetryScheduler`.
- **Automatic safe migrations for Desktop `.exe`**: `auto_migrate_async()`
  discovers `app.models.*` inside PyInstaller bundles (`LILA_DESKTOP_MODELS` /
  `pkgutil`) and applies safe schema operations (`create_table`, `add_column`,
  `rename_column`, `create_index`) on startup when `sys.frozen` or
  `LILA_AUTO_MIGRATE=1`.

### Fixed

- `lila init` no longer copies internal `resources/react_scaffold/` into new projects.
- `lila-client.js` (and `.min.js`) now triggers a full browser navigation when
  clicking links from Jinja pages to React pages (`data-layout="react"`),
  preventing blank screens without needing `data-no-router`.
- `Router(prefix="/api/x")` + `@router.get("")` now resolves to `/api/x`
  without a trailing slash (eliminates `307 Temporary Redirect` responses).
- `BaseModel._read_stmt` / `count_async` now respect explicit `active=0` (or
  `active__*`) filters and support `get_by_id_async(..., include_deleted=True)`.

## [2.2.1] — 2026-11-23

### Fixed

- Silence Uvicorn/Granian `INFO` and HTTP access logs in the terminal when
  `DEBUG=False` (`App(debug=False)`, `python main.py`, `lila run`, and direct
  `uvicorn main:app` launches). Added opt-in `LILA_ACCESS_LOG` /
  `LILA_LOG_LEVEL` settings and `--access-log` / `--log-level` options on
  `lila run`.

## [2.2.0] — 2026-11-21

### Security, CRUD/admin in React, real-time, desktop releases and infrastructure

### Added

- **Content-Security-Policy**: `App(csp=True|"report-only"|{...})` with a
  per-response nonce and `'strict-dynamic'` (route caches and ETags keep
  working: templates write a placeholder the middleware fills). Framework
  templates, Swagger, the React shell and Vite tags carry the nonce; new
  projects enable it. Use `<script{{ nonce_attr }}>` for inline scripts and
  `data-onclick="fn"` / `data-onchange` / `data-oninput` instead of inline
  handlers (`button[data-toast]` too).
- `lila-client.min.js` / `ws.min.js` ship in the package and are served when
  `rjsmin` is not installed (`python -m lila.core.static` regenerates them).
- **CRUD/admin**: `search=`/`search_fields=` in `get_all_async`/`count_async`/
  `paginate_async`; `rest_crud_generate` and the admin API accept
  `?page=&per_page=&search=&sort=&order=`; `lila crud --react` (DataTable +
  Modal form) and `--auth`; `lila admin --react` (dashboard, CRUD for every
  model, export, cache/logs).
- **Templates**: `lila init --template web|react|auth|react-auth|full|desktop`
  with `--yes` and `--install`.
- **Real-time React hooks** (`@lila/realtime`): `useSSE`, `useWebSocket`
  (rooms, heartbeat, reconnect with backoff, offline queue).
- **Desktop**: code signing (`codesign` + notarization, `signtool`), in-app
  updates (`--update-url`, `lila desktop release` → `latest.json` with SHA-256,
  `useDesktopUpdate()`), bridge `notify`, `open_external`, `app_info`,
  `set_title` (`@lila/desktop`).
- **Migrations**: batches and `lila migrate rollback [--steps] [--dry-run] [--yes]`.
- **Storage**: `STORAGE_DRIVER=local|s3` (AWS, R2, MinIO, Spaces), presigned
  or CDN URLs; `upload(..., folder=)`. Extra `[s3]`.
- **OpenTelemetry**: `App(telemetry=True)` / `OTEL_ENABLED` — HTTP spans by
  route template, SQL spans without parameters, task spans, `traceparent`.
  Extra `[otel]`.
- CI: lint (syntax/undefined names for Python 3.10), `lila --help`, and a
  React job (TS and JS) that scaffolds, typechecks, builds and smoke-tests.

### Fixed

- The `lila` CLI crashed with a SyntaxError on Python 3.10/3.11 (backslashes
  inside f-string expressions in `lila/cli/deploy.py`).
- WebSockets returned 404 on a default install: uvicorn had no WebSocket
  library. `websockets` is now a dependency and `lila doctor` checks it.
- `lila crud` generated APIs that returned `str(exc)` to clients and ignored
  `__private_fields__`; errors are now logged and private columns respected.
- New projects defaulted `VERSION_PROJECT` to the framework version; it is
  now `1.0.0` (your app's version, used by desktop builds).

### React, desktop targets and fixes

### Added

- **React (Vite)**: `lila react init|dev|build|status`; `react_render(request,
  "Page", props, title=, description=, jsonld=, meta=, canonical=...)` with
  client navigation (`<Link>`, `visit`, JSON pages, `<head>` swap, history,
  409 reload on new builds); `router.spa("/app", meta={...})` for React Router
  apps with per-route meta (dicts or sync/async callables, `useLilaHead`);
  `{{ vite("entry.jsx") }}` for Jinja pages. Dev uses the Vite server through
  `public/build/hot` (only with `DEBUG=True`); production reads
  `public/build/.vite/manifest.json` (CSS, modulepreload, hashed scripts).
- **Desktop targets**: `desktop=False` / `desktop="only"` on routes, websockets
  and `Router(...)`; `DESKTOP_EXCLUDE` patterns (`/x`, globs, `name:`);
  `lila desktop build|dev --exclude --auto-exclude` (patterns baked into the
  executable); `lila desktop routes`; removed routes are 404, hidden from
  OpenAPI and exposed to React (`<WebOnly>`, `<DesktopOnly>`, `isAvailable`) and
  Jinja (`is_desktop()`, `route_available()`). `lila desktop build` runs the
  React build first; `--width/--height`.
- `lila doctor` checks React assets and a stale `public/build/hot`.
- **TypeScript by default**: `lila react init` writes `.tsx`, `tsconfig.json`
  (strict) and `vite.config.ts`; `--js` keeps `.jsx`. The `@lila` client is
  typed (`Page`, `Head`, `HttpError`, `LinkProps`...) and shared by both.
- `useForm(initial)` (CSRF, `processing`, per-field 422 errors, `transform`,
  `redirect`), `useT()` with `react_render(translations=True|[keys])`.
- `lila react types` → `resources/react/types/lila.ts` from Pydantic schemas and
  models in `app/` (private fields excluded); refreshed by `react dev/build`.
- React pages reload when the Python dev server restarts.
- `lila auth --react`: login, register, forgot/reset password, invalid token,
  dashboard and profile as React pages over the same JSON endpoints, throttles
  and lockouts; `OAuth.configured_providers()`.
- **React UI kit** copied into `resources/react/components/ui` (editable, Lila
  palette and classes, dark mode shared with Jinja via `lila-theme`): Button
  (variants/sizes/loading, `url` actions), Form/Input/Textarea/Select/Checkbox/
  SubmitButton/FormError/FormMessage (`validate`, 422 per field), Card, Badge,
  Modal, Drawer (native `<dialog>`), Carousel, Toaster/toast, ThemeToggle/
  useTheme, Spinner/Skeleton/PageSkeleton/ProgressBar and DataTable (search,
  sort, pagination, edit/delete, server mode compatible with `paginate_async`);
  `lila react ui [--force]`.
- `@lila/auth` (`AuthProvider`, `useAuth`, `RequireAuth` with roles and
  `?next=` redirects, `GuestOnly`), `@lila/router` (`createRouter`
  browser/hash/memory, lazy `page()`, `LilaHead`); `lila auth` adds
  `GET /api/auth/me` (public fields + roles, `no-store`) and
  `permissions.resolve_roles`. `<Link activeClassName exact>` sets
  `aria-current`; `lila:navigate-start/end` events.
- `lila desktop build --installer auto|dmg|msi`: macOS `.dmg` (hdiutil, with an
  Applications link) and Windows `.msi` (WiX v4+: Program Files, Start
  menu/desktop shortcuts, icon, in-place upgrades); `--version`,
  `--publisher`, `--bundle-id`; icons auto-detected and converted with Pillow.

### Fixed

- `public("css/lila.css")` resolved to `/css/lila.css`, which was never served:
  the compiled Tailwind CSS (and any other `public/<dir>`) 404'd in
  production. Top-level `public/` directories are now served at the root as
  fallbacks (matched after application routes).
- Desktop builds did not bundle the project's `app/locales/*.json`.
- `lila react types` discovers modules in folders without `__init__.py`.
- The JSON fallback without orjson produced spaced output (different SSE
  payloads/ETags than with orjson).
- Static prefixes for rate limiting/cache headers include `/css`, `/fonts`, `/build`.

### Performance, background work and security

### Added

- **Performance**: `lila css build` (official Tailwind standalone binary,
  SHA-256 verified, no Node) with `TAILWIND_MODE`; `LilaStaticFiles` serves
  `.br`/`.gz` siblings and compresses text assets once; minified + compressed
  `/js/lila-client.js` and `/js/ws.js` (94 KB → 19 KB); `App(etag=True)` weak
  ETag/304; `CACHE_MAX_MB`; Jinja bytecode cache; `LOG_RETENTION_DAYS`;
  `lila backup --compress`; `lila run --server granian [--max-rss]`; `lila bench`.
- **Models**: Core-based reads (≈1.8× faster, private columns never selected),
  rich filters (`__gte`, `__in`, `__contains`, ...), `paginate_async`,
  `db.write_transaction()` (SQLite write queue), `PRAGMA optimize` on close.
- **Templates**: `{{ form(PydanticModel) }}`, `ui.*` components,
  `{{ pagination(page) }}`, `{{ image(...) }}` responsive WebP, `can()`/`has_role()`.
- **Migrations**: `lila migrate --plan`, renames (`__renamed_columns__`),
  indexes, `--drop-columns`, `lila migrate history` (separate `lila_system.db`).
- **DX**: `lila.testing`, `lila i18n check`, `.env` validation at startup and in
  `lila doctor`.
- **Background**: SQLite task queue (`@task`, `.delay()`, `lila worker --driver
  sqlite`, `lila tasks`), scheduler (`@every`, `@cron`, `lila schedule`),
  `Mailer.send_template` with `emails/base.jinja`, SSE (`EventStream`,
  `Channel`, `lilaSSE`, `data-sse`).
- **Security**: roles/permissions (router `roles=`/`permissions=`), per-user API
  keys (router `api_key=`), rotating JWT refresh tokens with reuse detection.
- **Observability**: `/health`, `/health/details`, `/metrics` protected by
  token, direct-loopback-only access and optional one-time codes (`METRICS_OTP`).

### Changed

- GZip level 5 by default and never applied to static paths.
- SEO data in templates is `page_meta` (`page` is free for pagination).
- The default layout loads `lila-client.js` in `<head>` (inline page scripts can
  use it on the first load).
- `lila worker` uses the SQLite queue unless `CACHE_DRIVER=redis`.

### Templates, client, deploy and fixes (earlier in this cycle)

### Added

- **Automatic layouts**: page templates contain only their HTML. `render()`
  wraps them in the default layout and builds the `<head>` from new keyword
  arguments: `title` (translation keys are translated), `description`,
  `keywords`, `author`, `image`, `icon`, `canonical`, `robots`, `og_type`,
  `jsonld`, `meta`, `styles`, `scripts`, `head`, `body_class`; `layout=False`
  renders fragments. Shared `lila/head.jinja` for custom layouts;
  `TITLE_TEMPLATE` in `.env`. Templates using `{% extends %}` are unchanged.
- Jinja helpers `datatable()` (embedded rows or `url=`, unique id, sensitive
  keys excluded) and `carousel()` (autoplay, loop, indicators, swipe,
  keyboard), auto-initialized by `lila-client.js` after each navigation.
- `sudo lila deploy setup`: interactive Linux install (`.env` production
  values, systemd, Nginx with `nginx -t` rollback, Certbot, health check),
  `--dry-run` and `--yes`. `SERVICE_NAME` in `.env`.
- Declarative forms and actions in `lila-client.js`: `data-lila-form`,
  `data-action`, `data-snackbar`/`data-toast`/`[data-message]`, `data-match`,
  `data-loading-text`, `data-timeout`, `data-redirect`, `data-reset`,
  `data-reload`, `data-target`/`data-swap`, `data-refresh`, `data-callback`,
  `data-toggle-hidden`; 422 errors are shown under each field. The auth
  scaffold templates no longer contain page scripts.
- UI attributes: `data-drawer` + `data-drawer-panel data-orientation=
  "left|right|top|bottom"` (focus handling, Escape, closes on navigation),
  `data-dropdown`, `data-toggle-class`, `data-remove`, `data-password-toggle`,
  `data-tab-target`, `data-scroll`, `data-autosubmit`, `form[data-navigate]`,
  `data-char-count`, `data-filter`, `<time data-local-time>`;
  `data-copy` works on http:// and accepts `data-copy-message`.
- Plain-HTML carousel: `data-carousel`, `data-carousel-slide`,
  `data-carousel-autoplay|loop|arrows|indicators|pause`;
  `lila('carousel', ...)` returns controllers.
- `sudo lila deploy setup` offers `chown`/`chmod` fixes (project owner, Nginx
  access to `public/`, `.env` 600) and never rotates `SECRET_KEY`.
- `WebSocketHub.can_join` to authorize client room joins; `lilaWS` gains
  `once()`, `connected`, `persist` and relative URLs.

### Changed

- Auth scaffold, `index`, `404` and `lila crud` templates use the automatic
  layout; their routes pass `title`/`robots`.
- `/js/ws.js` is served from the installed package (like `lila-client.js`);
  `lila deploy` proxies both to the app instead of aliasing stale copies.
- `render(scripts=...)` tags load in order (no `defer`) so inline page
  scripts can use them.

### Fixed

- SPA router: `[data-lila-head]` tags and `<html lang>` are synchronized,
  external scripts finish loading before the next inline script runs,
  prefetch is de-duplicated and never caches redirects, same-page `#hash`
  links scroll natively, `lila:before-swap` event added.
- `ws.js`: no reconnect after `disconnect()` (pending timer), bounded
  offline queue, no duplicate room joins, no reconnect loop on 1008/1009,
  sockets closed when the SPA leaves their page.
- `WebSocketHub.disconnect` is idempotent (handlers ran twice after a
  failed send); room names/counts are limited.
- `ResponsiveDataTable` releases its resize listener when removed by an SPA
  navigation; `lila crud` pages work on repeated SPA visits.
- `lila deploy`: `WorkingDirectory` without quotes (systemd), `www.` server
  names.
- Sync `get_all()` supports `order_by`/`desc`.
- A closed drawer's transparent backdrop kept intercepting every click on the
  page (`.drawer-backdrop` had `pointer-events: auto`); left drawers opened on
  the right.
- Admin sidebar: the active item follows SPA navigation (persisted links are
  synchronized), no nested duplicate `#admin-sidebar`, active matching works
  with custom prefixes and does not confuse `/user` with `/users`.

- Route cache keys now use the concrete request path: `/items/1` and `/items/2`
  no longer share the same cached response.
- `q: Optional[str]` (no default) receives `None` when missing instead of
  raising a 500.
- Malformed request bodies no longer echo the internal exception to clients.
- `rest_crud_generate`: rejects primary key, `__private_fields__` and unknown
  fields (422), clamps `limit` (`max_limit=500`) and logs DB errors instead of
  returning `str(exc)`.
- `BaseModel` filters/`order_by`/`select` only resolve real table columns;
  unknown filter names raise `ValueError` instead of being ignored (which
  returned every row).
- Cached model reads are returned as copies, so mutating a result no longer
  pollutes the shared in-memory cache.
- `Session.get` honours the `max_age` used in `Session.set` (the lifetime is
  stored inside the signed cookie); a 30-day session no longer expires after
  one day. Cookies from 2.0.0 remain readable.
- Memory LRU evicts expired and non-session entries before sessions, and
  `incr` (rate-limit counters) is bounded by `CACHE_MAX_ITEMS`.
- File cache prefix deletes (`model:<table>:*`) only remove that table's
  entries instead of wiping the whole file cache on every write.
- Route `csrf=True` is verified before body validation, so requests without a
  token get 403 instead of validation details.
- `update_async`/`update` skip soft-deleted rows unless the payload restores
  the active field explicitly.

## [2.0.0] — 2026-10-31

Lila 2.0 is the lightweight full-stack release: Starlette + Pydantic v2 +
SQLAlchemy 2.0 Async + Jinja2, with 1–2 worker deployments as the primary target.

### Added

- Typed routing with pre-compiled Pydantic `TypeAdapter`s, 422 validation
  responses, path/query casting, Pydantic body/query models and per-identity
  response caching.
- Pure ASGI middleware stack: security headers, rate limiting, CSRF, gzip,
  static cache headers, optional debug history and desktop token guard.
- **`lila deploy`**: generates `start_lila.sh`, systemd application/worker units,
  an Nginx reverse proxy with WebSocket support and direct static/upload paths,
  and a Windows Server PowerShell starter.
- **`lila backup`**: online SQLite backups using `sqlite3.Connection.backup()`,
  retention rotation, explicit source/output paths and remote-DB safeguards.
- **Desktop 2.0**: single-instance lock, local token session (`_dt` → HttpOnly
  cookie), native `DesktopBridge`, loopback-only server, PyInstaller bootstrap
  that bundles `main`, `app`, Lila data files and project `public/`/`resources/`.
- **`lila optimize`** generates a manifest consumed by `public()`, appends
  `?v=mtime`, converts PNG/JPG to WebP and pre-compresses `.gz`/`.br` assets.
- **`lila seo`** discovers public GET routes and serves `/sitemap.xml` and
  `/robots.txt` from the site root.
- **`lila worker`** Redis JSON task queue with allowlist, retries and a
  dead-letter queue.
- **`lila doctor`**, **`lila routes`**, **`lila run`** with proxy-header support.
- `/debug` dashboard (`debug=True, debug_html=True`) with in-memory request
  history, filters, sorting and native/psutil telemetry.
- Built-in locales `en`, `es`, `pt` and `zh`; flat project JSON overrides.
- `@seo`/`SEO_CONFIG`, `RequestParser`, `validate_token`, `create_decorator`,
  `py.typed`, `SECURITY.md`, CI and a regression test suite.

### Fixed

- **CLI safety**: bracket-aware `main.py` patching is compiled before writing;
  `lila init` is non-destructive; auth/admin/crud keep backups of replaced files.
- **Secrets**: empty/placeholder `SECRET_KEY` can never sign sessions, CSRF or
  admin cookies. Lila persists `.lila_secret` (0600) and warns.
- **Admin**: project database, Argon2id login, CSRF on mutations, per-IP rate
  limiting, whitelisted CRUD, hidden password fields, CSV escaping/BOM and
  session-preserving cache purge.
- **Auth**: HTML-form/JSON/header CSRF, password reset with hashed single-use
  tokens, login lockout, async password hashing, OAuth without secrets in the
  session cookie, verified-email checks and localized templates. `login_required`,
  `session_active`, `admin_required`, `rate_limit` and `validate_token` now
  recognize Starlette's real `Request` instance, so successful logins no longer
  bounce back to `/login`; `auth_required` is available as an alias.
- **Migrations**: create tables and add missing columns, including `NOT NULL`
  scalar defaults; `--refresh` really drops tables and asks for confirmation.
- **Uploads**: streamed writes under `public/uploads`, `/uploads` serving, no
  absolute paths, 15 MB limit, SVG blocked by default, optional WebP.
- **Cache**: memory by default; Redis only when installed and reachable; file
  fallback; clear preserves sessions; route cache isolated per identity.
- **Database**: SQLite WAL, `busy_timeout`, bounded page cache, 64 MB mmap,
  URL-encoded MySQL/PostgreSQL credentials and real async transactions.
- **Desktop**: secondary-thread signal handler crash, module resolution in the
  frozen bundle, persistent OS data paths, input token enforcement, and reliable
  fallback browser shutdown.
- **Deploy/Nginx**: static locations now match Lila's real `/public`, `/js`,
  `/img`, `/swagger` and `/uploads` routes; `gzip_static`, proxy headers and
  request-size limits are generated consistently.
- **Templates/frontend**: CSRF meta on every page, XSS escape fixes, DataTable
  cleanup, full-document partial navigation fallback, dark-mode persistence and
  no Google Fonts/Chart.js CDNs.
- **Dev reload**: `lila dev` forces the development flag, enables Jinja
  auto-reload and adds an SSE watcher for `.jinja`, `.html`, `.json`, CSS and JS
  edits. The browser reloads and the locale/asset caches are cleared without
  requiring `watchfiles`; Python edits keep using Uvicorn's reloader.
- **Locales**: completed key parity and removed hardcoded Spanglish; force mode
  (`LANG_FORCE`) now overrides request detection consistently.
- **Debug/telemetry**: `/debug` endpoints match the dashboard payload, static
  assets are excluded from history, and metrics use native fallbacks.
- **Performance**: lazy `import lila`, lazy Redis, static cache headers, gzip,
  smaller logos, pre-compressed assets and fewer per-request allocations.

### Changed

- Package version is **2.0.0**; requires **Python 3.10+**.
- `import lila` is lazy (PEP 562); `App` loads `.env` itself.
- `BaseModel.to_dict()` returns only loaded columns and hides
  `__private_fields__`.
- Signed sessions over ~3 KB use server-side storage with a signed `sid` cookie.
- Default `DEBUG` is `False` without `.env`; scaffolds create a development
  `.env` with `DEBUG=True`.
- Starlette is capped at `<2`, Uvicorn at `<1`; `uvicorn[standard]` is optional.
- Documentation is versioned for 2.0.0 and includes the new deploy/backup/desktop,
  localization, migration and security behavior.
