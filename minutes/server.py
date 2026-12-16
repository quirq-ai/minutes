"""The web server: the page, the recordings and what can be done with them."""
import asyncio
import json
import re
import shutil
import subprocess
import sys
import threading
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
from .jobs import Jobs
from .store import Closed, OffsetMismatch, Store
from .transcripts import MODELS, LANGUAGES, Transcripts

KINDS = {"call", "screen", "voice", "camera"}
NEEDS_FREE = 300 * 1024 * 1024
TYPES = {".webm": "video/webm", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".m4a": "audio/mp4",
         ".txt": "text/plain; charset=utf-8", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac"}

store: Store
jobs: Jobs
transcripts: Transcripts


def find(request):
    m = store.get(request.path_params["rid"])
    if not m:
        raise HTTPException(404, "This recording doesn't exist any more.")
    return m


def view(m):
    job, step = jobs.progress.get(m["id"]), transcripts.steps.get(m["id"])
    return {**m, "job": dict(job) if job else None, "listening": dict(step) if step else None}


async def read_json(request):
    try:
        body = await request.json()
    except ValueError:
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
    return JSONResponse({"recordings": [view(m) for m in store.all()], "disk": await run_in_threadpool(store.disk)})


async def create(request):
    body = await read_json(request)
    if body.get("kind") not in KINDS:
        raise HTTPException(400, "Unknown kind of recording.")
    if shutil.disk_usage(store.root).free < NEEDS_FREE:
        raise HTTPException(507, "This disk is almost full. Free up some space before recording.")
    raw = "capture.webm" if "webm" in str(body.get("mime")) else "capture.mp4"
    m = store.create(kind=body["kind"], raw=raw, split=bool(body.get("split")), video=bool(body.get("video")),
                     **clean_text(body, "title"))
    return JSONResponse(view(m), 201)


async def chunk(request):
    rid = find(request)["id"]
    try:
        offset = int(request.query_params["offset"])
    except (KeyError, ValueError):
        raise HTTPException(400, "Missing offset.")
    try:
        data = await request.body()
    except ClientDisconnect:  # nobody is left to answer; the piece will be sent again
        return Response(status_code=400)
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
    if shutil.disk_usage(store.root).free < size + NEEDS_FREE:
        raise HTTPException(507, "There isn't enough free disk space for this file.")
    m = store.create(kind="import", status="uploading", raw="capture" + ext, expect=size, title=Path(name).stem[:200])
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
    if choice.get("model", "small") not in MODELS or choice.get("language", "auto") not in LANGUAGES:
        raise HTTPException(400, "Unknown speech model or language.")
    transcripts.add(m["id"], **choice)
    return JSONResponse(view(store.get(m["id"])))


async def stop_transcribing(request):
    m = find(request)
    await run_in_threadpool(transcripts.stop, m["id"])
    return JSONResponse(view(store.get(m["id"])))


async def search(request):
    return JSONResponse(await run_in_threadpool(transcripts.search, request.query_params.get("q", "")[:200]))


async def settings(request):
    if request.method == "PATCH":
        try:
            transcripts.choose(await read_json(request))
        except ValueError:
            raise HTTPException(400, "Unknown speech model or language.")
    return JSONResponse(transcripts.view())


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
    if "download" in request.query_params:
        title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", m["title"]).strip(" .") or "Recording"
        return FileResponse(path, filename=title + path.suffix, media_type=TYPES.get(path.suffix))
    if which == "poster":
        return FileResponse(path, media_type="image/jpeg", headers={"cache-control": "private, max-age=86400"})
    return FileResponse(path, media_type=TYPES.get(path.suffix))


async def index(request):
    page = (WEB / "index.html").read_text("utf-8")
    return HTMLResponse(page.replace("<body ", "<body data-hosted ") if request.app.state.hosted else page)


async def error(request, exc):
    return JSONResponse({"error": exc.detail}, exc.status_code)


def create_app(data, password=None):
    """With a password (even an empty one) this is a server others can reach; without, it's only for this computer."""
    global store, jobs, transcripts
    hosted = password is not None
    store = Store(data)
    jobs = Jobs(store)
    transcripts = Transcripts(store, jobs, data, hosted)
    jobs.before_save, jobs.after_save = transcripts.stop, transcripts.saved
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
        Route(one + "/transcript", transcript),
        Route(one + "/transcript", transcribe, methods=["POST"]),
        Route(one + "/transcript", stop_transcribing, methods=["DELETE"]),
        *([] if hosted else [Route(one + "/reveal", reveal, methods=["POST"])]),
        Route(one + "/file/{which}", file),
        Mount("/", StaticFiles(directory=WEB)),
    ], exception_handlers={HTTPException: error})
    app.state.hosted = hosted
    return SignIn(app, password.strip(), data) if hosted else LocalOnly(app)


class TakeOver:
    """During an update the new copy starts while the old one is still running.

    It says it's up, so that the old one is stopped, but only opens the recordings
    once the old one has let go of them. Two copies never write at the same time.
    """

    def __init__(self, data, password):
        self.app = None
        threading.Thread(target=self._wait, args=(Path(data), password), daemon=True).start()

    def _wait(self, data, password):
        import fcntl  # servers run Linux
        data.mkdir(parents=True, exist_ok=True)
        self.lock = open(data / "lock", "w")  # held until this process ends
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.app = create_app(data, password)

    async def __call__(self, scope, receive, send):
        up = scope["path"] == "/healthz"
        waiting = PlainTextResponse("OK" if up else "Minutes is starting. Try again in a moment.", 200 if up else 503)
        await (self.app or waiting)(scope, receive, send)
