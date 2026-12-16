"""Background work: saving, converting and compressing recordings, each job in its own low-priority process."""
import json
import os
import threading
import time

from .awake import keep_awake
from .work import Line, start

LOST_AFTER = 150  # seconds of silence before a recording is saved without its tab
LONGEST = 3 * 3600  # seconds one recording may take to compress on a server, where others are waiting
WRONG = {"save": "Something went wrong while saving.", "share": "Something went wrong while converting.",
         "compress": "Something went wrong while compressing, so this recording was left as it was."}


class Jobs:
    def __init__(self, store, hosted=False):
        self.store, self.hosted = store, hosted
        # Saving what was just recorded takes seconds and never waits behind a long conversion,
        # and nobody waits behind compressing, which takes longest and isn't urgent.
        self.lines = {"quick": Line(), "slow": Line(), "compress": Line()}
        self.running = {}  # line -> (recording id, process)
        self.progress = {}  # recording id -> {"task", "progress"}
        self.before_save = self.after_save = lambda rid: None
        self.in_use = lambda rid: False  # being read by something else, so nothing may be removed yet
        self.untidy = {m["id"] for m in store.all()}  # recordings that may have files left to remove
        for m in store.all():  # finish what an earlier run left half done
            if m["status"] == "saving":
                self.add(m["id"], "save")
            elif m.get("compressing"):
                self.add(m["id"], "compress")
        for line in self.lines:
            threading.Thread(target=self._work, args=(line,), daemon=True).start()
        threading.Thread(target=self._housekeeping, daemon=True).start()

    def add(self, rid, task):
        m = self.store.get(rid)
        if m and rid not in self.progress:
            self.progress[rid] = {"task": task, "progress": 0}
            line = task if task == "compress" else "quick" if task == "save" and m["kind"] != "import" else "slow"
            self.lines[line].put(m.get("owner"), (rid, task))

    def finish(self, rid, was="recording", recovered=False, **fields):
        """Stop taking data for this recording and turn it into a proper file."""
        if self.store.update(rid, only_if=was, status="saving", recovered=recovered, **fields):
            self.add(rid, "save")

    def cancel(self, rid):
        for job in list(self.running.values()):
            if job[0] == rid:
                job[1].kill()
                job[1].wait()

    def compress(self, rid):
        if self.store.update(rid, only_if="ready", compressing=True, compress_error=None):
            self.add(rid, "compress")

    def stop_compressing(self, rid):
        """Stop, or never start. The recording stays as it was."""
        self.store.update(rid, compressing=None)
        job = self.running.get("compress")
        if job and job[0] == rid:
            job[1].kill()
            job[1].wait()

    def wanted(self, rid, task="compress"):
        m = self.store.get(rid)
        return bool(m) and (task != "compress" or m["status"] == "ready" and bool(m.get("compressing")))

    def _hold(self, rid, task):
        """Compressing can wait. On your own computer it does whenever something is being recorded."""
        while not self.hosted and self.store.recording() and self.wanted(rid, task):
            self.progress[rid]["waiting"] = True
            time.sleep(0.5)
        self.progress[rid]["waiting"] = False

    def _work(self, line):
        while True:
            rid, task = self.lines[line].get()
            try:
                self._run(line, rid, task)
            except Exception as e:
                print(f"{task} failed for {rid}: {e!r}")
                self._failed(rid, task, WRONG[task])
            finally:
                self.running.pop(line, None)
                self.progress.pop(rid, None)
            self.untidy.add(rid)
            self._tidy(rid)
            if self.wanted(rid):  # asked for while something else was being done with this recording
                self.add(rid, "compress")
            m = self.store.get(rid)
            if m and m["status"] == "saving":  # stopped again while the last save was finishing
                time.sleep(0.5)
                self.add(rid, "save")

    def _failed(self, rid, task, message):
        if task == "save":
            self.store.update(rid, only_if="saving", status="error", error=message)
        elif task == "compress":
            if self.wanted(rid):  # and not stopped on purpose
                self.store.update(rid, compressing=None, compress_error=message)
        elif self.store.get(rid):
            self.store.update(rid, share_error=message)

    def _run(self, line, rid, task):
        if not self.wanted(rid, task):
            return
        if task == "save":
            self.before_save(rid)
        folder = self.store.folder(rid)
        raw = folder / self.store.get(rid)["raw"]
        size = raw.stat().st_size if raw.exists() else 0
        began = time.monotonic()
        with open(folder / "log.txt", "a", encoding="utf-8") as log:
            result, error = None, None
            with start("media", task, folder.resolve(), log=log, answers=task == "compress") as p:
                self.running[line] = (rid, p)
                for said in p.stdout:
                    msg = json.loads(said)
                    if "progress" in msg:
                        self.progress[rid]["progress"] = msg["progress"]
                    result, error = msg.get("result", result), msg.get("error", error)
                    if "ready" in msg:
                        self._hold(rid, task)
                        if self.hosted and time.monotonic() - began > LONGEST:
                            error = "This recording takes too long to compress on this server, so it was left as it was."
                        if error or not self.wanted(rid, task):
                            p.kill()
                            break
                        try:
                            os.write(p.stdin.fileno(), b"\n")
                        except OSError:  # it has just been stopped
                            break
        if task == "save" and raw.exists() and raw.stat().st_size != size:
            return  # the tab came back with more; this version is already out of date
        if result is None:
            return self._failed(rid, task, error or WRONG[task])
        if task == "compress":
            with self.store.lock:
                if self.wanted(rid):  # from here on the small files are the recording
                    self.store.update(rid, compressing=None, **result)
        elif task != "save":
            if self.store.get(rid):
                self.store.update(rid, share_error=None, **result)
        elif self.store.update(rid, only_if="saving", status="ready", error=None, tracks=None, compressed=None, compressing=None, **result):
            m = self.store.get(rid)
            # A recording saved without its tab keeps its raw data for a while:
            # if the tab comes back, it carries on where it left off.
            if m and not m.get("recovered"):
                (folder / m["raw"]).unlink(missing_ok=True)
            self.after_save(rid)

    def _tidy(self, rid):
        """Remove what a finished or interrupted job leaves behind: half-made files, and originals that were
        replaced by smaller ones. Windows won't remove a file that's still being played, so this is tried again."""
        m, folder = self.store.get(rid), self.store.folder(rid)
        if m and (m["status"] != "ready" or rid in self.progress or self.in_use(rid)):
            return
        if m:
            old = ("media.*", "play.*", "share.mp4", "tracks.webm") if m.get("compressed") else ("compressed.webm", "compressed-tracks.webm")
            keep = {m.get("media"), m.get("play"), m.get("share"), m.get("tracks") or "tracks.webm"}
            try:
                for f in [f for name in ("converting-*", *old) for f in folder.glob(name) if f.name not in keep]:
                    f.unlink()
            except OSError:
                return
        self.untidy.discard(rid)

    def _drop_spares(self):
        """Raw data of recovered recordings is only worth keeping for a day."""
        for m in self.store.all():
            if m["status"] == "ready" and m.get("recovered"):
                raw = self.store.folder(m["id"]) / m["raw"]
                if raw.exists() and time.time() - raw.stat().st_mtime > 86400:
                    raw.unlink()

    def _housekeeping(self):
        tick = threading.Event()
        while not tick.wait(5):
            try:
                keep_awake(self.store.recording())
                for rid in self.store.stale(LOST_AFTER):
                    self.finish(rid, recovered=True)
                for rid in self.store.stale(LOST_AFTER, "uploading"):  # half a file is no use
                    self.store.delete(rid)
                self.store.purge()
                self._drop_spares()
                for rid in list(self.untidy):
                    self._tidy(rid)
            except Exception as e:
                print(f"housekeeping: {e!r}")
