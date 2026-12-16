"""Turn the speech in a recording into text. Runs as its own process:

    python -m minutes.listen <recording folder> <model folder> <language, or auto>

The two sides of a call are stored apart, so each is heard on its own and who said
what is known, not guessed. Works in blocks of a few minutes, so a long meeting needs
no more memory than a short one.

Between steps it prints {"ready": true} and waits for a line on stdin. The server
answers once nothing is being recorded, so listening never gets in the way of that.
"""
import ctypes
import json
import re
import subprocess
import sys
from pathlib import Path

import av
import numpy as np

from .media import Progress, decode, first, open_media, packets, say
from .transcripts import cores

RATE = 16000
BLOCK = 300  # seconds heard at a time
REACH = 30  # how far past that to look for a quiet place to cut
FILLER = re.compile(r"\s*\b(nan){2,}\b")  # the Hinglish model learned this from empty labels
ENDS = (".", "?", "!", "…", "।", "。", "？", "！")


def my_turn():
    say(ready=True)
    if not sys.stdin.readline():
        sys.exit(1)  # the server is gone


# ------------------------------------------------------------------ sound
def sound(path, split):
    """(start in seconds, samples) for each block, one row of samples per side.

    Gaps in the source become silence, as in the saved recording, so times match it.
    """
    to_rate = av.AudioResampler(format="fltp", layout="stereo" if split else "mono", rate=RATE)
    held, start, n, full = [], 0, 0, (BLOCK + REACH) * RATE
    silence = np.zeros((2 if split else 1, RATE), np.float32)

    def pieces():
        with open_media(path) as src:
            for p in packets(src, first(src, "audio")):
                for frame in decode(p):
                    at = None if frame.time is None else int(frame.time * RATE)
                    for f in to_rate.resample(frame):
                        if at is not None:
                            gap = at - (start + n)
                            for _ in range(gap // RATE if gap > RATE // 10 else 0):
                                yield silence
                            if gap > RATE // 10:
                                yield silence[:, :gap % RATE]
                            at = None
                        yield f.to_ndarray()

    for data in pieces():
        held.append(data)
        n += data.shape[1]
        if n >= full:
            block = np.concatenate(held, axis=1)
            cut = quiet_place(block)
            yield start / RATE, block[:, :cut]
            held, start, n = [block[:, cut:]], start + cut, block.shape[1] - cut
    if n:
        yield start / RATE, np.concatenate(held, axis=1)


def quiet_place(block):
    """Where to cut a block: the middle of the quietest half second near its end."""
    step = RATE // 2
    tail = np.abs(block[:, -REACH * RATE:]).max(axis=0)
    loud = tail[:len(tail) // step * step].reshape(-1, step).max(axis=1)
    return block.shape[1] - len(tail) + int(np.argmin(loud)) * step + step // 2


# ------------------------------------------------------------------ the model
def graphics_card():
    """Whether an NVIDIA card can take the model: its library is there, and memory nobody else is using."""
    win = sys.platform == "win32"
    name = "cublas64_12.dll" if win else "libcublas.so.12"
    places = [str(p) for p in Path(av.__file__).parent.parent.glob(f"nvidia/cublas/*/{name}")]
    try:
        free = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True,
                              text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW if win else 0).stdout
        if int(free.split()[0]) < 3000:
            return False
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False
    for place in [*places, name]:
        try:
            ctypes.CDLL(place, **({} if win else {"mode": ctypes.RTLD_GLOBAL}))
            return True
        except OSError:
            pass
    return False


def load(folder):
    from faster_whisper import WhisperModel
    if graphics_card():
        try:
            return WhisperModel(str(folder), device="cuda", compute_type="int8_float16"), "graphics card"
        except (RuntimeError, ValueError) as e:
            print(f"not using the graphics card: {e}", file=sys.stderr)
    n = cores()
    threads = n if n <= 2 else min(8, n // 2)
    return WhisperModel(str(folder), device="cpu", compute_type="int8", cpu_threads=threads), f"{threads} processor threads"


def language_of(model, block, known):
    """Detect the language, but don't let a few odd words change it halfway."""
    code, sure, _ = model.detect_language(block.sum(axis=0), vad_filter=True, language_detection_segments=2)
    return known if known and sure < 0.8 else code


def hear(model, samples, language, at, **more):
    """[start, end, text] for every word, in seconds from the start of the recording."""
    segments, _ = model.transcribe(
        samples, language=language, beam_size=1 if cores() <= 2 else 5, temperature=(0.0, 0.4, 0.8),
        condition_on_previous_text=False, word_timestamps=True, **more)
    words = []
    for s in segments:
        # Noise can come out as made-up or endlessly repeated text.
        if not (s.no_speech_prob > 0.6 and s.avg_logprob < -0.7) and s.compression_ratio < 2.8:
            words += [[at + w.start, at + w.end, w.word] for w in s.words or []]
        my_turn()
    return words


def words_in(model, samples, language, at, detect):
    if np.abs(samples).max(initial=0) < 0.002:
        return []
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    pauses = {"min_silence_duration_ms": 400, "speech_pad_ms": 200}
    words = hear(model, samples, language, at, vad_filter=True, vad_parameters=pauses)
    # The model sometimes skips a stretch, such as one sentence in another language. Listen to those again by themselves.
    missed = []
    for s in get_speech_timestamps(samples, VadOptions(**pauses)):
        start, end = s["start"] / RATE, s["end"] / RATE
        covered = sum(max(0, min(end, b - at) - max(start, a - at)) for a, b, _ in words)
        if end - start > 1.2 and covered < 0.2 * (end - start):
            missed.append((end - start, start, end))
    for _, start, end in sorted(missed, reverse=True)[:8]:
        words += hear(model, samples[int(start * RATE):int(end * RATE)], None if detect else language, at + start)
    return sorted(trimmed(w, samples, at) for w in words)


def trimmed(word, samples, at):
    """A word next to a pause with faint sound in it can seem seconds long. Keep the end it was said at, so the pause shows."""
    start, end, text = word
    if end - start < 1:
        return word
    step, early = RATE // 10, 3  # the model can place a word this many steps too soon
    part = np.abs(samples[int((start - at) * RATE):int((end - at) * RATE) + early * step])
    level = part[:len(part) // step * step].reshape(-1, step).max(axis=1)
    if level.min() > level.max() * 0.2:
        return word  # really that long
    return [start, start + 0.6, text] if level[:5].max() > 0.4 * level[-5 - early:].max() else [end - 0.6, end, text]


# ------------------------------------------------------------------ words into lines
def phrases(words):
    """Split at pauses and at the ends of sentences."""
    out = []
    for start, end, text in words:
        last = out[-1] if out else None
        if last and start - last["end"] < 0.8 and not last["text"].endswith(ENDS):
            last["end"], last["text"] = max(end, last["end"]), last["text"] + text
            last["words"].append([start, end, text])
        else:
            out.append({"start": start, "end": end, "text": text, "words": [[start, end, text]]})
    for p in out:
        p["text"] = FILLER.sub("", p["text"])
    return [p for p in out if p["text"].strip()]


def bare(text):
    return "".join(c for c in text.casefold() if c.isalnum())


def without_echo(mine, theirs):
    """Without headphones, your microphone also picks up the other side. Drop what it only overheard:
    phrases mostly made of words the other side says at the same moment."""
    said = {}
    for start, _, text in theirs:
        said.setdefault(bare(text), []).append(start)
    kept = []
    for p in phrases(mine):
        words = [w for w in p["words"] if bare(w[2])]
        echoed = sum(any(abs(start - w[0]) < 0.6 for start in said.get(bare(w[2]), ())) for w in words)
        if echoed < 0.6 * len(words):
            kept.append(p)
    return kept


def lines(sides):
    """Phrases from each side, in the order they were said, joined while the same person keeps talking."""
    out = []
    for who, p in sorted(((who, p) for who, ps in sides for p in ps), key=lambda x: x[1]["start"]):
        last = out[-1] if out else None
        if last and last["who"] == who and p["start"] - last["end"] < 2 and len(last["text"]) < 300:
            last["end"], last["text"] = p["end"], f"{last['text']} {p['text'].strip()}"
        else:
            out.append({"who": who, "start": p["start"], "end": p["end"], "text": p["text"].strip()})
    return [{**line, "start": round(line["start"], 2), "end": round(line["end"], 2)} for line in out]


def clock(s):
    s = int(s)
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


def as_text(found, other):
    names = {"you": "You: ", "them": f"{other}: ", None: ""}
    return "\n\n".join(f"[{clock(x['start'])}] {names[x['who']]}{x['text']}" for x in found) + "\n"


def listen(folder, model_folder, language):
    meta = json.loads((folder / "meta.json").read_text("utf-8"))
    split = meta["split"] and (folder / "tracks.webm").exists()
    progress = Progress(meta["duration"])
    model, on = load(model_folder)
    my_turn()
    heard, spoken = [[], []], None if language == "auto" else language
    for at, block in sound(folder / ("tracks.webm" if split else meta["media"]), split):
        if np.abs(block).max(initial=0) >= 0.002:
            if language == "auto":
                spoken = language_of(model, block, spoken)
                my_turn()
            for words, samples in zip(heard, block):
                words += words_in(model, samples, spoken, at, language == "auto")
        progress.at(at + block.shape[1] / RATE)
    mine, theirs = heard
    found = lines([("you", without_echo(mine, theirs)), ("them", phrases(theirs))] if split else [(None, phrases(mine))])
    result = {"language": spoken, "lines": found}
    for name, text in (("transcript.json", json.dumps(result, ensure_ascii=False)),
                       ("transcript.txt", as_text(found, "Other side" if meta["kind"] == "call" else "Computer"))):
        tmp = folder / (name + ".tmp")
        tmp.write_text(text, "utf-8")
        tmp.replace(folder / name)
    return {"count": len(found), "language": spoken, "on": on}


if __name__ == "__main__":
    av.logging.set_level(av.logging.PANIC)
    try:
        say(result=listen(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]))
    except MemoryError:
        say(error="There wasn’t enough memory. A lighter speech model needs less.")
        sys.exit(1)
