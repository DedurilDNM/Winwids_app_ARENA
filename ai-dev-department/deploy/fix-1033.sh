#!/bin/bash
# Cloudflare «Error 1033» for good: find out why the site fell, then make it recover by itself.
#
#   sudo bash deploy/fix-1033.sh            (safe to run again at any time)
#
# 1033 means Cloudflare has no live connection from the tunnel (cloudflared) on this server.
# It happens when: cloudflared hangs or loses its connections and stays like that; the
# server runs out of memory (agents, Claude Code, a browser) and freezes or kills cloudflared;
# the server reboots or the hosting stops it. This script:
#   1. shows what happened (reboots, out-of-memory kills, tunnel errors, disk, watchdog);
#   2. updates cloudflared and runs TWO copies of the tunnel (Cloudflare uses whichever is up),
#      over TCP (http2), IPv4 only, always restarted, first in line for CPU, never killed for memory;
#   3. limits the app's memory (agents get stopped and the app restarts instead of the whole
#      server freezing) and adds swap if there is none;
#   4. a watchdog every 30 s: the app (/health), each tunnel copy (/ready) and the real public
#      address through Cloudflare; whatever is stuck is restarted, the copies one at a time;
#   5. a persistent journal, so the reason of the next fall is still there after a reboot.
# Log of the watchdog: journalctl -t aidd-watchdog
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/server/.env"
TOKEN_FILE=/etc/cloudflared/ai-dept.env
UNIT1=cloudflared-aidd
UNIT2=cloudflared-aidd-2
# with no Cloudflare tunnel (the site goes through Tailscale: deploy/setup-tailscale.sh) the tunnel steps are
# skipped and the watchdog restarts Caddy and Tailscale instead
HAVE_CF=0; [ -s "$TOKEN_FILE" ] && HAVE_CF=1
HOST="${1:-}"
if [ -z "$HOST" ] && [ -f "$ENV_FILE" ]; then
  HOST="$(grep -E '^CORS_ORIGINS=' "$ENV_FILE" | head -1 | cut -d= -f2- | cut -d, -f1)"
fi
HOST="${HOST#https://}"; HOST="${HOST#http://}"; HOST="${HOST%%/*}"
case "$HOST" in localhost*|127.*|"") HOST="" ;; esac
line() { printf '%s\n' "------------------------------------------------------------"; }

# ============================================================ 1. diagnosis
echo "== 1. Что было (последние 3 дня)"
line
REASONS=()
echo "Сервер работает с: $(uptime -s 2>/dev/null)   ($(uptime -p 2>/dev/null))"
BOOTS="$(journalctl --list-boots --no-pager 2>/dev/null | tail -n +2 | awk '{print $4" "$5}' | tail -5)"
[ -n "$BOOTS" ] && { echo "Запуски сервера (из журнала):"; echo "$BOOTS" | sed 's/^/   /'; }
if [ "$(awk '{print int($1)}' /proc/uptime)" -lt 259200 ]; then
  REASONS+=("сервер перезагружался за последние 3 дня (перезагрузка/остановка у хостинга или зависание)")
fi

OOM="$( (journalctl -k --since "-3 days" --no-pager 2>/dev/null; dmesg -T 2>/dev/null) | grep -iE "out of memory|oom-kill|Killed process" | sort -u | tail -6)"
if [ -n "$OOM" ]; then
  echo "Нехватка памяти (ядро убивало процессы):"; echo "$OOM" | sed 's/^/   /'
  REASONS+=("кончалась память: ядро убивало процессы (агенты/Claude Code/браузер), сервер мог зависать")
fi
echo "Память:"; free -m | sed 's/^/   /'
SWAP_MB="$(free -m | awk '/^Swap:/ {print $2}')"
[ "${SWAP_MB:-0}" = 0 ] && echo "   swap: нет"

DISK_FREE_MB="$(df -Pm / | awk 'NR==2 {print $4}')"
echo "Диск /: свободно ${DISK_FREE_MB} МБ"
[ "${DISK_FREE_MB:-99999}" -lt 1024 ] && REASONS+=("на диске меньше 1 ГБ: базы и журнал не могут писать")

if systemctl cat "$UNIT1" >/dev/null 2>&1; then
  echo "Туннель $UNIT1: $(systemctl is-active $UNIT1), перезапусков: $(systemctl show $UNIT1 -p NRestarts --value 2>/dev/null)"
  TERR="$(journalctl -u "$UNIT1" -u "$UNIT2" --since "-3 days" --no-pager 2>/dev/null \
    | grep -E " ERR | WRN |Unregistered|Lost connection|Retrying|failed to|timeout" | tail -12)"
  if [ -n "$TERR" ]; then
    echo "Ошибки туннеля:"; echo "$TERR" | cut -c1-220 | sed 's/^/   /'
    REASONS+=("туннель терял связь с Cloudflare (ошибки выше)")
  fi
elif [ $HAVE_CF = 1 ]; then
  echo "Туннель $UNIT1 ещё не создан: создаю ниже"
else
  echo "Cloudflare-туннеля нет: сторожу приложение, Caddy и Tailscale"
fi
OTHER="$(pgrep -a cloudflared | grep -v -- "--metrics 127.0.0.1:2024[12]" || true)"
[ -n "$OTHER" ] && { echo "Другие процессы cloudflared (не наши):"; echo "$OTHER" | sed -E 's/eyJ[A-Za-z0-9._-]+/<token>/g' | sed 's/^/   /'; }

if systemctl is-active -q aidd-watchdog.timer 2>/dev/null; then
  echo "Сторож: работает. Последние записи:"
  journalctl -t aidd-watchdog --since "-3 days" --no-pager 2>/dev/null | tail -6 | sed 's/^/   /'
else
  echo "Сторож: НЕ установлен"
  REASONS+=("сторож не был установлен: зависший туннель никто не перезапускал")
fi
line
if [ ${#REASONS[@]} -gt 0 ]; then
  echo "Вероятные причины:"; for r in "${REASONS[@]}"; do echo " • $r"; done
else
  echo "Явных следов нет (журнал мог не сохраниться после перезагрузки — теперь будет сохраняться)."
fi
line

# ============================================================ 2. tunnel: update, two copies
if [ $HAVE_CF = 1 ]; then
echo "== 2. Туннель: свежий cloudflared, две копии, приоритет"
case "$(dpkg --print-architecture 2>/dev/null)" in
  amd64) DEB=cloudflared-linux-amd64.deb ;; arm64) DEB=cloudflared-linux-arm64.deb ;; *) DEB="" ;;
esac
if [ -n "$DEB" ] && curl -fsSL --max-time 120 -o /tmp/cloudflared-new.deb "https://github.com/cloudflare/cloudflared/releases/latest/download/$DEB"; then
  NEW="$(dpkg-deb -f /tmp/cloudflared-new.deb Version 2>/dev/null)"
  OLD="$(dpkg-query -W -f='${Version}' cloudflared 2>/dev/null || true)"
  if [ -n "$NEW" ] && [ "$NEW" != "$OLD" ]; then dpkg -i /tmp/cloudflared-new.deb >/dev/null && echo "   cloudflared $OLD → $NEW"
  else echo "   cloudflared $OLD (последний)"; fi
  rm -f /tmp/cloudflared-new.deb
else
  echo "   обновить не удалось (нет связи с GitHub) — оставляю $(cloudflared --version 2>&1 | head -1)"
fi
CF="$(command -v cloudflared)"
[ -s "$TOKEN_FILE" ] || { echo "   нет $TOKEN_FILE (токен туннеля): запустите deploy/setup-cloudflare.sh"; exit 1; }

write_tunnel() {  # unit, metrics port
  cat > "/etc/systemd/system/$1.service" <<EOF
[Unit]
Description=Cloudflare Tunnel for AIDD ($1)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=notify
DynamicUser=yes
# the token comes from the environment, so it is not in the process list
EnvironmentFile=$TOKEN_FILE
# http2 over TCP (QUIC over UDP stalls behind NAT), IPv4 to Cloudflare, /ready for the watchdog
ExecStart=$CF --no-autoupdate tunnel --edge-ip-version 4 --protocol http2 --metrics 127.0.0.1:$2 --grace-period 5s run
Restart=always
RestartSec=3
TimeoutStartSec=0
# never the one killed when memory runs out; first in line for the CPU when agents load it
OOMScoreAdjust=-1000
CPUWeight=1000
IOWeight=1000
Nice=-5
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes

[Install]
WantedBy=multi-user.target
EOF
}
write_tunnel "$UNIT1" 20241
write_tunnel "$UNIT2" 20242
pkill -f "cloudflared tunnel .*--url" 2>/dev/null || true   # old quick tunnels
echo "   $UNIT1 (127.0.0.1:20241) и $UNIT2 (127.0.0.1:20242): одна и та же связь, Cloudflare берёт живую"
fi

# ============================================================ 3. memory
echo "== 3. Память: лимит приложению, swap"
for unit in aidd freellmapi caddy tailscaled; do
  systemctl cat "$unit" >/dev/null 2>&1 || continue
  mkdir -p "/etc/systemd/system/$unit.service.d"
  rm -f "/etc/systemd/system/$unit.service.d/10-always-restart.conf"
  {
    echo "[Unit]"; echo "StartLimitIntervalSec=0"
    echo "[Service]"; echo "Restart=always"; echo "RestartSec=5"
    if [ "$unit" = aidd ]; then
      # the agents (Claude Code, tests, a browser) live in this service: past the limit the kernel
      # stops them and the app restarts, instead of the whole server (and the tunnel) freezing
      echo "MemoryHigh=70%"; echo "MemoryMax=80%"; echo "OOMScoreAdjust=300"
    fi
    [ "$unit" = caddy ] || [ "$unit" = tailscaled ] && echo "OOMScoreAdjust=-900"
  } > "/etc/systemd/system/$unit.service.d/10-aidd-reliability.conf"
  echo "   $unit: всегда перезапускать$([ "$unit" = aidd ] && echo ', память не больше 80% (агенты не повесят сервер)')"
done
if [ "${SWAP_MB:-0}" = 0 ] && [ ! -f /swapfile ]; then
  if [ "${DISK_FREE_MB:-0}" -gt 6144 ]; then
    fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
    chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    echo "   swap 2 ГБ добавлен (/swapfile)"
  else
    echo "   swap не добавлен: на диске мало места"
  fi
fi
printf 'vm.swappiness=10\n' > /etc/sysctl.d/90-aidd.conf && sysctl -q -p /etc/sysctl.d/90-aidd.conf || true

# ============================================================ 4. watchdog
echo "== 4. Сторож (каждые 30 секунд)"
cat > /usr/local/bin/aidd-watchdog <<'EOF'
#!/bin/bash
# One round of checks; a part that fails twice in a row is restarted (deploy/fix-1033.sh).
STATE=/run/aidd-watchdog
mkdir -p "$STATE"
HOST="__HOST__"
fails() { local n=$(( $(cat "$STATE/$1" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STATE/$1"; echo "$n"; }
ok() { rm -f "$STATE/$1"; }
ready() { curl -fsS --max-time 8 "http://127.0.0.1:$1/ready" >/dev/null 2>&1; }

# the app
if curl -fsS --max-time 20 http://127.0.0.1:8000/health >/dev/null 2>&1; then ok app
elif [ "$(fails app)" -ge 2 ]; then logger -t aidd-watchdog "app does not answer: restarting aidd"; systemctl restart aidd; ok app; fi

# each copy of the tunnel: connected to Cloudflare?
for pair in cloudflared-aidd:20241 cloudflared-aidd-2:20242; do
  unit=${pair%%:*}; port=${pair##*:}
  systemctl cat "$unit" >/dev/null 2>&1 || continue
  if ready "$port"; then ok "$unit"
  elif [ "$(fails "$unit")" -ge 2 ]; then logger -t aidd-watchdog "$unit lost Cloudflare: restarting it"; systemctl restart "$unit"; ok "$unit"; fi
done

# the real public address through Cloudflare (what a visitor gets): catches a tunnel that says
# «ready» but does not carry requests; the copies restart one at a time, so the site stays up
if [ -n "$HOST" ] && curl -fsS --max-time 20 http://127.0.0.1:8000/health >/dev/null 2>&1; then
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 "https://$HOST/health")
  if [ "$code" = 200 ]; then ok public
  else
    n=$(fails public)
    logger -t aidd-watchdog "https://$HOST/health -> HTTP $code (check $n)"
    if [ "$n" -ge 2 ]; then
      if systemctl cat cloudflared-aidd >/dev/null 2>&1; then
        logger -t aidd-watchdog "public address down: restarting the tunnel copies one by one"
        systemctl restart cloudflared-aidd-2; for i in $(seq 1 20); do ready 20242 && break; sleep 1; done
        systemctl restart cloudflared-aidd; for i in $(seq 1 20); do ready 20241 && break; sleep 1; done
      else  # Tailscale: tailscale serve -> Caddy -> the app (the app itself answers, checked above)
        logger -t aidd-watchdog "public address down: restarting Caddy and Tailscale"
        systemctl restart caddy 2>/dev/null; systemctl restart tailscaled 2>/dev/null; sleep 10
      fi
      ok public
    fi
  fi
fi

# other services
if systemctl cat freellmapi >/dev/null 2>&1; then
  # any HTTP answer means it is alive (its pages may answer 404/401)
  if [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 http://127.0.0.1:3001/)" != 000 ]; then ok freellmapi
  elif [ "$(fails freellmapi)" -ge 2 ]; then logger -t aidd-watchdog "freellmapi does not answer: restarting"; systemctl restart freellmapi; ok freellmapi; fi
fi
free_mb=$(df -Pm / | awk 'NR==2 {print $4}')
[ "${free_mb:-99999}" -lt 1024 ] && logger -t aidd-watchdog "disk almost full: ${free_mb} MB free"
exit 0
EOF
sed -i "s#__HOST__#$HOST#" /usr/local/bin/aidd-watchdog
chmod 755 /usr/local/bin/aidd-watchdog
cat > /etc/systemd/system/aidd-watchdog.service <<'EOF'
[Unit]
Description=AIDD watchdog: restart a stuck app or tunnel

[Service]
Type=oneshot
ExecStart=/usr/local/bin/aidd-watchdog
TimeoutStartSec=120
OOMScoreAdjust=-1000
EOF
cat > /etc/systemd/system/aidd-watchdog.timer <<'EOF'
[Unit]
Description=AIDD watchdog every 30 seconds

[Timer]
OnBootSec=90s
OnUnitActiveSec=30s
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
[ -n "$HOST" ] && echo "   проверяет: приложение, обе копии туннеля и https://$HOST/health" \
  || echo "   проверяет: приложение и обе копии туннеля (адрес сайта не найден в server/.env)"

# ============================================================ 5. journal, start
echo "== 5. Журнал сохраняется после перезагрузки"
mkdir -p /var/log/journal /etc/systemd/journald.conf.d
printf "[Journal]\nStorage=persistent\nSystemMaxUse=300M\n" > /etc/systemd/journald.conf.d/aidd.conf
systemctl restart systemd-journald 2>/dev/null || true

systemctl daemon-reload
[ $HAVE_CF = 1 ] && systemctl enable -q "$UNIT1" "$UNIT2"
for unit in aidd caddy tailscaled freellmapi; do systemctl cat "$unit" >/dev/null 2>&1 && systemctl enable -q "$unit"; done
# the app keeps running (no restart needed for its new limits to apply: systemd sets them live)
systemctl set-property --runtime aidd MemoryHigh=70% MemoryMax=80% >/dev/null 2>&1 || true
# the tunnel copies one at a time, so the site does not go down while this runs
if [ $HAVE_CF = 1 ]; then
  systemctl restart "$UNIT2"; for i in $(seq 1 30); do curl -fsS --max-time 3 http://127.0.0.1:20242/ready >/dev/null 2>&1 && break; sleep 1; done
  systemctl restart "$UNIT1"; for i in $(seq 1 30); do curl -fsS --max-time 3 http://127.0.0.1:20241/ready >/dev/null 2>&1 && break; sleep 1; done
fi
systemctl enable -q --now aidd-watchdog.timer

# ============================================================ check
echo "== Проверка"
line
for unit in aidd caddy tailscaled "$UNIT1" "$UNIT2" freellmapi aidd-watchdog.timer; do
  systemctl cat "$unit" >/dev/null 2>&1 && printf "   %-22s %s\n" "$unit" "$(systemctl is-active "$unit")"
done
[ $HAVE_CF = 1 ] && for p in 20241 20242; do
  curl -fsS --max-time 5 "http://127.0.0.1:$p/ready" >/dev/null 2>&1 && echo "   туннель :$p — связь с Cloudflare есть" || echo "   туннель :$p — связи нет (journalctl -u cloudflared-aidd -n 30 --no-pager)"
done
if [ -n "$HOST" ]; then
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 "https://$HOST/health")
  [ "$code" = 200 ] && echo "   https://$HOST — работает" || echo "   https://$HOST — HTTP $code (подождите минуту: сторож перепроверит)"
fi
line
echo "Готово. Если сайт упадёт снова, сторож поднимет его сам за ~1 минуту."
echo "Что он делал: journalctl -t aidd-watchdog --no-pager | tail -20"
