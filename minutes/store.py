"""Recordings on disk: one folder each, with meta.json beside the media.

Folder contents:
  meta.json      everything the app knows about the recording
  capture.*      raw bytes as they arrive from the browser (removed once saved)
  media.*        the finished recording (or the untouched imported file)
  tracks.webm    calls only: left = your microphone, right = computer sound
  play.*         imports the browser can't play get a converted copy
  compressed*    take the place of media.*, play.* and tracks.webm once a recording is compressed
  share.mp4      created on demand for sharing
  poster.jpg, peaks.json
"""
import json
import os
import secrets
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path


class OffsetMismatch(Exception):
    def __init__(self, size):
        super().__init__(f"server has {size} bytes")
        self.size = size


class Closed(Exception):
    """The recording is finished and takes no more data."""


LIVE = ("recording", "uploading")  # taking in data


class Store:
    def __init__(self, root):
        self.root = Path(root) / "recordings"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.items = {}
        self.seen = {}  # id -> last time the browser was heard from
        self._file_locks = {}
        for meta in self.root.glob("*/meta.json"):
            try:
                m = json.loads(meta.read_text("utf-8"))
                self.items[m["id"]] = m
                self.seen[m["id"]] = time.monotonic()
            except (ValueError, KeyError, OSError) as e:
                print(f"Skipping unreadable recording {meta.parent.name}: {e}")

    def folder(self, rid):
        return self.root / rid

    def get(self, rid):
        with self.lock:
            m = self.items.get(rid)
            return dict(m) if m and m["status"] != "deleted" else None

    def all(self, owner=None):
        """Every recording, or only one person's. On your own computer recordings have no owner."""
        with self.lock:
            live = [dict(m) for m in self.items.values() if m["status"] != "deleted" and owner in (None, m.get("owner"))]
        return sorted(live, key=lambda m: m["created"], reverse=True)

    def create(self, **fields):
        now = datetime.now().astimezone()
        rid = now.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
        m = {
            "id": rid, "title": "Untitled", "kind": "voice", "status": "recording",
            "created": now.isoformat(timespec="seconds"), "duration": 0, "size": 0,
            "video": False, "split": False, "notes": "", **fields,
        }
        self.folder(rid).mkdir()
        with self.lock:
            self.items[rid] = m
            self.seen[rid] = time.monotonic()
            self._write(m)
        return dict(m)

    def update(self, rid, only_if=None, **fields):
        """Change fields. With only_if, do nothing unless the status matches."""
        with self.lock:
            m = self.items.get(rid)
            if not m or (only_if and m["status"] != only_if):
                return None
            m.update(fields)
            self._write(m)
            return dict(m)

    def _write(self, m):
        path = self.folder(m["id"]) / "meta.json"
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):  # Windows refuses while antivirus or sync holds the file
            try:
                return os.replace(tmp, path)
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)

    def touch(self, rid):
        self.seen[rid] = time.monotonic()

    def append(self, rid, offset, data):
        """Add bytes at offset. Safe to repeat: bytes already on disk are skipped."""
        with self.lock:
            m = self.items.get(rid)
            if not m:
                raise KeyError(rid)
            file_lock = self._file_locks.setdefault(rid, threading.Lock())
        raw = self.folder(rid) / m["raw"]
        with file_lock:
            if m["status"] == "deleted" or m["status"] not in LIVE and (m["kind"] == "import" or not raw.exists()):
                raise Closed(rid)
            size = self.received(rid)
            if offset > size:
                raise OffsetMismatch(size)
            data = data[size - offset:]
            if data:
                with open(raw, "ab") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                size += len(data)
        self.touch(rid)
        with self.lock:
            m["size"] = size  # kept in memory; the file itself is the record
            if m["status"] not in (*LIVE, "deleted"):  # came back after we gave up on it
                m["status"] = "recording"
                self._write(m)
        return size

    def received(self, rid):
        raw = self.folder(rid) / self.items[rid]["raw"]
        return raw.stat().st_size if raw.exists() else 0

    def stale(self, seconds, status="recording"):
        now = time.monotonic()
        with self.lock:
            return [r for r, m in self.items.items()
                    if m["status"] == status and now - self.seen.get(r, 0) > seconds]

    def recording(self):
        with self.lock:
            return any(m["status"] == "recording" for m in self.items.values())

    def adopt(self, owner):
        """Give recordings from before there were accounts to the person who runs the server."""
        with self.lock:
            for m in self.items.values():
                if not m.get("owner"):
                    m["owner"] = owner
                    self._write(m)

    def delete(self, rid):
        """Remove for good. If a file is still open, hide it and let purge() finish."""
        self.update(rid, status="deleted")
        self.purge()

    def purge(self):
        with self.lock:
            gone = [r for r, m in self.items.items() if m["status"] == "deleted"]
        for rid in gone:
            folder = self.folder(rid)
            # meta.json goes last, so an interrupted delete is picked up again next start
            for f in sorted(folder.glob("*"), key=lambda p: p.name == "meta.json"):
                try:
                    f.unlink()
                except OSError:
                    break
            else:
                shutil.rmtree(folder, ignore_errors=True)
                with self.lock:
                    self.items.pop(rid, None)
                    self.seen.pop(rid, None)

    def used(self, owner=None):
        total = 0
        for m in self.all(owner):
            for f in self.folder(m["id"]).glob("*"):
                try:
                    total += f.stat().st_size
                except OSError:  # gone since it was listed
                    pass
        return total
