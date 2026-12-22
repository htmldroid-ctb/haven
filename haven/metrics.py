"""Server load, disk space and traffic, sampled for the dashboard graph."""
import json
import os
import threading
import time
from collections import deque
from pathlib import Path

from . import common
from .common import write_atomic

EVERY = 5
KEEP = 720  # one hour


def _cpu():
    values = [int(v) for v in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
    return sum(values), values[3] + values[4]


def _interface():
    """The network card that carries internet traffic."""
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[1] == "00000000":
            return fields[0]
    return None


def _traffic(interface):
    for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
        name, rest = line.split(":", 1)
        if name.strip() == interface:
            fields = rest.split()
            return int(fields[0]), int(fields[8])
    return None


def _memory():
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":")
        info[key] = int(value.split()[0]) * 1024
    return info["MemTotal"], info["MemTotal"] - info["MemAvailable"]


class Metrics:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.points = deque(maxlen=KEEP)
        self.lock = threading.Lock()
        self.path = common.WEB_VAR / "traffic.json"
        try:
            self.month = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.month = {"month": time.strftime("%Y-%m"), "down": 0, "up": 0}
        self.cpu = 0.0

    def run(self):
        last_cpu, last_net, last_time, saved = _cpu(), None, time.time(), 0
        while True:
            try:
                now, cpu = time.time(), _cpu()
                total = cpu[0] - last_cpu[0]
                self.cpu = 100 * (1 - (cpu[1] - last_cpu[1]) / total) if total > 0 else 0.0
                last_cpu = cpu
                net = _traffic(_interface())
                if net and last_net:
                    # A counter that went backwards means the card was reset.
                    down, up = max(0, net[0] - last_net[0]), max(0, net[1] - last_net[1])
                    seconds = max(0.001, now - last_time)
                    with self.lock:
                        self.points.append((int(now), int(down / seconds), int(up / seconds)))
                        month = time.strftime("%Y-%m")
                        if self.month["month"] != month:
                            self.month = {"month": month, "down": 0, "up": 0}
                        self.month["down"] += down
                        self.month["up"] += up
                    if now - saved > 60:
                        write_atomic(self.path, json.dumps(self.month))
                        saved = now
                last_net, last_time = net, now
            except (OSError, ValueError, IndexError, KeyError):
                pass  # one missed sample does not matter
            time.sleep(EVERY)

    def snapshot(self):
        total, used = _memory()
        try:
            disk = os.statvfs(self.data_dir)
            size = disk.f_blocks * disk.f_frsize
            free = disk.f_bavail * disk.f_frsize
        except OSError:
            size = free = 0
        with self.lock:
            return {
                "cpu": round(self.cpu, 1),
                "memory": {"total": total, "used": used},
                "disk": {"total": size, "free": free},
                "month": dict(self.month),
                "every": EVERY,
                "points": list(self.points),
            }
