"""Talks to the agent over its local socket."""
import json
import socket

from . import common
from .common import HavenError


def ask(action, timeout=60, **fields):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(common.SOCKET))
            sock.sendall(json.dumps({"action": action, **fields}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                line = stream.readline()
    except PermissionError:
        raise HavenError("You need to be root for this. Try: sudo haven ...")
    except OSError:
        raise HavenError("The Haven agent is not running."
                         " Check it with: systemctl status haven-agent")
    if not line:
        raise HavenError("The Haven agent closed the connection.")
    reply = json.loads(line)
    if not reply["ok"]:
        raise HavenError(reply["error"])
    return reply["result"]
