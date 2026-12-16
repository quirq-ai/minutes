"""Turn raw captures into finished files. Runs as its own process:

    python -m minutes.media save  <recording folder>
    python -m minutes.media share <recording folder>

A damaged file can then never take the recorder down with it. Progress and the
result are printed as JSON lines.
"""
import json
import os
import sys
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

RATE = 48000
BUCKET = RATE // 20  # one waveform peak per 50 ms
# Files that hold sound or pictures themselves. FFmpeg also reads playlists, which name other files to
# open, and those have no business among recordings that strangers add to a server.
FORMATS = ("matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,asf,flv,mpeg,mpegts,mp3,wav,w64,ogg,flac,aac,ac3,eac3,aiff,caf,amr,wv,au")
LARGEST = 8192 * 4320  # pixels in one picture
PLAYABLE_FILES = {".mp4", ".m4v", ".mov", ".webm", ".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac"}
PLAYABLE_VIDEO = {"h264", "vp8", "vp9", "av1"}
PLAYABLE_AUDIO = {"aac", "mp3", "opus", "vorbis", "flac", "pcm_s16le", "pcm_s24le", "pcm_f32le"}


def say(**msg):
    print(json.dumps(msg), flush=True)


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


class Audio:
    """Decoded audio in, continuous timeline out: waveform peaks plus a mono mix.

    Gaps in the source (a paused stream, a laptop that slept) become silence so
    sound stays lined up with the picture and with timestamps in the notes.
    """

    def __init__(self, split, encoder=None, out=None):
        self.ch = 2 if split else 1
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
            mono = np.ascontiguousarray(np.clip(data.sum(axis=0, keepdims=True), -1, 1))
            frame = av.AudioFrame.from_ndarray(mono, format="fltp", layout="mono")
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


def add_audio_encoder(out, name, bit_rate=96000):
    s = out.add_stream(name, rate=RATE)
    s.codec_context.layout = "mono"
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


def convert(source, target, progress=None, offset=0.0):
    """Any audio or video -> H.264/AAC that opens everywhere."""
    tmp = target.with_name("converting-" + target.name)
    clock = Fraction(1, 90000)
    with open_media(source) as src, \
            av.open(str(tmp), "w", format="mp4", options={"movflags": "+faststart"}) as out:
        v, a = real_video(src), first(src, "audio")
        if v:
            v.codec_context.thread_type = "AUTO"
            scale = min(1, 1920 / max(v.codec_context.width, v.codec_context.height))
            w, h = (max(2, round(n * scale / 2) * 2) for n in (v.codec_context.width, v.codec_context.height))
            out_v = out.add_stream("libx264", rate=30, options={"preset": "veryfast", "crf": "25"})
            enc = out_v.codec_context
            enc.width, enc.height, enc.pix_fmt, enc.time_base = w, h, "yuv420p", clock
        audio = Audio(False, add_audio_encoder(out, "aac", 128000), out) if a else None
        graph, shape, last = None, None, -1
        for p in packets(src, v, a):
            for frame in decode(p):
                if progress and frame.time is not None:
                    progress.at(offset + frame.time)
                if a is not None and p.stream.index == a.index:
                    audio.add(frame)
                    continue
                pts = int((frame.time or 0) / clock)
                if pts <= last:
                    continue
                last = pts
                if shape != (frame.width, frame.height, frame.format.name):  # shared window was resized
                    shape = (frame.width, frame.height, frame.format.name)
                    graph = av.filter.Graph()
                    nodes = [graph.add_buffer(width=shape[0], height=shape[1], format=shape[2], time_base=clock),
                             graph.add("scale", f"{w}:{h}:force_original_aspect_ratio=decrease"),
                             graph.add("pad", f"{w}:{h}:(ow-iw)/2:(oh-ih)/2"),
                             graph.add("setsar", "1"), graph.add("format", "yuv420p"),
                             graph.add("buffersink")]
                    graph.link_nodes(*nodes).configure()
                frame.pts, frame.time_base = pts, clock
                graph.push(frame)
                ready = graph.pull()
                ready.pts, ready.time_base, ready.pict_type = pts, clock, 0
                out.mux(out_v.encode(ready))
        if v:
            out.mux(out_v.encode(None))
        if audio:
            audio.finish()
    tmp.replace(target)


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


if __name__ == "__main__":
    av.logging.set_level(av.logging.PANIC)
    if sys.platform == "linux" and os.environ.get("MINUTES_HOSTED") == "1":
        import resource  # a file made to use up all the memory ends this process, not the server
        resource.setrlimit(resource.RLIMIT_DATA, (5 << 29, 5 << 29))
    try:
        say(result={"save": save, "share": share}[sys.argv[1]](Path(sys.argv[2])))
    except Exception as e:
        print(repr(e), file=sys.stderr)
        if isinstance(e, MemoryError):
            say(error="This file needs more memory than there is.")
        elif isinstance(e, av.FFmpegError):
            say(error="This file is damaged, or isn’t audio or video.")
        else:
            say(error=str(e) if isinstance(e, ValueError) else "Something went wrong while saving.")
        sys.exit(1)
