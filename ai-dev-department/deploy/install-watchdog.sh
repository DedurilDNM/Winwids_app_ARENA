#!/bin/bash
# Keeps the site up by itself: no more Cloudflare «Error 1033» that only a manual restart fixes.
#
#   sudo bash deploy/install-watchdog.sh
#
# Why 1033 happened: cloudflared loses its connections to Cloudflare but keeps running, so
# systemd (Restart=on-failure) never restarts it; it also tried IPv6 edge addresses, and this
# server cannot send IPv6 out. This script:
#   1. cloudflared-aidd: IPv4 to the edge only, a local readiness endpoint, Restart=always;
#   2. aidd (and freellmapi if installed): Restart=always, no start-rate limit;
#   3. a watchdog (systemd timer, every minute): the app answers /health, the tunnel reports
#      «ready»; after 2 failed checks in a row the stuck service is restarted;
#   4. a persistent journal, so the reason of a fall is still there after a reboot.
# Idempotent, safe to re-run. Logs: journalctl -t aidd-watchdog
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }

TUNNEL_UNIT=/etc/systemd/system/cloudflared-aidd.service
METRICS=127.0.0.1:20241

echo "== 1. Tunnel: IPv4 to Cloudflare, readiness endpoint, always restart"
if [ -f "$TUNNEL_UNIT" ]; then
  # --edge-ip-version 4: this server cannot reach Cloudflare's IPv6 addresses
  # --metrics: /ready answers 200 only while at least one connection to Cloudflare is up
  sed -i -E 's# --edge-ip-version [46]##g; s# --metrics [^ ]+##g' "$TUNNEL_UNIT"
  sed -i -E 's#^(ExecStart=.* tunnel)( |$)#\1 --edge-ip-version 4 --metrics '"$METRICS"'\2#' "$TUNNEL_UNIT"
  sed -i -E 's/^Restart=.*/Restart=always/' "$TUNNEL_UNIT"
  grep -q '^StartLimitIntervalSec' "$TUNNEL_UNIT" || sed -i 's/^\[Unit\]/[Unit]\nStartLimitIntervalSec=0/' "$TUNNEL_UNIT"
  grep -E '^ExecStart|^Restart=' "$TUNNEL_UNIT"
else
  echo "   no $TUNNEL_UNIT (tunnel not set up with deploy/setup-cloudflare.sh): skipped"
fi

echo "== 2. App services: always restart"
for unit in aidd freellmapi caddy; do
  systemctl cat "$unit" >/dev/null 2>&1 || continue
  mkdir -p "/etc/systemd/system/$unit.service.d"
  cat > "/etc/systemd/system/$unit.service.d/10-always-restart.conf" <<EOF
[Unit]
StartLimitIntervalSec=0
[Service]
Restart=always
RestartSec=5
EOF
  echo "   $unit: Restart=always"
done

echo "== 3. Watchdog"
cat > /usr/local/bin/aidd-watchdog <<'EOF'
#!/bin/bash
# One check of the app and the tunnel; a service that fails 2 checks in a row is restarted.
STATE=/run/aidd-watchdog
mkdir -p "$STATE"
check() {  # name, unit, command...
  local name=$1 unit=$2; shift 2
  systemctl cat "$unit" >/dev/null 2>&1 || return 0
  if "$@" >/dev/null 2>&1; then
    rm -f "$STATE/$name"
    return 0
  fi
  local n=$(( $(cat "$STATE/$name" 2>/dev/null || echo 0) + 1 ))
  echo "$n" > "$STATE/$name"
  if [ "$n" -ge 2 ]; then
    logger -t aidd-watchdog "$name failed $n checks in a row: restarting $unit"
    systemctl restart "$unit"
    rm -f "$STATE/$name"
  else
    logger -t aidd-watchdog "$name check failed (will restart if it fails again)"
  fi
}
check app aidd curl -fsS --max-time 20 http://127.0.0.1:8000/health
check tunnel cloudflared-aidd curl -fsS --max-time 10 http://METRICS_ADDR/ready
check freellmapi freellmapi curl -fsS --max-time 20 http://127.0.0.1:3001/
EOF
sed -i "s#METRICS_ADDR#$METRICS#" /usr/local/bin/aidd-watchdog
chmod 755 /usr/local/bin/aidd-watchdog

cat > /etc/systemd/system/aidd-watchdog.service <<'EOF'
[Unit]
Description=AIDD watchdog: restart a stuck app or tunnel

[Service]
Type=oneshot
ExecStart=/usr/local/bin/aidd-watchdog
EOF
cat > /etc/systemd/system/aidd-watchdog.timer <<'EOF'
[Unit]
Description=AIDD watchdog every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF

echo "== 4. Persistent journal"
mkdir -p /var/log/journal
mkdir -p /etc/systemd/journald.conf.d
printf "[Journal]\nStorage=persistent\nSystemMaxUse=200M\n" > /etc/systemd/journald.conf.d/aidd.conf
systemctl restart systemd-journald || true

systemctl daemon-reload
for unit in aidd cloudflared-aidd freellmapi caddy; do
  systemctl cat "$unit" >/dev/null 2>&1 && systemctl enable -q "$unit" && systemctl restart "$unit"
done
systemctl enable -q --now aidd-watchdog.timer

echo "== Check"
sleep 8
for unit in aidd cloudflared-aidd caddy freellmapi aidd-watchdog.timer; do
  systemctl cat "$unit" >/dev/null 2>&1 && printf "   %-22s %s\n" "$unit" "$(systemctl is-active "$unit")"
done
curl -fsS --max-time 10 "http://$METRICS/ready" >/dev/null 2>&1 && echo "   tunnel: connected to Cloudflare" \
  || echo "   tunnel: not ready yet (journalctl -u cloudflared-aidd -n 30 --no-pager)"
echo "Watchdog log: journalctl -t aidd-watchdog --no-pager | tail"
