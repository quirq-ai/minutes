"""The web server: the page, the recordings and what can be done with them."""
import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .access import WEB, LocalOnly, SignIn
from .accounts import Accounts
from .jobs import Jobs
from .store import LIVE, Closed, OffsetMismatch, Store
from .transcripts import Transcripts

KINDS = {"call", "screen", "voice", "camera"}
MB = 1024 * 1024
NEEDS_FREE = 300 * MB
PIECE = 64 * MB  # the most that is sent at once; the page sends about 8
OVERRUN = 500 * MB  # a recording that is already running may go this far past someone's limit
AT_ONCE = 5  # recordings one person can have running on a server
TYPES = {".webm": "video/webm", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".m4a": "audio/mp4",
         ".txt": "text/plain; charset=utf-8", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac"}

store: Store
jobs: Jobs
transcripts: Transcripts
accounts: Accounts | None = None  # only on a server
checked = {}  # person -> [when their space was measured, bytes left then]


def who(request):
    """The person asking. None on your own computer, where everything is yours."""
    person = request.scope.get("person")
    if accounts and not person:
        raise HTTPException(401, "You’re signed out. Sign in again.")
    return person


def find(request):
    """The recording in this address. Everything about one recording goes through here, so this is
    where other people's are kept away. They look exactly like ones that don't exist."""
    m = store.get(request.path_params["rid"])
    if not m or (accounts and m.get("owner") != who(request)):
        raise HTTPException(404, "This recording doesn't exist any more.")
    return m


def person_limit():
    try:
        return int(float(os.environ.get("MINUTES_PERSON_GB") or 2) * 1024 * MB)
    except ValueError:
        return 2048 * MB


def room(person):
    """(bytes there is still room for, what to say when that's too little)

    People share a server's disk. Each gets a limit, and the last quarter of the disk (at most
    10 GB) is kept for whoever runs the server, so that others can't stop them from recording.
    """
    disk = shutil.disk_usage(store.root)
    if not accounts or accounts.runs_it(person):
        return disk.free - NEEDS_FREE, "This disk is almost full. Free up some space first."
    limit = person_limit()
    mine, shared = limit - store.used(person), disk.free - max(NEEDS_FREE, min(disk.total // 4, 10 * 1024 * MB))
    if shared < mine:
        return shared, "This server is almost full, so it can’t take new recordings right now."
    return mine, f"You’ve used the {limit / 1024 / MB:.3g} GB you have here. Delete recordings you no longer need, then try again."


def need_room(request, size=0):
    left, why = room(who(request))
    if left < max(size, 1):
        raise HTTPException(507, why)
    if accounts and sum(m["status"] in LIVE for m in store.all(who(request))) >= AT_ONCE:
        raise HTTPException(429, "You already have several recordings running. Stop one of them first.")


def over_limit(person, size):
    """While a recording runs, measure now and then rather than every second."""
    if not accounts:
        return False
    if person not in checked or time.monotonic() - checked[person][0] > 20:
        checked[person] = [time.monotonic(), room(person)[0]]
    checked[person][1] -= size
    return checked[person][1] < -OVERRUN


async def read_body(request, most):
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > most:
            raise HTTPException(413, "That’s too much at once.")
    return bytes(data)


def view(m):
    job, step = jobs.progress.get(m["id"]), transcripts.steps.get(m["id"])
    return {**m, "job": dict(job) if job else None, "listening": dict(step) if step else None}


async def read_json(request):
    try:
        body = json.loads(await read_body(request, MB))
    except (ValueError, ClientDisconnect):
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Expected a JSON object.")
    return body


def clean_text(body, *keys):
    limits = {"title": 200, "notes": 200_000}
    return {k: str(body[k])[:limits[k]] for k in keys if k in body}


async def ping(request):
    return JSONResponse({"app": "minutes"})


async def listing(request):
    person = who(request)
    used = await run_in_threadpool(store.used, person)
    free = shutil.disk_usage(store.root).free
    if accounts and not accounts.runs_it(person):
        free = max(0, (await run_in_threadpool(room, person))[0])
    return JSONResponse({"recordings": [view(m) for m in store.all(person)], "disk": {"used": used, "free": free}})


async def create(request):
    body = await read_json(request)
    if body.get("kind") not in KINDS:
        raise HTTPException(400, "Unknown kind of recording.")
    await run_in_threadpool(need_room, request)
    raw = "capture.webm" if "webm" in str(body.get("mime")) else "capture.mp4"
    m = store.create(kind=body["kind"], raw=raw, split=bool(body.get("split")), video=bool(body.get("video")),
                     **clean_text(body, "title"), **({"owner": who(request)} if accounts else {}))
    return JSONResponse(view(m), 201)


async def chunk(request):
    m = find(request)
    rid = m["id"]
    try:
        offset = int(request.query_params["offset"])
    except (KeyError, ValueError):
        raise HTTPException(400, "Missing offset.")
    try:
        data = await read_body(request, PIECE)
    except ClientDisconnect:  # nobody is left to answer; the piece will be sent again
        return Response(status_code=400)
    if m["kind"] == "import" and offset + len(data) > m["expect"]:
        raise HTTPException(400, "The file is longer than it said it was.")
    if await run_in_threadpool(over_limit, who(request), len(data)):
        raise HTTPException(413, "There’s no space left for this recording. What was saved so far is safe.")
    try:
        size = await run_in_threadpool(store.append, rid, max(offset, 0), data)
    except OffsetMismatch as e:
        return JSONResponse({"size": e.size}, 409)
    except Closed:
        raise HTTPException(410, "This recording is already finished.")
    except OSError as e:
        print(f"write failed for {rid}: {e!r}")
        raise HTTPException(507, "Could not write to disk. It may be full.")
    return JSONResponse({"size": size})


async def beat(request):
    store.touch(find(request)["id"])
    return Response(status_code=204)


async def finish(request):
    m = find(request)
    body = await read_json(request)
    if m["kind"] == "import":
        if m["status"] == "uploading" and store.received(m["id"]) != m["expect"]:
            raise HTTPException(409, "The file didn't arrive completely.")
        jobs.finish(m["id"], was="uploading")
    else:
        store.update(m["id"], **clean_text(body, "title", "notes"))
        jobs.finish(m["id"], duration=float(body.get("duration") or 0))
    return JSONResponse(view(store.get(m["id"])))


async def abandon(request):
    """Sent as the recording tab closes: save what we have, once the last piece has landed."""
    rid = find(request)["id"]

    async def soon():
        await asyncio.sleep(2)
        jobs.finish(rid, recovered=True)
    return Response(status_code=204, background=BackgroundTask(soon))


async def retry(request):
    m = find(request)
    if m["status"] == "error" and store.update(m["id"], only_if="error", status="saving", error=None):
        jobs.add(m["id"], "save")
    return JSONResponse(view(store.get(m["id"])))


async def import_file(request):
    """Make room for a file. Its bytes then arrive in pieces, like a recording's."""
    body = await read_json(request)
    name = Path(str(body.get("name", "")).replace("\\", "/")).name
    ext = Path(name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        raise HTTPException(400, "This file has no recognisable type.")
    size = body.get("size")
    if not isinstance(size, int) or size <= 0:
        raise HTTPException(400, "This file is empty.")
    await run_in_threadpool(need_room, request, size)
    m = store.create(kind="import", status="uploading", raw="capture" + ext, expect=size, title=Path(name).stem[:200],
                     **({"owner": who(request)} if accounts else {}))
    return JSONResponse(view(m), 201)


async def detail(request):
    m = view(find(request))
    peaks = store.folder(m["id"]) / "peaks.json"
    m["peaks"] = json.loads(peaks.read_text()) if m["status"] == "ready" and peaks.exists() else []
    return JSONResponse(m)


async def edit(request):
    m = find(request)
    fields = clean_text(await read_json(request), "title", "notes")
    if not fields.get("title", "x").strip():
        del fields["title"]
    return JSONResponse(view(store.update(m["id"], **fields)))


async def delete(request):
    rid = find(request)["id"]

    def remove():
        store.update(rid, status="deleted")
        transcripts.stop(rid)
        jobs.cancel(rid)
        store.purge()
    await run_in_threadpool(remove)
    return Response(status_code=204)


async def share(request):
    m = find(request)
    if m["status"] != "ready":
        raise HTTPException(409, "This recording is still being saved.")
    if not m.get("share"):
        store.update(m["id"], share_error=None)
        jobs.add(m["id"], "share")
    return JSONResponse(view(store.get(m["id"])))


async def compress(request):
    """Make a recording's files much smaller. Only its owner can, as it can't be undone."""
    m = find(request)
    if request.method == "DELETE":
        await run_in_threadpool(jobs.stop_compressing, m["id"])
        return JSONResponse(view(store.get(m["id"])))
    if m["status"] != "ready":
        raise HTTPException(409, "This recording is still being saved.")
    if not m["video"] or m.get("compressed"):
        raise HTTPException(409, "There is nothing to compress in this recording.")
    # Until the small files are known to be whole, they sit beside the originals.
    if shutil.disk_usage(store.root).free - NEEDS_FREE < m["size"] / 2:
        raise HTTPException(507, f"Compressing needs about {m['size'] / 2 / MB:,.0f} MB of free space while it works. Free up some space first.")
    jobs.compress(m["id"])
    return JSONResponse(view(store.get(m["id"])))


async def transcript(request):
    path = store.folder(find(request)["id"]) / "transcript.json"
    if not path.exists():
        raise HTTPException(404, "This recording has no transcript.")
    return FileResponse(path, media_type="application/json")


async def transcribe(request):
    m, body = find(request), await read_json(request)
    if m["status"] != "ready":
        raise HTTPException(409, "This recording is still being saved.")
    choice = {k: body[k] for k in ("model", "language") if k in body}
    if not transcripts.offers(choice.get("model", transcripts.model), choice.get("language", "auto")):
        raise HTTPException(400, "Unknown speech model or language.")
    transcripts.add(m["id"], **choice)
    return JSONResponse(view(store.get(m["id"])))


async def stop_transcribing(request):
    m = find(request)
    await run_in_threadpool(transcripts.stop, m["id"])
    return JSONResponse(view(store.get(m["id"])))


async def search(request):
    return JSONResponse(await run_in_threadpool(transcripts.search, request.query_params.get("q", "")[:200], who(request)))


async def settings(request):
    if request.method == "PATCH":
        try:
            transcripts.choose(await read_json(request), who(request))
        except ValueError:
            raise HTTPException(400, "Unknown speech model or language.")
    return JSONResponse(transcripts.view(who(request)))


async def reveal(request):
    m = find(request)
    path = (store.folder(m["id"]) / (m.get("media") or "meta.json")).resolve()
    if sys.platform == "win32":
        subprocess.Popen(f'explorer /select,"{path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])
    return Response(status_code=204)


async def file(request):
    m = find(request)
    which = request.path_params["which"]
    name = {"play": m.get("play"), "media": m.get("media"), "share": m.get("share"), "transcript": "transcript.txt",
            "poster": "poster.jpg" if m.get("poster") else None}.get(which)
    path = store.folder(m["id"]) / name if name else None
    if not path or not path.exists():
        raise HTTPException(404, "File not found.")
    kind = TYPES.get(path.suffix, "application/octet-stream")  # never let a browser guess what an added file is
    if "download" in request.query_params:
        title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", m["title"]).strip(" .") or "Recording"
        return FileResponse(path, filename=title + path.suffix, media_type=kind)
    if which == "poster":
        return FileResponse(path, media_type="image/jpeg", headers={"cache-control": "private, max-age=86400"})
    return FileResponse(path, media_type=kind)


async def index(request):
    page = (WEB / "index.html").read_text("utf-8")
    if accounts:
        person = who(request)
        page = page.replace("<body ", f'<body data-hosted data-person="{person}" data-label="{html.escape(accounts.label(person))}" ')
    return HTMLResponse(page)


async def error(request, exc):
    return JSONResponse({"error": exc.detail}, exc.status_code)


def create_app(data, people=None):
    """With people to sign in this is a server others can reach; without, it's only for this computer."""
    global store, jobs, transcripts, accounts
    hosted, accounts = people is not None, people
    checked.clear()
    store = Store(data)
    jobs = Jobs(store, hosted)
    transcripts = Transcripts(store, jobs, data, hosted)
    jobs.before_save, jobs.after_save, jobs.in_use = transcripts.stop, transcripts.saved, transcripts.steps.__contains__
    one = "/api/recordings/{rid}"
    app = Starlette(routes=[
        Route("/", index),
        Route("/api/ping", ping),
        Route("/api/recordings", listing),
        Route("/api/recordings", create, methods=["POST"]),
        Route("/api/import", import_file, methods=["POST"]),
        Route("/api/search", search),
        Route("/api/settings", settings, methods=["GET", "PATCH"]),
        Route(one, detail),
        Route(one, edit, methods=["PATCH"]),
        Route(one, delete, methods=["DELETE"]),
        Route(one + "/chunk", chunk, methods=["PUT"]),
        Route(one + "/beat", beat, methods=["POST"]),
        Route(one + "/finish", finish, methods=["POST"]),
        Route(one + "/abandon", abandon, methods=["POST"]),
        Route(one + "/retry", retry, methods=["POST"]),
        Route(one + "/share", share, methods=["POST"]),
        Route(one + "/compress", compress, methods=["POST", "DELETE"]),
        Route(one + "/transcript", transcript),
        Route(one + "/transcript", transcribe, methods=["POST"]),
        Route(one + "/transcript", stop_transcribing, methods=["DELETE"]),
        *([] if hosted else [Route(one + "/reveal", reveal, methods=["POST"])]),
        Route(one + "/file/{which}", file),
        Mount("/", StaticFiles(directory=WEB)),
    ], exception_handlers={HTTPException: error})
    if not hosted:
        return LocalOnly(app)

    def claim(person):  # recordings from before there were accounts
        if accounts.runs_it(person):
            store.adopt(person)
    for person in list(accounts.people):
        claim(person)
    return SignIn(app, accounts, data, claim)


class TakeOver:
    """During an update the new copy starts while the old one is still running.

    It says it's up, so that the old one is stopped, but only opens the recordings
    once the old one has let go of them. Two copies never write at the same time.
    """

    def __init__(self, data, *keys):
        self.app = None
        threading.Thread(target=self._wait, args=(Path(data), keys), daemon=True).start()

    def _wait(self, data, keys):
        import fcntl  # servers run Linux
        data.mkdir(parents=True, exist_ok=True)
        self.lock = open(data / "lock", "w")  # held until this process ends
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.app = create_app(data, Accounts(*keys, data))

    async def __call__(self, scope, receive, send):
        up = scope["path"] == "/healthz"
        waiting = PlainTextResponse("OK" if up else "Minutes is starting. Try again in a moment.", 200 if up else 503)
        await (self.app or waiting)(scope, receive, send)
