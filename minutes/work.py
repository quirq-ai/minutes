"""Heavy work runs in its own low-priority process, so neither a crash nor the load can reach the recorder."""
import subprocess
import sys
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent


def start(module, *args, log, answers=False):
    """Run minutes.<module>. It prints JSON lines; with answers=True it can also be written to."""
    win = sys.platform == "win32"
    flags = {"creationflags": subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW} if win else {}
    gently = [] if win else ["nice", "-n", "10"]
    return subprocess.Popen([*gently, sys.executable, "-m", f"minutes.{module}", *map(str, args)], cwd=HOME, text=True, encoding="utf-8",
                            stdin=subprocess.PIPE if answers else None, stdout=subprocess.PIPE, stderr=log, **flags)
