"""Introduces the apps to each other through their own APIs.

Which app plays which part comes from the `connect` block in each manifest.
Anything already set up in an app is left alone, so this is safe to repeat.
"""
import json
import time
import xml.etree.ElementTree as ET

from .common import HavenError, http


def read_api_key(path):
    """The key in an app's own config.xml, in case it was changed there."""
    try:
        if path.is_symlink():
            return None
        return ET.parse(path).getroot().findtext("ApiKey") or None
    except (OSError, ET.ParseError):
        return None


class Api:
    def __init__(self, name, base, key):
        self.name, self.base, self.headers = name, base, {"X-Api-Key": key or ""}

    def call(self, method, path, body=None):
        try:
            status, text = http(method, self.base + path, body, self.headers, timeout=60)
        except OSError as exc:
            raise HavenError(f"{self.name} did not answer: {exc}")
        if status >= 400:
            raise HavenError(f"{self.name} answered {status}: {_reason(text)}")
        try:
            return json.loads(text) if text.strip() else None
        except ValueError:
            raise HavenError(f"{self.name} sent an answer that is not JSON")


def _reason(text):
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return "; ".join(str(d.get("errorMessage", d)) for d in data)[:300]
        return str(data.get("message") or data.get("title") or data)[:300]
    except (ValueError, AttributeError):
        return text.strip()[:200] or "no details"


def _from_schema(schemas, implementation, values, **extra):
    """Fill in an app's own template, so new fields in later versions keep defaults."""
    template = next((s for s in schemas if s.get("implementation") == implementation), None)
    if not template:
        raise HavenError(f"this version has no {implementation} option")
    item = {k: v for k, v in template.items() if k not in ("id", "presets")}
    for field in item.get("fields", []):
        if field.get("name") in values:
            field["value"] = values[field["name"]]
    item.update(extra)
    return item


def _retry(step, tries=4, wait=5):
    for attempt in range(tries):
        try:
            return step()
        except HavenError:
            if attempt == tries - 1:
                raise
            time.sleep(wait)


def _setup_torrent_client(app, others, log):
    for other in others:
        category = other["connect"].get("category")
        if not category:
            continue
        status, text = http("POST", app["base"] + "/api/v2/torrents/createCategory",
                            {"category": category, "savePath": f"/data/torrents/{category}"},
                            form=True)
        if status == 409:
            continue  # the category is already there
        if status >= 400:
            raise HavenError(f"{app['name']} answered {status} when adding"
                             f" the category {category}")
        log(f"{app['name']}: added the category {category}")


def _setup_library(app, torrent, log):
    conf = app["connect"]
    api = Api(app["name"], app["base"] + conf["api"], app["key"])
    root = conf["root_folder"]
    existing = [f.get("path", "").rstrip("/") for f in api.call("GET", "/rootfolder")]
    if root not in existing:
        api.call("POST", "/rootfolder", {"path": root})
        log(f"{app['name']}: library folder set to {root}")
    if not torrent:
        return
    clients = api.call("GET", "/downloadclient")
    if any(c.get("implementation") == "QBittorrent" for c in clients):
        return
    schemas = api.call("GET", "/downloadclient/schema")
    client = _from_schema(
        schemas, "QBittorrent",
        {"host": torrent["id"], "port": torrent["port"],
         conf["category_field"]: conf["category"]},
        name=torrent["name"], enable=True, priority=1,
        removeCompletedDownloads=True, removeFailedDownloads=True)
    # forceSave skips an app's advisory warnings. Real connection errors still count.
    _retry(lambda: api.call("POST", "/downloadclient?forceSave=true", client))
    log(f"{app['name']}: connected to {torrent['name']}")


def _setup_indexers(app, libraries, log):
    api = Api(app["name"], app["base"] + app["connect"]["api"], app["key"])
    existing = {a.get("implementation") for a in api.call("GET", "/applications")}
    wanted = [lib for lib in libraries
              if lib["connect"].get("prowlarr_app")
              and lib["connect"]["prowlarr_app"] not in existing]
    if not wanted:
        return
    schemas = api.call("GET", "/applications/schema")
    for lib in wanted:
        item = _from_schema(
            schemas, lib["connect"]["prowlarr_app"],
            {"prowlarrUrl": f"http://{app['id']}:{app['port']}",
             "baseUrl": f"http://{lib['id']}:{lib['port']}",
             "apiKey": lib["key"]},
            name=lib["name"], syncLevel="fullSync")
        _retry(lambda: api.call("POST", "/applications?forceSave=true", item))
        log(f"{app['name']}: will send its indexers to {lib['name']}")


def connect_all(apps, log):
    """`apps`: dicts with id, name, base, port, key, connect. Returns problems."""
    kinds = {}
    for app in apps:
        if app["connect"]:
            kinds.setdefault(app["connect"].get("kind"), []).append(app)
    libraries = kinds.get("library", [])
    torrent = (kinds.get("torrent") or [None])[0]
    steps = []
    if torrent:
        steps.append((torrent, lambda: _setup_torrent_client(torrent, libraries, log)))
    for lib in libraries:
        steps.append((lib, lambda lib=lib: _setup_library(lib, torrent, log)))
    for idx in kinds.get("indexers", []):
        steps.append((idx, lambda idx=idx: _setup_indexers(idx, libraries, log)))
    problems = []
    for app, step in steps:
        try:
            step()
        except (HavenError, OSError, KeyError, TypeError, AttributeError) as exc:
            detail = str(exc) if isinstance(exc, (HavenError, OSError)) \
                else f"unexpected answer ({type(exc).__name__}: {exc})"
            problems.append(f"{app['name']}: {detail}")
            log(f"Could not finish connecting {app['name']}: {detail}")
    return problems
