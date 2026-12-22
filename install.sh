#!/usr/bin/env bash
# Installs Haven, or upgrades it when it is already installed.
# Run from the unpacked folder:  sudo bash install.sh
set -euo pipefail

DOMAIN="" EMAIL="" DATA_DIR="" TIMEZONE="" TLS="" APPS="" ANY_OS=0 ASK=1
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST=/opt/haven
CONFIG=/etc/haven/config.json

say()  { printf '\n%s\n' "$*"; }
note() { printf '  %s\n' "$*"; }
die()  { printf '\nStopped: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'TEXT'
Usage: sudo bash install.sh [options]

  --domain NAME      apps are served under this name, e.g. box.example.com
  --email ADDRESS    where Let's Encrypt sends certificate warnings (optional)
  --data FOLDER      where downloads and media are kept (default /data)
  --timezone ZONE    e.g. Europe/London (default: the server's)
  --apps LIST        apps to install right away: basic, none, or names,
                     e.g. --apps "rtorrent sonarr"
  --self-signed      use a self-signed certificate instead of Let's Encrypt
  --unattended       ask nothing; set the password with HAVEN_PASSWORD
  --any-os           skip the operating system check
TEXT
}

while [ $# -gt 0 ]; do
  case "$1" in
    --domain|--email|--data|--timezone|--apps)
      [ $# -ge 2 ] || die "$1 needs a value"
      case "$1" in
        --domain) DOMAIN="$2" ;; --email) EMAIL="$2" ;;
        --data) DATA_DIR="$2" ;; --timezone) TIMEZONE="$2" ;;
        --apps) APPS="$2" ;;
      esac
      shift 2 ;;
    --self-signed) TLS=internal; shift ;;
    --unattended) ASK=0; shift ;;
    --any-os) ANY_OS=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "unknown option $1" ;;
  esac
done

ask() { # ask VARIABLE "question" "default"
  local reply=""
  if [ "$ASK" = 1 ]; then
    read -r -p "$2${3:+ [$3]}: " reply </dev/tty || true
  fi
  printf -v "$1" '%s' "${reply:-$3}"
}

# ---- checks ---------------------------------------------------------------

[ "$(id -u)" = 0 ] || die "run this as root: sudo bash install.sh"
[ -d /run/systemd/system ] || die "Haven needs a server that runs systemd"
[ -f "$SRC/haven/engine.py" ] || die "run this from the unpacked Haven folder"

. /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
  debian:12|debian:13|ubuntu:22.04|ubuntu:24.04|ubuntu:26.04) ;;
  *) [ "$ANY_OS" = 1 ] || die "${PRETTY_NAME:-this system} is not supported. Haven supports Debian 12 and 13, and Ubuntu 22.04, 24.04 and 26.04. Add --any-os to try anyway." ;;
esac
case "$(uname -m)" in x86_64|aarch64) ;; *) die "the apps only exist for 64-bit Intel/AMD and ARM servers" ;; esac

command -v ss >/dev/null && command -v ip >/dev/null || { apt-get update -qq; apt-get install -y -qq iproute2 >/dev/null; }

UPGRADE=0
[ -f "$CONFIG" ] && UPGRADE=1

if [ "$UPGRADE" = 0 ]; then
  if [ -e /etc/swizzin ] || [ -e /install/.panel.lock ]; then
    die "Swizzin is installed on this server. The two would fight over ports and folders, so start with a fresh server."
  fi
  for port in 80 443; do
    if [ -n "$(ss -Hltn "sport = :$port")" ]; then
      ss -Hltnp "sport = :$port" >&2
      die "port $port is already in use by the program above. Haven needs ports 80 and 443."
    fi
  done
  if grep -q '^172\.30\.77\.' <<<"$(ip route)"; then
    die "the network 172.30.77.0/24 is already in use here, and Haven needs it"
  fi
fi

# ---- questions ------------------------------------------------------------

valid_domain() { [[ "$1" =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]+$ ]]; }

if [ "$UPGRADE" = 0 ]; then
  say "Haven setup"
  if [ -z "$DOMAIN" ]; then
    note "With your own domain, add this DNS record first:  A  *.box  ->  this server's IP"
    note "Then answer: box.yourdomain.com. Leave it empty if you have no domain."
    ask DOMAIN "Domain" ""
  fi
  DOMAIN="${DOMAIN,,}"
  if [ -z "$DOMAIN" ]; then
    address="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
    ask address "This server's public IP address" "$address"
    [[ "$address" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "that is not an IPv4 address"
    # sslip.io is a public DNS service that turns 1-2-3-4.sslip.io into 1.2.3.4
    DOMAIN="${address//./-}.sslip.io"
    TLS=internal
    note "Using $DOMAIN with a self-signed certificate. Your browser will warn you about it."
  fi
  valid_domain "$DOMAIN" || die "$DOMAIN is not a valid domain name"
  if [ -z "$EMAIL" ] && [ "$TLS" != internal ]; then
    ask EMAIL "Email for certificate warnings (optional)" ""
  fi
  if [ -n "$EMAIL" ] && ! [[ "$EMAIL" =~ ^[^[:space:]@{}\"]+@[^[:space:]@{}\"]+$ ]]; then
    die "$EMAIL is not a valid email address"
  fi
  [ -n "$DATA_DIR" ] || ask DATA_DIR "Folder for downloads and media" "/data"
  [[ "$DATA_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "the data folder must be a full path without spaces"
  [ -n "$TIMEZONE" ] || TIMEZONE="$(timedatectl show -p Timezone --value 2>/dev/null || echo Etc/UTC)"
  [ -f "/usr/share/zoneinfo/$TIMEZONE" ] || TIMEZONE=Etc/UTC

  # ---- which apps ----
  AVAILABLE="$(for file in "$SRC"/apps/*.yaml; do basename "$file" .yaml; done | tr '\n' ' ')"
  # Swizzin's names work too, e.g. rutorrent or btsync.
  ALIASES="$(sed -n 's/^aliases: \[\(.*\)\]$/\1/p' "$SRC"/apps/*.yaml | tr ',\n' '  ')"
  BASIC="$(grep -l '^starter: true' "$SRC"/apps/*.yaml | while read -r file; do basename "$file" .yaml; done | tr '\n' ' ')"
  # Prints the chosen names, or fails with the first one that does not exist.
  pick_apps() {
    local name picked=""
    case "${1,,}" in
      basic) echo "$BASIC"; return ;;
      none) return ;;
    esac
    for name in ${1//,/ }; do
      name="${name,,}"
      case " $AVAILABLE $ALIASES " in *" $name "*) picked+="$name " ;; *) echo "$name"; return 1 ;; esac
    done
    echo "$picked"
  }
  if [ -n "$APPS" ] || [ "$ASK" = 0 ]; then
    CHOSEN="$(pick_apps "${APPS:-none}")" || die "there is no app called $CHOSEN. Choose from: $AVAILABLE"
  else
    echo
    note "Basic set: $BASIC"
    note "All apps:"
    fold -s -w 76 <<<"$AVAILABLE" | sed 's/^/    /'
    while :; do
      ask APPS "Which ones? Type basic, none, or names" "basic"
      CHOSEN="$(pick_apps "$APPS")" && break
      note "There is no app called $CHOSEN."
    done
  fi

  PASSWORD="${HAVEN_PASSWORD:-}" GENERATED=0
  if [ -z "$PASSWORD" ] && [ "$ASK" = 1 ]; then
    while :; do
      read -r -s -p "Dashboard password (10 characters or more): " PASSWORD </dev/tty; echo
      [ "${#PASSWORD}" -ge 10 ] || { note "That is too short."; continue; }
      read -r -s -p "Same again: " again </dev/tty; echo
      [ "$PASSWORD" = "$again" ] && break
      note "Those were not the same."
    done
  elif [ -z "$PASSWORD" ]; then
    PASSWORD="$(head -c 15 /dev/urandom | base64 | tr '+/' 'xy')" GENERATED=1
  fi
  [ "${#PASSWORD}" -ge 10 ] || die "the password needs 10 characters or more"
fi

# ---- packages -------------------------------------------------------------

say "Installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl python3 python3-yaml qrencode tzdata >/dev/null

if ! command -v docker >/dev/null; then
  note "Adding Docker from Docker's own repository"
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat > /etc/apt/sources.list.d/docker.sources <<TEXT
Types: deb
URIs: https://download.docker.com/linux/$ID
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
TEXT
  apt-get update -qq
  apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null
fi
systemctl enable --now docker >/dev/null 2>&1 || die "Docker did not start. See: journalctl -u docker"
docker compose version >/dev/null 2>&1 || die "this server has Docker without the Compose plugin. Install docker-compose-plugin from Docker's repository, then run this again."

# ---- accounts and files ---------------------------------------------------

say "Installing Haven"
id haven-apps >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin haven-apps
id haven-web  >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin haven-web
# Lets you manage downloads over SFTP with your normal account.
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then usermod -aG haven-apps "$SUDO_USER"; fi

rm -rf "$DEST.new"
mkdir -p "$DEST.new"
cp -R "$SRC/haven" "$SRC/apps" "$SRC/run.py" "$SRC/uninstall.sh" "$DEST.new/"
find "$DEST.new" -name __pycache__ -type d -prune -exec rm -rf {} +
chown -R root:root "$DEST.new"
chmod -R u=rwX,go=rX "$DEST.new"
rm -rf "$DEST.old"
if [ -d "$DEST" ]; then mv "$DEST" "$DEST.old"; fi
mv "$DEST.new" "$DEST"
rm -rf "$DEST.old"

install -d -m 0755 /etc/haven /etc/haven/apps.d
install -d -m 0700 /var/lib/haven
install -d -m 0700 -o haven-web -g haven-web /var/lib/haven-web

if [ "$UPGRADE" = 0 ]; then
  DOMAIN="$DOMAIN" EMAIL="$EMAIL" DATA_DIR="$DATA_DIR" TLS="${TLS:-auto}" TIMEZONE="$TIMEZONE" \
  APPS_UID="$(id -u haven-apps)" APPS_GID="$(id -g haven-apps)" python3 -I - "$CONFIG" <<'PY'
import json, os, sys
e = os.environ
settings = {"domain": e["DOMAIN"], "email": e["EMAIL"], "data_dir": e["DATA_DIR"],
            "tls": e["TLS"], "timezone": e["TIMEZONE"],
            "uid": int(e["APPS_UID"]), "gid": int(e["APPS_GID"])}
with open(sys.argv[1], "w") as f:
    json.dump(settings, f, indent=2)
PY
  chmod 0644 "$CONFIG"
fi

printf '#!/bin/sh\nexec /usr/bin/python3 -I -B /opt/haven/run.py "$@"\n' > /usr/local/bin/haven
chmod 0755 /usr/local/bin/haven
install -m 0644 "$SRC"/systemd/haven-* /etc/systemd/system/

if [ "$UPGRADE" = 0 ]; then
  printf '%s\n' "$PASSWORD" | haven passwd --stdin >/dev/null
fi

# Only touch the firewall if the owner already uses it.
if command -v ufw >/dev/null && grep -q '^Status: active' <<<"$(ufw status)"; then
  note "Opening ports 80 and 443 in ufw"
  ufw allow 80/tcp >/dev/null
  ufw allow 443 >/dev/null
fi

# ---- start ----------------------------------------------------------------

say "Starting"
systemctl daemon-reload
systemctl enable haven-agent haven-web haven-backup.timer >/dev/null 2>&1
systemctl restart haven-agent haven-web haven-backup.timer
for _ in $(seq 1 30); do [ -S /run/haven/agent.sock ] && break; sleep 0.5; done
[ -S /run/haven/agent.sock ] || die "the agent did not start. See: journalctl -u haven-agent"
haven setup || die "the HTTPS proxy could not be set up. Fix the problem above, then run: sudo haven setup"

PANEL="$(python3 -I -c 'import json; c=json.load(open("/etc/haven/config.json")); print(c.get("panel_name","panel")+"."+c["domain"])')"
if [ "$UPGRADE" = 1 ]; then
  say "Haven is upgraded. Your apps and settings were not changed."
else
  if [ -n "$CHOSEN" ]; then
    say "Installing your apps"
    # Some apps have a question of their own, such as Plex, so give them the keyboard.
    answers=/dev/null
    if [ "$ASK" = 1 ]; then answers=/dev/tty; fi
    # shellcheck disable=SC2086
    haven install $CHOSEN <"$answers" || note "Not every app was installed. You can try again in the dashboard."
  fi
  if ! getent hosts "$PANEL" >/dev/null; then
    say "One thing left: $PANEL has no DNS record yet."
    note "Add an A record for *.$DOMAIN with this server's IP address."
  fi
  say "Haven is ready:  https://$PANEL"
  if [ "$GENERATED" = 1 ]; then note "Password: $PASSWORD   (change it under Account)"; fi
fi
note "If something does not work, run: sudo haven doctor"
