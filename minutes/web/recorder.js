// Captures sound and picture in the browser and streams them to disk once a second.

export const QUALITY = {
  small: { label: 'Small files', height: 720, fps: 10, bps: 500_000 },
  standard: { label: 'Standard', height: 1080, fps: 15, bps: 1_200_000 },
  high: { label: 'Sharp and smooth', height: 1440, fps: 30, bps: 4_000_000 },
};
const PLANS = {
  call: o => ({ mic: true, system: true, video: o.callVideo ? 'screen' : null }),
  screen: () => ({ mic: true, system: true, video: 'screen' }),
  voice: () => ({ mic: true, system: false, video: null }),
  camera: () => ({ mic: true, system: false, video: 'camera' }),
};
const SILENT = 0.003; // about -50 dB: below any usable speech

export const hosted = 'hosted' in document.body.dataset; // running on a server, where people sign in
export const isMac = /Mac/.test(navigator.platform);
export const canHearComputer = 'userAgentData' in navigator; // Chrome, Edge, Brave, Arc
export const sleep = ms => new Promise(r => setTimeout(r, ms));
const stopTracks = s => s?.getTracks().forEach(t => { t.onended = null; t.stop(); });

class Cancelled extends Error {}

export async function api(path, { json, ...init } = {}) {
  const { person } = document.body.dataset; // whose page this is, in case somebody else signs in meanwhile
  init.headers = { ...(json && { 'content-type': 'application/json' }), ...(person && { 'x-minutes-person': person }) };
  if (json) init.body = JSON.stringify(json);
  const lost = () => Object.assign(new Error(hosted ? 'Can’t reach Minutes. Check your connection.' : 'Minutes has stopped running. Start it again to continue.'), { offline: true });
  let r;
  try { r = await fetch(path, init); } catch (e) { throw e.name === 'AbortError' ? e : lost(); }
  if (r.status === 204) return null;
  const body = await r.json().catch(() => null);
  // While a server restarts, whatever stands in front of it answers instead, even with "not found".
  if (!body && [404, 502, 503, 504].includes(r.status)) throw lost();
  if (!r.ok) throw Object.assign(new Error(body?.error || `Request failed (${r.status})`), { status: r.status, size: body?.size });
  return body;
}

/** Sends pieces in order and never drops one: what can't be sent waits here and is retried. */
class Uploader {
  queue = []; offset = 0; waiting = 0; problem = null; fatal = null; running = null;
  constructor(id) { this.id = id; }

  push(blob) {
    if (!blob.size || this.fatal) return;
    this.queue.push(blob);
    this.waiting += blob.size;
    this.run();
  }

  run() { return this.running ??= this.send().finally(() => { this.running = null; }); }

  async drain() { while (this.queue.length && !this.fatal) await this.run(); }

  async send() {
    let failures = 0;
    while (this.queue.length) {
      let n = 0, size = 0;
      while (n < this.queue.length && (n === 0 || size + this.queue[n].size < 8e6)) size += this.queue[n++].size;
      try {
        await api(`/api/recordings/${this.id}/chunk?offset=${this.offset}`, { method: 'PUT', body: new Blob(this.queue.slice(0, n)) });
        this.queue.splice(0, n);
        this.offset += size;
        this.waiting -= size;
        this.problem = null;
        failures = 0;
      } catch (e) {
        if ([404, 409, 410, 413].includes(e.status)) {
          this.full = e.status === 413;
          this.fatal = this.full ? e.message : e.status === 404 ? 'This recording was deleted.' : 'This recording can’t take any more data. What was saved so far is safe.';
          this.queue = []; this.waiting = 0;
          return;
        }
        this.problem = e.offline ? 'offline' : e.status === 401 ? 'signed out' : e.message;
        await sleep(Math.min(5000, 500 * 2 ** failures++));
      }
    }
  }
}

export class Recorder extends EventTarget {
  state = 'idle'; // idle, starting, recording, paused, stopping
  sources = {};
  notices = new Map();

  set(state) { this.state = state; this.changed(); }
  changed() { this.dispatchEvent(new Event('change')); }
  notice(key, text, action) {
    const old = this.notices.get(key);
    if (!text) { if (this.notices.delete(key)) this.changed(); return; }
    if (old?.text === text) return;
    this.notices.set(key, { text, action });
    this.changed();
  }

  get elapsed() { return (this.before || 0) + (this.state === 'recording' ? performance.now() - this.since : 0); }
  get busy() { return this.state !== 'idle'; }

  /** ask() is called when a call's sound wasn't shared; it resolves to 'retry', 'go' or 'cancel'. */
  async start(kind, options, title, ask) {
    if (this.busy) return;
    this.kind = kind;
    this.options = options;
    this.plan = PLANS[kind](options);
    this.notices.clear();
    this.before = 0;
    this.id = null;
    this.set('starting');
    try {
      const { plan } = this;
      if (plan.system) { // first, because the picker must open straight from the click
        this.display = await this.pickScreen();
        while (kind === 'call' && !this.display.getAudioTracks().length) {
          const choice = await ask();
          if (choice === 'go') break;
          stopTracks(this.display);
          if (choice === 'cancel') throw new Cancelled();
          this.display = await this.pickScreen();
        }
      }
      if (plan.video === 'camera') this.camera = await this.openCamera();
      let mic = null;
      if (kind === 'voice' && options.mic === 'none') options.mic = 'default';
      if (options.mic !== 'none') {
        try { mic = await this.openMic(options.mic); } catch (e) {
          if (kind === 'voice') throw e;
          this.notice('mic', 'Your microphone isn’t being recorded. ' + e.message);
        }
      }

      // Not 'playback': on a busy machine that setting skips seconds of sound at a time.
      this.audio = new AudioContext({ sampleRate: 48000, latencyHint: 'balanced' });
      this.clock = null;
      this.audio.onstatechange = () => { if (this.audio?.state !== 'running' && this.audio?.state !== 'closed') this.audio.resume(); };
      await this.audio.resume();
      // Calls keep the two sides apart: left is your microphone, right is the computer.
      this.out = new MediaStreamAudioDestinationNode(this.audio, { channelCount: plan.system ? 2 : 1, channelCountMode: 'explicit' });
      const hush = new ConstantSourceNode(this.audio, { offset: 0 }); // keeps the track flowing with no source attached
      hush.connect(this.out); hush.start();
      if (plan.system) { this.merge = new ChannelMergerNode(this.audio, { numberOfInputs: 2 }); this.merge.connect(this.out); }
      if (mic) this.attach('mic', mic);
      if (this.display?.getAudioTracks().length) this.attach('system', this.display);

      const video = (plan.video === 'screen' ? this.display : this.camera)?.getVideoTracks()[0];
      this.preview = video ? new MediaStream([video]) : null;
      if (video) {
        video.contentHint = plan.video === 'screen' ? 'detail' : 'motion';
        video.onended = () => this.videoEnded();
      }
      const types = video ? ['video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus', 'video/mp4'] : ['audio/webm;codecs=opus', 'audio/mp4'];
      const mimeType = types.find(t => MediaRecorder.isTypeSupported(t));
      if (!mimeType) throw new Error('This browser can’t record. Please use Chrome or Edge.');
      this.media = new MediaRecorder(new MediaStream([...(video ? [video] : []), ...this.out.stream.getAudioTracks()]), {
        mimeType, audioBitsPerSecond: plan.system ? 128_000 : 96_000,
        videoBitsPerSecond: QUALITY[options.quality].bps, videoKeyFrameIntervalDuration: 8000,
      });
      const item = await api('/api/recordings', { method: 'POST', json: { kind, title, mime: mimeType, split: plan.system, video: !!video } });
      this.id = item.id;
      this.upload = new Uploader(item.id);
      this.media.ondataavailable = e => this.upload.push(e.data);
      this.media.onerror = e => { this.notice('media', `The browser stopped recording: ${e.error?.message || 'unknown error'}`); this.stop(); };
      this.media.onstop = () => { if (this.state !== 'stopping') this.stop(); }; // every source went away
      this.media.start(1000);
      this.since = performance.now();
      this.ticker = setInterval(() => this.tick(), 100);
      this.set('recording');
    } catch (e) {
      const id = this.id;
      this.release();
      if (id) api(`/api/recordings/${id}`, { method: 'DELETE' }).catch(() => {});
      this.set('idle');
      if (!(e instanceof Cancelled)) throw e;
    }
  }

  async pickScreen() {
    const q = QUALITY[this.options.quality], wantVideo = this.plan.video === 'screen';
    try {
      return await navigator.mediaDevices.getDisplayMedia({
        // The browser insists on a picture; when only sound is wanted, keep it as cheap as possible.
        video: { displaySurface: 'monitor', ...(wantVideo ? { height: { max: q.height }, frameRate: { max: q.fps } } : { height: { max: 180 }, frameRate: { max: 1 } }) },
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false, suppressLocalAudioPlayback: false },
        systemAudio: 'include', windowAudio: 'system', surfaceSwitching: 'include', selfBrowserSurface: 'exclude', monitorTypeSurfaces: 'include',
      });
    } catch (e) {
      if (e.name === 'NotAllowedError' && !/system/i.test(e.message)) throw new Cancelled();
      throw new Error(isMac ? 'macOS blocked screen sharing. Allow your browser under System Settings › Privacy & Security › Screen & System Audio Recording, then restart it.'
        : `The screen couldn’t be shared (${e.message}).`);
    }
  }

  async openMic(id) {
    try {
      return await navigator.mediaDevices.getUserMedia({ audio: { deviceId: id && id !== 'default' ? { ideal: id } : undefined, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    } catch (e) { throw new Error(whyNot(e, 'microphone')); }
  }

  async openCamera() {
    const q = QUALITY[this.options.quality];
    try {
      return await navigator.mediaDevices.getUserMedia({ video: { deviceId: this.options.camera ? { ideal: this.options.camera } : undefined, height: { ideal: Math.min(q.height, 1080) }, frameRate: { ideal: 30 } } });
    } catch (e) { throw new Error(whyNot(e, 'camera')); }
  }

  attach(name, stream) {
    this.detach(name);
    const track = stream.getAudioTracks()[0];
    const input = this.audio.createMediaStreamSource(new MediaStream([track]));
    const gain = new GainNode(this.audio, { channelCount: 1, channelCountMode: 'explicit' });
    const meter = new AnalyserNode(this.audio, { fftSize: 8192 });
    input.connect(gain);
    gain.connect(meter);
    if (this.merge) gain.connect(this.merge, 0, name === 'mic' ? 0 : 1); else gain.connect(this.out);
    this.sources[name] = { stream, track, input, gain, meter, label: track.label, level: 0, muted: false, quietSince: performance.now(), heard: false };
    track.onended = () => this.lost(name);
    this.notice(name, null);
    this.changed();
  }

  detach(name) {
    const s = this.sources[name];
    if (!s) return;
    s.input.disconnect(); s.gain.disconnect();
    s.track.onended = null; s.track.stop();
    delete this.sources[name];
  }

  /** Bring in a source that isn't being recorded yet. */
  connect(name) {
    if (name === 'system') return this.reconnectSound();
    return this.useMic(this.options.mic === 'none' ? 'default' : this.options.mic);
  }

  /** Change microphone without interrupting the recording. */
  async useMic(id) {
    this.options.mic = id;
    if (id === 'none') { this.detach('mic'); return this.changed(); }
    try { this.attach('mic', await this.openMic(id)); } catch (e) {
      this.notice('mic', 'Your microphone isn’t being recorded. ' + e.message);
    }
  }

  async reconnectSound() {
    let s;
    try { s = await this.pickScreen(); } catch { return; }
    if (!s.getAudioTracks().length) {
      stopTracks(s);
      return this.notice('system', 'That choice had no sound. Connect again and turn on the audio switch in the dialog.');
    }
    if (!this.plan.video) stopTracks(this.display);
    this.spare = s; // its picture must stay open for the sound to keep coming
    this.attach('system', s);
  }

  async lost(name) {
    if (this.state !== 'recording' && this.state !== 'paused') return;
    this.detach(name);
    if (name === 'system') {
      if (this.kind === 'screen') return; // the picture ended too, which stops the recording
      return this.notice('system', 'Computer sound has stopped, so only your side is being recorded. Connect it again to bring the other side back.');
    }
    this.notice('mic', 'Your microphone was disconnected. Looking for another one…');
    for (let i = 0; i < 5 && this.busy; i++) { // e.g. headset unplugged: carry on with whatever is left
      await sleep(700);
      try {
        const s = await this.openMic('default');
        if (!this.audio) return stopTracks(s);
        this.options.mic = 'default';
        return this.attach('mic', s);
      } catch { /* try again */ }
    }
    if (this.busy) this.notice('mic', 'No microphone is connected, so your side isn’t being recorded.');
  }

  videoEnded() {
    if (this.kind === 'screen') return this.stop(); // "Stop sharing" means done
    this.preview = null;
    this.notice('video', this.kind === 'camera' ? 'The camera has stopped. Sound is still being recorded.' : 'Screen sharing has stopped. Sound is still being recorded.');
  }

  mute(name) {
    const s = this.sources[name];
    if (!s) return;
    s.muted = !s.muted;
    s.gain.gain.value = s.muted ? 0 : 1;
    s.quietSince = performance.now();
    this.changed();
  }

  tick() {
    const now = performance.now(), buf = this.buf ??= new Float32Array(8192);
    for (const [name, s] of Object.entries(this.sources)) {
      s.meter.getFloatTimeDomainData(buf);
      let peak = 0;
      for (const x of buf) if (x > peak) peak = x; else if (-x > peak) peak = -x;
      s.level = peak;
      if (peak > SILENT) { s.quietSince = now; s.heard = true; }
      if (this.state !== 'recording' || s.muted) s.quietSince = now;
      const quiet = now - s.quietSince;
      if (name === 'mic') this.notice('mic-quiet', quiet > 15000 && !s.heard ? `No sound from “${s.label}” yet. Check that it isn’t muted, or choose another microphone.` : null);
      else this.notice('system-quiet', quiet > 30000 && !s.heard && this.kind === 'call' ? 'No computer sound yet. If someone is talking, share again and turn on the audio switch.' : null,
        { label: 'Share again', run: () => this.reconnectSound() });
    }
    this.watchClock(now);
    const u = this.upload;
    if (u) {
      const held = 'Keep this tab open: it’s holding the recording and will save it.';
      const behind = u.waiting > 30e6 ? `Your connection can’t keep up with the recording. ${held}` : null;
      if (u.problem === 'signed out') this.notice('save', `You’re signed out. ${held}`, { label: 'Sign in', run: () => open('/login') });
      else this.notice('save', u.fatal || (u.problem === 'offline' ? `${hosted ? 'The connection to Minutes is lost.' : 'Minutes has stopped running. Start it again.'} ${held}` : u.problem || behind));
      if (u.fatal && this.state !== 'stopping') this.stop();
    }
    if (this.state === 'paused' && now - (this.beat || 0) > 20000) {
      this.beat = now;
      fetch(`/api/recordings/${this.id}/beat`, { method: 'POST' }).catch(() => {});
    }
    this.dispatchEvent(new Event('tick'));
  }

  /** Sound that falls behind real time is sound that was skipped. Say so rather than lose it quietly. */
  watchClock(now) {
    if (!this.audio) return;
    const behind = now / 1000 - this.audio.currentTime, c = this.clock;
    if (c && now - c.last < 90000) { // a longer silence means the computer slept
      c.last = now;
      if (now - c.since < 20000) return;
      this.notice('clock', behind - c.behind > 0.3 ? 'Parts of the sound are being skipped. Closing other heavy apps usually fixes this.' : null);
    }
    this.clock = { behind, since: now, last: now };
  }

  pause() {
    if (this.state === 'recording') {
      this.before = this.elapsed;
      this.media.pause();
      this.set('paused');
    } else if (this.state === 'paused') {
      this.media.resume();
      this.since = performance.now();
      this.set('recording');
    }
  }

  async stop() {
    if (this.state !== 'recording' && this.state !== 'paused') return;
    const { id, upload, media } = this;
    this.before = this.elapsed;
    this.set('stopping');
    if (media.state !== 'inactive') await new Promise(done => { media.onstop = done; media.stop(); });
    this.silence();
    await upload.drain();
    while (!upload.fatal || upload.full) {
      try {
        await api(`/api/recordings/${id}/finish`, { method: 'POST', json: { duration: this.before / 1000, ...this.lastWords?.() } });
        break;
      } catch (e) {
        if ([400, 404, 409, 410, 500].includes(e.status)) break; // already finished or gone
        await sleep(1500);
      }
    }
    const failed = upload.fatal;
    this.release();
    this.set('idle');
    this.dispatchEvent(new CustomEvent('saved', { detail: { id, failed } }));
  }

  /** The tab is closing: ask for what has arrived to be saved now. */
  leaving() {
    if (this.id && this.busy) navigator.sendBeacon(`/api/recordings/${this.id}/abandon`);
  }

  silence() {
    for (const name of Object.keys(this.sources)) this.detach(name);
    for (const s of [this.display, this.camera, this.spare]) stopTracks(s);
    this.display = this.camera = this.spare = this.preview = null;
    if (this.audio) { this.audio.onstatechange = null; this.audio.close(); }
    this.audio = this.merge = this.out = null;
  }

  release() {
    this.silence();
    clearInterval(this.ticker);
    this.media = this.upload = this.id = null;
    this.notices.clear();
  }
}

function whyNot(e, what) {
  if (e.name === 'NotAllowedError') {
    return /system/i.test(e.message) && isMac ? `macOS blocked the ${what}. Allow your browser under System Settings › Privacy & Security.`
      : `The ${what} is blocked for this page. Allow it from the icon in the address bar.`;
  }
  if (e.name === 'NotFoundError') return `No ${what} was found.`;
  if (e.name === 'NotReadableError') return `Another app is using the ${what}.`;
  return `The ${what} couldn’t be opened (${e.message}).`;
}
