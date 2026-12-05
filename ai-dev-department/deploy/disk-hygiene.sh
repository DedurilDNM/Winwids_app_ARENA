#!/usr/bin/env bash
# System side of «the disk must not fill up» (the app side: app/services/disk.py, AGENT_SHARED_CACHE).
# Idempotent; run with sudo on the AIDD VM:  sudo bash deploy/disk-hygiene.sh
# - journald: at most 200 MB of logs
# - Docker (if installed): every week remove build cache older than 7 days and dangling images.
#   Running containers, their images and volumes are never touched.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/aidd-size.conf <<'CONF'
[Journal]
SystemMaxUse=200M
CONF
systemctl restart systemd-journald
journalctl --vacuum-size=200M >/dev/null 2>&1 || true
echo "journald: capped at 200M ($(journalctl --disk-usage 2>/dev/null | grep -o '[0-9.]*[KMG]' | head -1) now)"

if command -v docker >/dev/null 2>&1; then
  cat > /etc/cron.weekly/aidd-docker-prune <<'CRON'
#!/bin/sh
docker builder prune -f --filter until=168h >/dev/null 2>&1
docker image prune -f >/dev/null 2>&1
CRON
  chmod 755 /etc/cron.weekly/aidd-docker-prune
  /etc/cron.weekly/aidd-docker-prune || true
  echo "docker: weekly prune of old build cache and dangling images installed"
fi
df -h / | tail -1
