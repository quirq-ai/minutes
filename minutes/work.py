"""Heavy work runs in its own low-priority process, so neither a crash nor the load can reach the recorder."""
import os
import subprocess
import sys
import threading
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent


def cores(limits=Path("/sys/fs/cgroup")):
    """Processor cores this may use. Containers are often allowed fewer than the machine has."""
    n = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    for names in (["cpu.max"], ["cpu/cpu.cfs_quota_us", "cpu/cpu.cfs_period_us"]):  # newer and older Linux
        try:
            quota, period = " ".join((limits / name).read_text() for name in names).split()
            if int(quota) > 0:
                return min(n, max(1, round(int(quota) / int(period))))
        except (OSError, ValueError):  # not that kind, or no limit
            pass
    return n


def start(module, *args, log, answers=False):
    """Run minutes.<module>. It prints JSON lines; with answers=True it can also be written to."""
    win = sys.platform == "win32"
    flags = {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW} if win else {}
    gently = [] if win else ["nice", "-n", "10"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLERK_")}  # these open files from strangers
    return subprocess.Popen([*gently, sys.executable, "-m", f"minutes.{module}", *map(str, args)], cwd=HOME, env=env, text=True, encoding="utf-8",
                            stdin=subprocess.PIPE if answers else None, stdout=subprocess.PIPE, stderr=log, **flags)


class Line:
    """Waiting work. People take turns, so one person with a lot to do doesn't hold up the others."""

    def __init__(self):
        self.change = threading.Condition()
        self.waiting = []  # (owner, item), oldest first
        self.turn, self.served = 0, {}  # owner -> the turn they last had

    def put(self, owner, item):
        with self.change:
            self.waiting.append((owner, item))
            self.change.notify()

    def get(self):
        with self.change:
            while not self.waiting:
                self.change.wait()
            owner, item = min(self.waiting, key=lambda w: self.served.get(w[0], 0))
            self.waiting.remove((owner, item))
            self.turn += 1
            self.served[owner] = self.turn
            return item
