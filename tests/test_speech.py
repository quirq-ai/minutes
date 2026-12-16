"""The whole way from a recorded call to its transcript, with the real speech model and a voice from the operating system.

Downloads the light model (about 0.5 GB) into the folder MINUTES_MODELS points to, so it only runs when asked:

    MINUTES_SPEECH=1 python -m unittest tests.test_speech
"""
import json
import os
import subprocess
import sys
import time
import unittest
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

from minutes import server
from tests.test_minutes import Case, ask

MINE = "Good morning. Can we send the new version to the customers on Tuesday?"
THEIRS = "Yes, we can. The payment page is ready, and Monday is a holiday."


def spoken(text, path):
    if sys.platform == "darwin":
        path = path.with_suffix(".aiff")
        subprocess.run(["say", "-o", str(path), text], check=True)
    elif sys.platform == "win32":
        script = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                  f"$s.SetOutputToWaveFile('{path}'); $s.Speak('{text}'); $s.Dispose()")
        subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True)
    else:
        subprocess.run(["espeak-ng", "-s", "140", "-w", str(path), text], check=True)
    to_rate = av.AudioResampler(format="fltp", layout="mono", rate=48000)
    with av.open(str(path)) as c:
        return np.concatenate([x.to_ndarray()[0] for f in c.decode(audio=0) for x in to_rate.resample(f)])


@unittest.skipUnless(os.environ.get("MINUTES_SPEECH"), "set MINUTES_SPEECH=1 to try the real speech model")
class Speech(Case):
    def test_a_call_becomes_a_transcript(self):
        tmp = Path(self.tmp.name)
        mine, theirs = spoken(MINE, tmp / "mine.wav"), spoken(THEIRS, tmp / "theirs.wav")
        x = np.zeros((2, len(mine) + len(theirs) + 48000 * 2), np.float32)
        x[0, 24000:24000 + len(mine)] = mine
        x[1, 48000 + len(mine):48000 + len(mine) + len(theirs)] = theirs
        with av.open(str(tmp / "call.webm"), "w", format="webm") as out:
            a = out.add_stream("libopus", rate=48000)
            a.codec_context.layout = "stereo"
            for i in range(0, x.shape[1], 4800):
                f = av.AudioFrame.from_ndarray(np.ascontiguousarray(x[:, i:i + 4800]), format="fltp", layout="stereo")
                f.rate, f.pts, f.time_base = 48000, i, Fraction(1, 48000)
                out.mux(a.encode(f))
            out.mux(a.encode(None))

        app = server.create_app(self.tmp.name)

        def call(method, path, body=None):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            status, _, reply = ask(app, method, path, raw, host="localhost")
            self.assertLess(status, 300, reply)
            return json.loads(reply)
        call("PATCH", "/api/settings", {"model": "small"})
        at = "/api/recordings/" + call("POST", "/api/recordings", {"kind": "call", "split": True, "mime": "audio/webm"})["id"]
        call("PUT", at + "/chunk?offset=0", (tmp / "call.webm").read_bytes())
        call("POST", at + "/finish", {"duration": x.shape[1] / 48000})
        began = time.monotonic()
        while call("GET", at)["status"] != "ready":
            self.assertLess(time.monotonic() - began, 60, "saving took too long")
            time.sleep(0.1)
        if not call("GET", at).get("transcript"):  # by itself only if the model was already there
            call("POST", at + "/transcript", {})
        while (m := call("GET", at)).get("transcript") == "wanted":
            self.assertLess(time.monotonic() - began, 900, "transcribing took too long")
            time.sleep(0.5)
        log = server.store.folder(m["id"]) / "log.txt"
        self.assertEqual(m["transcript"], "ready", (m.get("transcript_error"), log.read_text("utf-8")))
        found = call("GET", at + "/transcript")
        said = {who: " ".join(x["text"] for x in found["lines"] if x["who"] == who).lower() for who in ("you", "them")}
        print(json.dumps(found, indent=1))
        self.assertEqual(found["language"], "en")
        for who, expected in (("you", ("version", "customers", "tuesday")), ("them", ("payment", "ready", "holiday"))):
            for word in expected:
                self.assertIn(word, said[who])
        self.assertEqual([x["who"] for x in found["lines"]][0], "you")


if __name__ == "__main__":
    unittest.main()
