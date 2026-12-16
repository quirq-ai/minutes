"""Run with: python -m unittest (from the project folder, inside its environment)"""
import asyncio
import json
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

from minutes import media, server
from minutes.jobs import Jobs
from minutes.store import Closed, OffsetMismatch, Store


def capture(path, seconds=3, video=True, gap=0.0):
    """A WebM like a browser's: VP9 plus stereo Opus, 440 Hz left and 880 Hz right."""
    with av.open(str(path), "w", format="webm", options={"live": "1"}) as out:
        if video:
            v = out.add_stream("libvpx-vp9", rate=10)
            v.codec_context.width, v.codec_context.height, v.codec_context.pix_fmt = 320, 180, "yuv420p"
        a = out.add_stream("libopus", rate=48000)
        a.codec_context.layout = "stereo"
        for i in range(seconds * 10):
            if video:
                f = av.VideoFrame.from_ndarray(np.full((180, 320, 3), i * 5 % 255, np.uint8), format="rgb24")
                f.pts, f.time_base = i, Fraction(1, 10)
                out.mux(v.encode(f))
            t = np.arange(i * 4800, (i + 1) * 4800) / 48000
            tone = np.stack([np.sin(2 * np.pi * 440 * t), np.sin(2 * np.pi * 880 * t)]).astype(np.float32) * 0.4
            f = av.AudioFrame.from_ndarray(np.ascontiguousarray(tone), format="fltp", layout="stereo")
            late = int(gap * 48000) if i >= seconds * 5 else 0
            f.rate, f.pts, f.time_base = 48000, i * 4800 + late, Fraction(1, 48000)
            out.mux(a.encode(f))
        if video:
            out.mux(v.encode(None))
        out.mux(a.encode(None))


def loudest(path, channel):
    with av.open(str(path)) as c:
        x = np.concatenate([f.to_ndarray() for f in c.decode(audio=0)], axis=1)[channel]
    return round(float(np.argmax(np.abs(np.fft.rfft(x))) * 48000 / len(x)))


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = Store(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def new(self, **fields):
        m = self.store.create(**{"kind": "call", "raw": "capture.webm", "split": True, "video": True, **fields})
        return m["id"], self.store.folder(m["id"])


class Saving(Case):
    def test_repeated_and_overlapping_pieces_are_stored_once(self):
        rid, folder = self.new()
        self.assertEqual(self.store.append(rid, 0, b"hello"), 5)
        self.assertEqual(self.store.append(rid, 0, b"hello"), 5)
        self.assertEqual(self.store.append(rid, 3, b"lo world"), 11)
        with self.assertRaises(OffsetMismatch):
            self.store.append(rid, 50, b"gap")
        self.assertEqual((folder / "capture.webm").read_bytes(), b"hello world")

    def test_a_tab_that_comes_back_can_carry_on(self):
        rid, _ = self.new()
        self.store.append(rid, 0, b"one")
        self.store.seen[rid] = time.monotonic() - 500
        self.assertEqual(self.store.stale(150), [rid])
        self.store.update(rid, status="ready", recovered=True)
        self.assertEqual(self.store.append(rid, 3, b"two"), 6)
        self.assertEqual(self.store.get(rid)["status"], "recording")

    def test_finished_recordings_take_no_more_data(self):
        rid, _ = self.new()
        self.store.update(rid, status="ready")
        with self.assertRaises(Closed):
            self.store.append(rid, 0, b"late")

    def test_recordings_survive_a_restart_and_deletes_are_final(self):
        keep, _ = self.new(title="Keep")
        gone, folder = self.new(title="Gone")
        self.store.delete(gone)
        self.assertFalse(folder.exists())
        self.assertEqual([m["id"] for m in Store(self.tmp.name).all()], [keep])


class Finishing(Case):
    def finish(self, folder):
        info = media.save(folder)
        json.dumps(info)
        return info

    def test_call_keeps_both_sides_and_gets_a_mix(self):
        _, folder = self.new()
        capture(folder / "capture.webm")
        info = self.finish(folder)
        self.assertAlmostEqual(info["duration"], 3, delta=0.15)
        self.assertEqual((info["media"], info["width"], info["poster"]), ("media.webm", 320, True))
        self.assertAlmostEqual(loudest(folder / "tracks.webm", 0), 440, delta=3)
        self.assertAlmostEqual(loudest(folder / "tracks.webm", 1), 880, delta=3)
        with av.open(str(folder / "media.webm")) as c:
            self.assertEqual(c.streams.audio[0].codec_context.layout.nb_channels, 1)
            self.assertAlmostEqual(c.duration / av.time_base, 3, delta=0.15)  # seekable, unlike the raw file
        self.assertEqual(len(info["thumb"]), 2)

    def test_cut_off_file_keeps_everything_before_the_cut(self):
        _, folder = self.new()
        raw = folder / "capture.webm"
        capture(raw, seconds=4)
        raw.write_bytes(raw.read_bytes()[:int(raw.stat().st_size * 0.7)])
        self.assertGreater(self.finish(folder)["duration"], 2)

    def test_gaps_become_silence_so_times_stay_right(self):
        _, folder = self.new(kind="voice", split=False, video=False)
        capture(folder / "capture.webm", seconds=4, video=False, gap=3)
        info = self.finish(folder)
        self.assertEqual(info["media"], "media.m4a")
        self.assertAlmostEqual(info["duration"], 7, delta=0.2)

    def test_imports_are_kept_untouched(self):
        _, folder = self.new(kind="import", split=False)
        capture(folder / "capture.webm")
        before = (folder / "capture.webm").read_bytes()
        info = self.finish(folder)
        self.assertEqual(info["play"], "media.webm")
        self.assertEqual((folder / "media.webm").read_bytes(), before)

    def test_mp4_copy_for_sharing(self):
        rid, folder = self.new()
        capture(folder / "capture.webm")
        self.store.update(rid, **self.finish(folder))
        media.share(folder)
        with av.open(str(folder / "share.mp4")) as c:
            self.assertEqual([media.codec(s) for s in c.streams], ["h264", "aac"])
            self.assertAlmostEqual(c.duration / av.time_base, 3, delta=0.2)


class WakingUp(Case):
    def wait(self, check, seconds=20):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "took too long")
            time.sleep(0.001)

    def test_data_arriving_during_a_recovery_save_is_not_lost(self):
        rid, folder = self.new()
        whole = Path(self.tmp.name) / "whole.webm"
        capture(whole, seconds=6)
        data = whole.read_bytes()
        half = len(data) // 2
        self.store.append(rid, 0, data[:half])
        jobs = Jobs(self.store)
        jobs.finish(rid, recovered=True)  # the laptop slept, so the recording looked abandoned
        self.wait((folder / "peaks.json").exists)  # read to the end, but not saved yet
        self.store.append(rid, half, data[half:])  # and now it wakes up
        jobs.finish(rid, duration=6)
        self.wait(lambda: self.store.get(rid)["status"] == "ready" and rid not in jobs.progress)
        self.assertAlmostEqual(self.store.get(rid)["duration"], 6, delta=0.2)


def ask(app, method="GET", path="/", body=b"", **headers):
    """One request straight to the app: status, headers and body of the reply."""
    sent, given = [], []

    async def receive():
        if given:
            await asyncio.sleep(3600)  # nothing more to say, as with a real browser
        given.append(body)
        return {"type": "http.request", "body": body}

    async def send(message):
        sent.append(message)
    raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in {"host": "minutes.example", **headers}.items()]
    path, _, query = path.partition("?")
    asyncio.run(app({"type": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(), "method": method,
                     "headers": raw, "scheme": "https", "http_version": "1.1", "root_path": ""}, receive, send))
    got = {k.decode().lower(): v.decode() for k, v in sent[0]["headers"]}
    return sent[0]["status"], got, b"".join(m.get("body", b"") for m in sent[1:])


class AddingFiles(Case):
    def setUp(self):
        super().setUp()
        self.app = server.create_app(self.tmp.name)

    def call(self, method, path, body=None):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        status, _, reply = ask(self.app, method, path, raw, host="localhost")
        return status, json.loads(reply) if reply else None

    def test_a_file_arrives_in_pieces_and_only_counts_when_whole(self):
        whole = Path(self.tmp.name) / "talk.webm"
        capture(whole)
        data = whole.read_bytes()
        status, m = self.call("POST", "/api/import", {"name": "C:\\x\\talk.webm", "size": len(data)})
        self.assertEqual((status, m["title"], m["status"]), (201, "talk", "uploading"))
        at = f"/api/recordings/{m['id']}"
        self.assertEqual(self.call("PUT", f"{at}/chunk?offset=0", data[:1000])[1]["size"], 1000)
        self.assertEqual(self.call("POST", f"{at}/finish", {})[0], 409)
        self.assertEqual(self.call("PUT", f"{at}/chunk?offset=5000", data[5000:])[0], 409)
        self.call("PUT", f"{at}/chunk?offset=0", data[:1000])  # the reply got lost, so it's sent again
        self.assertEqual(self.call("PUT", f"{at}/chunk?offset=1000", data[1000:])[1]["size"], len(data))
        self.assertEqual(self.call("POST", f"{at}/finish", {})[0], 200)
        end = time.monotonic() + 20
        while self.call("GET", at)[1]["status"] != "ready":
            self.assertLess(time.monotonic(), end, "took too long")
            time.sleep(0.05)
        self.assertEqual((server.store.folder(m["id"]) / "media.webm").read_bytes(), data)

    def test_a_cancelled_file_stays_gone(self):
        _, m = self.call("POST", "/api/import", {"name": "a.mp3", "size": 10})
        with open(server.store.folder(m["id"]) / "log.txt", "w"):  # still open, as when a piece is being written
            server.store.update(m["id"], status="deleted")
            with self.assertRaises(Closed):
                server.store.append(m["id"], 0, b"late")
        self.assertEqual(self.call("GET", "/api/recordings")[1]["recordings"], [])

    def test_bad_files_are_refused(self):
        self.assertEqual(self.call("POST", "/api/import", {"name": "noext", "size": 5})[0], 400)
        self.assertEqual(self.call("POST", "/api/import", {"name": "a.mp3", "size": 0})[0], 400)


class SigningIn(Case):
    WORD = "correct horse battery"

    def server(self, password=WORD):
        return server.create_app(self.tmp.name, password)

    def login(self, app, password=WORD, **headers):
        return ask(app, "POST", "/login", b"username=minutes&password=" + password.replace(" ", "+").encode(), **headers)

    def cookie(self, app):
        status, headers, _ = self.login(app)
        self.assertEqual((status, headers["location"]), (303, "/"))
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/;"):
            self.assertIn(flag, headers["set-cookie"])
        return headers["set-cookie"].split(";")[0]

    def test_nothing_opens_without_signing_in(self):
        app = self.server()
        rid = server.store.create(title="Private")["id"]
        for method, path in (("GET", "/api/recordings"), ("GET", f"/api/recordings/{rid}"), ("GET", f"/api/recordings/{rid}/file/play"),
                             ("DELETE", f"/api/recordings/{rid}"), ("PUT", f"/api/recordings/{rid}/chunk?offset=0"),
                             ("GET", f"/api/recordings/{rid}/transcript"), ("POST", f"/api/recordings/{rid}/transcript"),
                             ("GET", "/api/search?q=private"), ("GET", "/api/settings"), ("PATCH", "/api/settings"),
                             ("POST", "/api/recordings"), ("POST", "/api/import"), ("GET", "/api/ping")):
            self.assertEqual(ask(app, method, path, b"{}")[0], 401, path)
        for path in ("/", "/index.html", "/app.js", "/login.html", f"/../recordings/{rid}/meta.json"):
            status, headers, _ = ask(app, path=path)
            self.assertEqual((status, headers["location"]), (303, "/login"), path)
        self.assertEqual(ask(app, path="/healthz")[0], 200)

    def test_the_password_lets_you_in_and_signing_out_is_possible(self):
        app = self.server()
        cookie = self.cookie(app)
        self.assertEqual(ask(app, path="/api/recordings", cookie=cookie)[0], 200)
        self.assertIn(b"data-hosted", ask(app, path="/", cookie=cookie)[2])
        self.assertIn("Max-Age=0", ask(app, "POST", "/logout", cookie=cookie)[1]["set-cookie"])
        self.assertEqual(self.cookie(self.server())[:20], cookie[:20])

    def test_made_up_old_and_outdated_cookies_fail(self):
        app = self.server()
        cookie = self.cookie(app)
        name, until, signature = cookie.replace("=", ".", 1).split(".")
        for bad in (f"{name}={int(until) + 9}.{signature}", f"{name}={until}.", f"{name}=x", f"{name}={app.sign(1000)}"):
            self.assertEqual(ask(app, path="/api/recordings", cookie=bad)[0], 401, bad)
        self.assertEqual(ask(self.server("a different password"), path="/api/recordings", cookie=cookie)[0], 401)
        self.assertEqual(ask(self.server(), path="/api/recordings", cookie=cookie)[0], 200)  # survives a restart

    def test_guessing_is_slowed_down(self):
        app = self.server()
        self.assertEqual([self.login(app, "wrong")[0] for _ in range(11)], [401] * 10 + [429])
        self.assertEqual(self.login(app)[0], 429)
        app.wrong = [t - 61 for t in app.wrong]
        self.assertEqual(self.login(app)[0], 303)

    def test_without_a_good_password_it_stays_shut(self):
        for password in ("", "   ", "short"):
            app = self.server(password)
            self.assertEqual(self.login(app, password)[0], 503)
            self.assertEqual(ask(app, path="/")[0], 503)
            self.assertEqual(ask(app, path="/api/recordings")[0], 503)
            self.assertEqual(ask(app, path="/healthz")[0], 200)

    def test_other_sites_cant_act_for_you(self):
        app = self.server()
        cookie = self.cookie(app)
        self.assertEqual(ask(app, "POST", "/api/recordings", b"{}", cookie=cookie, origin="https://evil.example")[0], 403)
        self.assertEqual(ask(app, path="/api/recordings", cookie=cookie, sec_fetch_site="cross-site")[0], 403)
        self.assertEqual(self.login(app, origin="https://evil.example")[0], 403)
        self.assertEqual(ask(app, path="/", cookie=cookie, sec_fetch_site="cross-site")[0], 200)  # a link is fine
        self.assertEqual(ask(app, path="/", x_forwarded_proto="http")[1]["location"], "https://minutes.example/")


class OnlyThisComputer(unittest.TestCase):
    def status(self, **headers):
        sent = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})

        async def send(message):
            sent.append(message)
        raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
        scope = {"type": "http", "path": "/api/recordings", "method": "POST", "headers": raw}
        asyncio.run(server.LocalOnly(app)(scope, None, send))
        return sent[0]["status"]

    def test_other_sites_are_refused(self):
        self.assertEqual(self.status(host="localhost:8710", origin="http://localhost:8710"), 200)
        self.assertEqual(self.status(host="evil.example"), 403)
        self.assertEqual(self.status(host="localhost:8710", origin="https://evil.example"), 403)
        self.assertEqual(self.status(host="localhost:8710", origin="http://localhost:3000"), 403)
        self.assertEqual(self.status(host="localhost:8710", sec_fetch_site="cross-site"), 403)


if __name__ == "__main__":
    unittest.main()
