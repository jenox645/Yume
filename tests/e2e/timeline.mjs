// What the overlay showed, ten times a second, and what was wrong with it.
//
// record() runs inside the extension's own world on the page (stress.mjs puts it
// there): it notes the playhead, the texts on screen, and every change of the
// session's lines. judge() reads such a recording afterwards. Kept apart so that
// it can be tested without a browser: tests/js/timeline.test.mjs.

/* global SubtitleSession, SubtitleWindow, window, setInterval, URLSearchParams -- record() runs in the page */

export function record() {
  if (typeof SubtitleSession === 'undefined' || typeof SubtitleWindow === 'undefined') return false;
  if (globalThis.__yumeRecord) return true;
  const rec = globalThis.__yumeRecord = { samples: [], cues: [], marks: [] };
  let session = null, win = null;
  const hook = (cls, name, keep) => {
    const was = cls.prototype[name];
    cls.prototype[name] = function (...args) { keep(this); return was.apply(this, args); };
  };
  hook(SubtitleSession, 'start', (s) => { session = s; });
  hook(SubtitleWindow, 'updateStatus', (w) => { win = w; });
  for (const type of ['seeking', 'seeked', 'emptied', 'pause', 'play']) {
    document.addEventListener(type, () => rec.marks.push({ at: Date.now(), type }), true);
  }
  let job = null;
  let known = new Map();
  const text = (cls) => {
    const el = win?.element?.isConnected && win.element.querySelector(`.subtitle-${cls}`);
    return el && el.style.display !== 'none' ? el.textContent.trim() : '';
  };
  setInterval(() => {
    const at = Date.now();
    const v = document.querySelector('video');
    const nowJob = session?.active ? session.jobId : null;
    if (nowJob !== job) { job = nowJob; known = new Map(); }
    if (job) {
      for (const s of session.segments.values()) {
        const line = [s.start, s.end, s.text, s.translation].join('|');
        if (known.get(s.id) !== line) {
          known.set(s.id, line);
          rec.cues.push({ at, job, id: s.id, start: s.start, end: s.end, text: s.text.trim(), translation: (s.translation || '').trim() });
        }
      }
      for (const id of known.keys()) {
        if (!session.segments.has(id)) { known.delete(id); rec.cues.push({ at, job, id, gone: true }); }
      }
    }
    rec.samples.push({
      at, t: v ? v.currentTime : 0, paused: !v || v.paused, video: new URLSearchParams(window.location.search).get('v'),
      job, target: session?.params?.target || '', status: session?.status, off: session?.timingOffset || 0, hidden: session?.settings?.showEnglish === false,
      original: text('original'), english: text('english'), message: text('status'), notice: text('notice'),
      heard: session?.progress && SubtitleSession.isCovered(session.progress, v ? v.currentTime : 0),
      windows: document.querySelectorAll('yume-subtitles').length,
    });
  }, 100);
  return true;
}

const CALM_MS = 1200;     // after a seek, a new job or a new video the old line may still be up this long
const SLOW_MS = 700;      // timeupdate comes four times a second: a change shows within this
const SETTLED_MS = 20000; // playing on undisturbed for so long, every line should come with its translation
const LATE_S = 4;          // ...unless it was heard only this long before its end
const EDGE_S = 0.35;

// The line the page should show: the newest one started, while it lasts (session.js, _cueToShow)
function due(cues, t) {
  let best = null;
  for (const c of cues.values()) if (c.start <= t && (!best || c.start > best.start)) best = c;
  return best && t < best.end ? best : null;
}

// → { problems: [text], corrected: [text], shown: [{text, at, waited}] }: `waited` ms for the translation, null if it never came
export function judge({ samples, cues, marks }) {
  const problems = [];
  const said = new Set();
  const problem = (key, text) => { if (!said.has(key)) { said.add(key); problems.push(text); } };
  const lines = new Map();         // the page's lines right now
  const translations = new Map();  // text -> every translation it had under this job
  const corrected = [];            // lines cut short because their moment was heard again, whole
  const shown = [];
  let ci = 0, mi = 0, job = null, video = null, calmFrom = 0, playFrom = 0;
  let wrong = null, bare = null, last = null, entry = null;
  for (const s of samples) {
    const disturbed = (from) => { calmFrom = from + CALM_MS; playFrom = from + SETTLED_MS; wrong = bare = last = null; };
    for (; mi < marks.length && marks[mi].at <= s.at; mi++) disturbed(marks[mi].at);
    if (s.job !== job || s.video !== video) {
      job = s.job; video = s.video; lines.clear(); translations.clear(); entry = null;
      disturbed(s.at);
    }
    for (; ci < cues.length && cues[ci].at <= s.at; ci++) {
      const c = cues[ci];
      if (c.job !== job) continue;
      if (c.gone) { lines.delete(c.id); continue; }
      lines.set(c.id, { ...c, since: lines.get(c.id)?.since ?? c.at, translatedAt: c.translation ? lines.get(c.id)?.translatedAt ?? c.at : 0 });
      if (!translations.has(c.text)) translations.set(c.text, new Set());
      if (c.translation) translations.get(c.text).add(c.translation);
    }
    const t = s.t - s.off;
    const where = `at ${t.toFixed(1)} s`;
    if (s.windows > 1) problem('windows', `${s.windows} subtitle windows on the page`);

    if (s.original && s.original !== entry?.text) {
      entry = { text: s.original, at: s.at, t, waited: s.english ? 0 : null, settled: s.at > playFrom, hidden: s.hidden };
      const cue = [...lines.values()].find((c) => c.text === s.original && t < c.end + 1);
      if (cue && t + (cue.since - s.at) / 1000 > cue.end - LATE_S) entry.settled = false;
      shown.push(entry);
    } else if (s.original && entry.waited === null && s.english) entry.waited = s.at - entry.at;
    else if (!s.original) entry = null;

    if (s.at < calmFrom) continue;
    if (s.original && !translations.has(s.original)) problem(`stale ${s.original}`, `${where}: "${s.original.slice(0, 40)}" is no line of this video's job`);
    else if (s.original) {
      if (s.english && !translations.get(s.original).has(s.english)) {
        problem(`foreign ${s.original}`, `${where}: "${s.original.slice(0, 40)}" shows "${s.english.slice(0, 40)}", never its translation`);
      }
      if (last?.original === s.original && last.english && !s.english && !s.hidden) {
        problem(`lost ${s.original}`, `${where}: "${s.original.slice(0, 40)}" lost its translation again`);
      }
    }

    // The line that is due is the one on screen
    const want = due(lines, t);
    if (want && s.original !== want.text) {
      if (wrong?.id !== want.id) wrong = { id: want.id, at: s.at };
      else if (s.at - wrong.at > SLOW_MS) {
        problem(`wrong ${want.start}`, `${where}: "${want.text.slice(0, 40)}" (${want.start}-${want.end}) is due, on screen is "${s.original.slice(0, 40)}"`);
      }
    } else wrong = null;
    if (want && !s.hidden && want.translation && s.original === want.text && !s.english) {
      if (bare?.id !== want.id) bare = { id: want.id, at: s.at };
      else if (s.at - bare.at > SLOW_MS) problem(`bare ${want.start}`, `${where}: "${want.text.slice(0, 40)}" has a translation that is not shown`);
    } else bare = null;

    // Gone before its end, with nothing in its place
    if (last && last.original && !s.original && last.end && t < last.end - EDGE_S && t >= last.t) {
      const gone = ![...lines.values()].some((c) => c.text === last.original && t >= c.start && t < c.end);
      if (gone && s.heard) corrected.push(`${where}: "${last.original.slice(0, 40)}"`);
      else problem(`vanished ${last.original} ${last.end}`, `${where}: "${last.original.slice(0, 40)}" vanished ${(last.end - t).toFixed(1)} s before its end`);
    }
    const on = [...lines.values()].find((c) => c.text === s.original && t >= c.start - EDGE_S && t < c.end + 1 + EDGE_S);
    if (s.original && !on && !(last?.original === s.original)) {
      problem(`moment ${s.original}`, `${where}: "${s.original.slice(0, 40)}" does not belong to this moment`);
    }
    last = { original: s.original, english: s.english, t, end: on ? on.end : s.original && last?.original === s.original ? last.end : 0 };
  }
  for (const e of shown) {
    if (e.settled && e.waited === null && !e.hidden) problem(`untranslated ${e.text}`, `at ${e.t.toFixed(1)} s: "${e.text.slice(0, 40)}" came and went without a translation, long after the start`);
  }
  return { problems, corrected, shown };
}

// Whose translation is it? Each line is translated once more, alone, and compared
// with what it and its neighbours were given: a reply one line off looks like its neighbour's.
const grams = (s) => {
  const w = ` ${s.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim()} `;
  const out = new Set();
  for (let i = 0; i + 3 <= w.length; i++) out.add(w.slice(i, i + 3));
  return out;
};
export function alike(a, b) {
  const [x, y] = [grams(a), grams(b)];
  let both = 0;
  for (const g of x) if (y.has(g)) both++;
  return x.size + y.size ? (2 * both) / (x.size + y.size) : 0;
}

// lines: [{text, translation, alone}] in order → the ones that carry a neighbour's translation
export function misplaced(lines) {
  return lines.filter((l, i) => {
    if (!l.translation || !l.alone) return false;
    const own = alike(l.translation, l.alone);
    return [-2, -1, 1, 2].some((d) => {
      const n = lines[i + d];
      return n?.alone && n.text !== l.text && alike(l.translation, n.alone) > Math.max(0.45, own + 0.3);
    });
  });
}
