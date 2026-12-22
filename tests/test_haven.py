"""Fast checks that need neither Docker nor root:  python3 -m unittest -v tests/test_haven.py"""
import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from haven import archive, auth, manifests, proxy, web  # noqa: E402
from haven.common import DEFAULTS, HavenError  # noqa: E402

SETTINGS = {**DEFAULTS, "domain": "box.example.com", "panel_host": "panel.box.example.com"}


class Manifests(unittest.TestCase):
    BASE = {"id": "demo", "image": "example/demo:latest", "web": {"port": 80}}

    def test_built_in_apps_are_valid(self):
        apps, problems = manifests.load_all()
        self.assertEqual(problems, [])
        self.assertEqual(list(apps),
                         ["qbittorrent", "sonarr", "radarr", "prowlarr", "jellyfin"])

    def test_unsafe_manifests_are_refused(self):
        for extra in ({"privileged": True}, {"id": "../x"}, {"id": "panel"},
                      {"image": "no-tag"}, {"web": {"port": 0}},
                      {"mounts": [{"source": "../etc", "target": "/x"}]},
                      {"mounts": [{"source": "/etc", "target": "/x"}]},
                      {"mounts": [{"source": ".", "target": "/x:rw"}]},
                      {"files": [{"path": "../../x", "content": ""}]}):
            with self.assertRaises(HavenError, msg=str(extra)):
                manifests.check({**self.BASE, **extra}, "demo.yaml")


class Login(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = auth.Store(Path(self.folder.name))
        self.store.set_password("a long password")

    def tearDown(self):
        self.folder.cleanup()

    def test_password(self):
        self.assertEqual(self.store.verify("a long password", ""), "ok")
        self.assertEqual(self.store.verify("wrong", ""), "bad")
        with self.assertRaises(HavenError):
            self.store.set_password("short")

    def test_two_step_matches_the_standard_and_refuses_reuse(self):
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        self.assertEqual(auth.totp_code(secret, 1), "287082")  # RFC 6238
        self.store.set_two_step(secret)
        self.assertEqual(self.store.verify("a long password", ""), "code")
        code = auth.totp_code(secret, int(auth.time.time() // 30))
        self.assertEqual(self.store.verify("a long password", code), "ok")
        self.assertEqual(self.store.verify("a long password", code), "bad")

    def test_the_app_key_does_not_open_the_dashboard(self):
        session, access = self.store.open_session()
        self.assertTrue(self.store.session_ok(session) and self.store.access_ok(access))
        self.assertFalse(self.store.session_ok(access) or self.store.access_ok(session))
        self.store.close_session(session)
        self.assertFalse(self.store.access_ok(access))

    def test_guessing_is_slowed_down(self):
        throttle = auth.Throttle(limit=3)
        for _ in range(3):
            self.assertEqual(throttle.wait("1.2.3.4"), 0)
            throttle.failed("1.2.3.4")
        self.assertGreater(throttle.wait("1.2.3.4"), 0)
        self.assertEqual(throttle.wait("1.2.3.5"), 0)


class Redirects(unittest.TestCase):
    def test_only_own_apps(self):
        app = web.App.__new__(web.App)
        app.settings = SETTINGS
        good = "https://sonarr.box.example.com/series?x=1"
        self.assertEqual(app.safe_next(good), good)
        for bad in ("https://evil.com", "//evil.com", "javascript:x", "", None,
                    "http://sonarr.box.example.com/", "https://box.example.com.evil.com/",
                    "https://evil.com\\@sonarr.box.example.com/",
                    "https://sonarr.box.example.com:8443/"):
            self.assertEqual(app.safe_next(bad), "/", bad)


class Proxy(unittest.TestCase):
    def test_every_app_is_behind_the_login_unless_opened(self):
        apps = {"sonarr": {"direct": 0, "host_port": 21000},
                "jellyfin": {"direct": 1, "host_port": 21001}}
        text = proxy.caddyfile(SETTINGS, apps, {"sonarr": {}, "jellyfin": {}})
        blocks = {b.split(" ")[0]: b for b in text.split("\n\n")}
        self.assertIn("import login", blocks["sonarr.box.example.com"])
        self.assertNotIn("import login", blocks["jellyfin.box.example.com"])


class Archive(unittest.TestCase):
    def test_hostile_archive_stays_inside(self):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as tar:
            def add(name, **fields):
                info = tarfile.TarInfo(name)
                for key, value in fields.items():
                    setattr(info, key, value)
                info.size = 0 if fields else 4
                tar.addfile(info, None if fields else io.BytesIO(b"data"))
            add("config/good.txt")
            add("config/../../escaped.txt")
            add("/config/absolute.txt")
            add("config/link", type=tarfile.SYMTYPE, linkname="/tmp")
            add("config/link/through.txt")
            add("config/up", type=tarfile.SYMTYPE, linkname="../../..")
            add("config/device", type=tarfile.CHRTYPE)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "a" / "b"
            target.mkdir(parents=True)
            raw.seek(0)
            with tarfile.open(fileobj=raw, mode="r:gz") as tar:
                archive.unpack(tar, "config", target)
            found = sorted(str(p.relative_to(folder)) for p in Path(folder).rglob("*")
                           if not p.is_dir() or p.is_symlink())
            self.assertEqual(found, ["a/b/good.txt", "a/b/link/through.txt"])
            self.assertFalse(os.path.islink(target / "link"))


if __name__ == "__main__":
    unittest.main()
