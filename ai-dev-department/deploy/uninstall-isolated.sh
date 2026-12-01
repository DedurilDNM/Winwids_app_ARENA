#!/bin/bash
# Remove AIDD installed by deploy/install-isolated.sh: the two services, the swap file, the user
# «aidd» and the folder /opt/aidd. Nothing else on the server is touched.
#   sudo bash /opt/aidd/uninstall.sh            (KEEP_DATA=1 keeps a copy of the data in /root)
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
BASE=/opt/aidd
read -rp "Удалить AIDD целиком ($BASE)? [y/N] " a; [ "$a" = y ] || [ "$a" = Y ] || { echo "Отменено"; exit 0; }
if [ "${KEEP_DATA:-0}" = 1 ] && [ -d "$BASE/src/ai-dev-department/server/data" ]; then
  out="/root/aidd-backup-$(date +%Y%m%d-%H%M).tar.gz"
  tar -czf "$out" -C "$BASE/src/ai-dev-department/server" data .env 2>/dev/null && echo "Копия данных: $out"
fi
for u in aidd-proxy aidd; do systemctl disable --now "$u" 2>/dev/null; rm -f "/etc/systemd/system/$u.service"; done
rm -rf /etc/systemd/system/aidd.service.d /etc/systemd/system/aidd-proxy.service.d
systemctl daemon-reload
if swapon --show=NAME --noheadings 2>/dev/null | grep -qx "$BASE/swapfile"; then swapoff "$BASE/swapfile"; fi
sed -i "\#^$BASE/swapfile #d" /etc/fstab
pkill -u aidd 2>/dev/null; sleep 1
id aidd >/dev/null 2>&1 && userdel aidd
git config --system --unset-all safe.directory "$BASE/src" 2>/dev/null || true
case "$BASE" in /opt/aidd) rm -rf -- /opt/aidd ;; esac
echo "AIDD удалён. Остальное на сервере не тронуто."
