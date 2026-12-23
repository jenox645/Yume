# Gold set results

Measured 2026-11-01 on an RTX 3060 12 GB, faster-whisper 1.2.1, ctranslate2 4.8.4, float16.
39 clips kept of 50: 26 of speech (150 s each) and 13 songs (up to 5 min). References are captions written
by people and timed lyrics from LRCLIB. Errors are counted on readings for JA, ZH and KO, and on words for
RU and AR, through Yume's own filters. 11 clips were dropped: no lyrics, a reference that is not what is
said (over 60% error on the base run), or one too clean to be a person's (under 1.5%).

Base (turbo, beam 5, songs from Demucs vocals): speech 7.7% median, songs 17.1% median, by language:

| | JA | ZH | KO | RU | AR |
|---|---|---|---|---|---|
| Speech | 9.1 | 6.2 | 11.3 | 18.5 | 17.4 |
| Songs | 8.3 | 31.8 | 11.9 | 32.6 | 52.9 |

Change against the base, per clip:

| Change | Clips | Median | Better / worse | Whisper time | Verdict |
|---|---|---|---|---|---|
| Beam 1 | Speech | 0.0 | 9 / 10 | -32% | No: mean +3.2, more loops |
| Beam 2 | Speech | 0.0 | 8 / 7 | -18% | No: mean +1.0 |
| Beam 1 | Songs | +0.4 | 6 / 7 | -18% | No gain |
| large-v3 | Speech | -0.3 | 14 / 11 | ×3.1 | No gain for 3× the GPU time |
| large-v3 | Songs | -1.9 | 11 / 2 | ×2.5 | Yes in principle: see below |
| Mix instead of vocals | Songs | +0.5 | 5 / 7 | same | No: mean +2.7, Demucs stays |
| large-v3 on the mix | Songs | -2.9 | 8 / 5 | ×2.7 | Not better than large-v3 on vocals |
| Mute quiet vocal spans (0.1 of the 95th percentile) | Songs | +4.2 | 4 / 8 | same | No: 56% more words lost |
| Hide lines over compression ratio 2.4 | All | +1.9 speech, 0.0 songs | - | same | No: 34% more song words lost, repeated lyrics are real lines |

Later, a user's song showed what the table missed: a vocal stem is digital silence until the singer starts, and Whisper
turned 18 s of it into one invented line over its whole window, losing the line sung at 19 s. Whisper now hears each
region from the voice on (`_regions.voice_start`, at a quarter of the stem's loud level, which also skips bleed). Songs
went from 497 words lost to 276, median error 2.7 points lower, mean 7.1, 10 songs better and 1 worse. One Russian song
went from 47.6% to 8.7%. Adopted.

When everything heard in a region is rejected, Yume listens once more, from the mix or with a warmer decode. Alone this
barely moved the gold songs (0 better, 1 worse by 0.1), but on a song outside the set it recovered a line at 1:33, and
it is what stands behind a blacklisted line. Adopted for that.

Filters: raw Whisper against shown lines improves most clips (one Korean talk 142% → 25%), and costs 0.7 and
1.2 points on two Chinese talks. Nothing to win there.

large-v3 on songs is the only win, and 11 / 2 is p = 0.02 before allowing for 12 comparisons. It needs 4.4 GB of
VRAM against 2.4 GB and a model swapped per job. Beside Hy-MT2-7B that leaves too little of 12 GB: not adopted.

Thin: KO is 3 talks and 2 songs, RU and AR are 2 songs each, and JA songs are mixed (one of the four got worse).
Rerun with `python tests/gold/gold.py run base v3 ...` and `score`; data stays in `tests/gold/data/`.

## Cohere Transcribe 2.0 (December 2026)

Cohere's speech model, Apache-2.0, 14 languages with JA, ZH, KO and AR but **no Russian**. Its card claims about half
of Whisper's errors on FLEURS in Japanese. Run with transformers 5.27.1 in bfloat16 on the same regions as the base and,
for songs, the same vocal stems. Percent of errors over all clips of a language:

| | JA talk | ZH talk | KO talk | AR talk | JA song | ZH song | KO song | AR song | Time, talks | VRAM (torch) |
|---|---|---|---|---|---|---|---|---|---|---|
| Whisper turbo | 9.1 | **6.2** | **11.3** | 17.4 | 7.5 | **24.2** | **6.1** | 50.5 | 5% of the audio | - |
| Cohere 2.0 | 9.1 | 7.0 | 52.7 (one clip) | 12.7 | **7.4** | 25.5 | 6.3 | **30.1** | 16% | 4.4 GB |
| Cohere 2.0 nano | 9.5 | 7.6 | 52.4 (one clip) | **12.5** | 33.9 | 31.8 | 13.7 | 50.3 | 8% | 1.1 GB |

- The Korean talks are one clip at 186%: Cohere's text went in without Yume's filters, which take the same clip from
  142% to 25% for Whisper. The other two are 1 to 2 points worse.
- Arabic is the one win: 7 clips of 7 better with the large model, and 5 talks of 5 with the nano.
- Times were taken with other work on the PC, one region at a time: read them as an order of size.
- Only the text was scored. Cohere returns no lines with times: they would have to be built from its word times, which
  its card evaluates on English, French and Dutch only.

Not adopted: a tie in Japanese, Chinese and Korean, no Russian, and it brings PyTorch and transformers to every install.
An optional engine for Arabic alone is worth a try, once its word times are checked.

ctranslate2 4.9.1 against 4.8.4, same day: the same text on all 45 clips. Adopted.

## whisper.cpp on Vulkan, for AMD

CTranslate2 has no AMD backend. whisper.cpp v1.9.5 has a Vulkan one, and Vulkan also runs on the RTX 3060, so it could be
measured here on the same clips. Same settings as the base (beam 5, no VAD, no previous text), through Yume's filters.
No AMD card was involved: this says what the engine hears, not how an AMD driver behaves.

| Against faster-whisper | Clips | Error, faster-whisper → whisper.cpp | Better / worse | Whisper time | Peak VRAM |
|---|---|---|---|---|---|
| Talks | 26 | 11.1 → 12.2 | 11 / 11 | -20% | 2.0 GB, was 3.4 |
| Songs, from the voice on | 13 | 14.9 → 14.9 | 11 / 2 | -19% | 2.0 GB |

By language, talks: JA 9.1 → 9.3, ZH 6.2 → 5.7, KO 11.3 → 19.8, RU 18.5 → 18.6, AR 17.4 → 18.0. Songs: JA 7.5 → 7.0,
ZH 24.2 → 23.7, KO 6.1 → 8.3, RU 8.7 → 10.0, AR 50.5 → 51.7.

Korean talks are 3 clips, and one moved: a talk that plays an English-narrated video (24.6% → 58.2%). Both engines invent
Korean over the English. faster-whisper writes one looping line, which the filter hides; whisper.cpp cuts it into short
lines that differ a little. `_without_drifting_loops` drops runs of 4 lines each at least 70% like the last: 24.7 → 19.8
on Korean talks, and it dropped nothing from any song or any other language at 3, 4 or 5 lines.

The quantised large-v3-turbo-q5_0 (547 MB) was no worse than the full model (1.5 GB): talks 12.8 against 13.1, songs 15.7
against 15.5, 2.2 GB of VRAM against 3.1, before the two changes here. It is the one Yume installs. whisper.cpp's fallback
when a pass looks stuck (`temperature_inc` 0.2) left talks as they were and took songs from 15.7 to 14.9 through one
Chinese song. Adopted.

The first region after a start takes 3 s instead of 1 s while Vulkan builds its shaders, so the server warms it up.

## Translators

`tests/gold/mt.py`, on the lines a viewer gets from Whisper, against human subtitles: 12 talks into English,
4 into French, plus 15 songs for faults only. chrF is a median per clip. Names are those a human reference
capitalises inside a sentence. VRAM is the llama-server's alone, on an RTX 3060.

| Model and route | chrF EN | chrF FR | Names EN | Names FR | s per 10 lines | VRAM |
|---|---|---|---|---|---|---|
| Qwen2.5-7B Q3_K_M, JSON, 10 lines | 56.3 | 58.7 | 107/144 | 20/38 | 2.6 | 4.3 GB |
| **Hy-MT2-7B Q4_K_M, line by line** | **57.4** | **60.1** | 105/144 | **25/38** | 3.1 | 5.6 GB |
| Hy-MT2-7B, its delimiter template, 10 lines | 56.5 | 62.2 | 107/144 | 23/38 | 2.8 | 5.6 GB |
| Hy-MT2-7B, Yume's JSON route, 10 lines | 57.0 | 59.7 | 101/144 | 25/38 | 2.8 | 5.6 GB |
| **Hy-MT2-1.8B Q4_K_M, line by line** | **56.9** | **60.9** | 101/144 | 22/38 | **1.2** | **1.9 GB** |
| LFM3-1.7B Q4_K_M, JSON, thinking off | 54.1 | 49.4 | 99/144 | 20/38 | 1.1 | 1.7 GB |

chrF barely separates them, so lines were read blind, under letters, with the key opened afterwards. In 70 lines
Qwen had about 12 serious errors ("raise your hand" as "hold hands", watermelon as peach, a tsar as an emperor),
Hy-MT2-1.8B about 11, Hy-MT2-7B about 6. Five of those 6 came from the batch route, which moved text into a
neighbouring line's slot. Line by line fixed every one checked, at the same speed.

Hy-MT2-7B is the recommendation, Hy-MT2-1.8B the one for small cards. No thinking tokens from either. Both run on
llama.cpp b11407. Arabic romanization by the LLM stayed usable on 7B and got worse on 1.8B. Custom prompts keep the
JSON route. French rests on 4 clips, and the blind reading is one reader's.

### Translations one line early (December 2026)

In a real talk (3Nu7vjkXJwY, 547-555 s) Qwen2.5 put three translations on the wrong line. One sentence was cut over
two lines; the model joined the halves in one slot of the list, moved the next line up and made up the last. The
schema fixes how many strings there are, not which line each is for. chrF joins the lines of a clip and cannot see it,
so `mt.py score` now counts **slips**: lines that fit a neighbour's translation better than their own, held against
Hy-MT2-7B, which gets one line per request.

Tried on Qwen2.5-7B Q3_K_M: a rule in the prompt ("a line can be only part of a sentence..."), one JSON field per line
named by its number, both, and copying each source line before its translation. On 14 batches prone to slip, 3 times
each: 35 slips before, 14 with the rule, 16 with numbers, 10 with both (every one read was a false alarm), 12 with
copying, at twice the time. Both together went on to the whole set:

| Qwen2.5-7B Q3_K_M | chrF EN, each run | Names EN | Slips EN (891 lines) | s per 10 lines |
|---|---|---|---|---|
| A list (3 runs, one from November) | 56.3, 56.4, 56.1 | 107, 103, 101 | 10, 18, 12 | 2.6-2.9 |
| **Numbered fields and the rule (4 runs)** | 57.0, 56.8, 56.4, 57.1 | 103, 103, 104, 102 | **4, 5, 5, 6** | 3.2-3.4 |

French did not gain: 58.7 and 58.6 against 59.4 and 59.7, and over five more runs of its 4 talks 59.3 against 59.5,
with 0 slips against 1, more literal when read. So only English with the built-in prompt changed; the requests for other
targets, custom prompts and Hy-MT2 are byte for byte what they were. With the final code French scored 59.3 and 59.1.
The batch from the talk, 20 times: 4 right before, 20 after. The other general models were not measured.

### Hy-MT3 (December 2026)

Tencent's successor, Apache-2.0 like Hy-MT2, with the same prompt template and the same recommended sampling, so
Yume's dedicated route takes it unchanged (the model name matches `hy-?mt`). Same clips, same route, llama.cpp b11407:

| Model, line by line | chrF EN | chrF FR | Names EN | Names FR | s per 10 lines | File |
|---|---|---|---|---|---|---|
| Hy-MT2-7B Q4_K_M | 57.4 | 60.1 | 105/144 | 25/38 | 3.1 | 4.6 GB |
| Hy-MT3-7B Q4_K_M | **59.3** | **61.3** | 107/144 | 25/38 | 3.1 | 5.1 GB |
| Hy-MT2-1.8B Q4_K_M | **56.9** | **60.9** | 101/144 | 22/38 | 1.2 | 1.1 GB |
| Hy-MT3-1.8B Q4_K_M | 55.2 | 58.8 | 106/144 | 25/38 | 1.2 | 1.3 GB |

A blind reading of the two 7B models, 82 lines that differed, letters shuffled per line and the key opened
afterwards: Hy-MT3 about 5 serious errors and 1 minor, Hy-MT2 about 4 and 3. Hy-MT3 added a name the line does
not hold ("Tsarevich Dmitry, the younger son of Ivan the Terrible"), fused "the late tsar, Fyodor Nikitich
Romanov" into one person, dropped one of two names in a list and gave "Read you."; Hy-MT2 invented a speaker's
plan, added "continuous troubles" to a cut-off line and turned a verse around. A tie within one reader's noise. VRAM was not separable from the desktop's own share
that day; the files are 10-20 % larger.

Not adopted as the default: chrF moves by less than the spread between clips, the reading is even, and the 1.8B is
worse on chrF. Hy-MT3-7B is a fair choice for anyone who has it (profiles `hy3_7prod`, `hy3_18prod`).
