"""Per-video subtitle jobs: download -> transcribe regions -> translate/romanize.

The whole pipeline runs here. The extension creates a job (POST /jobs), then
polls it (GET /jobs/<id>?since=<rev>&t=<playhead>) and renders what comes back.
It used to orchestrate everything itself from a content script and an MV3
service worker — chunk scheduling, overlap de-duplication, three retry layers,
caches that vanished whenever Chrome suspended the worker.

Threads:
  * one download thread per job (I/O bound: yt-dlp / ffmpeg)
  * one transcription worker (the GPU is the bottleneck; the model is not thread-safe)
  * one LLM worker (local LLM servers effectively run one request at a time)
Both workers serve the job the user polled most recently first, starting at its
playhead, so seeking re-prioritises work immediately.

A job's own state lives in _job.py, its lines in _lines.py, exports in _export.py.
"""

import threading
import time

import _align
import _audio
import _download
import _online
import _regions
import _separate
import _state
import _stream
from _job import LANG_CHECKS, Job, job_model, seconds
from _lines import is_unwanted
from _transcribe import detect_language, transcribe_audio
from _translate import TranslationError

SR = _regions.SAMPLE_RATE
ACTIVE_S = 30  # a job polled within this window is being watched
IDLE_DROP_S = 1800  # jobs idle this long are dropped (cache keeps the work)
MAX_JOBS = 4  # audio is held in memory (~4 MB/min); bound how many tracks
PREVIEW_FIRST_S = 15  # vocal separation waits this long for a stream preview in flight
MAX_TRANSLATE_TRIES = 3
READING_LANGS = {"ja", "zh", "ko"}  # romanization sent with each line to translate
LLM_NOTICE = "Translator is not responding — showing the original text only. Check Models in the Yume popup."
_TRANSLATOR_NOTICES = {LLM_NOTICE, *_online.NOTICES.values()}


class JobManager:
    def __init__(self, translator):
        self.translator = translator
        self.jobs = {}
        self.by_key = {}
        self.lock = threading.Lock()
        self._separating = threading.Lock()  # one song at a time
        self.wake = threading.Condition()
        self._stop = False
        threading.Thread(target=self._transcribe_loop, name="transcribe-worker", daemon=True).start()
        threading.Thread(target=self._llm_loop, name="llm-worker", daemon=True).start()

    # ── public API (called from Flask routes) ──────────────────────────────

    def create(self, params):
        video_key = str(params.get("video_id") or params.get("url") or "")[:200]
        if not video_key:
            raise ValueError("video_id or url is required")
        model = job_model(seconds(params.get("duration")))
        key = (video_key, params.get("language") or "auto", params.get("target") or "", model)
        with self.lock:
            existing = self.jobs.get(self.by_key.get(key, ""))
            if existing is not None and self._reusable(existing):
                with existing.lock:
                    existing.romanize = existing.romanize or bool(params.get("romanize"))
                    existing.last_poll = time.time()
                    existing.left = False
                    self._retry_given_up(existing)
                self._notify()
                return existing
            if existing is not None:
                self._remove_locked(existing.id)
            self._evict_locked()
            job = Job(key, params)
            self.jobs[job.id] = job
            self.by_key[key] = job.id
        threading.Thread(target=self._prepare, args=(job,), name=f"prepare-{job.id[:6]}", daemon=True).start()
        return job

    def get(self, job_id):
        with self.lock:
            return self.jobs.get(job_id)

    def poll(self, job, playhead=None):
        with job.lock:
            job.last_poll = time.time()
            job.left = False
            if playhead is not None:
                job.playhead = seconds(playhead)
        self._notify()

    def leave(self, job):
        """The viewer moved on. Without this a job counted as watched for ACTIVE_S
        more, and songs skipped past had Demucs ahead of the one on screen: the
        third of three new songs waited 50 s."""
        with job.lock:
            job.left = True

    def set_romanize(self, job, on):
        with job.lock:
            job.romanize = bool(on)
            job._update_status()
        self._notify()

    @staticmethod
    def _retry_given_up(job):
        """Subtitles turned on again: the translator may be fixed (a wrong model name failed every
        line), so the lines it was given up on are tried again."""
        given_up = [s for s in job.segments.values() if s["tries"] >= MAX_TRANSLATE_TRIES]
        if not given_up:
            return
        for s in given_up:
            s["tries"] = 0
            s["translation"] = s["translation"] or (None if job.target else "")
            s["romaji"] = s["romaji"] or job._romaji(s["text"])
        job.llm_backoff_until = 0.0
        job._update_status()

    def refilter(self):
        """Re-apply hallucination filter + blacklist to every job (blacklist edited)."""
        with self.lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            with job.lock:
                newly_hidden = set()
                for seg in job.segments.values():
                    if seg["orphan"]:  # replaced: gone, or standing in until its moment is heard again
                        if not seg["hidden"] and is_unwanted(seg["text"]):
                            seg["hidden"] = True
                            job._touch(seg)
                        continue
                    hidden = seg["loop"] or seg["filler"] or is_unwanted(seg["text"])
                    if hidden != seg["hidden"]:
                        seg["hidden"] = hidden
                        job._touch(seg)
                        if hidden:
                            newly_hidden.add(seg["region"])
                for region in newly_hidden:
                    self._listen_again(job, region)
                job._update_status()
        self._notify()

    @staticmethod
    def _listen_again(job, region):
        """A blacklisted line left its region blank: hear that region again. Audio already
        freed: the transcript goes, so the next visit hears it."""
        lines = job.heard_nothing_in(region)
        if not lines or region not in job.regions:
            return
        if job.mode == "full" and job.audio is None:
            _state.store.drop_transcript(job.video_key, job.lang_key, job.model, *region)
            job.unheard = True
            return
        for seg in lines:
            seg["orphan"] = True
        idx = job.regions.index(region)
        job.region_state[idx] = "pending"
        job.listen_again.add(idx)
        job.event(f"Listening again to {region[0]:.0f}-{region[1]:.0f}s")

    def drop_all(self, reason):
        """Forget every job (model switch: new jobs pick up the new model).
        Pollers get 404 and recreate their job, which reloads from the cache."""
        with self.lock:
            for job in self.jobs.values():
                with job.lock:
                    job.event(reason, "warn")
            self.jobs.clear()
            self.by_key.clear()

    def delete_video(self, video_key):
        """Delete a video from the cache, and its jobs: a finished one would be used again,
        with the lines just deleted. A page showing it keeps its job, which no other page gets:
        without it, the page would make a new one and bring the video back."""
        now = time.time()
        with self.lock:  # until it is gone from the cache too, or a new job could load it from there
            for job in [j for j in self.jobs.values() if j.video_key == video_key]:
                if not self._watched(job, now):
                    self._remove_locked(job.id)
                elif self.by_key.get(job.key) == job.id:
                    del self.by_key[job.key]
            _state.store.delete_video(video_key)

    def stats(self):
        with self.lock:
            return {
                "jobs": len(self.jobs),
                "active": sum(self._watched(j, time.time()) for j in self.jobs.values()),
            }

    # ── internals ───────────────────────────────────────────────────────────

    def _notify(self):
        with self.wake:
            self.wake.notify_all()

    def _wait(self, seconds):
        with self.wake:
            self.wake.wait(seconds)

    @staticmethod
    def _reusable(job):
        """Not a failed job. Nor a finished one with failed regions, or ones to hear again:
        pressing Enable again retries them (a network hiccup, the GPU busy elsewhere), from the cache."""
        return job.status != "error" and not (job.status == "done" and (job.unheard or "failed" in job.region_state))

    def _evict_locked(self):
        now = time.time()
        for jid, job in list(self.jobs.items()):
            if now - job.last_poll > IDLE_DROP_S:
                self._remove_locked(jid)
        while len(self.jobs) >= MAX_JOBS:
            oldest = min(self.jobs.values(), key=lambda j: j.last_poll)
            self._remove_locked(oldest.id)

    def _remove_locked(self, jid):
        job = self.jobs.pop(jid, None)
        if job is not None and self.by_key.get(job.key) == jid:
            del self.by_key[job.key]

    def _alive(self, job):
        with self.lock:
            return self.jobs.get(job.id) is job

    @staticmethod
    def _watched(job, now):
        return not job.left and now - job.last_poll < ACTIVE_S

    def _by_recent_poll(self):
        with self.lock:
            return sorted(self.jobs.values(), key=lambda j: j.last_poll, reverse=True)

    @staticmethod
    def _save(put, *args):
        """Write to the cache. A failure (a full disk) costs the next visit, not these subtitles."""
        try:
            put(*args)
        except Exception as e:
            print(f"[Yume] Could not write to the cache: {e}")

    # ── download / planning ─────────────────────────────────────────────────

    def _prepare(self, job):
        """Get the job's regions: from the cache, a full download, or the stream region by region."""
        store = _state.store
        try:
            self._save(store.put_video, job.video_key, job.url, job.title, None, None)
            video = store.get_video(job.video_key) or {}
            cached = store.get_transcripts(job.video_key, job.lang_key, job.model)
            if job.isolate and not cached and _separate.is_talk(video.get("category"), video.get("duration")):
                cached = self._use_mix(job)  # known from an earlier visit: no download just to find out
            if not self._from_cache(job, video, cached):
                self._show_cached(job, video, cached)
                self._download(job, video, cached)
        except Exception as e:  # never let a job thread die silently
            self._fail(job, f"{type(e).__name__}: {e}")
        self._notify()

    @staticmethod
    def _fail(job, message):
        with job.lock:
            job.status = "error"
            job.error = message
            job.event(message, "error")

    def _from_cache(self, job, video, cached):
        """Everything cached for this language + model: no download at all."""
        planned = video.get("regions")
        if not planned or not all(tuple(r) in cached for r in planned):
            return False
        with job.lock:
            job.duration = video.get("duration") or job.duration
            job.event(f"Loaded {len(planned)} regions from cache — no download needed", "ok")
            job.set_regions(planned, cached)
        return True

    def _show_cached(self, job, video, cached):
        """Part of the video is cached: its lines need no download. A new target
        language on a video half watched took 11 s to show lines it already had."""
        planned = video.get("regions")
        if planned and cached:
            with job.lock:
                job.set_regions(planned, cached)
            self._notify()

    def _download(self, job, video, cached):
        with job.lock:
            job.status = "downloading"
            job.event("Downloading audio...")
        self._start_preview(job, cached)
        if job.stream_url:
            path, err = _download.download_direct(job.stream_url)
        else:
            path, err = _download.download_full_audio(job.url, stereo=job.isolate)
        if job.left:
            with self.lock:
                self._remove_locked(job.id)  # coming back starts over, from what is cached
        if not self._alive(job):
            _audio.remove_temp(path)
        elif path:
            self._use_audio(job, path, video, cached)
        elif job.duration > 0 and not job.stream_url and _stream.get_stream_url(job.url):
            self._stream_regions(job, err, video, cached)
        else:
            self._fail(job, err or "Audio download failed")

    def _start_preview(self, job, cached):
        no_preview = any(r[0] <= job.playhead < r[1] for r in cached)  # its lines are showing already
        # In the middle of a video the plan's regions replace it. On the CPU they would wait
        # 20 s for Whisper to finish 30 s that are thrown away.
        if _state.device == "cpu" and job.playhead >= _regions.FIRST_REGION_S:
            no_preview = True
        if job.stream_url or (no_preview and not job.isolate):
            return
        with job.lock:
            job.preview_started = 0.0 if no_preview else time.time()
            job.category_wanted = job.isolate
        if job.isolate:  # _isolate needs the video's category, which comes with the stream URL
            threading.Thread(
                target=self._learn_category, args=(job,), name=f"preview-{job.id[:6]}c", daemon=True
            ).start()
        if not no_preview:
            threading.Thread(target=self._preview, args=(job,), name=f"preview-{job.id[:6]}", daemon=True).start()

    def _learn_category(self, job):
        try:
            _stream.get_stream_url(job.url)
        finally:
            with job.lock:
                job.category_wanted = False
            self._notify()

    def _stream_regions(self, job, err, video, cached):
        """Full download failed but the stream itself is reachable:
        transcribe each region straight from the stream (slower)."""
        # A plan from an earlier visit: what is cached lines up with it, and stays
        regions = video.get("regions") or _regions.fixed_regions(job.duration)
        if job.isolate:  # the stream is the mix: nothing separates it
            cached = self._use_mix(job)
        with job.lock:
            job.mode = "stream"
            job.event(f"Full download failed ({err}) — streaming each region instead (slower)", "warn")
            job.set_regions(regions, cached)
            self._adopt_preview(job)

    def _use_audio(self, job, path, video, cached):
        """Load the download (vocals only when isolating), plan its regions, start the job."""
        try:
            audio = _audio.load_audio(path)
            if job.isolate:
                vocals = self._isolate(job, path, len(audio) / SR)
                if vocals is not None:
                    job.mix, audio = audio, vocals
                    job.voice_level = _regions.voice_level(vocals)
                elif job.isolate:  # skipped while it waited its turn
                    with self.lock:
                        self._remove_locked(job.id)  # as in _download
                    return
                else:  # transcripts of the mix are cached as the mix's
                    cached = self._use_mix(job)
        finally:
            _audio.remove_temp(path)
        with _state.stats_lock:
            _state.server_stats["downloads_completed"] += 1
        duration = len(audio) / SR
        planned = video.get("regions")
        # The same video again: keep its regions, so cached transcripts still line up
        if planned and abs((video.get("duration") or 0) - duration) < 1.0:
            regions = planned
        else:
            regions = _regions.plan_regions(audio)
        plan = [list(r) for r in regions]
        self._save(_state.store.put_video, job.video_key, job.url, job.title, duration, plan)
        with job.lock:
            job.audio = audio
            job.duration = duration
            job.event(f"Audio ready: {duration:.0f}s, {len(regions)} regions", "ok")
            job.set_regions(regions, cached)
            self._adopt_preview(job)

    @staticmethod
    def _use_mix(job):
        """Transcribe the mix after all. Returns the transcripts cached for it."""
        with job.lock:
            job.use_mix()
        return _state.store.get_transcripts(job.video_key, job.lang_key, job.model)

    def _isolate(self, job, path, seconds):
        """The song's vocals (16 kHz mono), or None to transcribe the mix (job.isolate is
        off then) or because the job was left or dropped before its turn."""
        self._wait_for_preview(job)
        # The length the page gave can be the last video's: mid-change, a 14-minute talk
        # was separated for 43 s because the page still said 4 minutes
        category = _stream.stream_category(job.url)
        if category:
            self._save(_state.store.put_category, job.video_key, category)
        if _separate.is_talk(category, seconds):
            with job.lock:
                job.isolate = False
            return None
        with job.lock:
            job.status = "separating"
            job.event("Separating the vocals from the music...")
        self._notify()
        try:
            with self._separating:
                if job.left or not self._alive(job):
                    return None
                t0 = time.time()
                stereo = _separate.read_stereo(path)
                if stereo is None:
                    raise RuntimeError("the download is not 44.1 kHz stereo")
                vocals = _separate.isolate(stereo)
        except Exception as e:  # a separation problem must never cost the subtitles
            with job.lock:
                job.isolate = False
                job.event(f"Vocal isolation failed ({type(e).__name__}: {e}) — transcribing the mix", "warn")
            return None
        with job.lock:
            job.event(f"Vocals separated in {time.time() - t0:.0f}s", "ok")
        return vocals

    def _wait_for_preview(self, job):
        """Whisper and Demucs slow each other down on one GPU: the preview's 30 s
        took 31.6 s instead of 1-4 s, for a viewer with nothing on screen yet."""
        deadline = time.time() + PREVIEW_FIRST_S
        while (job.preview_started or job.category_wanted) and time.time() < deadline and self._alive(job):
            time.sleep(0.1)

    def _preview(self, job):
        """Transcribe the first 30 s straight from the stream while the full
        download runs: first subtitles in ~max(download, whisper) instead of
        download + whisper."""
        path = None
        # At the playhead: a video resumed at 40:00 needs what comes after 40:00
        start = 0.0 if job.playhead < _regions.FIRST_REGION_S else round(job.playhead, 1)
        try:
            path = _stream.download_audio_segment(job.url, start, _regions.FIRST_REGION_S)
            alive = self._alive(job)  # before job.lock: create() and drop_all() take the two the other way round
            with job.lock:
                # The read can outlast the full download: the worker has the region then
                pending = not job.region_state or (start == 0.0 and job.region_state[0] == "pending")
                hear = path and alive and pending
                if hear:
                    job.preview_hearing = time.time()
            if hear:
                first = start == 0.0
                raw = transcribe_audio(_audio.load_audio(path), job.language, start, is_first_region=first)
                self._preview_heard(job, raw, start)
        except Exception as e:
            print(f"[Yume] Stream preview failed: {e}")
        finally:
            _audio.remove_temp(path)
            with job.lock:
                job.preview_started = job.preview_hearing = 0.0
            self._notify()

    def _preview_heard(self, job, raw, start=0.0):
        with job.lock:
            # The download failed meanwhile (a live stream), or another model heard this
            if job.status == "error" or job.model_switched():
                return
            # Only the start can become region 0; a preview at the playhead just shows
            job.preview_segments = raw if start == 0.0 else None
            if job.regions and job.status not in ("downloading", "separating"):
                self._adopt_preview(job)
            elif not job.regions:
                # preview_segments kept: cached and adopted under the plan,
                # whose region 0 may end before 30 s
                job.show_preview(raw, start)
                job.event(f"30 s ready from the stream ({len(raw)} lines) — full download continues", "ok")

    def _adopt_preview(self, job):
        """Use the preview as region 0 if it covers the plan's region 0 (which
        ends at a quiet point at most FIRST_REGION_S in)."""
        raw = job.preview_segments
        if raw is None or not job.regions:
            return
        job.preview_segments = None
        if job.isolate:  # heard from the mix: the vocals are transcribed instead
            return
        first = job.regions[0]
        if first[0] != 0.0 or first[1] > _regions.FIRST_REGION_S:
            return
        if job.region_state[0] == "pending":
            job.add_region(0, raw)
            # Before the plan existed the preview had nothing to show; it does now
            job.event(f"Region 1/{len(job.regions)}: {len(raw)} lines (stream preview)")
        elif job.region_state[0] != "done" or first != (0.0, _regions.FIRST_REGION_S):
            return  # the worker is transcribing region 0 itself
        # else: shown before the plan, which kept that region
        self._save(_state.store.put_transcript, job.video_key, job.lang_key, job.model, *first, raw)

    # ── transcription worker ────────────────────────────────────────────────

    def _pick_region(self):
        """(job, idx) to transcribe next, or (None, None)."""
        now = time.time()
        for job in self._by_recent_poll():
            with job.lock:
                if job.status != "transcribing" or not self._watched(job, now):
                    continue
                if job.mode == "full" and job.audio is None:
                    continue
                idx = job.next_region(now)
                if idx is not None:
                    return job, idx
        return None, None

    def _transcribe_loop(self):
        while not self._stop:
            if _state.model is None:
                self._wait(1.0)
                continue
            job, idx = self._pick_region()
            if job is None:
                self._wait(1.0)
                continue
            self._transcribe_region(job, idx)
            self._notify()

    def _hear(self, job, idx, audio):
        """A region's raw lines, and the audio they came from. Whisper hears from the
        voice on: the silence and bleed before it become an invented line that hides it."""
        start, end = job.regions[idx]
        skip = _regions.voice_start(audio, level=job.voice_level)
        if skip is None:
            return [], audio[:0]
        heard, at = audio[int(skip * SR) :], start + skip
        first = idx == 0
        if idx in job.listen_again:
            job.listen_again.discard(idx)
            return self._second_listen(job, heard, at, end, first) or [], heard
        raw = transcribe_audio(heard, job.language, at, is_first_region=first)
        if raw and all(is_unwanted(s["text"]) for s in raw):
            raw = self._second_listen(job, heard, at, end, first) or raw
        return raw, heard

    @staticmethod
    def _second_listen(job, heard, at, end, first):
        """Whisper repeats itself on the same input, so this one differs: a song's mix
        (it wrote the line its vocals lost), else a warmer decode. None: nothing usable."""
        if job.mix is not None:
            raw = transcribe_audio(job.mix[int(at * SR) : int(end * SR)], job.language, at, is_first_region=first)
        else:
            raw = transcribe_audio(heard, job.language, at, is_first_region=first, temperature=0.4)
        return raw if any(not is_unwanted(s["text"]) for s in raw) else None

    def _time_words(self, job, idx, heard, at):
        """Karaoke timing of the region's shown lines (_align.py). After add_region, so it
        times the lines as they were cleaned and cut. A failure only costs the karaoke.
        Not on the CPU: it takes about as long as hearing the region, and the next lines
        came too late. Karaoke sweeps over the line there."""
        if not job.language or _state.device == "cpu":
            return
        with job.lock:
            lines = [dict(s) for s in job._shown(idx)]
        try:
            times = _align.word_times(heard, at, lines, job.language)
        except Exception as e:
            print(f"[Yume] Word timing skipped: {e}")
            return
        if not times or job.model_switched():
            return
        with job.lock:
            for i, words in times.items():
                seg = job.segments.get(lines[i]["id"])
                if seg is not None and seg["text"] == lines[i]["text"]:
                    seg["words"] = words
                    job._touch(seg)
        timed = [(lines[i]["start"], lines[i]["text"], w) for i, w in times.items()]
        self._save(_state.store.put_word_times, job.video_key, job.lang_key, job.model, timed)

    def _transcribe_region(self, job, idx):
        start, end = job.regions[idx]
        path = None
        try:
            if job.mode == "full":
                audio = job.audio[int(start * SR) : int(end * SR)]
            else:
                path = _stream.download_audio_segment(job.url, start, end - start)
                if not path:
                    raise RuntimeError("stream segment download failed")
                audio = _audio.load_audio(path)
            region_audio = audio
            raw, audio = self._hear(job, idx, audio)
            if job.model_switched():
                return
            if job.lang_checks < LANG_CHECKS:
                heard, prob = detect_language(audio)
                with job.lock:
                    job.check_language(heard, prob)
            self._save(_state.store.put_transcript, job.video_key, job.lang_key, job.model, start, end, raw)
            with job.lock:
                job.event(f"Region {idx + 1}/{len(job.regions)} [{start:.0f}-{end:.0f}s]: {len(raw)} lines")
                job.add_region(idx, raw)  # may log "Finished" — keep it after the region line
            self._time_words(job, idx, audio, start + (len(region_audio) - len(audio)) / SR)
        except Exception as e:
            with _state.stats_lock:
                _state.server_stats["errors"] += 1
            with job.lock:
                job.region_state[idx] = "failed"
                job.event(f"Region {idx + 1} failed: {e}", "error")
                job._update_status()
        finally:
            _audio.remove_temp(path)

    # ── LLM worker ──────────────────────────────────────────────────────────

    def _pick_llm_batch(self):
        now = time.time()
        for job in self._by_recent_poll():
            with job.lock:
                if not self._watched(job, now) or now < job.llm_backoff_until:
                    continue
                kind, batch = job.llm_batch()
                if batch:
                    return job, kind, batch
        return None, None, None

    def _llm_loop(self):
        while not self._stop:
            job, kind, batch = self._pick_llm_batch()
            if job is None:
                self._wait(1.0)
                continue
            try:
                model = self.translator.model_id()
                results = self._llm_call(job, kind, batch)
            except Exception as e:  # anything else would end this thread: every job stuck "translating"
                self._llm_failed(job, kind, batch, e)
            else:
                self._cache_replies(job, kind, batch, results, model)
                self._llm_done(job, kind, batch, results)
            self._notify()

    def _llm_call(self, job, kind, batch):
        texts = [s["text"] for s in batch]
        if kind != "translate":
            return self.translator.romanize_batch(texts, job.language)
        with job.lock:
            context, title = list(job.context), job.title
            # Names written in kanji / hanzi / hangul: the reading tells the model how they sound
            readings = [s["romaji"] or "" for s in batch] if job.language in READING_LANGS else None
        return self.translator.translate_batch(texts, job.language, job.target, title, context, readings)

    @staticmethod
    def _llm_outage(e):
        """Seconds to wait when the translator is away, not wrong: None otherwise."""
        if not isinstance(e, TranslationError):
            return None
        if e.wait:
            return e.wait
        if "unreachable" in str(e):
            return 30
        return 5 if "HTTP 503" in str(e) else None  # llama.cpp restarting, its model not in yet

    @staticmethod
    def _llm_failed(job, kind, batch, e):
        outage = JobManager._llm_outage(e)
        with job.lock:
            job.llm_failures += 1
            # Server down: wait for it, don't burn the lines' retries
            job.llm_backoff_until = time.time() + (outage or 10)
            what = "Translation server error" if isinstance(e, TranslationError) else "Translation failed"
            job.event(f"{what}: {e}", "error")
            for s in batch if not outage else ():
                s["tries"] += 1
                if s["tries"] >= MAX_TRANSLATE_TRIES:
                    # Give up on this line: show the original only
                    s["translation" if kind == "translate" else "romaji"] = ""
                    job._touch(s)
            if (outage or 0) >= 30 or job.llm_failures >= 2:
                job.notice = getattr(e, "notice", "") or LLM_NOTICE
            job._update_status()

    def _cache_replies(self, job, kind, batch, results, model):
        """Save what the LLM wrote. Not when its model was changed meanwhile: the settings are
        read again for every request, so either model may have written a line."""
        store = _state.store
        try:
            if kind == "translate" and model != self.translator.model_id():
                return
            for s, r in zip(batch, results):
                if r and kind == "translate":
                    store.put_translation(job.lang_key, job.target, model, s["text"], r)
                elif r:
                    store.put_romanization(job.lang_key, s["text"], r)
        except Exception as e:  # a full disk: the lines are shown all the same
            print(f"[Yume] Could not cache the translator's reply: {e}")

    @staticmethod
    def _llm_done(job, kind, batch, results):
        with job.lock:
            if any(results):
                job.llm_failures = 0
                if job.notice in _TRANSLATOR_NOTICES:
                    job.notice = ""
            for s, r in zip(batch, results):
                if kind == "translate":
                    s["translation"] = r
                    if r:
                        job.context = (job.context + [(s["text"], r)])[-3:]
                else:
                    s["romaji"] = r
                job._touch(s)
            if kind == "translate":
                with _state.stats_lock:
                    _state.server_stats["lines_translated"] += len(batch)
            job._update_status()
