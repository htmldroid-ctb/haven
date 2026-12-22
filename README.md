# Haven

A control panel for a personal seedbox. It runs each app in its own container,
connects the apps to each other, puts HTTPS and one login in front of them, and
undoes any update that breaks.

"Haven" is a working name. Change it if you like.

## What you need

- A **fresh** VPS with Debian 12 or 13, or Ubuntu 22.04, 24.04 or 26.04
  (64-bit Intel/AMD or ARM, with full virtualisation such as KVM)
- 2 GB of memory for the basic set. Allow more for each further app, and 4 GB or
  more if you add Nextcloud, Calibre or the Desktop
- Ports 80 and 443 free. Do not install it next to Swizzin or another panel
- A domain is recommended but not required

## Install

1. **DNS.** Add an `A` record named `*.box` that points to your VPS.
   In Cloudflare, set it to **DNS only** (grey cloud). The free certificate there
   does not cover names like `sonarr.box.example.com`.
2. **Run this on the VPS as root** and answer its questions. It also asks which
   apps you want:

       curl -fsSL https://raw.githubusercontent.com/htmldroid-ctb/haven/main/get.sh | sudo bash

   To skip the questions:

       curl -fsSL https://raw.githubusercontent.com/htmldroid-ctb/haven/main/get.sh | sudo bash -s -- --unattended --domain box.example.com --apps basic

   Without GitHub: copy `haven.zip` over, then `unzip haven.zip && cd haven && sudo bash install.sh`.

3. Open `https://panel.box.example.com` and sign in. Add more apps from the
   list whenever you like.

Without a domain, leave that question empty. Haven then uses an address based on
your IP with a self-signed certificate, and your browser shows a warning.

If your provider has its own firewall page, allow TCP 80 and 443, plus the torrent
port (TCP and UDP) shown under qBittorrent > Manage.

## After installing

1. **Account:** turn on two-step sign-in.
2. **Prowlarr:** add your indexers. Sonarr and Radarr receive them automatically.
3. **Jellyfin:** create your account, then add `/data/media/tv` and
   `/data/media/movies` as libraries.
4. **Jellyfin on a phone or TV:** open Manage and choose *Let phone and TV apps in*.

## Apps

| For | Apps |
|---|---|
| Downloading | qBittorrent, rTorrent with ruTorrent, Deluge, Transmission, Flood, qui, SABnzbd, NZBGet, pyLoad |
| Finding and organising | Sonarr, Radarr, Lidarr, Bazarr, Prowlarr, Jackett, NZBHydra2, autobrr, Medusa, SickGear, SickChill, Mylar |
| Watching, listening, reading | Jellyfin, Plex, Emby, Navidrome, Airsonic, Tautulli, Ombi, jfa-go, Calibre, Calibre-Web |
| Files and sync | File Browser, Nextcloud, Syncthing, Resilio Sync, Rclone |
| Chat | The Lounge, ZNC |
| Server tools | Organizr, LibreSpeed, Netronome, Netdata, Web terminal, Desktop, WireGuard, DuckDNS |

Every download client is connected to Sonarr, Radarr and Lidarr by itself. If you
install several, the first one gets the downloads and the others are spares.

### Coming from Swizzin

Swizzin's names work: `sudo haven install rutorrent` installs rTorrent. Some packages
have a different counterpart:

| Swizzin | Haven |
|---|---|
| `rutorrent` | part of rTorrent |
| `btsync` | Resilio Sync, its new name |
| `calibrecs` | part of Calibre |
| `quassel` | The Lounge. Quassel's container image is no longer maintained |
| `rapidleech` | pyLoad |
| `shellinabox` | Web terminal |
| `vsftpd` | File Browser, or SFTP with your normal SSH login |
| `x2go` | Desktop |
| `nginx`, `letsencrypt`, `panel`, `ffmpeg` | built in |
| `quota` | not needed, Haven is for one person |
| `webmin` | left out: it runs the whole server as root from a web page |
| `xmrig` | left out: most VPS providers forbid mining |

### Open ports

Most apps can only be reached through the Haven login. These also open a port of their
own, because other devices connect to it: torrent clients (random port, see Manage),
Syncthing 22000, Resilio Sync 55555, WireGuard 51820/udp and ZNC 6697.

## Folders

| Folder | Holds |
|---|---|
| `/data/torrents` | downloads |
| `/data/media` | the finished library, hard-linked so nothing is stored twice |
| `/var/lib/haven/config` | each app's settings |
| `/var/lib/haven/backups` | backups |
| `/data/nextcloud` | your Nextcloud files |
| `/etc/haven/config.json` | Haven's settings (then run `sudo haven setup`) |

Haven never deletes anything in `/data`.

## Commands

Everything in the dashboard also works over SSH:

    sudo haven status                 what is running
    sudo haven doctor                 find common problems
    sudo haven apps                   every app you can install
    sudo haven install rtorrent sonarr
    sudo haven login znc              an app's first user name and password
    sudo haven update --all           update everything
    sudo haven undo-update sonarr     go back to the previous version
    sudo haven logs sonarr
    sudo haven backup
    sudo haven restore FILE
    sudo haven passwd                 forgot the password
    sudo haven two-step-off           lost the phone

To upgrade Haven itself, run the same install command again.
To remove it, run `sudo bash /opt/haven/uninstall.sh`.

## Add your own app

Put a file in `/etc/haven/apps.d/`, for example `bazarr.yaml`:

    id: bazarr
    name: Bazarr
    summary: Finds subtitles
    image: lscr.io/linuxserver/bazarr:latest
    web: {port: 6767}
    health: {path: /, timeout: 180}
    mounts:
      - {source: media, target: /data/media}

It then appears in the dashboard. The files in `apps/` show every option.

## How it is put together

| Part | Job | Rights |
|---|---|---|
| `haven/web.py` | dashboard and login | its own user, no access to Docker |
| `haven/agent.py`, `engine.py` | installs, updates, backups | root, accepts a fixed list of actions |
| `haven/proxy.py` | writes the settings for Caddy (HTTPS) | |
| `haven/connect.py` | connects the apps through their APIs | |
| `apps/*.yaml` | one file per app | |

- **Updates:** settings are copied first. If the new version does not answer,
  both the old version and its settings come back.
- **Logins:** the Haven login covers every app, so Sonarr, Radarr, Prowlarr and
  qBittorrent do not ask again. They trust each other on a private network.
- **Backups** contain settings and logins, not media or Nextcloud files. Keep them private, and
  copy them off the server from time to time.

## Tests

    python3 -m unittest -v tests/test_haven.py
