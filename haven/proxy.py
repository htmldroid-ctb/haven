"""Caddy: HTTPS for every app, with Haven's login in front of each one."""
import os
import time

import yaml

from . import common, dockerctl
from .common import HavenError, write_atomic

CONTAINER = "haven-proxy"


def caddyfile(settings, apps, manifests):
    web = f"127.0.0.1:{settings['web_port']}"
    out = ["# Written by Haven. Changes here are overwritten.", "{",
           "\tadmin unix//config/admin.sock"]
    if settings["email"]:
        out.append(f"\temail {settings['email']}")
    if settings["http_port"] != 80:
        out.append(f"\thttp_port {settings['http_port']}")
    if settings["https_port"] != 443:
        out.append(f"\thttps_port {settings['https_port']}")
    out += ["}", "",
            "(common) {",
            "\theader {",
            "\t\t-Server",
            "\t\tX-Content-Type-Options nosniff",
            "\t\tReferrer-Policy same-origin",
            "\t}"]
    if settings["tls"] == "internal":
        out.append("\ttls internal")
    out += ["}", "",
            "(login) {",
            f"\tforward_auth {web} {{",
            "\t\turi /auth/check",
            "\t}",
            "}", "",
            f"{settings['panel_host']} {{",
            "\timport common",
            f"\treverse_proxy {web}",
            "}"]
    for app_id, app in sorted(apps.items()):
        manifest = manifests.get(app_id)
        if not manifest or not manifest["web"]:
            continue
        out += ["", f"{app_id}.{settings['domain']} {{", "\timport common"]
        if not app["direct"]:
            out.append("\timport login")
        # An app never gets to see the cookie that opens the other apps.
        hide = '\t\theader_up Cookie "haven_access=[^;]*(; )?" ""'
        side = manifest["side_port"]
        if side and app.get("side_port"):
            out += [f"\thandle_path {side['path']}* {{",
                    f"\t\treverse_proxy 127.0.0.1:{app['side_port']} {{",
                    "\t" + hide, "\t\t}", "\t}"]
        secure = manifest["web"]["scheme"] == "https"
        out += ["\thandle {",
                f"\treverse_proxy {'https://' if secure else ''}127.0.0.1:{app['host_port']} {{",
                hide]
        if secure:  # its own certificate cannot be checked, but this never leaves the server
            out += ["\t\ttransport http {", "\t\t\ttls_insecure_skip_verify", "\t\t}"]
        out += ["\t}", "\t}", "}"]
    return "\n".join(out) + "\n"


class Proxy:
    def __init__(self, settings):
        self.settings = settings
        self.folder = common.VAR / "proxy"
        self.conf = self.folder / "conf"
        for name in ("conf", "data", "config"):
            (self.folder / name).mkdir(parents=True, exist_ok=True)

    def _lock_file(self):
        return self.folder / "image"

    def _write_compose(self, image):
        write_atomic(self.folder / "compose.yaml", yaml.safe_dump({
            "name": CONTAINER,
            "services": {"proxy": {
                "image": image,
                "container_name": CONTAINER,
                "restart": "unless-stopped",
                "network_mode": "host",
                "labels": {"haven.managed": "1"},
                "volumes": [f"{self.conf}:/etc/caddy",
                            f"{self.folder / 'data'}:/data",
                            f"{self.folder / 'config'}:/config"],
                "logging": {"driver": "json-file",
                            "options": {"max-size": "10m", "max-file": "2"}},
            }},
        }, sort_keys=False))

    def running(self):
        result = dockerctl.docker("inspect", "--format", "{{.State.Running}}",
                                  CONTAINER, check=False)
        return result.stdout.strip() == "true"

    def ensure(self, log=lambda line: None):
        """Create or start the proxy container."""
        lock = self._lock_file()
        if lock.exists():
            image = lock.read_text().strip()
        else:
            log(f"Downloading {self.settings['proxy_image']}")
            image = dockerctl.pull(self.settings["proxy_image"])
            lock.write_text(image)
        self._write_compose(image)
        dockerctl.compose(self.folder, "up", "-d")
        for _ in range(30):
            if self.running():
                return
            time.sleep(0.5)
        raise HavenError("The HTTPS proxy did not start. See: docker logs " + CONTAINER)

    def apply(self, apps, manifests, log=lambda line: None):
        """Check the new routes first, then switch to them without dropping traffic."""
        text = caddyfile(self.settings, apps, manifests)
        live, new = self.conf / "Caddyfile", self.conf / "Caddyfile.new"
        if not live.exists():
            write_atomic(live, text)
            self.ensure(log)
            return
        if not self.running():
            write_atomic(live, text)
            self.ensure(log)
            return
        write_atomic(new, text)
        checked = dockerctl.docker("exec", CONTAINER, "caddy", "validate", "--config",
                                   "/etc/caddy/Caddyfile.new", "--adapter", "caddyfile",
                                   check=False)
        if checked.returncode:
            detail = checked.stderr.strip().splitlines()[-1:]
            raise HavenError("The new proxy settings were rejected, so the old ones"
                             " are still in use. " + " ".join(detail))
        os.replace(new, live)
        # Right after a start, Caddy's control socket may need a moment.
        for attempt in range(10):
            loaded = dockerctl.docker(
                "exec", CONTAINER, "caddy", "reload", "--config", "/etc/caddy/Caddyfile",
                "--adapter", "caddyfile", "--address", "unix//config/admin.sock",
                check=False)
            if not loaded.returncode:
                return
            time.sleep(1)
        raise HavenError("The proxy did not accept its new settings: "
                         + " ".join(loaded.stderr.strip().splitlines()[-1:]))

    def update(self, log):
        old = self._lock_file().read_text().strip() if self._lock_file().exists() else None
        new = dockerctl.pull(self.settings["proxy_image"])
        if new == old:
            log("The HTTPS proxy is already up to date.")
            return
        self._write_compose(new)
        try:
            dockerctl.compose(self.folder, "up", "-d")
            time.sleep(4)
            if not self.running():
                raise HavenError("it stopped right after starting")
            host = self.settings["panel_host"]
            log(f"The HTTPS proxy was updated and is serving {host}.")
            self._lock_file().write_text(new)
        except HavenError as exc:
            if not old:
                raise
            log(f"The new proxy failed ({exc}). Going back to the previous version.")
            self._write_compose(old)
            dockerctl.compose(self.folder, "up", "-d")
            raise HavenError("The proxy update failed and was undone.")
