// Unit tests for the extension's logic. The extension has no build step, so
// each script is evaluated as-is in a VM context with minimal browser stubs.
// Run: npm test

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const ROOT = new URL('../../extension/js/', import.meta.url);
const noop = () => {};
const listener = { addListener: noop, removeListener: noop };

function load(file, { location = 'https://www.youtube.com/watch?v=abc123', video = null, title = '' } = {}) {
  const url = new URL(location);
  const events = [];
  const ctx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    chrome: {
      runtime: { id: 'self', onMessage: listener, onInstalled: listener, sendMessage: noop, getManifest: () => ({ version: '0' }) },
      storage: { onChanged: listener, local: { get: async () => ({}), set: noop, remove: noop }, session: { get: async () => ({}), set: noop } },
      commands: { onCommand: listener },
      tabs: { query: async () => [], sendMessage: async () => ({}) },
    },
    setTimeout, clearTimeout, URLSearchParams, URL, AbortController, fetch: async () => { throw new Error('offline'); },
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    document: { hidden: false, title, querySelector: () => video },
    getComputedStyle: () => ({ position: 'fixed' }),  // the overlay, once its stylesheet is loaded
  });
  ctx.window = ctx;
  ctx.window.location = { href: url.href, hostname: url.hostname, pathname: url.pathname, search: url.search };
  ctx.window.dispatchEvent = (e) => events.push(e);
  vm.runInContext(readFileSync(new URL(file, ROOT), 'utf8'), ctx);
  return { ctx, events };
}

// ── session.js ─────────────────────────────────────────────────────────────

test('cueAt finds the last cue that started', () => {
  const { ctx } = load('session.js');
  const cues = [{ start: 1, end: 3 }, { start: 5, end: 9 }, { start: 8, end: 10 }];
  const at = (t) => ctx.SubtitleSession.cueAt(cues, t);
  assert.equal(at(0.5), null);
  assert.equal(at(2), cues[0]);
  assert.equal(at(4), cues[0]);  // started, caller checks the end
  assert.equal(at(8.5), cues[2]);  // newest started cue wins over a long one
});

test('videoId: YouTube id only on YouTube hosts; page identity elsewhere', () => {
  const id = (location, video = null) => load('session.js', { location, video }).ctx.SubtitleSession.videoId(video);
  assert.equal(id('https://www.youtube.com/watch?v=abc123&t=42s'), 'abc123');
  assert.equal(id('https://music.youtube.com/watch?v=xyz'), 'xyz');
  // Shorts, live and embeds are the same video as watch?v= (one cache entry)
  assert.equal(id('https://www.youtube.com/shorts/jdL68J2oprw', { duration: 59 }), 'jdL68J2oprw');
  assert.equal(id('https://www.youtube.com/live/6PNb0Jv6qbU?si=x'), '6PNb0Jv6qbU');
  assert.equal(id('https://www.youtube-nocookie.com/embed/0OIVIkmBdL8'), '0OIVIkmBdL8');
  assert.equal(id('https://youtu.be/0OIVIkmBdL8?t=30'), '0OIVIkmBdL8');
  // ?v= elsewhere is not a video id, and two sites never share an id
  assert.notEqual(id('https://site-a.com/watch?v=1'), '1');
  assert.notEqual(id('https://site-a.com/watch?v=1'), id('https://site-b.com/watch?v=1'));
  // content-selecting params matter, tracking/position params don't
  assert.notEqual(id('https://s.com/watch?id=1'), id('https://s.com/watch?id=2'));
  assert.equal(id('https://s.com/watch?id=1&utm_source=x&t=30'), id('https://s.com/watch?id=1'));
  // the media src (CDN tokens, blob: URLs) must not change the id
  assert.equal(id('https://s.com/v/9', { duration: 61.2, currentSrc: 'https://cdn/x.mp4?token=a' }),
               id('https://s.com/v/9', { duration: 61.2, currentSrc: 'blob:https://s.com/123' }));
});

test('the job carries the page title, without the YouTube count and suffix', () => {
  const title = (t) => load('session.js', { title: t }).ctx.SubtitleSession.pageTitle();
  assert.equal(title('(3) 周杰倫 Jay Chou【等你下課】 - YouTube'), '周杰倫 Jay Chou【等你下課】');
  assert.equal(title('(99+) Kun Anta - YouTube Music'), 'Kun Anta');
  assert.equal(title('Episode 4 - My Site'), 'Episode 4 - My Site');  // other sites: as is
  assert.equal(title(''), '');
});

test('snapshots merge, update and remove (hidden) segments', () => {
  const video = { currentTime: 2, duration: 100 };
  const { ctx, events } = load('session.js', { video });
  const s = new ctx.SubtitleSession();
  s.video = video;
  s.active = true;
  const seg = (id, start, end, text, extra = {}) => ({ id, start, end, text, translation: '', romaji: '', hidden: false, ...extra });
  s._apply({ status: 'transcribing', rev: 2, progress: { regions_done: 1, regions_total: 4 }, segments: [seg(2, 5, 7, 'b'), seg(1, 1, 3, 'a')] });
  assert.deepEqual([...s.cues].map((c) => c.text), ['a', 'b']);
  const shown = events.filter((e) => e.type === 'display-subtitle').pop();
  assert.equal(shown.detail.original, 'a');

  // translation arrives for the line on screen -> re-rendered
  s._apply({ status: 'translating', rev: 3, progress: {}, segments: [seg(1, 1, 3, 'a', { translation: 'A' })] });
  assert.equal(events.filter((e) => e.type === 'display-subtitle').pop().detail.english, 'A');

  // blacklisted -> removed and cleared from screen
  s._apply({ status: 'done', rev: 4, progress: {}, segments: [seg(1, 1, 3, 'a', { hidden: true })] });
  assert.deepEqual([...s.cues].map((c) => c.text), ['b']);
  assert.equal(events.filter((e) => e.type === 'display-subtitle').pop().detail.original, '');
  assert.equal(s.rev, 4);
});

test('a line stays readable for a short grace after it ends, not after a seek', () => {
  const video = { currentTime: 2 };
  const { ctx, events } = load('session.js', { video });
  const s = new ctx.SubtitleSession();
  s.video = video;
  s.active = true;
  s._apply({ status: 'done', rev: 1, progress: {}, segments: [{ id: 1, start: 1, end: 3, text: 'a', hidden: false }] });
  video.currentTime = 3.5;  // ended 0.5 s ago: keep it
  s._render();
  assert.equal(events.filter((e) => e.type === 'display-subtitle').pop().detail.original, 'a');
  video.currentTime = 0.2;  // seeked before it: clear
  s._render();
  assert.equal(events.filter((e) => e.type === 'display-subtitle').pop().detail.original, '');
});

// ── background.js ──────────────────────────────────────────────────────────

test('background only proxies known server paths', () => {
  const { ctx } = load('background.js');
  // top-level const is lexical, not a property of the context: evaluate it there
  const re = vm.runInContext('_ALLOWED_PATH', ctx);
  const ok = (p) => re.test(p);
  for (const p of ['/health', '/jobs', `/jobs/${'a'.repeat(32)}`, `/jobs/${'b'.repeat(32)}/export`,
    '/library', '/library/export', '/blacklist/add', '/model/switch', '/translation/health', '/cache/clear']) {
    assert.ok(ok(p), p);
  }
  for (const p of ['/', '/jobs/../health', '/jobs/xyz', '/admin', 'http://evil/x', '/health?x=1', '/blacklist/']) {
    assert.ok(!ok(p), p);
  }
});

test('a recreated job (after a 404) clears the old cues', async () => {
  const video = { currentTime: 2 };
  const { ctx, events } = load('session.js', { video });
  let body = null;
  ctx.chrome.runtime.sendMessage = (msg, cb) => {
    body = msg.request.body;
    cb({ ok: true, status: 200, data: { id: 'new', status: 'downloading', rev: 0, progress: {}, segments: [] } });
  };
  const s = new ctx.SubtitleSession();
  s.video = video;
  s.active = true;
  s.params = { video_id: 'abc123' };
  s._apply({ status: 'done', rev: 5, progress: {}, segments: [{ id: 1, start: 1, end: 3, text: 'old', hidden: false }] });
  await s._createJob();
  assert.equal(s.cues.length, 0);
  assert.equal(s.jobId, 'new');
  // where playback is, so a video resumed at 40:00 is transcribed from there first
  assert.equal(body.t, 2);
  assert.equal(body.video_id, 'abc123');
  assert.equal(events.filter((e) => e.type === 'display-subtitle').pop().detail.original, '');
});

// ── session.js: one-click start ──────────────────────────────────────────────

// A session whose server calls and helper commands come from `script`, with a
// fake clock (each 2 s wait advances it) so start-up timeouts run instantly.
function startupSession(script) {
  const { ctx, events } = load('session.js');
  vm.runInContext('globalThis.__now = 0; Date.now = () => globalThis.__now;', ctx);
  ctx.setTimeout = (fn, ms) => { ctx.__now += ms || 0; fn(); };
  const sent = [];
  ctx.chrome.runtime.sendMessage = (msg, cb) => {
    sent.push(msg.type === 'YUME' ? `YUME:${msg.cmd}` : `API:${msg.request.path}`);
    cb(script(msg, sent));
  };
  const s = new ctx.SubtitleSession();
  return { s, sent, events };
}
const offline = { ok: false, status: 0, data: { error: 'Yume server not reachable' } };

test('enable starts Yume through the helper and waits for it', async () => {
  let health = 0;
  const { s, sent, events } = startupSession((msg) => {
    if (msg.type === 'YUME') return msg.cmd === 'start' ? { ok: true, state: 'starting' } : { ok: true, state: 'starting', message: 'Loading the speech model…' };
    health++;
    if (health <= 3) return offline;
    if (health === 4) return { ok: true, status: 200, data: { status: 'loading' } };
    return { ok: true, status: 200, data: { status: 'ready' } };
  });
  await s._waitForServer(() => false);
  assert.deepEqual(sent, ['API:/health', 'YUME:start', 'API:/health', 'YUME:status', 'API:/health', 'YUME:status', 'API:/health', 'API:/health']);
  const msgs = events.filter((e) => e.type === 'display-status').map((e) => e.detail.message);
  assert.ok(msgs.includes('Starting Yume...'));
  assert.ok(msgs.some((m) => m.startsWith('Loading the speech model... (')));
});

test('without the helper, enable explains how to start Yume', async () => {
  const { s } = startupSession((msg) => (msg.type === 'YUME' ? { ok: false, unavailable: true } : offline));
  await assert.rejects(s._waitForServer(() => false), /START_YUME.*autostart on/);
});

test('a failed background start surfaces its error', async () => {
  const { s } = startupSession((msg) => {
    if (msg.type !== 'YUME') return offline;
    return msg.cmd === 'start' ? { ok: true, state: 'starting' } : { ok: true, state: 'stopped', last_error: 'no .gguf translation model' };
  });
  await assert.rejects(s._waitForServer(() => false), /Yume could not start: no \.gguf translation model/);
});

test('a server error other than "unreachable" is not masked by a start attempt', async () => {
  const { s, sent } = startupSession(() => ({ ok: false, status: 500, data: { error: 'boom' } }));
  await assert.rejects(s._waitForServer(() => false), /boom/);
  assert.ok(!sent.includes('YUME:start'));
});

test('polling tells the user when the server stops answering, and keeps polling', async () => {
  const { ctx, events } = load('session.js', { video: { currentTime: 0, duration: 60 } });
  ctx.chrome.runtime.sendMessage = (_msg, cb) => cb({ ok: false, status: 0, data: { error: 'not reachable' } });
  const s = new ctx.SubtitleSession();
  s.jobId = 'a'.repeat(32);
  let scheduled = 0;
  s._schedulePoll = () => { scheduled++; };
  for (let i = 0; i < 4; i++) await s._poll(s.generation);
  const msgs = events.filter((e) => e.type === 'display-status').map((e) => e.detail.message);
  assert.equal(msgs.filter((m) => /Lost contact/.test(m)).length, 1);  // said once, not every poll
  assert.equal(scheduled, 4);
});

test('"Lost contact" goes away once the server answers, not only at the next line', async () => {
  const seg = { id: 1, start: 1, end: 3, text: 'a', translation: 'A', hidden: false };
  const answers = {
    'the same server': () => ({ ok: true, status: 200, data: { status: 'done', rev: 1, progress: {}, segments: [] } }),
    'a restarted one': (msg) => (msg.request.method === 'POST'
      ? { ok: true, status: 200, data: { id: 'new', status: 'done', rev: 1, progress: {}, segments: [seg] } }
      : { ok: false, status: 404, data: {} }),
  };
  for (const [name, answer] of Object.entries(answers)) {
    const { ctx, events } = load('session.js');
    ctx.chrome.runtime.sendMessage = (_msg, cb) => cb({ ok: false, status: 0, data: {} });
    const s = new ctx.SubtitleSession();
    Object.assign(s, { video: { currentTime: 30, duration: 60 }, active: true, jobId: 'a', _schedulePoll: noop });
    s._apply({ status: 'done', rev: 1, progress: {}, segments: [seg] });
    const status = () => events.filter((e) => e.type === 'display-status').pop().detail.message;
    for (let i = 0; i < 3; i++) await s._poll(s.generation);
    s._render();  // playback goes on, in a gap between lines: the message stays
    assert.match(status(), /Lost contact/);
    ctx.chrome.runtime.sendMessage = (msg, cb) => cb(answer(msg));
    await s._poll(s.generation);
    assert.equal(status(), '', name);
  }
});

test('a Yume that stopped is reported as such, and polling ends', async () => {
  const { ctx, events } = load('session.js', { video: { currentTime: 0, duration: 60 } });
  ctx.chrome.runtime.sendMessage = (msg, cb) => cb(msg.type === 'YUME'
    ? { ok: true, state: 'stopped', last_error: 'Whisper (exit code 1) stopped unexpectedly' }
    : { ok: false, status: 0, data: { error: 'not reachable' } });
  const s = new ctx.SubtitleSession();
  s.jobId = 'a'.repeat(32);
  let scheduled = 0;
  s._schedulePoll = () => { scheduled++; };
  for (let i = 0; i < 3; i++) await s._poll(s.generation);
  const errors = events.filter((e) => e.type === 'display-error').map((e) => e.detail.message);
  assert.deepEqual(errors, ['Whisper (exit code 1) stopped unexpectedly — press Turn subtitles on in the Yume popup to start it again']);
  assert.equal(scheduled, 2);  // the two polls before it gave up
});

test('after a session error, Enable starts a new session', async () => {
  const onMessage = [];
  const listeners = {};
  const sessions = [];
  const video = { readyState: 1, getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  const ctx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    chrome: {
      runtime: { id: 'self', onMessage: { addListener: (f) => onMessage.push(f) } },
      storage: { onChanged: { addListener: noop } },
    },
    setTimeout: noop, setInterval: noop, clearTimeout: noop, URL,
    SubtitleWindow: class { resetProgress() {} hideProgress() {} updateStatus() {} showError() {} close() {} },
    SubtitleSession: class {
      constructor() { this.stopped = false; sessions.push(this); }
      start() { return Promise.resolve(true); }
      stop() { this.stopped = true; }
    },
    document: { querySelectorAll: () => [video], contains: () => true, addEventListener: noop },
  });
  ctx.window = ctx;
  ctx.window.location = { href: 'https://www.youtube.com/watch?v=a' };
  ctx.window.addEventListener = (name, fn) => { (listeners[name] ||= []).push(fn); };
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), ctx);
  const send = (action) => new Promise((resolve) => { onMessage[0]({ action }, {}, resolve); });

  assert.equal((await send('TOGGLE_SUBTITLES')).active, true);
  listeners['display-error'].forEach((fn) => fn({ detail: { message: 'Yume stopped' } }));
  assert.equal(sessions[0].stopped, true);
  assert.equal((await send('TOGGLE_SUBTITLES')).active, true);  // used to stop, and need a second press
  assert.equal(sessions.length, 2);
});

test('a job whose every region failed is reported, not shown as "no vocals"', () => {
  const { ctx, events } = load('session.js', { video: { currentTime: 0, duration: 60 } });
  const s = new ctx.SubtitleSession();
  s._apply({ status: 'done', rev: 1, progress: { regions_total: 3, regions_done: 3, regions_failed: 3 }, segments: [] });
  const last = events.filter((e) => e.type === 'display-status').pop().detail;
  assert.match(last.message, /Transcription failed/);
  assert.equal(last.type, 'error');
});

test('a positive timing offset shows lines LATER (as the popup says)', () => {
  const video = { currentTime: 10.5, duration: 60 };
  const { ctx, events } = load('session.js', { video });
  const s = new ctx.SubtitleSession();
  s.video = video;
  s.active = true;
  const seg = (id, start, end, text) => ({ id, start, end, text, translation: '', romaji: '', hidden: false });
  s._apply({ status: 'done', rev: 2, progress: {}, segments: [seg(1, 5, 10, 'first'), seg(2, 10, 15, 'second')] });
  const shown = () => events.filter((e) => e.type === 'display-subtitle').pop().detail.original;
  assert.equal(shown(), 'second');
  s.timingOffset = 1;  // +1 s = later: at 10.5 s the line due at 10 s is still 0.5 s away
  s._render(true);
  assert.equal(shown(), 'first');
});

test('refresh() polls right away (blacklist edits show at once)', () => {
  const { ctx } = load('session.js');
  const s = new ctx.SubtitleSession();
  const polls = [];
  s._schedulePoll = (delay) => polls.push(delay);
  s.refresh();
  assert.deepEqual(polls, []);  // not running: nothing to refresh
  s.active = true;
  s.jobId = 'a'.repeat(32);
  s.refresh();
  assert.deepEqual(polls, [0]);
});

test('seeking into an uncovered region shows progress and polls at once; covered gaps stay empty', () => {
  const video = { currentTime: 2, duration: 100 };
  const { ctx, events } = load('session.js', { video });
  const s = new ctx.SubtitleSession();
  s.video = video;
  s.active = true;
  s.jobId = 'a'.repeat(32);
  const polls = [];
  s._schedulePoll = (delay) => polls.push(delay);

  s._apply({
    status: 'transcribing', rev: 1,
    progress: { regions_done: 1, regions_total: 4, covered: [[0, 25]] },
    segments: [{ id: 1, start: 1, end: 3, text: 'hello', translation: 'hi', romaji: '', hidden: false }],
  });
  events.length = 0;

  // Quiet moment inside a covered region: no line, no "Transcribing..." box
  video.currentTime = 10;
  s._render();
  assert.equal(events.filter((e) => e.type === 'display-subtitle').pop().detail.original, '');
  assert.deepEqual(events.filter((e) => e.type === 'display-status'), []);

  // Seek ahead to 60 s (not covered yet): tells the user and nudges the server
  video.currentTime = 60;
  s._onSeek();
  assert.deepEqual(polls, [0]);
  const waiting = events.filter((e) => e.type === 'display-status').pop().detail;
  assert.deepEqual([waiting.message, waiting.type], ['Transcribing...', 'loading']);

  // That region finishes with no vocals (instrumental): clears the waiting status
  events.length = 0;
  s._apply({
    status: 'transcribing', rev: 2,
    progress: { regions_done: 2, regions_total: 4, covered: [[0, 25], [50, 75]] },
    segments: [],
  });
  const cleared = events.filter((e) => e.type === 'display-status').pop().detail;
  assert.deepEqual([cleared.message, cleared.type], ['', 'info']);
});

// ── content.js: start / stop ordering ────────────────────────────────────────

test('Enable pressed twice while the video loads runs ONE session; Disable during the wait wins', async () => {
  const sessions = [];
  const onMessage = [];
  let videos = [];  // what document.querySelectorAll('video') returns
  const video = { readyState: 4, getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  const timers = [];
  const ctx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    chrome: {
      runtime: { id: 'self', onMessage: { addListener: (f) => onMessage.push(f) } },
      storage: { onChanged: listener },
    },
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    setInterval: noop, clearTimeout: noop, URL,
    SubtitleWindow: class { resetProgress() {} hideProgress() {} updateStatus() {} showError() {} close() {} },
    SubtitleSession: class {
      constructor() { this.stopped = false; sessions.push(this); }
      start() { return new Promise(noop); }  // still waiting for the server
      stop() { this.stopped = true; }
    },
    document: { querySelectorAll: () => videos, contains: (v) => videos.includes(v), addEventListener: noop },
  });
  ctx.window = ctx;
  ctx.window.location = { href: 'https://www.youtube.com/watch?v=a' };
  ctx.window.addEventListener = noop;
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), ctx);
  const send = (action) => new Promise((resolve) => { onMessage[0]({ action }, {}, resolve); });
  const flushTimers = async () => { for (let i = 0; i < 5; i++) { const t = timers.splice(0); t.forEach((f) => f()); await new Promise((r) => setImmediate(r)); } };

  // 1) two starts overlap while no video is ready yet
  const first = send('TOGGLE_SUBTITLES');
  await new Promise((r) => setImmediate(r));
  videos = [video];
  await flushTimers();
  await first;
  const live = sessions.filter((s) => !s.stopped);
  assert.equal(live.length, 1);

  // 2) Disable while a start waits for the video: nothing starts afterwards
  await send('TOGGLE_SUBTITLES');  // stop the running one
  videos = [];  // the page swaps its player: the next start has to wait for one
  const before = sessions.length;
  const pending = send('TOGGLE_SUBTITLES');  // start: waiting for a video
  await new Promise((r) => setImmediate(r));
  await send('TOGGLE_SUBTITLES');  // the user changes their mind
  videos = [video];
  await flushTimers();
  await Promise.race([pending, new Promise((r) => setTimeout(r, 50))]);
  assert.equal(sessions.filter((s) => !s.stopped).length, 0);
  assert.equal(sessions.length, before);  // the cancelled start never created a session
});

test('a new video that waits for play after a navigation is followed, not called missing', async () => {
  const sessions = [];
  const statuses = [];
  const errors = [];
  const onMessage = [];
  const listeners = {};
  const timers = [];
  const video = { readyState: 4, getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  let videos = [video];
  const ctx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    chrome: {
      runtime: { id: 'self', onMessage: { addListener: (f) => onMessage.push(f) } },
      storage: { onChanged: listener },
    },
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    setInterval: noop, clearTimeout: noop, URL, URLSearchParams,
    SubtitleWindow: class {
      resetProgress() {} hideProgress() {} updateSubtitle() {} close() {}
      updateStatus(m) { statuses.push(m); }
      showError(m) { errors.push(m); }
    },
    SubtitleSession: class {
      constructor() { this.stopped = false; sessions.push(this); }
      start() { return new Promise(noop); }
      stop() { this.stopped = true; }
    },
    document: { title: 'a', querySelectorAll: () => videos, contains: (v) => videos.includes(v), addEventListener: noop },
  });
  ctx.window = ctx;
  ctx.window.location = { href: 'https://www.youtube.com/watch?v=a', hostname: 'www.youtube.com', pathname: '/watch', search: '?v=a' };
  ctx.window.addEventListener = (name, fn) => { (listeners[name] ||= []).push(fn); };
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), ctx);
  const send = (action) => new Promise((resolve) => { onMessage[0]({ action }, {}, resolve); });
  const runTimers = async (rounds) => {
    for (let i = 0; i < rounds; i++) { timers.splice(0).forEach((f) => f()); await new Promise((r) => setImmediate(r)); }
  };

  await send('TOGGLE_SUBTITLES');
  // The next video in a playlist: the browser would not autoplay it, so it loads nothing
  const next = { readyState: 0, getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  videos = [next];
  ctx.window.location = { href: 'https://www.youtube.com/watch?v=b', hostname: 'www.youtube.com', pathname: '/watch', search: '?v=b' };
  listeners['yt-navigate-finish'].forEach((fn) => fn());
  ctx.document.title = 'b';  // YouTube changes the title after the URL
  await runTimers(60);  // 30 s of the video sitting at 0:00
  assert.deepEqual(errors, []);
  assert.ok(statuses.includes('Waiting for the video: press play if it is paused'));
  assert.equal(sessions.filter((s) => !s.stopped).length, 0);

  next.readyState = 4;  // play pressed
  await runTimers(3);
  assert.equal(sessions.filter((s) => !s.stopped).length, 1);
  assert.deepEqual(errors, []);
});

test('after a navigation to a page without a video, Yume still says so', async () => {
  const errors = [];
  const onMessage = [];
  const listeners = {};
  const timers = [];
  const video = { readyState: 4, getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  let videos = [video];
  const ctx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    chrome: {
      runtime: { id: 'self', onMessage: { addListener: (f) => onMessage.push(f) } },
      storage: { onChanged: listener },
    },
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    setInterval: noop, clearTimeout: noop, URL, URLSearchParams,
    SubtitleWindow: class { resetProgress() {} hideProgress() {} updateSubtitle() {} updateStatus() {} close() {} showError(m) { errors.push(m); } },
    SubtitleSession: class { start() { return new Promise(noop); } stop() {} },
    document: { title: 'a', querySelectorAll: () => videos, contains: (v) => videos.includes(v), addEventListener: noop },
  });
  ctx.window = ctx;
  ctx.window.location = { href: 'https://www.youtube.com/watch?v=a', hostname: 'www.youtube.com', pathname: '/watch', search: '?v=a' };
  ctx.window.addEventListener = (name, fn) => { (listeners[name] ||= []).push(fn); };
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), ctx);
  await new Promise((resolve) => { onMessage[0]({ action: 'TOGGLE_SUBTITLES' }, {}, resolve); });
  videos = [{ readyState: 0, getBoundingClientRect: () => ({ width: 320, height: 180 }) }];  // a preview
  // Not a list page: there Yume rests until the next video (tests/e2e)
  ctx.window.location = { href: 'https://www.youtube.com/account', hostname: 'www.youtube.com', pathname: '/account', search: '' };
  listeners['yt-navigate-finish'].forEach((fn) => fn());
  ctx.document.title = 'YouTube';
  for (let i = 0; i < 30; i++) { timers.splice(0).forEach((f) => f()); await new Promise((r) => setImmediate(r)); }
  assert.equal(errors.length, 1);
  assert.match(errors[0], /No video found/);
});

test('a custom stream URL is kept when a setting restarts the job, and dropped at the next video', async () => {
  const video = { readyState: 4, duration: 60, currentTime: 0, addEventListener: noop, removeEventListener: noop,
    getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  const { ctx } = load('session.js', { location: 'https://site.example/one' });
  const jobs = [];
  const onMessage = [];
  const onStorage = new Set();
  const listeners = {};
  const timers = [];
  let store = { settings: { targetLanguage: 'English' }, customStreamUrl: 'https://cdn.example/a.m3u8' };
  Object.assign(ctx.chrome.runtime, {
    onMessage: { addListener: (f) => onMessage.push(f) },
    sendMessage: (msg, cb) => {
      const { path, method, body } = msg.request || {};
      if (path === '/jobs' && method === 'POST') jobs.push(body);
      cb?.({ ok: true, status: 200, data: { id: 'a', status: path === '/health' ? 'ready' : 'downloading', rev: 0, progress: {}, segments: [] } });
    },
  });
  ctx.chrome.storage = {
    onChanged: { addListener: (f) => onStorage.add(f), removeListener: (f) => onStorage.delete(f) },
    local: { get: async () => ({ ...store }), remove: (k) => { delete store[k]; } },
  };
  Object.assign(ctx, {
    setTimeout: (fn) => timers.push(fn), setInterval: noop, clearTimeout: noop,
    SubtitleWindow: class { resetProgress() {} hideProgress() {} updateStatus() {} updateSubtitle() {} showError() {} close() {} },
    addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
  });
  Object.assign(ctx.document, { querySelectorAll: () => [video], contains: () => true, addEventListener: noop });
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), ctx);
  const settle = async () => { for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r)); };
  const setTarget = async (targetLanguage) => {
    const oldValue = store.settings;
    store = { ...store, settings: { targetLanguage } };
    [...onStorage].forEach((f) => f({ settings: { oldValue, newValue: store.settings } }));
    await settle();
  };

  onMessage[0]({ action: 'TOGGLE_SUBTITLES' }, {}, noop);
  await settle();
  await setTarget('French');
  await setTarget('German');  // and again: it is not only the first restart
  assert.deepEqual(jobs.map((j) => [j.target, j.stream_url]), [
    ['English', 'https://cdn.example/a.m3u8'], ['French', 'https://cdn.example/a.m3u8'], ['German', 'https://cdn.example/a.m3u8'],
  ]);
  // The next video uses its own page, also when a setting changes before its restart
  ctx.location = { href: 'https://site.example/two', hostname: 'site.example', pathname: '/two', search: '' };
  listeners.popstate.forEach((fn) => fn());
  timers.splice(0).forEach((fn) => fn());
  await setTarget('Spanish');
  assert.equal(jobs.at(-1).url, 'https://site.example/two');
  assert.equal(jobs.at(-1).stream_url, undefined);
});

// ── keyboard shortcuts, Ctrl + wheel, toolbar badge ────────────────────────

// The three content scripts together on a page with a video, only the window's DOM missing
function tabWithWindow(settings) {
  const video = { readyState: 4, duration: 60, currentTime: 0, addEventListener: noop, removeEventListener: noop,
    getBoundingClientRect: () => ({ width: 640, height: 360 }) };
  const { ctx } = load('session.js', { video });
  const tab = { jobs: [], messages: [], states: [], listeners: {}, store: { settings } };
  const onStorage = new Set();
  let onMessage;
  Object.assign(ctx.chrome.runtime, {
    onMessage: { addListener: (f) => { onMessage = f; } },
    sendMessage: (msg, cb) => {
      if (msg.type === 'SUBTITLE_STATE') tab.states.push([msg.active, msg.error]);
      const { path, method, body } = msg.request || {};
      if (path === '/jobs' && method === 'POST') tab.jobs.push(body);
      cb?.({ ok: true, status: 200, data: { id: 'a', status: path === '/health' ? 'ready' : 'downloading', rev: 0, progress: {}, segments: [] } });
    },
  });
  ctx.chrome.storage = {
    onChanged: { addListener: (f) => onStorage.add(f), removeListener: (f) => onStorage.delete(f) },
    local: {
      get: async () => ({ ...tab.store }), remove: noop,
      set: async (o) => {
        const oldValue = tab.store.settings;
        tab.store = { ...tab.store, ...o };
        [...onStorage].forEach((f) => f({ settings: { oldValue, newValue: o.settings } }));
      },
    },
  };
  Object.assign(ctx, {
    setTimeout: noop, setInterval: noop, clearTimeout: noop,
    addEventListener: (name, fn) => { (tab.listeners[name] ||= []).push(fn); },
  });
  Object.assign(ctx.document, { querySelectorAll: () => [video], contains: () => true, addEventListener: noop, removeEventListener: noop });
  vm.runInContext(readFileSync(new URL('subtitle-window.js', ROOT), 'utf8'), ctx);
  Object.assign(ctx.SubtitleWindow.prototype, {
    create: noop, attachEventListeners: noop, showMessage: (m) => tab.messages.push(m),
  });
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), ctx);
  const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
  tab.send = async (...messages) => { for (const m of messages) onMessage(m, {}, noop); await settle(); };
  return tab;
}

// What the manifest's commands send to the page
async function shortcutMessages() {
  const { ctx } = load('background.js');
  const sent = [];
  ctx.chrome.tabs = { query: async () => [{ id: 3 }], sendMessage: async (id, m) => { sent.push(m); } };
  const { commands } = JSON.parse(readFileSync(new URL('../manifest.json', ROOT), 'utf8'));
  for (const name of Object.keys(commands)) await ctx.onShortcut(name);
  return { commands, sent, byName: Object.fromEntries(Object.keys(commands).map((name, i) => [name, sent[i]])) };
}

test('every keyboard command in the manifest reaches the page, and Chrome accepts their keys', async () => {
  const { commands, sent } = await shortcutMessages();
  assert.deepEqual(Object.keys(commands), ['toggle-subtitles', 'subtitles-earlier', 'subtitles-later', 'toggle-translation']);
  assert.equal(sent.length, 4);
  assert.equal(new Set(sent.map((m) => JSON.stringify(m))).size, sent.length);
  const keys = Object.values(commands).map((c) => c.suggested_key.default);
  assert.ok(keys.length <= 4 && new Set(keys).size === keys.length, 'at most 4 suggested keys, all different');
  for (const k of keys) assert.match(k, /^Alt\+([A-Z]|Comma|Period)$/);  // Ctrl+Alt is AltGr
});

test('the timing shortcuts move the stored offset, within the popup\'s range, and say where it is', async () => {
  const { byName: { 'subtitles-earlier': earlier, 'subtitles-later': later } } = await shortcutMessages();
  const tab = tabWithWindow({ timingOffset: 0, windowTitle: 'Mine' });
  await tab.send(later);  // subtitles are off here
  assert.equal(tab.store.settings.timingOffset, 0);
  await tab.send({ action: 'TOGGLE_SUBTITLES' });
  await tab.send(later, later);  // pressed twice quickly: both count
  assert.equal(tab.store.settings.timingOffset, 6);
  assert.equal(tab.store.settings.windowTitle, 'Mine');
  await tab.send(earlier, earlier, earlier);
  assert.deepEqual(tab.messages, ['Subtitles 0.3 s later', 'Subtitles 0.6 s later', 'Subtitles 0.3 s later', 'Subtitles on time', 'Subtitles 0.3 s earlier']);
  await tab.send(...Array(12).fill(earlier));
  assert.equal(tab.store.settings.timingOffset, -30);
  assert.equal(tab.jobs.length, 1);
});

test('hiding the translation keeps the job; showing it starts one only if it was made without', async () => {
  const { byName: { 'toggle-translation': toggle } } = await shortcutMessages();
  const on = tabWithWindow({ targetLanguage: 'French' });
  await on.send({ action: 'TOGGLE_SUBTITLES' });
  await on.send(toggle);
  assert.equal(on.store.settings.showEnglish, false);
  await on.send(toggle);
  assert.equal(on.store.settings.showEnglish, true);
  assert.deepEqual(on.messages, ['Translation hidden', 'Translation shown']);
  assert.deepEqual(on.jobs.map((j) => j.target), ['French']);

  const off = tabWithWindow({ targetLanguage: 'French', showEnglish: false });
  await off.send({ action: 'TOGGLE_SUBTITLES' });
  await off.send(toggle);
  assert.deepEqual(off.jobs.map((j) => j.target), ['', 'French']);
});

test('Ctrl + wheel resizes the three lines together within the popup\'s limits, and saves once', async () => {
  const { ctx } = load('subtitle-window.js');
  const timers = new Map();
  ctx.setTimeout = (fn) => { timers.set(timers.size + 1, fn); return timers.size; };
  ctx.clearTimeout = (id) => timers.delete(id);
  const saves = [];
  Object.assign(ctx.chrome.storage.local, { get: async () => ({ settings: { windowTitle: 'Mine' } }), set: async (o) => { saves.push({ ...o.settings }); } });
  const els = {};
  const w = Object.assign(Object.create(ctx.SubtitleWindow.prototype), {
    settings: {}, element: { style: {}, querySelector: (sel) => (els[sel] ??= { style: {} }) },
  });
  const sizes = () => ['original', 'romaji', 'english'].map((n) => els[`.subtitle-${n}`]?.style.fontSize);
  const wheel = (deltaY, ctrlKey = true) => {
    let prevented = false;
    w.resizeText({ deltaY, ctrlKey, preventDefault: () => { prevented = true; } });
    return prevented;
  };
  assert.equal(wheel(-100, false), false);  // the plain wheel is the page's
  assert.deepEqual(sizes(), [undefined, undefined, undefined]);
  assert.equal(wheel(-100), true);
  assert.deepEqual(sizes(), ['20px', '14px', '15px']);
  for (let i = 0; i < 10; i++) wheel(-4);  // a trackpad pinch: many small moves, one step
  assert.deepEqual(sizes(), ['21px', '15px', '16px']);
  for (let i = 0; i < 40; i++) wheel(100);
  assert.deepEqual(sizes(), ['16px', '10px', '11px']);  // the romaji is as small as it gets
  for (let i = 0; i < 40; i++) wheel(-100);
  assert.deepEqual(sizes(), ['33px', '27px', '28px']);
  assert.equal(timers.size, 1);
  timers.values().next().value();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(saves, [{ windowTitle: 'Mine', originalFontSize: 33, romajiFontSize: 27, translationFontSize: 28 }]);

  // The limits are the popup's own
  const html = readFileSync(new URL('../popup.html', ROOT), 'utf8');
  for (const [, name, size, , min, max] of vm.runInContext('LINE_STYLES', ctx)) {
    assert.match(html, new RegExp(`id="${name}FontSize"[^>]* min="${min}" max="${max}" value="${size}"`));
  }
});

test('the toolbar badge says when subtitles are on in a tab, and when they failed', async () => {
  const { ctx } = load('background.js');  // a worker just started: it knows nothing of the tab
  let receive;
  ctx.chrome.runtime.onMessage = { addListener: (f) => { receive = f; } };
  const badge = {};
  ctx.chrome.action = {
    setBadgeText: async ({ tabId, text }) => { badge[tabId] = { ...badge[tabId], text }; },
    setBadgeBackgroundColor: async ({ tabId, color }) => { badge[tabId] = { ...badge[tabId], color }; },
  };
  vm.runInContext(`{ ${readFileSync(new URL('background.js', ROOT), 'utf8')} }`, ctx);
  const report = (active, error = '') => receive({ type: 'SUBTITLE_STATE', active, error }, { id: 'self', tab: { id: 7 } }, noop);
  report(true);
  const on = badge[7];
  assert.equal(on.text, 'on');
  report(false, 'Yume stopped');
  assert.equal(badge[7].text, '!');
  assert.notEqual(badge[7].color, on.color);
  report(false);
  assert.equal(badge[7].text, '');
  assert.deepEqual(Object.keys(badge), ['7']);
});

test('the page reports subtitles on, off, and again when the browser brings it back', async () => {
  const tab = tabWithWindow({});
  await tab.send({ action: 'TOGGLE_SUBTITLES' });
  assert.deepEqual(tab.states, [[true, '']]);
  tab.listeners.pageshow.forEach((fn) => fn({ persisted: false }));  // an ordinary load
  assert.equal(tab.states.length, 1);
  tab.listeners.pageshow.forEach((fn) => fn({ persisted: true }));
  assert.deepEqual(tab.states[1], [true, '']);
  await tab.send({ action: 'TOGGLE_SUBTITLES' });
  assert.deepEqual(tab.states.at(-1), [false, '']);
});

// ── popup.js ───────────────────────────────────────────────────────────────

// The popup's settings form against fake controls (ids, min/max as in popup.html)
function loadPopup({ onMessage = listener, onStorage = listener } = {}) {
  const controls = {};
  const control = (id, init = {}) => {
    if (controls[id]) return Object.assign(controls[id], init);
    const handlers = {};
    const attrs = {};
    const classes = new Set();
    return (controls[id] = {
      value: '', checked: false, min: '', max: '', textContent: '', className: '', style: {}, dataset: {},
      attrs,
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      addEventListener(ev, fn) { (handlers[ev] ||= []).push(fn); },
      dispatch(ev, e = {}) { for (const fn of handlers[ev] || []) fn(e); },
      classList: {
        add: (...cs) => cs.forEach((c) => classes.add(c)),
        remove: (...cs) => cs.forEach((c) => classes.delete(c)),
        toggle: (c, on = !classes.has(c)) => (on ? (classes.add(c), true) : (classes.delete(c), false)),
        contains: (c) => classes.has(c) || String(controls[id].className || '').split(/\s+/).includes(c),
      },
      ...init,
    });
  };
  let stored = {};
  const ctx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    chrome: {
      runtime: { sendMessage: noop, onMessage, getManifest: () => ({ version: '0' }) },
      storage: {
        onChanged: onStorage,
        local: {
          get: async (_k, cb) => { const r = { settings: stored }; cb?.(r); return r; },
          set: async (o) => { if ('settings' in o) stored = o.settings; },
        },
      },
    },
    document: {
      documentElement: { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } },
      addEventListener: noop, getElementById: (id) => control(id), querySelectorAll: () => [],
    },
    setInterval: noop, clearInterval: noop, setTimeout, clearTimeout, URL,
  });
  vm.runInContext(readFileSync(new URL('../popup.js', ROOT), 'utf8'), ctx);
  control('glassBlur', { min: '0', max: '40' });
  control('glassRadius', { min: '0', max: '40' });
  control('originalFontSize', { min: '12', max: '36' });
  control('timingOffset', { min: '-30', max: '30' });
  control('showRomaji', { closest: () => null });
  return { ctx, controls, stored: () => stored, setStored: (s) => { stored = s; } };
}

test('popup settings: a saved form loads back the same', async () => {
  const { ctx, controls, stored, setStored } = loadPopup();
  await ctx.loadSettings();  // nothing stored: the defaults
  assert.equal(controls.showEnglish.checked, true);
  assert.equal(controls.showRomaji.checked, false);
  assert.equal(controls.windowTitle.value, 'Yume');
  controls.glassBlur.value = '0';  // no blur: was saved as 18
  controls.glassRadius.value = '0';
  controls.showRomaji.checked = true;
  controls.windowTitle.value = '';  // cleared: back to the default
  await ctx.saveSettings(false);
  assert.equal(stored().glassBlur, 0);
  assert.equal(stored().glassRadius, 0);
  assert.equal(stored().showRomaji, true);
  assert.equal(stored().windowTitle, 'Yume');
  assert.equal(stored().whisperPort, undefined);  // the port is saved by savePorts
  setStored({ ...stored(), showEnglish: false });
  await ctx.loadSettings();
  assert.equal(controls.glassBlur.value, 0);
  assert.equal(controls.showEnglish.checked, false);
  assert.equal(controls.glassBlurVal.textContent, '0px');
});

test('popup settings: typed numbers are kept inside the control range', async () => {
  const { ctx, controls, stored } = loadPopup();
  await ctx.loadSettings();
  controls.originalFontSize.value = '0';
  await ctx.saveSettings(false);
  assert.equal(stored().originalFontSize, 12);
  controls.originalFontSize.value = '99';
  await ctx.saveSettings(false);
  assert.equal(stored().originalFontSize, 36);
  controls.originalFontSize.value = '';
  await ctx.saveSettings(false);
  assert.equal(stored().originalFontSize, 19);  // empty: the default
});

test('a server notice (wrong language picked) is sent once, and cleared', () => {
  const { ctx, events } = load('session.js');
  const s = new ctx.SubtitleSession();
  const snap = { status: 'transcribing', segments: [], progress: {}, rev: 1, notice: 'This video sounds like English' };
  s._apply(snap);
  const notices = () => events.filter((e) => e.type === 'display-notice').map((e) => e.detail.message);
  assert.deepEqual(notices(), ['This video sounds like English']);
  s._apply({ ...snap, rev: 2, segments: [{ id: 1, start: 0, end: 2, text: 'x' }] });
  assert.deepEqual(notices(), ['This video sounds like English']);  // not repeated once lines arrive
  s._apply({ ...snap, rev: 3, notice: '' });
  assert.deepEqual(notices(), ['This video sounds like English', '']);
});

test('the wrong-language notice has a button that picks the language heard; other notices have none', async () => {
  const { ctx: page, events } = load('session.js');
  const s = new page.SubtitleSession();
  s._apply({ status: 'transcribing', segments: [], progress: {}, rev: 1, notice: 'This video sounds like Korean', heard_language: 'ko' });
  const { message, language } = events.find((e) => e.type === 'display-notice').detail;

  const { ctx } = load('subtitle-window.js');
  let store = { settings: { sourceLanguage: 'ja', windowTitle: 'Mine' } };
  Object.assign(ctx.chrome.storage.local, { get: async () => store, set: async (o) => { store = { ...store, ...o }; } });
  const els = {};
  const el = (sel) => (els[sel] ??= { style: {}, textContent: '' });
  const w = Object.assign(Object.create(ctx.SubtitleWindow.prototype), { settings: {}, element: { querySelector: el } });
  const button = el('.notice-switch');
  w.showNotice(message, language);
  assert.deepEqual([button.style.display, button.textContent], ['', 'Switch to Korean']);
  button.onclick();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual({ ...store.settings }, { sourceLanguage: 'ko', windowTitle: 'Mine' });
  assert.deepEqual([button.style.display, el('.subtitle-notice').style.display], ['none', 'none']);  // answered

  w.showNotice('The translator is down', '');
  assert.deepEqual([button.style.display, el('.subtitle-notice').style.display], ['none', '']);
});

test('the notice stays on screen while lines play (a status is hidden then)', () => {
  const { ctx } = load('subtitle-window.js');
  const els = {};
  const el = (sel) => (els[sel] ??= { style: {}, textContent: '', className: '', classList: { remove: noop } });
  const w = Object.assign(Object.create(ctx.SubtitleWindow.prototype), {
    settings: {}, isPlaying: false, element: { style: {}, querySelector: el },
  });
  w.updateSubtitle('原文', 'Line', '');
  w.showNotice('This video sounds like English');
  w.updateSubtitle('次', 'Next line', '');
  assert.equal(el('.subtitle-notice').style.display, '');
  assert.equal(el('.subtitle-notice').textContent, 'This video sounds like English');
  w.resetProgress();  // the next video
  assert.equal(el('.subtitle-notice').style.display, 'none');
});

// ── subtitle-window.js ─────────────────────────────────────────────────────

test('the badge says what is happening, not "Listening 1/1", while the preview waits for the rest', () => {
  const { ctx } = load('subtitle-window.js');
  const badge = { style: {}, textContent: '', title: '', className: '', classList: { contains: () => false } };
  const w = Object.assign(Object.create(ctx.SubtitleWindow.prototype), {
    settings: {}, element: { querySelector: () => badge },
  });
  // The stream preview installs one provisional region before the plan exists
  w.updateChunkProgress({ done: 1, total: 1, status: 'separating' });
  assert.equal(badge.textContent, 'Separating…');
  w.updateChunkProgress({ done: 1, total: 1, status: 'downloading' });
  assert.equal(badge.textContent, 'Downloading…');
  w.updateChunkProgress({ done: 2, total: 8, status: 'transcribing' });
  assert.equal(badge.textContent, 'Listening 2/8');
});

test('window colours keep a 00 channel (pure black was drawn as #08080c)', () => {
  const { ctx } = load('subtitle-window.js');
  assert.equal(ctx.windowStyle({ windowBgColor: '#000000', windowOpacity: 100 }).background, 'rgba(0, 0, 0, 1)');
  assert.equal(ctx.windowStyle({ windowBgColor: '#ff8000', glassEnabled: true }).background, 'rgba(255, 128, 0, 0.45)');
  assert.equal(ctx.windowStyle({}).background, 'rgba(8, 8, 12, 0.88)');  // the default
  assert.equal(ctx.windowStyle({ windowBgColor: 'nonsense' }).background, 'rgba(8, 8, 12, 0.88)');
});

test('a less sure line is drawn fainter, only when asked', () => {
  const { ctx } = load('subtitle-window.js');
  const at = (c, show = true) => ctx.confidenceOpacity(show, c);
  assert.deepEqual([at(-0.1), at(-0.5), at(-0.9), at(null), at(0.1), at(-0.9, false)], [1, 0.85, 0.65, 1, 1, 1]);
});

test('popup: a destructive button acts on the second click only', () => {
  const { ctx } = loadPopup();
  const btn = { textContent: 'Clear', dataset: {} };
  assert.equal(ctx.confirmedClick(btn, 'Click again to clear all'), false);  // one click wiped the blacklist
  assert.equal(btn.textContent, 'Click again to clear all');
  assert.equal(ctx.confirmedClick(btn, 'Click again to clear all'), true);
  assert.equal(btn.textContent, 'Clear');
  assert.equal(ctx.confirmedClick(btn, 'Click again to clear all'), false);  // armed again from scratch
});

test('popup: the line under the lights puts what is broken before a notice', () => {
  const { ctx } = loadPopup();
  const svc = { ok: true };
  const notice = 'CUDA could not run, so Whisper is on the CPU.';
  assert.equal(ctx.statusHint({ status: 'ready', notice }, false, svc, false), notice);
  assert.equal(ctx.statusHint({ status: 'ready' }, false, svc, false), '');
  assert.match(ctx.statusHint({ status: 'ready', notice }, true, svc, false), /Translation server/);
  assert.match(ctx.statusHint({ status: 'ready', notice, outdated: true }, false, svc, false), /updated while running/);
});

test('popup: exports are named after the video', () => {
  const { ctx } = loadPopup();
  assert.equal(ctx.exportName('周杰倫 Jay Chou【等你下課】', 'srt'), 'yume-周杰倫_Jay_Chou【等你下課】.srt');
  assert.equal(ctx.exportName('a/b: c?', 'vtt'), 'yume-a_b_c.vtt');
  assert.match(ctx.exportName('', 'srt'), /^yume-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}\.srt$/);  // no title: the date
});

test('overlay: the minimize button tells screen readers what it does', () => {
  const { ctx } = load('subtitle-window.js');
  const btn = { attrs: {}, title: '', setAttribute(k, v) { this.attrs[k] = v; } };
  const classes = new Set();
  const classList = { toggle: (c) => (classes.has(c) ? !classes.delete(c) : !!classes.add(c)) };
  const w = Object.assign(Object.create(ctx.SubtitleWindow.prototype), { element: { classList, querySelector: () => btn } });
  w.toggleMinimize();
  assert.deepEqual([classes.has('minimized'), btn.attrs['aria-expanded'], btn.attrs['aria-label']], [true, 'false', 'Restore subtitles']);
  w.toggleMinimize();
  assert.deepEqual([classes.has('minimized'), btn.attrs['aria-expanded'], btn.attrs['aria-label']], [false, 'true', 'Minimize subtitles']);
});

test('popup: a History/blacklist row action that fails says so', async () => {
  const { ctx } = loadPopup();
  const toasts = [];
  ctx.showToast = (message, type) => toasts.push([message, type]);
  ctx.chrome.runtime.sendMessage = (_msg, cb) => cb({ ok: false, status: 0, data: { error: 'Yume server not reachable' } });
  assert.equal(await ctx.serverAction({ method: 'POST', path: '/library/delete', body: {} }, 'Could not delete'), false);
  assert.deepEqual(toasts, [['Yume server not reachable', 'error']]);
});

test('popup: "Set & Enable" sets the stream URL and (re)starts the subtitles', async () => {
  for (const [active, expected] of [[false, ['GET_STATUS', 'start']], [true, ['GET_STATUS', 'TOGGLE_SUBTITLES', 'start']]]) {
    const { ctx } = loadPopup();
    const sent = [];
    ctx.sendToTab = async (m) => { sent.push(m.action); return { success: true, active }; };
    ctx.toggleSubtitles = async () => { sent.push('start'); };
    ctx.document.getElementById('customStreamUrl').value = ' https://cdn.example/a.m3u8 ';
    await ctx.setCustomStreamUrl();
    assert.deepEqual(sent, expected);
  }
});

test('popup: Switch Model stays disabled until the switch answers', async () => {
  const { ctx, controls } = loadPopup();
  let answer;
  ctx.chrome.runtime.sendMessage = (_msg, cb) => { answer = cb; };
  ctx.document.getElementById('whisperModelSelect').value = 'small';
  const pending = ctx.switchWhisperModel();
  assert.equal(controls.switchWhisperModel.disabled, true);  // a second click sent a second switch
  answer({ ok: true, status: 200, data: { status: 'switched', model: 'small' } });
  await pending;
  assert.equal(controls.switchWhisperModel.disabled, false);
});

test('popup: a model switch shows its seconds outside the live region, and stops when it ends', async () => {
  for (const [reply, message] of [
    [{ ok: true, status: 200, data: { status: 'ok', model: 'medium' } }, /Switched to medium/],
    [{ ok: false, status: 500, data: { error: 'Switch failed: no space' } }, /no space/],
  ]) {
    const { ctx, controls } = loadPopup();
    vm.runInContext('globalThis.__now = 0; Date.now = () => globalThis.__now;', ctx);
    ctx.setTimeout = noop;  // the message clearing itself
    const ticks = new Map();
    ctx.setInterval = (fn, ms) => { assert.equal(ms, 1000); ticks.set(ticks.size + 1, fn); return ticks.size; };
    ctx.clearInterval = (id) => ticks.delete(id);
    const sent = [];
    ctx.chrome.runtime.sendMessage = (msg, cb) => sent.push([msg.request.path, cb]);
    ctx.document.getElementById('whisperModelSelect').value = 'medium';
    const pending = ctx.switchWhisperModel();
    const said = controls.modelSwitchStatus.textContent;
    ctx.__now = 75000;  // by the clock: a browser may hold a timer back
    ticks.forEach((fn) => fn());
    assert.equal(controls.modelSwitchElapsed.textContent, '75 seconds so far');
    assert.equal(controls.modelSwitchStatus.textContent, said);  // read out once, not every second
    assert.deepEqual(sent.map(([path]) => path), ['/model/switch']);
    sent[0][1](reply);
    await pending;
    assert.equal(ticks.size, 0);
    assert.equal(controls.modelSwitchElapsed.textContent, '');
    assert.match(controls.modelSwitchStatus.textContent, message);
  }
  // The seconds are not in a live region, or a screen reader would read each one
  const html = readFileSync(new URL('../popup.html', ROOT), 'utf8');
  assert.doesNotMatch(html.match(/<div id="modelSwitchElapsed"[^>]*>/)[0], /role=|aria-live/);
});

test('popup: the model picked in the list survives the stats refresh', async () => {
  const { ctx, controls } = loadPopup();
  ctx.setHtml = noop;
  let model = 'small';
  ctx.chrome.runtime.sendMessage = (_msg, cb) => cb({ ok: true, status: 200, data: { model } });
  const select = ctx.document.getElementById('whisperModelSelect');
  await ctx.fetchStats();
  assert.equal(select.value, 'small');  // opens on the model in use
  select.value = 'large-v3';  // picked, not switched yet
  await ctx.fetchStats();  // every 5 s while Server Stats is open
  assert.equal(select.value, 'large-v3');
  model = 'medium';  // switched elsewhere (the CLI)
  await ctx.fetchStats();
  assert.equal(select.value, 'medium');
  assert.equal(controls.currentWhisperModel.textContent, 'medium');
});

test('popup: export on a tab without Yume says to reload it', async () => {
  const { ctx, controls } = loadPopup();
  ctx.sendToTab = async () => { throw new Error('Could not establish connection. Receiving end does not exist.'); };
  await ctx.exportSubtitles('srt');
  assert.match(controls.exportStatus.textContent, /reload the page/);
});

test('a session stopped while it reads its settings leaves no storage listener behind', async () => {
  const { ctx } = load('session.js');
  const live = new Set();
  ctx.chrome.storage.onChanged = { addListener: (f) => live.add(f), removeListener: (f) => live.delete(f) };
  let release;
  ctx.chrome.storage.local.get = () => new Promise((r) => { release = () => r({}); });
  const s = new ctx.SubtitleSession();
  const started = s.start({ duration: 60, currentTime: 0, addEventListener: noop, removeEventListener: noop });
  s.stop();  // Disable (or a navigation) while start() still waits for storage
  release();
  assert.equal(await started, false);
  assert.equal(live.size, 0);  // it was added after stop() removed it, and never removed again
});

// A session whose requests are answered by hand, one at a time
function heldSession() {
  const { ctx, events } = load('session.js');
  const requests = [];
  ctx.chrome.runtime.sendMessage = (msg, answer) => {
    requests.push({ name: msg.type === 'YUME' ? `YUME:${msg.cmd}` : `${msg.request.method || 'GET'} ${msg.request.path}`, body: msg.request?.body, answer });
  };
  const s = new ctx.SubtitleSession();
  s.video = { duration: 60, currentTime: 0, addEventListener: noop, removeEventListener: noop };
  s.params = { video_id: 'one' };
  s.active = true;
  const settle = () => new Promise((r) => setImmediate(r));
  return { s, requests, events, settle, ctx };
}

test('a job that answers after the viewer left is left too, and shows nothing', async () => {
  const { s, requests, events } = heldSession();
  const created = s._createJob();
  s.stop();  // the next video: the page's window now belongs to its session
  events.length = 0;
  requests[0].answer({ ok: true, status: 200, data: {
    id: 'late', status: 'transcribing', rev: 1, progress: {}, notice: 'This video sounds like English',
    segments: [{ id: 1, start: 0, end: 2, text: 'old', hidden: false }],
  } });
  await created;
  assert.deepEqual(events.map((e) => e.type), []);  // "Ready", the notice and the badge were the old video's
  assert.equal(requests.at(-1).name, 'POST /jobs/late/leave');  // the GPU kept working for a video nobody watched
  assert.equal(s.jobId, null);
});

test('a session stopped while it was failing does not end the next video\'s subtitles', async () => {
  // The server restarted (404) and the job cannot be created again
  const a = heldSession();
  a.s.jobId = 'old';
  const poll = a.s._poll(a.s.generation);
  a.requests[0].answer({ ok: false, status: 404, data: {} });
  await a.settle();
  a.s.stop();
  a.requests.find((r) => r.name === 'POST /jobs').answer({ ok: false, status: 500, data: { error: 'boom' } });
  await poll;
  assert.deepEqual(a.events.filter((e) => e.type === 'display-error').map((e) => e.detail.message), []);

  // Yume stopped answering, and the helper is still being asked about it
  const b = heldSession();
  b.s.jobId = 'old';
  b.s._unreachable = 2;
  const last = b.s._poll(b.s.generation);
  b.requests[0].answer({ ok: false, status: 0, data: {} });
  await b.settle();
  b.s.stop();
  b.requests.find((r) => r.name === 'YUME:status').answer({ ok: true, state: 'stopped' });
  await last;
  assert.deepEqual(b.events.filter((e) => e.type === 'display-error').map((e) => e.detail.message), []);
});

test('after Yume is reloaded or updated, an open page says to reload it', async () => {
  const poll = async (status) => {
    const { ctx, events } = load('session.js');
    delete ctx.chrome.runtime.id;  // what the browser leaves of an old content script
    ctx.chrome.runtime.sendMessage = () => { throw new Error('Extension context invalidated.'); };
    const s = new ctx.SubtitleSession();
    s.jobId = 'a';
    s.status = status;
    s._schedulePoll = () => assert.fail('nothing will ever answer again');
    await s._poll(s.generation);
    return events.filter((e) => e.type === 'display-error').map((e) => e.detail.message);
  };
  const [message] = await poll('transcribing');  // the lines stopped coming without a word
  assert.match(message, /reload this page \(F5\)/);
  assert.deepEqual(await poll('done'), []);  // every line is here already: they keep playing

  // The next video: not the browser's "Extension context invalidated."
  const { ctx } = load('session.js');
  delete ctx.chrome.runtime.id;
  ctx.chrome.storage.local.get = () => { throw new Error('Extension context invalidated.'); };
  await assert.rejects(new ctx.SubtitleSession().start({ duration: 60, currentTime: 0 }), /reload this page \(F5\)/);
});

test('romaji turned on while Yume is still starting is in the job', async () => {
  const { s, requests, settle, ctx } = heldSession();
  let onStorage;
  ctx.chrome.storage.onChanged = { addListener: (f) => { onStorage = f; }, removeListener: noop };
  ctx.chrome.storage.local.get = async () => ({ settings: { showRomaji: false } });
  const started = s.start(s.video);
  await settle();
  assert.equal(requests[0].name, 'GET /health');  // the model can take minutes to load
  await s.setRomanize(true);  // what content.js does when the popup's setting changes
  onStorage({ settings: { newValue: { showRomaji: true } } });
  requests[0].answer({ ok: true, status: 200, data: { status: 'ready' } });
  await settle();
  const job = requests.find((r) => r.name === 'POST /jobs');
  assert.equal(job.body.romanize, true);
  job.answer({ ok: true, status: 200, data: { id: 'a', status: 'done', rev: 1, progress: {}, segments: [] } });
  await started;
  s.stop();
});

test('a finished run fading its badge does not hide the next run\'s badge', () => {
  const { ctx } = load('subtitle-window.js');
  const timers = [];
  ctx.setTimeout = (fn) => timers.push(fn);
  const els = {};
  const el = (sel) => (els[sel] ??= {
    style: {}, textContent: '', className: '',
    classList: {
      contains: (c) => el(sel).className.split(' ').includes(c),
      add: (c) => { el(sel).className += ` ${c}`; },
      remove: noop,
    },
  });
  const w = Object.assign(Object.create(ctx.SubtitleWindow.prototype), {
    settings: {}, isPlaying: false, element: { style: {}, querySelector: el },
  });
  const badge = el('.chunk-badge');
  w.updateChunkProgress({ complete: true });
  timers.shift()();  // 3 s later: starts fading
  w.resetProgress();  // a new run starts (next video) before the fade ends
  timers.shift()();  // the fade's end
  assert.equal(badge.style.display, '');
  assert.equal(badge.className, 'chunk-badge active');
});

test('a new line restarts its entrance; "at once" has none', () => {
  const { ctx } = load('subtitle-window.js');
    const box = { classes: new Set(), classList: { add(c) { box.classes.add(c); }, remove(...c) { c.forEach((x) => box.classes.delete(x)); } }, offsetWidth: 1 };
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = { subtitleEntrance: 'ink' };
  win._animateLine(box);
  assert.deepEqual([...box.classes], ['line-ink']);
  win.settings = { subtitleEntrance: 'cut' };
  win._animateLine(box);
  assert.deepEqual([...box.classes], []);
});

test('karaoke sweeps a line over its own time on screen, from where it is now', () => {
  const { ctx } = load('subtitle-window.js');
  const props = {};
  const classes = new Set();
  const el = {
    offsetWidth: 1,
    style: { setProperty: (k, v) => { props[k] = v; } },
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
  };
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = { subtitleStyle: 'karaoke' };
  win._singLine(el, { elapsed: 1.5, duration: 4 });
  assert.deepEqual(props, { '--sing-s': '4s', '--sing-from': '-1.5s' });
  assert.ok(classes.has('line-sing'));
  win.settings = { subtitleStyle: 'plain' };
  win._singLine(el, { elapsed: 0, duration: 4 });
  assert.ok(!classes.has('line-sing'));
});

// A line element that builds real children, enough for the karaoke spans
function karaokeLine(text) {
  const classes = new Set();
  const doc = {
    createTextNode: (t) => ({ text: t }),
    createElement: () => {
      const props = {};
      return { props, textContent: '', className: '', style: { setProperty: (k, v) => { props[k] = v; } } };
    },
  };
  const el = {
    textContent: text, offsetWidth: 1, ownerDocument: doc, children: [], props: {},
    style: { setProperty(k, v) { el.props[k] = v; } },
    classList: { add: (c) => classes.add(c), remove: (...cs) => cs.forEach((c) => classes.delete(c)) },
    replaceChildren(...parts) { el.children = parts; },
  };
  return { el, classes };
}

test('karaoke lights each word at its own time, from where the video is', () => {
  const { ctx } = load('subtitle-window.js');
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = { subtitleStyle: 'karaoke' };
  const { el, classes } = karaokeLine('Hello big world');
  // 1 s into the line: "Hello" is half sung, "world" starts in 1.5 s
  win._singLine(el, { elapsed: 1, duration: 4, words: [[0.5, 1.5, 0, 5], [1.5, 2, 6, 9], [2.5, 3.5, 10, 15]] });
  assert.ok(classes.has('line-words') && !classes.has('line-sing'));
  const spans = el.children.filter((c) => c.className === 'sing-word');
  assert.deepEqual(spans.map((s) => s.textContent), ['Hello', 'big', 'world']);
  assert.deepEqual(spans.map((s) => s.props['--sing-from']), ['-0.5s', '0.5s', '1.5s']);
  assert.deepEqual(spans.map((s) => s.props['--sing-s']), ['1s', '0.5s', '1s']);
  assert.equal(el.children.map((c) => c.text ?? c.textContent).join(''), 'Hello big world');
});

test('karaoke without word times, or with times that do not fit, sweeps the line', () => {
  const { ctx } = load('subtitle-window.js');
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = { subtitleStyle: 'karaoke' };
  for (const words of [[], [[0, 1, 0, 99]]]) {
    const { el, classes } = karaokeLine('Hello');
    win._singLine(el, { elapsed: 0, duration: 2, words });
    assert.ok(classes.has('line-sing') && !classes.has('line-words'));
  }
});

test('a seek inside a line re-times its karaoke, playing on does not', () => {
  const { ctx } = load('subtitle-window.js');
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = { subtitleStyle: 'karaoke' };
  const { el } = karaokeLine('Hello');
  win._singLine(el, { elapsed: 0, duration: 4, words: [] });
  assert.equal(win._singDrifted({ elapsed: 0.1, duration: 4 }), false);
  assert.equal(win._singDrifted({ elapsed: 3, duration: 4 }), true);
});

test('a resting job says how far is ready, not a count that looks frozen', () => {
  const { ctx } = load('subtitle-window.js');
  const badge = { style: {}, classList: { contains: () => false }, textContent: '', title: '', className: '' };
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = {};
  win.element = { querySelector: () => badge };
  win.updateChunkProgress({ done: 4, total: 11, status: 'transcribing', readyTo: 97 });
  assert.equal(badge.textContent, 'Ready to 1:37');
  win.updateChunkProgress({ done: 4, total: 11, status: 'transcribing', readyTo: 0 });
  assert.equal(badge.textContent, 'Listening 4/11');
});

test('an empty window does not cover the video', () => {
  const { ctx } = load('subtitle-window.js');
  const el = () => ({ style: {}, textContent: '', classList: { remove: noop, add: noop } });
  const parts = {};
  const win = Object.create(ctx.SubtitleWindow.prototype);
  win.settings = {};
  win.element = { dataset: {}, querySelector: (s) => (parts[s] ??= el()) };
  win.updateSubtitle('', '', '');
  assert.equal(win.element.dataset.empty, 'true');
  win.updateSubtitle('line', 'ligne', '');
  assert.equal(win.element.dataset.empty, 'false');

  // After a line clears, a new catch-up status can appear, and '' hides the box again
  win.updateSubtitle('', '', '');
  assert.equal(win.isPlaying, false);
  win.updateStatus('Transcribing...', 'loading');
  assert.equal(parts['.subtitle-status'].textContent, 'Transcribing...');
  assert.equal(win.element.dataset.empty, 'false');
  win.updateStatus('', 'info');
  assert.equal(parts['.subtitle-status'].style.display, 'none');
  assert.equal(win.element.dataset.empty, 'true');

  // The buffer becoming ready in a quiet gap between lines says nothing in the box
  win.showReady();
  assert.equal(parts['.subtitle-status'].style.display, 'none');
});

test('vertical is for Japanese and Chinese: other scripts keep the plain box', () => {
  const { ctx } = load('subtitle-window.js');
  const look = (sourceLanguage) => {
    const win = Object.create(ctx.SubtitleWindow.prototype);
    const dataset = {};
    win.settings = { subtitleStyle: 'vertical', sourceLanguage };
    win.element = { dataset, style: {}, querySelector: () => null };
    win.applyCustomStyles();
    return dataset.look;
  };
  assert.deepEqual(['ja', 'zh', 'ko', 'ar', 'ru'].map(look), ['vertical', 'vertical', 'plain', 'plain', 'plain']);
});

test('popup: add-on store pages are not offered (no browser runs content scripts there)', () => {
  const { ctx } = loadPopup();
  for (const url of ['https://chromewebstore.google.com/detail/x', 'https://chrome.google.com/webstore/detail/x',
    'https://addons.mozilla.org/en-US/firefox/addon/x/', 'https://microsoftedge.microsoft.com/addons/detail/x',
    'chrome://extensions', 'about:addons', '']) {
    assert.equal(ctx._isScriptablePage(url), false, url);
  }
  for (const url of ['https://www.youtube.com/watch?v=x', 'http://127.0.0.1:8000/', 'https://addons.mozilla.org.example.com/']) {
    assert.equal(ctx._isScriptablePage(url), true, url);
  }
});

test('popup: a site Yume may not run on asks for access instead of "reload the page"', async () => {
  for (const [granted, expected] of [[false, /access to this site/], [true, /Reload this page/]]) {
    const { ctx } = loadPopup();
    const asked = [];
    ctx.chrome.tabs = {
      query: async () => [{ id: 1, url: 'https://video.example.com/watch/1' }],
      sendMessage: async () => { throw new Error('Could not establish connection. Receiving end does not exist.'); },
    };
    ctx.chrome.permissions = { contains: async (p) => { asked.push(...p.origins); return granted; } };
    await ctx.checkSubtitleStatus();
    assert.deepEqual(asked, ['https://video.example.com/*']);
    assert.match(ctx.document.getElementById('statusMessage').textContent, expected);
    assert.equal(ctx.document.getElementById('grantAccess').style.display, granted ? undefined : '');
  }
});

test('popup: the shortcut hint names the browser\'s own shortcuts page', () => {
  for (const [base, page] of [['moz-extension://abc/', /about:addons/], ['chrome-extension://abc/', /chrome:\/\/extensions\/shortcuts/]]) {
    const { ctx } = loadPopup();
    ctx.chrome.runtime.getURL = (p) => base + p;
    ctx.chrome.commands = { getAll: (cb) => cb([{ name: 'toggle-subtitles', shortcut: '' }]) };
    ctx.showShortcutHint();
    assert.match(ctx.document.getElementById('shortcutHint').textContent, page);
  }
});

test('popup: the shortcut hint lists every key that is set', () => {
  const { ctx } = loadPopup();
  ctx.chrome.runtime.getURL = (p) => 'chrome-extension://abc/' + p;
  ctx.chrome.commands = { getAll: (cb) => cb([
    { name: '_execute_action', shortcut: '', description: '' },
    { name: 'subtitles-later', shortcut: 'Alt+Period', description: 'Subtitles 0.3 s later' },
    { name: 'toggle-subtitles', shortcut: 'Alt+Y', description: 'Toggle subtitles on/off' },
    { name: 'toggle-translation', shortcut: '', description: 'Show or hide the translation' },
  ]) };
  ctx.showShortcutHint();
  assert.deepEqual(ctx.document.getElementById('shortcutHint').textContent.split('\n').slice(1, 3),
    ['Subtitles 0.3 s later: Alt+Period', 'Toggle subtitles on/off: Alt+Y']);
});

test('popup: a setting changed on the page shows in an open popup, but not over its own slider', async () => {
  let changed;
  const { ctx, controls, stored, setStored } = loadPopup({ onStorage: { addListener: (f) => { changed = f; } } });
  await ctx.loadSettings();
  setStored({ ...stored(), timingOffset: 3 });
  changed({ settings: {} });
  await new Promise((r) => setImmediate(r));
  assert.equal(controls.timingOffset.value, 3);
  controls.timingOffset.value = 9;
  await ctx.saveSettings(false);
  controls.timingOffset.value = 10;  // still dragging when the news of the save comes back
  changed({ settings: {} });
  await new Promise((r) => setImmediate(r));
  assert.equal(controls.timingOffset.value, 10);
});

test('popup: turning subtitles off is confirmed, not left at "Working..."', async () => {
  const { makePopup, sendToContent } = wiredTabAndPopup((msg) => (
    msg.type === 'YUME' ? { ok: true, state: 'starting' } : offline
  ), { manualTimers: true });
  const { ctx, controls } = makePopup();
  await ctx.toggleSubtitles();
  assert.equal(controls.statusMessage.textContent, 'Starting — progress shows in the subtitle window');
  await ctx.toggleSubtitles();
  assert.equal(controls.statusMessage.textContent, 'Subtitles disabled');
  assert.equal((await sendToContent({ action: 'GET_STATUS' })).active, false);
});

test('popup: Left/Right/Home/End keys move between tabs and keep ARIA state in sync', () => {
  const { ctx, controls } = loadPopup();
  const names = ['watch', 'look', 'models', 'more'];
  let focused = null;
  const tabs = names.map((name, i) => {
    const paneId = `pane-${name}`;
    controls[paneId] = { hidden: i !== 0 };
    const attrs = { 'aria-controls': paneId, 'aria-selected': String(i === 0) };
    const handlers = {};
    const tab = {
      id: `tab-${name}`,
      tabIndex: i === 0 ? 0 : -1,
      dataset: { pane: paneId },
      getAttribute: (k) => attrs[k],
      setAttribute: (k, v) => { attrs[k] = v; },
      addEventListener: (ev, fn) => { handlers[ev] = fn; },
      focus: () => { focused = tab; },
      dispatch: (ev, e) => handlers[ev](e),
    };
    return tab;
  });
  focused = tabs[0];
  ctx.document.querySelectorAll = (sel) => (sel === '[role="tab"]' ? tabs : []);
  ctx.setupTabs();

  const activeState = () => ({
    focused: focused.id,
    selected: tabs.filter((t) => t.getAttribute('aria-selected') === 'true').map((t) => t.id),
    focusable: tabs.filter((t) => t.tabIndex === 0).map((t) => t.id),
    unfocusable: tabs.filter((t) => t.tabIndex === -1).length,
    shown: names.filter((n) => !controls[`pane-${n}`].hidden),
  });
  const press = (key, extra = {}) => {
    let prevented = false;
    focused.dispatch('keydown', { key, preventDefault: () => { prevented = true; }, ...extra });
    return prevented;
  };

  assert.equal(press('ArrowRight'), true);
  assert.deepEqual(activeState(), { focused: 'tab-look', selected: ['tab-look'], focusable: ['tab-look'], unfocusable: 3, shown: ['look'] });

  assert.equal(press('End'), true);
  assert.deepEqual(activeState(), { focused: 'tab-more', selected: ['tab-more'], focusable: ['tab-more'], unfocusable: 3, shown: ['more'] });

  assert.equal(press('ArrowRight'), true);  // wraps from last to first
  assert.deepEqual(activeState(), { focused: 'tab-watch', selected: ['tab-watch'], focusable: ['tab-watch'], unfocusable: 3, shown: ['watch'] });

  assert.equal(press('ArrowLeft'), true);  // wraps from first to last
  assert.deepEqual(activeState(), { focused: 'tab-more', selected: ['tab-more'], focusable: ['tab-more'], unfocusable: 3, shown: ['more'] });

  assert.equal(press('ArrowLeft'), true);
  assert.deepEqual(activeState(), { focused: 'tab-models', selected: ['tab-models'], focusable: ['tab-models'], unfocusable: 3, shown: ['models'] });

  assert.equal(press('Home'), true);
  assert.deepEqual(activeState(), { focused: 'tab-watch', selected: ['tab-watch'], focusable: ['tab-watch'], unfocusable: 3, shown: ['watch'] });

  // Unrelated or modified shortcuts must pass through untouched
  for (const [key, extra] of [['Tab', {}], ['Enter', {}], ['ArrowRight', { altKey: true }], ['End', { ctrlKey: true }]]) {
    assert.equal(press(key, extra), false, key);
    assert.equal(activeState().focused, 'tab-watch');
  }

  tabs[2].dispatch('click', {});
  assert.deepEqual(activeState().selected, ['tab-models']);
  assert.deepEqual(activeState().shown, ['models']);
});

test('popup.html: tabs follow tablist/tab/tabpanel ARIA wiring and icon buttons are named', () => {
  const html = readFileSync(new URL('../popup.html', ROOT), 'utf8');
  assert.match(html, /<nav\b[^>]*\brole="tablist"/);
  for (const [name, active] of [['watch', true], ['look', false], ['models', false], ['more', false]]) {
    const tabRe = new RegExp(`<button\\b[^>]*\\brole="tab"[^>]*\\bid="tab-${name}"[^>]*\\baria-controls="pane-${name}"[^>]*\\baria-selected="${active}"[^>]*\\btabindex="${active ? 0 : -1}"`);
    const paneRe = new RegExp(`<section\\b[^>]*\\bid="pane-${name}"[^>]*\\brole="tabpanel"[^>]*\\baria-labelledby="tab-${name}"${active ? '(?![^>]*\\bhidden\\b)' : '[^>]*\\bhidden\\b'}`);
    assert.match(html, tabRe, `tab-${name}`);
    assert.match(html, paneRe, `pane-${name}`);
  }
  for (const [, attrs, text] of html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)) {
    const plain = text.replace(/<[^>]+>/g, '').replace(/&#\d+;|&[a-z]+;/gi, '').trim();
    if (!/\w/.test(plain)) assert.match(attrs, /\baria-label="[^"]+\w[^"]*"/, attrs);
  }
});

test('popup: offline hints name Turn subtitles on and never ask for a missing Refresh or Enable button', () => {
  const { ctx } = loadPopup();
  const withoutHelper = ctx.serverHint(false, { ok: false }, false);
  const withHelper = ctx.serverHint(false, { ok: true, last_error: '' }, false);
  for (const hint of [withoutHelper, withHelper]) {
    assert.match(hint, /Turn subtitles on/);
    assert.doesNotMatch(hint, /\bEnable\b|\bRefresh\b/);
  }
});

// Wire popup.js, content.js and session.js together on one tab to verify they never disagree.
function wiredTabAndPopup(backendReply, { manualTimers = false } = {}) {
  const tabListeners = [];
  const runtimeListeners = [];
  const windowErrors = [];
  const timers = [];
  let now = 0;
  const video = {
    readyState: 4, currentTime: 0, duration: 60,
    getBoundingClientRect: () => ({ width: 640, height: 360 }),
    addEventListener: noop, removeEventListener: noop,
  };
  const sendRuntimeFromTab = (msg, cb) => {
    for (const fn of runtimeListeners) fn(msg, { id: 'self', tab: { id: 7 } }, noop);
    if (cb) cb(backendReply(msg));
  };
  const pageListeners = {};
  const tabCtx = vm.createContext({
    console: { log: noop, warn: noop, error: noop },
    Date: { now: () => now },
    chrome: {
      runtime: { id: 'self', lastError: null, onMessage: { addListener: (f) => tabListeners.push(f) }, sendMessage: sendRuntimeFromTab },
      storage: { onChanged: listener, local: { get: async () => ({}), set: noop, remove: noop } },
    },
    setTimeout: manualTimers ? (fn, ms) => { timers.push([fn, ms || 0]); return timers.length; } : (fn) => { fn(); return 1; },
    setInterval: noop, clearTimeout: noop, URL, URLSearchParams,
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    SubtitleWindow: class {
      resetProgress() {} hideProgress() {} updateSubtitle() {} updateStatus() {} showNotice() {} showReady() {} updateChunkProgress() {} setPlaying() {} close() {}
      showError(m) { windowErrors.push(m); }
    },
    document: { hidden: false, title: 'Song', querySelectorAll: () => [video], querySelector: () => video, contains: () => true, addEventListener: noop },
  });
  tabCtx.window = tabCtx;
  tabCtx.window.location = { href: 'https://www.youtube.com/watch?v=abc123', hostname: 'www.youtube.com', pathname: '/watch', search: '?v=abc123' };
  tabCtx.window.addEventListener = (name, fn) => { (pageListeners[name] ||= []).push(fn); };
  tabCtx.window.dispatchEvent = (e) => (pageListeners[e.type] || []).forEach((fn) => fn(e));
  vm.runInContext(readFileSync(new URL('session.js', ROOT), 'utf8'), tabCtx);
  vm.runInContext(readFileSync(new URL('content.js', ROOT), 'utf8'), tabCtx);

  const sendToContent = (msg) => new Promise((resolve) => { tabListeners[0](msg, {}, resolve); });

  const makePopup = () => {
    const { ctx, controls } = loadPopup({ onMessage: { addListener: (f) => runtimeListeners.push(f) } });
    const classes = new Set();
    const attrs = {};
    controls.toggleSubtitles = {
      disabled: false, style: {}, attrs,
      setAttribute(k, v) { attrs[k] = v; },
      classList: {
        toggle: (c, on) => (on ? (classes.add(c), true) : (classes.delete(c), false)),
        contains: (c) => classes.has(c),
      },
    };
    ctx.document.documentElement = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } };
    ctx.chrome.tabs = {
      query: async () => [{ id: 7, url: 'https://www.youtube.com/watch?v=abc123' }],
      sendMessage: (_id, msg) => sendToContent(msg),
    };
    return { ctx, controls };
  };

  const advance = (ms) => { now += ms; timers.splice(0).forEach(([fn]) => fn()); };
  return { makePopup, windowErrors, sendToContent, advance };
}

test('popup: clicking Turn subtitles on with Yume offline stays Asleep and shows why', async () => {
  const { makePopup, windowErrors, sendToContent } = wiredTabAndPopup((msg) => (
    msg.type === 'YUME' ? { ok: false, unavailable: true } : offline
  ));
  const { ctx, controls } = makePopup();
  await ctx.toggleSubtitles();
  assert.equal(controls.toggleSubtitles.classList.contains('active'), false);
  assert.equal(controls.toggleSubtitles.attrs['aria-checked'], 'false');
  assert.equal(controls.toggleText.textContent, 'Turn subtitles on');
  assert.equal(controls.yumeState.textContent, 'Asleep');
  assert.match(controls.statusMessage.textContent, /Yume is not running.*START_YUME/);
  assert.match(controls.statusMessage.className, /\berror\b/);
  assert.equal(windowErrors.length, 1);
  assert.equal((await sendToContent({ action: 'GET_STATUS' })).active, false);
});

test('popup: a background start that fails later flips the open popup back to Asleep with the error', async () => {
  let failError = '';
  const { makePopup, advance } = wiredTabAndPopup((msg) => {
    if (msg.type !== 'YUME') return offline;
    if (msg.cmd === 'start') return { ok: true, state: 'starting' };
    return failError ? { ok: true, state: 'stopped', last_error: failError } : { ok: true, state: 'starting' };
  }, { manualTimers: true });

  const popup = makePopup();
  // One-click start accepted 'start': popup shows active right away without hanging
  await popup.ctx.toggleSubtitles();
  assert.equal(popup.controls.toggleText.textContent, 'Subtitles on');
  assert.equal(popup.controls.yumeState.textContent, 'Listening to this tab');

  // Helper fails 20 s later while popup is still open -> flips back to Asleep with the reason
  failError = 'no .gguf translation model';
  advance(20000);
  await new Promise((r) => setImmediate(r));
  assert.equal(popup.controls.toggleSubtitles.classList.contains('active'), false);
  assert.equal(popup.controls.toggleText.textContent, 'Turn subtitles on');
  assert.equal(popup.controls.yumeState.textContent, 'Asleep');
  assert.match(popup.controls.statusMessage.textContent, /no \.gguf translation model/);

  // Reopening a fresh popup also reads the last failure from GET_STATUS
  const reopened = makePopup();
  await reopened.ctx.checkSubtitleStatus();
  assert.equal(reopened.controls.yumeState.textContent, 'Asleep');
  assert.match(reopened.controls.statusMessage.textContent, /no \.gguf translation model/);
});

test('translation-only viewers get Translating..., never an empty box or premature Ready mark', () => {
  const video = { currentTime: 2, duration: 60 };
  const { ctx: sCtx, events } = load('session.js', { video });
  const { ctx: wCtx } = load('subtitle-window.js');

  const el = () => ({ style: { display: 'none' }, textContent: '', className: '', classList: { remove: noop, add: noop } });
  const parts = { '.subtitle-status': { style: { display: 'block' }, textContent: 'Transcribing...', className: '', classList: { remove: noop, add: noop } } };
  const win = Object.assign(Object.create(wCtx.SubtitleWindow.prototype), {
    settings: { showOriginal: false, showEnglish: true, showRomaji: false },
    isPlaying: false,
    hadLine: false,
    currentOriginal: '',
    currentEnglish: '',
    currentRomaji: '',
    element: { dataset: {}, querySelector: (sel) => (parts[sel] ??= el()) },
  });

  // Forward session events to the window just as content.js does
  sCtx.window.dispatchEvent = (e) => {
    events.push(e);
    if (e.type === 'display-subtitle') win.updateSubtitle(e.detail.original, e.detail.english, e.detail.romaji, e.detail.confidence, e.detail.timing);
    if (e.type === 'display-status') win.updateStatus(e.detail.message, e.detail.type);
    if (e.type === 'prefetch-ready') win.showReady();
  };

  const s = new sCtx.SubtitleSession();
  s.video = video;
  s.active = true;
  s.settings = { showOriginal: false, showEnglish: true, showRomaji: false };

  // 1) Whisper finishes region 0, but translation has not arrived yet
  s._apply({
    status: 'transcribing', rev: 1,
    progress: { regions_done: 1, regions_total: 2, covered: [[0, 30]] },
    segments: [
      { id: 1, start: 1, end: 4, text: 'こんにちは', translation: '', romaji: 'konnichiwa', hidden: false },
      { id: 2, start: 10, end: 13, text: '世界', translation: '', romaji: 'sekai', hidden: false },
    ],
  });
  assert.equal(events.some((e) => e.type === 'prefetch-ready'), false);
  assert.equal(win.hadLine, false);
  assert.equal(win.isPlaying, false);
  assert.equal(parts['.subtitle-original'].style.display, 'none');
  assert.equal(parts['.subtitle-english'].style.display, 'none');
  assert.equal(parts['.subtitle-status'].style.display, 'block');
  assert.equal(parts['.subtitle-status'].textContent, 'Translating...');
  assert.equal(win.element.dataset.empty, 'false');

  // Alone without a status, an untranslated cue with Original off leaves data-empty="true" (no blank dark box)
  win.updateStatus('', 'info');
  win.updateSubtitle('こんにちは', '', 'konnichiwa');
  assert.equal(win.element.dataset.empty, 'true');
  assert.equal(win.hadLine, false);

  // 2) Batch 1 translation arrives for line 1 -> Ready fires once, translation renders
  s._apply({
    status: 'translating', rev: 2,
    progress: { regions_done: 2, regions_total: 2, covered: [[0, 30], [30, 60]] },
    segments: [{ id: 1, start: 1, end: 4, text: 'こんにちは', translation: 'Hello', romaji: 'konnichiwa', hidden: false }],
  });
  assert.equal(events.filter((e) => e.type === 'prefetch-ready').length, 1);
  assert.equal(win.isPlaying, true);
  assert.equal(win.hadLine, true);
  assert.equal(parts['.subtitle-status'].style.display, 'none');
  assert.equal(parts['.subtitle-original'].style.display, 'none');
  assert.equal(parts['.subtitle-english'].style.display, 'block');
  assert.equal(parts['.subtitle-english'].textContent, 'Hello');
  assert.equal(win.element.dataset.empty, 'false');

  // 3) Quiet gap between lines -> transparent box, Ready never re-appears in status because hadLine is true
  video.currentTime = 7;
  s._render();
  assert.equal(win.element.dataset.empty, 'true');
  win.showReady();
  assert.equal(parts['.subtitle-status'].style.display, 'none');

  // 4) Reaching line 2 before its translation arrives shows Translating... again
  video.currentTime = 11;
  s._render();
  assert.equal(parts['.subtitle-status'].style.display, 'block');
  assert.equal(parts['.subtitle-status'].textContent, 'Translating...');
  assert.equal(win.element.dataset.empty, 'false');
});

// Parse top-level CSS rules (comments and @keyframes/@media headers stripped enough for selector checks)
function parseCssRules(file) {
  const raw = readFileSync(new URL(file, ROOT), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
  const rules = [];
  for (const [, sel, body] of raw.matchAll(/([^{}@][^{}]*?)\{([^{}]*)\}/g)) {
    const selectors = sel.split(',').map((s) => s.trim()).filter(Boolean);
    rules.push({ selectors, body: body.trim() });
  }
  return rules;
}

test('item 7: active progress badge stays visible without hover, never covers text, and keeps empty windows transparent', () => {
  const rules = parseCssRules('../css/content.css');
  // No :not(:hover) rule may hide .chunk-badge or any ancestor (.subtitle-window, .subtitle-header, .subtitle-controls)
  const hidesBadgeOnIdle = rules.filter(({ selectors, body }) => (
    /opacity\s*:\s*0\b|display\s*:\s*none\b/.test(body) &&
    selectors.some((s) => s.includes(':not(:hover)') &&
      (/(?:^|\s)\.(subtitle-header|subtitle-controls|chunk-badge)$/.test(s) || /^\.subtitle-window[^\s]*$/.test(s)))
  ));
  assert.deepEqual(hidesBadgeOnIdle, []);

  // Meanwhile title and control buttons still hide when idle, and data-empty stays transparent
  const hidesChromeOnIdle = rules.some(({ selectors, body }) => (
    /opacity\s*:\s*0\b/.test(body) &&
    selectors.some((s) => s.includes(':not(:hover)') && s.includes('.subtitle-title')) &&
    selectors.some((s) => s.includes(':not(:hover)') && s.includes('.control-btn'))
  ));
  assert.equal(hidesChromeOnIdle, true);
  const emptyTransparent = rules.some(({ selectors, body }) => (
    selectors.some((s) => s.includes('[data-empty="true"]:not(:hover)')) &&
    /background\s*:\s*transparent\s*!important/.test(body)
  ));
  assert.equal(emptyTransparent, true);

  // Active badge while waiting between cues never turns data-empty false
  const { ctx } = load('subtitle-window.js');
  const el = () => ({ style: {}, textContent: '', title: '', className: '', classList: { contains: () => false, remove: noop, add: noop } });
  const parts = {};
  const win = Object.assign(Object.create(ctx.SubtitleWindow.prototype), {
    settings: {}, isPlaying: false, element: { dataset: {}, querySelector: (s) => (parts[s] ??= el()) },
  });
  win.updateStatus('', 'info');
  win.updateSubtitle('', '', '');
  win.updateChunkProgress({ done: 2, total: 8, status: 'transcribing' });
  assert.equal(parts['.chunk-badge'].textContent, 'Listening 2/8');
  assert.equal(parts['.chunk-badge'].style.display, '');
  assert.equal(win.element.dataset.empty, 'true');
  win.showError('Audio download failed');  // nothing is in progress any more
  assert.equal(parts['.chunk-badge'].style.display, 'none');
  assert.equal(win._lastProgress, null);
});

test('item 9: #yumeState combines server readiness with tab state without claiming more than is known', async () => {
  let healthResp = { ok: false, status: 0, data: { error: 'Not reachable' } };
  let trResp = { ok: false, status: 0, data: {} };
  let svcResp = { ok: false, unavailable: true };
  let apiCalls = 0;
  const { ctx, controls } = loadPopup();
  ctx.chrome.runtime.sendMessage = (msg, cb) => {
    if (msg.type === 'YUME') { cb(svcResp); return; }
    apiCalls++;
    cb(msg.request.path === '/health' ? healthResp : trResp);
  };

  // Before /health has been checked, subtitles off stays Asleep (never guesses Ready or Offline)
  ctx.updateToggleButton(false);
  assert.equal(controls.yumeState.textContent, 'Asleep');

  // Offline
  await ctx.checkServers();
  assert.equal(controls.yumeState.textContent, 'Offline');
  assert.equal(apiCalls, 1);  // only /health when Whisper is down

  // Helper starting, /health not answering yet: says Starting..., not Loading speech model...
  svcResp = { ok: true, state: 'starting', message: 'Starting...' };
  await ctx.checkServers();
  assert.equal(controls.yumeState.textContent, 'Starting...');

  // Whisper loading model
  healthResp = { ok: false, status: 503, data: { status: 'loading' } };
  await ctx.checkServers();
  assert.equal(controls.yumeState.textContent, 'Loading speech model...');

  // Whisper model failed to load
  healthResp = { ok: false, status: 500, data: { status: 'error', error: 'OOM' } };
  await ctx.checkServers();
  assert.equal(controls.yumeState.textContent, 'Model failed to load');

  // Whisper ready, but translator is down: does not claim full Ready — subtitles off
  healthResp = { ok: true, status: 200, data: { status: 'ready', device: 'cuda', model: 'small' } };
  trResp = { ok: true, status: 200, data: { up: false, backend: 'llamacpp', address: '127.0.0.1:5000' } };
  await ctx.checkServers();
  assert.notEqual(controls.yumeState.textContent, 'Ready — subtitles off');
  assert.match(controls.yumeState.textContent, /translator offline/i);

  // The translator check itself failed: nothing is known about it, so nothing is claimed
  trResp = { ok: false, status: 0, data: { error: 'timeout' } };
  await ctx.checkServers();
  assert.equal(controls.yumeState.textContent, 'Ready — subtitles off');

  // Both ready, subtitles off
  trResp = { ok: true, status: 200, data: { up: true, backend: 'llamacpp', address: '127.0.0.1:5000' } };
  const beforeReadyCalls = apiCalls;
  await ctx.checkServers();
  assert.equal(controls.yumeState.textContent, 'Ready — subtitles off');
  assert.equal(apiCalls - beforeReadyCalls, 2);  // reuses only /health + /translation/health

  // Busy and listening states
  ctx.showYumeState('busy');
  assert.equal(controls.yumeState.textContent, 'Waking up');
  ctx.updateToggleButton(true);
  assert.equal(controls.yumeState.textContent, 'Listening to this tab');
  ctx.updateToggleButton(false);
  assert.equal(controls.yumeState.textContent, 'Ready — subtitles off');
});

test('item 9: Models tab humanizes device and backend jargon and points errors to logs/whisper_server.log', () => {
  const { ctx } = loadPopup();
  assert.equal(ctx.whisperView({ status: 'ready', device: 'cuda', model: 'large-v3-turbo' }).text, 'GPU (CUDA) | large-v3-turbo');
  assert.equal(ctx.whisperView({ status: 'ready', device: 'vulkan', model: 'small' }).text, 'GPU (Vulkan) | small');
  assert.equal(ctx.whisperView({ status: 'ready', device: 'cpu', model: 'base' }).text, 'CPU | base');
  const errText = ctx.whisperView({ status: 'error' }).text;
  assert.match(errText, /logs\/whisper_server\.log/);
  assert.match(errText, /View Logs/);
  const trText = ctx.translationView({ up: true, backend: 'llamacpp', address: '127.0.0.1:5000' }, 'ready').text;
  assert.doesNotMatch(trText, /\bllamacpp\b/);
  assert.match(trText, /llama\.cpp/i);
});

test('popup: an online translator says where the text goes, and what is wrong when it fails', () => {
  const { ctx } = loadPopup();
  const online = { backend: 'online', address: 'api.example.com', models: ['m-1'] };
  const up = ctx.translationView({ ...online, up: true }, 'ready');
  assert.equal(up.state, 'connected');
  assert.equal(up.text, 'api.example.com · m-1 — subtitle text is sent there');
  const down = ctx.translationView({ ...online, up: false, notice: 'It refused the API key.' }, 'ready');
  assert.equal(down.state, 'disconnected');
  assert.match(down.text, /not working/);
  const svc = { ok: true };
  assert.equal(ctx.statusHint({ status: 'ready' }, true, svc, false, down.hint), 'It refused the API key.');
  assert.match(ctx.statusHint({ status: 'ready' }, true, svc, false, undefined), /Translation server/);
  const silent = { ok: true, state: 'running', message: "The translator's port 5000 is held by node.exe" };
  assert.equal(ctx.statusHint({ status: 'ready' }, true, silent, false, undefined), silent.message);
});

test('item 12: Timing shows direction hint and updates aria-valuetext in plain seconds', async () => {
  const html = readFileSync(new URL('../popup.html', ROOT), 'utf8');
  assert.match(html, /(?:&minus;|−)\s*earlier\s*(?:&middot;|·)\s*\+\s*later/);
  assert.match(html, /id="timingOffset"[^>]*aria-valuetext="0\.0 seconds, on time"/);

  const { ctx, controls, setStored } = loadPopup();
  controls.timingOffset.min = '-30';
  controls.timingOffset.max = '30';
  ctx.setupEventListeners();
  await ctx.loadSettings();
  assert.equal(controls.timingOffset.getAttribute('aria-valuetext'), '0.0 seconds, on time');

  controls.timingOffset.value = '10';
  controls.timingOffset.dispatch('input');
  assert.equal(controls.timingOffsetVal.value, '1.0');
  assert.equal(controls.timingOffset.getAttribute('aria-valuetext'), '+1.0 seconds, later');

  controls.timingOffsetVal.value = '-1.5';
  controls.timingOffsetVal.dispatch('input');
  assert.equal(String(controls.timingOffset.value), '-15');
  assert.equal(controls.timingOffset.getAttribute('aria-valuetext'), '-1.5 seconds, earlier');

  setStored({ timingOffset: 5 });
  await ctx.loadSettings();
  assert.equal(controls.timingOffset.getAttribute('aria-valuetext'), '+0.5 seconds, later');
});

test('item 13: vertical subtitles keep a hover-revealed drag/close bar and hint when source language cannot use vertical', async () => {
  const rules = parseCssRules('../css/content.css');
  // Vertical mode must not display:none .subtitle-header or .close-btn, and must allow dragged positioning
  const hidesVerticalHeader = rules.some(({ selectors, body }) => (
    /display\s*:\s*none\b/.test(body) &&
    selectors.some((s) => s.includes('vertical') && /\.(subtitle-header|close-btn)\s*$/.test(s))
  ));
  assert.equal(hidesVerticalHeader, false);
  const locksDraggedVertical = rules.some(({ selectors, body }) => (
    /right\s*:\s*24px\s*!important/.test(body) &&
    selectors.some((s) => s.includes('[data-look="vertical"]') && !s.includes(':not([data-dragged'))
  ));
  assert.equal(locksDraggedVertical, false);

  // Dragging in vertical mode moves the box without clobbering horizontal windowPosition, and chosenLook stays ja/zh only
  const { ctx: wCtx } = load('subtitle-window.js');
  let savedPos = null;
  wCtx.chrome.storage.local.set = (o) => { if (o.windowPosition) savedPos = o.windowPosition; };
  wCtx.window.getSelection = () => null;
  wCtx.window.innerWidth = 1280;
  wCtx.window.innerHeight = 720;
  wCtx.document.documentElement = { clientWidth: 1280 };
  const win = Object.assign(Object.create(wCtx.SubtitleWindow.prototype), {
    settings: { subtitleStyle: 'plain', sourceLanguage: 'ja' },
    isDragging: false, dragOffset: { x: 0, y: 0 },
    element: {
      dataset: {}, style: { left: '40px', top: '500px', bottom: 'auto', right: 'auto' },
      offsetLeft: 1100, offsetTop: 72,
      getBoundingClientRect: () => ({ left: 900, top: 120, width: 90, height: 300 }),
      querySelector: () => null,
    },
  });
  win.applyCustomStyles();
  win.settings = { subtitleStyle: 'vertical', sourceLanguage: 'ja' };
  win.applyCustomStyles();
  assert.equal(win.element.dataset.look, 'vertical');
  win.startDrag({ clientX: 1120, clientY: 80, target: { closest: () => null } });
  win.drag({ clientX: 920, clientY: 128, preventDefault: noop });
  win.stopDrag();
  assert.equal(win.element.dataset.dragged, 'true');
  // Held by its right edge: vertical text grows in width, and ran off the screen
  assert.equal(win.element.style.left, 'auto');
  assert.equal(win.element.style.right, '290px');
  assert.equal(savedPos, null);  // horizontal windowPosition untouched

  win.settings = { subtitleStyle: 'plain', sourceLanguage: 'ja' };
  win.applyCustomStyles();
  assert.equal(win.element.dataset.dragged, undefined);
  assert.equal(win.element.style.left, '40px');
  assert.equal(wCtx.chosenLook({ subtitleStyle: 'vertical', sourceLanguage: 'auto' }), 'plain');

  // Popup hints when vertical is selected with a non-ja/zh source language
  const { ctx, controls } = loadPopup();
  ctx.populateFontDropdowns = noop;
  ctx.setupEventListeners();
  await ctx.loadSettings();
  assert.equal(controls.verticalHint.style.display, 'none');

  controls.subtitleStyle.value = 'vertical';
  controls.sourceLanguage.value = 'auto';
  controls.subtitleStyle.dispatch('change');
  assert.equal(controls.verticalHint.style.display, '');
  assert.match(controls.verticalHint.textContent, /Japanese or Chinese.*Watch/i);

  controls.sourceLanguage.value = 'ja';
  controls.sourceLanguage.dispatch('change');
  assert.equal(controls.verticalHint.style.display, 'none');

  controls.sourceLanguage.value = 'zh';
  controls.sourceLanguage.dispatch('change');
  assert.equal(controls.verticalHint.style.display, 'none');

  controls.sourceLanguage.value = 'ko';
  controls.sourceLanguage.dispatch('change');
  assert.equal(controls.verticalHint.style.display, '');
});

test('item 15: warns when all subtitle lines are turned off and clears when one is re-enabled', async () => {
  const { ctx, controls } = loadPopup();
  const statusEl = ctx.document.getElementById('statusMessage');
  ctx.populateFontDropdowns = noop;
  ctx.setupEventListeners();
  await ctx.loadSettings();
  assert.equal(statusEl.textContent, '');

  controls.showOriginal.checked = false;
  controls.showOriginal.dispatch('change');
  assert.equal(statusEl.textContent, '');  // Translation is still on

  controls.showEnglish.checked = false;
  controls.showEnglish.dispatch('change');
  assert.match(statusEl.textContent, /All subtitle lines are off/);

  controls.showRomaji.checked = true;
  controls.showRomaji.dispatch('change');
  assert.equal(statusEl.textContent, '');

  // Switching From to English hides Reading, leaving zero visible lines checked again
  controls.sourceLanguage.value = 'en';
  controls.sourceLanguage.dispatch('change');
  assert.match(statusEl.textContent, /All subtitle lines are off/);

  controls.showOriginal.checked = true;
  controls.showOriginal.dispatch('change');
  assert.equal(statusEl.textContent, '');
});

test('item 15: History SRT export confirms exported language in a toast without extra server calls', async () => {
  const { ctx, setStored } = loadPopup();
  const calls = [];
  const toasts = [];
  const downloads = [];
  ctx.chrome.runtime.sendMessage = (msg, cb) => {
    calls.push(msg.request);
    cb({ ok: true, status: 200, data: { content: '1\n00:00:01,000 --> 00:00:02,000\nこんにちは\nBonjour\n', count: 1, format: 'srt' } });
  };
  ctx.downloadText = (content, name) => downloads.push([name, content]);
  ctx.showToast = (message, type) => toasts.push([message, type]);

  setStored({ targetLanguage: 'French', showEnglish: true });
  await ctx.exportHistoryEntry({ video_key: 'yt:1', title: 'Chanson', language: 'ja', model: 'small' });
  assert.equal(calls.length, 1);  // no extra server call to probe cached languages
  assert.equal(calls[0].path, '/library/export');
  assert.equal(calls[0].query.target, 'French');
  assert.equal(downloads.length, 1);
  assert.equal(toasts.length, 1);
  assert.match(toasts[0][0], /Japanese/);
  assert.match(toasts[0][0], /French/);

  // Turning off Translation on Watch exports source language only and says why
  setStored({ targetLanguage: 'French', showEnglish: false });
  await ctx.exportHistoryEntry({ video_key: 'yt:1', title: 'Chanson', language: 'ja', model: 'small' });
  assert.equal(calls.length, 2);
  assert.equal(calls[1].query.target, '');
  assert.equal(toasts.length, 2);
  assert.match(toasts[1][0], /Japanese/);
  assert.match(toasts[1][0], /Translation is off/i);
});
