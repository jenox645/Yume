# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is Yume

Yume is a browser extension + local server system for AI-powered video subtitles. The server downloads a video's audio (yt-dlp/ffmpeg), transcribes it with [faster-whisper](https://github.com/SYSTRAN/faster-whisper), translates it with a local LLM, romanizes it, and caches everything; the extension renders the subtitles as an overlay. Main source languages: Japanese, Chinese, Korean, Russian, Arabic.

**Components:**
- **Browser extension** (`extension/`) — one MV3 manifest for Chrome/Edge/Brave and Firefox 121+, no build step. A thin client: creates a job on the server and polls it.
- **Yume server** (`server/faster_whisper_server.py` + `server/_*.py`) — Flask on port 5001. Runs the whole pipeline (jobs, Whisper, translation, romanization, SQLite cache, blacklist).
- **Translation LLM** — llama.cpp (port 5000) / Ollama / LM Studio / any OpenAI-compatible API, or an online service (off by default). Only the server talks to it.
- **CLI** (`pocket_yume.py`) — thin entry point (Python version check, then `yume.cli.main`); all logic lives in the `yume/` package (cli, constants, benchmark, guides, hardware, health, installers, launch, llama_python, llama_server, menus, native_host, network, online, po_token, ports, resource_check, runtime_menu, servers, service, setup, status, ui, utils, vocals).

## Code Review Policy

Primary review before committing: run the linters and tests (`ruff check .`, `npx eslint extension/`, `pytest tests/ -v`, `npm test`) and Claude Code's built-in `/code-review` on the diff. Fix all critical and high-severity issues.

Greptile reviews every PR on open and on each push, configured in `.greptile/` (`config.json`: settings and the scoped rules below as Greptile rules; `files.json`: this file and the docs it reads). Before handing a PR over, read Greptile's review and answer each comment: fix it, or reply why not. `@greptileai review` on the PR asks for a new review; `@greptileai <question>` asks it about the codebase. Keep `.greptile/config.json` in step when a convention here changes.

CodeRabbit is on the **free tier** (rate-limited, weaker than the trial) — do NOT run it automatically after every session. Reserve it for large or risky changes (security-sensitive code, big refactors, releases), at most one run per session, and only when the built-in review isn't enough.

## Commands

### Python

```bash
pytest tests/ -v                         # Run all tests
pytest tests/test_pipeline.py -v         # Whole server jobs (fake Whisper + fake LLM from tests/pipeline_fakes.py)
pytest tests/test_integration.py -v      # Cross-file invariants
pytest tests/test_translator.py -v       # One topic: also test_line_cleaning, test_filter, test_regions, test_ytdlp...

ruff check .                             # Lint
ruff check --fix .                       # Auto-fix lint violations
ruff format --check .                    # CI checks formatting of the whole repo (tests too)

bandit -r pocket_yume.py config.py server/ yume/ -ll -c pyproject.toml  # Security scan
```

On Windows `pytest` needs no special flags (the server no longer rebinds stdout at import).

### JavaScript (extension)

```bash
npm install                    # ESLint, Playwright
npx eslint extension/ tests/js/ tests/e2e/  # Lint JS
npm test                       # node --test tests/js/*.test.mjs (VM-evaluated extension scripts, the playback judge)
npx playwright install chromium  # once, for the browser test
npm run e2e                    # the real extension in a browser against the real server code (fake Whisper/LLM/download)
```

`node tests/e2e/stress.mjs <out-dir> <lang> <ids...>` is the stress test with everything real (GPU, YouTube audio, LLM): changing videos, skipping, changing languages and models mid-play, blacklist, restarts. It checks that no line or translation bleeds between videos or languages, and (`tests/e2e/timeline.mjs`, ten samples a second) that every line due is shown to its end with its own translation. Run it in a worktree with a config of its own: it edits the config, clears the blacklist and the cache, and starts and stops Yume.

`python tests/gold/gold.py find|fetch|run <variants>|score` scores Whisper settings against captions and lyrics written by people (GPU, data outside git in `tests/gold/data/`). Anything that changes subtitle text is decided here first; `tests/gold/RESULTS.md` holds what was measured. `tests/gold/mt.py` does the same for translators.

`npm run e2e` uses Edge on Windows (Playwright's Chromium may fail there with "side-by-side configuration is incorrect"), Chromium elsewhere; `BROWSER=chromium|msedge|chrome` picks one, `HEADED=1` shows it. It needs Python with the server's packages (faster-whisper not required).

### Running

```bash
python pocket_yume.py          # Interactive menu
python pocket_yume.py launch   # Start servers + runtime menu
python pocket_yume.py serve    # Headless servers (what the extension starts), auto-stop when idle
python pocket_yume.py autostart on|off|status  # Register the native messaging host (one-click start)
python pocket_yume.py status   # Hardware, tools, packages, ports
python pocket_yume.py health   # Diagnostics incl. an end-to-end test translation
python pocket_yume.py benchmark  # Compare Whisper model speeds
```

### Pre-commit

```bash
pip install pre-commit && pre-commit install
pre-commit run --all-files
```

## Architecture & Data Flow

See `docs/ARCHITECTURE.md`. In short:
1. `content.js` finds the main video and starts a `SubtitleSession` (`session.js`).
2. The session `POST /jobs` (url, video id, language, target, romanize, duration, playhead `t`) via `background.js` (authenticated proxy with a path allowlist), then polls `GET /jobs/<id>?since=<rev>&t=<playhead>`.
3. `_jobs.JobManager`: cache check (cached lines show at once) → full download (+ a preview of the 30 s at the playhead, read from a second ordinary download through a pipe: `yt-dlp -o - | ffmpeg`; never byte ranges or seeks in the stream URL) → optional vocal isolation (`_separate`, Demucs on CUDA, songs ≤ 10 min) → `_regions.plan_regions` (exclusive ~25 s regions cut at quiet points; no overlap) → one transcription worker (forward from the playhead, resting at 80 s ready until 40 s are left; a job the viewer left gets none) → hallucination filter/blacklist (`hidden` flag; raw text kept) → deterministic romanization → one LLM worker (batches of ≤10 lines).
4. Every segment change bumps the job `rev`; polls return only changed segments. 404 on poll → the session recreates its job (reloads from cache).

**Translation:** `_translate.Translator` uses structured output (JSON schema with exactly N strings; one field per numbered line into English with the default prompt), falling back to `json_object`, then numbered lines; the working mode is remembered per endpoint. The model name is sent for every backend except llama.cpp. One single-line retry for missing lines / CJK leaks. Dedicated translation models (Hy-MT2, recognised by the configured model name) go line by line with their own template and sampling, neighbours as background; a custom prompt keeps the JSON route.

**Cache:** `config/yume_cache.db` (SQLite, `_store.py`): videos + region plans, raw transcripts per (video, language, Whisper model — `+htdemucs3` when separated, region), translations per (source, target, LLM model, text), LLM romanizations.

**Romanization:** JA by word with cutlet (MeCab + UniDic via fugashi/unidic-lite; vendored in `server/_vendor/cutlet` without its mojimoji dependency, which has no Python 3.13+ wheels), falling back to pykakasi; pypinyin (ZH); built-in KO/RU tables. `None` from `_romanize.romanize()` means "LLM needed" (Arabic, or JA/ZH without the libraries). The JA romanizer is pre-loaded in a background thread at startup. `server/_vendor/` is excluded from ruff/bandit/radon/coverage.

## Configuration

User config lives at `config/yume_config.json` (auto-created). Key defaults:
- Whisper port: 5001, Translation port: 5000, Ollama port: 11434
- The Whisper server binds 127.0.0.1 only; only its port is configurable.
- Extension: only `background.js` resolves the server URL (`_whisperUrl()`); content scripts never hardcode `localhost:5001`.

`pyproject.toml` sets Ruff line length to 120 and targets Python 3.10+.

## Critical Conventions

**Security (must follow):**
- Always escape dynamic content with `_escapeHtml()` before `innerHTML` (it escapes quotes); use `textContent` for subtitle text
- Per-session random 32-byte API token required on all server endpoints except `/health`; CORS only for extension origins
- Sanitize URLs before passing to subprocess; validate `Host` header to prevent DNS rebinding
- Online translation: the key and the subtitle text go out only through `server/_online.py` (https only, no redirects), after the user turned it on; never log or return the key
- New server paths must be added to `_ALLOWED_PATH` in `background.js` to be reachable from the extension

**Subprocess safety:**
- CLI code uses the `_run()` wrapper (UTF-8 for output and for Python children); never `shell=True` or `os.system()`
- Never kill a process on a port unless it is Yume's own (`kill_port_process` asks otherwise)

**CLI package layout:**
- `pocket_yume.py` is the user-facing entry point; all logic lives in `yume/`. Do not import from `pocket_yume.py` inside `yume/` modules.
- Shared constants (version, paths, platform flags, `BACKEND_INFO` + `backend_info(name)`, download URLs) are defined once in `yume/constants.py`; import them from there, never re-define them.
- A new CLI command is one entry in `yume/cli.COMMANDS` (handler, help group, help lines); `help` is generated from it.
- Whisper model metadata lives only in `yume/hardware.WHISPER_MODELS` (multilingual models only — `distil-*` and `*.en` are English-only).

**Config hygiene:**
- Every key in `DEFAULT_CONFIG` must be read by app code (`cfg["key"]`/`cfg.get("key")`) — `TestDeadConfigDetection` enforces it
- Use `==` (exact versions) in `requirements.txt` and `LLAMA_SERVER_DEPS`; intentional exceptions: `yt-dlp`, `llama-cpp-python`

**Version bumping:**
- Three sources: `VERSION` in `yume/constants.py`, `SERVER_VERSION` in `server/_state.py`, `"version"` in `extension/manifest.json` (the popup reads it) — plus the README badge. Tests check they match.

**Temp file cleanup:**
- Downloads live in `yume_*` temp dirs: make them with `_audio.temp_dir()`, delete with `_audio.remove_temp()` in `finally`; `Processes.stop()` deletes a stopped server's (by its run id), server startup leftovers older than an hour

**Line endings:** many tracked files are CRLF; scripted edits must preserve each file's line endings. `.sh`/`.command` must stay LF (`.gitattributes`).

## Key Files

| File | Purpose |
|------|---------|
| `pocket_yume.py` | Entry point: Python version check, then `yume.cli.main()` |
| `yume/cli.py` | Command table (`COMMANDS`, generates `help`), main menu, logging/colour setup |
| `yume/constants.py` | Version, paths, platform flags, translation backends (`BACKEND_INFO`, `backend_info()`), download URLs |
| `config.py` | Config load/save/validate, `DEFAULT_CONFIG` |
| `yume/servers.py` | Server processes, shared by the launcher and `serve`: commands/env (`whisper_command`, `llamacpp_command`, `build_server_env`, `LLAMA_SERVER_DEPS`), rotating logs, `Processes` (spawn/stop), `start_whisper`/`start_llamacpp`/`start_ollama` → `StartResult`, crash `diagnose()` |
| `yume/launch.py` | Interactive launcher: port/install prompts, spinner and crash advice around `yume.servers` |
| `yume/resource_check.py` | Pre-launch check: Whisper and the GGUF against free VRAM/RAM |
| `yume/runtime_menu.py` | The menu while the servers run: status panel, stats, model, logs, stop |
| `yume/llama_server.py` | Installs/locates llama.cpp's prebuilt `llama-server` (tools/llama.cpp/); `launch.llamacpp_command` prefers it over llama-cpp-python |
| `yume/service.py` | Headless `serve` supervisor on `yume.servers`: `config/service.json` state (errors carry the crash diagnosis), idle auto-stop (`auto_stop_minutes`), detached spawn that survives the browser's job object |
| `yume/whisper_cpp.py` | Installs whisper.cpp's Vulkan build (tools/whisper.cpp/) and its models (models/whisper/) for AMD cards |
| `yume/vocals.py` | Vocal isolation from the CLI: status, install (PyTorch CUDA build matched to the driver + demucs), on/off |
| `yume/native_host.py` | Native messaging host `com.pocketyume.yume` (status/start/stop) + registration; allowed extension ID must match the manifest `key` |
| `yume/setup.py` | Setup wizard, extension guide, uninstall |
| `yume/menus/` | Interactive menus, split by area: `server.py` (`stats` command), `blacklist.py` (`blacklist` command, subtitle filter), `whisper_model.py` (`model` command, hot swap), `hf_browser.py`, `tools.py` (installers, translation engine, Python dependencies), `translation.py` (backend, address, model, test sentence), `online.py` (online service: setup, key, model, off), `youtube_auth.py`, `one_click.py`, `prompts.py` (translation and romanization prompts), `settings.py` |
| `yume/guides.py` | Help & Guides menu: in-CLI cookbook of task-oriented recipes |
| `yume/health.py` | Health check (incl. end-to-end translation) |
| `yume/fonts.py` | Subtitle font detection |
| `yume/status.py` | `status` report: hardware, tools, packages, servers, models, ports |
| `yume/benchmark.py` | Whisper speed benchmark across models |
| `yume/network.py` | HTTP helpers (`server_get`, `server_post`), downloads (`.part` + rename), health checks |
| `yume/ports.py` | Port availability checks, conflict resolution, status display |
| `yume/hardware.py` | GPU/CPU detection (NVIDIA, AMD), `WHISPER_MODELS`, model recommendation |
| `yume/installers.py` | Tool download/install: yt-dlp, ffmpeg, Deno, Ollama, Python packages, llama-cpp-python entry point |
| `yume/llama_python.py` | llama-cpp-python pip builds per GPU/OS, build tools |
| `yume/po_token.py` | YouTube PO-token plugin (bgutil) and its token server |
| `yume/ui.py` | ANSI colour helpers, `header()`, `panel()`, `pause()`, `error()` |
| `yume/utils.py` | `_run()`, `find_tool()`, update checker, shared path constants |
| `server/faster_whisper_server.py` | Entry point: `main()` runs the startup sequence |
| `server/_api.py` | Flask app: security checks (Host, token, CORS) and the routes (`/jobs`, `/library`, `/blacklist`, `/translation/*`, `/model/switch`, `/stats`) |
| `server/_settings.py` | Config file load + live reload, the switched model written back, the user blacklist |
| `server/_model.py` | Whisper model: load at startup (CUDA warm-up, CPU fallback), hot swap, load-error advice |
| `server/_startup.py` | Startup chores: args, logging, banner, yt-dlp self-update, Deno auth, token file, web server thread, pipeline |
| `server/_jobs.py` | Job manager: download and preview, transcription + LLM workers |
| `server/_job.py` | One job's state: regions, lines, revisions, what the workers do next |
| `server/_lines.py` | A region's raw lines cleaned, regions joined at a cut (shared by jobs and exports) |
| `server/_export.py` | SRT/VTT export, also of cached videos without a job |
| `server/_regions.py` | Quiet-point region planning |
| `server/_align.py` | Karaoke word times: the final lines of a region aligned to its audio (faster-whisper's cross-attention alignment), cached in `word_times` |
| `server/_whispercpp.py` | whisper.cpp on Vulkan as a child process, with the two methods of faster-whisper's model; `server/whisper_cpp.json` pins the build and models |
| `server/_separate.py` | Optional vocal isolation (Demucs htdemucs, CUDA only); falls back to the mix |
| `server/_translate.py` | LLM client with structured output |
| `server/_online.py` | Online translation services (https, the user's key): address check, parameters each one accepts, what its errors mean; `yume/online.py` loads it for the CLI |
| `server/_store.py` | SQLite cache |
| `server/_download.py` | Full-audio download: yt-dlp strategies, ffmpeg fallbacks, custom stream URLs |
| `server/_stream.py` | Stream URL (cached) and single segments cut from the stream |
| `server/_ytdlp.py` | yt-dlp: command, browser cookies and auth arguments, friendly errors |
| `server/_audio.py` | WAV loading, temp cleanup |
| `extension/js/session.js` | Job creation, polling, cue lookup |
| `extension/js/background.js` | Authenticated server proxy |
| `extension/js/content.js` | Page lifecycle, SPA navigation, popup messages |
| `extension/js/subtitle-window.js` | Shadow-DOM overlay, RTL support |
| `extension/popup.js` | Settings UI, server status, blacklist, library, diagnostics |
