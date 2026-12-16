"""Keep the computer from going to sleep while something is recording."""
import os
import subprocess
import sys

_child = None
_on = False


def keep_awake(on):
    """Call from one long-lived thread: Windows ties the request to the thread."""
    global _child, _on
    if on == _on:
        return
    _on = on
    if sys.platform == "win32":
        import ctypes
        CONTINUOUS, SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(CONTINUOUS | (SYSTEM_REQUIRED if on else 0))
    elif sys.platform == "darwin":
        if on:
            _child = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif _child:
            _child.terminate()
            _child = None
