"""The privileged half of Haven.

Runs as root and listens on a local socket. The web dashboard has no rights of
its own: it can only ask for the actions listed below, by name.
"""
import json
import os
import pwd
import socket
import socketserver
import struct
import sys
import threading

from . import common
from .common import HavenError, load_settings
from .engine import Engine

MAX_REQUEST = 64 * 1024
JOB_ACTIONS = {
    # action: (needs an app, {option: type}, root only)
    "install": (True, {"answers": dict}, False),
    "remove": (True, {"delete_settings": bool}, False),
    "start": (True, {}, False),
    "stop": (True, {}, False),
    "restart": (True, {}, False),
    "update": (True, {}, False),
    "undo_update": (True, {}, False),
    "direct": (True, {"on": bool}, False),
    "update_all": (False, {}, False),
    "connect": (False, {}, False),
    "backup": (False, {"auto": bool}, False),
    "setup": (False, {}, True),
    "restore": (False, {"path": str}, True),
}


def handle(engine, request, is_root):
    action = request.get("action")
    app = request.get("app")
    if app is not None and not isinstance(app, str):
        raise HavenError("app must be a name")
    if action == "overview":
        return engine.overview()
    if app is not None:
        app = engine.real_id(app)
    if action == "login_details":
        return engine.login_details(app)
    if action == "logs":
        return engine.app_logs(app, request.get("lines", 300))
    if action == "job":
        job = engine.state.job(int(request.get("id", 0)))
        if not job:
            raise HavenError("There is no such job.")
        return job
    if action == "backups":
        return engine.backups()
    if action == "delete_backup":
        return engine.delete_backup(request.get("name"))
    if action in JOB_ACTIONS:
        needs_app, allowed, root_only = JOB_ACTIONS[action]
        if root_only and not is_root:
            raise HavenError("Only root can do that, from the server's command line.")
        if needs_app != (app is not None):
            raise HavenError("That action needs an app." if needs_app
                             else "That action does not take an app.")
        options = {}
        for name, kind in allowed.items():
            if name in request:
                if not isinstance(request[name], kind):
                    raise HavenError(f"{name} has the wrong type")
                options[name] = request[name]
        if action == "direct" and "on" not in options:
            raise HavenError("Say whether to turn it on or off.")
        if action == "restore" and "path" not in options:
            raise HavenError("Which backup file?")
        return {"job": engine.submit(action, app, **options)}
    raise HavenError(f"Unknown action {action!r}")


def make_handler(engine, allowed_uids):
    class Handler(socketserver.StreamRequestHandler):
        timeout = 60

        def handle(self):
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in allowed_uids:
                return
            try:
                line = self.rfile.readline(MAX_REQUEST)
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError
                reply = {"ok": True, "result": handle(engine, request, uid == 0)}
            except HavenError as exc:
                reply = {"ok": False, "error": str(exc)}
            except (ValueError, TypeError):
                reply = {"ok": False, "error": "The request was not understood."}
            except OSError as exc:
                reply = {"ok": False, "error": f"The server reported: {exc}"}
            try:
                self.wfile.write(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass

    return Handler


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    settings = load_settings()
    web = pwd.getpwnam(settings["web_user"])
    engine = Engine(settings)
    common.RUN.mkdir(parents=True, exist_ok=True)
    common.SOCKET.unlink(missing_ok=True)
    old_mask = os.umask(0o177)
    server = Server(str(common.SOCKET), make_handler(engine, {0, web.pw_uid}))
    os.umask(old_mask)
    os.chown(common.SOCKET, 0, web.pw_gid)
    os.chmod(common.SOCKET, 0o660)
    engine.recover()
    threading.Thread(target=engine.work_forever, daemon=True).start()
    print("Haven agent is ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (HavenError, KeyError) as exc:
        sys.exit(f"haven-agent: {exc}")
