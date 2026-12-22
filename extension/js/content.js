// ============================================================================
// CONTENT SCRIPT
// Page lifecycle: find the video, start/stop the subtitle session, follow SPA
// navigation, relay popup requests.
// ============================================================================

(function () {
  'use strict';

  const state = {
    active: false,
    starting: false,
    error: '',
    video: null,
    session: null,
    window: null,
  };

  function reportState() {
    try {
      chrome.runtime.sendMessage?.(
        { type: 'SUBTITLE_STATE', active: state.active, error: state.error },
        () => { void chrome.runtime.lastError; },
      );
    } catch (_e) { /* extension reloaded */ }
  }

  // ── video detection ──────────────────────────────────────────────────────

  // The main video: the largest one that is visible and has data. A bare
  // querySelector('video') picked whatever came first — on YouTube's home page
  // that is a hover preview, on many sites an ad.
  function findVideo() {
    let best = null;
    let bestArea = 0;
    for (const v of document.querySelectorAll('video')) {
      if (v.readyState < 1) continue;
      const r = v.getBoundingClientRect();
      const area = r.width * r.height;
      if (area > bestArea) { best = v; bestArea = area; }
    }
    return best;
  }

  function waitForVideo(attempts = 20) {
    return new Promise((resolve) => {
      const tick = () => {
        const v = findVideo();
        if (v || --attempts <= 0 || stale()) resolve(v);
        else setTimeout(tick, 500);
      };
      tick();
    });
  }

  // How long Enable waits for a video before saying there is none. After a
  // navigation Yume waits for as long as the page takes instead: a video the
  // browser would not autoplay loads nothing until play is pressed.
  const ENABLE_WAIT_TRIES = 6;
  const PRESS_PLAY_STATUS = 'Waiting for the video: press play if it is paused';

  // Worth waiting for: a page with a player. On YouTube only a watch page or a
  // Short, as the home page has players too, for the previews under the mouse.
  function videoPage() {
    const { hostname, pathname, search } = window.location;
    if (/(^|\.)youtube\.com$/.test(hostname)) {
      return pathname.startsWith('/shorts/') || new URLSearchParams(search).has('v');
    }
    return document.querySelectorAll('video').length > 0;
  }

  // YouTube's home page, feeds, search, playlists and channels: the video in the
  // corner (miniplayer) or under the mouse is not the page's, and a job is made
  // from the page's address
  function youtubeListPage() {
    const { hostname, pathname } = window.location;
    return /(^|\.)youtube\.com$/.test(hostname)
      && /^\/($|feed\/|results$|playlist$|@[^/]+(\/(?!live$).*)?$)/.test(pathname);
  }

  // ── start / stop ─────────────────────────────────────────────────────────

  // Resolves once the video is found and the session is starting (the popup
  // answers right away); `done` settles when the session is running or failed.
  // Errors after that point are shown in the subtitle window.
  // Every start() takes a number; stop() and newer starts invalidate older
  // ones. Without it, two starts overlapping across the video wait (Enable
  // pressed twice, two quick navigations) each created a session and the
  // first one kept running, and a stop() during the wait was undone.
  let startSeq = 0;
  let stale = () => false;  // true once the running start() was stopped or superseded

  async function start({ patient = false, streamUrl = '' } = {}) {
    const seq = ++startSeq;
    stale = () => seq !== startSeq;
    state.active = true;  // a toggle during the wait below means "stop"
    state.error = '';
    let video = (state.video && document.contains(state.video)) ? state.video : await waitForVideo(ENABLE_WAIT_TRIES);
    if (!video && patient && seq === startSeq && videoPage()) {
      if (state.window) state.window.updateStatus(PRESS_PLAY_STATUS, 'loading');
      video = await waitForVideo(Infinity);
    }
    onUrlChange();  // the video found may be another page's by now
    if (seq !== startSeq) return { done: Promise.resolve() };  // stopped or superseded meanwhile
    if (youtubeListPage()) {
      state.active = false;
      throw new Error('No video found on this page — open a video, then turn subtitles on.');
    }
    if (!video) {
      state.active = false;
      throw new Error('No video found on this page — start playing a video, then try again.');
    }
    state.video = video;
    if (!state.window) state.window = new SubtitleWindow();
    state.window.resetProgress();
    state.window.updateStatus('Starting...', 'loading');
    if (state.session) state.session.stop();
    const session = new SubtitleSession();
    session.streamUrl = streamUrl;
    state.session = session;
    state.starting = true;
    reportState();
    const done = session.start(video).catch((e) => {
      session.stop();  // releases its storage listener
      if (state.session !== session) return;  // stopped or restarted meanwhile
      state.active = false;
      state.error = e.message;
      if (state.window) state.window.showError(e.message);
      reportState();
    }).finally(() => {
      if (state.session === session) state.starting = false;
    });
    if (session.checking) await Promise.race([done, session.checking]);
    return { done };
  }

  function stop() {
    const hadState = state.active || Boolean(state.window) || Boolean(state.error);
    startSeq++;  // a start() still waiting for the video must not resume
    if (state.session) state.session.stop();
    state.session = null;
    state.active = false;
    state.starting = false;
    state.error = '';
    // Null BEFORE close(): close() dispatches 'subtitle-window-closed', whose
    // handler calls stop() again — re-entering close() would recurse forever.
    if (state.window) { const w = state.window; state.window = null; w.close(); }
    if (hadState) reportState();
  }

  async function restart(reason, streamUrl = '') {
    if (!state.active) return;
    if (state.session) state.session.stop();
    const rest = youtubeListPage();  // still on, with nothing to show: the next video starts them again
    if (state.window) {
      state.window.isPlaying = false;
      state.window.hadLine = false;
      state.window.updateStatus(rest ? '' : reason, 'loading');
    }
    state.video = null;
    if (rest) return;
    try { await start({ patient: true, streamUrl }); } catch (e) {
      state.active = false;
      state.error = e.message;
      if (state.window) state.window.showError(e.message);
      reportState();
    }
  }

  // ── SPA navigation ───────────────────────────────────────────────────────
  // Polling catches every navigation. (Wrapping history.pushState from a
  // content script does nothing: it runs in an isolated world, so the page's
  // own pushState calls never go through our copy.)

  let lastUrl = window.location.href;
  function onUrlChange() {
    const url = window.location.href;
    if (url === lastUrl) return;
    const prevUrl = lastUrl;
    lastUrl = url;
    if (!state.active) return;
    // Same YouTube video, other params (&t=, playlists): nothing to do
    const v = (u) => { try { return new URL(u).searchParams.get('v'); } catch (_e) { return null; } };
    if (v(prevUrl) && v(prevUrl) === v(url)) return;
    startSeq++;  // a start() still waiting for the last page's video must not take this page's
    // Stop now: the old session would otherwise keep drawing the previous
    // video's lines over the new one until the restart below.
    if (state.session) {
      state.session.stop();
      state.session.streamUrl = '';  // it was this video's: a setting changed before the restart must not pass it on
    }
    if (state.window) {
      state.window.updateSubtitle('', '', '');
      state.window.hideProgress();
      // A window that has shown lines ignores statuses: without this it stayed
      // blank until the restart below (1.5-4 s later)
      state.window.isPlaying = false;
      state.window.hadLine = false;
      state.window.updateStatus(youtubeListPage() ? '' : 'Loading subtitles for the new video...', 'loading');
    }
    // Give the page a moment to swap the video source before reading its
    // duration, and its title: the job takes the title (translation context,
    // History label), and YouTube changes it after the URL
    const oldTitle = document.title;
    setTimeout(async () => {
      await titleChanged(oldTitle, TITLE_WAIT_MS);
      restart('Loading subtitles for the new video...');
    }, 1500);
  }

  // Resolves once document.title differs from `old`, or after `ms` (some sites
  // keep one title for every page)
  const TITLE_WAIT_MS = 2500;
  function titleChanged(old, ms) {
    return new Promise((resolve) => {
      const t0 = Date.now();
      const tick = () => (document.title !== old || Date.now() - t0 >= ms ? resolve() : setTimeout(tick, 200));
      tick();
    });
  }
  setInterval(onUrlChange, 1000);
  window.addEventListener('popstate', () => setTimeout(onUrlChange, 100));
  window.addEventListener('yt-navigate-start', onUrlChange);
  window.addEventListener('yt-navigate-finish', onUrlChange);
  // A player swapping its source fires "emptied" at once (media events don't
  // bubble, hence the capture phase): catches the switch before the next poll.
  document.addEventListener('emptied', onUrlChange, true);

  // ── session → window events ──────────────────────────────────────────────

  const toWindow = (fn) => (e) => { if (state.window) fn(state.window, e.detail || {}); };
  window.addEventListener('pipeline-reset', toWindow((w) => w.resetProgress()));
  window.addEventListener('prefetch-ready', toWindow((w) => w.showReady()));
  window.addEventListener('display-subtitle', toWindow((w, d) => w.updateSubtitle(d.original, d.english, d.romaji, d.confidence, d.timing)));
  window.addEventListener('video-playing', toWindow((w, d) => w.setPlaying(d.playing)));
  window.addEventListener('display-error', toWindow((w, d) => w.showError(d.message)));
  // The session is over: Enable must start a new one, not stop this one first
  window.addEventListener('display-error', (e) => {
    if (state.session) state.session.stop();
    state.active = false;
    state.error = e.detail?.message || '';
    reportState();
  });
  window.addEventListener('display-status', toWindow((w, d) => w.updateStatus(d.message, d.type)));
  window.addEventListener('display-notice', toWindow((w, d) => w.showNotice(d.message, d.language)));
  window.addEventListener('chunk-progress', toWindow((w, d) => w.updateChunkProgress(d)));
  window.addEventListener('subtitle-window-closed', () => stop());
  // Back to a page the browser had kept as it was: its badge was cleared on leaving
  window.addEventListener('pageshow', (e) => { if (e.persisted) reportState(); });

  // Settings that change WHAT the server produces need a new job; display-only
  // settings are applied by SubtitleWindow / SubtitleSession themselves.
  const JOB_SETTINGS = ['sourceLanguage', 'targetLanguage', 'whisperUrl'];
  // The translation turned off is only hidden: the job keeps its lines, and they are
  // back at once. Turned on, a job made without it (session.js: no target) starts over.
  const needsNewJob = (o, n) => JOB_SETTINGS.some((key) => o[key] !== n[key])
    || (o.showEnglish !== n.showEnglish && n.showEnglish !== false && !state.session?.params?.target);
  chrome.storage.onChanged.addListener((changes) => {
    if (!changes.settings || !state.active) return;
    const o = changes.settings.oldValue || {};
    const n = changes.settings.newValue || {};
    if (needsNewJob(o, n)) {
      restart('Reloading with new settings...', state.session?.streamUrl);  // the same video, from the same stream
    } else if (o.showRomaji !== n.showRomaji && state.session) {
      state.session.setRomanize(n.showRomaji === true);
    }
  });

  // ── popup / background messages ──────────────────────────────────────────

  // Each returns true when it answers later (the message channel stays open)
  function exportSubtitles(format, sendResponse) {
    if (!state.session) { sendResponse({ success: false, error: 'No active session' }); return false; }
    state.session.exportSubtitles(format).then(sendResponse);
    return true;
  }

  // A keyboard shortcut changes a setting as the popup would, and says so in the window
  function changeSetting(change, message, sendResponse) {
    sendResponse({ success: state.active });
    if (state.active) SubtitleWindow.saveSettings(change).then((s) => state.window?.showMessage(message(s)));
    return false;
  }

  const timingMessage = (tenths) => (tenths
    ? `Subtitles ${(Math.abs(tenths) / 10).toFixed(1)} s ${tenths > 0 ? 'later' : 'earlier'}` : 'Subtitles on time');

  const messageHandlers = {
    TOGGLE_SUBTITLES(_message, sendResponse) {
      if (state.active) {
        stop();
        sendResponse({ success: true, active: false });
        return false;
      }
      start().then(() => sendResponse(
        state.active || !state.error
          ? { success: true, active: state.active }
          : { success: false, error: state.error },
      ), (e) => sendResponse({ success: false, error: e.message }));
      return true;
    },
    GET_STATUS(_message, sendResponse) {
      sendResponse({ success: true, active: state.active, hasVideo: !!findVideo(), error: state.error });
      return false;
    },
    GET_DIAGNOSTICS(_message, sendResponse) {
      if (!state.session) { sendResponse({ success: true, active: false, diagnostics: null }); return false; }
      state.session.getDiagnostics().then((d) => sendResponse({ success: true, active: state.active, diagnostics: d }));
      return true;
    },
    REFRESH_SUBTITLES(_message, sendResponse) {
      if (state.session) state.session.refresh();
      sendResponse({ success: true });
      return false;
    },
    GET_CURRENT_SUBTITLE(_message, sendResponse) {
      sendResponse({ success: true, subtitle: state.session ? state.session.getCurrentSubtitle() : null });
      return false;
    },
    EXPORT_SRT: (_message, sendResponse) => exportSubtitles('srt', sendResponse),
    EXPORT_VTT: (_message, sendResponse) => exportSubtitles('vtt', sendResponse),
    SHIFT_TIMING: ({ by }, sendResponse) => changeSetting(
      (s) => ({ timingOffset: Math.max(-30, Math.min(30, (s.timingOffset || 0) + by)) }),  // the popup's range
      (s) => timingMessage(s.timingOffset), sendResponse),
    TOGGLE_TRANSLATION: (_message, sendResponse) => changeSetting(
      (s) => ({ showEnglish: s.showEnglish === false }),
      (s) => (s.showEnglish ? 'Translation shown' : 'Translation hidden'), sendResponse),
    UPDATE_GLASS(message, sendResponse) {
      if (state.window) {
        Object.assign(state.window.settings, {
          glassEnabled: message.glassEnabled, glassBlur: message.glassBlur, glassRadius: message.glassRadius,
        });
        state.window.applyCustomStyles();
      }
      sendResponse({ success: true });
      return false;
    },
  };

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    // hasOwn: the action is a string from a message, not to reach Object.prototype
    if (!Object.hasOwn(messageHandlers, message.action)) return false;
    return messageHandlers[message.action](message, sendResponse);
  });
})();
