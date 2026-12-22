"""Haven's own database: what is installed, which exact version, and job history."""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,          -- installing, installed, updating, failed
    image TEXT,                    -- exact image digest in use
    previous_image TEXT,           -- digest before the last update
    snapshot TEXT,                 -- settings copy taken before the last update
    host_port INTEGER NOT NULL,
    torrent_port INTEGER,
    direct INTEGER NOT NULL DEFAULT 0,
    installed_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS keys (app TEXT PRIMARY KEY, api_key TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS details (   -- like keys, these outlive a removed app
    app TEXT PRIMARY KEY,
    password TEXT,                 -- made by Haven for the app's own login
    answers TEXT NOT NULL DEFAULT '{}',  -- what the owner filled in at install
    side_port INTEGER
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    app TEXT,
    title TEXT NOT NULL,
    status TEXT NOT NULL,          -- queued, running, done, failed
    error TEXT,
    log TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    ended_at REAL
);
"""
JOBS_KEPT = 200


class State:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False,
                                  isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def query(self, sql, *args):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def run(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args)

    # apps
    def apps(self):
        return {row["id"]: row for row in self.query("SELECT * FROM apps")}

    def app(self, app_id):
        rows = self.query("SELECT * FROM apps WHERE id=?", app_id)
        return rows[0] if rows else None

    def set_app(self, app_id, **values):
        columns = ", ".join(f"{name}=?" for name in values)
        self.run(f"UPDATE apps SET {columns} WHERE id=?", *values.values(), app_id)

    def add_app(self, app_id, host_port, torrent_port):
        self.run("INSERT INTO apps (id, status, host_port, torrent_port, installed_at)"
                 " VALUES (?, 'installing', ?, ?, ?)",
                 app_id, host_port, torrent_port, time.time())

    def drop_app(self, app_id):
        self.run("DELETE FROM apps WHERE id=?", app_id)

    # API keys outlive an app, so reinstalling it does not break its connections
    def key(self, app_id):
        rows = self.query("SELECT api_key FROM keys WHERE app=?", app_id)
        return rows[0]["api_key"] if rows else None

    def set_key(self, app_id, api_key):
        self.run("INSERT INTO keys VALUES (?, ?) ON CONFLICT(app) DO UPDATE"
                 " SET api_key=excluded.api_key", app_id, api_key)

    def details(self, app_id):
        rows = self.query("SELECT * FROM details WHERE app=?", app_id)
        found = rows[0] if rows else {"password": None, "answers": "{}", "side_port": None}
        return {**found, "answers": json.loads(found["answers"])}

    def set_details(self, app_id, **values):
        if "answers" in values:
            values["answers"] = json.dumps(values["answers"])
        with self.lock:
            self.run("INSERT OR IGNORE INTO details (app) VALUES (?)", app_id)
            columns = ", ".join(f"{name}=?" for name in values)
            self.run(f"UPDATE details SET {columns} WHERE app=?", *values.values(), app_id)

    def drop_details(self, app_id):
        self.run("DELETE FROM details WHERE app=?", app_id)
        self.run("DELETE FROM keys WHERE app=?", app_id)

    # jobs
    def add_job(self, action, app_id, title):
        with self.lock:
            job_id = self.run(
                "INSERT INTO jobs (action, app, title, status, created_at)"
                " VALUES (?, ?, ?, 'queued', ?)",
                action, app_id, title, time.time()).lastrowid
            self.run("DELETE FROM jobs WHERE id <= ?", job_id - JOBS_KEPT)
            return job_id

    def job(self, job_id):
        rows = self.query("SELECT * FROM jobs WHERE id=?", job_id)
        return rows[0] if rows else None

    def jobs(self, limit=30):
        return self.query("SELECT id, action, app, title, status, error, created_at,"
                          " ended_at FROM jobs ORDER BY id DESC LIMIT ?", limit)

    def log(self, job_id, line):
        self.run("UPDATE jobs SET log = substr(log || ?, -200000) WHERE id=?",
                 line.rstrip() + "\n", job_id)

    def set_job(self, job_id, **values):
        columns = ", ".join(f"{name}=?" for name in values)
        self.run(f"UPDATE jobs SET {columns} WHERE id=?", *values.values(), job_id)
