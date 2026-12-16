"""Turn raw captures into finished files. Runs as its own process:

    python -m minutes.media save     <recording folder>
    python -m minutes.media share    <recording folder>
    python -m minutes.media compress <recording folder>

A damaged file can then never take the recorder down with it. Progress and the
result are printed as JSON lines.
"""
import errno
import json
import os
import sys
import time
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

from .work import cores

RATE = 48000
BUCKET = RATE // 20  # one waveform peak per 50 ms
CLOCK = Fraction(1, 90000)  # for pictures
# Files that hold sound or pictures themselves. FFmpeg also reads playlists, which name other files to
# open, and those have no business among recordings that strangers add to a server.
FORMATS = ("matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,asf,flv,mpeg,mpegts,mp3,wav,w64,ogg,flac,aac,ac3,eac3,aiff,caf,amr,wv,au")
LARGEST = 8192 * 4320  # pixels in one picture
PLAYABLE_FILES = {".mp4", ".m4v", ".mov", ".webm", ".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac"}
PLAYABLE_VIDEO = {"h264", "vp8", "vp9", "av1"}
PLAYABLE_AUDIO = {"aac", "mp3", "opus", "vorbis", "flac", "pcm_s16le", "pcm_s24le", "pcm_f32le"}


WORTH = 0.8  # compressing has to bring a recording down to this, or it's left as it is
ALREADY_SMALL = "This recording is already small. Compressing it wouldn’t save much, so it was left as it is."


def say(**msg):
    print(json.dumps(msg), flush=True)


def my_turn():
    """Wait until the server says to go on."""
    say(ready=True)
    if not sys.stdin.readline():
        sys.exit(1)  # the server is gone


def open_media(path):
    source = av.open(str(path), options={"format_whitelist": FORMATS, "protocol_whitelist": "file"})
    for v in source.streams.video:
        if v.codec_context.width * v.codec_context.height > LARGEST:
            source.close()
            raise ValueError("The picture in this video is too large.")
    return source


class Progress:
    def __init__(self, total):
        self.total, self.last = total or 0, 0

    def at(self, seconds):
        if self.total and seconds / self.total - self.last >= 0.02:
            self.last = min(seconds / self.total, 0.99)
            say(progress=round(self.last, 2))


class Squeeze(Progress):
    """Progress of compressing. Every few seconds it also asks whether to go on, and sees if there's still a point."""

    def __init__(self, seconds, file, most):
        super().__init__(seconds * 1.25)  # reading the result back takes about a quarter as long
        self.file, self.most, self.asked = file, most, 0

    def at(self, seconds):
        super().at(seconds)
        if time.monotonic() - self.asked > 2:
            if self.file.exists() and self.file.stat().st_size > self.most:
                raise ValueError(ALREADY_SMALL)
            my_turn()
            self.asked = time.monotonic()


class Audio:
    """Decoded audio in, continuous timeline out: waveform peaks plus a mono mix, or both sides with mix=False.

    Gaps in the source (a paused stream, a laptop that slept) become silence so
    sound stays lined up with the picture and with timestamps in the notes.
    """

    def __init__(self, split, encoder=None, out=None, mix=True):
        self.ch, self.mix = 2 if split else 1, mix
        self.encoder, self.out = encoder, out
        self.resampler = av.AudioResampler(format="fltp", layout="stereo" if split else "mono", rate=RATE)
        self.written = 0
        self.pending, self.pending_n = [], 0
        self.rest = np.zeros((self.ch, 0), np.float32)
        self.peaks = []

    def add(self, frame):
        at = None if frame.time is None else int(frame.time * RATE)
        for f in self.resampler.resample(frame):
            data = f.to_ndarray()
            if at is not None:
                gap = at - (self.written + self.pending_n)
                while gap > RATE // 10:
                    n = min(gap, RATE)
                    self._push(np.zeros((self.ch, n), np.float32))
                    gap -= n
                at = None
            self._push(data)

    def _push(self, data):
        self.pending.append(data)
        self.pending_n += data.shape[1]
        if self.pending_n >= RATE:
            self._flush()

    def _flush(self):
        if not self.pending_n:
            return
        data = np.concatenate(self.pending, axis=1)
        self.pending, self.pending_n = [], 0
        whole = np.concatenate([self.rest, data], axis=1)
        n = whole.shape[1] // BUCKET
        if n:
            self.peaks.append(np.abs(whole[:, :n * BUCKET]).reshape(self.ch, n, BUCKET).max(axis=2))
        self.rest = whole[:, n * BUCKET:]
        if self.encoder:
            heard = np.ascontiguousarray(np.clip(data.sum(axis=0, keepdims=True) if self.mix else data, -1, 1))
            frame = av.AudioFrame.from_ndarray(heard, format="fltp", layout="mono" if len(heard) == 1 else "stereo")
            frame.rate, frame.pts, frame.time_base = RATE, self.written, Fraction(1, RATE)
            self.out.mux(self.encoder.encode(frame))
        self.written += data.shape[1]

    def finish(self):
        self._flush()
        if self.encoder:
            self.out.mux(self.encoder.encode(None))
        return self.written / RATE

    def waveform(self, points):
        if not self.peaks:
            return []
        p = np.concatenate(self.peaks, axis=1)
        edges = np.linspace(0, p.shape[1], min(points, p.shape[1]) + 1).astype(int)[:-1]
        return np.round(np.maximum.reduceat(p, edges, axis=1).astype(float), 3).tolist()


def first(container, kind):
    return next((s for s in getattr(container.streams, kind)), None)


def codec(stream):
    """The format's own name: decoders go by others, such as mp3float or libdav1d."""
    return stream.codec_context.codec.canonical_name


def real_video(container):
    """The video stream, ignoring cover art inside music files."""
    v = first(container, "video")
    return None if v is None or codec(v) in ("mjpeg", "png", "bmp", "gif") else v


def packets(container, *streams):
    """Packets until the end, or until the point where a cut-off file stops making sense."""
    try:
        yield from container.demux([s for s in streams if s is not None])
    except av.FFmpegError as e:
        print(f"stopped reading early: {e}", file=sys.stderr)


def decode(packet):
    try:
        return packet.decode()
    except av.FFmpegError:
        return []


def add_audio_encoder(out, name, bit_rate=96000, layout="mono"):
    s = out.add_stream(name, rate=RATE)
    s.codec_context.layout = layout
    s.codec_context.bit_rate = bit_rate
    return s


def finish_capture(folder, meta):
    """Raw browser capture -> a seekable file with a real duration."""
    raw = folder / meta["raw"]
    progress = Progress(meta.get("duration"))
    with open_media(raw) as src:
        v, a = real_video(src), first(src, "audio")
        if v is None and a is None:
            raise ValueError("Nothing was recorded.")
        if v is None:
            name, sound = "media.m4a", "aac"
        elif codec(v) in ("vp8", "vp9", "av1"):
            name, sound = "media.webm", "libopus"
        else:
            name, sound = "media.mp4", "aac"
        fast = {} if name.endswith("webm") else {"movflags": "+faststart"}
        out = av.open(str(folder / name), "w", format="webm" if name.endswith("webm") else "mp4", options=fast)
        tracks = av.open(str(folder / "tracks.webm"), "w", format="webm") if meta["split"] and a else None
        out_v = out.add_stream_from_template(v) if v else None
        audio = Audio(meta["split"], add_audio_encoder(out, sound), out) if a else None
        out_t = tracks.add_stream_from_template(a) if tracks else None
        end, last_dts = 0.0, None
        for p in packets(src, v, a):
            if p.dts is None:
                continue
            at = float(p.pts * p.time_base)
            progress.at(at)
            if v is not None and p.stream.index == v.index:
                if last_dts is not None and p.dts <= last_dts:
                    continue
                last_dts, end = p.dts, max(end, at)
                p.stream = out_v
                out.mux(p)
            else:
                for frame in decode(p):
                    audio.add(frame)
                if tracks:
                    p.stream = out_t
                    tracks.mux(p)
        if audio:
            end = max(end, audio.finish())
        out.close()
        if tracks:
            tracks.close()
        size = {"width": v.codec_context.width, "height": v.codec_context.height} if v else {}
    if end <= 0:
        raise ValueError("Nothing was recorded.")
    return {"media": name, "play": name, "duration": end, "video": v is not None, **size}, audio


def finish_import(folder, meta):
    """Keep the imported file as it is; convert a copy only if browsers can't play it."""
    raw = folder / meta["raw"]
    name = "media" + raw.suffix
    with open_media(raw) as src:
        v, a = real_video(src), first(src, "audio")
        if v is None and a is None:
            raise ValueError("No audio or video found in this file.")
        length = float(src.duration / av.time_base) if src.duration else 0
        playable = (raw.suffix in PLAYABLE_FILES
                    and (v is None or codec(v) in PLAYABLE_VIDEO)
                    and (a is None or codec(a) in PLAYABLE_AUDIO))
        progress = Progress(length * (1 if playable else 2))
        audio = Audio(False) if a else None
        if a:
            for p in packets(src, a):
                for frame in decode(p):
                    audio.add(frame)
                    progress.at(frame.time or 0)
            length = max(length, audio.finish())
        size = {"width": v.codec_context.width, "height": v.codec_context.height} if v else {}
    play = name
    if not playable:
        play = "play.mp4" if v else "play.m4a"
        convert(raw, folder / play, progress, length)
    raw.replace(folder / name)
    return {"media": name, "play": play, "duration": length, "video": v is not None, **size}, audio


def look(source):
    """The first picture: its shape, its colours and which way up it goes."""
    with open_media(source) as src:
        v = real_video(src)
        return next((f for p in packets(src, v) for f in decode(p)), None) if v else None


def fitting(frame, turn, w, h, pixels):
    """Steps that bring pictures of this frame's shape to the size and format wanted."""
    graph = av.filter.Graph()
    across, down = (frame.height, frame.width) if len(turn) == 1 else (frame.width, frame.height)
    # A window with an odd size loses its last row or column. Scaling it by one would blur all of it.
    fit = [("crop", f"{w}:{h}:0:0")] if (across // 2 * 2, down // 2 * 2) == (w, h) else [
        ("scale", f"{w}:{h}:force_original_aspect_ratio=decrease"), ("pad", f"{w}:{h}:(ow-iw)/2:(oh-ih)/2")]
    nodes = [graph.add_buffer(width=frame.width, height=frame.height, format=frame.format.name, time_base=CLOCK),
             *(graph.add("transpose", t) if "clock" in t else graph.add(t) for t in turn), *(graph.add(*f) for f in fit),
             graph.add("setsar", "1"), graph.add("format", pixels), graph.add("buffersink")]
    graph.link_nodes(*nodes).configure()

    def through(picture):
        graph.push(picture)
        return graph.pull()
    return through


def convert(source, target, progress=None, offset=0.0, small=None, voice=48000):
    """Any audio or video -> H.264/AAC that opens everywhere, or with small=<how small> AV1/Opus that takes little space.

    Returns how many pictures it wrote, and where the last picture and the sound end.
    """
    tmp = target.with_name("converting-" + target.name)
    shot = look(source)
    with open_media(source) as src, \
            av.open(str(tmp), "w", format="webm" if small else "mp4", options={} if small else {"movflags": "+faststart"}) as out:
        v, a = real_video(src), first(src, "audio")
        if v:
            if shot is None:
                raise ValueError("No picture could be read from this video.")
            v.codec_context.thread_type = "AUTO"
            turn = {90: ("cclock",), -90: ("clock",), 180: ("hflip", "vflip"), -180: ("hflip", "vflip")}.get(shot.rotation, ())
            across, down = (shot.height, shot.width) if len(turn) == 1 else (shot.width, shot.height)
            scale = min(1, (2560 if small else 1920) / max(across, down))
            w, h = (max(64 if small else 2, int(n * scale) // 2 * 2) for n in (across, down))
            if small:
                # Uses as many threads as there are cores to spare. Left to itself it takes over a gigabyte of memory.
                options = {"preset": "8", "crf": str(small), "g": "240", "svtav1-params": f"lp={min(6, max(1, cores() // 2))}"}
            else:
                options = {"preset": "veryfast", "crf": "25"}
            deep = small and shot.format.components[0].bits > 8  # HDR from phones
            pixels = "yuv420p10le" if deep else "yuv420p"
            out_v = out.add_stream("libsvtav1" if small else "libx264", rate=30, options=options)
            enc = out_v.codec_context
            enc.width, enc.height, enc.pix_fmt, enc.time_base = w, h, pixels, CLOCK
            shot = fitting(shot, turn, w, h, pixels)(shot)  # what its colours mean has to be written down, or they shift
            enc.color_range, enc.colorspace, enc.color_primaries, enc.color_trc = shot.color_range, shot.colorspace, shot.color_primaries, shot.color_trc
        audio = None
        if a:
            both = bool(small) and a.codec_context.layout.nb_channels > 1
            audio = Audio(both, add_audio_encoder(out, "libopus", voice * (1 + both), "stereo" if both else "mono") if small
                          else add_audio_encoder(out, "aac", 128000), out, mix=False)
        fit, shape, last, pictures = None, None, -1, 0
        for p in packets(src, v, a):
            for frame in decode(p):
                if progress and frame.time is not None:
                    progress.at(offset + frame.time)
                if a is not None and p.stream.index == a.index:
                    audio.add(frame)
                    continue
                pts = int((frame.time or 0) / CLOCK)
                if pts <= last:
                    continue
                last = pts
                if shape != (frame.width, frame.height, frame.format.name):  # shared window was resized
                    shape = (frame.width, frame.height, frame.format.name)
                    fit = fitting(frame, turn, w, h, pixels)
                frame.pts, frame.time_base = pts, CLOCK
                ready = fit(frame)
                ready.pts, ready.time_base, ready.pict_type = pts, CLOCK, 0
                out.mux(out_v.encode(ready))
                pictures += 1
        if v:
            out.mux(out_v.encode(None))
        heard = audio.finish() if audio else 0
    tmp.replace(target)
    return pictures, max(0, float(last * CLOCK)), heard


def read_back(path, pictures, seen, heard, progress=None, offset=0.0):
    """Go through a finished file from start to end. What it replaces is only thrown away if nothing is missing."""
    found, ends = 0, {"video": 0.0, "audio": 0.0}
    with open_media(path) as src:
        v = first(src, "video")
        if v:
            v.codec_context.thread_type = "AUTO"
        for p in src.demux():
            for frame in p.decode():
                ends[p.stream.type] = max(ends[p.stream.type], frame.time or 0)
                found += p.stream.type == "video"
                if progress:
                    progress.at(offset + frame.time / 4)
    if found != pictures or abs(ends["video"] - seen) > 0.5 or abs(ends["audio"] - heard) > 0.5:
        raise RuntimeError(f"{path.name}: {found} of {pictures} pictures, ends at {ends}, not {seen} and {heard}")


def poster(path, target, duration):
    with open_media(path) as src:
        v = real_video(src)
        src.seek(int(min(duration * 0.1, 30) * av.time_base))
        frame = next(src.decode(v))
        w = 640
        h = max(2, round(w * frame.height / frame.width / 2) * 2)
        enc = av.CodecContext.create("mjpeg", "w")
        enc.width, enc.height, enc.pix_fmt, enc.time_base = w, h, "yuvj420p", Fraction(1, 25)
        pic = frame.reformat(w, h, "yuvj420p")
        pic.pts, pic.time_base = 0, Fraction(1, 25)
        target.write_bytes(b"".join(bytes(p) for p in [*enc.encode(pic), *enc.encode(None)]))


def save(folder):
    meta = json.loads((folder / "meta.json").read_text("utf-8"))
    info, audio = (finish_import if meta["kind"] == "import" else finish_capture)(folder, meta)
    waves = audio.waveform(1200) if audio else []
    (folder / "peaks.json").write_text(json.dumps(waves))
    info["thumb"] = audio.waveform(48) if audio else []
    info["duration"] = round(info["duration"], 2)
    info["poster"] = False
    if info["video"]:
        try:
            poster(folder / info["play"], folder / "poster.jpg", info["duration"])
            info["poster"] = True
        except (av.FFmpegError, StopIteration) as e:
            print(f"no poster: {e}", file=sys.stderr)
    info["size"] = (folder / info["media"]).stat().st_size
    return info


def share(folder):
    meta = json.loads((folder / "meta.json").read_text("utf-8"))
    convert(folder / meta["media"], folder / "share.mp4", Progress(meta["duration"]))
    return {"share": "share.mp4"}


def compress(folder):
    """Much smaller files to use instead of the originals. The server removes those once it has switched over."""
    meta = json.loads((folder / "meta.json").read_text("utf-8"))
    sides = folder / (meta.get("tracks") or "tracks.webm")
    needed = {folder / meta["media"], folder / meta["play"], *([sides] if meta["split"] and sides.exists() else [])}
    before = sum(f.stat().st_size for f in needed)
    made, made_sides = folder / "compressed.webm", folder / "compressed-tracks.webm"
    result = {"media": made.name, "play": made.name}
    progress = Squeeze(meta["duration"], folder / ("converting-" + made.name), before * WORTH)
    # Screens hold still and have sharp edges, which AV1 is very good at. Moving pictures need more.
    ends = convert(folder / meta["media"], made, progress, small=42 if meta["kind"] in ("call", "screen") else 35)
    if max(ends[1:]) < meta["duration"] - 2:
        raise ValueError("Part of this recording can’t be read, so it was left as it is.")
    read_back(made, *ends, progress, meta["duration"])
    after = made.stat().st_size
    if sides in needed:
        ends = convert(sides, made_sides, small=1, voice=32000)  # only for transcripts, which come out the same
        read_back(made_sides, *ends)
        after += made_sides.stat().st_size
        result["tracks"] = made_sides.name
    if after > before * WORTH:
        raise ValueError(ALREADY_SMALL)
    shape = look(made)
    copy = folder / (meta.get("share") or "share.mp4")
    return {**result, "size": made.stat().st_size, "width": shape.width, "height": shape.height, "share": None,
            "compressed": {"from": before + (copy.stat().st_size if copy.exists() else 0), "to": after}}


if __name__ == "__main__":
    av.logging.set_level(av.logging.PANIC)
    if sys.platform == "linux" and os.environ.get("MINUTES_HOSTED") == "1":
        import resource  # a file made to use up all the memory ends this process, not the server
        resource.setrlimit(resource.RLIMIT_DATA, (5 << 29, 5 << 29))
    try:
        say(result={"save": save, "share": share, "compress": compress}[sys.argv[1]](Path(sys.argv[2])))
    except Exception as e:
        print(repr(e), file=sys.stderr)
        if isinstance(e, MemoryError):
            say(error="This file needs more memory than there is.")
        elif getattr(e, "errno", None) == errno.ENOSPC:
            say(error="The disk is full.")
        elif isinstance(e, av.FFmpegError):
            say(error="This file is damaged, or isn’t audio or video.")
        elif isinstance(e, ValueError):
            say(error=str(e))
        sys.exit(1)
