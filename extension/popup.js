// Yume - Popup Script
// Settings UI + views of the server's state (status, blacklist, library, stats).
// Everything server-side goes through background.js ({type: 'API'}), which holds
// the API token.

// ============================================================================
// HELPERS
// ============================================================================

function api(request) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type: 'API', request }, (resp) => {
      resolve(chrome.runtime.lastError ? { ok: false, status: 0, data: { error: chrome.runtime.lastError.message } } : resp);
    });
  });
}

function yume(cmd) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type: 'YUME', cmd }, (resp) => {
      resolve(chrome.runtime.lastError || !resp ? { ok: false, unavailable: true } : resp);
    });
  });
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

async function sendToTab(message) {
  const tab = await activeTab();
  if (!tab?.id) throw new Error('No active tab');
  return chrome.tabs.sendMessage(tab.id, message);
}

// chrome.tabs.sendMessage's error on a page without the content script, in words
function tabError(e) {
  return /Receiving end does not exist|Could not establish connection/.test(e?.message || '')
    ? 'Yume is not loaded on this tab yet — reload the page (F5), then try again.'
    : (e?.message || String(e));
}

// A server action from a list row (remove, delete): a failure is said, not
// swallowed. True when it worked.
async function serverAction(request, failMessage) {
  const r = await api(request);
  if (!r.ok) showToast(r.data?.error || failMessage, 'error');
  return r.ok;
}

// Markup built here, every dynamic value through _escapeHtml(): parsed into an
// inert document (no scripts run, no images load) and moved in. Same result as
// innerHTML, which addons.mozilla.org's linter flags on every dynamic assignment.
function setHtml(el, html) {
  const doc = new window.DOMParser().parseFromString(`<body>${html}</body>`, 'text/html');
  el.replaceChildren(...doc.body.childNodes);
}

// Escapes quotes too — results are also interpolated into attribute values.
function _escapeHtml(text) {
  return String(text ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

function showToast(message, type = 'success') {
  document.querySelectorAll('.yume-toast').forEach(t => t.remove());
  const toast = document.createElement('div');
  toast.className = `yume-toast ${type}`;
  toast.setAttribute('role', type === 'error' ? 'alert' : 'status');  // read out by screen readers
  toast.textContent = message;
  document.body.appendChild(toast);
  setTimeout(() => { toast.classList.add('fade-out'); setTimeout(() => toast.remove(), 300); }, 1500);
}

function flash(el, text, kind = '', ms = 4000) {
  if (!el) return;
  el.textContent = text;
  el.className = ('status-message ' + kind).trim();
  if (ms) {
    setTimeout(() => {
      if (el.textContent !== text) return;
      el.textContent = '';
      el.className = 'status-message';
      if (el === document.getElementById('statusMessage')) updateLineWarning();
    }, ms);
  }
}

function downloadText(content, filename, mime) {
  const url = URL.createObjectURL(new Blob([content], { type: mime }));
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a); a.click(); a.remove();
  // Not at once: Firefox reads the blob after click() returns, and a revoked
  // URL cancels the download
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// "yume-<title>.srt": the video's title made safe for a file name
function exportName(title, ext) {
  const safe = String(title || '').replace(/[\\/:*?"<>|\s]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 60);
  return `yume-${safe || new Date().toISOString().slice(0, 16).replace(/[T:]/g, '-')}.${ext}`;
}

// Destructive buttons act on a second click within 4 s (confirm() is not
// available in Firefox popups). True when this click is the confirming one.
function confirmedClick(btn, prompt) {
  if (btn.dataset.armed) {
    clearTimeout(Number(btn.dataset.armed));
    btn.textContent = btn.dataset.label;
    delete btn.dataset.armed;
    return true;
  }
  btn.dataset.label = btn.textContent;
  btn.textContent = prompt;
  btn.dataset.armed = String(setTimeout(() => { btn.textContent = btn.dataset.label; delete btn.dataset.armed; }, 4000));
  return false;
}

// ============================================================================
// CONSTANTS
// ============================================================================

const ROMA_LABELS = {
  ja: { name: 'Romaji', hint: '(Romaji)' },
  zh: { name: 'Pinyin', hint: '(Pinyin)' },
  ko: { name: 'Romanization', hint: '(Romanization)' },
  ru: { name: 'Transliteration', hint: '(Latin)' },
  ar: { name: 'Transliteration', hint: '(Latin, via the LLM)' },
};

const SOURCE_NAMES = {
  ja: 'Japanese', zh: 'Chinese', ko: 'Korean', en: 'English', fr: 'French',
  de: 'German', es: 'Spanish', pt: 'Portuguese', ru: 'Russian', it: 'Italian', ar: 'Arabic',
};

const DEVICE_NAMES = { cuda: 'GPU (CUDA)', cpu: 'CPU', vulkan: 'GPU (Vulkan)' };

const BACKEND_NAMES = {
  llamacpp: 'llama.cpp (built-in)',
  ollama: 'Ollama',
  lmstudio: 'LM Studio',
  textgenwebui: 'text-generation-webui',
  custom: 'Custom (OpenAI-compatible)',
  online: 'Online service',
};

const NO_LINES_WARNING = 'All subtitle lines are off. Turn one on below to see something.';

const LATIN_TARGETS = [
  'English', 'French', 'Spanish', 'German', 'Portuguese',
  'Italian', 'Indonesian', 'Vietnamese', 'Turkish', 'Dutch', 'Polish'
];

const CJK_FONTS = {
  ja: ['Noto Sans JP', 'Noto Serif JP', 'M PLUS Rounded 1c', 'Kosugi Maru',
       'Zen Maru Gothic', 'Yu Gothic', 'Meiryo', 'MS Gothic', 'Hiragino Sans'],
  zh: ['Noto Sans SC', 'Noto Sans TC', 'Microsoft YaHei', 'PingFang SC',
       'SimHei', 'STHeiti', 'Source Han Sans CN'],
  ko: ['Noto Sans KR', 'Malgun Gothic', 'Apple SD Gothic Neo', 'NanumGothic'],
  ar: ['Noto Naskh Arabic', 'Amiri', 'Scheherazade New', 'Tahoma', 'Arial'],
};
const GENERIC_FONTS = ['Arial', 'Georgia', 'Verdana', 'Segoe UI', 'Consolas', 'Times New Roman', 'Courier New', 'Helvetica'];

const DEFAULTS = {
  whisperUrl: 'http://localhost:5001', whisperPort: 5001,
  showOriginal: true, showEnglish: true, showRomaji: false,
  showChunkCounter: true, showConfidence: false,
  sourceLanguage: 'ja', targetLanguage: 'English',
  windowTitle: 'Yume', windowBgColor: '#08080c', windowOpacity: 88, windowShadow: true,
  originalFont: '', romajiFont: '', translationFont: '',
  originalFontSize: 19, originalColor: '#ffffff',
  romajiFontSize: 13, romajiColor: '#ffc88c',
  translationFontSize: 14, translationColor: '#b4beff',
  timingOffset: 0,
  glassEnabled: false, glassBlur: 18, glassRadius: 2,
  popupTheme: 'auto', subtitleStyle: 'plain', subtitleEntrance: 'fade',
};

// Settings that moved to the server (translation runs there now) or died with
// the old pipeline. Removed from storage once so they cannot confuse anything.
const OBSOLETE_SETTINGS = [
  'chunkDuration', 'translationUrl', 'translationPort', 'translationPrompt', 'romanizationPrompt',
  'sessionRestoreMinutes', 'libraryRetentionDays', 'libraryMaxVideos', 'autoStart', 'debugMode', 'showJapanese',
];

// ============================================================================
// STARTUP
// ============================================================================

document.addEventListener('DOMContentLoaded', () => {
  $('yumeVersion').textContent = 'v' + chrome.runtime.getManifest().version;
  restoreCollapsibleState();
  setupCollapsibleSections();
  setupTabs();
  populateFontDropdowns();
  setupEventListeners();
  migrateStorage().catch(e => console.warn('[Yume] migration:', e.message));
  loadSettings().catch(e => console.error('[Yume] loadSettings failed:', e));
  checkServers().catch(e => console.error('[Yume] checkServers failed:', e));
  checkSubtitleStatus().catch(e => console.warn('[Yume]', e.message));
  showShortcutHint();
});

// One-time cleanup of data the old in-browser pipeline kept locally.
async function migrateStorage() {
  const all = await chrome.storage.local.get(null);
  const settings = all.settings || {};
  const oldCorners = settings.glassRadius === 20;  // the old default, saved with the form
  if (oldCorners) settings.glassRadius = DEFAULTS.glassRadius;
  if (oldCorners || OBSOLETE_SETTINGS.some(k => k in settings)) {
    for (const k of OBSOLETE_SETTINGS) delete settings[k];
    await chrome.storage.local.set({ settings });
  }
  // The blacklist used to live in the browser and be pushed to the server only
  // on demand (overwriting whatever the CLI had added). Merge it into the server.
  const local = all.hallucinationBlacklist || [];
  if (local.length) {
    let ok = true;
    for (const text of local) {
      const r = await api({ method: 'POST', path: '/blacklist/add', body: { text } });
      if (!r.ok) { ok = false; break; }
    }
    if (ok) await chrome.storage.local.remove('hallucinationBlacklist');
  }
  // The old per-browser subtitle library (yumeLib_*) is superseded by the server cache
  const libKeys = Object.keys(all).filter(k => k.startsWith('yumeLib_'));
  if (libKeys.length) await chrome.storage.local.remove(libKeys);
}

function showShortcutHint() {
  const el = document.getElementById('shortcutHint');
  if (!el || !chrome.commands?.getAll) return;
  chrome.commands.getAll((cmds) => {
    const set = (cmds || []).filter(c => c.shortcut && c.description);
    // Firefox has no chrome://extensions page: its shortcuts live in the add-ons manager
    const where = chrome.runtime.getURL('').startsWith('moz-extension:')
      ? 'about:addons (⚙ → Manage Extension Shortcuts)' : 'chrome://extensions/shortcuts';
    el.textContent = set.length
      ? ['On the video page:', ...set.map(c => `${c.description}: ${c.shortcut}`), `Change them at ${where}`].join('\n')
      : `Tip: set keyboard shortcuts at ${where}`;
  });
}

// ============================================================================
// COLLAPSIBLE SECTIONS
// ============================================================================

function loadSectionData(sid) {
  const warn = (e) => console.warn('[Yume]', e.message);
  if (sid === 'model') loadModels().catch(warn);
  else if (sid === 'diagnostics') fetchDiagnostics().catch(warn);
  else if (sid === 'hallucination') loadBlacklist().catch(warn);
  else if (sid === 'stats') startStatsPolling();
  else if (sid === 'whisper-model') fetchStats().catch(warn);
  else if (sid === 'history') loadHistory().catch(warn);
}

// One pane at a time, so the popup never grows past what a browser allows (600 px)
function showPane(tab) {
  document.querySelectorAll('[role="tab"]').forEach((t) => {
    const on = t === tab;
    t.setAttribute('aria-selected', String(on));
    t.tabIndex = on ? 0 : -1;
    const pane = $(t.getAttribute?.('aria-controls') || t.dataset?.pane);
    if (pane) pane.hidden = !on;
  });
}

function setupTabs() {
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  tabs.forEach((tab, i) => {
    tab.addEventListener('click', () => showPane(tab));
    tab.addEventListener('keydown', (e) => {
      if (e.altKey || e.ctrlKey || e.metaKey) return;
      let next;
      if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
      else if (e.key === 'ArrowLeft') next = tabs[(i - 1 + tabs.length) % tabs.length];
      else if (e.key === 'Home') next = tabs[0];
      else if (e.key === 'End') next = tabs[tabs.length - 1];
      if (!next) return;
      e.preventDefault();
      showPane(next);
      next.focus();
    });
  });
}

// What Yume is doing on this tab + what checkServers() last saw from /health.
// _serverState stays null until /health answers so we never claim Ready or
// Offline before knowing. The big character brushes itself in while waking up.
let _tabState = 'asleep';
let _serverState = null;

function serverReadiness(health, translation, svc) {
  const st = health?.status;
  if (st === 'loading') return 'loading';
  if (st === 'error') return 'error';
  if (!st) return svc?.ok && svc.state === 'starting' ? 'starting' : 'offline';
  if (st === 'ready') return translation?.up === false ? 'translator_down' : 'ready';
  return 'offline';
}

function yumeStateLabel(tabState, serverState) {
  if (tabState === 'busy') return 'Waking up';
  if (tabState === 'awake') {
    if (serverState === 'offline') return 'Offline';
    if (serverState === 'error') return 'Model failed to load';
    if (serverState === 'starting') return 'Starting...';
    if (serverState === 'loading') return 'Loading speech model...';
    return 'Listening to this tab';
  }
  if (serverState === 'ready') return 'Ready — subtitles off';
  if (serverState === 'translator_down') return 'Ready — translator offline';
  if (serverState === 'loading') return 'Loading speech model...';
  if (serverState === 'starting') return 'Starting...';
  if (serverState === 'error') return 'Model failed to load';
  if (serverState === 'offline') return 'Offline';
  return 'Asleep';
}

function showYumeState(name) {
  _tabState = name;
  document.documentElement?.setAttribute('data-state', name);
  $('yumeState').textContent = yumeStateLabel(_tabState, _serverState);
}

function applyTheme() {
  const theme = $('popupTheme').value;
  if (theme === 'auto') document.documentElement?.removeAttribute('data-theme');
  else document.documentElement?.setAttribute('data-theme', theme);
}

function restoreCollapsibleState() {
  chrome.storage.local.get(['expandedSections'], (result) => {
    const expanded = result.expandedSections || [];
    document.querySelectorAll('.yume-section.collapsible').forEach(section => {
      const id = section.getAttribute('data-section');
      if (id && expanded.includes(id)) {
        section.classList.remove('collapsed');
        showSectionState(section);
        loadSectionData(id);
      }
    });
  });
}

// Arrow and aria-expanded follow the section's collapsed class
function showSectionState(section) {
  const open = !section.classList.contains('collapsed');
  const arrow = section.querySelector('.toggle-arrow');
  if (arrow) arrow.textContent = open ? '▼' : '▶';
  section.querySelector('.section-toggle')?.setAttribute('aria-expanded', String(open));
}

function setupCollapsibleSections() {
  document.querySelectorAll('.section-toggle').forEach(label => {
    // A heading that works as a button: reachable with Tab, opened with Enter/Space
    label.setAttribute('role', 'button');
    label.tabIndex = 0;
    label.setAttribute('aria-expanded', 'false');
    label.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); label.click(); }
    });
    label.addEventListener('click', () => {
      const section = label.closest('.yume-section');
      section.classList.toggle('collapsed');
      showSectionState(section);
      const expanded = [...document.querySelectorAll('.yume-section.collapsible:not(.collapsed)')]
        .map(s => s.getAttribute('data-section')).filter(Boolean);
      chrome.storage.local.set({ expandedSections: expanded });
      const sid = section.getAttribute('data-section') || '';
      if (!section.classList.contains('collapsed')) loadSectionData(sid);
      else if (sid === 'stats') stopStatsPolling();
    });
  });
}

// ============================================================================
// FONTS
// ============================================================================

function detectAvailableFonts(fontList) {
  const ctx = document.createElement('canvas').getContext('2d');
  if (!ctx) return fontList;
  const testStr = 'abcdefghij漢字テスト가나다라';
  ctx.font = '72px monospace';
  const baseWidth = ctx.measureText(testStr).width;
  return fontList.filter((font) => {
    ctx.font = `72px "${font}", monospace`;
    return ctx.measureText(testStr).width !== baseWidth;
  });
}

function populateFontDropdowns() {
  const src = document.getElementById('sourceLanguage')?.value || 'ja';
  const langFonts = CJK_FONTS[src] || CJK_FONTS.ja;
  const available = detectAvailableFonts([...new Set([...langFonts, ...Object.values(CJK_FONTS).flat(), ...GENERIC_FONTS])]);
  const addGroup = (select, label, fonts) => {
    if (!fonts.length) return;
    const group = document.createElement('optgroup');
    group.label = label;
    for (const f of fonts) {
      const opt = document.createElement('option');
      opt.value = f; opt.textContent = f;
      group.appendChild(opt);
    }
    select.appendChild(group);
  };
  for (const id of ['originalFont', 'romajiFont', 'translationFont']) {
    const select = document.getElementById(id);
    if (!select) continue;
    const prev = select.value;
    select.innerHTML = '';
    const def = document.createElement('option');
    def.value = ''; def.textContent = 'System Default';
    select.appendChild(def);
    for (const f of BUNDLED_FONTS) {
      const opt = document.createElement('option');
      opt.value = f.name; opt.textContent = `${f.name} (bundled)`;
      select.appendChild(opt);
    }
    addGroup(select, `${src.toUpperCase()} Fonts`, available.filter(f => langFonts.includes(f)));
    addGroup(select, 'Other Fonts', available.filter(f => !langFonts.includes(f)));
    if (prev) select.value = prev;
  }
}

// ============================================================================
// TOGGLE SUBTITLES
// ============================================================================

// Add-on stores: no browser runs extension content scripts there
const STORE_PAGES = /^https:\/\/(chromewebstore\.google\.com|chrome\.google\.com\/webstore|microsoftedge\.microsoft\.com\/addons|addons\.mozilla\.org)(\/|$)/;

function _isScriptablePage(url) {
  return /^https?:/.test(url || '') && !STORE_PAGES.test(url || '');
}

// May Yume's content script run on this page's site? Firefox before 127 grants
// site access only on request, and Chrome lets users set it to "on click".
async function hasSiteAccess(url) {
  try {
    return await chrome.permissions.contains({ origins: [`${new URL(url).origin}/*`] });
  } catch (_e) { return true; }  // can't tell: assume yes (the old message)
}

// The click must call permissions.request() before any await (user gesture)
function requestSiteAccess() {
  const statusMsg = document.getElementById('statusMessage');
  return chrome.permissions.request({ origins: ['http://*/*', 'https://*/*'] }).then((granted) => {
    if (granted) $('grantAccess').style.display = 'none';
    flash(statusMsg, granted ? 'Access granted — reload the page (F5), then press Turn subtitles on.' : 'Access not granted.',
      granted ? 'success' : 'error', 0);
  });
}

let _watchedTabId = null;
let _remoteStateSeq = 0;

function applyTabSubtitleState(active, error = '') {
  if (!active) _remoteStateSeq++;
  updateToggleButton(Boolean(active));
  if (!active && error) flash(document.getElementById('statusMessage'), error, 'error', 0);
}

// Keep an open popup truthful if a background start or active session fails
chrome.runtime.onMessage?.addListener((message, sender) => {
  if (message?.type !== 'SUBTITLE_STATE') return false;
  const fromTab = sender?.tab?.id;
  if (!fromTab) return false;
  if (_watchedTabId !== null) {
    if (fromTab === _watchedTabId) applyTabSubtitleState(message.active, message.error);
    return false;
  }
  activeTab().then((tab) => {
    if (tab?.id === fromTab) {
      _watchedTabId = tab.id;
      applyTabSubtitleState(message.active, message.error);
    }
  });
  return false;
});

async function toggleSubtitles() {
  const button = document.getElementById('toggleSubtitles');
  const statusMsg = document.getElementById('statusMessage');
  button.disabled = true;
  showYumeState('busy');
  flash(statusMsg, 'Working...', '', 0);
  let response;
  try {
    const tab = await activeTab();
    if (!tab) throw new Error('No active tab found');
    _watchedTabId = tab.id;
    if (!_isScriptablePage(tab.url)) {
      throw new Error("Yume can't run on this page — open a video page (like YouTube) and try again.");
    }
    const seqBefore = _remoteStateSeq;
    try {
      response = await chrome.tabs.sendMessage(tab.id, { action: 'TOGGLE_SUBTITLES' });
    } catch (e) {
      throw new Error(tabError(e), { cause: e });
    }
    if (!response?.success) throw new Error(response?.error || 'Toggle failed');
    if (!response.active || _remoteStateSeq === seqBefore) {
      updateToggleButton(response.active);
      flash(statusMsg, response.active ? 'Starting — progress shows in the subtitle window' : 'Subtitles disabled', response.active ? '' : 'success', 3000);
    }
    // The headline went on saying "Offline" while Yume was starting
    if (response.active) checkServers().catch(e => console.error('[Yume] checkServers failed:', e));
  } catch (error) {
    if (response && !response.success) updateToggleButton(false);
    else showYumeState(button.classList.contains('active') ? 'awake' : 'asleep');
    flash(statusMsg, error.message, 'error', 0);
  } finally { button.disabled = false; }
}

function updateToggleButton(isActive) {
  const button = document.getElementById('toggleSubtitles');
  button.classList.toggle('active', isActive);
  button.setAttribute('aria-checked', String(isActive));
  document.getElementById('toggleText').textContent = isActive ? 'Subtitles on' : 'Turn subtitles on';
  showYumeState(isActive ? 'awake' : 'asleep');
}

async function checkSubtitleStatus() {
  const statusMsg = document.getElementById('statusMessage');
  const tab = await activeTab();
  if (!tab) return;
  _watchedTabId = tab.id;
  if (!_isScriptablePage(tab.url)) {
    flash(statusMsg, "Yume can't run on this page — open a video page (like YouTube).", '', 0);
    return;
  }
  let response;
  try {
    response = await chrome.tabs.sendMessage(tab.id, { action: 'GET_STATUS' });
  } catch (_e) {
    // No content script: Yume may not run on this site, or the page was open
    // before Yume was installed or updated
    if (!await hasSiteAccess(tab.url)) {
      flash(statusMsg, 'Yume has no access to this site yet — allow it below.', '', 0);
      $('grantAccess').style.display = '';
      return;
    }
    flash(statusMsg, 'Reload this page (F5) to use Yume on it.', '', 0);
    return;
  }
  if (response?.success) {
    updateToggleButton(response.active);
    if (!response.active && response.error) flash(statusMsg, response.error, 'error', 0);
    else if (!response.active && response.hasVideo === false) flash(statusMsg, 'No video detected on this page yet.', '', 0);
  }
}

// ============================================================================
// SERVER STATUS
// ============================================================================

async function checkServers() {
  const whisperEl = document.getElementById('whisperStatus');
  if (!whisperEl.className.includes('connected')) whisperEl.className = 'status-indicator checking';

  const h = await api({ path: '/health', timeout: 5000 });
  const st = h.data?.status;
  // The server talks to the translation LLM; ask it whether that works.
  const t = st ? await api({ path: '/translation/health', timeout: 8000 }) : null;
  // Start/Stop through the native helper (one-click start). Each request
  // launches a Python process: ask when the server is down (to offer Start
  // and show its progress), otherwise once per popup to know about Stop.
  if (!st || !_svcStatus) _svcStatus = await yume('status');
  const svc = _svcStatus;
  const starting = svc.ok && svc.state === 'starting';

  const whisper = whisperView(h.data);
  const translation = translationView(t?.data, st);
  _serverState = serverReadiness(h.data, t?.data, svc);
  $('yumeState').textContent = yumeStateLabel(_tabState, _serverState);
  whisperEl.className = 'status-indicator ' + whisper.state;
  whisperEl.setAttribute('aria-label', `Whisper server: ${INDICATOR_WORDS[whisper.state]}`);
  document.getElementById('whisperInfo').textContent = starting && !st ? svc.message || 'Starting...' : whisper.text;
  const trEl = document.getElementById('translationStatus');
  trEl.className = 'status-indicator ' + translation.state;
  trEl.setAttribute('aria-label', `Translation server: ${INDICATOR_WORDS[translation.state]}`);
  document.getElementById('translationInfo').textContent = translation.text;
  document.getElementById('serviceStart').style.display = svc.ok && !st && !starting ? '' : 'none';
  document.getElementById('serviceStop').style.display = svc.ok && svc.managed && svc.state !== 'stopped' ? '' : 'none';
  const hint = document.getElementById('serverHint');
  hint.textContent = statusHint(h.data, !st || translation.state !== 'connected', svc, starting, translation.hint);
  hint.style.display = hint.textContent ? '' : 'none';
}

// The line under the lights: what to fix first, else what the server wants known
function statusHint(health, down, svc, starting, translatorHint) {
  if (health?.outdated === true) return 'Yume was updated while running. Press Stop Yume, then turn subtitles on.';
  if (down && translatorHint) return translatorHint;
  return down ? serverHint(health?.status, svc, starting) : health?.notice || '';
}

// What a status light means, for screen readers (the colour alone says nothing)
const INDICATOR_WORDS = { connected: 'connected', checking: 'checking', disconnected: 'not connected' };

function deviceLabel(device) {
  return DEVICE_NAMES[String(device || '').toLowerCase()] || device || '?';
}

function backendLabel(backend) {
  return BACKEND_NAMES[backend] || backend || '?';
}

// The Whisper server's light and line from its /health answer
function whisperView(health) {
  const st = health?.status;
  if (st === 'ready') return { state: 'connected', text: `${deviceLabel(health.device)} | ${health.model || '?'}` };
  if (st === 'loading') return { state: 'checking', text: 'Loading speech model...' };
  if (st === 'error') return { state: 'disconnected', text: 'Model failed to load — see logs/whisper_server.log (or View Logs in Yume)' };
  return { state: 'disconnected', text: health?.error || 'Not reachable' };
}

function translationView(t, whisperUp) {
  if (!whisperUp) return { state: 'disconnected', text: 'via Whisper server (offline)' };
  if (t?.backend === 'online') {
    const text = `${t.address} · ${t.models?.[0] || 'no model'} — ${t.up ? 'subtitle text is sent there' : 'not working'}`;
    return { state: t.up ? 'connected' : 'disconnected', text, hint: t.notice };
  }
  return {
    state: t?.up ? 'connected' : 'disconnected',
    text: t?.address ? `${backendLabel(t.backend)} · ${t.address}${t.up ? '' : ' — not reachable'}` : 'unknown',
  };
}

// What to do when something is down (shown only then)
function serverHint(whisperUp, svc, starting) {
  if (whisperUp && svc?.state === 'running' && svc.message) return svc.message;
  if (whisperUp) return 'Translation server is not reachable — check Settings → Translation settings in the Yume CLI.';
  if (starting) return 'Yume is starting — the first start can take a few minutes.';
  if (svc.ok) {
    return (svc.last_error ? `Last start failed: ${svc.last_error}. ` : '') +
      'Press Turn subtitles on (or Start Yume) — it starts by itself.';
  }
  return 'Yume is not running yet. Start it with START_YUME (or "python pocket_yume.py launch"), then press Turn subtitles on. ' +
    'Tip: "python pocket_yume.py autostart on" lets Turn subtitles on start it for you.';
}

let _svcStatus = null;

async function serviceCommand(cmd) {
  const btn = document.getElementById(cmd === 'start' ? 'serviceStart' : 'serviceStop');
  btn.disabled = true;
  try {
    const r = await yume(cmd);
    if (!r.ok) showToast(r.error || `Could not ${cmd} Yume`, 'error');
    else if (cmd === 'start') showToast('Starting Yume...');
    else showToast('Yume stopped');
  } finally {
    btn.disabled = false;
    _svcStatus = null;
    await checkServers();
  }
}

let _statusInterval = null;
document.addEventListener('visibilitychange', () => {
  clearInterval(_statusInterval);
  if (!document.hidden) _statusInterval = setInterval(checkServers, 12000);
});
_statusInterval = setInterval(checkServers, 12000);

// ============================================================================
// SETTINGS
// ============================================================================

const $ = (id) => document.getElementById(id);

// Every setting in DEFAULTS has a form control with the same id, except the
// server address (savePorts). The kind of control follows the default's type.
const FORM_SETTINGS = Object.keys(DEFAULTS).filter(k => !k.startsWith('whisper'));

function readField(key) {
  const el = $(key);
  const d = DEFAULTS[key];
  if (typeof d === 'boolean') return el.checked;
  if (typeof d !== 'number') return el.value || d;
  const n = parseInt(el.value, 10);
  if (!Number.isFinite(n)) return d;
  // Clamp to the control's own range. Not `|| default`: 0 is valid
  // (no blur, square corners) and was saved as the default.
  const lo = el.min === '' ? -Infinity : Number(el.min);
  const hi = el.max === '' ? Infinity : Number(el.max);
  return Math.min(hi, Math.max(lo, n));
}

function writeField(key, value) {
  const el = $(key);
  if (typeof DEFAULTS[key] !== 'boolean') el.value = value;
  else el.checked = DEFAULTS[key] ? value !== false : value === true;
}

function timingValueText(ticks) {
  const n = Number(ticks) || 0;
  const sec = (Math.abs(n) / 10).toFixed(1);
  if (n === 0) return '0.0 seconds, on time';
  return n > 0 ? `+${sec} seconds, later` : `-${sec} seconds, earlier`;
}

function updateTimingText(ticks) {
  $('timingOffset')?.setAttribute?.('aria-valuetext', timingValueText(ticks));
}

function updateVerticalHint() {
  const hint = $('verticalHint');
  if (!hint) return;
  const show = $('subtitleStyle').value === 'vertical' && !['ja', 'zh'].includes($('sourceLanguage').value);
  hint.textContent = 'Select Japanese or Chinese in Watch → From to use vertical subtitles.';
  hint.style.display = show ? '' : 'none';
}

function hasVisibleSubtitleLine() {
  const romajiAvailable = Boolean(ROMA_LABELS[$('sourceLanguage').value]);
  return $('showOriginal').checked || $('showEnglish').checked || (romajiAvailable && $('showRomaji').checked);
}

function updateLineWarning({ overwrite = false } = {}) {
  const statusEl = $('statusMessage');
  if (!statusEl) return;
  if (!hasVisibleSubtitleLine()) {
    if (overwrite || !statusEl.textContent || statusEl.textContent === NO_LINES_WARNING) {
      flash(statusEl, NO_LINES_WARNING, 'warn', 0);
    }
  } else if (statusEl.textContent === NO_LINES_WARNING) {
    flash(statusEl, '', '', 0);
  }
}

async function loadSettings() {
  const { settings: raw = {} } = await chrome.storage.local.get(['settings']);
  const s = { ...DEFAULTS, ...raw };
  for (const key of FORM_SETTINGS) writeField(key, s[key]);
  $('whisperPort').value = s.whisperPort;
  $('opacityVal').textContent = s.windowOpacity + '%';
  $('timingOffsetVal').value = (s.timingOffset / 10).toFixed(1);
  updateTimingText(s.timingOffset);
  $('glassBlurVal').textContent = s.glassBlur + 'px';
  $('glassRadiusVal').textContent = s.glassRadius + 'px';
  $('glassControls').style.display = s.glassEnabled ? 'block' : 'none';
  updateRomajiLabel();
  updateTranslationFontVisibility();
  updateVerticalHint();
  updateLineWarning();
  applyTheme();
}

let _savedAt = 0;

async function saveSettings(notify = true) {
  _savedAt = Date.now();
  const { settings: existing = {} } = await chrome.storage.local.get(['settings']);
  const settings = { ...existing };
  for (const key of FORM_SETTINGS) settings[key] = readField(key);
  await chrome.storage.local.set({ settings });
  if (notify) showToast('Settings saved', 'success');
}

// Changed on the video page (a shortcut, Ctrl + wheel, "Switch to Korean") while the popup is
// open: show it, or the next save here would undo it. Not after a save of its own: a slider
// still moving would jump back.
chrome.storage.onChanged.addListener((changes) => {
  if (changes.settings && Date.now() - _savedAt > 500) loadSettings();
});

function updateRomajiLabel() {
  const label = ROMA_LABELS[$('sourceLanguage').value];
  const row = $('showRomaji')?.closest('.setting-card');
  if (row) row.style.display = label ? '' : 'none';
  $('romajiAppearanceSection').style.display = label ? '' : 'none';
  $('romajiHint').textContent = label?.hint || '';
  $('romajiAppearanceLabel').textContent = label?.name || 'Romanization';
}

function updateTranslationFontVisibility() {
  $('translationFontRow').style.display = LATIN_TARGETS.includes($('targetLanguage').value) ? '' : 'none';
}

function sendGlass() {
  sendToTab({
    action: 'UPDATE_GLASS', glassEnabled: $('glassEnabled').checked,
    glassBlur: parseInt($('glassBlur').value, 10), glassRadius: parseInt($('glassRadius').value, 10),
  }).catch(() => { /* no subtitle window on this tab */ });
}

async function savePorts() {
  const wPort = parseInt($('whisperPort').value, 10);
  const statusEl = $('portsStatus');
  if (!(wPort >= 1 && wPort <= 65535)) { flash(statusEl, 'Port must be 1-65535', 'error'); return; }
  const { settings = {} } = await chrome.storage.local.get(['settings']);
  await chrome.storage.local.set({ settings: { ...settings, whisperPort: wPort, whisperUrl: `http://localhost:${wPort}` } });
  flash(statusEl, 'Saved! Checking...', '', 0);
  await checkServers();
  const ok = $('whisperStatus').classList.contains('connected');
  flash(statusEl, ok ? '✓ Connected' : 'Saved, but the Whisper server is not reachable on that port', ok ? 'success' : 'error', 0);
}

async function setCustomStreamUrl() {
  const url = ($('customStreamUrl').value || '').trim();
  const statusEl = $('streamUrlStatus');
  if (!/^https?:\/\//.test(url)) { flash(statusEl, 'Enter an http(s) URL first', 'error', 3000); return; }
  await chrome.storage.local.set({ customStreamUrl: url });
  // "Set & Enable": a session reads the URL when it starts, so start one now
  // (a running one is restarted). It used to only store it.
  let status = null;
  try { status = await sendToTab({ action: 'GET_STATUS' }); } catch (_e) { /* no content script */ }
  if (!status?.success) {
    flash(statusEl, '✓ Stream URL set. Reload the video page (F5), open Yume, and press Turn subtitles on.', 'success', 0);
    return;
  }
  flash(statusEl, '✓ Stream URL set — starting...', 'success', 4000);
  if (status.active) await sendToTab({ action: 'TOGGLE_SUBTITLES' }).catch(() => {});
  await toggleSubtitles();
}

async function clearCustomStreamUrl() {
  $('customStreamUrl').value = '';
  await chrome.storage.local.remove('customStreamUrl');
  flash($('streamUrlStatus'), 'Cleared', '', 2000);
}

// ============================================================================
// TRANSLATION MODEL
// ============================================================================

async function loadModels() {
  const infoEl = $('modelInfo');
  infoEl.innerHTML = '<span class="model-label">Loading...</span>';
  const r = await api({ path: '/translation/models', timeout: 10000 });
  if (!r.ok) {
    setHtml(infoEl, `<span class="model-label">${_escapeHtml(r.data?.error || 'Server not running')}</span>`);
    return;
  }
  const d = r.data;
  let html = `<span class="model-label">Backend: <b>${_escapeHtml(backendLabel(d.backend))}</b></span>`;
  if ((d.models || []).length) {
    html += '<div style="margin-top:6px;font-size:11px;color:var(--sub)">Loaded:</div>';
    for (const m of d.models) html += `<div style="font-size:12px;color:var(--ink);padding:2px 0">• ${_escapeHtml(m.name)}</div>`;
  }
  if ((d.local_ggufs || []).length) {
    html += '<div style="margin-top:6px;font-size:11px;color:var(--sub)">Local GGUFs:</div>';
    for (const g of d.local_ggufs) html += `<div style="font-size:12px;color:var(--ink);padding:2px 0">• ${_escapeHtml(g.name)} <span style="color:var(--sub)">(${_escapeHtml(g.size_mb)} MB)</span></div>`;
  }
  if (d.note) html += `<div style="margin-top:6px;font-size:10px;color:var(--sub);font-style:italic">${_escapeHtml(d.note)}</div>`;
  setHtml(infoEl, html);
}

// ============================================================================
// DIAGNOSTICS
// ============================================================================

let lastDiag = null;

async function fetchDiagnostics() {
  const statusEl = $('diagStatus');
  const logEl = $('diagLog');
  let response;
  try { response = await sendToTab({ action: 'GET_DIAGNOSTICS' }); } catch (e) {
    statusEl.textContent = tabError(e); logEl.innerHTML = ''; return;
  }
  const d = response?.diagnostics;
  if (!d) { statusEl.textContent = 'Idle — enable subtitles on a video'; logEl.innerHTML = ''; return; }
  lastDiag = { ...d, tabUrl: (await activeTab())?.url, timestamp: new Date().toISOString() };
  const p = d.progress || {};
  statusEl.textContent = [
    d.status?.toUpperCase(), `regions ${p.regions_done || 0}/${p.regions_total || '?'}`,
    `lines ${p.lines || 0}`, p.translated !== undefined ? `translated ${p.translated}` : '', d.error,
  ].filter(Boolean).join(' | ');
  if (!d.events.length) { logEl.innerHTML = '<div style="color:var(--sub);font-style:italic">No entries yet</div>'; return; }
  const rows = d.events.map((e) => {
    const time = new Date(e.t * 1000).toLocaleTimeString('en-GB', { hour12: false });
    return `<div class="diag-entry"><span class="diag-time">${_escapeHtml(time)}</span>` +
      `<span class="diag-badge ${_escapeHtml(e.level)}">${_escapeHtml(e.level)}</span>` +
      `<span class="diag-detail">${_escapeHtml(e.msg)}</span></div>`;
  }).join('');
  setHtml(logEl, rows);
  logEl.scrollTop = logEl.scrollHeight;
}

async function downloadDiagnostics() {
  await fetchDiagnostics();
  if (!lastDiag) { showToast('No diagnostics', 'error'); return; }
  downloadText(JSON.stringify(lastDiag, null, 2), `yume-diag-${new Date().toISOString().replace(/[:.]/g, '-')}.json`, 'application/json');
}

// ============================================================================
// HALLUCINATION BLACKLIST (lives on the server)
// ============================================================================

let blacklistVisible = false;

// The blacklist is applied by the server; ask the page to fetch the change now
function refreshTab() {
  sendToTab({ action: 'REFRESH_SUBTITLES' }).catch(() => { /* no subtitles on this tab */ });
}

async function loadBlacklist() {
  const r = await api({ path: '/blacklist' });
  const list = r.ok ? (r.data.blacklist || []) : [];
  $('blacklistCount').textContent = r.ok ? `${list.length} item${list.length !== 1 ? 's' : ''}` : 'server offline';
  const container = $('blacklistContainer');
  if (!list.length) { container.innerHTML = '<div class="blacklist-empty">No items yet</div>'; return; }
  const rows = list.map((item, i) => `
    <div class="blacklist-item">
      <span class="blacklist-text">${_escapeHtml(item)}</span>
      <button type="button" class="blacklist-remove" data-index="${i}" title="Remove" aria-label="Remove ${_escapeHtml(item)} from the blacklist">×</button>
    </div>`).join('');
  setHtml(container, rows);
  container.querySelectorAll('.blacklist-remove').forEach(btn => btn.addEventListener('click', async () => {
    await serverAction({ method: 'POST', path: '/blacklist/remove', body: { text: list[+btn.dataset.index] } }, 'Could not remove it');
    refreshTab();
    loadBlacklist();
  }));
}

async function reportHallucination() {
  const previewEl = $('hallucinationPreview');
  const statusEl = $('blacklistStatus');
  let response;
  try { response = await sendToTab({ action: 'GET_CURRENT_SUBTITLE' }); } catch (e) {
    flash(statusEl, tabError(e), 'error', 5000); return;
  }
  const text = (response?.subtitle?.original || '').trim();
  if (!text) { flash(statusEl, 'No subtitle currently displayed', 'error', 3000); return; }
  previewEl.style.display = 'block';
  setHtml(previewEl, `
    <div class="preview-label">Captured:</div>
    <div class="preview-text">${_escapeHtml(text)}</div>
    <div style="display:flex;gap:6px;margin-top:6px">
      <button type="button" class="yume-button primary preview-confirm" style="flex:1;padding:4px 8px;font-size:11px">Add to Blacklist</button>
      <button type="button" class="yume-button secondary preview-cancel" style="flex:1;padding:4px 8px;font-size:11px">Cancel</button>
    </div>`);
  previewEl.querySelector('.preview-confirm').addEventListener('click', async () => {
    previewEl.style.display = 'none';
    const r = await api({ method: 'POST', path: '/blacklist/add', body: { text } });
    flash(statusEl, r.ok ? `✓ Blocked (${r.data.count} items) — applied everywhere` : (r.data?.error || 'Failed'), r.ok ? 'success' : 'error');
    refreshTab();
    loadBlacklist();
  });
  previewEl.querySelector('.preview-cancel').addEventListener('click', () => { previewEl.style.display = 'none'; });
}

async function clearBlacklist() {
  // One click wiped every phrase the user had blocked
  if (!confirmedClick($('clearBlacklist'), 'Click again to clear all')) return;
  const r = await api({ method: 'POST', path: '/blacklist/update', body: { blacklist: [] } });
  showToast(r.ok ? 'Blacklist cleared' : (r.data?.error || 'Failed'), r.ok ? 'success' : 'error');
  refreshTab();
  loadBlacklist();
}

// ============================================================================
// STATS + WHISPER MODEL
// ============================================================================

let statsInterval = null;
let _listedModel = null;  // the server's model the "Switch to" list was last set to

async function fetchStats() {
  const el = $('statsContent');
  const r = await api({ path: '/stats', timeout: 8000 });
  if (!r.ok) {
    el.textContent = 'Stats unavailable: ' + (r.data?.error || `HTTP ${r.status}`);
    const { settings = {} } = await chrome.storage.local.get(['settings']);
    if (settings.whisperModel) $('currentWhisperModel').textContent = `${settings.whisperModel.split(/[/\\]/).pop()} (offline)`;
    return;
  }
  const s = r.data;
  const n = (v) => _escapeHtml(v ?? '?');  // numbers too: nothing reaches innerHTML unescaped
  let html = '';
  if (s.gpu) {
    const pct = Math.round((s.gpu.vram_used_mb / s.gpu.vram_total_mb) * 100) || 0;
    const color = pct > 90 ? 'var(--bad)' : pct > 70 ? 'var(--seal)' : 'var(--good)';
    html += `<div style="margin-bottom:8px"><b>${_escapeHtml(s.gpu.gpu_name)}</b><br>`;
    html += '<div style="display:flex;align-items:center;gap:8px;margin:4px 0">';
    html += '<div style="flex:1;height:8px;background:var(--band);border:1px solid var(--line);overflow:hidden">';
    html += `<div style="width:${pct}%;height:100%;background:${color}"></div></div>`;
    html += `<span style="font-size:11px;color:${color}">${n(s.gpu.vram_used_mb)}/${n(s.gpu.vram_total_mb)} MB</span></div>`;
    html += `GPU: ${n(s.gpu.gpu_util_pct)}% &nbsp;|&nbsp; ${n(s.gpu.gpu_temp_c)}°C</div>`;
  }
  html += `<b>Whisper:</b> ${_escapeHtml(s.model)} (${_escapeHtml(deviceLabel(s.device))}/${_escapeHtml(s.compute_type)})<br>`;
  html += `Sections transcribed: <b>${n(s.regions_transcribed)}</b> &nbsp;|&nbsp; Lines: <b>${n(s.segments_produced)}</b><br>`;
  html += `Avg Whisper time: <b>${n(s.avg_whisper_time)}s</b> &nbsp;|&nbsp; Last: ${n(s.last_region_whisper_time)}s<br>`;
  html += `Audio processed: <b>${n(Math.round(s.total_audio_seconds))}s</b> &nbsp;|&nbsp; Lines translated: ${n(s.lines_translated)}<br>`;
  html += `Hallucinations blocked: <b>${n(s.hallucinations_filtered)}</b> &nbsp;|&nbsp; Blacklist: ${n(s.blacklist_size)}<br>`;
  html += `Uptime: ${_escapeHtml(s.uptime_human)} &nbsp;|&nbsp; Saved videos: ${n(s.library_size)} &nbsp;|&nbsp; Active jobs: ${n(s.active)}`;
  setHtml(el, html);

  const isCustomPath = /[/\\]/.test(s.model || '');
  $('currentWhisperModel').textContent = s.model_display_name || (isCustomPath ? s.model.split(/[/\\]/).pop() : s.model);
  const sel = $('whisperModelSelect');
  if (isCustomPath && ![...sel.options].some(o => o.value === s.model)) {
    const opt = document.createElement('option');
    opt.value = s.model;
    opt.textContent = `${s.model_display_name || s.model.split(/[/\\]/).pop()} (custom)`;
    sel.insertBefore(opt, sel.firstChild);
  }
  // Only when it changed: this runs every 5 s, and put back the model the user had just picked
  if (_listedModel !== s.model) { sel.value = s.model; _listedModel = s.model; }
  const { settings = {} } = await chrome.storage.local.get(['settings']);
  if (settings.whisperModel !== s.model) await chrome.storage.local.set({ settings: { ...settings, whisperModel: s.model } });
}

function startStatsPolling() {
  if (statsInterval) return;
  fetchStats().catch(e => console.warn('[Yume]', e.message));
  statsInterval = setInterval(() => fetchStats().catch(e => console.warn('[Yume]', e.message)), 5000);
}
function stopStatsPolling() { clearInterval(statsInterval); statsInterval = null; }

async function switchWhisperModel() {
  const model = $('whisperModelSelect').value;
  const statusEl = $('modelSwitchStatus');
  const btn = $('switchWhisperModel');
  flash(statusEl, `Loading ${model}... (first use downloads it)`, '', 0);
  // A switch can take minutes: a second click used to send a second switch
  btn.disabled = true;
  const elapsed = $('modelSwitchElapsed');
  const since = Date.now();
  const tick = setInterval(() => { elapsed.textContent = `${Math.round((Date.now() - since) / 1000)} seconds so far`; }, 1000);
  let r;
  try {
    r = await api({ method: 'POST', path: '/model/switch', body: { model }, timeout: 600000 });
  } finally {
    btn.disabled = false;
    clearInterval(tick);
    elapsed.textContent = '';
  }
  if (r.ok) {
    flash(statusEl, r.data.status === 'already_loaded' ? `Already using ${model}` : `✓ Switched to ${r.data.model}`, 'success', 5000);
    $('currentWhisperModel').textContent = r.data.model;
  } else {
    flash(statusEl, r.data?.error || 'Switch failed', 'error', 6000);
  }
}

// ============================================================================
// EXPORT + HISTORY (server library)
// ============================================================================

async function exportSubtitles(format) {
  const statusEl = $('exportStatus');
  flash(statusEl, 'Exporting...', '', 0);
  let r;
  try { r = await sendToTab({ action: format === 'vtt' ? 'EXPORT_VTT' : 'EXPORT_SRT' }); } catch (e) {
    flash(statusEl, tabError(e), 'error'); return;
  }
  if (!r?.success) { flash(statusEl, r?.error || 'Export failed', 'error'); return; }
  if (!r.count) { flash(statusEl, 'No subtitles to export yet', 'error'); return; }
  downloadText(r.content, exportName(r.title, format),
    format === 'vtt' ? 'text/vtt;charset=utf-8' : 'application/x-subrip;charset=utf-8');
  const p = r.progress || {};
  const pct = p.regions_total ? Math.round((p.regions_done / p.regions_total) * 100) : 0;
  flash(statusEl, `✓ Exported ${r.count} subtitles (${pct}% of the video processed)`, 'success', 5000);
}

function historyExportMessage(language, target) {
  const src = SOURCE_NAMES[language] || (language && language !== 'auto' ? language : 'Original');
  return target
    ? `Exported SRT: ${src} → ${target} (from Watch → Into)`
    : `Exported ${src} SRT (Translation is off in Watch)`;
}

async function exportHistoryEntry(e) {
  const { settings = {} } = await chrome.storage.local.get(['settings']);
  const target = settings.showEnglish === false ? '' : (settings.targetLanguage || 'English');
  const x = await api({ path: '/library/export', query: { video_key: e.video_key, language: e.language, model: e.model, target, format: 'srt' } });
  if (!x.ok || !x.data.count) { showToast(x.data?.error || 'No subtitles in this entry', 'error'); return false; }
  downloadText(x.data.content, exportName(e.title, 'srt'), 'application/x-subrip;charset=utf-8');
  showToast(historyExportMessage(e.language, target), 'success');
  return true;
}

async function loadHistory() {
  const listEl = $('historyList');
  const r = await api({ path: '/library' });
  if (!r.ok) { setHtml(listEl, `<div class="blacklist-empty">${_escapeHtml(r.data?.error || 'Server offline')}</div>`); return; }
  const entries = r.data.videos || [];
  if (!entries.length) {
    listEl.innerHTML = '<div class="blacklist-empty">No saved videos yet — transcribed videos appear here.</div>';
    return;
  }
  const rows = entries.map((e, i) => {
    const date = e.last_used ? new Date(e.last_used * 1000).toLocaleDateString() : '';
    const label = (e.title || e.video_key || 'video').slice(0, 60);
    const pct = e.regions_total ? Math.round((e.regions_done / e.regions_total) * 100) : 0;
    return `
      <div class="blacklist-item">
        <span class="blacklist-text" title="${_escapeHtml(e.url || '')}">${_escapeHtml(label)}
          <span style="color:var(--sub);font-size:10px;display:block">${_escapeHtml(date)} · ${_escapeHtml(e.language)} · ${_escapeHtml(e.model)} · ${pct}%</span>
        </span>
        <button type="button" class="yume-button secondary hist-srt" data-i="${i}" aria-label="Download the SRT of ${_escapeHtml(label)}" style="padding:2px 8px;font-size:10px;margin-top:0">SRT</button>
        <button type="button" class="blacklist-remove hist-del" data-i="${i}" title="Remove" aria-label="Remove ${_escapeHtml(label)} from History">×</button>
      </div>`;
  }).join('');
  setHtml(listEl, rows);
  listEl.querySelectorAll('.hist-srt').forEach(btn => btn.addEventListener('click', () => {
    exportHistoryEntry(entries[+btn.dataset.i]);
  }));
  listEl.querySelectorAll('.hist-del').forEach(btn => btn.addEventListener('click', async () => {
    await serverAction({ method: 'POST', path: '/library/delete', body: { video_key: entries[+btn.dataset.i].video_key } }, 'Could not delete it');
    loadHistory();
  }));
}

async function clearCache() {
  if (!confirmedClick($('clearHistory'), 'Click again to delete everything')) return;
  const r = await api({ method: 'POST', path: '/cache/clear' });
  showToast(r.ok ? 'Cache cleared' : (r.data?.error || 'Failed'), r.ok ? 'success' : 'error');
  loadHistory();
}

// ============================================================================
// EVENT LISTENERS
// ============================================================================

function setupEventListeners() {
  const on = (id, ev, fn) => $(id)?.addEventListener(ev, (e) => {
    const r = fn(e);
    if (r?.catch) r.catch(err => console.error('[Yume]', err));
  });

  on('toggleSubtitles', 'click', toggleSubtitles);
  on('grantAccess', 'click', requestSiteAccess);
  on('refreshStatus', 'click', checkServers);
  on('serviceStart', 'click', () => serviceCommand('start'));
  on('serviceStop', 'click', () => serviceCommand('stop'));
  on('refreshDiag', 'click', fetchDiagnostics);
  on('downloadDiag', 'click', downloadDiagnostics);
  on('refreshModels', 'click', loadModels);
  on('savePorts', 'click', savePorts);
  on('setStreamUrl', 'click', setCustomStreamUrl);
  on('clearStreamUrl', 'click', clearCustomStreamUrl);

  for (const id of ['showOriginal', 'showEnglish', 'showRomaji']) {
    on(id, 'change', () => { updateLineWarning({ overwrite: true }); return saveSettings(true); });
  }
  for (const id of ['showChunkCounter', 'showConfidence', 'windowShadow',
    'originalFont', 'romajiFont', 'translationFont',
    'windowTitle', 'originalFontSize', 'romajiFontSize', 'translationFontSize']) {
    on(id, 'change', () => saveSettings(true));
  }
  on('sourceLanguage', 'change', () => {
    updateRomajiLabel();
    updateVerticalHint();
    updateLineWarning({ overwrite: true });
    populateFontDropdowns();
    return saveSettings(true);
  });
  on('targetLanguage', 'change', () => { updateTranslationFontVisibility(); return saveSettings(true); });
  on('popupTheme', 'change', () => { applyTheme(); return saveSettings(true); });
  on('subtitleStyle', 'change', () => { updateVerticalHint(); return saveSettings(true); });
  on('subtitleEntrance', 'change', () => saveSettings(true));

  on('windowOpacity', 'input', () => { $('opacityVal').textContent = $('windowOpacity').value + '%'; return saveSettings(false); });
  for (const id of ['windowBgColor', 'originalColor', 'romajiColor', 'translationColor']) on(id, 'input', () => saveSettings(false));

  on('timingOffset', 'input', () => {
    const ticks = Number($('timingOffset').value) || 0;
    $('timingOffsetVal').value = (ticks / 10).toFixed(1);
    updateTimingText(ticks);
    return saveSettings(false);
  });
  on('timingOffsetVal', 'input', () => {
    const ticks = Math.round(Math.max(-30, Math.min(30, (parseFloat($('timingOffsetVal').value) || 0) * 10)));
    $('timingOffset').value = ticks;
    updateTimingText(ticks);
    return saveSettings(false);
  });

  on('glassEnabled', 'change', () => { $('glassControls').style.display = $('glassEnabled').checked ? 'block' : 'none'; sendGlass(); return saveSettings(false); });
  on('glassBlur', 'input', () => { $('glassBlurVal').textContent = $('glassBlur').value + 'px'; sendGlass(); });
  on('glassBlur', 'change', () => saveSettings(false));
  on('glassRadius', 'input', () => { $('glassRadiusVal').textContent = $('glassRadius').value + 'px'; sendGlass(); });
  on('glassRadius', 'change', () => saveSettings(false));

  on('reportHallucination', 'click', reportHallucination);
  on('clearBlacklist', 'click', clearBlacklist);
  on('toggleBlacklistView', 'click', () => {
    blacklistVisible = !blacklistVisible;
    $('blacklistContainer').style.display = blacklistVisible ? '' : 'none';
    const label = blacklistVisible ? 'Hide the blacklist' : 'Show the blacklist';
    $('toggleBlacklistView').textContent = blacklistVisible ? '▲' : '▼';
    $('toggleBlacklistView').title = label;
    $('toggleBlacklistView').setAttribute('aria-expanded', String(blacklistVisible));
    $('toggleBlacklistView').setAttribute('aria-label', label);
    if (blacklistVisible) return loadBlacklist();
  });

  on('refreshStats', 'click', fetchStats);
  on('switchWhisperModel', 'click', switchWhisperModel);
  on('exportSrt', 'click', () => exportSubtitles('srt'));
  on('exportVtt', 'click', () => exportSubtitles('vtt'));
  on('refreshHistory', 'click', loadHistory);
  on('clearHistory', 'click', clearCache);

  chrome.storage.local.get(['customStreamUrl'], (r) => { if (r.customStreamUrl) $('customStreamUrl').value = r.customStreamUrl; });
}
