# Architecture

## Overview

Three processes on the user's machine:

```text
┌─ Browser extension ─────────────────┐      ┌─ Yume server (port 5001) ─────────────────────────┐
│ content.js   page lifecycle, SPA nav │      │ faster_whisper_server.py   main(): startup order    │
│ session.js   create job, poll, render│ ───▶ │ _api.py        routes, auth (Host, token, CORS)    │
│                                      │      │ _settings.py   config + live reload, blacklist     │
│                                      │      │ _model.py      Whisper load / hot swap             │
│                                      │      │ _jobs.py       job manager + 2 worker threads      │
│                                      │      │ _job.py        one job's regions and lines         │
│                                      │      │ _lines.py      line cleaning, joins at a cut       │
│                                      │      │ _export.py     SRT / VTT, cached videos too        │
│ subtitle-window.js  shadow-DOM overlay│ HTTP │ _download.py   whole audio: yt-dlp, then ffmpeg    │
│ background.js  authenticated proxy   │ ◀─── │ _stream.py     stream URL, single segments         │
│                                      │      │ _ytdlp.py      yt-dlp command, cookies, errors     │
│                                      │      │ _audio.py      WAV loading, temp cleanup           │
│                                      │      │ _separate.py   vocal isolation (optional, CUDA)    │
│                                      │      │ _regions.py    split audio at quiet points         │
│ popup.js     settings, library, stats│      │ _transcribe.py Whisper (music-tuned params)         │
│                                      │      │ _align.py      karaoke word times                  │
│                                      │      │ _whispercpp.py whisper.cpp on Vulkan, for AMD       │
└─────────────────────────────────────┘      │ _filter.py     hallucination filter + blacklist    │
                                             │ _translate.py  LLM client, structured output        │
                                             │ _romanize.py   cutlet / pypinyin / KO / RU         │
                                             │ _store.py      SQLite cache (config/yume_cache.db) │
                                             └───────────────────────┬────────────────────────────┘
                                                                     │ OpenAI-compatible API
                                             ┌───────────────────────▼────────────────────────────┐
                                             │ Translation LLM: llama.cpp (5000) / Ollama (11434)  │
                                             │ / LM Studio / any /v1/chat/completions server       │
                                             │ or an online service, if set up (_online.py, https) │
                                             └────────────────────────────────────────────────────┘

CLI: pocket_yume.py (entry point) + yume/ package — setup, menus, health, installers;
servers.py runs the server processes for both launch.py (interactive) and service.py (one-click).
```

The extension only renders. Everything that costs time or needs to persist —
download, transcription, translation, romanization, caching, the blacklist — is
in the server. (Up to v0.1.0 the extension orchestrated the pipeline itself
from a content script and an MV3 service worker; see "Why server-side" below.)

## Data flow

1. **Enable** in the popup → `content.js` finds the main video (largest visible)
   and starts a `SubtitleSession`.
2. `session.js` waits for `/health` = `ready`, then `POST /jobs` with the page
   URL, a stable video id, source/target language, romanization flag, duration.
   Same video + language + target + Whisper model → the server returns the
   existing job.
3. The server (`_jobs.JobManager`):
   - **Cache first.** If every region of this video is cached for this language
     and model, the job is done immediately — no download.
   - **Download** the full audio once (`_download.download_full_audio`, several
     yt-dlp auth strategies, ffmpeg fallback; `download_direct` for a custom
     stream URL). Meanwhile a **stream preview** transcribes the 30 s at the playhead
     straight from the stream so subtitles start before the download ends.
     The request carries the playhead (`t`): a video resumed later skips it.
   - **Separate the vocals** (`_separate`, optional): with PyTorch (CUDA) +
     demucs installed and `vocal_isolation` on, a video up to 10 min is
     downloaded as 44.1 kHz stereo and htdemucs separates the whole song on the
     GPU (~8 s for 4 min); everything below then uses the vocals, and the
     transcripts are cached under `<model>+htdemucs3`. Any failure falls back to
     the mix. (Separating Yume's 16 kHz mono instead made transcription worse.)
   - **Plan regions** (`_regions.plan_regions`): region 0 ends at the quietest
     point in [20, 30] s (the stream preview covers it; its lines after the cut
     are left to region 1, and stay on screen until it is heard), then a cut every ~26 s at the quietest point from
     6 s before to 4 s after it. Regions are exclusive — no overlap.
     Lines are kept inside their region (Whisper stamps lines up to the end of
     its 30 s window, past the audio it was given).
   - **Transcription worker** (one thread, the model is not thread-safe): takes
     the region under the playhead of the most recently polled job, then the
     next ~10, then earlier ones. Raw Whisper segments go to the cache.
   - **Filter**: built-in hallucination patterns, credits lines and the user
     blacklist mark segments `hidden` (raw text is kept, so blacklist edits apply
     retroactively). Region-level too: a line alone in its region stamped across
     Whisper's whole 30 s window is what Whisper writes when it hears no words
     (in every language), and "thank you" in a region's last seconds.
     Whisper loops are cut or hidden, a line written twice in a row is shown
     once, and a cut-off copy of the next line is hidden — also across a
     region cut, where a line sung over the cut can come out of both regions.
     A line wider than two subtitle lines is cut into pieces timed by their
     share of the text (`_filter.split_long`).
   - **Language check**: the first regions also go through Whisper's language
     detection; when two sound clearly like another language than the one
     picked, the overlay shows a notice above the subtitles.
   - **Romanize** deterministically (JA by word with cutlet on MeCab + UniDic,
     pykakasi as the fallback; ZH pypinyin; KO Revised Romanization with its
     sound changes; RU BGN/PCGN); Arabic, and JA/ZH without the libraries, go to
     the LLM when the user enabled romanization.
   - **LLM worker** (one thread): batches of ≤10 untranslated lines, playhead
     first (lines due in the next 20 s, and a job's very first lines, in
     batches of 3 so they are ready in seconds), with the video title and the
     previous 3 line pairs as context. Japanese, Chinese and Korean lines go
     with their romanization as a reading hint, which gets names right.
4. `session.js` polls `GET /jobs/<id>?since=<rev>&t=<playhead>` every second
   (4 s once done, 5 s in a background tab). Every segment change bumps the
   job's revision; a poll returns only segments changed since `since`. Hidden
   segments are sent so the client removes them.
5. On `timeupdate` the session binary-searches the cue that started last; the
   overlay shows it until its end (+1 s grace).

A 404 on poll (server restart, cache clear, Whisper model switch) makes the
session recreate its job, which reloads whatever is cached.

## Translation

`_translate.Translator` calls `/v1/chat/completions` on the configured backend.
Dedicated translation models (Hy-MT2, by model name) get one request per line, their
own template and sampling, with the neighbouring lines as background. Everything below
is the route for general models, and for any model with a custom prompt.
Batches request **structured output**: `response_format` with a JSON schema of
exactly N strings (llama.cpp, Ollama ≥ 0.5, LM Studio), which makes dropped or
merged lines impossible. A fixed count does not keep a translation on its own line: given
a sentence cut over two lines, Qwen2.5 joined the halves in one slot, moved the next lines
up and made up the last. Into English with the built-in prompt, the schema therefore has one
field per line, named by its number, and the prompt says a line can be part of a sentence.
Other targets and custom prompts keep the list (see `tests/gold/RESULTS.md`).
If the backend rejects `json_schema` it tries
`json_object`, then plain numbered lines, and remembers what worked per
endpoint. Missing lines and CJK leaking into a non-CJK target get one
single-line retry. The model name is sent for every backend except llama.cpp
(Ollama and LM Studio reject requests without it). A down server backs off
instead of giving lines up.

**Online services** (`_online.py`, backend `online`, off by default) take the general
route over https with the user's key. They differ in what they accept, so a request refused
for an optional parameter (`max_tokens`, `temperature`, thinking off, `minItems`) is sent
again without it, and what worked is remembered per address and model. A refused key, no
credit, an unknown model and a rate limit stop the queue with a notice instead of costing
the lines their retries. `yume/online.py` loads the same file for the CLI. The settings
(`online_*`) are separate from the local ones, and `local_backend` is the way back.

## Cache (`config/yume_cache.db`)

| Table | Key | Content |
|-------|-----|---------|
| `videos` | video_key | URL, title, duration, region plan |
| `transcripts` | video, language, Whisper model, region | raw segments (pre-filter) |
| `translations` | source, target, LLM model, text | translation |
| `romanizations` | language, text | LLM romanization |

Pruned to the newest 200 videos and 50,000 translations. The popup's History
panel and `/library` list it; `/library/export` builds SRT/VTT without a job.

## Translation engine

For the `llamacpp` backend Yume runs llama.cpp's official prebuilt server
(`tools/llama.cpp/llama-server`, installed by `yume/llama_server.py` from the
newest numbered GitHub release that has a build for the machine: the newest
CUDA build the NVIDIA driver supports plus its CUDA runtime, Vulkan for other
GPUs, Metal on Apple Silicon, else CPU). It is started with one slot and the
whole 4096-token context. When it is not installed, `llama_cpp.server`
(llama-cpp-python) is used as before. The translator keeps its system prompt
identical for a whole video so the server's prompt cache is reused; the
per-batch context goes into the user message.

## One-click start (native messaging)

```
popup / session.js ──{type:'YUME', cmd}──▶ background.js
    ──runtime.sendNativeMessage('com.pocketyume.yume')──▶ config/native_host/yume_host.bat|.sh
    ──▶ yume/native_host.py ──start──▶ pythonw pocket_yume.py serve   (detached)
                                             ├─ llama.cpp / Ollama   (hidden, logs/translation_server.log)
                                             └─ Whisper server        (hidden, logs/whisper_server.log)
```

- `python pocket_yume.py autostart on` (also offered by the setup wizard and
  Settings → One-click start) writes the launcher and host manifests to
  `config/native_host/` and registers them: HKCU registry keys on Windows
  (Chrome, Edge, Brave, Chromium, Firefox), `NativeMessagingHosts/` folders on
  Linux/macOS. Chromium manifests allow only the extension ID derived from the
  manifest `key`; the Firefox one only the gecko id.
- The host answers `ping` / `status` / `start` / `stop`. `start` does nothing if
  a server is already up (e.g. started from the launcher) or already starting.
- Browsers run hosts in a kill-on-close job object on Windows; `serve` is spawned
  with `CREATE_BREAKAWAY_FROM_JOB`, falling back to `Win32_Process.Create` (WMI)
  when the job forbids breakaway, so it outlives the host.
- `serve` (`yume/service.py`) reuses the launcher's command builders, writes its
  state to `config/service.json` (`starting` + message → `running`; a failure
  stays readable as `last_error`), and stops on `config/service.stop`, when a
  child dies, or after `auto_stop_minutes` (default 30, 0 = never) with no job
  polled (`/stats` → `active`).
- When the extension's `/health` check finds no server, `session.js` sends
  `start` and shows the supervisor's progress message until the server is ready.
  Without the helper it shows the "start it with START_YUME" hint as before.

## Security

| Layer | Mechanism |
|-------|-----------|
| Token | `secrets.token_urlsafe(32)` per server run, required on every endpoint except `/health`. |
| Discovery | `/health` hands the token only to browser-extension origins and to callers without an Origin (local tools). |
| CORS | Headers only for `chrome-extension://` / `moz-extension://` origins. |
| Host | Requests whose `Host` is not `127.0.0.1`/`localhost` are rejected (DNS rebinding). |
| Input | URLs validated before any subprocess; language codes `^[a-z]{2,3}$`; 2 MB body limit. |
| Proxy | `background.js` forwards only an allowlist of server paths. |
| Native host | Callable only by the Yume extension's ID; accepts `ping`/`status`/`start`/`stop` with a 64 KB message cap. |
| Overlay | Closed Shadow DOM; subtitle text via `textContent`; popup HTML escaped (quotes included). |

See [SECURITY.md](SECURITY.md) for the threat model.

## Why server-side

The old extension-side pipeline needed: fixed 30 s chunks with a 5 s overlap
and two de-duplication heuristics; empty-chunk streak detection; a race between
the first chunk and the download; three stacked translation retry layers around
free-text `[N]` parsing; translation caches in a service worker that Chrome
kills after 30 s idle; and a per-browser subtitle library. Moving the pipeline
into the long-lived Python process removed ~3,800 lines of JavaScript and gave
one place for prompts, caching, the blacklist and scheduling.

## Key decisions

- **Download once, transcribe ahead** — instead of capturing tab audio live:
  subtitles are ready before playback reaches them and a full SRT can be
  exported. Cost: only sites yt-dlp/ffmpeg can fetch (no DRM).
- **VAD off, no word timestamps** — Silero VAD drops singing; the
  word-timestamp decode path drops segments. Music is the main use case.
- **Two Whisper engines** — CTranslate2 has no AMD backend, so `_model` gives
  AMD cards `_whispercpp.WhisperCpp` (whisper.cpp on Vulkan, as a child process)
  and everyone else faster-whisper. It has the same two methods, so nothing
  above `_model` knows which one hears. Yume builds the binary itself, because
  upstream publishes no Vulkan build. Differences that matter: whisper.cpp cuts
  a stuck loop into short drifting lines, which `_without_drifting_loops` drops
  before `_filter` sees them, and the cache key does not name the engine.
- **No build step** for the extension — plain scripts, one cross-browser
  manifest (`service_worker` for Chromium, `scripts` for Firefox 121+).
- **CLI package layout** — `pocket_yume.py` is the entry point; logic lives in
  `yume/` (`cli.py` dispatches commands), shared constants in `yume/constants.py`.
