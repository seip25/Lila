#!/usr/bin/env bash
# `lila deploy ssh` against a real Ubuntu: sshd, root, sudo, systemd and Nginx.
# Only for CI (.github/workflows/deploy.yml): it installs packages and services.
set -euo pipefail
[ "${CI:-}" = "true" ] || { echo "Only for CI: it changes the system."; exit 1; }

WORK="$(mktemp -d)"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
# The end of the output also goes to a public annotation of the run.
exec > >(tee "$WORK/out.log") 2>&1
report() {
  local status=$?
  [ "$status" = "0" ] && return
  sleep 1
  tail -n 25 "$WORK/out.log" | cut -c1-300 | sed -e 's/%/%25/g' -e 's/\r//g' -e 's/\x1b\[[0-9;]*m//g' \
    | awk 'BEGIN { printf "::error title=deploy::" } { printf "%s%%0A", $0 } END { print "" }'
}
trap report EXIT
ok() { echo "PASS  $*"; }
bad() { echo "FAIL  $*"; exit 1; }
same() { [ "$2" = "$3" ] && ok "$1" || bad "$1: expected '$3', got '$2'"; }

# ── Server: this machine ────────────────────────────────────────────────────
python -m pip wheel -q --no-deps -w "$WORK/whl" "$REPO"
chmod -R a+rX "$WORK"
printf '[global]\nfind-links = %s\n' "$WORK/whl" | sudo tee /etc/pip.conf >/dev/null
sudo systemctl stop nginx apache2 2>/dev/null || true
ssh-keygen -q -t ed25519 -N '' -f "$WORK/id"
sudo mkdir -p /root/.ssh /run/sshd
sudo tee -a /root/.ssh/authorized_keys < "$WORK/id.pub" >/dev/null
mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat "$WORK/id.pub" >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
sudo /usr/sbin/sshd -p 2222 -o PermitRootLogin=prohibit-password -o ListenAddress=127.0.0.1
for _ in $(seq 20); do ssh-keyscan -p 2222 127.0.0.1 >> ~/.ssh/known_hosts 2>/dev/null && break; sleep 0.5; done

# ── Project ─────────────────────────────────────────────────────────────────
mkdir "$WORK/app" && cd "$WORK/app"
lila init --template auth --yes >/dev/null
echo one > public/mark.txt
deploy() { lila deploy ssh "$@" --ssh-port 2222 --key "$WORK/id" --no-https --yes; }
web() { curl -s -H "Host: $1" "http://127.0.0.1$2"; }
code() {  # Nginx reloads in the background: the site may take a moment
  local i status
  for i in $(seq 10); do
    status="$(curl -s -o /dev/null -w '%{http_code}' -H "Host: $1" "http://127.0.0.1$2")"
    [ "$status" = "200" ] && break
    sleep 1
  done
  echo "$status"
}
APP=/var/www/shop

echo "── First deploy, as root"
deploy root@127.0.0.1 --domain shop.example.org --service shop --port 8201
same "page through Nginx" "$(code shop.example.org /login)" 200
same "static file" "$(web shop.example.org /public/mark.txt)" one
same "user of the process" "$(systemctl show -p User --value shop)" www-data
same ".env permissions" "$(sudo stat -c '%a %U' $APP/.env)" "600 www-data"
sudo grep -q '^DEBUG="False"' $APP/.env && ok "DEBUG is off" || bad "DEBUG"
same "starts with the server" "$(systemctl is-enabled shop)" enabled
same "nothing left in the home" "$(sudo ls -A /root | grep -c lila-deploy || true)" 0

echo "── Second release: data stays"
sudo -u www-data mkdir -p $APP/public/uploads
echo photo | sudo -u www-data tee $APP/public/uploads/a.txt >/dev/null
SECRET="$(sudo grep '^SECRET_KEY' $APP/.env)"
echo two > public/mark.txt; echo new > public/only-two.txt
deploy --version 2
same "new file" "$(web shop.example.org /public/mark.txt)" two
same "uploads" "$(sudo cat $APP/public/uploads/a.txt)" photo
[ "$SECRET" = "$(sudo grep '^SECRET_KEY' $APP/.env)" ] && ok ".env kept" || bad ".env changed"
[ -n "$(sudo find $APP/backups -maxdepth 1 -name 'backup_*')" ] && ok "database copy" || bad "no database copy"

echo "── Broken release: the earlier one comes back"
cp main.py "$WORK/main.py"; echo 'raise RuntimeError("broken")' > main.py; echo three > public/mark.txt
if LILA_DEPLOY_HEALTH_SECONDS=10 deploy --version 3; then bad "a broken release was accepted"; fi
same "still running" "$(code shop.example.org /login)" 200
same "earlier files" "$(web shop.example.org /public/mark.txt)" two
cp "$WORK/main.py" main.py

echo "── Rollback"
lila deploy rollback --yes
same "first release" "$(web shop.example.org /public/mark.txt)" one
sudo test ! -e $APP/public/only-two.txt && ok "files of the second release removed" || bad "leftover file"

echo "── Another project: user with sudo, service of www-data"
rm .lila/deploy.json
deploy "$(id -un)@127.0.0.1" --domain blog.example.org --service blog --port 8202 --run-user www-data --with-worker
same "second site" "$(code blog.example.org /login)" 200
same "first site" "$(code shop.example.org /login)" 200
same "worker" "$(systemctl is-active blog-worker)" active
deploy --version 2 --nginx update --update-service
same "second site, updated" "$(code blog.example.org /login)" 200
lila deploy rollback --list --yes
echo "All good."
