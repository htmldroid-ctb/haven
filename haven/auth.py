"""Password, two-step codes and sessions for the one person who owns this server."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import threading
import time

from . import common
from .common import HavenError, write_atomic

SESSION_DAYS = 30
MIN_PASSWORD = 10
_scrypt_slots = threading.Semaphore(2)  # hashing is memory-heavy on purpose


def _scrypt(password, salt):
    with _scrypt_slots:
        return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 15, r=8, p=1,
                              maxmem=64 * 1024 * 1024, dklen=32)


def hash_password(password):
    if len(password) < MIN_PASSWORD:
        raise HavenError(f"Use at least {MIN_PASSWORD} characters for the password.")
    if len(password) > 1024:
        raise HavenError("That password is too long.")
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_scrypt(password, salt).hex()}"


def check_password(password, stored):
    try:
        _, salt, expected = stored.split("$")
        return hmac.compare_digest(_scrypt(password[:1024], bytes.fromhex(salt)),
                                   bytes.fromhex(expected))
    except (ValueError, AttributeError):
        return False


def totp_code(secret, step):
    key = base64.b32decode(secret)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 15
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1000000:06d}"


def totp_step(secret, code, now=None):
    """The time step a code belongs to, or None if it is wrong."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    current = int((now or time.time()) // 30)
    for step in (current, current - 1, current + 1):
        if hmac.compare_digest(totp_code(secret, step), code):
            return step
    return None


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    """A small JSON file. The command line edits the same file, so reads check for changes."""

    def __init__(self, folder=None, owner=None):
        self.path = (folder or common.WEB_VAR) / "auth.json"
        self.owner = owner
        self.lock = threading.RLock()
        self._stamp, self._data = None, {}

    def _load(self):
        try:
            info = os.stat(self.path)
            stamp = (info.st_mtime_ns, info.st_ino)
            if stamp != self._stamp:
                self._data = json.loads(self.path.read_text())
                self._stamp = stamp
        except FileNotFoundError:
            self._data, self._stamp = {}, None
        return self._data

    def _save(self, data):
        write_atomic(self.path, json.dumps(data), 0o600, self.owner)
        self._stamp = None

    def set_password(self, password):
        """Change the password and sign out every device."""
        hashed = hash_password(password)
        with self.lock:
            data = dict(self._load())
            data.update(password=hashed, sessions={})
            self._save(data)

    @property
    def two_step(self):
        with self.lock:
            return bool(self._load().get("totp"))

    def set_two_step(self, secret):
        with self.lock:
            data = dict(self._load())
            data["totp"], data["totp_last"] = secret, 0
            self._save(data)

    def verify(self, password, code):
        """Returns 'ok', 'bad' or 'code' (the password is right, a code is needed)."""
        with self.lock:
            stored = self._load().get("password", "")
        if not check_password(password, stored):
            return "bad"
        with self.lock:
            data = dict(self._load())
            secret = data.get("totp")
            if not secret:
                return "ok"
            if not code:
                return "code"
            step = totp_step(secret, code)
            if step is None or step <= data.get("totp_last", 0):
                return "bad"  # wrong, or a code that was already used
            data["totp_last"] = step
            self._save(data)
            return "ok"

    def open_session(self):
        """Two separate keys: one runs the dashboard, one only opens the apps."""
        session, access = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.lock:
            data = dict(self._load())
            now = time.time()
            sessions = {k: v for k, v in data.get("sessions", {}).items()
                        if v["expires"] > now}
            sessions[_digest(session)] = {"access": _digest(access),
                                          "expires": now + SESSION_DAYS * 86400}
            data["sessions"] = sessions
            self._save(data)
        return session, access

    def session_ok(self, token):
        with self.lock:
            entry = self._load().get("sessions", {}).get(_digest(token or ""))
            return bool(entry and entry["expires"] > time.time())

    def access_ok(self, token):
        wanted = _digest(token or "")
        with self.lock:
            return any(v["access"] == wanted and v["expires"] > time.time()
                       for v in self._load().get("sessions", {}).values())

    def close_session(self, token):
        with self.lock:
            data = dict(self._load())
            sessions = dict(data.get("sessions", {}))
            if sessions.pop(_digest(token or ""), None):
                data["sessions"] = sessions
                self._save(data)


class Throttle:
    """Slows down password guessing from one address."""

    def __init__(self, limit=6, window=900):
        self.limit, self.window = limit, window
        self.failures, self.lock = {}, threading.Lock()

    @staticmethod
    def _group(address):
        # One IPv6 customer usually owns a whole /64, so count it as one address.
        return ":".join(address.split(":")[:4]) if ":" in address else address

    def wait(self, address):
        """Seconds this address still has to wait, 0 if it may try."""
        with self.lock:
            now = time.time()
            recent = [t for t in self.failures.get(self._group(address), [])
                      if now - t < self.window]
            return int(recent[0] + self.window - now) + 1 if len(recent) >= self.limit else 0

    def failed(self, address):
        with self.lock:
            now = time.time()
            if len(self.failures) > 5000:
                self.failures = {k: v for k, v in self.failures.items()
                                 if now - v[-1] < self.window}
            entry = self.failures.setdefault(self._group(address), [])
            entry.append(now)
            del entry[:-self.limit]

    def clear(self, address):
        with self.lock:
            self.failures.pop(self._group(address), None)
