// Accessibility check of extension/popup.html against WCAG 2.2 A/AA in light
// and dark colour schemes, across all four tabs. Runs offline against the
// static popup file with a stubbed chrome API (no Yume server).

import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { chromium } from 'playwright';
import AxeBuilder from '@axe-core/playwright';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const POPUP_URL = pathToFileURL(path.join(ROOT, 'extension', 'popup.html')).href;
const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22a', 'wcag22aa'];
const TABS = ['watch', 'look', 'models', 'more'];

let browser;

before(async () => {
  browser = await chromium.launch({
    // Match extension.e2e.mjs: Edge on Windows, Chromium elsewhere (or BROWSER=...)
    channel: process.env.BROWSER || (process.platform === 'win32' ? 'msedge' : 'chromium'),
    headless: !process.env.HEADED,
  });
});

after(async () => {
  await browser?.close();
});

async function openStubbedPopup(colorScheme, { connected = false } = {}) {
  const context = await browser.newContext({ colorScheme });
  const page = await context.newPage();
  await page.addInitScript((isConnected) => {
    const apiResponse = (req) => {
      if (!isConnected) return { ok: false, status: 0, data: { error: 'Server offline' } };
      const p = req?.path || '';
      if (p === '/health') return { ok: true, status: 200, data: { status: 'ready', device: 'cpu', model: 'large-v3-turbo' } };
      if (p === '/translation/health') return { ok: true, status: 200, data: { up: true, backend: 'llamacpp', address: '127.0.0.1:5000' } };
      if (p === '/translation/models') return { ok: true, status: 200, data: { backend: 'llamacpp', models: [{ name: 'test-model' }] } };
      if (p === '/blacklist') return { ok: true, status: 200, data: { blacklist: ['Sample phrase'] } };
      if (p === '/stats') {
        return {
          ok: true, status: 200,
          data: {
            model: 'large-v3-turbo', device: 'cpu', compute_type: 'int8',
            regions_transcribed: 3, segments_produced: 20, avg_whisper_time: 1.2,
            last_region_whisper_time: 1.1, total_audio_seconds: 60, lines_translated: 20,
            hallucinations_filtered: 1, blacklist_size: 1, uptime_human: '5m',
            library_size: 1, active: 0,
            gpu: { gpu_name: 'Test GPU', vram_used_mb: 1024, vram_total_mb: 8192, gpu_util_pct: 12, gpu_temp_c: 50 },
          },
        };
      }
      if (p === '/library') {
        return {
          ok: true, status: 200,
          data: {
            videos: [{ video_key: 'yt:abc', title: 'Sample Video', language: 'ja', model: 'large-v3-turbo', regions_done: 2, regions_total: 2, last_used: 1700000000 }],
          },
        };
      }
      return { ok: true, status: 200, data: {} };
    };

    globalThis.chrome = {
      runtime: {
        getManifest: () => ({ version: '0.3.0' }),
        getURL: (p = '') => `chrome-extension://yume-a11y/${p}`,
        sendMessage: (msg, cb) => {
          if (msg?.type === 'YUME') {
            cb?.(isConnected
              ? { ok: true, state: 'running', managed: true }
              : { ok: false, unavailable: true });
            return;
          }
          cb?.(apiResponse(msg?.request));
        },
      },
      storage: {
        onChanged: { addListener: () => {} },
        local: {
          get: (_keys, cb) => {
            const res = isConnected ? { settings: { showRomaji: true, glassEnabled: true } } : {};
            if (cb) cb(res);
            return Promise.resolve(res);
          },
          set: (_obj, cb) => {
            if (cb) cb();
            return Promise.resolve();
          },
          remove: (_keys, cb) => {
            if (cb) cb();
            return Promise.resolve();
          },
        },
      },
      tabs: {
        query: async () => [{ id: 1, url: 'https://example.com/watch?v=1' }],
        sendMessage: async () => ({ success: true, active: isConnected, hasVideo: true }),
      },
      commands: {
        getAll: (cb) => cb([
          { name: 'toggle-subtitles', shortcut: 'Alt+Y', description: 'Toggle subtitles on/off' },
          { name: 'subtitles-later', shortcut: 'Alt+Period', description: 'Subtitles 0.3 s later' },
        ]),
      },
      permissions: {
        contains: async () => true,
        request: async () => true,
      },
    };
  }, connected);
  await page.goto(POPUP_URL);
  await page.waitForSelector('#yumeVersion');
  return { context, page };
}

function formatViolations(label, violations) {
  return violations.map((v) => {
    const nodes = v.nodes.map((n) => `    - ${n.target.join(', ')}: ${n.failureSummary}`).join('\n');
    return `[${label}] ${v.id} (${v.impact}): ${v.help}\n${nodes}`;
  }).join('\n');
}

async function scanAllTabs(page, label) {
  const blocking = [];
  for (const tab of TABS) {
    await page.click(`#tab-${tab}`);
    // Expand any collapsed sections and wait for finite transitions (e.g. pane fade-in)
    await page.evaluate(async (tabName) => {
      const pane = document.getElementById(`pane-${tabName}`);
      for (const toggle of pane.querySelectorAll('.yume-section.collapsed .section-toggle')) {
        toggle.click();
      }
      const bl = pane.querySelector('#toggleBlacklistView');
      if (bl && bl.getAttribute('aria-expanded') === 'false') bl.click();
      await Promise.all(
        document.getAnimations({ subtree: true })
          .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
          .map((a) => a.finished),
      );
    }, tab);
    const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
    for (const v of results.violations) {
      if (v.impact === 'serious' || v.impact === 'critical') {
        blocking.push(formatViolations(`${label} / tab:${tab}`, [v]));
      } else {
        console.log(`Note (minor/moderate):\n${formatViolations(`${label} / tab:${tab}`, [v])}`);
      }
    }
  }
  return blocking;
}

for (const colorScheme of ['light', 'dark']) {
  for (const connected of [false, true]) {
    const state = connected ? 'active+connected' : 'asleep+offline';
    test(`popup passes WCAG 2.2 A/AA (${colorScheme} mode, ${state})`, async () => {
      const { context, page } = await openStubbedPopup(colorScheme, { connected });
      try {
        const blocking = await scanAllTabs(page, `${colorScheme} / ${state}`);
        assert.deepEqual(blocking, [], blocking.join('\n\n'));
      } finally {
        await context.close();
      }
    });
  }
}
