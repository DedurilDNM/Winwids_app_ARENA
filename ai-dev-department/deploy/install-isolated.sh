#!/bin/bash
# AIDD on a server that already runs something else (e.g. a VPN): everything in ONE folder,
# nothing of the other services touched, removed with one command.
#
#   sudo git clone --depth 1 -b ccr-962c893d-ko3ac4 https://github.com/DedurilDNM/Winwids_app_ARENA /opt/aidd/src
#   sudo bash /opt/aidd/src/ai-dev-department/deploy/install-isolated.sh aidd.example.org
#
# Layout (all under /opt/aidd):
#   src/      the code (git)            venv/   Python      node/   Node.js + Claude Code
#   home/     the service user's home   tls/    a certificate for Cloudflare (Full mode)
#   swapfile  swap, if the server had none            Caddyfile   the app's own HTTPS front
# Outside the folder: the user «aidd», two services (aidd, aidd-proxy), a swap line in fstab.
# The app listens on 127.0.0.1:8100; its own Caddy on :8443 (a port Cloudflare proxies to);
# the other programs' ports, Caddy config and firewall stay as they are.
# Remove everything: sudo bash /opt/aidd/uninstall.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
HOST="${1:-}"; HOST="${HOST#https://}"; HOST="${HOST%%/*}"
[ -n "$HOST" ] || { echo "Usage: sudo bash $0 <domain, e.g. aidd.example.org>"; exit 1; }

BASE=/opt/aidd
SRC="$BASE/src/ai-dev-department"
[ -d "$SRC/server" ] || { echo "No code in $BASE/src (clone the repository there first)"; exit 1; }
APP_PORT="${APP_PORT:-8100}"
PUBLIC_PORT="${PUBLIC_PORT:-8443}"
NODE_VERSION="${NODE_VERSION:-v22.12.0}"
busy() { ss -ltn "sport = :$1" | grep -q LISTEN; }

echo "== 0. Проверка"
for p in "$APP_PORT" "$PUBLIC_PORT"; do
  # busy and not by our own services (a re-run) → another program has it
  if busy "$p" && ! systemctl is-active -q aidd 2>/dev/null; then
    echo "   порт $p занят другой программой: запустите с APP_PORT=… / PUBLIC_PORT=…"; exit 1
  fi
done
MEM_MB=$(free -m | awk '/^Mem:/ {print $2}')
echo "   память: ${MEM_MB} МБ; порты: приложение 127.0.0.1:$APP_PORT, снаружи :$PUBLIC_PORT"

echo "== 1. Системные пакеты (общие, безвредные: python, git, bubblewrap, sqlite)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends python3 python3-venv git curl ca-certificates \
  bubblewrap sqlite3 openssl xz-utils >/dev/null

echo "== 2. Пользователь aidd (дом: $BASE/home)"
id aidd >/dev/null 2>&1 || useradd --system --home-dir "$BASE/home" --shell /usr/sbin/nologin aidd
mkdir -p "$BASE/home" "$BASE/tls"
chown -R aidd:aidd "$BASE"

echo "== 3. Python"
[ -x "$BASE/venv/bin/python" ] || sudo -u aidd python3 -m venv "$BASE/venv"
sudo -u aidd "$BASE/venv/bin/pip" install -q --upgrade pip
sudo -u aidd "$BASE/venv/bin/pip" install -q -r "$SRC/server/requirements.txt"

echo "== 4. Node.js и Claude Code (в $BASE/node)"
if [ ! -x "$BASE/node/bin/node" ]; then
  curl -fsSL "https://nodejs.org/dist/$NODE_VERSION/node-$NODE_VERSION-linux-x64.tar.xz" -o /tmp/aidd-node.tar.xz
  mkdir -p "$BASE/node" && tar -xJf /tmp/aidd-node.tar.xz -C "$BASE/node" --strip-components=1 && rm -f /tmp/aidd-node.tar.xz
  chown -R aidd:aidd "$BASE/node"
fi
sudo -u aidd env PATH="$BASE/node/bin:$PATH" HOME="$BASE/home" "$BASE/node/bin/npm" install -g -s --prefix "$BASE/node" @anthropic-ai/claude-code >/dev/null
echo "   $("$BASE/node/bin/node" -v), Claude Code $(sudo -u aidd env PATH="$BASE/node/bin:$PATH" HOME="$BASE/home" "$BASE/node/bin/claude" --version 2>/dev/null | head -1)"

echo "== 5. Песочница для команд агентов"
SANDBOX=on
sudo -u aidd bwrap --ro-bind / / --dev /dev --proc /proc true 2>/dev/null || SANDBOX=off
echo "   bubblewrap: $([ $SANDBOX = on ] && echo работает || echo 'недоступен (Ubuntu ограничивает) — команды агентов идут от пользователя aidd без доступа к системе')"

echo "== 6. Настройки (server/.env)"
ENV_FILE="$SRC/server/.env"
touch "$ENV_FILE"
set_env() { if grep -q "^$1=" "$ENV_FILE"; then sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"; else echo "$1=$2" >> "$ENV_FILE"; fi; }
NEW_ADMIN=""
if ! grep -q '^ADMIN_PASSWORD=.' "$ENV_FILE" && [ ! -f "$SRC/server/data/app.db" ]; then
  NEW_ADMIN="$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-16)"
  set_env ADMIN_PASSWORD "$NEW_ADMIN"
fi
set_env ENVIRONMENT production
set_env CORS_ORIGINS "https://$HOST"
set_env REDIS_URL "redis://127.0.0.1:1/0"
set_env BROWSER_ENABLED false
set_env ENGINE_CLAUDE_BIN "$BASE/node/bin/claude"
set_env ENGINE_CALLBACK_URL "http://127.0.0.1:$APP_PORT"
[ "$SANDBOX" = off ] && set_env AGENT_BASH_SANDBOX off
# little memory: the built-in engine by default (Claude Code can still be chosen in Settings)
grep -q '^ENGINE=' "$ENV_FILE" || { [ "$MEM_MB" -lt 3000 ] && set_env ENGINE native || set_env ENGINE auto; }
chown aidd:aidd "$ENV_FILE"; chmod 600 "$ENV_FILE"
mkdir -p "$SRC/server/data" && chown -R aidd:aidd "$SRC/server/data"

echo "== 7. Swap (файл в $BASE, если его нет)"
if [ "$(free -m | awk '/^Swap:/ {print $2}')" = 0 ]; then
  fallocate -l 2G "$BASE/swapfile" 2>/dev/null || dd if=/dev/zero of="$BASE/swapfile" bs=1M count=2048 status=none
  chmod 600 "$BASE/swapfile" && mkswap "$BASE/swapfile" >/dev/null && swapon "$BASE/swapfile"
  grep -q "^$BASE/swapfile " /etc/fstab || echo "$BASE/swapfile none swap sw 0 0  # aidd" >> /etc/fstab
  echo "   swap 2 ГБ: $BASE/swapfile"
else
  echo "   swap уже есть"
fi

echo "== 8. HTTPS для Cloudflare (свой Caddy на :$PUBLIC_PORT, чужой Caddy не трогаем)"
if [ ! -s "$BASE/tls/cert.pem" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=$HOST" -addext "subjectAltName=DNS:$HOST" \
    -keyout "$BASE/tls/key.pem" -out "$BASE/tls/cert.pem" 2>/dev/null
fi
CADDY="$(command -v caddy || true)"
if [ -z "$CADDY" ]; then
  mkdir -p "$BASE/bin"
  curl -fsSL "https://caddyserver.com/api/download?os=linux&arch=amd64" -o "$BASE/bin/caddy" && chmod 755 "$BASE/bin/caddy"
  CADDY="$BASE/bin/caddy"
fi
cat > "$BASE/Caddyfile" <<EOF
# The app's own HTTPS front for Cloudflare (SSL mode Full). Independent of any other Caddy.
{
	admin off
	auto_https off
	default_sni $HOST
}
https://$HOST:$PUBLIC_PORT, https://:$PUBLIC_PORT {
	tls $BASE/tls/cert.pem $BASE/tls/key.pem
	encode gzip
	reverse_proxy 127.0.0.1:$APP_PORT
}
EOF
chown -R aidd:aidd "$BASE/tls" "$BASE/Caddyfile"; chmod 600 "$BASE/tls/key.pem"
sudo -u aidd "$CADDY" validate --config "$BASE/Caddyfile" --adapter caddyfile >/dev/null 2>&1 || { echo "   Caddyfile не прошёл проверку"; exit 1; }

echo "== 9. Службы aidd и aidd-proxy"
cat > /etc/systemd/system/aidd.service <<EOF
[Unit]
Description=AIDD (installed in $BASE)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=aidd
Group=aidd
WorkingDirectory=$SRC/server
Environment=HOME=$BASE/home
Environment=PATH=$BASE/node/bin:$BASE/venv/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
ExecStart=$BASE/venv/bin/uvicorn app.main:app --host 127.0.0.1 --port $APP_PORT --workers 1 --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-server-header
Restart=always
RestartSec=5
KillMode=mixed
TimeoutStopSec=30
# the other services (the VPN) come first: past these limits the agents are stopped, not them
MemoryHigh=60%
MemoryMax=70%
OOMScoreAdjust=500
CPUWeight=50
# it writes only inside its folder
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$BASE
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/aidd-proxy.service <<EOF
[Unit]
Description=AIDD HTTPS front on :$PUBLIC_PORT (installed in $BASE)
After=network-online.target aidd.service
StartLimitIntervalSec=0

[Service]
User=aidd
Group=aidd
Environment=XDG_DATA_HOME=$BASE/home/.local/share
Environment=XDG_CONFIG_HOME=$BASE/home/.config
ExecStart=$CADDY run --config $BASE/Caddyfile --adapter caddyfile
Restart=always
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$BASE
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
cp "$SRC/deploy/uninstall-isolated.sh" "$BASE/uninstall.sh" && chmod 755 "$BASE/uninstall.sh"
cat > "$BASE/update.sh" <<EOF
#!/bin/bash
# Update AIDD: the code, Python packages, Claude Code; then restart.
set -e
sudo -u aidd git -C $BASE/src pull --ff-only
sudo -u aidd $BASE/venv/bin/pip install -q -r $SRC/server/requirements.txt
sudo -u aidd env PATH=$BASE/node/bin:\$PATH HOME=$BASE/home $BASE/node/bin/npm install -g -s --prefix $BASE/node @anthropic-ai/claude-code >/dev/null
systemctl restart aidd
git -C $BASE/src log --oneline -1
EOF
chmod 755 "$BASE/update.sh"
git config --system --add safe.directory "$BASE/src" 2>/dev/null || true
chown -R aidd:aidd "$BASE/src"
systemctl daemon-reload
systemctl enable -q aidd aidd-proxy
systemctl restart aidd aidd-proxy

echo "== Проверка"
for i in $(seq 1 40); do curl -fsS "http://127.0.0.1:$APP_PORT/health" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://127.0.0.1:$APP_PORT/health" >/dev/null 2>&1 && echo "   приложение: работает" || echo "   приложение: НЕ отвечает (journalctl -u aidd -n 50 --no-pager)"
curl -fsSk "https://127.0.0.1:$PUBLIC_PORT/health" >/dev/null 2>&1 && echo "   HTTPS :$PUBLIC_PORT: работает" || echo "   HTTPS :$PUBLIC_PORT: НЕ отвечает (journalctl -u aidd-proxy -n 30 --no-pager)"
IP="$(curl -4 -s --max-time 8 ifconfig.me || true)"
cat <<EOF

Готово. Всё лежит в $BASE.  Обновить: sudo bash $BASE/update.sh   Удалить всё: sudo bash $BASE/uninstall.sh
$( [ -n "$NEW_ADMIN" ] && printf 'Вход: admin@local / %s   (смените пароль: он показан один раз)\n' "$NEW_ADMIN" )
Осталось в Cloudflare (домен $HOST):
 1. DNS: старую запись «${HOST%%.*}» (CNAME на туннель) удалить; добавить A  ${HOST%%.*} → ${IP:-<IP сервера>}, облако ОРАНЖЕВОЕ (Proxied).
 2. SSL/TLS → Overview → режим «Full».
 3. Rules → Origin Rules → Create rule: Hostname equals $HOST → Destination Port: Rewrite to $PUBLIC_PORT → Deploy.
Через 1–2 минуты открывайте https://$HOST/app/
EOF
