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

FIELDS = {
    "id", "name", "summary", "image", "web", "health", "config_path", "mounts",
    "folders", "env", "torrent_port", "files", "api_key", "connect",
    "own_login", "backup_exclude", "stop_seconds", "next_step", "order",
}


def _inside(value, what):
    """A relative path that cannot climb out of its parent folder."""
    path = PurePosixPath(str(value))
    if path.is_absolute() or ".." in path.parts:
        raise HavenError(f"{what} must be a relative path without '..': {value}")
    return str(path)


def check(raw, source, reserved=()):
    def need(condition, message):
        if not condition:
            raise HavenError(f"{source}: {message}")

    need(isinstance(raw, dict), "is not a YAML mapping")
    unknown = set(raw) - FIELDS
    need(not unknown, f"unknown field(s): {', '.join(sorted(unknown))}")
    app_id = str(raw.get("id", ""))
    need(ID_RE.match(app_id), "id must be lowercase letters, digits and dashes")
    need(app_id not in RESERVED | set(reserved), f"the id {app_id!r} is reserved")
    image = str(raw.get("image", ""))
    need(IMAGE_RE.match(image), "image must look like registry/name:tag")
    web = raw.get("web") or {}
    port = web.get("port")
    need(isinstance(port, int) and 0 < port < 65536, "web.port must be a port number")
    config_path = str(raw.get("config_path", "/config"))
    need(config_path.startswith("/") and ".." not in config_path,
         "config_path must be an absolute path in the container")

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
        "web": {"port": port},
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
                manifest = check(yaml.safe_load(path.read_text()), path.name, reserved)
                manifest["custom"] = custom
                apps[manifest["id"]] = manifest
            except (HavenError, yaml.YAMLError, ValueError, AttributeError,
                    TypeError) as exc:
                problems.append(str(exc))
    return dict(sorted(apps.items(), key=lambda kv: (kv[1]["order"], kv[0]))), problems
