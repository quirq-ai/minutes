import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path


def already_running(url):
    try:
        with urllib.request.urlopen(url + "/api/ping", timeout=1) as r:
            return json.load(r).get("app") == "minutes"
    except (OSError, ValueError):
        return False


def open_browser(url):
    # Safari and Firefox can't hear the other side of a call, so prefer one that can.
    if sys.platform == "darwin":
        for name in ("Google Chrome", "Microsoft Edge", "Brave Browser"):
            if subprocess.run(["open", "-a", name, url], capture_output=True).returncode == 0:
                return
    webbrowser.open(url)


def main():
    home = Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(prog="minutes")
    p.add_argument("--port", type=int, default=8710)
    p.add_argument("--data", default=os.environ.get("MINUTES_DATA", home / "data"), help="where recordings are kept")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--hosted", action="store_true", default=os.environ.get("MINUTES_HOSTED") == "1",
                   help="run on a server: people sign in with Clerk, using CLERK_PUBLISHABLE_KEY and CLERK_SECRET_KEY")
    args = p.parse_args()
    if args.hosted:
        import uvicorn
        from .server import TakeOver
        os.environ["MINUTES_HOSTED"] = "1"
        keys = (os.environ.get(name) for name in ("CLERK_PUBLISHABLE_KEY", "CLERK_SECRET_KEY", "MINUTES_OWNER"))
        return uvicorn.run(TakeOver(args.data, *keys), host="0.0.0.0", port=args.port,
                           lifespan="off", log_level="warning", timeout_graceful_shutdown=5)
    url = f"http://localhost:{args.port}"

    if already_running(url):
        print(f"Minutes is already running at {url}")
        if not args.no_browser:
            open_browser(url)
        return

    import uvicorn
    from .server import create_app

    app = create_app(args.data)
    print(f"\n  Minutes is running at {url}\n  Recordings are kept in {Path(args.data).resolve()}"
          "\n  Keep this window open while you use it. Close it to stop.\n", flush=True)

    def open_when_ready():
        while not already_running(url):
            time.sleep(0.2)
        open_browser(url)
    if not args.no_browser:
        threading.Thread(target=open_when_ready, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", timeout_graceful_shutdown=2)


if __name__ == "__main__":
    main()
