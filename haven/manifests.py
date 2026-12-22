"""Loads and checks app manifests (one YAML file per app).

A manifest can only describe what Haven understands. There is deliberately no
way to pass raw Docker options, so a manifest cannot ask for a privileged
container or mount a folder outside the config and data folders.
"""
import re
from pathlib import PurePosixPath

import yaml

from . import common
from .common import HavenError

ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:-]*:[A-Za-z0-9._-]+$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RESERVED = {"panel", "proxy", "haven", "www"}
CATEGORIES = {
    "download": "Downloading", "automation": "Finding and organising",
    "media": "Watching, listening and reading", "files": "Files and sync",
    "chat": "Chat", "server": "Server tools", "custom": "Your own",
}

FIELDS = {
    "id", "name", "summary", "image", "web", "health", "config_path", "mounts",
    "folders", "env", "torrent_port", "files", "api_key", "connect",
    "own_login", "backup_exclude", "stop_seconds", "next_step", "order",
    "category", "starter", "aliases", "user", "owner", "command", "shm_mb",
    "public_ports", "login", "ask", "needs", "no_web", "open_path", "side_port",
    "data_files", "private_folders", "host_access",
}
# These reach beyond the container, so only Haven's own definitions may use them.
TRUSTED_FIELDS = {"network_admin", "host_monitor", "setup_command"}


def _inside(value, what):
    """A relative path that cannot climb out of its parent folder."""
    path = PurePosixPath(str(value))
    if path.is_absolute() or ".." in path.parts:
        raise HavenError(f"{what} must be a relative path without '..': {value}")
    return str(path)


def check(raw, source, reserved=(), trusted=False):
    def need(condition, message):
        if not condition:
            raise HavenError(f"{source}: {message}")

    need(isinstance(raw, dict), "is not a YAML mapping")
    unknown = set(raw) - FIELDS - (TRUSTED_FIELDS if trusted else set())
    need(not unknown, f"unknown field(s): {', '.join(sorted(unknown))}")
    app_id = str(raw.get("id", ""))
    need(ID_RE.match(app_id), "id must be lowercase letters, digits and dashes")
    need(app_id not in RESERVED | set(reserved), f"the id {app_id!r} is reserved")
    image = str(raw.get("image", ""))
    need(IMAGE_RE.match(image), "image must look like registry/name:tag")
    def port_number(value, what):
        need(isinstance(value, int) and not isinstance(value, bool) and 0 < value < 65536,
             f"{what} must be a port number")
        return value

    web = raw.get("web") or {}
    no_web = bool(raw.get("no_web", False))
    if not no_web:
        port_number(web.get("port"), "web.port")
        need(web.get("scheme", "http") in ("http", "https"), "web.scheme must be http or https")
    # One folder in the container, or several subfolders that each go somewhere else.
    config_path = raw.get("config_path", "/config")
    if not isinstance(config_path, dict):
        config_path = {".": config_path}
    config_path = {_inside(k, f"{source}: config_path"): str(v)
                   for k, v in config_path.items()}
    need(config_path and all(v.startswith("/") and ".." not in v and ":" not in v
                             for v in config_path.values()),
         "config_path must be an absolute path in the container")
    public_ports = []
    for item in raw.get("public_ports") or []:
        protocols = item.get("protocols") or ["tcp"]
        need(set(protocols) <= {"tcp", "udp"}, "protocols can be tcp and udp")
        public_ports.append({"port": port_number(item.get("port"), "public_ports"),
                             "protocols": list(protocols),
                             "label": str(item.get("label", ""))})
    questions = []
    for item in raw.get("ask") or []:
        need(ENV_RE.match(str(item.get("env", ""))), "every ask needs an env name")
        pattern = str(item.get("pattern", r"[^\r\n]{0,300}"))
        re.compile(pattern)
        questions.append({"env": str(item["env"]), "label": str(item.get("label", item["env"])),
                          "help": str(item.get("help", "")), "pattern": pattern,
                          "default": str(item.get("default", "")),
                          "optional": bool(item.get("optional", False))})
    side = raw.get("side_port")
    if side:
        port_number(side.get("port"), "side_port.port")
        need(re.match(r"^/[a-z0-9-]+/$", str(side.get("path", ""))),
             "side_port.path must look like /name/")
    owner = str(raw.get("owner", ""))
    need(not owner or re.match(r"^\d+:\d+$", owner), "owner must look like 1000:1000")
    command = raw.get("command") or []
    need(isinstance(command, list), "command must be a list")
    category = str(raw.get("category", "custom"))
    need(category in CATEGORIES, f"category must be one of {', '.join(CATEGORIES)}")
    aliases = [str(a) for a in raw.get("aliases") or []]
    need(all(ID_RE.match(a) for a in aliases), "aliases must look like ids")

    mounts = []
    for mount in raw.get("mounts") or []:
        target = str(mount.get("target", ""))
        need(target.startswith("/") and ".." not in target and ":" not in target,
             "mounts need an absolute target")
        mounts.append({
            "source": _inside(mount.get("source", "."), f"{source}: mount source"),
            "target": target,
            "read_only": bool(mount.get("read_only", False)),
        })
    env = {}
    for key, value in (raw.get("env") or {}).items():
        need(ENV_RE.match(str(key)), f"bad environment variable name {key!r}")
        env[str(key)] = str(value)
    files = []
    for item in raw.get("files") or []:
        files.append({
            "path": _inside(item.get("path", ""), f"{source}: file path"),
            "content": str(item.get("content", "")),
        })
    health = raw.get("health") or {}
    return {
        "id": app_id,
        "name": str(raw.get("name", app_id)),
        "summary": str(raw.get("summary", "")),
        "image": image,
        "web": None if no_web else {"port": web["port"],
                                    "scheme": web.get("scheme", "http")},
        "category": category,
        "starter": bool(raw.get("starter", False)),
        "aliases": aliases,
        "user": bool(raw.get("user", False)),
        "owner": owner,
        "command": [str(part) for part in command],
        "shm_mb": int(raw.get("shm_mb", 0)),
        "public_ports": public_ports,
        "login": raw.get("login") or None,
        "ask": questions,
        "needs": [str(n) for n in raw.get("needs") or []],
        "open_path": str(raw.get("open_path", "/")),
        "side_port": {"path": side["path"], "port": side["port"]} if side else None,
        "data_files": [_inside(p, f"{source}: data_files") for p in raw.get("data_files") or []],
        "private_folders": [_inside(f, f"{source}: private_folders")
                            for f in raw.get("private_folders") or []],
        "host_access": bool(raw.get("host_access", False)),
        "network_admin": bool(raw.get("network_admin", False)),
        "host_monitor": bool(raw.get("host_monitor", False)),
        "setup_command": [str(part) for part in raw.get("setup_command") or []],
        "health": {"path": str(health.get("path", "/")),
                   "timeout": int(health.get("timeout", 180))},
        "config_path": config_path,
        "mounts": mounts,
        "folders": [_inside(f, f"{source}: folder") for f in raw.get("folders") or []],
        "env": env,
        "torrent_port": bool(raw.get("torrent_port", False)),
        "files": files,
        "api_key": raw.get("api_key") or None,
        "connect": raw.get("connect") or None,
        "own_login": raw.get("own_login") or None,
        "backup_exclude": [_inside(p, f"{source}: backup_exclude")
                           for p in raw.get("backup_exclude") or []],
        "stop_seconds": int(raw.get("stop_seconds", 30)),
        "next_step": str(raw.get("next_step", "")),
        "order": int(raw.get("order", 100)),
    }


def load_all(reserved=()):
    """Return ({id: manifest}, [problems]). A bad custom file never blocks the rest."""
    apps, problems = {}, []
    for folder, custom in ((common.BUILTIN_APPS, False), (common.CUSTOM_APPS, True)):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.yaml")):
            try:
                manifest = check(yaml.safe_load(path.read_text()), path.name, reserved,
                                 trusted=not custom)
                manifest["custom"] = custom
                apps[manifest["id"]] = manifest
            except (HavenError, yaml.YAMLError, ValueError, AttributeError,
                    TypeError, KeyError, re.error) as exc:
                problems.append(str(exc))
    return dict(sorted(apps.items(), key=lambda kv: (kv[1]["order"], kv[0]))), problems
