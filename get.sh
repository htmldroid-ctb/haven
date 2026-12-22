#!/usr/bin/env bash
# One-line installer. Downloads Haven from GitHub and starts install.sh:
#
#   curl -fsSL https://raw.githubusercontent.com/htmldroid-ctb/haven/main/get.sh | sudo bash
#
# Options for install.sh go after "-s --":
#
#   curl -fsSL .../get.sh | sudo bash -s -- --domain box.example.com --apps all
set -euo pipefail

REPO="${HAVEN_REPO:-htmldroid-ctb/haven}"
BRANCH="${HAVEN_BRANCH:-main}"

# Everything sits in a function, so a download that is cut off runs nothing.
main() {
  if [ "$(id -u)" != 0 ]; then
    echo "Run this as root:  curl -fsSL <address> | sudo bash" >&2
    exit 1
  fi
  local url="${HAVEN_URL:-https://github.com/$REPO/archive/refs/heads/$BRANCH.tar.gz}"
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT

  echo "Downloading Haven from $url"
  if command -v curl >/dev/null; then
    curl -fsSL "$url" -o "$work/haven.tar.gz" || failed "$url"
  else
    wget -qO "$work/haven.tar.gz" "$url" || failed "$url"
  fi
  mkdir "$work/src"
  tar -xzf "$work/haven.tar.gz" -C "$work/src" --strip-components=1
  if [ ! -f "$work/src/install.sh" ]; then
    echo "The download has no install.sh. The files must be at the top of the repository, not in a subfolder." >&2
    exit 1
  fi
  # install.sh asks its questions on the terminal, not through this pipe.
  bash "$work/src/install.sh" "$@" </dev/null
}

failed() {
  echo "Could not download $1" >&2
  echo "Check the name, and that the repository is public." >&2
  exit 1
}

main "$@"
