#!/usr/bin/env bash
# Removes Haven and its apps. Downloads and media are never deleted.
#   sudo bash uninstall.sh                    keep every app's settings and backups
#   sudo bash uninstall.sh --delete-settings  delete those too
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }

WIPE=0
case "${1:-}" in
  "") ;;
  --delete-settings) WIPE=1 ;;
  *) echo "Unknown option $1" >&2; exit 1 ;;
esac

read -r -p "Remove Haven and all its apps from this server? Type yes: " reply
[ "$reply" = yes ] || { echo "Nothing was changed."; exit 0; }

systemctl disable --now haven-backup.timer haven-web haven-agent 2>/dev/null || true
containers="$(docker ps -aq --filter label=haven.managed=1)"
if [ -n "$containers" ]; then
  # shellcheck disable=SC2086
  docker stop -t 60 $containers >/dev/null
  # shellcheck disable=SC2086
  docker rm $containers >/dev/null
fi
docker network rm haven >/dev/null 2>&1 || true
rm -f /etc/systemd/system/haven-agent.service /etc/systemd/system/haven-web.service \
      /etc/systemd/system/haven-backup.service /etc/systemd/system/haven-backup.timer \
      /usr/local/bin/haven
systemctl daemon-reload
rm -rf /opt/haven

if [ "$WIPE" = 1 ]; then
  rm -rf /etc/haven /var/lib/haven /var/lib/haven-web
  echo "Haven, its apps and their settings are gone."
else
  echo "Haven and its apps are gone. Settings and backups are still in /var/lib/haven."
  echo "Running install.sh again picks them up."
fi
echo "Your downloads and media were not touched. Docker is still installed."
