"""Everything Haven does to the server. Only the root agent runs this code."""
import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import yaml

from . import __version__, archive, common, connect, dockerctl, manifests
from .common import HavenError, http
from .proxy import Proxy
from .state import State

BACKUP_RE = re.compile(r"^(haven|auto)-\d{8}-\d{6}\.tar\.gz$")
SNAPSHOTS_KEPT = 3
AUTO_BACKUPS_KEPT = 4
MIN_FREE_BYTES = 2 * 1024 ** 3


class Engine:
    def __init__(self, settings):
        self.settings = settings
        for name in ("apps", "config", "snapshots", "backups"):
            path = common.VAR / name
            path.mkdir(parents=True, exist_ok=True)
        # App settings and Haven's database hold API keys: nobody but root looks in.
        os.chmod(common.VAR, 0o700)
        self.state = State(common.VAR / "haven.db")
        self.proxy = Proxy(settings)
        self.wake = threading.Event()

    # ---- reading ---------------------------------------------------------

    def manifests(self):
        return manifests.load_all(reserved=(self.settings["panel_name"],))

    def manifest(self, app_id):
        found, _ = self.manifests()
        if app_id not in found:
            raise HavenError(f"There is no app called {app_id!r}.")
        return found[app_id]

    def installed(self, app_id):
        app = self.state.app(app_id)
        if not app:
            raise HavenError(f"{app_id} is not installed.")
        return app

    def overview(self):
        known, problems = self.manifests()
        installed = self.state.apps()
        running = dockerctl.containers()
        apps = []
        for app_id in [*known, *(i for i in installed if i not in known)]:
            manifest = known.get(app_id, {})
            app = installed.get(app_id)
            item = {
                "id": app_id,
                "name": manifest.get("name", app_id),
                "summary": manifest.get("summary", ""),
                "custom": manifest.get("custom", False),
                "next_step": manifest.get("next_step", ""),
                "can_be_direct": bool(manifest.get("own_login")),
                "has_settings": (common.VAR / "config" / app_id).exists(),
                "installed": bool(app),
            }
            if app:
                container = running.get(f"haven-{app_id}")
                item.update(
                    status=app["status"],
                    state=container["state"] if container else "missing",
                    url=common.public_url(self.settings,
                                          f"{app_id}.{self.settings['domain']}"),
                    direct=bool(app["direct"]),
                    torrent_port=app["torrent_port"],
                    updated_at=app["updated_at"] or app["installed_at"],
                    can_undo=bool(app["previous_image"] and app["snapshot"]
                                  and Path(app["snapshot"]).exists()),
                    version=(app["image"] or "").rsplit("sha256:", 1)[-1][:12],
                )
            apps.append(item)
        return {
            "version": __version__,
            "domain": self.settings["domain"],
            "data_dir": self.settings["data_dir"],
            "proxy": running.get("haven-proxy", {}).get("state", "missing"),
            "apps": apps,
            "jobs": self.state.jobs(),
            "problems": problems,
        }

    def app_logs(self, app_id, lines=300):
        self.installed(app_id)
        return dockerctl.logs(f"haven-{app_id}", max(1, min(int(lines), 2000)))

    # ---- building blocks -------------------------------------------------

    def config_dir(self, app_id):
        return common.VAR / "config" / app_id

    def app_dir(self, app_id):
        return common.VAR / "apps" / app_id

    def _base(self, app):
        return f"http://127.0.0.1:{app['host_port']}"

    def _free_port(self):
        used = {a["host_port"] for a in self.state.apps().values()}
        port = self.settings["first_app_port"]
        while port in used or not _port_is_free(port):
            port += 1
        return port

    def _free_torrent_port(self):
        while True:
            port = 50000 + secrets.randbelow(10000)
            if _port_is_free(port, "0.0.0.0"):
                return port

    def _data_folder(self, relative):
        """Create a folder under the data folder, owned by the apps' user."""
        base = Path(self.settings["data_dir"])
        base.mkdir(parents=True, exist_ok=True)
        path = base
        for part in Path(relative).parts:
            path = path / part
            if path.is_symlink():
                continue  # the user pointed this at another disk; leave it be
            if not path.exists():
                path.mkdir(mode=0o775)
                os.chown(path, self.settings["uid"], self.settings["gid"])
                os.chmod(path, 0o775)

    def _write_compose(self, manifest, app, image):
        port, torrent_port = manifest["web"]["port"], app["torrent_port"]
        env = {
            "PUID": str(self.settings["uid"]),
            "PGID": str(self.settings["gid"]),
            "UMASK": "002",
            "TZ": self.settings["timezone"],
        }
        for key, value in manifest["env"].items():
            env[key] = self._fill(value, manifest, app)
        volumes = [f"{self.config_dir(app['id'])}:{manifest['config_path']}"]
        for mount in manifest["mounts"]:
            source = Path(self.settings["data_dir"]) / mount["source"]
            volumes.append(f"{source}:{mount['target']}"
                           + (":ro" if mount["read_only"] else ""))
        ports = [f"127.0.0.1:{app['host_port']}:{port}"]
        if torrent_port:
            ports += [f"{torrent_port}:{torrent_port}/tcp",
                      f"{torrent_port}:{torrent_port}/udp"]
        document = {
            "name": f"haven-{app['id']}",
            "services": {app["id"]: {
                "image": image,
                "container_name": f"haven-{app['id']}",
                "restart": "unless-stopped",
                "stop_grace_period": f"{manifest['stop_seconds']}s",
                "labels": {"haven.managed": "1"},
                "environment": {k: v.replace("$", "$$") for k, v in env.items()},
                "volumes": volumes,
                "ports": ports,
                "networks": {common.NETWORK: {"aliases": [app["id"]]}},
                "logging": {"driver": "json-file",
                            "options": {"max-size": "10m", "max-file": "3"}},
            }},
            "networks": {common.NETWORK: {"external": True}},
        }
        folder = self.app_dir(app["id"])
        folder.mkdir(parents=True, exist_ok=True)
        common.write_atomic(folder / "compose.yaml",
                            yaml.safe_dump(document, sort_keys=False))

    def _fill(self, text, manifest, app):
        values = {
            "api_key": self.state.key(app["id"]) or "",
            "torrent_port": str(app["torrent_port"] or ""),
            "web_port": str(manifest["web"]["port"]),
            "subnet": common.SUBNET,
            "url": common.public_url(self.settings,
                                     f"{app['id']}.{self.settings['domain']}"),
        }
        return re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m.group(1), m.group(0)), text)

    def _seed_settings(self, manifest, app):
        """Write first-run settings. Existing settings are never touched."""
        folder = self.config_dir(app["id"])
        if folder.exists() and any(folder.iterdir()):
            return False
        folder.mkdir(parents=True, exist_ok=True)
        if manifest["api_key"] and not self.state.key(app["id"]):
            self.state.set_key(app["id"], secrets.token_hex(16))
        for item in manifest["files"]:
            path = folder / item["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self._fill(item["content"], manifest, app))
        archive.chown_tree(folder, self.settings["uid"], self.settings["gid"])
        os.chmod(folder, 0o750)
        return True

    def _start(self, manifest, app, log):
        dockerctl.compose(self.app_dir(app["id"]), "up", "-d", "--remove-orphans")
        self._wait_healthy(manifest, app, log)

    def _wait_healthy(self, manifest, app, log):
        """An app counts as started only once its own web page answers."""
        name, url = f"haven-{app['id']}", self._base(app) + manifest["health"]["path"]
        limit = manifest["health"]["timeout"]
        log(f"Waiting for {manifest['name']} to answer (up to {limit} seconds)")
        start, answer, good = time.time(), "no answer yet", 0
        while time.time() - start < limit:
            info = dockerctl.containers().get(name)
            if not info:
                raise HavenError(f"{manifest['name']} has no container.")
            if info["restarts"] >= 3 or info["state"] in ("exited", "dead"):
                raise HavenError(f"{manifest['name']} keeps crashing."
                                 + self._last_lines(name))
            try:
                status, _ = http("GET", url, timeout=5)
                answer = f"it answered with error {status}"
                good = good + 1 if status < 400 else 0
                if good >= 2:  # twice in a row, so a crash loop is not mistaken for health
                    log(f"{manifest['name']} is up")
                    return
            except OSError:
                answer, good = "it did not answer", 0
            time.sleep(1.5)
        raise HavenError(f"{manifest['name']} was not ready after {limit} seconds"
                         f" ({answer})." + self._last_lines(name))

    def _last_lines(self, container):
        lines = dockerctl.logs(container, 5).splitlines()
        return "\nLast lines of its log:\n" + "\n".join(lines) if lines else ""

    def _down(self, app_id):
        folder = self.app_dir(app_id)
        if (folder / "compose.yaml").exists():
            dockerctl.compose(folder, "down", "--remove-orphans")
        dockerctl.docker("rm", "-f", f"haven-{app_id}", check=False)

    def _apply_proxy(self, log):
        known, _ = self.manifests()
        live = {i: a for i, a in self.state.apps().items() if a["status"] != "installing"}
        self.proxy.apply(live, known, log)

    def _check_space(self):
        for path in (common.VAR, Path(self.settings["data_dir"])):
            if path.exists() and shutil.disk_usage(path).free < MIN_FREE_BYTES:
                raise HavenError(f"Less than 2 GB is free on the disk that holds {path}."
                                 " Free some space first.")

    # ---- jobs ------------------------------------------------------------

    def do_setup(self, log):
        dockerctl.ensure_network()
        for folder in ("torrents", "media"):
            self._data_folder(folder)
        self._apply_proxy(log)
        # After a reinstall the settings are still here but the containers are not.
        known, _ = self.manifests()
        present = dockerctl.containers()
        for app_id, row in self.state.apps().items():
            if row["status"] == "installed" and app_id in known \
                    and f"haven-{app_id}" not in present:
                log(f"Starting {known[app_id]['name']} again")
                try:
                    self._start(known[app_id], row, log)
                except HavenError as exc:
                    log(str(exc))
        log(f"Panel is at {common.public_url(self.settings, self.settings['panel_host'])}")

    def do_install(self, log, app, image=None, wire=True):
        manifest, row = self.manifest(app), self.state.app(app)
        if row and row["status"] not in ("installing", "failed"):
            log(f"{manifest['name']} is already installed.")
            return
        self._check_space()
        dockerctl.ensure_network()
        if not row:
            self.state.add_app(app, self._free_port(),
                               self._free_torrent_port() if manifest["torrent_port"] else None)
        self.state.set_app(app, status="installing")
        row = self.state.app(app)
        try:
            if image:
                try:
                    log(f"Downloading {manifest['name']} (the version from the backup)")
                    digest = dockerctl.pull(image)
                except HavenError:
                    log("That exact version is no longer available, using the current one")
                    digest = dockerctl.pull(manifest["image"])
            else:
                log(f"Downloading {manifest['name']}")
                digest = dockerctl.pull(manifest["image"])
            for folder in manifest["folders"]:
                self._data_folder(folder)
            if not self._seed_settings(manifest, row):
                log("Using the settings that were kept from before")
            self._write_compose(manifest, row, digest)
            self.state.set_app(app, image=digest)
            self._start(manifest, row, log)
            self.state.set_app(app, status="installed", updated_at=time.time())
            self._apply_proxy(log)
        except HavenError:
            self.state.set_app(app, status="failed")
            if (self.app_dir(app) / "compose.yaml").exists():
                try:  # do not leave a crashing app restarting for ever
                    dockerctl.compose(self.app_dir(app), "stop")
                except HavenError:
                    pass
            raise
        if wire:
            self.do_connect(log, quiet=True)

    def do_remove(self, log, app, delete_settings=False):
        row = self.installed(app)
        known, _ = self.manifests()
        name = known.get(app, {}).get("name", app)
        log(f"Stopping {name}")
        self._down(app)
        shutil.rmtree(self.app_dir(app), ignore_errors=True)
        if delete_settings:
            shutil.rmtree(self.config_dir(app), ignore_errors=True)
            shutil.rmtree(common.VAR / "snapshots" / app, ignore_errors=True)
            log("Deleted its settings")
        else:
            log("Kept its settings, so you can reinstall it later")
        self.state.drop_app(app)
        for image in (row["image"], row["previous_image"]):
            if image:
                dockerctl.remove_image(image)
        self._apply_proxy(log)
        log("Your downloads and media were not touched")

    def do_power(self, log, app, verb):
        row, manifest = self.installed(app), self.manifest(app)
        folder = self.app_dir(app)
        if verb == "stop":
            dockerctl.compose(folder, "stop")
            log(f"{manifest['name']} is stopped")
            return
        if verb == "restart":
            dockerctl.compose(folder, "stop")
        self._start(manifest, row, log)

    def do_update(self, log, app):
        manifest, row = self.manifest(app), self.installed(app)
        name = manifest["name"]
        if row["status"] != "installed":
            raise HavenError(f"{name} did not finish installing. Install it again first.")
        self._check_space()
        log(f"Looking for a new version of {name}")
        digest = dockerctl.pull(manifest["image"])
        if digest == row["image"]:
            log(f"{name} is already up to date")
            return
        was_running = dockerctl.containers().get(f"haven-{app}", {}).get("state") == "running"
        log("Saving a copy of its settings")
        dockerctl.compose(self.app_dir(app), "stop")
        snapshot = (common.VAR / "snapshots" / app
                    / time.strftime("%Y%m%d-%H%M%S.tar.gz"))
        try:
            archive.pack(self.config_dir(app), snapshot, manifest["backup_exclude"])
        except (OSError, tarfile.TarError) as exc:
            if was_running:
                dockerctl.compose(self.app_dir(app), "start")
            raise HavenError(f"Could not save a copy of the settings, so nothing was"
                             f" updated: {exc}")
        stale = row["previous_image"]
        # From here a crash is recoverable: `recover` sees "updating" and undoes it.
        self.state.set_app(app, status="updating", snapshot=str(snapshot),
                           previous_image=row["image"])
        try:
            self._write_compose(manifest, row, digest)
            self._start(manifest, row, log)
        except HavenError as exc:
            log(f"The new version did not work: {exc}")
            log("Going back to the previous version")
            self._undo(manifest, self.state.app(app), log)
            raise HavenError(f"The {name} update failed and was undone."
                             " You are back on the previous version.")
        self.state.set_app(app, status="installed", image=digest, updated_at=time.time())
        if not was_running:
            dockerctl.compose(self.app_dir(app), "stop")
        if stale and stale not in (digest, row["image"]):
            dockerctl.remove_image(stale)
        self._trim(common.VAR / "snapshots" / app, "*.tar.gz", SNAPSHOTS_KEPT)
        log(f"{name} is updated")

    def _undo(self, manifest, row, log):
        """Put back the previous version together with the settings it had."""
        app, image, snapshot = row["id"], row["previous_image"], Path(row["snapshot"] or "")
        if not image or not snapshot.is_file():
            raise HavenError("There is no earlier version to go back to.")
        self._down(app)
        self._restore_settings(app, snapshot, "config", manifest["backup_exclude"])
        if not dockerctl.has_image(image):
            dockerctl.pull(image)
        self._write_compose(manifest, row, image)
        self.state.set_app(app, status="installed", image=image, previous_image=None,
                           snapshot=None, updated_at=time.time())
        self._start(manifest, row, log)

    def _restore_settings(self, app, archive_path, prefix, keep):
        def fill(target):
            with tarfile.open(archive_path, "r:gz") as tar:
                archive.unpack(tar, prefix, target)
        archive.replace_folder(self.config_dir(app), fill, self.settings["uid"],
                               self.settings["gid"], keep)

    def do_undo_update(self, log, app):
        manifest, row = self.manifest(app), self.installed(app)
        log(f"Going back to the previous version of {manifest['name']}")
        self._undo(manifest, row, log)
        log("Done. Settings changed since the update were also undone")

    def do_update_all(self, log):
        failed = []
        for app, row in self.state.apps().items():
            if row["status"] != "installed":
                continue
            try:
                self.do_update(log, app)
            except HavenError as exc:
                failed.append(app)
                log(str(exc))
        self.proxy.update(log)
        if failed:
            raise HavenError("These were not updated: " + ", ".join(failed))

    def do_direct(self, log, app, on):
        manifest, row = self.manifest(app), self.installed(app)
        own = manifest["own_login"]
        if on:
            if not own:
                raise HavenError(f"{manifest['name']} has no login of its own, so it"
                                 " has to stay behind the Haven login.")
            if own.get("ready_path"):
                try:
                    status, text = http("GET", self._base(row) + own["ready_path"])
                    ready = status == 200 and json.loads(text).get(own["ready_key"]) is True
                except (OSError, ValueError, AttributeError):
                    ready = False
                if not ready:
                    raise HavenError(f"Open {manifest['name']} and create its admin account"
                                     " first. Until then anyone could claim it.")
        self.state.set_app(app, direct=int(bool(on)))
        try:
            self._apply_proxy(log)
        except HavenError:
            self.state.set_app(app, direct=row["direct"])
            raise
        log(f"{manifest['name']} is now open to its own apps, using its own login" if on
            else f"{manifest['name']} is behind the Haven login again")

    def do_connect(self, log, quiet=False):
        known, _ = self.manifests()
        running = dockerctl.containers()
        apps = []
        for app_id, row in self.state.apps().items():
            manifest = known.get(app_id)
            if not manifest or not manifest["connect"] or row["status"] != "installed" \
                    or running.get(f"haven-{app_id}", {}).get("state") != "running":
                continue
            key = self.state.key(app_id)
            if manifest["api_key"]:
                current = connect.read_api_key(self.config_dir(app_id)
                                               / manifest["api_key"]["file"])
                if current and current != key:
                    self.state.set_key(app_id, current)
                key = current or key
            apps.append({"id": app_id, "name": manifest["name"], "base": self._base(row),
                         "port": manifest["web"]["port"], "key": key,
                         "connect": manifest["connect"]})
        problems = connect.connect_all(apps, log)
        if problems and not quiet:
            raise HavenError("Some apps could not be connected. " + " ".join(problems))
        if problems:
            log('The app itself is fine. Use "Reconnect apps" to try the connection again')
        elif not quiet:
            log("All apps are connected")

    def do_backup(self, log, auto=False):
        self._check_space()
        known, _ = self.manifests()
        rows = {i: r for i, r in self.state.apps().items()
                if i in known and r["status"] == "installed"}
        name = ("auto-" if auto else "haven-") + time.strftime("%Y%m%d-%H%M%S.tar.gz")
        target = common.VAR / "backups" / name
        partial = target.with_name(name + ".part")
        running = dockerctl.containers()
        info = {"format": 1, "haven": __version__, "created": time.time(),
                "domain": self.settings["domain"], "apps": {}}
        try:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as raw, \
                    tarfile.open(fileobj=raw, mode="w:gz", compresslevel=3) as tar:
                for app_id, row in rows.items():
                    manifest = known[app_id]
                    info["apps"][app_id] = {
                        "image": row["image"], "torrent_port": row["torrent_port"],
                        "direct": row["direct"], "api_key": self.state.key(app_id)}
                    # A stopped app cannot change its database halfway through the copy.
                    active = running.get(f"haven-{app_id}", {}).get("state") == "running"
                    log(f"Copying {manifest['name']}")
                    if active:
                        dockerctl.compose(self.app_dir(app_id), "stop")
                    try:
                        archive.add_tree(tar, self.config_dir(app_id), f"config/{app_id}",
                                         manifest["backup_exclude"])
                    finally:
                        if active:
                            dockerctl.compose(self.app_dir(app_id), "start")
                if common.CUSTOM_APPS.is_dir():
                    archive.add_tree(tar, common.CUSTOM_APPS, "apps.d")
                with tempfile.NamedTemporaryFile("w", suffix=".json") as handle:
                    json.dump(info, handle, indent=2)
                    handle.flush()
                    tar.add(handle.name, arcname="haven-backup.json")
            os.replace(partial, target)
        except (OSError, tarfile.TarError) as exc:
            raise HavenError(f"The backup could not be written: {exc}")
        finally:
            partial.unlink(missing_ok=True)
        if auto:
            self._trim(common.VAR / "backups", "auto-*.tar.gz", AUTO_BACKUPS_KEPT)
        log(f"Saved {name} ({target.stat().st_size / 1e6:.1f} MB)")

    def do_restore(self, log, path):
        path = Path(path)
        try:
            with tarfile.open(path, "r:gz") as tar:
                member = next((m for m in tar if m.name == "haven-backup.json"
                               and m.isfile()), None)
                info = json.load(tar.extractfile(member)) if member else None
        except (OSError, tarfile.TarError, ValueError, EOFError) as exc:
            raise HavenError(f"{path} could not be read as a Haven backup: {exc}")
        if not info or info.get("format") != 1:
            raise HavenError(f"{path} is not a Haven backup this version can read.")
        common.CUSTOM_APPS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=common.VAR) as folder:
            with tarfile.open(path, "r:gz") as tar:
                archive.unpack(tar, "apps.d", folder)
            for item in Path(folder).glob("*.yaml"):
                if not (common.CUSTOM_APPS / item.name).exists() and not item.is_symlink():
                    shutil.copyfile(item, common.CUSTOM_APPS / item.name)
                    log(f"Added your app definition {item.name}")
        failed = []
        for app_id, saved in info["apps"].items():
            try:
                manifest = self.manifest(app_id)
                log(f"Restoring {manifest['name']}")
                if self.state.app(app_id):
                    self._down(app_id)
                    self.state.drop_app(app_id)
                self._restore_settings(app_id, path, f"config/{app_id}", ())
                if saved.get("api_key"):
                    self.state.set_key(app_id, saved["api_key"])
                torrent_port = saved.get("torrent_port")
                if torrent_port and not _port_is_free(torrent_port, "0.0.0.0"):
                    log(f"Port {torrent_port} is taken here, so a new one was chosen."
                        " Set it in the app's connection settings too")
                    torrent_port = self._free_torrent_port()
                self.state.add_app(app_id, self._free_port(), torrent_port)
                self.state.set_app(app_id, direct=saved.get("direct") or 0)
                self.do_install(log, app_id, image=saved.get("image"), wire=False)
            except (HavenError, OSError, tarfile.TarError) as exc:
                failed.append(app_id)
                log(f"{app_id} was not restored: {exc}")
        self.do_connect(log, quiet=True)
        if failed:
            raise HavenError("These were not restored: " + ", ".join(failed))
        log("Everything in the backup is restored")

    def backups(self):
        items = []
        for path in (common.VAR / "backups").glob("*.tar.gz"):
            if BACKUP_RE.match(path.name):
                info = path.stat()
                items.append({"name": path.name, "size": info.st_size,
                              "created": info.st_mtime,
                              "auto": path.name.startswith("auto-")})
        return sorted(items, key=lambda i: i["created"], reverse=True)

    def delete_backup(self, name):
        if not BACKUP_RE.match(str(name)):
            raise HavenError("That is not a backup name.")
        path = common.VAR / "backups" / name
        if not path.is_file():
            raise HavenError("That backup no longer exists.")
        path.unlink()

    def _trim(self, folder, pattern, keep):
        for path in sorted(folder.glob(pattern), key=lambda p: p.name)[:-keep]:
            path.unlink(missing_ok=True)

    # ---- queue -----------------------------------------------------------

    TITLES = {
        "setup": "Set up Haven", "install": "Install {}", "remove": "Remove {}",
        "start": "Start {}", "stop": "Stop {}", "restart": "Restart {}",
        "update": "Update {}", "undo_update": "Undo the {} update",
        "update_all": "Update everything", "direct": "Change access to {}",
        "connect": "Reconnect apps", "backup": "Back up", "restore": "Restore a backup",
    }

    def submit(self, action, app=None, **options):
        name = None
        if app is not None:
            known, _ = self.manifests()
            if app not in known and not self.state.app(app):
                raise HavenError(f"There is no app called {app!r}.")
            name = known.get(app, {}).get("name", app)
        with self.state.lock:
            for job in self.state.query(
                    "SELECT id, action, app FROM jobs WHERE status IN ('queued','running')"):
                if job["action"] == action and job["app"] == app:
                    return job["id"]  # a double click does not queue the work twice
            job_id = self.state.add_job(action, app, self.TITLES[action].format(name))
            self._options = getattr(self, "_options", {})
            self._options[job_id] = options
        self.wake.set()
        return job_id

    def recover(self):
        """After a crash or reboot, undo any update that was cut off."""
        self.state.run("UPDATE jobs SET status='failed', ended_at=?, error="
                       "'Haven restarted while this was running.'"
                       " WHERE status IN ('queued','running')", time.time())
        for app_id, row in self.state.apps().items():
            if row["status"] == "updating":
                self.submit("undo_update", app_id)
            elif row["status"] == "installing":
                self.state.set_app(app_id, status="failed")

    def _dispatch(self, job, log):
        action, app = job["action"], job["app"]
        options = getattr(self, "_options", {}).pop(job["id"], {})
        if action in ("start", "stop", "restart"):
            return self.do_power(log, app, action)
        method = getattr(self, "do_" + action)
        return method(log, app, **options) if app else method(log, **options)

    def work_forever(self):
        """One job at a time, so two changes can never collide."""
        while True:
            rows = self.state.query(
                "SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1")
            if not rows:
                self.wake.wait(5)
                self.wake.clear()
                continue
            job = rows[0]
            self.state.set_job(job["id"], status="running")

            def log(line, job_id=job["id"]):
                self.state.log(job_id, time.strftime("%H:%M:%S ") + str(line))

            try:
                self._dispatch(job, log)
                self.state.set_job(job["id"], status="done", ended_at=time.time())
            except HavenError as exc:
                log(exc)
                self.state.set_job(job["id"], status="failed", ended_at=time.time(),
                                   error=str(exc).split("\n")[0])
            except Exception as exc:  # keep the worker alive whatever happens
                log(f"Unexpected error: {type(exc).__name__}: {exc}")
                self.state.set_job(job["id"], status="failed", ended_at=time.time(),
                                   error=f"Unexpected error: {type(exc).__name__}: {exc}")


def _port_is_free(port, host="127.0.0.1"):
    import socket
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        with socket.socket(socket.AF_INET, kind) as probe:
            if kind == socket.SOCK_STREAM:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, port))
            except OSError:
                return False
    return True
