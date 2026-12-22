"""Paths, settings and small helpers shared by every Haven process."""
import json
import os
import re
import ssl
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ETC = Path(os.environ.get("HAVEN_ETC", "/etc/haven"))
VAR = Path(os.environ.get("HAVEN_VAR", "/var/lib/haven"))
WEB_VAR = Path(os.environ.get("HAVEN_WEB_VAR", "/var/lib/haven-web"))
RUN = Path(os.environ.get("HAVEN_RUN", "/run/haven"))
BUILTIN_APPS = Path(os.environ.get(
    "HAVEN_APPS", str(Path(__file__).resolve().parent.parent / "apps")))
CUSTOM_APPS = ETC / "apps.d"
SETTINGS = ETC / "config.json"
SOCKET = RUN / "agent.sock"

# Every app container joins this private network and can reach the others by id.
NETWORK = "haven"
SUBNET = "172.30.77.0/24"

HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")

DEFAULTS = {
    "domain": "",             # apps are served at <app>.<domain>
    "panel_name": "panel",    # the dashboard is served at <panel_name>.<domain>
    "tls": "auto",            # auto = Let's Encrypt, internal = self-signed
    "email": "",
    "data_dir": "/data",
    "uid": 1000,
    "gid": 1000,
    "web_user": "haven-web",
    "timezone": "Etc/UTC",
    "web_port": 8790,
    "http_port": 80,
    "https_port": 443,
    "first_app_port": 21000,
    "proxy_image": "caddy:2",
}


class HavenError(Exception):
    """An error with a message that is safe and useful to show to the user."""


def load_settings():
    try:
        saved = json.loads(SETTINGS.read_text())
    except FileNotFoundError:
        raise HavenError(f"{SETTINGS} is missing. Run install.sh first.")
    except ValueError as exc:
        raise HavenError(f"{SETTINGS} is not valid JSON: {exc}")
    settings = {**DEFAULTS, **saved}
    if not HOSTNAME_RE.match(settings["domain"]):
        raise HavenError(f"The domain in {SETTINGS} is not valid: {settings['domain']!r}")
    if settings["tls"] not in ("auto", "internal"):
        raise HavenError('"tls" must be "auto" or "internal"')
    settings["panel_host"] = f"{settings['panel_name']}.{settings['domain']}"
    return settings


def public_url(settings, host):
    port = settings["https_port"]
    return f"https://{host}" + ("" if port == 443 else f":{port}")


def write_atomic(path, text, mode=0o600, owner=None):
    """Replace a file in one step, so a crash never leaves half a file."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        if owner:
            os.chown(tmp, *owner)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# Haven only ever talks to apps on this machine, so system proxies are ignored.
# Some of them only speak HTTPS with a certificate they made themselves. That is fine
# here, because the connection never leaves the machine.
_local_tls = ssl._create_unverified_context()
_opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_local_tls),
    _NoRedirect())


def http(method, url, body=None, headers=None, timeout=15, form=False):
    """Return (status, text). Network failures raise OSError."""
    if not re.match(r"https?://127\.0\.0\.1:\d+(/|$)", url):
        raise ValueError(f"Haven only talks to apps on this machine, not to {url}")
    headers = dict(headers or {})
    data = None
    if body is not None:
        if form:
            from urllib.parse import urlencode
            data = urlencode(body).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            data = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _opener.open(request, timeout=timeout) as reply:
            return reply.status, reply.read(8 << 20).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(1 << 20).decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise OSError(str(exc.reason))
    except (ValueError, EOFError) as exc:
        raise OSError(str(exc))
    except Exception as exc:  # http.client errors while an app is still starting
        if isinstance(exc, OSError):
            raise
        raise OSError(f"{type(exc).__name__}: {exc}")
