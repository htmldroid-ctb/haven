"""Introduces the apps to each other through their own APIs.

Which app plays which part comes from the `connect` block in each manifest.
Anything already set up in an app is left alone, so this is safe to repeat.
"""
import json
import re
import time
import xml.etree.ElementTree as ET

from .common import HavenError, http


def read_api_key(path):
    """The key in an app's own settings, in case it was changed there."""
    try:
        if path.is_symlink():
            return None
        if path.suffix == ".ini":
            found = re.search(r"^api_key\s*=\s*(\w+)\s*$", path.read_text(), re.M)
            return found[1] if found else None
        return ET.parse(path).getroot().findtext("ApiKey") or None
    except (OSError, ET.ParseError, UnicodeDecodeError):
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


def _add_categories(app, libraries, log):
    """qBittorrent needs to know which folder belongs to which category."""
    for library in libraries:
        category = library["connect"]["category"]
        status, _ = http("POST", app["base"] + "/api/v2/torrents/createCategory",
                         {"category": category, "savePath": f"/data/torrents/{category}"},
                         form=True)
        if status == 409:
            continue  # the category is already there
        if status >= 400:
            raise HavenError(f"{app['name']} answered {status} when adding"
                             f" the category {category}")
        log(f"{app['name']}: added the category {category}")


def _setup_library(app, downloaders, log):
    conf = app["connect"]
    api = Api(app["name"], app["base"] + conf["api"], app["key"])
    root = conf["root_folder"]
    existing = [f.get("path", "").rstrip("/") for f in api.call("GET", "/rootfolder")]
    if root not in existing:
        api.call("POST", "/rootfolder", {"path": root, **conf.get("root_folder_extra", {})})
        log(f"{app['name']}: library folder set to {root}")
    if not downloaders:
        return
    clients = api.call("GET", "/downloadclient")
    known = {c.get("implementation") for c in clients}
    schemas, problems = None, []
    for downloader in downloaders:
        client = downloader["connect"]
        if client["implementation"] in known:
            continue
        schemas = schemas or api.call("GET", "/downloadclient/schema")
        fields = {"host": downloader["id"], "port": client.get("port", downloader["port"]),
                  "apiKey": downloader["key"], "password": downloader["password"],
                  **client.get("fields", {}), conf["category_field"]: conf["category"]}
        if not client.get("uses_key"):
            fields.pop("apiKey")
        if not client.get("uses_password"):
            if "password" not in client.get("fields", {}):
                fields.pop("password")
        # The first client of a kind gets the downloads. Later ones are spares.
        protocol = client.get("protocol", "torrent")
        same_kind = sum(1 for c in clients if c.get("protocol") == protocol)
        item = _from_schema(
            schemas, client["implementation"], fields, name=downloader["name"], enable=True,
            protocol=protocol, priority=min(50, 1 + 10 * same_kind),
            removeCompletedDownloads=True, removeFailedDownloads=True)
        try:
            # forceSave skips an app's advisory warnings. Real connection errors still count.
            _retry(lambda item=item: api.call("POST", "/downloadclient?forceSave=true", item))
        except HavenError as exc:
            problems.append(f"{downloader['name']}: {exc}")
            continue
        clients.append(item)
        log(f"{app['name']}: connected to {downloader['name']}")
    if problems:
        raise HavenError(" ".join(problems))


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
    """`apps`: dicts with id, name, base, port, key, password, connect. Returns problems."""
    kinds = {}
    for app in apps:
        if app["connect"]:
            kinds.setdefault(app["connect"].get("kind"), []).append(app)
    libraries = kinds.get("library", [])
    downloaders = kinds.get("download", [])
    steps = []
    for app in downloaders:
        if app["connect"].get("make_categories") and libraries:
            steps.append((app, lambda app=app: _add_categories(app, libraries, log)))
    for lib in libraries:
        steps.append((lib, lambda lib=lib: _setup_library(lib, downloaders, log)))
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
