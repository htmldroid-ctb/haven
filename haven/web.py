"""The dashboard. Runs without any special rights and passes requests to the agent."""
import base64
import json
import mimetypes
import re
import secrets
import subprocess
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import auth, client
from .common import HavenError, load_settings, public_url
from .metrics import Metrics

STATIC = Path(__file__).resolve().parent / "static"
MAX_BODY = 64 * 1024
SESSION_COOKIE = "__Host-haven_session"
ACCESS_COOKIE = "haven_access"
APP_ACTIONS = {"install", "remove", "start", "stop", "restart", "update", "undo_update",
               "direct"}
GLOBAL_ACTIONS = {"update_all", "connect", "backup"}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self';"
       " img-src 'self' data:; connect-src 'self'; form-action 'self';"
       " base-uri 'none'; frame-ancestors 'none'")


class App:
    def __init__(self, settings):
        self.settings = settings
        self.store = auth.Store()
        self.throttle = auth.Throttle()
        self.metrics = Metrics(settings["data_dir"])
        self.pending_two_step = {}
        self.origin = public_url(settings, settings["panel_host"])

    def safe_next(self, target):
        """Only ever send someone on to this server's own apps."""
        try:
            parts = urlsplit(target or "")
            own_port = self.settings["https_port"]
            if parts.scheme == "https" and not parts.username and not parts.password \
                    and "\\" not in target \
                    and (parts.hostname or "").endswith("." + self.settings["domain"]) \
                    and (parts.port or 443) == own_port:
                return target
        except ValueError:
            pass
        return "/"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Haven"
    sys_version = ""
    timeout = 30
    app = None

    # ---- plumbing ----

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", kind="application/json", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
        sent = {name.lower() for name, _ in headers}
        if "cache-control" not in sent:
            self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, value, status=200, headers=()):
        self.reply(status, json.dumps(value).encode(), headers=headers)

    def fail(self, status, message, **extra):
        self.send_json({"error": message, **extra}, status)

    def cookie(self, name):
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        return jar[name].value if name in jar else None

    @property
    def address(self):
        # Caddy is the only client and sets this header itself.
        return (self.headers.get("X-Forwarded-For") or self.client_address[0]) \
            .split(",")[-1].strip()

    def signed_in(self):
        return self.app.store.session_ok(self.cookie(SESSION_COOKIE))

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            raise HavenError("The request is too large.")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError
        return data

    # ---- GET ----

    def do_GET(self):
        try:
            self.route_get()
        except HavenError as exc:
            self.fail(502, str(exc))
        except (ValueError, KeyError):
            self.fail(400, "The request was not understood.")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    do_HEAD = do_GET

    def route_get(self):
        path = urlsplit(self.path).path
        if path == "/auth/check":
            return self.auth_check()
        if path.startswith("/static/"):
            return self.static(path[len("/static/"):])
        if path == "/login":
            if self.signed_in():
                query = parse_qs(urlsplit(self.path).query)
                target = self.app.safe_next((query.get("next") or [""])[0])
                # Only skip the form if the app cookie works too, or this would loop.
                if self.app.store.access_ok(self.cookie(ACCESS_COOKIE)):
                    return self.reply(302, headers=[("Location", target)])
            return self.static("login.html")
        if path == "/":
            if not self.signed_in():
                return self.reply(302, headers=[("Location", "/login")])
            return self.static("index.html")
        if not path.startswith("/api/"):
            return self.fail(404, "There is nothing here.")
        if not self.signed_in():
            return self.fail(401, "Sign in first.")
        if path == "/api/overview":
            data = client.ask("overview")
            data["metrics"] = self.app.metrics.snapshot()
            data["two_step"] = self.app.store.two_step
            return self.send_json(data)
        if path == "/api/backups":
            return self.send_json(client.ask("backups"))
        match = re.fullmatch(r"/api/jobs/(\d+)", path)
        if match:
            return self.send_json(client.ask("job", id=int(match[1])))
        match = re.fullmatch(r"/api/apps/([a-z0-9-]+)/logs", path)
        if match:
            return self.send_json({"text": client.ask("logs", app=match[1])})
        match = re.fullmatch(r"/api/apps/([a-z0-9-]+)/login", path)
        if match:
            return self.send_json(client.ask("login_details", app=match[1]))
        return self.fail(404, "There is nothing here.")

    def static(self, name):
        path = STATIC / name
        if "/" in name or name.startswith(".") or not path.is_file():
            return self.fail(404, "There is nothing here.")
        kind = {"woff2": "font/woff2", "js": "text/javascript"}.get(
            path.suffix[1:], mimetypes.guess_type(name)[0] or "application/octet-stream")
        if kind.startswith("text/"):
            kind += "; charset=utf-8"
        cache = "max-age=604800" if path.suffix == ".woff2" else "no-cache"
        if path.suffix == ".html":
            cache = "no-store"
        self.reply(200, path.read_bytes(), kind, [("Cache-Control", cache)])

    def auth_check(self):
        """Caddy asks this before it lets a request through to an app."""
        if self.app.store.access_ok(self.cookie(ACCESS_COOKIE)):
            return self.reply(200)
        method = self.headers.get("X-Forwarded-Method", "GET")
        if method == "GET" and "text/html" in self.headers.get("Accept", ""):
            host = self.headers.get("X-Forwarded-Host", "")
            target = f"https://{host}{self.headers.get('X-Forwarded-Uri', '/')}"
            return self.reply(302, headers=[
                ("Location", f"{self.app.origin}/login?next={quote(target, safe='')}")])
        return self.fail(401, "Sign in to Haven first.")

    # ---- POST ----

    def do_POST(self):
        try:
            body = self.read_body()
            # Another site, or one of the apps, cannot send this header along with
            # the owner's cookies, so it cannot press buttons here.
            if self.headers.get("X-Haven") != "1" \
                    or self.headers.get("Origin") != self.app.origin:
                return self.fail(403, "This request did not come from the dashboard.")
            self.route_post(urlsplit(self.path).path, body)
        except HavenError as exc:
            self.fail(400, str(exc))
        except (ValueError, KeyError, TypeError):
            self.fail(400, "The request was not understood.")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def route_post(self, path, body):
        if path == "/api/login":
            return self.login(body)
        if not self.signed_in():
            return self.fail(401, "Sign in first.")
        if path == "/api/logout":
            self.app.store.close_session(self.cookie(SESSION_COOKIE))
            return self.send_json({}, headers=self.cookies("", "", 0))
        if path == "/api/password":
            return self.change_password(body)
        if path.startswith("/api/two-step/"):
            return self.two_step(path.rsplit("/", 1)[1], body)
        if path == "/api/backups/delete":
            client.ask("delete_backup", name=str(body.get("name", "")))
            return self.send_json({})
        match = re.fullmatch(r"/api/apps/([a-z0-9-]+)/([a-z_]+)", path)
        if match and match[2] in APP_ACTIONS:
            options = {}
            if match[2] == "install" and isinstance(body.get("answers"), dict):
                options["answers"] = {str(k): str(v) for k, v in body["answers"].items()}
            if match[2] == "remove":
                options["delete_settings"] = body.get("delete_settings") is True
            if match[2] == "direct":
                options["on"] = body.get("on") is True
            return self.send_json(client.ask(match[2], app=match[1], **options))
        match = re.fullmatch(r"/api/([a-z_]+)", path)
        if match and match[1] in GLOBAL_ACTIONS:
            return self.send_json(client.ask(match[1]))
        return self.fail(404, "There is nothing here.")

    def cookies(self, session, access, age):
        common = f"; Max-Age={age}; Secure; HttpOnly; SameSite=Lax; Path=/"
        return [("Set-Cookie", f"{SESSION_COOKIE}={session}{common}"),
                ("Set-Cookie", f"{ACCESS_COOKIE}={access}{common};"
                               f" Domain={self.app.settings['domain']}")]

    def guard(self, password, code=None):
        """Check a password while limiting guesses. Returns None after replying."""
        wait = self.app.throttle.wait(self.address)
        if wait:
            self.fail(429, f"Too many wrong tries. Wait {-(-wait // 60)} minutes.")
            return None
        result = self.app.store.verify(str(password or ""), code)
        if result == "bad":
            self.app.throttle.failed(self.address)
            print(f"Failed sign-in from {self.address}", flush=True)
        return result

    def login(self, body):
        result = self.guard(body.get("password"), str(body.get("code") or ""))
        if result is None:
            return
        if result == "code":
            return self.fail(401, "Enter the code from your authenticator app.",
                             need_code=True)
        if result != "ok":
            return self.fail(401, "That password or code is not right."
                             if self.app.store.two_step else "That password is not right.",
                             need_code=self.app.store.two_step)
        self.app.throttle.clear(self.address)
        session, access = self.app.store.open_session()
        self.send_json({"next": self.app.safe_next(str(body.get("next") or ""))},
                       headers=self.cookies(session, access, auth.SESSION_DAYS * 86400))

    def change_password(self, body):
        result = self.guard(body.get("current"))
        if result is None:
            return
        if result == "bad":
            return self.fail(400, "The current password is not right.")
        self.app.store.set_password(str(body.get("new") or ""))
        session, access = self.app.store.open_session()
        self.send_json({}, headers=self.cookies(session, access,
                                                auth.SESSION_DAYS * 86400))

    def two_step(self, step, body):
        store = self.app.store
        key = self.cookie(SESSION_COOKIE)
        if step == "start":
            result = self.guard(body.get("password"))
            if result is None:
                return
            if result == "bad":
                return self.fail(400, "That password is not right.")
            secret = base64.b32encode(secrets.token_bytes(20)).decode()
            self.app.pending_two_step = {key: (secret, time.time())}
            label = quote(f"Haven:{self.app.settings['domain']}")
            uri = f"otpauth://totp/{label}?secret={secret}&issuer=Haven"
            return self.send_json({"secret": secret, "qr": _qr(uri)})
        if step == "confirm":
            secret, started = self.app.pending_two_step.get(key, (None, 0))
            if not secret or time.time() - started > 900:
                raise HavenError("That took too long. Start again.")
            if auth.totp_step(secret, body.get("code") or "") is None:
                raise HavenError("That code is not right. Check the time on your phone.")
            store.set_two_step(secret)
            self.app.pending_two_step = {}
            return self.send_json({})
        if step == "off":
            result = self.guard(body.get("password"))
            if result is None:
                return
            if result == "bad":
                return self.fail(400, "That password is not right.")
            store.set_two_step(None)
            return self.send_json({})
        return self.fail(404, "There is nothing here.")


def _qr(text):
    try:
        svg = subprocess.run(["qrencode", "-t", "SVG", "-m", "2", "-o", "-"],
                             input=text.encode(), capture_output=True, timeout=5, check=True)
        return "data:image/svg+xml;base64," + base64.b64encode(svg.stdout).decode()
    except (OSError, subprocess.SubprocessError):
        return None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def main():
    settings = load_settings()
    Handler.app = App(settings)
    threading.Thread(target=Handler.app.metrics.run, daemon=True).start()
    server = Server(("127.0.0.1", settings["web_port"]), Handler)
    print(f"Haven dashboard is ready for {Handler.app.origin}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except HavenError as exc:
        sys.exit(f"haven-web: {exc}")
