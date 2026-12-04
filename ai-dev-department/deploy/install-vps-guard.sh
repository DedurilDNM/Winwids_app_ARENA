#!/bin/bash
# The outside guard for AIDD, on a SEPARATE VPS (not the AIDD VM). Every minute it checks the AIDD VM through
# the Instabox API and the public address: wakes/starts a paused or stopped VM, keeps it awake, restarts the app
# and tunnels on 502 / Cloudflare 1033, and stops+starts a VM that no longer runs commands.
#
#   sudo bash install-vps-guard.sh            (asks for the address and the Instabox API key; safe to re-run)
#
# A Tailscale address (*.ts.net) is checked on the VM itself through the API: the VPS does not join the tailnet.
# Safe next to a VPN: opens no ports, touches no firewall, network or VPN settings; only outgoing HTTPS,
# lowest CPU/IO priority, at most 40 MB of memory. Needs python3 (no packages).
# Log: journalctl -t aidd-vps-guard -n 30 --no-pager      Remove: systemctl disable --now aidd-vps-guard.timer
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV=/etc/aidd-vps-guard.env
command -v python3 >/dev/null || { apt-get update -qq && apt-get install -y -qq python3 >/dev/null; }

if [ -f "$HERE/vps-guard/aidd_vps_guard.py" ]; then
  install -m 755 "$HERE/vps-guard/aidd_vps_guard.py" /usr/local/bin/aidd-vps-guard
else  # run straight from GitHub: curl -fsSL .../install-vps-guard.sh | sudo bash
  SRC="${SRC:-https://raw.githubusercontent.com/DedurilDNM/Winwids_app_ARENA/ccr-962c893d-ko3ac4/ai-dev-department/deploy}"
  curl -fsSL "$SRC/vps-guard/aidd_vps_guard.py" -o /usr/local/bin/aidd-vps-guard && chmod 755 /usr/local/bin/aidd-vps-guard
fi

# settings: kept on re-run; asked only for what is missing
touch "$ENV"; chmod 600 "$ENV"
get() { sed -n "s/^$1=//p" "$ENV" | tail -1; }
put() { grep -v "^$1=" "$ENV" > "$ENV.tmp" || true; echo "$1=$2" >> "$ENV.tmp"; mv "$ENV.tmp" "$ENV"; chmod 600 "$ENV"; }
if [ -z "$(get AIDD_URL)" ]; then
  read -r -p "AIDD address as you open it (Cloudflare domain or https://<vm>.<tailnet>.ts.net/app/): " v </dev/tty; put AIDD_URL "${v%/}"
fi
if [ -z "$(get IB_KEY)" ]; then
  read -r -s -p "Instabox API key of the AIDD VM (not shown): " v </dev/tty; echo; put IB_KEY "$v"
fi
for kv in KEEP_AWAKE=1 FAILS_BEFORE_FIX=3 FAILS_BEFORE_REBOOT=6 REBOOT_COOLDOWN_MIN=20; do
  [ -n "$(get "${kv%%=*}")" ] || put "${kv%%=*}" "${kv#*=}"
done

cat > /etc/systemd/system/aidd-vps-guard.service <<EOF
[Unit]
Description=AIDD outside guard (wake / restart the AIDD VM)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=$ENV
ExecStart=/usr/bin/python3 -I /usr/local/bin/aidd-vps-guard
SyslogIdentifier=aidd-vps-guard
StateDirectory=aidd-vps-guard
TimeoutStartSec=600
DynamicUser=yes
MemoryMax=40M
Nice=19
CPUWeight=10
IOSchedulingClass=idle
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
EOF
cat > /etc/systemd/system/aidd-vps-guard.timer <<EOF
[Unit]
Description=AIDD outside guard every minute

[Timer]
OnBootSec=2min
OnUnitInactiveSec=60s
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable -q --now aidd-vps-guard.timer
systemctl start aidd-vps-guard.service || true
echo "------------------------------------------------------------"
journalctl -t aidd-vps-guard -n 5 --no-pager 2>/dev/null || true
echo "Guard is on: checks $(get AIDD_URL) and the VM every minute."
echo "Log: journalctl -t aidd-vps-guard -n 30 --no-pager"
