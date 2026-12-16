"""Compressing a recording: the original is only replaced by something smaller that is known to be whole."""
import json
import shutil
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import av
import numpy as np

from minutes import jobs as jobs_module
from minutes import media, server
from minutes.jobs import Jobs
from tests.test_minutes import Case, ask, capture, loudest


def film(path, seconds=3, size=(320, 180), turned=0, bit_rate=3_000_000):
    """A video with something to save on: a detailed picture that scrolls, with 440 Hz left and 880 Hz right."""
    w, h = size
    page = np.random.default_rng(1).integers(0, 255, (h * 2, w, 3), np.uint8)
    webm = path.suffix == ".webm"
    with av.open(str(path), "w") as out:
        v = out.add_stream("libvpx-vp9" if webm else "libx264", rate=10, options={"deadline": "realtime", "cpu-used": "8"} if webm else {"preset": "ultrafast"})
        v.codec_context.width, v.codec_context.height, v.codec_context.pix_fmt, v.codec_context.bit_rate = w, h, "yuv420p", bit_rate
        if turned:
            v.set_display_rotation(turned)
        a = out.add_stream("libopus" if webm else "aac", rate=48000)
        a.codec_context.layout = "stereo"
        for i in range(seconds * 10):
            f = av.VideoFrame.from_ndarray(np.ascontiguousarray(page[i:i + h]), format="rgb24")
            f.pts, f.time_base = i, Fraction(1, 10)
            out.mux(v.encode(f))
            t = np.arange(i * 4800, (i + 1) * 4800) / 48000
            tone = np.stack([np.sin(2 * np.pi * 440 * t), np.sin(2 * np.pi * 880 * t)]).astype(np.float32) * 0.4
            f = av.AudioFrame.from_ndarray(np.ascontiguousarray(tone), format="fltp", layout="stereo")
            f.rate, f.pts, f.time_base = 48000, i * 4800, Fraction(1, 48000)
            out.mux(a.encode(f))
        out.mux(v.encode(None))
        out.mux(a.encode(None))


def until(check, seconds=30):
    end = time.monotonic() + seconds
    while not check():
        if time.monotonic() > end:
            raise AssertionError("took too long")
        time.sleep(0.02)


class Squeezing(Case):
    """The step itself, as it runs in its own process."""

    def setUp(self):
        super().setUp()
        for name, stand_in in (("my_turn", lambda: None), ("say", lambda **msg: None)):
            patch = mock.patch.object(media, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)

    def saved(self, suffix=".webm", kind="import", **how):
        rid, folder = self.new(kind=kind, split=kind != "import", raw="capture" + suffix)
        film(folder / ("capture" + suffix), **how)
        self.store.update(rid, status="ready", **media.save(folder))
        return rid, folder

    def test_phone_videos_come_out_the_right_way_up(self):
        for turned in (90, -90):
            _, folder = self.saved(".mp4", turned=turned)
            made = media.compress(folder)
            self.assertEqual((made["width"], made["height"]), (180, 320))
            media.share(folder)
            with av.open(str(folder / "share.mp4")) as c:
                self.assertEqual((c.streams.video[0].codec_context.width, c.streams.video[0].codec_context.height), (180, 320))

        def corner(path):
            with av.open(str(path)) as c:
                x = next(c.decode(video=0)).to_ndarray(format="rgb24").astype(int)
            return x if x.shape[1] == 180 else np.rot90(x, -1)  # -90: turn clockwise to see it as a player shows it
        self.assertLess(np.abs(corner(folder / "media.mp4") - corner(folder / "share.mp4")).mean(), 25)

    def test_windows_with_an_odd_size_stay_sharp(self):
        _, folder = self.saved(size=(321, 181))
        made = media.compress(folder)
        self.assertEqual((made["width"], made["height"]), (320, 180))

        def picture(path):
            with av.open(str(path)) as c:
                return next(c.decode(video=0)).to_ndarray(format="gray")[:180, :320].astype(int)
        same = np.abs(picture(folder / "media.webm") - picture(folder / "compressed.webm")).mean()
        self.assertLess(same, 25)  # about 60 when it's scaled by one

    def test_both_sides_stay_apart(self):
        _, folder = self.saved(kind="call")
        made = media.compress(folder)
        self.assertAlmostEqual(loudest(folder / made["tracks"], 0), 440, delta=3)
        self.assertAlmostEqual(loudest(folder / made["tracks"], 1), 880, delta=3)
        with av.open(str(folder / made["media"])) as c:
            self.assertEqual([media.codec(s) for s in c.streams], ["av1", "opus"])
            self.assertAlmostEqual(c.duration / av.time_base, 3, delta=0.15)

    def test_added_videos_stay_stereo(self):
        _, folder = self.saved()
        made = media.compress(folder)
        self.assertNotIn("tracks", made)
        self.assertEqual([loudest(folder / made["media"], side) // 10 for side in (0, 1)], [44, 88])

    def test_what_cannot_be_read_to_the_end_is_left_alone(self):
        rid, folder = self.saved(seconds=6)
        whole = (folder / "media.webm").read_bytes()
        (folder / "media.webm").write_bytes(whole[:len(whole) // 2])
        with self.assertRaisesRegex(ValueError, "can’t be read"):
            media.compress(folder)

    def test_a_result_with_something_missing_is_noticed(self):
        _, folder = self.saved()
        honest = media.convert

        def forgetful(*a, **k):
            pictures, seen, heard = honest(*a, **k)
            return pictures + 1, seen, heard
        with mock.patch.object(media, "convert", forgetful), self.assertRaises(RuntimeError):
            media.compress(folder)


class FromThePage(Case):
    """Everything around it: asking, waiting, stopping, and swapping the files."""

    def setUp(self):
        super().setUp()
        self.app = server.create_app(self.tmp.name)
        server.transcripts.installed = lambda: False

    def call(self, method, path, body=None):
        status, _, reply = ask(self.app, method, path, json.dumps(body).encode(), host="localhost")
        return status, json.loads(reply) if reply[:1] in (b"{", b"[") else reply

    def recorded(self, seconds=3, kind="call", app_store=None, make=film, **how):
        store = app_store or server.store
        m = store.create(kind=kind, raw="capture.webm", split=kind != "import", video=True, title="Review")
        folder = store.folder(m["id"])
        make(folder / "capture.webm", seconds, **how)
        store.update(m["id"], status="ready", **media.save(folder))
        (folder / "capture.webm").unlink(missing_ok=True)
        return m["id"], folder, f"/api/recordings/{m['id']}"

    def names(self, folder):
        return sorted(f.name for f in folder.iterdir() if f.suffix in (".webm", ".mp4"))

    def done(self, rid):
        until(lambda: not server.store.get(rid).get("compressing") and rid not in server.jobs.progress)
        return server.store.get(rid)

    def test_small_files_take_the_place_of_the_originals(self):
        rid, folder, at = self.recorded()
        before = self.call("GET", "/api/recordings")[1]["disk"]["used"]
        (folder / "share.mp4").write_bytes(b"x" * 1000)
        server.store.update(rid, share="share.mp4", notes="Kept")
        self.assertEqual(self.call("POST", at + "/compress")[0], 200)
        m = self.done(rid)
        until(lambda: self.names(folder) == ["compressed-tracks.webm", "compressed.webm"])
        self.assertEqual((m["title"], m["notes"], m["share"], m.get("compress_error")), ("Review", "Kept", None, None))
        self.assertEqual(m["size"], (folder / "compressed.webm").stat().st_size)
        self.assertEqual(m["compressed"]["to"], sum(f.stat().st_size for f in folder.glob("*.webm")))
        self.assertLess(self.call("GET", "/api/recordings")[1]["disk"]["used"], before / 2)
        self.assertEqual(self.call("GET", at + "/file/play")[1], (folder / "compressed.webm").read_bytes())
        self.assertEqual(self.call("POST", at + "/compress")[0], 409)
        self.call("POST", at + "/share")  # an MP4 can still be made from it
        until(lambda: server.store.get(rid).get("share") or server.store.get(rid).get("share_error"))
        self.assertTrue((folder / "share.mp4").exists())
        until(lambda: rid not in server.jobs.progress)

    def test_a_small_recording_is_left_as_it_is(self):
        rid, folder, at = self.recorded(kind="import", make=capture)  # plain grey, so there's next to nothing to save
        was = (folder / "media.webm").read_bytes()
        self.call("POST", at + "/compress")
        self.assertIn("already small", self.done(rid)["compress_error"])
        self.assertEqual((folder / "media.webm").read_bytes(), was)
        until(lambda: self.names(folder) == ["media.webm"])

    def test_stopping_changes_nothing(self):
        rid, folder, at = self.recorded(seconds=20, size=(1280, 720))
        self.call("POST", at + "/compress")
        until(lambda: (folder / "converting-compressed.webm").exists())
        m = self.call("DELETE", at + "/compress")[1]
        self.assertFalse(m["compressing"])
        m = self.done(rid)
        self.assertEqual((m["media"], m.get("compressed"), m.get("compress_error")), ("media.webm", None, None))
        until(lambda: self.names(folder) == ["media.webm", "tracks.webm"])

    def test_it_waits_while_something_is_recorded(self):
        rid, folder, at = self.recorded()
        other = server.store.create(kind="voice", raw="capture.webm")
        self.call("POST", at + "/compress")
        until(lambda: server.jobs.progress.get(rid, {}).get("waiting"))
        time.sleep(0.5)
        self.assertTrue(self.call("GET", at)[1]["job"]["waiting"])
        self.assertEqual(self.names(folder), ["media.webm", "tracks.webm"])
        server.store.update(other["id"], status="ready")
        self.assertTrue(self.done(rid)["compressed"])

    def test_originals_stay_while_a_transcript_is_made_from_them(self):
        rid, folder, at = self.recorded()
        server.transcripts.steps[rid] = {"step": "listening", "progress": 0}
        self.call("POST", at + "/compress")
        self.assertEqual(self.done(rid)["media"], "compressed.webm")
        self.assertIn("tracks.webm", self.names(folder))
        del server.transcripts.steps[rid]
        until(lambda: self.names(folder) == ["compressed-tracks.webm", "compressed.webm"])  # at the next tidying up

    def test_an_original_that_is_still_open_goes_later(self):
        rid, folder, at = self.recorded()
        with open(folder / "media.webm", "rb"):  # playing, which on Windows keeps it from being removed
            self.call("POST", at + "/compress")
            self.assertEqual(self.done(rid)["play"], "compressed.webm")
        until(lambda: self.names(folder) == ["compressed-tracks.webm", "compressed.webm"])

    def test_it_carries_on_after_a_restart(self):
        rid, folder, _ = self.recorded(app_store=self.store)
        (folder / "converting-compressed.webm").write_bytes(b"half")
        self.store.update(rid, compressing=True)
        jobs = Jobs(self.store)
        until(lambda: self.store.get(rid).get("compressed") and rid not in jobs.progress)
        until(lambda: self.names(folder) == ["compressed-tracks.webm", "compressed.webm"])

    def test_a_tab_that_comes_back_wins(self):
        rid, folder, at = self.recorded()
        server.store.update(rid, recovered=True)
        film(folder / "capture.webm", 3)
        raw = folder / "capture.webm"
        self.call("POST", at + "/compress")
        self.assertTrue(self.done(rid)["compressed"])
        server.store.append(rid, raw.stat().st_size, b"more")  # it had only been asleep
        server.jobs.finish(rid)
        until(lambda: server.store.get(rid)["status"] == "ready" and rid not in server.jobs.progress)
        m = server.store.get(rid)
        self.assertEqual((m["media"], m["compressed"], m["tracks"]), ("media.webm", None, None))
        until(lambda: self.names(folder) == ["media.webm", "tracks.webm"])

    def test_only_what_makes_sense_is_compressed(self):
        rid, _, at = self.recorded()
        full = shutil.disk_usage(self.tmp.name)._replace(free=server.NEEDS_FREE)
        with mock.patch.object(server.shutil, "disk_usage", lambda _: full):
            self.assertEqual(self.call("POST", at + "/compress")[0], 507)
        server.store.update(rid, video=False)
        self.assertEqual(self.call("POST", at + "/compress")[0], 409)
        server.store.update(rid, video=True, status="saving")
        self.assertEqual(self.call("POST", at + "/compress")[0], 409)

    def test_a_server_gives_up_on_what_takes_too_long(self):
        rid, folder, _ = self.recorded(app_store=self.store)
        with mock.patch.object(jobs_module, "LONGEST", -1):
            jobs = Jobs(self.store, hosted=True)
            jobs.compress(rid)
            until(lambda: self.store.get(rid).get("compress_error") and rid not in jobs.progress)
        self.assertIn("too long", self.store.get(rid)["compress_error"])
        self.assertEqual(self.store.get(rid)["media"], "media.webm")


if __name__ == "__main__":
    unittest.main()
