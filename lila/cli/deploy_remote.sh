# Runs on the server. `lila deploy ssh` / `lila deploy rollback` send it after a
# header with the variables (all of them quoted): see lila/cli/deploy_ssh.py.
#
# Layout: the project lives directly in $APP (same paths as `lila deploy setup`
# or a `git clone`). Every release is kept as $APP/.lila/releases/<name>.tar.gz.
# Data is never part of a release: .env, databases, app/data, app/logs,
# app/cache, public/uploads, backups and the virtualenv stay where they are.
# This script never deletes a folder with its contents, only single files.
set -euo pipefail
umask 022

# Overridable only from the environment of the server (used to test this script).
ETC="${LILA_DEPLOY_ETC:-/etc}"
SERVICE_DEFAULT_USER="${LILA_DEPLOY_DEFAULT_USER:-root}"
HEALTH_SECONDS="${LILA_DEPLOY_HEALTH_SECONDS:-40}"
STATE="$APP/.lila"
RELEASES="$STATE/releases"
STAGING="$STATE/staging"
LOCK="$STATE/deploy.lock"
LOCKED=0

say() { if [ "$MSG_LANG" = "es" ]; then printf '%s\n' "$2"; else printf '%s\n' "$1"; fi; }
step() { printf '\n\033[36m\033[1m'; say "$1" "$2"; printf '\033[0m'; }
fail() { printf '\033[31m✗ ' >&2; say "$1" "$2" >&2; printf '\033[0m' >&2; exit 1; }

cleanup() {
  if [ "$LOCKED" = "1" ]; then
    as_app sh -c 'rm -f -- "$1"/requirements*.txt "$1"/constraints*.txt; rmdir -- "$1" "$2"' sh "$STAGING" "$LOCK" 2>/dev/null || true
  fi
  rm -f -- "$HOME/$INCOMING/bundle.tar" "$HOME/$INCOMING/release.tar.gz" "$HOME/$INCOMING/env" "$HOME/$INCOMING/run.sh"
  rmdir -- "$HOME/$INCOMING" 2>/dev/null || true
}
trap cleanup EXIT

CURRENT="$(cat "$RELEASES/current" 2>/dev/null || true)"
list_releases() { ls -1 "$RELEASES" 2>/dev/null | sed -n 's/\.tar\.gz$//p' | sort; }

if [ "$MODE" != "deploy" ] && [ ! -d "$RELEASES" ]; then
  fail "There are no releases in $APP." "No hay versiones guardadas en $APP."
fi
if [ "$MODE" = "list" ]; then
  list_releases | while IFS= read -r name; do
    if [ "$name" = "$CURRENT" ]; then printf '* %s\n' "$name"; else printf '  %s\n' "$name"; fi
  done
  exit 0
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 || fail "Sign in as root or install sudo." "Entra como root o instala sudo."
  if [ -t 0 ]; then
    SUDO="sudo"
  else
    SUDO="sudo -n"
    sudo -n true 2>/dev/null || fail \
      "This user needs a password for sudo: run the command in a terminal (without --yes)." \
      "Este usuario necesita contraseña para sudo: usa el comando en una terminal (sin --yes)."
  fi
fi

unit_exists() { systemctl cat "$1.service" >/dev/null 2>&1; }

# ── Who runs the app ─────────────────────────────────────────────────────────
NEW_SERVICE=1
if unit_exists "$SERVICE"; then
  NEW_SERVICE=0
  RUN_USER="$(systemctl show -p User --value "$SERVICE.service" 2>/dev/null || true)"
  RUN_USER="${RUN_USER:-$SERVICE_DEFAULT_USER}"
  UNIT_DIR="$(systemctl show -p WorkingDirectory --value "$SERVICE.service" 2>/dev/null || true)"
  UNIT_DIR="${UNIT_DIR#!}"
  if [ -n "$UNIT_DIR" ] && [ "$UNIT_DIR" != "[not set]" ] && [ "$(readlink -m "$UNIT_DIR")" != "$(readlink -m "$APP")" ]; then
    fail "The service $SERVICE already exists and runs in $UNIT_DIR, not in $APP. Choose another --service or --path." \
         "El servicio $SERVICE ya existe y corre en $UNIT_DIR, no en $APP. Elige otro --service o --path."
  fi
elif [ -z "$RUN_USER" ]; then
  if [ "$(id -u)" -eq 0 ]; then RUN_USER="www-data"; else RUN_USER="$(id -un)"; fi
fi
id "$RUN_USER" >/dev/null 2>&1 || fail "The user $RUN_USER does not exist on the server." "El usuario $RUN_USER no existe en el servidor."
RUN_GROUP="$(id -gn "$RUN_USER")"

# Files and Python always run as the user of the service.
as_app() {
  if [ "$(id -un)" = "$RUN_USER" ]; then
    ( cd "$APP" && "$@" )
  elif [ "$(id -u)" -eq 0 ]; then
    ( cd "$APP" && runuser -u "$RUN_USER" -- env HOME="$STATE" "$@" )
  else
    ( cd "$APP" && $SUDO -u "$RUN_USER" env HOME="$STATE" "$@" )
  fi
}

# ── Folder ───────────────────────────────────────────────────────────────────
if [ -d "$APP" ] && [ -n "$(ls -A "$APP" 2>/dev/null)" ] \
   && [ ! -e "$APP/main.py" ] && [ ! -e "$APP/.env" ] && [ ! -d "$STATE" ]; then
  fail "$APP has other files and does not look like a Lila project. Nothing was changed." \
       "$APP tiene otros archivos y no parece un proyecto de Lila. No se cambió nada."
fi
$SUDO mkdir -p "$RELEASES"
$SUDO chown -Rh "$RUN_USER:$RUN_GROUP" "$APP"
as_app mkdir "$LOCK" 2>/dev/null || fail \
  "Another deploy is running. If it was cut off, delete the folder $LOCK on the server." \
  "Hay otro deploy en curso. Si se cortó, borra la carpeta $LOCK en el servidor."
LOCKED=1

# ── Helpers ──────────────────────────────────────────────────────────────────
write_file() { as_app tee "$1" >/dev/null; }

env_value() {
  as_app cat .env 2>/dev/null | tr -d '\r' | sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" | tail -n 1 \
    | sed -e 's/[[:space:]]#.*$//' -e "s/[\"'[:space:]]//g" || true
}

# The .env of the server decides the port.
PORT_NOW="$(env_value PORT)"
PORT="${PORT_NOW:-$PORT}"

archive_files() { tar -tzf "$1" | sed -e 's#^\./##' -e '/\/$/d' -e '/^$/d' | sort -u; }

is_data() {
  case "$1" in
    .env.example) return 1 ;;
    ""|/*|../*|*/../*|*/..|.env|.env.*|.lila/*|.lila_secret|.venv/*|venv/*|backups/*) return 0 ;;
    app/data/*|app/logs/*|app/cache/*|public/uploads/*) return 0 ;;
    *.sqlite|*.sqlite-*|*.sqlite3|*.sqlite3-*|*.db|*.db-*) return 0 ;;
    *) return 1 ;;
  esac
}

# Puts the files of release $1 in place and removes the ones that only
# release $2 (the one in use) has.
apply_release() {
  local target="$RELEASES/$1.tar.gz" from="${2:-}" stale
  if [ -n "$from" ] && [ "$from" != "$1" ] && [ -f "$RELEASES/$from.tar.gz" ]; then
    while IFS= read -r stale; do
      is_data "$stale" || as_app rm -f -- "$stale" </dev/null
    done < <(comm -23 <(archive_files "$RELEASES/$from.tar.gz") <(archive_files "$target"))
  fi
  as_app tar -xzf "$target" -C "$APP" --no-same-owner --no-overwrite-dir
}

VENV="$APP/.venv"
if [ ! -x "$VENV/bin/python" ] && [ -x "$APP/venv/bin/python" ]; then VENV="$APP/venv"; fi

apt_install() {
  if [ "$INSTALL_PACKAGES" != "1" ] || ! command -v apt-get >/dev/null 2>&1; then return 1; fi
  say "  Installing $*" "  Instalando $*"
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@" >/dev/null 2>&1 \
    || { $SUDO apt-get update -q >/dev/null && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@" >/dev/null; }
}

install_requirements() {  # $1: folder with requirements.txt
  if [ -f "$1/requirements.txt" ]; then
    as_app env PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV/bin/python" -m pip install -q -r "$1/requirements.txt"
  else
    as_app env PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV/bin/python" -m pip install -q "lila-framework>=$LILA_VERSION"
  fi
}

answers() {  # the app answers on port $1; 5xx counts as broken
  as_app "$VENV/bin/python" - "$1" 2>/dev/null <<'PY'
import http.client
import sys

conn = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=5)
conn.request("GET", "/")
sys.exit(0 if conn.getresponse().status < 500 else 1)
PY
}

wait_healthy() {
  local i
  for i in $(seq 1 "$HEALTH_SECONDS"); do
    if [ "$(systemctl is-active "$SERVICE.service" 2>/dev/null || true)" = "active" ] && answers "$1"; then return 0; fi
    sleep 1
  done
  return 1
}

show_logs() { $SUDO journalctl -u "$SERVICE.service" -n 30 --no-pager 2>/dev/null || true; }

restart_services() {
  $SUDO systemctl reset-failed "$SERVICE.service" 2>/dev/null || true
  $SUDO systemctl restart "$SERVICE.service" || return 1
  if unit_exists "$SERVICE-worker"; then $SUDO systemctl restart "$SERVICE-worker.service" || true; fi
}

# ── Rollback ─────────────────────────────────────────────────────────────────
if [ "$MODE" = "rollback" ]; then
  [ "$NEW_SERVICE" = "0" ] || fail "The service $SERVICE does not exist." "El servicio $SERVICE no existe."
  TARGET="${TARGET_RELEASE:-$(cat "$RELEASES/$CURRENT.prev" 2>/dev/null || true)}"
  [ -n "$TARGET" ] || fail "There is no earlier release to return to." "No hay una versión anterior a la que volver."
  [ -f "$RELEASES/$TARGET.tar.gz" ] || fail "The release $TARGET is not on the server." "La versión $TARGET no está en el servidor."
  [ "$TARGET" != "$CURRENT" ] || fail "$TARGET is already the one in use." "$TARGET ya es la que está en uso."
  step "Returning from ${CURRENT:-?} to $TARGET" "Volviendo de ${CURRENT:-?} a $TARGET"
  if apply_release "$TARGET" "$CURRENT" && install_requirements "$APP" && restart_services && wait_healthy "$PORT"; then
    printf '%s\n' "$TARGET" | write_file "$RELEASES/current"
    say "✓ $TARGET is running. The database was not changed." "✓ $TARGET está funcionando. La base de datos no se tocó."
    exit 0
  fi
  show_logs
  if [ -f "$RELEASES/$CURRENT.tar.gz" ]; then
    apply_release "$CURRENT" "$TARGET" && install_requirements "$APP" && restart_services || true
  fi
  fail "$TARGET does not answer (log above): $CURRENT was left in place." "$TARGET no responde (registro arriba): quedó $CURRENT."
fi

# ── Deploy ───────────────────────────────────────────────────────────────────
if [ "$NEW_SERVICE" = "1" ] && command -v ss >/dev/null 2>&1 && ss -ltnH 2>/dev/null | awk '{print $4}' | grep -E "[:.]$PORT\$" >/dev/null; then
  fail "Port $PORT is already used by another program on the server. Choose another --port (or change PORT in its .env)." \
       "El puerto $PORT ya lo usa otro programa del servidor. Elige otro --port (o cambia PORT en su .env)."
fi

step "[1/6] Files" "[1/6] Archivos"
PACK="$RELEASES/$RELEASE.tar.gz"
write_file "$PACK" < "$HOME/$INCOMING/release.tar.gz"
drop_release() { as_app rm -f -- "$PACK" "$RELEASES/$RELEASE.prev"; }

# First release over a project that was already there (git, scp...): keep the
# files that are about to be replaced, so there is something to return to.
if [ -z "$CURRENT" ] && [ -e "$APP/main.py" ]; then
  CURRENT="before-$RELEASE"
  archive_files "$PACK" | while IFS= read -r f; do if [ -f "$APP/$f" ]; then printf '%s\n' "$f"; fi; done \
    | as_app tar -czf "$RELEASES/$CURRENT.tar.gz" -C "$APP" -T -
  printf '%s\n' "$CURRENT" | write_file "$RELEASES/current"
fi
say "  $RELEASE → $APP" "  $RELEASE → $APP"

step "[2/6] Python and requirements" "[2/6] Python y dependencias"
command -v python3 >/dev/null 2>&1 || apt_install python3 || { drop_release; fail "Python 3 is not installed." "Falta instalar Python 3."; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
  || { drop_release; fail "Lila needs Python 3.10 or newer." "Lila necesita Python 3.10 o más nuevo."; }
if ! as_app "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
  if ! python3 -c 'import ensurepip' 2>/dev/null; then
    apt_install python3-venv || { drop_release; fail "Install python3-venv on the server: sudo apt install python3-venv" "Instala python3-venv en el servidor: sudo apt install python3-venv"; }
  fi
  as_app python3 -m venv "$VENV" || { drop_release; fail "The virtualenv could not be created." "No se pudo crear el entorno de Python."; }
fi
# Only the requirements first: if they fail, the site was not touched.
as_app mkdir -p "$STAGING"
archive_files "$PACK" | { grep -E '^(requirements|constraints)[^/]*\.txt$' || true; } | while IFS= read -r f; do
  as_app tar -xzf "$PACK" -C "$STAGING" --no-same-owner "$f" </dev/null
done
install_requirements "$STAGING" || { drop_release; fail "The requirements could not be installed. The site was not changed." "No se pudieron instalar las dependencias. El sitio no se cambió."; }
[ -x "$VENV/bin/lila" ] || { drop_release; fail "lila-framework is missing in requirements.txt." "Falta lila-framework en requirements.txt."; }

step "[3/6] Settings and database" "[3/6] Configuración y base de datos"
if [ ! -f "$APP/.env" ]; then
  as_app sh -c 'umask 077; cat > .env' < "$HOME/$INCOMING/env"
  say "  .env created with a new SECRET_KEY." "  .env creado con una SECRET_KEY nueva."
else
  say "  The .env of the server is kept." "  Se mantiene el .env del servidor."
  case "$(env_value DEBUG | tr '[:upper:]' '[:lower:]')" in
    true|1|yes|on) say "  ⚠ DEBUG is on in the .env of the server." "  ⚠ DEBUG está activado en el .env del servidor." ;;
  esac
fi
as_app chmod 600 .env

BACKUP_STATUS=0
as_app "$VENV/bin/python" - "$MSG_LANG" <<'PY' || BACKUP_STATUS=$?
import os
import sys

sys.path.insert(0, os.getcwd())
from lila.cli.backup import run_sqlite_backup

es = sys.argv[1] == "es"
try:
    info = run_sqlite_backup()
    print(("  Copia de la base: " if es else "  Database copy: ") + os.path.relpath(info["destination"]))
except FileNotFoundError:
    print("  Todavía no hay base de datos." if es else "  There is no database yet.")
except RuntimeError:
    print("  La base no es SQLite: haz su copia aparte." if es else "  The database is not SQLite: back it up separately.")
PY
[ "$BACKUP_STATUS" = "0" ] || { drop_release; fail "The database copy failed. The site was not changed." "Falló la copia de la base. El sitio no se cambió."; }

# From here on a failure puts the earlier release back.
undo() {
  if [ -n "$CURRENT" ] && [ -f "$RELEASES/$CURRENT.tar.gz" ]; then
    step "Returning to $CURRENT" "Volviendo a $CURRENT"
    apply_release "$CURRENT" "$RELEASE"
    install_requirements "$APP" || true
    if [ "$1" = "restart" ] && [ "$NEW_SERVICE" = "0" ]; then
      restart_services || true
      if wait_healthy "$PORT"; then
        say "✓ $CURRENT is running again." "✓ $CURRENT volvió a funcionar."
      else
        say "✗ $CURRENT does not answer either: sudo journalctl -u $SERVICE -n 80" "✗ $CURRENT tampoco responde: sudo journalctl -u $SERVICE -n 80"
      fi
    fi
  fi
  if [ "$1" = "restart" ] && [ "$NEW_SERVICE" = "1" ]; then
    $SUDO systemctl disable --now "$SERVICE.service" >/dev/null 2>&1 || true
  fi
  drop_release
}

apply_release "$RELEASE" "$CURRENT" || { undo files; fail "The files could not be copied." "No se pudieron copiar los archivos."; }
if [ "$RUN_MIGRATIONS" = "1" ]; then
  as_app "$VENV/bin/lila" migrate </dev/null || { undo files; fail "lila migrate failed. The earlier files are back." "Falló lila migrate. Se dejaron los archivos de antes."; }
fi

step "[4/6] Service" "[4/6] Servicio"
# systemd, Nginx and start files, written on the server with its own paths.
write_deploy_files() {
  as_app "$VENV/bin/python" - "$DOMAIN" "$PORT" "$RUN_USER" "$RUN_GROUP" "$WORKERS" "$SERVICE" "$WITH_WORKER" "$APP" "$WWW" <<'PY'
import os
import sys

sys.path.insert(0, os.getcwd())
from lila.cli.deploy import generate_deploy_files

domain, port, user, group, workers, service, worker, root, www = sys.argv[1:]
generate_deploy_files(
    output_dir=os.path.join(root, "deploy"), domain=domain, port=int(port), user=user, group=group,
    workers=int(workers), service_name=service, with_worker=worker == "1", project_dir=root,
    extra_server_names=[f"www.{domain}"] if www == "1" else None,
)
PY
}
FILES_WRITTEN=0
if [ "$NEW_SERVICE" = "1" ] || [ "$UPDATE_SERVICE" = "1" ]; then
  write_deploy_files
  FILES_WRITTEN=1
  if [ "$NEW_SERVICE" = "0" ]; then
    $SUDO cat "$ETC/systemd/system/$SERVICE.service" 2>/dev/null | write_file "$STATE/$SERVICE.service.before" || true
  fi
  $SUDO cp "$APP/deploy/$SERVICE.service" "$ETC/systemd/system/$SERVICE.service"
  if [ "$WITH_WORKER" = "1" ]; then
    $SUDO cp "$APP/deploy/$SERVICE-worker.service" "$ETC/systemd/system/$SERVICE-worker.service"
  fi
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable -q "$SERVICE.service"
  if [ "$WITH_WORKER" = "1" ]; then $SUDO systemctl enable -q "$SERVICE-worker.service"; fi
fi
if ! restart_services || ! wait_healthy "$PORT"; then
  show_logs
  undo restart
  fail "The new release does not answer (log above)." "La versión nueva no responde (registro arriba)."
fi
if [ -n "$CURRENT" ]; then printf '%s\n' "$CURRENT" | write_file "$RELEASES/$RELEASE.prev"; fi
printf '%s\n' "$RELEASE" | write_file "$RELEASES/current"
say "  ✓ $SERVICE answers on port $PORT" "  ✓ $SERVICE responde en el puerto $PORT"

# Keep the newest releases; never remove the one in use or the one before it.
list_releases | head -n "-$KEEP" | while IFS= read -r old; do
  if [ "$old" != "$RELEASE" ] && [ "$old" != "$CURRENT" ]; then
    as_app rm -f -- "$RELEASES/$old.tar.gz" "$RELEASES/$old.prev" </dev/null
  fi
done

# ── Nginx ────────────────────────────────────────────────────────────────────
step "[5/6] Nginx" "[5/6] Nginx"
SITE=""
NGINX_OK=0
if [ "$NGINX_MODE" = "no" ]; then
  say "  Skipped." "  No se tocó."
elif ! command -v nginx >/dev/null 2>&1 && ! apt_install nginx; then
  say "  ⚠ Nginx is not installed." "  ⚠ Nginx no está instalado."
else
  AVAILABLE="$ETC/nginx/conf.d"
  ENABLED="$ETC/nginx/conf.d"
  if [ -d "$ETC/nginx/sites-available" ]; then AVAILABLE="$ETC/nginx/sites-available"; ENABLED="$ETC/nginx/sites-enabled"; fi
  # The site may have any file name: look for its server_name.
  DOMAIN_RE="$(printf '%s' "$DOMAIN" | sed 's/\./\\./g')"
  SITE="$($SUDO grep -RlE "^[[:space:]]*server_name[[:space:]]([^;]*[[:space:]])?$DOMAIN_RE[[:space:];]" "$ENABLED" 2>/dev/null | head -n 1 || true)"
  if [ -n "$SITE" ]; then SITE="$(readlink -f "$SITE")"; fi
  NEW_CONF="$APP/deploy/$DOMAIN.nginx.conf"
  SAVED=""
  LINK=""
  if [ "$FILES_WRITTEN" = "0" ] && { [ -z "$SITE" ] || [ "$NGINX_MODE" = "update" ]; }; then write_deploy_files; fi
  if [ -z "$SITE" ]; then
    SITE="$AVAILABLE/$DOMAIN.conf"
    LINK="$ENABLED/$DOMAIN.conf"
    $SUDO cp "$NEW_CONF" "$SITE"
    if [ "$SITE" != "$LINK" ]; then $SUDO ln -sf "$SITE" "$LINK"; fi
    say "  New site: $SITE" "  Sitio nuevo: $SITE"
  elif [ "$NGINX_MODE" = "update" ] || { [ "$NGINX_MODE" = "edit" ] && [ -t 0 ]; }; then
    SAVED="$STATE/nginx-$(date +%Y%m%d-%H%M%S).conf"
    $SUDO cp "$SITE" "$SAVED"
    say "  Copy of the earlier file: $SAVED" "  Copia del archivo anterior: $SAVED"
    if [ "$NGINX_MODE" = "update" ]; then $SUDO cp "$NEW_CONF" "$SITE"; else $SUDO "${EDITOR:-nano}" "$SITE"; fi
  else
    say "  Kept as it was: $SITE" "  Se mantiene como estaba: $SITE"
  fi
  if NGINX_TEST="$($SUDO nginx -t 2>&1)"; then
    if $SUDO systemctl reload nginx 2>/dev/null || $SUDO systemctl start nginx; then NGINX_OK=1; fi
  else
    printf '%s\n' "$NGINX_TEST"
    if [ -n "$SAVED" ]; then $SUDO cp "$SAVED" "$SITE"; fi
    if [ -n "$LINK" ]; then $SUDO rm -f -- "$LINK"; fi
    say "  ✗ Nginx rejected its configuration (above). This deploy left it as it was." \
        "  ✗ Nginx rechazó su configuración (arriba). Este deploy la dejó como estaba."
  fi
  if [ "$(id -u)" -eq 0 ] && id www-data >/dev/null 2>&1 && [ -d "$APP/public" ] && ! runuser -u www-data -- test -r "$APP/public"; then
    say "  ⚠ Nginx cannot read $APP/public: use a folder in /var/www or run chmod o+x on its parent folders." \
        "  ⚠ Nginx no puede leer $APP/public: usa una carpeta en /var/www o da chmod o+x a las carpetas de arriba."
  fi
fi

# ── HTTPS ────────────────────────────────────────────────────────────────────
step "[6/6] HTTPS" "[6/6] HTTPS"
if [ "$USE_HTTPS" != "1" ] || [ "$NGINX_OK" != "1" ]; then
  say "  Skipped." "  No se tocó."
elif $SUDO grep -q "ssl_certificate" "$SITE" 2>/dev/null; then
  say "  The site already has a certificate." "  El sitio ya tiene certificado."
elif ! command -v certbot >/dev/null 2>&1 && ! apt_install certbot python3-certbot-nginx; then
  say "  ⚠ Certbot is not installed." "  ⚠ Certbot no está instalado."
else
  set -- --nginx --non-interactive --agree-tos --keep-until-expiring --redirect -m "$EMAIL" -d "$DOMAIN"
  if [ "$WWW" = "1" ]; then set -- "$@" -d "www.$DOMAIN"; fi
  if $SUDO certbot "$@"; then
    say "  ✓ Certificate installed." "  ✓ Certificado instalado."
  else
    say "  ⚠ No certificate yet (does the domain point to this server?). The site works over http; repeat the deploy later." \
        "  ⚠ Todavía sin certificado (¿el dominio apunta a este servidor?). El sitio funciona por http; repite el deploy más tarde."
  fi
fi

printf '\n\033[32m\033[1m'
say "✓ $RELEASE is running." "✓ $RELEASE está funcionando."
printf '\033[0m'
