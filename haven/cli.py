"""The `haven` command."""
import argparse
import getpass
import os
import pwd
import socket
import sys
import time

from . import __version__, auth, client, common
from .common import HavenError, load_settings, public_url


def follow(job_id):
    """Print a job's log as it happens. Ctrl+C stops watching, not the job."""
    shown = 0
    try:
        while True:
            job = client.ask("job", id=job_id)
            print(job["log"][shown:], end="", flush=True)
            shown = len(job["log"])
            if job["status"] in ("done", "failed"):
                return 0 if job["status"] == "done" else 1
            time.sleep(0.7)
    except KeyboardInterrupt:
        print("\nStill running in the background. See it in the dashboard's activity list.")
        return 0


def job(action, **fields):
    return follow(client.ask(action, **fields)["job"])


# Swizzin packages that have no counterpart here, and why.
NOT_NEEDED = {
    "nginx": "Haven brings its own HTTPS proxy.",
    "letsencrypt": "Haven gets its certificates by itself.",
    "panel": "Haven's dashboard takes its place.",
    "ffmpeg": "The apps that need FFmpeg already contain it.",
    "quota": "Quotas split a server between several users. Haven is made for one.",
    "webmin": "It manages the whole server as root from a web page, which would undo"
              " Haven's separation. Use SSH or the Web terminal.",
    "xmrig": "Most VPS providers forbid mining and suspend servers for it.",
}


def install(args):
    answers = {}
    for item in args.set or []:
        name, separator, value = item.partition("=")
        if not separator:
            raise HavenError(f"--set needs NAME=VALUE, not {item!r}")
        answers[name] = value
    result = 0
    for name in args.apps:
        if name in NOT_NEEDED:
            print(f"{name}: {NOT_NEEDED[name]}")
            continue
        app = next((a for a in client.ask("overview")["apps"]
                    if name == a["id"] or name in a["aliases"]), None)
        for question in app["ask"] if app else []:
            if question["env"] in answers or not sys.stdin.isatty():
                continue
            if question["help"]:
                print(question["help"])
            default = f" [{question['default']}]" if question["default"] else ""
            answers[question["env"]] = input(f"{question['label']}{default}: ").strip() \
                or question["default"]
        try:
            result = max(result, job("install", app=name, answers=answers))
        except HavenError as exc:  # one bad name should not stop the others
            print(f"haven: {exc}", file=sys.stderr)
            result = 1
    return result


def list_apps(_):
    data = client.ask("overview")
    for category in data["categories"]:
        group = [a for a in data["apps"] if a["category"] == category]
        if group:
            print(f"\n{category}")
        for app in group:
            print(f"  {'*' if app['installed'] else ' '} {app['id']:<14}{app['summary']}")
    print("\n* installed")
    return 0


def show_login(args):
    details = client.ask("login_details", app=args.app)
    for label, key in (("User name", "user"), ("Password", "password")):
        if details[key]:
            print(f"{label:<11}{details[key]}")
    if details["note"]:
        print(details["note"])
    return 0


def status(_):
    data = client.ask("overview")
    print(f"Haven {data['version']}")
    settings = load_settings()
    print(f"Panel   {public_url(settings, settings['panel_host'])}")
    print(f"Proxy   {data['proxy']}")
    print()
    for app in data["apps"]:
        if app["installed"]:
            state = app["state"] if app["status"] == "installed" else app["status"]
            print(f"  {app['id']:<14}{state:<12}{app['open_url'] if app['has_web'] else ''}")
    if not any(app["installed"] for app in data["apps"]):
        print("  No apps yet. See them with: haven apps")
    for problem in data["problems"]:
        print(f"\nProblem: {problem}")
    return 0


def web_store():
    if os.geteuid():
        raise HavenError("You need to be root for this. Try: sudo haven ...")
    user = pwd.getpwnam(load_settings()["web_user"])
    return auth.Store(owner=(user.pw_uid, user.pw_gid))


def passwd(args):
    if args.stdin:
        first = sys.stdin.readline().rstrip("\n")
    else:
        first = getpass.getpass("New password: ")
        if first != getpass.getpass("Same again: "):
            raise HavenError("Those were not the same.")
    web_store().set_password(first)
    print("Password changed. Every device has been signed out.")
    return 0


def two_step_off(_):
    web_store().set_two_step(None)
    print("Two-step sign-in is off. You can set it up again in the dashboard.")
    return 0


def doctor(_):
    """Check the things that most often go wrong."""
    settings = load_settings()
    bad = 0

    def line(ok, text, fix=""):
        nonlocal bad
        bad += not ok
        print(("  ok    " if ok else "  FIX   ") + text + (f"\n        {fix}" if fix and not ok else ""))

    try:
        data = client.ask("overview")
        line(True, "The agent is running")
    except HavenError as exc:
        line(False, str(exc))
        return 1
    line(data["proxy"] == "running", "The HTTPS proxy is running",
         "docker logs haven-proxy")
    try:
        code, _ = common.http("GET", f"http://127.0.0.1:{settings['web_port']}/login")
        line(code == 200, "The dashboard answers", "systemctl status haven-web")
    except OSError:
        line(False, "The dashboard does not answer", "systemctl status haven-web")
    names = [settings["panel_host"]] + [
        f"{a['id']}.{settings['domain']}" for a in data["apps"]
        if a["installed"] and a["has_web"]]
    found = {}
    for name in names:
        try:
            found[name] = sorted({i[4][0] for i in socket.getaddrinfo(name, 443)})
            line(True, f"{name} points to {', '.join(found[name])}")
        except OSError:
            line(False, f"{name} has no DNS record",
                 f"Add an A record for *.{settings['domain']} with this server's IP address")
    for app in data["apps"]:
        if app["installed"]:
            line(app["state"] == "running" and app["status"] == "installed",
                 f"{app['name']} is {app['state']}", f"haven logs {app['id']}")
    print("\nEverything looks fine." if not bad else f"\n{bad} thing(s) to fix.")
    return 1 if bad else 0


def main():
    parser = argparse.ArgumentParser(prog="haven", description="Manage your Haven seedbox.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", metavar="command")

    def add(name, help_text, run):
        command = sub.add_parser(name, help=help_text)
        command.set_defaults(run=run)
        return command

    add("status", "show what is installed and running", status)
    add("doctor", "check for common problems", doctor)
    add("apps", "list every app you can install", list_apps)
    command = add("install", "install apps, by Haven's or Swizzin's names", install)
    command.add_argument("apps", nargs="+")
    command.add_argument("--set", action="append", metavar="NAME=VALUE",
                         help="answer an app's question, e.g. --set PLEX_CLAIM=claim-xxxx")
    command = add("login", "show the first login of an app", show_login)
    command.add_argument("app")
    for name, text in (("start", "start apps"), ("stop", "stop apps"), ("restart", "restart apps")):
        command = add(name, text, lambda a: max(job(a.command, app=x) for x in a.apps))
        command.add_argument("apps", nargs="+")
    command = add("update", "update apps, or everything with --all",
                  lambda a: job("update_all") if a.all or not a.apps
                  else max(job("update", app=x) for x in a.apps))
    command.add_argument("apps", nargs="*")
    command.add_argument("--all", action="store_true")
    command = add("undo-update", "go back to the version before the last update",
                  lambda a: job("undo_update", app=a.app))
    command.add_argument("app")
    command = add("remove", "remove an app (your media is never touched)",
                  lambda a: job("remove", app=a.app, delete_settings=a.delete_settings))
    command.add_argument("app")
    command.add_argument("--delete-settings", action="store_true")
    command = add("direct", "let an app's own phone and TV apps connect",
                  lambda a: job("direct", app=a.app, on=a.switch == "on"))
    command.add_argument("app")
    command.add_argument("switch", choices=("on", "off"))
    command = add("logs", "show an app's log",
                  lambda a: print(client.ask("logs", app=a.app, lines=a.lines)) or 0)
    command.add_argument("app")
    command.add_argument("-n", "--lines", type=int, default=100)
    add("connect", "connect the apps to each other again", lambda a: job("connect"))
    command = add("backup", "back up every app's settings",
                  lambda a: job("backup", auto=a.auto))
    command.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    add("backups", "list the backups", lambda a: [print(
        f"{common.VAR}/backups/{b['name']}  {b['size'] / 1e6:.1f} MB")
        for b in client.ask("backups")] and 0 or 0)
    command = add("restore", "restore a backup file",
                  lambda a: job("restore", path=os.path.abspath(a.file)))
    command.add_argument("file")
    command = add("passwd", "change the dashboard password", passwd)
    command.add_argument("--stdin", action="store_true", help=argparse.SUPPRESS)
    add("two-step-off", "turn off two-step sign-in if you lost your phone", two_step_off)
    add("setup", argparse.SUPPRESS, lambda a: job("setup"))

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 0
    try:
        return args.run(args)
    except HavenError as exc:
        print(f"haven: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
