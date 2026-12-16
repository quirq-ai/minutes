"""Background work: saving and converting recordings, each job in its own low-priority process."""
import json
import threading
import time

from .awake import keep_awake
from .work import Line, start

LOST_AFTER = 150  # seconds of silence before a recording is saved without its tab


class Jobs:
    def __init__(self, store):
        self.store = store
        # Saving what was just recorded takes seconds and never waits behind a long conversion.
        self.lines = {"quick": Line(), "slow": Line()}
        self.running = {}  # line -> (recording id, process)
        self.progress = {}  # recording id -> {"task", "progress"}
        self.before_save = self.after_save = lambda rid: None
        for m in store.all():  # finish what an earlier run left half done
            if m["status"] == "saving":
                self.add(m["id"], "save")
        for line in self.lines:
            threading.Thread(target=self._work, args=(line,), daemon=True).start()
        threading.Thread(target=self._housekeeping, daemon=True).start()

    def add(self, rid, task):
        m = self.store.get(rid)
        if m and rid not in self.progress:
            self.progress[rid] = {"task": task, "progress": 0}
            self.lines["quick" if task == "save" and m["kind"] != "import" else "slow"].put(m.get("owner"), (rid, task))

    def finish(self, rid, was="recording", recovered=False, **fields):
        """Stop taking data for this recording and turn it into a proper file."""
        if self.store.update(rid, only_if=was, status="saving", recovered=recovered, **fields):
            self.add(rid, "save")

    def cancel(self, rid):
        for job in list(self.running.values()):
            if job[0] == rid:
                job[1].kill()
                job[1].wait()

    def _work(self, line):
        while True:
            rid, task = self.lines[line].get()
            try:
                self._run(line, rid, task)
            except Exception as e:
                print(f"{task} failed for {rid}: {e!r}")
                self._failed(rid, task, "Something went wrong while saving.")
            finally:
                self.running.pop(line, None)
                self.progress.pop(rid, None)
            m = self.store.get(rid)
            if m and m["status"] == "saving":  # stopped again while the last save was finishing
                time.sleep(0.5)
                self.add(rid, "save")

    def _failed(self, rid, task, message):
        if task == "save":
            self.store.update(rid, only_if="saving", status="error", error=message)
        elif self.store.get(rid):
            self.store.update(rid, share_error=message)

    def _run(self, line, rid, task):
        if not self.store.get(rid):
            return
        if task == "save":
            self.before_save(rid)
        folder = self.store.folder(rid)
        raw = folder / self.store.get(rid)["raw"]
        size = raw.stat().st_size if raw.exists() else 0
        with open(folder / "log.txt", "a", encoding="utf-8") as log:
            result, error = None, None
            with start("media", task, folder.resolve(), log=log) as p:
                self.running[line] = (rid, p)
                for said in p.stdout:
                    msg = json.loads(said)
                    if "progress" in msg:
                        self.progress[rid]["progress"] = msg["progress"]
                    result, error = msg.get("result", result), msg.get("error", error)
        for leftover in folder.glob("converting-*"):
            leftover.unlink()
        if task == "save" and raw.exists() and raw.stat().st_size != size:
            return  # the tab came back with more; this version is already out of date
        if result is None:
            return self._failed(rid, task, error or "Something went wrong while saving.")
        if task != "save":
            if self.store.get(rid):
                self.store.update(rid, share_error=None, **result)
        elif self.store.update(rid, only_if="saving", status="ready", error=None, **result):
            m = self.store.get(rid)
            # A recording saved without its tab keeps its raw data for a while:
            # if the tab comes back, it carries on where it left off.
            if m and not m.get("recovered"):
                (folder / m["raw"]).unlink(missing_ok=True)
            self.after_save(rid)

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
            except Exception as e:
                print(f"housekeeping: {e!r}")
