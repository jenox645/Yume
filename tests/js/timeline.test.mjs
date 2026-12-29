// The judge of the real-playback tests (tests/e2e/timeline.mjs): each fault it
// looks for, made on purpose in a recording, and a clean one it must leave alone.
//
// Run: npm test

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { alike, judge, misplaced } from '../e2e/timeline.mjs';

const LINES = [
  { id: 1, start: 2, end: 5, text: 'one', translation: 'first' },
  { id: 2, start: 5, end: 9, text: 'two', translation: 'second' },
  { id: 3, start: 30, end: 34, text: 'three', translation: 'third' },
];

// A clean playback from 0 s, ten samples a second; `change` spoils it
function recording(change = () => {}, seconds = 40) {
  const cues = LINES.map((l) => ({ at: 1000, job: 'j', ...l }));
  const samples = [];
  for (let i = 0; i < seconds * 10; i++) {
    const t = i / 10;
    const line = LINES.find((l) => t >= l.start && t < l.end);
    samples.push({ at: 1000 + i * 100, t, video: 'v', job: 'j', off: 0, windows: 1, original: line?.text || '', english: line?.translation || '' });
  }
  const rec = { samples, cues, marks: [] };
  change(rec, (from, to, what) => samples.filter((s) => s.t >= from && s.t < to).forEach((s) => Object.assign(s, what)));
  return rec;
}
const said = (change) => judge(recording(change)).problems.join('\n');

test('a clean playback has no problems', () => {
  const { problems, shown } = judge(recording());
  assert.deepEqual(problems, []);
  assert.deepEqual(shown.map((s) => s.text), ['one', 'two', 'three']);
});

test('a line that vanishes before its end', () => {
  assert.match(said((r, set) => set(7, 9, { original: '', english: '' })), /"two" vanished 2\.0 s before its end/);
});

test('a line the full audio took back is a correction, one gone before its moment is heard is a fault', () => {
  const taken = (heard) => judge(recording((r, set) => {
    r.cues.push({ at: 1000 + 70 * 100, job: 'j', id: 2, gone: true });
    set(7, 9, { original: '', english: '', heard });
  }));
  assert.deepEqual(taken(true).problems, []);
  assert.equal(taken(true).corrected.length, 1);
  assert.match(taken(false).problems.join(), /"two" vanished/);
});

test('a line that is due and not shown, or shown late', () => {
  assert.match(said((r, set) => set(30, 32, { original: '', english: '' })), /"three" \(30-34\) is due, on screen is ""/);
  assert.equal(said((r, set) => set(30, 30.4, { original: '', english: '' })), '');  // timeupdate's own delay
});

test("another line's translation, a lost one, one never shown", () => {
  assert.match(said((r, set) => set(6, 9, { english: 'first' })), /"two" shows "first", never its translation/);
  assert.match(said((r, set) => set(7, 9, { english: '' })), /"two" lost its translation again/);
  assert.match(said((r, set) => set(30, 34, { english: '' })), /"three" has a translation that is not shown/);
});

test('a line left untranslated counts once playback has settled, not at the start', () => {
  const without = (id) => (r, set) => {
    r.cues.find((c) => c.id === id).translation = '';
    const l = LINES.find((x) => x.id === id);
    set(l.start, l.end, { english: '' });
  };
  assert.equal(said(without(2)), '');
  assert.match(said(without(3)), /"three" came and went without a translation/);
});

test("the last video's line left on screen, and a line at the wrong moment", () => {
  assert.match(said((r, set) => { set(12, 40, { job: 'k', video: 'w', original: 'two', english: 'second' }); }), /"two" is no line of this video's job/);
  assert.match(said((r, set) => set(20, 22, { original: 'one', english: 'first' })), /"one" does not belong to this moment/);
});

test('a jump explains a line that goes away', () => {
  assert.equal(said((r) => {
    r.marks.push({ at: 1000 + 70 * 100, type: 'seeking' });
    r.samples.slice(70).forEach((s) => Object.assign(s, { t: s.t + 100, original: '', english: '' }));
  }), '');
});

test("a neighbour's translation is found by the words it uses", () => {
  const lines = [
    { text: 'a', translation: 'The weather is lovely today', alone: 'The weather is nice today' },
    { text: 'b', translation: 'My sister bought a red car', alone: 'We missed the last train home' },
    { text: 'c', translation: '', alone: 'My sister has bought a red car' },
  ];
  assert.deepEqual(misplaced(lines).map((l) => l.text), ['b']);
  assert.ok(alike('same words', 'Same words!') > 0.95);
});
