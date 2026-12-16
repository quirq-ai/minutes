import { Recorder, QUALITY, api, canHearComputer, hosted, isMac, sleep } from './recorder.js';

const $ = s => document.querySelector(s);
function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k in el && typeof v !== 'string') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  el.append(...kids.flat(9).filter(k => k != null && k !== false));
  return el;
}

// ---------------------------------------------------------------- formatting
const clock = s => {
  s = Math.max(0, Math.floor(s));
  const m = Math.floor(s / 60) % 60, hr = Math.floor(s / 3600), sec = String(s % 60).padStart(2, '0');
  return hr ? `${hr}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
};
const bytes = n => n < 1e6 ? `${Math.round(n / 1e3)} KB` : n < 1e9 ? `${(n / 1e6).toFixed(n < 1e7 ? 1 : 0)} MB` : `${(n / 1e9).toFixed(1)} GB`;
const timeOf = d => new Date(d).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
const dayOf = d => {
  const day = new Date(d), today = new Date();
  const ago = Math.round((new Date(today).setHours(0, 0, 0, 0) - new Date(day).setHours(0, 0, 0, 0)) / 864e5);
  if (ago === 0) return 'Today';
  if (ago === 1) return 'Yesterday';
  return day.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long', year: day.getFullYear() === today.getFullYear() ? undefined : 'numeric' });
};
const KIND = {
  call: ['Call', 'You and the other side', 'M6 4h4l2 5-2.5 1.5a11 11 0 0 0 4 4L15 12l5 2v4a2 2 0 0 1-2 2A14 14 0 0 1 4 6a2 2 0 0 1 2-2z'],
  screen: ['Screen', 'A workflow, with your voice', 'M4 5h16v11H4zM9 20h6M12 16v4'],
  voice: ['Voice', 'Just your microphone', 'M12 4a3 3 0 0 1 3 3v4a3 3 0 0 1-6 0V7a3 3 0 0 1 3-3zM6 11a6 6 0 0 0 12 0M12 17v3'],
  camera: ['Camera', 'You on video', 'M4 7h11v10H4zM15 11l5-3v8l-5-3'],
  import: ['Imported', '', 'M12 4v10M8 10l4 4 4-4M5 19h14'],
};
const SVG = 'http://www.w3.org/2000/svg';
function icon(d) {
  const svg = document.createElementNS(SVG, 'svg'), p = document.createElementNS(SVG, 'path');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  p.setAttribute('d', d);
  svg.append(p);
  return svg;
}
let toastTimer;
function toast(text) {
  $('#toast').textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('#toast').textContent = ''; }, 5000);
}
const attempt = fn => async (...a) => { try { return await fn(...a); } catch (e) { toast(e.message); } };
function debounce(fn, ms) {
  let t, args;
  const run = () => { clearTimeout(t); if (args) { const a = args; args = null; fn(...a); } };
  return Object.assign((...a) => { args = a; clearTimeout(t); t = setTimeout(run, ms); }, { flush: run });
}

// ---------------------------------------------------------------- recorder rail
const rec = new Recorder();
const options = { mic: 'default', camera: '', quality: 'standard', callVideo: false, ...JSON.parse(localStorage.options || '{}') };
const saveOptions = () => { localStorage.options = JSON.stringify(options); };

$('#modes').append(...['call', 'screen', 'voice', 'camera'].map(kind =>
  h('button', { class: 'mode', 'data-kind': kind, onclick: () => begin(kind) }, icon(KIND[kind][2]),
    h('span', {}, h('b', {}, KIND[kind][0]), h('small', {}, KIND[kind][1])))));

const meters = Object.fromEntries([['mic', 'You'], ['system', 'Computer']].map(([name, label]) => {
  const canvas = h('canvas', { width: 560, height: 56 }), state = h('span', { class: 'hint' });
  const button = h('button', { class: 'quiet', onclick: () => rec.sources[name] ? rec.mute(name) : rec.connect(name) });
  const pick = name === 'mic' && h('select', { id: 'live-mic', 'aria-label': 'Microphone', onchange: e => rec.useMic(e.target.value) });
  const el = h('div', { class: `meter ${name}` }, h('span', {}, label), pick || state, button, canvas);
  $('#meters').append(el);
  return [name, { canvas, state, button, levels: [], el }];
}));

async function listDevices() {
  const found = await navigator.mediaDevices?.enumerateDevices().catch(() => []) ?? [];
  const fill = (el, kind, chosen, extra) => {
    const list = found.filter(d => d.kind === kind && d.deviceId && d.deviceId !== 'default' && d.deviceId !== 'communications');
    el.replaceChildren(...extra, ...list.map(d => h('option', { value: d.deviceId }, d.label)));
    el.value = chosen;
    if (el.selectedIndex < 0) el.selectedIndex = 0;
  };
  for (const el of [$('#mic'), $('#live-mic')]) fill(el, 'audioinput', el.value || options.mic, [h('option', { value: 'default' }, 'Default microphone'), h('option', { value: 'none' }, 'Don’t record a microphone')]);
  fill($('#camera'), 'videoinput', options.camera, [h('option', { value: '' }, 'Default camera')]);
}
navigator.mediaDevices?.addEventListener('devicechange', listDevices);
$('#quality').append(...Object.entries(QUALITY).map(([k, q]) => h('option', { value: k }, `${q.label} (${q.height}p)`)));
const qualityHint = () => { $('#quality-hint').textContent = `Video uses up to ${bytes(QUALITY[options.quality].bps / 8 * 3600)} an hour. Sound alone uses about 100 MB.`; };
$('#quality').value = options.quality;
$('#call-video').checked = options.callVideo;
$('#mic').onchange = e => { options.mic = e.target.value; saveOptions(); };
$('#camera').onchange = e => { options.camera = e.target.value; saveOptions(); };
$('#quality').onchange = e => { options.quality = e.target.value; saveOptions(); qualityHint(); };
$('#call-video').onchange = e => { options.callVideo = e.target.checked; saveOptions(); };
qualityHint();

/** Transcript choices live on the server: it writes them after the page is gone. */
let speech = null;
const models = () => speech?.models ?? [];
const modelName = m => `${m.name}${m.here ? '' : ` (${bytes(m.size)} download)`}`;
const languageList = chosen => Object.entries(speech.languages).map(([k, name]) => h('option', { value: k, selected: k === chosen }, name));
async function loadSpeech(change) {
  try { speech = await api('/api/settings', change && { method: 'PATCH', json: change }); } catch (e) { if (change) toast(e.message); }
  if (!speech) return;
  $('#speech').hidden = !speech.installed;
  $('#transcribe').checked = speech.transcribe;
  $('#model').replaceChildren(...models().map(m => h('option', { value: m.id, selected: m.id === speech.model }, modelName(m))));
  const model = models().find(m => m.id === speech.model);
  $('#model').parentElement.hidden = models().length < 2;
  $('#language').replaceChildren(...languageList(speech.language));
  $('#language').parentElement.hidden = !!model?.language; // this model only takes one
  $('#speech-hint').textContent = !model ? '' : model.here ? `Uses ${model.about}, ${hosted ? 'on this server' : 'on this computer'}.`
    : `Uses ${model.about}. It’s downloaded once, the first time you choose Transcribe on a recording.`;
}
$('#transcribe').onchange = e => loadSpeech({ transcribe: e.target.checked });
$('#model').onchange = e => loadSpeech({ model: e.target.value });
$('#language').onchange = e => loadSpeech({ language: e.target.value });

const startError = text => { $('#start-error').textContent = text || ''; $('#start-error').hidden = !text; };
const canRecord = kind => !!navigator.mediaDevices && (!!navigator.mediaDevices.getDisplayMedia || kind === 'voice' || kind === 'camera');
if (!canRecord('voice')) startError('This browser can’t record. Open this page in Chrome or Edge.');
else if (!canRecord('call')) startError('Calls and screens can only be recorded on a computer, in Chrome or Edge.');
else if (!canHearComputer) startError('This browser can’t record the other side of a call. Open this page in Chrome or Edge for that.');

function ask() {
  $('#ask-text').textContent = isMac
    ? 'No computer sound was shared. Share again and turn on the audio switch in the browser’s dialog. For a call in a browser tab, pick that tab. Sharing sound from the entire screen needs macOS 14.2 or later.'
    : 'No computer sound was shared. Share again, pick Entire Screen (or the call’s browser tab) and turn on the audio switch at the bottom of the dialog.';
  $('#ask').hidden = false;
  $('#start').hidden = true;
  $('#ask button').focus();
  return new Promise(done => {
    $('#ask').onclick = e => {
      const answer = e.target.dataset.answer;
      if (!answer) return;
      $('#ask').hidden = true;
      done(answer);
    };
  });
}

async function begin(kind) {
  if (rec.busy) return;
  startError('');
  const now = new Date();
  const title = `${KIND[kind][0]}, ${now.toLocaleDateString([], { day: 'numeric', month: 'short' })} ${timeOf(now)}`;
  $('#live-title').value = title;
  $('#live-notes').value = '';
  for (const m of Object.values(meters)) m.levels = [];
  try { await rec.start(kind, { ...options }, title, ask); } catch (e) { startError(e.message); }
  listDevices();
  refresh();
}

function drawRail() {
  const s = rec.state, live = !['idle', 'starting'].includes(s);
  document.body.dataset.state = s;
  $('#live').hidden = !live;
  if ($('#ask').hidden) $('#start').hidden = live;
  $('#idle-foot').hidden = live;
  $('#saved').hidden = !live;
  for (const b of document.querySelectorAll('.mode')) b.disabled = s !== 'idle' || !canRecord(b.dataset.kind);
  const guide = s !== 'starting' ? '' : !rec.plan.system ? 'Allow access if the browser asks.'
    : isMac ? 'In the browser’s dialog, pick the call’s tab or your entire screen, and turn on the audio switch.'
      : 'In the browser’s dialog, pick Entire Screen and turn on the audio switch at the bottom.';
  $('#start-guide').textContent = guide;
  $('#start-guide').hidden = !guide;
  if (!live) return;
  $('#live-state').textContent = { recording: 'Recording', paused: 'Paused', stopping: 'Saving…' }[s];
  $('#pause').textContent = s === 'paused' ? 'Resume' : 'Pause';
  $('#pause').disabled = $('#stop').disabled = $('#mark').disabled = s === 'stopping';
  const v = $('#preview');
  if (v.srcObject !== (rec.preview || null)) {
    v.srcObject = rec.preview || null;
    if (rec.preview) v.play().catch(() => {});
  }
  v.hidden = !rec.preview;
  for (const name of ['mic', 'system']) {
    const src = rec.sources[name], m = meters[name];
    m.el.hidden = name === 'system' && !rec.plan.system;
    m.button.textContent = !src ? 'Connect' : src.muted ? 'Unmute' : 'Mute';
    m.button.disabled = s === 'stopping';
    m.state.textContent = src ? '' : 'Not being recorded';
    m.el.classList.toggle('muted', !src || src.muted);
  }
  $('#live-mic').value = rec.sources.mic ? rec.options.mic : 'none';
  if ($('#live-mic').selectedIndex < 0) $('#live-mic').value = 'default';
  $('#notices').replaceChildren(...[...rec.notices.values()].map(n =>
    h('p', { class: 'alert' }, n.text, n.action && h('button', { onclick: n.action.run }, n.action.label))));
}

const loud = v => v <= 0 ? 0 : Math.max(0, Math.min(1, 1 + Math.log10(v) / 2.5)); // so quiet speech still shows
function drawMeters() {
  $('#time').textContent = clock(rec.elapsed / 1000);
  document.title = `${rec.state === 'paused' ? '❚❚' : '●'} ${clock(rec.elapsed / 1000)} Minutes`;
  const u = rec.upload;
  if (u) {
    $('#saved').textContent = u.waiting > 3e6 || u.problem ? `${bytes(u.offset)} saved, ${bytes(u.waiting)} waiting`
      : u.offset ? `${bytes(u.offset)} saved${hosted ? '' : ' to this computer'}` : 'Starting…';
  }
  if (document.hidden) return;
  for (const [name, m] of Object.entries(meters)) {
    const s = rec.sources[name];
    m.levels.push(s && rec.state === 'recording' && !s.muted ? s.level : 0);
    if (m.levels.length > 80) m.levels.shift();
    const g = m.canvas.getContext('2d'), { width: W, height: H } = m.canvas;
    g.clearRect(0, 0, W, H);
    g.fillStyle = getComputedStyle(m.el).color;
    m.levels.forEach((v, i) => {
      const y = Math.max(3, loud(v) * H);
      g.fillRect(W - (m.levels.length - i) * 7, (H - y) / 2, 4, y);
    });
  }
}

const liveEdit = debounce((id, json) => api(`/api/recordings/${id}`, { method: 'PATCH', json }).catch(() => {}), 600);
const editLive = () => rec.id && liveEdit(rec.id, { title: $('#live-title').value, notes: $('#live-notes').value });
rec.addEventListener('change', drawRail);
rec.addEventListener('tick', drawMeters);
rec.addEventListener('saved', e => {
  document.title = 'Minutes · quirq';
  if (e.detail.failed) toast(e.detail.failed);
  location.hash = `#/r/${e.detail.id}`;
  refresh();
});
$('#live-title').oninput = $('#live-notes').oninput = editLive;
$('#stop').onclick = () => rec.stop();
$('#pause').onclick = () => rec.pause();
$('#mark').onclick = () => {
  const n = $('#live-notes');
  n.value += `${n.value && !n.value.endsWith('\n') ? '\n' : ''}[${clock(rec.elapsed / 1000)}] `;
  n.focus();
  n.setSelectionRange(n.value.length, n.value.length);
  n.scrollTop = n.scrollHeight;
  editLive();
};
// What was typed last travels with the stop request, so nothing races it.
rec.lastWords = () => ({ title: $('#live-title').value.trim() || undefined, notes: $('#live-notes').value });
addEventListener('beforeunload', e => { if ((rec.busy && rec.id) || uploads.some(u => !u.error)) e.preventDefault(); });
addEventListener('pagehide', () => rec.leaving());

// ---------------------------------------------------------------- adding files
let uploads = [];
let sending = Promise.resolve();
function addFiles(files) {
  const list = [...files].map(file => ({ file, progress: 0, error: null }));
  if (!list.length) return;
  uploads.push(...list);
  location.hash = '#/';
  drawMain();
  for (const u of list) sending = sending.then(() => uploads.includes(u) && send(u));
}
const PIECE = 8e6;
/** Rides out lost connections and restarts, for about two minutes. */
async function steady(fn, cancelled) {
  for (let misses = 1; ; misses++) {
    try { return await fn(); } catch (e) {
      if (cancelled() || (e.status && ![500, 503].includes(e.status)) || misses > 25) throw e;
      await sleep(Math.min(5000, 500 * 2 ** misses));
    }
  }
}
/** Sent in pieces, so a dropped connection costs one piece and not the whole file. */
async function send(u) {
  const cancelled = () => !uploads.includes(u), { file } = u;
  try {
    u.id = (await api('/api/import', { method: 'POST', json: { name: file.name, size: file.size } })).id;
    const path = `/api/recordings/${u.id}`;
    for (let at = 0; at < file.size;) {
      if (cancelled()) throw new Error();
      u.stop = new AbortController();
      const piece = { method: 'PUT', body: file.slice(at, at + PIECE), signal: u.stop.signal };
      at = (await steady(() => api(`${path}/chunk?offset=${at}`, piece), cancelled)).size;
      u.progress = at / file.size;
      if (u.bar) u.bar.value = u.progress;
    }
    await steady(() => api(`${path}/finish`, { method: 'POST', json: {} }), cancelled);
    if (cancelled()) throw new Error(); // cancelled just as the last piece went out
    uploads = uploads.filter(o => o !== u);
  } catch (e) {
    u.error = e.offline ? 'The connection to Minutes was lost.' : e.message;
    if (u.id) api(`/api/recordings/${u.id}`, { method: 'DELETE' }).catch(() => {});
  }
  refresh();
}
$('#import').onclick = () => $('#files').click();
$('#files').onchange = e => { addFiles(e.target.files); e.target.value = ''; };
let dragDepth = 0;
const hasFiles = e => e.dataTransfer?.types.includes('Files');
addEventListener('dragenter', e => { if (hasFiles(e)) { dragDepth++; $('#drop').hidden = false; } });
addEventListener('dragleave', e => { if (hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; $('#drop').hidden = true; } });
addEventListener('dragover', e => { if (hasFiles(e)) e.preventDefault(); });
addEventListener('drop', e => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  $('#drop').hidden = true;
  addFiles(e.dataTransfer.files);
});

// ---------------------------------------------------------------- library
let data = null, offline = null, query = '', filter = 'all', pollTimer;
let spoken = {}; // recordings whose transcript has the words being searched for
const look = debounce(async q => {
  const found = q ? await api(`/api/search?q=${encodeURIComponent(q)}`).catch(() => ({})) : {};
  if (q !== query.trim()) return;
  spoken = found;
  if (!openId()) drawMain();
}, 200);
let shown = null, player = null; // which page is on screen, and its media element
const openId = () => location.hash.match(/^#\/r\/([\w-]+)/)?.[1];

async function refresh() {
  clearTimeout(pollTimer);
  if (!speech) await loadSpeech();
  try { data = await api('/api/recordings'); offline = null; } catch (e) {
    if (e.status === 401 && !rec.busy && !uploads.some(u => !u.error)) return location.assign('/login');
    offline = e.message;
  }
  if (data) $('#disk').textContent = `${data.recordings.length} recording${data.recordings.length === 1 ? '' : 's'}, ${bytes(data.disk.used)}. ${bytes(data.disk.free)} free${hosted ? '' : ' on this disk'}.`;
  drawMain();
  const moving = data?.recordings.some(m => m.job || m.listening || m.status === 'saving' || m.status === 'uploading');
  const live = data?.recordings.some(m => m.status === 'recording');
  clearTimeout(pollTimer);
  if (offline || moving || live) pollTimer = setTimeout(refresh, offline ? 3000 : moving ? 1000 : 5000);
}
addEventListener('focus', refresh);
addEventListener('hashchange', () => { shown = null; drawMain(); $('#main').scrollTop = 0; });

/** Waveform. For calls: you above the line, everyone else below it. */
function wave(canvas, peaks, played = 1) {
  const g = canvas.getContext('2d'), css = getComputedStyle(canvas), dpr = devicePixelRatio || 1;
  const W = canvas.width = canvas.clientWidth * dpr, H = canvas.height = canvas.clientHeight * dpr;
  if (!peaks.length || !W) return;
  const step = 3 * dpr, n = Math.floor(W / step), two = peaks.length === 2;
  const you = css.getPropertyValue(two ? '--you' : '--one'), them = css.getPropertyValue('--them');
  const at = (row, i) => {
    const a = Math.floor(i * row.length / n), b = Math.max(a + 1, Math.floor((i + 1) * row.length / n));
    let p = 0;
    for (let j = a; j < b; j++) p = Math.max(p, row[j] || 0);
    return Math.max(dpr, loud(p) * H * 0.48);
  };
  for (let i = 0; i < n; i++) {
    g.globalAlpha = i / n <= played ? 1 : 0.32;
    const up = at(peaks[0], i), down = two ? at(peaks[1], i) : up;
    g.fillStyle = you;
    g.fillRect(i * step, H / 2 - up, 2 * dpr, up);
    if (two) g.fillStyle = them;
    g.fillRect(i * step, H / 2, 2 * dpr, down);
  }
}

function statusText(m) {
  if (m.status === 'recording') return m.id === rec.id ? 'Recording now' : 'Recording elsewhere';
  if (m.status === 'uploading') return 'Adding…';
  if (m.status === 'saving') return m.job?.progress ? `Saving, ${Math.round(m.job.progress * 100)}%` : 'Saving…';
  if (m.status === 'error') return 'Couldn’t be saved';
  return null;
}
function transcriptText({ step, progress }) {
  const part = progress ? `, ${Math.round(progress * 100)}%` : '…';
  return { waiting: 'Waiting to transcribe…', model: `Getting the speech model${part}`, listening: `Transcribing${part}` }[step];
}
function compressText({ progress, waiting }) {
  return waiting ? 'Compressing waits while you record' : progress ? `Compressing, ${Math.round(progress * 100)}%` : 'Compressing…';
}
const otherSide = m => m.kind === 'call' ? 'Other side' : 'Computer';

function row(m) {
  const thumb = h('span', { class: 'thumb' });
  if (m.poster) thumb.append(h('img', { src: `/api/recordings/${m.id}/file/poster`, alt: '', loading: 'lazy' }));
  else if (m.thumb?.length) {
    const c = h('canvas');
    thumb.append(c);
    requestAnimationFrame(() => wave(c, m.thumb));
  } else thumb.append(icon(KIND[m.kind][2]));
  const hit = spoken[m.id], note = hit ? `${clock(hit.start)} “${hit.text}”` : m.notes.replace(/\s+/g, ' ').trim().slice(0, 200);
  return h('li', {}, h('a', { class: 'row', href: `#/r/${m.id}${hit ? `/${hit.start}` : ''}` }, thumb,
    h('span', { class: 'what' }, h('b', {}, m.title), h('small', {}, [KIND[m.kind][0], timeOf(m.created), note].filter(Boolean).join('  ·  '))),
    h('span', { class: `when ${m.status}` }, statusText(m) || clock(m.duration), m.listening && h('small', {}, transcriptText(m.listening)))));
}

function uploadRow(u) {
  if (!u.error) u.bar = h('progress', { max: 1, value: u.progress, 'aria-label': `Adding ${u.file.name}` });
  const dismiss = () => {
    uploads = uploads.filter(o => o !== u);
    u.stop?.abort();
    drawMain();
  };
  return h('li', {}, h('b', {}, u.file.name), u.error ? h('span', { class: 'error' }, u.error) : u.bar,
    h('button', { class: 'quiet', onclick: dismiss }, u.error ? 'Dismiss' : 'Cancel'));
}

const filters = kinds => h('div', { id: 'filters', role: 'group', 'aria-label': 'Show' }, kinds.length > 1 && ['all', ...kinds].map(k =>
  h('button', { class: 'chip', 'aria-pressed': String(filter === k), onclick: () => { filter = k; drawMain(); } }, k === 'all' ? 'All' : k === 'call' ? 'Calls' : KIND[k][0])));

function drawLibrary() {
  const all = data.recordings.filter(m => !uploads.some(u => u.id === m.id)), q = query.toLowerCase().trim();
  const kinds = Object.keys(KIND).filter(k => all.some(m => m.kind === k));
  if (!kinds.includes(filter)) filter = 'all';
  const found = all.filter(m => (filter === 'all' || m.kind === filter) && (!q || spoken[m.id] || `${m.title}\n${m.notes}`.toLowerCase().includes(q)));
  const list = h('div', { id: 'list' });
  if (uploads.length) list.append(h('ul', { class: 'uploads' }, uploads.map(uploadRow)));
  let day;
  for (const m of found) {
    const d = dayOf(m.created);
    if (d !== day) { list.append(h('h2', {}, d), h('ul')); day = d; }
    list.lastChild.append(row(m));
  }
  if (!found.length && !uploads.length) {
    list.append(all.length
      ? h('p', { class: 'empty' }, 'No recordings match. ', h('button', { class: 'quiet', onclick: () => { query = ''; spoken = {}; filter = 'all'; shown = null; drawMain(); } }, 'Show all'))
      : h('div', { class: 'empty' }, h('h2', {}, 'Nothing recorded yet'),
        h('p', {}, 'Choose Call, Screen, Voice or Camera to start. You can also drop audio or video files anywhere on this page.'),
        h('p', {}, hosted ? 'Recordings are saved to this server every second while you record. Other people who sign in can’t see them.'
          : 'Recordings are written to this computer every second while you record, and never leave it.')));
  }
  if (shown === 'library') { // keep the search box, and the caret in it
    $('#list').replaceWith(list);
    $('#filters').replaceWith(filters(kinds));
    return;
  }
  shown = 'library';
  $('#main').replaceChildren(h('header', { class: 'top' }, h('h1', {}, 'Recordings'),
    h('input', { type: 'search', placeholder: 'Search titles, notes and transcripts', 'aria-label': 'Search titles, notes and transcripts', value: query, oninput: e => { query = e.target.value; look(query.trim()); drawMain(); } })),
  filters(kinds), list);
}

// ---------------------------------------------------------------- one recording
function drawMain() {
  if (!data) return $('#main').replaceChildren(h('p', { class: 'empty' }, offline || 'Loading…'));
  $('#main').classList.toggle('offline', !!offline);
  const id = openId();
  if (!id) return drawLibrary();
  const m = data.recordings.find(r => r.id === id);
  const key = m ? `${id}:${m.status}` : 'missing';
  if (shown === key) return m && updateDetail(m);
  shown = key;
  drawDetail(m);
}

const back = () => h('a', { class: 'back', href: '#/' }, '‹ Recordings');
const download = (id, which) => h('a', { href: `/api/recordings/${id}/file/${which}?download`, download: '' }).click();
const factsOf = m => [KIND[m.kind][0], `${dayOf(m.created)}, ${timeOf(m.created)}`, ...(m.status === 'ready' ? [clock(m.duration), bytes(m.size)] : []),
  m.height && `${m.width} × ${m.height}`, m.compressed && `Compressed, ${bytes(m.compressed.from - m.compressed.to)} saved`].filter(Boolean).join('  ·  ');
function updateDetail(m) {
  if ($('#progress')) $('#progress').textContent = statusText(m) || '';
  $('#facts').textContent = factsOf(m);
  drawTranscript(m);
  drawActions(m);
  if (player && player.dataset.file !== m.play) { // compressed meanwhile: carry on from the same place in the smaller file
    const { currentTime, paused, playbackRate } = player;
    player.addEventListener('loadedmetadata', () => {
      player.currentTime = currentTime;
      player.playbackRate = playbackRate;
      if (!paused) player.play().catch(() => {});
    }, { once: true });
    load(m);
    setTimeout(refresh, 6000); // by then the originals are gone, and there's more free space to show
  }
}
function load(m) {
  player.dataset.file = m.play;
  player.src = `/api/recordings/${m.id}/file/play?${m.play}`;
}

/** The buttons under a recording. Redrawn only when there are other things to do with it. */
let actionsShown = null, shareAsked = null;
function drawActions(m) {
  const box = $('#actions');
  if (!box || m.status !== 'ready') return;
  const task = m.job?.task ?? (m.compressing ? 'compress' : null), busy = task === 'compress' || task === 'share';
  const key = [m.id, m.media, m.share, busy && task, m.compress_error].join();
  if (!box.childElementCount || key !== actionsShown) {
    actionsShown = key;
    const path = `/api/recordings/${m.id}`, call = attempt(api);
    const share = async () => {
      if (m.share) return download(m.id, 'share');
      shareAsked = m.id;
      await call(`${path}/share`, { method: 'POST' });
      refresh();
    };
    const convertible = m.video && !m.media.endsWith('.mp4');
    box.replaceChildren(...[
      h('button', { onclick: () => download(m.id, 'media') }, convertible && m.media.endsWith('.webm') ? 'Download WebM' : 'Download'),
      convertible && h('button', { id: 'share', title: 'MP4 opens in every app, including QuickTime and phones', disabled: busy, onclick: share }, m.share ? 'Download MP4' : 'Convert to MP4'),
      m.video && !m.compressed && h('button', { id: 'compress', title: 'Makes this recording take up much less space', disabled: busy, onclick: async () => {
        if (!await confirmCompress(m)) return;
        await call(`${path}/compress`, { method: 'POST' });
        refresh();
      } }, 'Compress'),
      task === 'compress' && h('button', { class: 'quiet', onclick: () => call(`${path}/compress`, { method: 'DELETE' }).then(refresh) }, 'Stop'),
      ...box.always,
      m.compress_error && h('p', { class: 'hint' }, m.compress_error),
    ].filter(Boolean));
  }
  if (task === 'share') $('#share').textContent = `Converting, ${Math.round(m.job.progress * 100)}%`;
  if (task === 'compress') $('#compress').textContent = compressText(m.job ?? {});
  if (shareAsked !== m.id || task === 'share') return;
  if (m.share) download(m.id, 'share'); else if (m.share_error) toast(m.share_error); else return;
  shareAsked = null;
}

/** The transcript part of a recording's page. Redrawn only when something about it changes. */
let transcriptShown = null, follow = null, arriveAt = 0;
async function drawTranscript(m) {
  const box = $('#transcript');
  if (!box || !speech) return;
  const key = [m.id, m.transcript, m.listening?.step === undefined, m.transcript_with?.language, m.transcript_with?.model].join();
  if (box.childElementCount && key === transcriptShown) {
    if (m.listening && $('#hearing')) $('#hearing').textContent = transcriptText(m.listening);
    return;
  }
  transcriptShown = key;
  follow = null;
  const path = `/api/recordings/${m.id}/transcript`, call = attempt(api);
  const begin = choice => call(path, { method: 'POST', json: choice ?? {} }).then(refresh);
  const head = (...extra) => h('div', { class: 'notes-head' }, h('h2', {}, 'Transcript'), h('span', { class: 'tools' }, extra));
  if (m.listening || m.transcript === 'wanted') {
    return box.replaceChildren(head(h('button', { class: 'quiet', onclick: () => call(path, { method: 'DELETE' }).then(refresh) }, 'Stop')),
      h('p', { class: 'hint', id: 'hearing', role: 'status' }, transcriptText(m.listening ?? { step: 'waiting' })));
  }
  if (!speech.installed) {
    return box.replaceChildren(head(), h('p', { class: 'hint' }, speech.missing));
  }
  const model = models().find(x => x.id === speech.model);
  if (!m.transcript || m.transcript === 'failed') {
    const note = model && !model.here ? ` The speech model is downloaded first, once (${bytes(model.size)}).` : '';
    return box.replaceChildren(head(), ...[m.transcript === 'failed' && h('p', { class: 'alert' }, m.transcript_error),
      h('p', { class: 'hint' }, `Turns what was said into text, ${hosted ? 'on this server' : 'on this computer'}.${note}`),
      h('button', { class: 'go', onclick: () => begin() }, m.transcript ? 'Try again' : 'Transcribe')].filter(Boolean));
  }
  // The language can be guessed wrong, so let it be set for this recording alone.
  const language = h('select', { 'aria-label': 'Spoken language' }, languageList(m.transcript_language ?? 'auto'));
  const again = h('details', { class: 'again' }, h('summary', {}, 'Transcribe again'),
    h('div', {}, !model?.language && language, h('button', { onclick: () => begin(model?.language ? { model: speech.model } : { model: speech.model, language: language.value }) }, 'Start')));
  if (m.transcript === 'empty') return box.replaceChildren(head(), h('p', { class: 'hint' }, 'No speech was found in this recording.'), again);
  if (model && !model.here) loadSpeech(); // it has just been downloaded
  const full = await call(path);
  if (!full || transcriptShown !== key || !box.isConnected) return;
  const who = { you: 'You', them: otherSide(m) };
  const rows = full.lines.map(x => h('li', { class: x.who || 'one' },
    h('button', { class: 'quiet at', onclick: () => { player.currentTime = x.start; player.play().catch(() => {}); } }, clock(x.start)),
    h('p', { dir: 'auto' }, x.who && h('b', {}, who[x.who]), x.text)));
  const copy = async () => {
    await navigator.clipboard.writeText(full.lines.map(x => `[${clock(x.start)}] ${x.who ? `${who[x.who]}: ` : ''}${x.text}`).join('\n\n'));
    toast('Transcript copied');
  };
  box.replaceChildren(head(h('button', { class: 'quiet', onclick: attempt(copy) }, 'Copy'), h('button', { class: 'quiet', onclick: () => download(m.id, 'transcript') }, 'Download')),
    h('ol', { class: 'lines' }, rows), again);
  let now = -1;
  follow = at => {
    let i = full.lines.findLastIndex(x => x.start <= at + 0.1);
    if (i === now) return;
    const was = rows[now]?.getBoundingClientRect(), seen = !was || (was.bottom > 0 && was.top < innerHeight);
    rows[now]?.removeAttribute('aria-current');
    now = i;
    rows[i]?.setAttribute('aria-current', 'true');
    // Keep up with the sound, unless the reader has scrolled somewhere else.
    if (i > 0 && was && seen && !player.paused) rows[i].scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  };
  follow(arriveAt || (player?.currentTime ?? 0));
  if (arriveAt) rows[now]?.scrollIntoView({ block: 'center' });
  arriveAt = 0;
}

async function drawDetail(m) {
  player = null;
  transcriptShown = null;
  if (!m) return $('#main').replaceChildren(back(), h('p', { class: 'empty' }, 'This recording doesn’t exist any more.'));
  const path = `/api/recordings/${m.id}`, call = attempt(api);
  const remove = async () => {
    if (!await confirmDelete(m)) return;
    if (player) { player.pause(); player.removeAttribute('src'); player.load(); } // let go of the file
    await call(path, { method: 'DELETE' });
    location.hash = '#/';
    refresh();
  };
  const reveal = !hosted && h('button', { onclick: () => call(`${path}/reveal`, { method: 'POST' }) }, isMac ? 'Show in Finder' : 'Show in folder');
  const trash = h('button', { class: 'danger quiet', onclick: remove }, 'Delete');
  const title = h('input', {
    class: 'title', 'aria-label': 'Title', maxlength: '200',
    onchange: () => { if (title.value.trim()) call(path, { method: 'PATCH', json: { title: title.value.trim() } }).then(refresh); else title.value = m.title; },
    onkeydown: e => e.key === 'Enter' && title.blur(),
  });
  title.value = m.title;
  const head = [back(), title, h('p', { class: 'facts', id: 'facts' }, factsOf(m))];

  if (m.status === 'error') {
    return $('#main').replaceChildren(...head, h('div', { class: 'alert' }, `${m.error} The original data is still on disk.`,
      h('button', { onclick: () => call(`${path}/retry`, { method: 'POST' }).then(refresh) }, 'Try again')), h('div', { class: 'actions' }, reveal, trash));
  }
  if (m.status !== 'ready') return $('#main').replaceChildren(...head, h('p', { id: 'progress', class: 'empty', role: 'status' }, statusText(m)));

  const mine = shown, full = await call(path);
  if (!full || shown !== mine) return;
  const media = player = h(m.video ? 'video' : 'audio', { preload: 'metadata', playsinline: '', poster: m.poster ? `${path}/file/poster` : null });
  load(m);
  const canvas = h('canvas', { class: 'wave', role: 'slider', tabindex: '0', 'aria-label': 'Position', 'aria-valuemin': '0', 'aria-valuemax': String(Math.round(m.duration)) });
  const at = h('span', { class: 'at' }, clock(0));
  const toggle = () => media.paused ? media.play().catch(() => {}) : media.pause();
  const play = h('button', { class: 'play', onclick: toggle }, 'Play');
  const paint = () => {
    wave(canvas, full.peaks, media.currentTime / m.duration);
    at.textContent = clock(media.currentTime);
    canvas.setAttribute('aria-valuenow', String(Math.round(media.currentTime)));
    canvas.setAttribute('aria-valuetext', clock(media.currentTime));
    follow?.(media.currentTime);
  };
  const seek = t => { media.currentTime = Math.max(0, Math.min(m.duration, t)); paint(); };
  const loop = () => {
    if (!media.isConnected) return media.pause();
    paint();
    if (!media.paused) requestAnimationFrame(loop);
  };
  media.onplay = () => { play.textContent = 'Pause'; loop(); };
  media.onpause = () => { play.textContent = 'Play'; };
  media.onseeked = paint;
  media.onclick = toggle;
  media.onerror = () => { if (media.getAttribute('src')) toast(media.dataset.file.startsWith('compressed') ? `${CANT_PLAY} Open it in Chrome or Edge, or convert it to MP4.` : 'This recording couldn’t be played.'); };
  canvas.onpointerdown = e => {
    const go = ev => { const r = canvas.getBoundingClientRect(); seek((ev.clientX - r.left) / r.width * m.duration); };
    canvas.setPointerCapture(e.pointerId);
    go(e);
    canvas.onpointermove = go;
    canvas.onpointerup = canvas.onpointercancel = () => { canvas.onpointermove = null; };
  };
  canvas.onkeydown = e => {
    const d = { ArrowLeft: -5, ArrowRight: 5, PageDown: -60, PageUp: 60 }[e.key];
    if (!d && e.key !== ' ') return;
    e.preventDefault();
    if (d) seek(media.currentTime + d); else toggle();
  };
  new ResizeObserver(paint).observe(canvas);

  const moments = h('div', { class: 'moments' });
  const saveNotes = debounce(() => call(path, { method: 'PATCH', json: { notes: notes.value } }).then(refresh), 600);
  const listMoments = () => moments.replaceChildren(...[...notes.value.matchAll(/\[((?:\d+:)?\d{1,2}:\d{2})\][ \t]*(.*)/g)].map(([, t, text]) =>
    h('button', { class: 'moment', onclick: () => { seek(t.split(':').reduce((s, x) => s * 60 + +x, 0)); media.play().catch(() => {}); } }, h('b', {}, t), text || 'Marked moment')));
  const notes = h('textarea', { class: 'notes', id: 'notes', placeholder: 'Nothing noted yet.', oninput: () => { saveNotes(); listMoments(); }, onblur: () => saveNotes.flush() });
  notes.value = m.notes;
  listMoments();
  const mark = () => {
    notes.value += `${notes.value && !notes.value.endsWith('\n') ? '\n' : ''}[${clock(media.currentTime)}] `;
    notes.focus();
    saveNotes();
    listMoments();
  };
  const actions = h('div', { class: 'actions', id: 'actions' });
  actions.always = [reveal, trash].filter(Boolean);

  $('#main').replaceChildren(...head, ...[
    m.recovered && h('p', { class: 'hint recovered' }, 'The recording window closed before you pressed stop. Everything up to that point was saved.'),
    media, h('div', { class: 'deck' }, canvas,
      full.peaks.length === 2 && h('p', { class: 'legend' }, h('span', { class: 'you' }, 'You'), h('span', { class: 'them' }, otherSide(m))),
      h('div', { class: 'transport' }, play,
      h('button', { onclick: () => seek(media.currentTime - 10), 'aria-label': 'Back 10 seconds' }, '−10 s'),
      h('button', { onclick: () => seek(media.currentTime + 10), 'aria-label': 'Forward 10 seconds' }, '+10 s'),
      h('span', { class: 'position' }, at, ` / ${clock(m.duration)}`),
      h('select', { 'aria-label': 'Speed', onchange: e => { media.playbackRate = +e.target.value; } }, [1, 1.25, 1.5, 2].map(x => h('option', { value: String(x) }, `${x}×`))),
      m.video && h('button', { onclick: () => media.requestFullscreen() }, 'Full screen'))),
    actions,
    h('div', { class: 'notes-head' }, h('label', { for: 'notes' }, 'Notes'), h('button', { class: 'quiet', onclick: mark }, 'Mark this moment')),
    moments, notes, h('section', { id: 'transcript', 'aria-label': 'Transcript' }),
  ].filter(Boolean));
  arriveAt = +location.hash.split('/')[3] || 0; // from a search result
  if (arriveAt) media.addEventListener('loadedmetadata', () => seek(+location.hash.split('/')[3]), { once: true });
  updateDetail(m);
  paint();
}

const confirmDelete = m => confirm(`Delete “${m.title}”?`, `The recording and its notes are removed ${hosted ? '' : 'from this computer '}for good.`, 'Keep it', 'Delete');
const CANT_PLAY = 'This browser can’t play compressed recordings.';
const confirmCompress = m => confirm(`Compress “${m.title}”?`, [
  'It will take up much less space, and look and sound nearly the same. Notes and transcript stay.',
  `The original${m.share ? ' and the MP4 copy are' : ' is'} replaced and can’t be brought back. Download it first if you want to keep it.`,
  document.createElement('video').canPlayType('video/webm; codecs="av01.0.08M.08, opus"') ? '' : `${CANT_PLAY} You would have to open it in Chrome or Edge, or convert it to MP4.`,
].join(' ').trim(), 'Cancel', 'Compress');
function confirm(question, text, no, yes) {
  const d = $('#confirm');
  d.querySelector('h2').textContent = question;
  d.querySelector('p').textContent = text;
  d.querySelector('[value=no]').textContent = no;
  d.querySelector('[value=yes]').textContent = yes;
  d.querySelector('[value=yes]').classList.toggle('danger', yes === 'Delete');
  d.returnValue = 'no';
  d.showModal();
  return new Promise(done => { d.onclose = () => done(d.returnValue === 'yes'); });
}

$('#sign-out').hidden = !hosted;
$('#signed-in').textContent = document.body.dataset.label ?? '';
listDevices();
drawRail();
refresh();
