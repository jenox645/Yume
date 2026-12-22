// ============================================================================
// SUBTITLE SESSION
//
// Asks the local Yume server for a subtitle job for this video, polls it, and
// shows the cue under the playhead. The server does all the work (download,
// Whisper, translation, romanization, caching); this file only renders.
//
// Events dispatched on window (consumed by content.js → SubtitleWindow):
//   display-subtitle {original, english, romaji, confidence, timing}
//   video-playing    {playing}
//   display-status   {message, type}
//   display-notice   {message, language}  — '' clears it; language: the one heard, to switch to
//   display-error    {message}
//   chunk-progress   {done, total, complete, lines, translated, status, readyTo}
//   prefetch-ready   — first visible line available
//   pipeline-reset   — a new run started
// ============================================================================

const POLL_ACTIVE_MS = 1000;   // while transcribing/translating
const POLL_IDLE_MS = 4000;     // job done: only blacklist edits can still change lines
const POLL_HIDDEN_MS = 5000;   // tab in background
const HEALTH_WAIT_S = 120;     // how long to wait for the Whisper model to load
const START_WAIT_S = 900;      // starting Yume ourselves (first run downloads the model)
const START_GRACE_S = 15;      // the helper may not have written its state yet
const NOT_RUNNING = 'Yume is not running — start it with START_YUME (or turn on one-click start: ' +
  '"python pocket_yume.py autostart on")';
// The browser cuts an open page off from an extension that was reloaded or updated
const RELOADED = 'Yume was reloaded or updated — reload this page (F5) to go on';
const cutOff = () => !chrome.runtime?.id;

// eslint-disable-next-line no-redeclare
class SubtitleSession {
  constructor() {
    this.active = false;
    this.video = null;
    this.videoId = null;
    this.jobId = null;
    this.rev = 0;
    this.status = 'idle';
    this.error = '';
    this.notice = '';           // the server's hint, e.g. the video sounds like another language
    this.progress = null;
    this.segments = new Map();  // id -> segment
    this.cues = [];             // visible segments sorted by start
    this.current = null;        // cue on screen
    this.generation = 0;        // bumped on stop: stale async work checks it
    this.timingOffset = 0;      // seconds (+ = later)
    this.settings = {};
    this.params = null;
    this.streamUrl = '';        // the custom stream URL of this video, kept for a restart (content.js)
    this.checking = null;       // settles once the initial server check moves past immediate errors
    this._pollTimer = null;
    this._readySignaled = false;
    this._unreachable = 0;  // consecutive polls that got no answer
    this._waitingStatus = '';

    this._onTime = () => this._render();
    this._onSeek = () => {
      this._render(true);  // karaoke re-times a line sought into
      if (this.status !== 'done' && this.status !== 'error') this.refresh();
    };
    this._onPlayState = () => window.dispatchEvent(
      new CustomEvent('video-playing', { detail: { playing: !this.video?.paused } }));
    this._onStorage = (changes) => {
      if (changes.settings) {
        const s = changes.settings.newValue || {};
        this.settings = s;
        this.timingOffset = (s.timingOffset || 0) / 10;  // stored as tenths of a second
        this._render(true);
      }
    };
  }

  // ── lifecycle ──────────────────────────────────────────────────────────

  async start(video) {
    const gen = ++this.generation;
    const aborted = () => gen !== this.generation;
    let checked;
    this.checking = new Promise((resolve) => { checked = resolve; });
    this.video = video;
    this.active = true;
    this._readySignaled = false;
    window.dispatchEvent(new CustomEvent('pipeline-reset'));

    if (cutOff()) throw new Error(RELOADED);
    const { settings = {}, customStreamUrl } = await chrome.storage.local.get(['settings', 'customStreamUrl']);
    // Stopped meanwhile: stop() already ran its removeListener, so adding it
    // now would leave it registered for good
    if (aborted()) return false;
    this.settings = settings;
    this.streamUrl = customStreamUrl || this.streamUrl;
    this.timingOffset = (settings.timingOffset || 0) / 10;
    chrome.storage.onChanged.addListener(this._onStorage);

    await this._waitForServer(aborted, checked);
    if (aborted()) return false;

    this.videoId = SubtitleSession.videoId(video);
    // this.settings: the wait for the server can take minutes, and the popup may have changed them
    this.params = this._jobParams(this.settings, this.streamUrl);
    this._status('Starting...', 'loading');
    await this._createJob();
    if (aborted()) return false;
    // A custom stream URL is one-shot: the next video uses its own page URL
    if (customStreamUrl) chrome.storage.local.remove('customStreamUrl');

    video.addEventListener('timeupdate', this._onTime);
    video.addEventListener('seeked', this._onSeek);
    video.addEventListener('play', this._onPlayState);
    video.addEventListener('pause', this._onPlayState);
    this._schedulePoll(0, gen);
    return true;
  }

  _jobParams(settings, customStreamUrl) {
    const language = settings.sourceLanguage;
    return {
      url: window.location.href,
      video_id: this.videoId,
      stream_url: customStreamUrl || undefined,
      language: language && language !== 'auto' ? language : '',
      target: settings.showEnglish === false ? '' : (settings.targetLanguage || 'English'),
      romanize: settings.showRomaji === true,
      duration: Number.isFinite(this.video.duration) ? this.video.duration : 0,
      title: SubtitleSession.pageTitle(),
    };
  }

  stop() {
    this.generation++;
    this.active = false;
    clearTimeout(this._pollTimer);
    if (this.video) {
      this.video.removeEventListener('timeupdate', this._onTime);
      this.video.removeEventListener('seeked', this._onSeek);
      this.video.removeEventListener('play', this._onPlayState);
      this.video.removeEventListener('pause', this._onPlayState);
    }
    chrome.storage.onChanged.removeListener(this._onStorage);
    // Not awaited: the server stops working on it, the page does not wait for that
    if (this.jobId) SubtitleSession.api({ method: 'POST', path: `/jobs/${this.jobId}/leave` });
    this.segments.clear();
    this.cues = [];
    this.current = null;
    this.progress = null;
    this._waitingStatus = '';
    this.jobId = null;
    this.rev = 0;
    this.notice = '';
  }

  // Poll now instead of at the next interval (a finished job polls every 4 s):
  // blacklist edits from the popup should show at once.
  refresh() {
    if (this.active && this.jobId) this._schedulePoll(0, this.generation);
  }

  async setRomanize(on) {
    if (this.params) this.params.romanize = on;
    if (this.jobId) await SubtitleSession.api({ method: 'POST', path: `/jobs/${this.jobId}/options`, body: { romanize: on } });
  }

  // ── server ─────────────────────────────────────────────────────────────

  static api(request) {
    return new Promise((resolve) => {
      if (cutOff()) { resolve({ ok: false, status: 0, cutOff: true, data: { error: RELOADED } }); return; }
      chrome.runtime.sendMessage({ type: 'API', request }, (resp) => {
        resolve(chrome.runtime.lastError ? { ok: false, status: 0, data: { error: chrome.runtime.lastError.message } } : resp);
      });
    });
  }

  static yume(cmd) {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage({ type: 'YUME', cmd }, (resp) => {
        resolve(chrome.runtime.lastError || !resp ? { ok: false, unavailable: true } : resp);
      });
    });
  }

  // Wait until the server is ready. When it is not running at all, start it
  // through the native helper (one-click start) and wait for it to come up.
  async _waitForServer(aborted, checked = () => {}) {
    this._status('Checking server...', 'loading');
    const wait = { since: Date.now(), started: false };  // started: we asked the helper to start Yume
    while (!aborted()) {
      const r = await SubtitleSession.api({ path: '/health', timeout: 5000 });
      if (r.ok && r.data?.status === 'ready') return;
      if (!await this._waitStep(r, wait, aborted)) return;
      checked();  // loading or booting via one-click start: don't hold up the popup
      await new Promise((res) => setTimeout(res, 2000));
    }
  }

  // One /health answer that is not "ready". False: aborted meanwhile.
  async _waitStep(r, wait, aborted) {
    const st = r.data?.status;
    if (st === 'error') throw new Error(`Whisper could not load its model: ${r.data.error || 'unknown error'}`);
    const waited = Math.round((Date.now() - wait.since) / 1000);
    if (st === 'loading') {
      this._showLoading(waited, wait.started ? START_WAIT_S : HEALTH_WAIT_S);
      return true;
    }
    if (r.status !== 0) throw new Error(r.data?.error || `Server error ${r.status}`);
    if (wait.started) return this._watchStart(aborted, waited);
    if (!await this._startYume(aborted)) return false;
    wait.started = true;
    wait.since = Date.now();
    return true;
  }

  _showLoading(waited, limit) {
    if (waited > limit) throw new Error('Model loading timed out — restart Yume');
    this._status(`Loading the speech model... (${waited}s)`, 'loading');
  }

  // Ask the native helper to start Yume. False: aborted meanwhile.
  async _startYume(aborted) {
    this._status('Starting Yume...', 'loading');
    const s = await SubtitleSession.yume('start');
    if (aborted()) return false;
    if (!s.ok) throw new Error(s.unavailable ? NOT_RUNNING : s.error || 'Yume could not start');
    return true;
  }

  // Yume is starting: show the helper's progress, fail if it stopped or takes
  // too long. False: aborted meanwhile.
  async _watchStart(aborted, waited) {
    const s = await SubtitleSession.yume('status');
    if (aborted()) return false;
    if (s.ok && s.state === 'stopped' && waited > START_GRACE_S) {
      throw new Error(s.last_error ? `Yume could not start: ${s.last_error}` : 'Yume stopped while starting — see logs/service.log');
    }
    if (waited > START_WAIT_S) throw new Error('Yume is taking too long to start — see logs/service.log');
    this._status(`${(s.message || 'Starting Yume…').replace(/…$/, '')}... (${waited}s)`, 'loading');
    return true;
  }

  async _createJob() {
    const gen = this.generation;
    // t: where playback starts (YouTube resumes where you left off) — what to transcribe first
    const t = this.video && Number.isFinite(this.video.currentTime) ? this.video.currentTime : 0;
    const r = await SubtitleSession.api({
      method: 'POST', path: '/jobs', body: { ...this.params, t: Number(t.toFixed(1)) }, timeout: 20000,
    });
    if (gen !== this.generation) {
      // Stopped meanwhile: stop() did not know this job yet, so nothing told the server
      if (r.ok) SubtitleSession.api({ method: 'POST', path: `/jobs/${r.data.id}/leave` });
      return;
    }
    if (!r.ok) throw new Error(r.data?.error || `Server error ${r.status}`);
    this.jobId = r.data.id;
    this.rev = 0;
    // A recreated job (after a 404) starts from scratch: drop the old cues even
    // if the new snapshot is empty, or stale lines would stay on screen.
    this.segments.clear();
    this.cues = [];
    this._waitingStatus = '';
    this._apply(r.data);
    this._render(true);
  }

  _schedulePoll(delay, gen) {
    clearTimeout(this._pollTimer);
    this._pollTimer = setTimeout(() => this._poll(gen), delay);
  }

  async _poll(gen) {
    if (gen !== this.generation || !this.jobId) return;
    const t = this.video ? this.video.currentTime : 0;
    const r = await SubtitleSession.api({
      path: `/jobs/${this.jobId}`, query: { since: String(this.rev), t: t.toFixed(1) }, timeout: 10000,
    });
    if (gen !== this.generation) return;
    if (!await this._handlePoll(r)) return;
    const delay = document.hidden ? POLL_HIDDEN_MS
      : (this.status === 'done' || !r.ok) ? POLL_IDLE_MS : POLL_ACTIVE_MS;
    this._schedulePoll(delay, gen);
  }

  // False: the job failed or the session was stopped, polling ends.
  async _handlePoll(r) {
    if (r.cutOff) {
      if (this.status !== 'done') this._fail(RELOADED);  // a finished job's lines are all here: they play on
      return false;
    }
    const wasLost = this._unreachable >= 3;
    if (r.status === 404) {
      // Server restarted, cache cleared or Whisper model switched: start over
      // (the server reloads whatever it already has cached).
      try { await this._createJob(); } catch (e) { this._fail(e.message); return false; }
      this._unreachable = 0;
    } else if (r.ok) {
      this._unreachable = 0;
      this._apply(r.data);
      if (this.status === 'error') { this._fail(this.error); return false; }
    } else if (r.status === 0 && ++this._unreachable === 3) {
      return this._lostContact();
    }
    // Without a line on screen, "Lost contact" stayed up until the next one
    if (wasLost && !this._unreachable && this.cues.length && !this._hasVisibleText(this.current)) {
      this._status(this._waitingStatus, 'loading');
    }
    return true;
  }

  // False: Yume itself stopped, nothing will answer again. Otherwise keep
  // polling: a restarted server answers 404 and the job is recreated.
  async _lostContact() {
    const gen = this.generation;
    const s = await SubtitleSession.yume('status');
    if (gen !== this.generation) return false;  // its error would end the next video's session
    if (s.ok && s.state === 'stopped') {
      this._fail(`${s.last_error || 'Yume stopped'} — press Turn subtitles on in the Yume popup to start it again`);
      return false;
    }
    this._status('Lost contact with the Yume server — retrying...', 'loading');
    return true;
  }

  _apply(snap) {
    this.status = snap.status;
    this.error = snap.error || '';
    this.progress = snap.progress;
    const changed = this._mergeSegments(snap.segments || []);
    this.rev = Math.max(this.rev, snap.rev || 0);
    this._showNotice(snap.notice || '', snap.heard_language || '');
    if (changed) this._cuesChanged();
    const p = snap.progress || {};
    this._reportProgress(snap.status, p);
    if (!this.cues.length) {
      const [msg, type] = SubtitleSession.waitingMessage(snap.status, p);
      if (msg) {
        this._waitingStatus = msg;
        this._status(msg, type);
      }
    } else if (!changed && (!this.current || this._waitingStatus)) {
      this._render();
    }
  }

  // The video sounds like another language than the one picked: a line of
  // its own, above the subtitles (a status is hidden once lines play, and the
  // check needs two regions, so it comes after the first lines)
  _showNotice(notice, language) {
    if (notice === this.notice) return;
    this.notice = notice;
    window.dispatchEvent(new CustomEvent('display-notice', { detail: { message: notice, language } }));
  }

  _mergeSegments(segments) {
    for (const seg of segments) {
      if (seg.hidden) this.segments.delete(seg.id);
      else this.segments.set(seg.id, seg);
    }
    return segments.length > 0;
  }

  _reportProgress(status, p) {
    window.dispatchEvent(new CustomEvent('chunk-progress', {
      detail: {
        done: p.regions_done || 0, total: p.regions_total || 0, complete: status === 'done',
        lines: p.lines || 0, translated: p.translated || 0, status, readyTo: p.ready_to || 0,
      },
    }));
  }

  _cuesChanged() {
    this.cues = [...this.segments.values()].sort((a, b) => a.start - b.start);
    const readyNow = !this._readySignaled && this.cues.some((c) => this._hasVisibleText(c));
    if (readyNow) this._readySignaled = true;
    this._render(true);
    if (readyNow) window.dispatchEvent(new CustomEvent('prefetch-ready'));
  }

  _hasVisibleText(cue) {
    if (!cue) return false;
    const s = this.settings;
    return (s.showOriginal !== false && Boolean(cue.text))
      || (s.showEnglish !== false && Boolean(cue.translation))
      || (s.showRomaji === true && Boolean(cue.romaji));
  }

  _awaitingLlm(cue = null) {
    if (this.status === 'done' || this.status === 'error') return false;
    const s = this.settings;
    const needTr = s.showEnglish !== false && (!cue || !cue.translation);
    const needRoma = s.showRomaji === true && (!cue || !cue.romaji);
    return needTr || needRoma;
  }

  _waitingAt(t, show) {
    if (show) return !this._hasVisibleText(show) && this._awaitingLlm(show) ? 'Translating...' : '';
    const uncovered = this._uncoveredMessage(t);
    if (uncovered) return uncovered;
    return !this._readySignaled && this.cues.length && this._awaitingLlm() ? 'Translating...' : '';
  }

  // What the window says while there is no line yet: [message, type]
  static waitingMessage(status, p) {
    if (status === 'done' && p.regions_total > 0 && p.regions_failed === p.regions_total) {
      return ['Transcription failed — see More → Diagnostics in the Yume popup, then press Turn subtitles on to retry', 'error'];
    }
    const msg = {
      starting: 'Starting...', downloading: 'Downloading audio...', separating: 'Separating the vocals...',
      transcribing: 'Transcribing...', translating: 'Translating...', done: 'No vocals detected in this video',
    }[status];
    return [msg, status === 'done' ? 'info' : 'loading'];
  }

  // Has Whisper finished the region containing t? null when `covered` is absent.
  static isCovered(progress, t) {
    if (!Array.isArray(progress?.covered)) return null;
    return progress.covered.some(([start, end]) => t >= start && t <= end);
  }

  _uncoveredMessage(t) {
    if (!['starting', 'downloading', 'separating', 'transcribing'].includes(this.status)) return '';
    if (SubtitleSession.isCovered(this.progress, Math.max(0, t)) !== false) return '';
    return SubtitleSession.waitingMessage(this.status, this.progress || {})[0] || '';
  }

  _fail(message) {
    this.status = 'error';
    window.dispatchEvent(new CustomEvent('display-error', { detail: { message } }));
  }

  _status(message, type) {
    window.dispatchEvent(new CustomEvent('display-status', { detail: { message, type } }));
  }

  // ── rendering ──────────────────────────────────────────────────────────

  // Last cue that started at or before t (cues are sorted by start).
  static cueAt(cues, t) {
    let lo = 0, hi = cues.length - 1, best = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (cues[mid].start <= t) { best = mid; lo = mid + 1; } else { hi = mid - 1; }
    }
    return best >= 0 ? cues[best] : null;
  }

  _render(force = false) {
    if (!this.video || !this.active) return;
    // + = later: a +1 s offset shows each line 1 s after Whisper's timestamp,
    // so the lookup happens 1 s back in the track
    const t = this.video.currentTime - this.timingOffset;
    const show = this._cueToShow(t);
    const visible = this._hasVisibleText(show);
    const waiting = this._waitingAt(t, show);
    if (!force && show === this.current && waiting === this._waitingStatus) return;
    const prevWaiting = this._waitingStatus;
    this.current = show;
    this._waitingStatus = waiting;
    window.dispatchEvent(new CustomEvent('display-subtitle', {
      detail: show
        ? {
          original: show.text, english: show.translation, romaji: show.romaji, confidence: show.confidence,
          timing: {
            elapsed: Math.max(0, t - show.start),
            duration: show.end - show.start,
            // Karaoke word times, from the line's start: [start, end, from, to]
            words: (show.words || []).map(([s, e, from, to]) => [s - show.start, e - show.start, from, to]),
          },
        }
        : { original: '', english: '', romaji: '' },
    }));
    if (waiting) this._status(waiting, 'loading');
    else if (prevWaiting && !visible) this._status('', 'info');
  }

  _cueToShow(t) {
    const cue = SubtitleSession.cueAt(this.cues, t);
    // Show a cue only within its own span; the newest started cue wins, so a
    // long Whisper segment is cut off when the next line starts.
    if (cue && t < cue.end) return cue;
    // Short grace after a line ends so it stays readable — only while playback
    // is still inside/just after it (not after a seek away) and it still exists.
    const prev = this.current && this.segments.get(this.current.id);
    return prev && t >= prev.start && t < prev.end + 1.0 ? prev : null;
  }

  // ── popup helpers ──────────────────────────────────────────────────────

  getCurrentSubtitle() {
    const c = this.current;
    return c ? { original: c.text, english: c.translation, romaji: c.romaji, start: c.start, end: c.end } : null;
  }

  async exportSubtitles(format) {
    if (!this.jobId) return { success: false, error: 'No active session' };
    const r = await SubtitleSession.api({ path: `/jobs/${this.jobId}/export`, query: { format }, timeout: 15000 });
    // The title names the file (History exports were named after it; these were "yume-subtitles-<date>")
    return r.ok ? { success: true, title: this.params?.title || '', ...r.data } : { success: false, error: r.data?.error || 'Export failed' };
  }

  async getDiagnostics() {
    let events = [];
    if (this.jobId) {
      const r = await SubtitleSession.api({ path: `/jobs/${this.jobId}`, query: { since: String(this.rev), events: '1' } });
      if (r.ok) { events = r.data.events || []; this._apply(r.data); }
    }
    return {
      active: this.active, videoId: this.videoId, jobId: this.jobId, status: this.status, error: this.error,
      progress: this.progress, lines: this.cues.length, events,
    };
  }

  // The video's title: context for the translator (a song title tells it the
  // lines are lyrics) and the label in the popup's History. YouTube's "(3) "
  // notification count and " - YouTube" suffix are dropped.
  static pageTitle() {
    return String(document.title || '')
      .replace(/^\(\d+\+?\)\s*/, '')
      .replace(/\s+-\s+YouTube(?: Music)?$/, '')
      .trim()
      .slice(0, 200);
  }

  // Stable across reloads and identical for the same video on every visit.
  // YouTube: the video id (only on YouTube hosts — other sites use ?v= for
  // unrelated things). Elsewhere: the PAGE identity — host + path + the query
  // parameters that select the content (tracking/position ones dropped) — plus
  // the duration. Never the media src: CDN URLs carry per-load tokens and
  // blob:/MediaSource URLs change on every load, which made every visit
  // re-download and re-transcribe.
  static videoId(video) {
    const loc = window.location;
    const params = new URLSearchParams(loc.search);
    const youtube = SubtitleSession.youtubeId(loc, params);
    if (youtube) return youtube;
    for (const k of [...params.keys()]) {
      if (/^(utm_.*|t|time|start|ref|si|feature|fbclid|gclid|list|index|pp)$/.test(k)) params.delete(k);
    }
    params.sort();
    const query = params.toString();
    const v = video || document.querySelector('video');
    const dur = Number.isFinite(v?.duration) ? Math.round(v.duration) : '';
    return `${loc.hostname}${loc.pathname}${query ? '?' + query : ''}#${dur}`.slice(0, 200);
  }

  static youtubeId(loc, params) {
    const host = loc.hostname.replace(/^(www|m|music)\./, '');
    if (host !== 'youtube.com' && host !== 'youtube-nocookie.com' && host !== 'youtu.be') return null;
    if (params.get('v')) return params.get('v');
    // /shorts/ID, /live/ID, /embed/ID, youtu.be/ID: the same video as watch?v=ID (same cache)
    const m = loc.pathname.match(host === 'youtu.be' ? /^\/([\w-]{11})/ : /^\/(?:shorts|live|embed)\/([\w-]{11})/);
    return m ? m[1] : null;
  }
}

if (typeof window !== 'undefined') { window.SubtitleSession = SubtitleSession; }
