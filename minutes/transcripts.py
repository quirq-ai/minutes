"""Transcripts: which speech model to use, getting it once, and working through recordings one by one."""
import hashlib
import importlib.util
import json
import os
import shutil
import ssl
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .work import Line, start

# Exact versions, checked after downloading. "language" is for models that only take one.
MODELS = {
    "turbo": {
        "name": "Best", "about": "Whisper large-v3-turbo",
        "from": "dropbox-dash/faster-whisper-large-v3-turbo/resolve/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        "files": {
            "config.json": (2263, "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
            "preprocessor_config.json": (340, "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
            "tokenizer.json": (2710337, "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
            "vocabulary.json": (1068114, "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
            "model.bin": (1617884929, "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da")}},
    "small": {
        "name": "Light", "about": "Whisper small",
        "from": "Systran/faster-whisper-small/resolve/536b0662742c02347bc0e980a01041f333bce120",
        "files": {
            "config.json": (2370, "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828"),
            "tokenizer.json": (2203239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
            "vocabulary.txt": (459861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
            "model.bin": (483546902, "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671")}},
    # Has no ready-made download, so it's only offered once it's in the models folder. See the README.
    "hinglish": {"name": "Hindi and English mixed", "about": "Whisper-Hindi2Hinglish-Apex", "language": "en"},
}
LANGUAGES = {
    "auto": "Detect it", "ar": "Arabic", "bn": "Bengali", "zh": "Chinese", "nl": "Dutch", "en": "English", "fr": "French",
    "de": "German", "gu": "Gujarati", "hi": "Hindi", "id": "Indonesian", "it": "Italian", "ja": "Japanese", "kn": "Kannada",
    "ko": "Korean", "ml": "Malayalam", "mr": "Marathi", "pl": "Polish", "pt": "Portuguese", "pa": "Punjabi", "ru": "Russian",
    "es": "Spanish", "ta": "Tamil", "te": "Telugu", "tr": "Turkish", "uk": "Ukrainian", "ur": "Urdu", "vi": "Vietnamese"}
SOURCE = "https://huggingface.co"
SPARE = 300 * 1024 * 1024  # disk space to leave for recordings
LONGEST = 4 * 3600  # seconds; on a server, longer recordings would keep everyone else waiting


class Problem(Exception):
    """Something to tell the person, in words meant for them."""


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


class Transcripts:
    def __init__(self, store, jobs, data, hosted=False):
        self.store, self.jobs = store, jobs
        self.models = Path(os.environ.get("MINUTES_MODELS") or Path(data) / "models")
        self.data, self.hosted = Path(data), hosted
        # On a server everyone shares the machine, so whoever runs it picks the model.
        chosen = os.environ.get("MINUTES_MODEL")
        self.model = chosen if chosen in MODELS else "turbo" if cores() >= 6 and not hosted else "small"
        self.steps = {}  # recording id -> {"step", "progress"}
        self.line = Line()
        self.current = None  # (recording id, process)
        self.texts = {}  # recording id -> (file time, lines), for searching
        for m in reversed(store.all()):
            if m.get("transcript") == "wanted":  # an earlier run didn't get to it
                self._line_up(m["id"])
        threading.Thread(target=self._work, daemon=True).start()

    # -------------------------------------------------------------- choices
    @staticmethod
    def installed():
        return importlib.util.find_spec("faster_whisper") is not None

    @staticmethod
    def missing():
        """Why there are no transcripts on this computer, if there can't be."""
        if Transcripts.installed():
            return None
        if sys.version_info >= (3, 15):
            return (f"Transcripts don’t work with Python {sys.version_info[0]}.{sys.version_info[1]} yet. "
                    "Install Python 3.14, delete the .venv folder inside the Minutes folder, and start Minutes again.")
        return "The transcript part of Minutes isn’t installed. Close Minutes and start it again while you’re online."

    def here(self, model):
        return (self.models / model / "model.bin").exists()

    def offers(self, model, language="auto"):
        return model in MODELS and language in LANGUAGES and (not self.hosted or model == self.model)

    def _file(self, owner):
        return self.data / "settings" / f"{owner}.json" if owner else self.data / "settings.json"

    def settings(self, owner=None):
        found = {"transcribe": True, "model": self.model, "language": "auto"}
        try:
            saved = json.loads(self._file(owner).read_text("utf-8"))
            found.update({k: saved[k] for k in found if k in saved})
        except (OSError, ValueError):
            pass
        return found if self.offers(found["model"]) else {**found, "model": self.model}

    def view(self, owner=None):
        return {**self.settings(owner), "installed": self.installed(), "missing": self.missing(), "languages": LANGUAGES, "models": [
            {"id": k, "name": m["name"], "about": m["about"], "here": self.here(k), "language": m.get("language"),
             "size": sum(size for size, _ in m.get("files", {}).values())}
            for k, m in MODELS.items() if self.offers(k) and ("files" in m or self.here(k))]}

    def choose(self, body, owner=None):
        new = {**self.settings(owner), **{k: body[k] for k in ("model", "language") if k in body}}
        if not self.offers(new["model"], new["language"]):
            raise ValueError
        new["transcribe"] = bool(body.get("transcribe", new["transcribe"]))
        file = self._file(owner)
        file.parent.mkdir(exist_ok=True)
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(new, indent=1), "utf-8")
        tmp.replace(file)

    # -------------------------------------------------------------- what to do
    def saved(self, rid):
        """A recording was just saved. A model is never downloaded unasked, so the first transcript is by hand."""
        m = self.store.get(rid)
        if not m:
            return
        wish = self.settings(m.get("owner"))
        if m.get("transcript"):  # the tab came back and added to it, so the old transcript is out of date
            self.add(rid, **m.get("transcript_with", {}))
        elif wish["transcribe"] and self.installed() and self.here(wish["model"]):
            self.add(rid)

    def add(self, rid, **choice):
        m = self.store.get(rid)
        wish = self.settings(m.get("owner") if m else None)
        choice = {"model": wish["model"], "language": wish["language"], **choice}
        if self.store.update(rid, only_if="ready", transcript="wanted", transcript_error=None, transcript_with=choice):
            self._line_up(rid)

    def _line_up(self, rid):
        if rid not in self.steps:
            self.steps[rid] = {"step": "waiting", "progress": 0}
            self.line.put((self.store.get(rid) or {}).get("owner"), rid)

    def stop(self, rid):
        """Stop, or never start. An earlier transcript stays."""
        if self.wanted(rid):
            self.store.update(rid, transcript="ready" if (self.store.folder(rid) / "transcript.json").exists() else None)
        job = self.current
        if job and job[0] == rid:
            job[1].stopped = True
            job[1].kill()
            job[1].wait()

    def wanted(self, rid):
        m = self.store.get(rid)
        return bool(m) and m["status"] == "ready" and m.get("transcript") == "wanted"

    def _work(self):
        while True:
            rid = self.line.get()
            try:
                if self.wanted(rid):
                    self._run(rid, self.store.get(rid))
            except Exception as e:
                if self.wanted(rid):
                    if not isinstance(e, Problem):
                        print(f"transcript failed for {rid}: {e!r}", flush=True)
                    self.store.update(rid, transcript="failed",
                                      transcript_error=str(e) if isinstance(e, Problem) else "Something went wrong while transcribing.")
            finally:
                self.current = None
                self.steps.pop(rid, None)
            if self.wanted(rid):  # asked for again just as this one ended
                self._line_up(rid)

    def _hold(self, rid):
        """Recording and saving come first. On a server, recording happens on other people's computers,
        and somebody is always at it, so there only saving does."""
        step = self.steps[rid]
        before = dict(step)
        while self.wanted(rid) and ("quick" in self.jobs.running or not self.hosted and (self.store.recording() or self.jobs.running)):
            step["step"] = "waiting"
            time.sleep(0.5)
        step.update(before)

    def _run(self, rid, m):
        if not self.installed():
            raise Problem(self.missing())
        if self.hosted and m["duration"] > LONGEST:
            raise Problem(f"Recordings longer than {LONGEST // 3600} hours can’t be transcribed on this server.")
        choice, step, folder = m["transcript_with"], self.steps[rid], self.store.folder(rid)
        if not self.offers(choice["model"]):
            choice = {**choice, "model": self.model}
        model = MODELS[choice["model"]]
        if not self.here(choice["model"]):
            step.update(step="model", progress=0)
            self._fetch(choice["model"], rid)
        step.update(step="listening", progress=0)
        self._hold(rid)
        began, held, result, error = time.monotonic(), 0, None, None
        with open(folder / "log.txt", "a", encoding="utf-8") as log:
            p = start("listen", folder.resolve(), (self.models / choice["model"]).resolve(), model.get("language", choice["language"]),
                      log=log, answers=True)
            with p:
                self.current = (rid, p)
                if not self.wanted(rid):  # stopped while it was starting
                    p.kill()
                for line in p.stdout:
                    msg = json.loads(line)
                    step["progress"] = msg.get("progress", step["progress"])
                    result, error = msg.get("result", result), msg.get("error", error)
                    if "ready" in msg:
                        asked = time.monotonic()
                        self._hold(rid)
                        held += time.monotonic() - asked
                        if not self.wanted(rid):
                            p.kill()
                            break
                        try:
                            os.write(p.stdin.fileno(), b"\n")
                        except OSError:  # it has just been stopped
                            break
        if getattr(p, "stopped", False) or not self.wanted(rid):
            return
        if result is None:
            # Killed from outside almost always means the machine ran out of memory.
            raise Problem(error or ("There wasn’t enough memory. A lighter speech model needs less." if p.returncode == -9
                                    else "Something went wrong while transcribing."))
        self.store.update(rid, only_if="ready", transcript="ready" if result["count"] else "empty", transcript_language=result["language"])
        print(f"Transcribed {m['duration']:.0f} s of sound in {time.monotonic() - began - held:.0f} s on {result['on']}", flush=True)

    # -------------------------------------------------------------- getting a model
    def _fetch(self, model, rid):
        spec, folder = MODELS[model], self.models / model
        if "files" not in spec:
            raise Problem("This speech model is no longer in the models folder. Choose another one under Options.")
        total, step, part = sum(size for size, _ in spec["files"].values()), self.steps[rid], folder.with_name(model + ".part")
        part.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(part).free < total + SPARE:
            raise Problem("There isn’t enough free disk space for the speech model.")
        trust = ssl.create_default_context()
        try:
            import certifi  # Python from python.org on a Mac knows no certificates of its own
            trust.load_verify_locations(certifi.where())
        except ImportError:
            pass
        done = 0
        for name, (size, digest) in spec["files"].items():
            path, misses, wrong = part / name, 0, 0
            while True:
                have = path.stat().st_size if path.exists() else 0
                if have == size:
                    if sha256(path) == digest:
                        break
                if have >= size:
                    path.unlink()
                    have = 0
                    wrong += 1
                try:
                    ask = urllib.request.Request(f"{SOURCE}/{spec['from']}/{name}", headers={"Range": f"bytes={have}-"})
                    with urllib.request.urlopen(ask, timeout=30, context=trust) as r, open(path, "ab" if r.status == 206 else "wb") as f:
                        while data := r.read(1 << 20):
                            if not self.wanted(rid):
                                raise Problem("Stopped.")
                            f.write(data)
                            step["progress"] = round((done + f.tell()) / total, 3)
                            misses = 0
                except OSError as e:
                    misses += 1
                    print(f"getting the speech model: {e!r}", flush=True)
                    time.sleep(min(30, 2 ** misses))  # keeps trying for about three minutes
                if misses > 8 or wrong > 1:
                    raise Problem("The speech model couldn’t be downloaded. Check the internet connection, then try again.")
            done += size
        part.replace(folder)

    # -------------------------------------------------------------- searching
    def search(self, text, owner=None):
        """The first line that matches, for every recording that has one."""
        text, found = text.casefold().strip(), {}
        for m in self.store.all(owner) if text else []:
            path = self.store.folder(m["id"]) / "transcript.json"
            try:
                changed = path.stat().st_mtime_ns
                if self.texts.get(m["id"], (0,))[0] != changed:
                    self.texts[m["id"]] = (changed, json.loads(path.read_text("utf-8"))["lines"])
            except (OSError, ValueError):
                self.texts.pop(m["id"], None)
                continue
            line = next((x for x in self.texts[m["id"]][1] if text in x["text"].casefold()), None)
            if line:
                at = max(0, line["text"].casefold().find(text) - 40)
                found[m["id"]] = {"start": line["start"], "text": ("…" if at else "") + line["text"][at:at + 200]}
        return found


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while data := f.read(1 << 20):
            h.update(data)
    return h.hexdigest()
