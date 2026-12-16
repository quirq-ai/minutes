"""Everything about transcripts except the speech model itself, which test_speech.py tries."""
import hashlib
import http.server
import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from minutes import listen, server, transcripts
from minutes.jobs import Jobs
from minutes.transcripts import Transcripts
from tests.test_minutes import Case, ask, capture


def words(text, start, pace=0.3):
    return [[start + i * pace, start + i * pace + pace * 0.9, " " + w] for i, w in enumerate(text.split())]


class WhoSaidWhat(unittest.TestCase):
    def script(self, mine, theirs):
        return [(x["who"], x["text"]) for x in listen.lines([("you", listen.without_echo(mine, theirs)), ("them", listen.phrases(theirs))])]

    def test_turns_come_in_the_order_they_were_said(self):
        mine = words("Can you hear me?", 0) + words("Great. Shall we start?", 4)
        theirs = words("Yes, loud and clear.", 2)
        self.assertEqual(self.script(mine, theirs), [("you", "Can you hear me?"), ("them", "Yes, loud and clear."), ("you", "Great. Shall we start?")])

    def test_what_the_microphone_overheard_is_left_out(self):
        theirs = words("The invoice has not arrived yet. Agreed?", 1)
        overheard = [[a + 0.1, b + 0.1, w] for a, b, w in words("The invoice had not arrived yet. Agreed?", 1)]
        mine = overheard + words("I will ask them about the invoice.", 5)
        self.assertEqual(self.script(mine, theirs), [("them", "The invoice has not arrived yet. Agreed?"), ("you", "I will ask them about the invoice.")])

    def test_the_same_answer_a_moment_later_is_kept(self):
        self.assertEqual(self.script(words("Okay.", 2), words("Okay.", 1)), [("them", "Okay."), ("you", "Okay.")])

    def test_long_talk_is_broken_into_paragraphs(self):
        found = listen.lines([(None, listen.phrases(words("This is one more sentence of it. " * 40, 0)))])
        self.assertGreater(len(found), 2)
        self.assertTrue(all(len(x["text"]) < 400 for x in found))

    def test_a_word_stretched_over_a_pause_is_put_back(self):
        sound = np.full(16000 * 4, 0.01, np.float32)
        sound[16000 * 3:] = 0.5  # the word itself is at the end, after two seconds of faint noise
        self.assertGreater(listen.trimmed([1.0, 3.2, " one"], sound, 0)[0], 2.5)
        self.assertEqual(listen.trimmed([3.0, 4.0, " sooo"], sound, 0)[0], 3.0)


class Blocks(Case):
    def test_long_recordings_are_cut_without_losing_anything(self):
        path = Path(self.tmp.name) / "long.webm"
        capture(path, seconds=20, video=False, gap=7)
        with mock.patch.multiple(listen, BLOCK=4, REACH=2):
            blocks = list(listen.sound(path, True))
        self.assertGreater(len(blocks), 3)
        at = 0
        for start, samples in blocks:
            self.assertAlmostEqual(start, at, places=3)
            at += samples.shape[1] / listen.RATE
        self.assertAlmostEqual(at, 27, delta=0.2)  # 20 s of sound and a 7 s gap

    def test_cuts_fall_in_quiet_places(self):
        block = np.random.default_rng(1).normal(0, 0.2, (2, listen.RATE * 60)).astype(np.float32)
        block[:, listen.RATE * 40:listen.RATE * 41] = 0
        self.assertAlmostEqual(listen.quiet_place(block) / listen.RATE, 40.5, delta=0.5)


FAKE = """
import json, sys, time
from pathlib import Path
def my_turn():
    print(json.dumps({"ready": True}), flush=True)
    if not sys.stdin.readline(): sys.exit(1)
folder = Path(sys.argv[1])
for i in range(%d):
    my_turn()
    print(json.dumps({"progress": i / 100}), flush=True)
    time.sleep(0.02)
line = {"who": "you", "start": 3.5, "end": 5, "text": "Ship it on Tuesday, in " + sys.argv[3]}
(folder / "transcript.json").write_text(json.dumps({"language": "en", "lines": [line]}))
(folder / "transcript.txt").write_text(line["text"])
print(json.dumps({"result": {"count": 1, "language": "en", "on": "nothing"}}), flush=True)
"""


class Queue(Case):
    """The real queue with a stand-in for the speech model."""

    def setUp(self):
        super().setUp()
        self.steps = 5
        self.started = []
        (Path(self.tmp.name) / "models" / "small").mkdir(parents=True)
        (Path(self.tmp.name) / "models" / "small" / "model.bin").write_bytes(b"x")
        (Path(self.tmp.name) / "settings.json").write_text('{"model": "small"}')

        def start(module, *args, log, answers):
            p = subprocess.Popen([sys.executable, "-c", FAKE % self.steps, *map(str, args)], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.started.append(p)
            self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stdout.close()))
            return p
        for patch in (mock.patch.object(transcripts, "start", start), mock.patch.object(Transcripts, "installed", staticmethod(lambda: True))):
            patch.start()
            self.addCleanup(patch.stop)
        self.jobs = Jobs(self.store)

    def make(self):
        self.t = Transcripts(self.store, self.jobs, self.tmp.name)
        return self.t

    def ready(self, **fields):
        rid, folder = self.new(**fields)
        self.store.update(rid, status="ready", duration=5)
        return rid, folder

    def until(self, check, seconds=15):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end, "took too long")
            time.sleep(0.005)

    def state(self, rid):
        return self.store.get(rid).get("transcript")

    def test_a_saved_recording_is_transcribed_and_can_be_searched(self):
        t, (rid, _), (other, _) = self.make(), self.ready(), self.ready()
        t.saved(rid)
        self.until(lambda: self.state(rid) == "ready" and not t.steps)
        self.assertEqual(self.store.get(rid)["transcript_language"], "en")
        self.assertEqual(t.search("TUESDAY"), {rid: {"start": 3.5, "text": "Ship it on Tuesday, in auto"}})
        self.assertEqual(t.search("wednesday"), {})
        self.assertIsNone(self.state(other))

    def test_nothing_happens_by_itself_without_the_model_or_when_turned_off(self):
        t, (rid, _) = self.make(), self.ready()
        t.choose({"model": "turbo"})  # not downloaded
        t.saved(rid)
        t.choose({"model": "small", "transcribe": False})
        t.saved(rid)
        self.assertIsNone(self.state(rid))
        self.assertFalse(Transcripts(self.store, self.jobs, self.tmp.name).settings()["transcribe"])  # remembered

    def test_recording_always_goes_first(self):
        t, (rid, _), (live, _) = self.make(), self.ready(), self.new()
        t.add(rid)
        self.until(lambda: t.steps[rid]["step"] == "waiting")
        time.sleep(0.7)
        self.assertEqual(self.started, [])  # not even loaded while something records
        self.steps = 60
        self.store.update(live, status="ready")
        self.until(lambda: self.started and t.steps[rid]["progress"] > 0.05)
        self.store.update(live, status="recording")  # another one starts halfway
        time.sleep(0.2)
        before = t.steps[rid]["progress"]
        time.sleep(0.7)
        self.assertEqual(t.steps[rid]["progress"], before)
        self.assertEqual(t.steps[rid]["step"], "waiting")
        self.store.update(live, status="ready")
        self.until(lambda: self.state(rid) == "ready")

    def test_stopping_keeps_the_earlier_transcript(self):
        t, (rid, _) = self.make(), self.ready()
        t.add(rid)
        self.until(lambda: self.state(rid) == "ready" and not t.steps)
        self.steps = 1000
        t.add(rid, language="hi")
        self.until(lambda: t.steps.get(rid, {}).get("progress", 0) > 0.01)
        t.stop(rid)
        self.until(lambda: not t.steps)
        self.assertEqual(self.state(rid), "ready")
        self.assertEqual(t.search("tuesday")[rid]["text"], "Ship it on Tuesday, in auto")
        self.assertIsNotNone(self.started[-1].poll())

    def test_deleting_while_it_works_removes_everything(self):
        self.steps = 1000
        t, (rid, folder) = self.make(), self.ready()
        t.add(rid)
        self.until(lambda: t.steps[rid]["progress"] > 0.01)
        self.store.update(rid, status="deleted")
        t.stop(rid)
        self.until(lambda: not t.steps)
        self.store.purge()
        self.assertFalse(folder.exists())

    def test_a_recording_that_grows_is_heard_again(self):
        t, (rid, _) = self.make(), self.ready()
        self.steps = 1000
        t.add(rid)
        self.until(lambda: t.steps[rid]["progress"] > 0.01)
        self.store.update(rid, status="saving")  # the tab came back with more
        t.stop(rid)
        self.steps = 3
        self.store.update(rid, status="ready")
        t.saved(rid)
        self.until(lambda: self.state(rid) == "ready" and not t.steps)
        self.assertEqual(len(self.started), 2)

    def test_a_restart_carries_on(self):
        rid, _ = self.ready()
        self.store.update(rid, transcript="wanted", transcript_with={"model": "small", "language": "fr"})
        self.make()
        self.until(lambda: self.state(rid) == "ready")
        self.assertIn("in fr", self.t.search("tuesday")[rid]["text"])


class GettingTheModel(Queue):
    FILE = bytes(range(256)) * 20000

    def setUp(self):
        super().setUp()
        test = self
        self.asked, self.serve = [], self.FILE

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                begin = int(self.headers["Range"][6:-1])
                test.asked.append(begin)
                self.send_response(206)
                self.send_header("Content-Length", str(len(test.serve) - begin))
                self.end_headers()
                # The first connection breaks halfway.
                self.wfile.write(test.serve[begin:len(test.serve) // 2 if len(test.asked) == 1 else None])

            def log_message(self, *args):
                pass
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (web.shutdown(), web.server_close()))
        spec = {"name": "Test", "about": "", "from": "x", "files": {"model.bin": (len(self.FILE), hashlib.sha256(self.FILE).hexdigest())}}
        for patch in (mock.patch.object(transcripts, "SOURCE", f"http://127.0.0.1:{web.server_port}"), mock.patch.dict(transcripts.MODELS, turbo=spec),
                      mock.patch.object(transcripts.time, "sleep", lambda s, real=time.sleep: real(min(s, 0.02)))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_broken_download_continues_where_it_stopped(self):
        t, (rid, _) = self.make(), self.ready()
        t.add(rid, model="turbo")
        self.until(lambda: self.state(rid) == "ready")
        self.assertEqual((Path(self.tmp.name) / "models" / "turbo" / "model.bin").read_bytes(), self.FILE)
        self.assertEqual(self.asked[0], 0)
        self.assertGreater(self.asked[1], 0)

    def test_a_file_that_is_not_the_expected_one_is_never_used(self):
        self.serve = self.FILE[:-1] + b"!"
        t, (rid, _) = self.make(), self.ready()
        t.add(rid, model="turbo")
        self.until(lambda: self.state(rid) == "failed")
        self.assertIn("couldn’t be downloaded", self.store.get(rid)["transcript_error"])
        self.assertFalse(t.here("turbo"))
        self.assertEqual(self.started, [])


# The tests it inherits are about the queue, and have run above.
for name in [n for n in dir(Queue) if n.startswith("test_")]:
    setattr(GettingTheModel, name, None)


class Limits(Case):
    def test_a_container_uses_only_the_cores_it_was_given(self):
        root = Path(self.tmp.name)
        with mock.patch.object(transcripts.os, "cpu_count", lambda: 32), mock.patch.object(transcripts.os, "sched_getaffinity", lambda _: range(32), create=True):
            self.assertEqual(transcripts.cores(root), 32)
            (root / "cpu").mkdir()
            (root / "cpu" / "cpu.cfs_quota_us").write_text("100000\n")
            (root / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
            self.assertEqual(transcripts.cores(root), 1)
            (root / "cpu" / "cpu.cfs_quota_us").write_text("-1\n")
            self.assertEqual(transcripts.cores(root), 32)
            (root / "cpu.max").write_text("250000 100000\n")
            self.assertEqual(transcripts.cores(root), 2)
            (root / "cpu.max").write_text("max 100000\n")
            self.assertEqual(transcripts.cores(root), 32)

    def test_a_server_starts_with_the_light_model(self):
        with mock.patch.object(transcripts, "cores", lambda: 32):
            self.assertEqual(Transcripts(self.store, Jobs(self.store), self.tmp.name, hosted=True).settings()["model"], "small")
            self.assertEqual(Transcripts(self.store, Jobs(self.store), self.tmp.name).settings()["model"], "turbo")


class Asking(Case):
    def setUp(self):
        super().setUp()
        self.app = server.create_app(self.tmp.name)

    def call(self, method, path, body=None):
        status, _, reply = ask(self.app, method, path, json.dumps(body).encode(), host="localhost")
        return status, json.loads(reply) if reply else None

    def test_choices_are_checked(self):
        self.assertEqual(self.call("PATCH", "/api/settings", {"language": "hi", "model": "small"})[1]["language"], "hi")
        self.assertEqual(self.call("PATCH", "/api/settings", {"model": "../../etc"})[0], 400)
        self.assertEqual(self.call("PATCH", "/api/settings", {"language": "--help"})[0], 400)
        self.assertEqual(self.call("GET", "/api/settings")[1]["model"], "small")

    def test_only_finished_recordings_can_be_transcribed(self):
        rid = server.store.create()["id"]
        self.assertEqual(self.call("POST", f"/api/recordings/{rid}/transcript", {})[0], 409)
        self.assertEqual(self.call("GET", f"/api/recordings/{rid}/transcript")[0], 404)
        server.store.update(rid, status="ready")
        self.assertEqual(self.call("POST", f"/api/recordings/{rid}/transcript", {"model": "nope"})[0], 400)
        self.assertEqual(self.call("POST", "/api/recordings/nope/transcript", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
