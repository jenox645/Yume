"""Subtitle translation and LLM romanization through an OpenAI-compatible server.

Runs inside the Whisper server (it used to run in the extension's service
worker). Batches use structured output — a JSON schema with exactly N strings —
so the model cannot drop, merge or renumber lines. The old free-text "[N] line"
format needed marker regexes, a positional fallback and three stacked retry
layers to survive weak models; that format is still the last-resort fallback
for backends that reject response_format.

Every supported backend speaks /v1/chat/completions: llama.cpp (llama-cpp-python
or llama-server), Ollama (>= 0.5 for json_schema), LM Studio, text-generation-webui.
"""

import difflib
import json
import re
import threading
import time
import urllib.error
import urllib.request

import _online
from _romanize import _latin_only

LANG_NAMES = {
    "ja": "Japanese",
    "zh": "Chinese",
    "ko": "Korean",
    "en": "English",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "pt": "Portuguese",
    "ru": "Russian",
    "it": "Italian",
    "ar": "Arabic",
}
CJK_LANGS = {"Chinese", "Japanese", "Korean"}
# One example line per LLM-romanized language, to anchor the style
_ROMA_EXAMPLES = {
    "ar": "كيفك انت بتذكر آخر مرة → kifak enta btetzakar akher marra",
    "ja": "君の名前を呼んだ → kimi no namae wo yonda",
    "zh": "我想你 → wǒ xiǎng nǐ",
}

# Kana, CJK ideographs (+ext A, compatibility), half-width katakana
_CJK_RE = re.compile("[぀-ヿ㐀-鿿豈-﫿ｦ-ﾟ]")
_CJK_RUN_RE = re.compile(_CJK_RE.pattern + "+")

_MARKER_ONLY_RE = re.compile(r"^(?:\[?\d+[\].)]+\s*)+$")
_MARKER_PREFIX_RE = re.compile(r"^(?:\s*\[?\d+[\].)]+\s*)+")
# "[1] …", "1. …", "1) …", "1: …", "**1.** …" (not "3:30 …", a time)
_NUMBERED_RE = re.compile(r"^\**\[?(\d+)(?:[\].)]|:(?=\s))\**\s*(.+)$")
# The reasoning a thinking model (Qwen3, DeepSeek-R1) writes before its answer
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
# Quotes a model wraps a translation in: (opening, closing)
_QUOTES = (('"', '"'), ("“", "”"), ("「", "」"), ("『", "』"), ("'", "'"))

BATCH_SIZE = 10
# Translation models with prompts of their own: one user message, no system prompt. Line by
# line, the neighbours as background: sent ten at a time they moved text between lines, and a
# subtitle then says what the next one should (measured: tests/gold/RESULTS.md).
_DEDICATED_RE = re.compile(r"hy-?mt", re.IGNORECASE)
_DEDICATED_SAMPLING = {"temperature": 0.7, "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05}
TIMEOUT_S = 120  # consumer GPUs can take >60 s before the first token of a batch
_BUSY = ("HTTP 429", "HTTP 503")


class TranslationError(Exception):
    """`wait`: seconds until the translator is worth asking again, when it is away or refuses
    everything (the lines are not at fault). `notice`: what the viewer is told meanwhile."""

    def __init__(self, message, wait=None, notice=""):
        super().__init__(message)
        self.wait = wait
        self.notice = notice


def src_name(lang):
    return "the original language" if not lang or lang == "auto" else LANG_NAMES.get(lang, lang)


def contains_cjk(s):
    return bool(s) and bool(_CJK_RE.search(s))


def strip_cjk(s):
    return re.sub(r"\s{2,}", " ", _CJK_RUN_RE.sub("", s)).strip()


def forbidden_scripts(src_lang, tgt):
    """Scripts the model must not output. A CJK target gets no CJK ban (kanji and
    hanzi are shared), and the target's own script is never banned."""
    src = None if not src_lang or src_lang == "auto" else LANG_NAMES.get(src_lang)
    tgt_cjk = tgt in CJK_LANGS
    names = [] if tgt_cjk else ["Chinese", "Japanese"]
    if src and src not in names and not (tgt_cjk and src in CJK_LANGS):
        names.insert(0, src)
    return [n for n in names if n != tgt]


def clean_translation(text):
    """Strip echoes weak models add around a translation."""
    c = (text or "").strip()
    if len(c) > 2000:
        return c
    c = _MARKER_PREFIX_RE.sub("", c).strip()
    c = re.sub(r"^.{1,40}\s+translates?\s+to\s+", "", c, flags=re.I)
    c = re.sub(r"^translation:\s*", "", c, flags=re.I)
    c = re.sub(r"^line\s*\d+:\s*", "", c, flags=re.I)
    c = re.sub(r"^(Romanization|Romaji|English)\s*[:：]\s*", "", c, flags=re.I)
    return _unquote(c.strip())


def _unquote(c):
    """Quotes around the whole translation ("Hello" → Hello), or a lone one at
    an end. An apostrophe that belongs to the words stays: 'Cause, dreamin',
    and so does a quote inside the line: 「君の名は」という映画."""
    for o, e in _QUOTES:
        inner = _inside_quotes(c, o, e)
        if inner is not None:
            return _unquote(inner.strip())
    return c


def _inside_quotes(c, o, e):
    """c without the quotes (o, e) around it, or None if they are not around it."""
    marks = sum(c.count(q) for q in {o, e})
    if marks == 2 and c[0] == o and c[-1] == e:
        return c[1:-1]
    if marks == 1 and o != "'" and (c[:1] in (o, e) or c[-1:] in (o, e)):
        return c.strip(o + e)
    return None


def _unshout(translation, source):
    """Sentence-case an ALL-CAPS translation of a line that was not itself
    written in capitals (models copy the casing of all-caps context lines)."""
    letters = [c for c in translation if c.isalpha() and c.isascii()]
    if len(letters) < 4 or translation != translation.upper() or _in_latin_capitals(source):
        return translation
    low = translation.lower()
    return low[:1].upper() + low[1:]


def _in_latin_capitals(text):
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and all(c.isascii() and c.isupper() for c in letters)


# A reading the model copied into its answer (never seen in tests, but cheap)
_READING_RE = re.compile(r"\s*\(reading:[^)]*\)", re.IGNORECASE)


def _is_reading(translation, reading, text=""):
    """The model gave back the line's romanization instead of translating it
    ("Iradachi wo arawa ni shita" for 苛立ちをあらわにした). A line that is mostly
    English already ("所以, jailbreaks talk about topics") rightly looks like its reading."""
    if not translation or not reading:
        return False
    letters = [c for c in text if c.isalpha()]
    if letters and sum(c.isascii() for c in letters) * 2 >= len(letters):
        return False
    a, b = (re.sub(r"[\W_]+", "", x.lower()) for x in (translation, reading))
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() > 0.7


def _has_words(text):
    return any(c.isalnum() for c in text)


def _is_english(tgt):
    return (tgt or "").strip().lower() in ("english", "en")


def _drop_copied(texts, out):
    """'' (= retry alone) for a translation the model gave to different lines.

    A sentence spread over several lines came back as the whole sentence on
    each of them ("These men, who were arrested as part of Strikeforce Pearl…"
    on three lines). The same line repeated, like a chorus, may share one."""
    sources = {}
    for text, tr in zip(texts, out):
        if tr:
            sources.setdefault(tr.strip().lower(), set()).add(re.sub(r"[\W_]+", "", text.lower()))
    return [("" if tr and len(sources[tr.strip().lower()]) > 1 else tr) for tr in out]


_JSON_REPLY_RE = re.compile(r'^\s*(?:```\w*\s*)?[{\[]\s*["{\[]')
_JSON_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"\s*(?=[,\]}]|$)')
_ESCAPE_RE = re.compile(r"\\(.)", re.DOTALL)


def _json_string(s):
    """A JSON string as a model wrote it: an escape JSON does not have ("it\\'s")
    stands for the character itself, and a raw newline is allowed."""
    valid = _ESCAPE_RE.sub(lambda m: m.group(0) if m.group(1) in '"\\/bfnrtu' else m.group(1), s)
    try:
        return json.loads(f'"{valid}"', strict=False)
    except json.JSONDecodeError:  # a \u escape cut short
        return valid


def _json_like_list(raw, key, n):
    """The strings of a reply that looks like JSON but may not parse (no closing
    brace, cut off), or None if it does not look like JSON. The subtitles showed
    `{"translations": ["[1] It targeted...` line by line."""
    if not _JSON_REPLY_RE.match(raw):
        return None
    try:
        return parse_json_list(raw, key, n)
    except (ValueError, json.JSONDecodeError):
        pass
    found = [_json_string(m) for m in _JSON_STRING_RE.findall(raw) if m != key]
    return ([clean_translation(x) or None for x in found[:n]] + [None] * n)[:n]


def parse_numbered(raw, n, key="translations"):
    """Parse '[1] text' / '1. text' lines; positional fallback when unnumbered.
    A model told to number its lines can still answer in JSON."""
    raw = _THINK_RE.sub("", raw or "")
    as_json = _json_like_list(raw, key, n)
    if as_json is not None:
        return as_json
    lines = [ln.strip() for ln in raw.splitlines()]
    lines = [ln for ln in lines if ln and not _MARKER_ONLY_RE.match(ln)]
    return _by_number(lines, n) or _by_position(lines, n)


def _by_number(lines, n):
    """The lines that carry a number in 1..n, in its place; None if none does."""
    out = [None] * n
    for ln in lines:
        m = _NUMBERED_RE.match(ln)
        if m:
            idx = int(m.group(1)) - 1
            val = clean_translation(m.group(2))
            if 0 <= idx < n and val:
                out[idx] = val
    return out if any(out) else None


def _by_position(lines, n):
    out = [clean_translation(ln) or None for ln in lines[:n]]
    return out + [None] * (n - len(out))


def parse_json_list(raw, key, n):
    """Parse {"1": …, "2": …} or {"<key>": [...]} — tolerant of code fences, a
    thinking model's <think> block, text after the JSON, another key, a bare list
    and {"text": …} items (what json_object mode gets from small models)."""
    items = _json_list(_THINK_RE.sub("", raw or ""), key, n)
    out = [_item_text(x) for x in items[:n]]
    out += [None] * (n - len(out))
    return [x or None for x in out]


def _by_slot(obj, n):
    """{"1": …, "2": …} as a list, None where a number is missing; None if it has no numbers."""
    slots = [obj.get(str(i + 1)) for i in range(n)]
    return slots if any(s is not None for s in slots) else None


def _json_list(text, key, n):
    """The list in a JSON reply: its numbered fields, the one under `key`, the
    object's only list, or the reply itself."""
    for opener in "{[":
        start = text.find(opener)
        if start < 0:
            continue
        try:
            obj = json.JSONDecoder().raw_decode(text[start:])[0]
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            lists = [v for v in obj.values() if isinstance(v, list)]
            inner = obj.get(key)
            by_slot = _by_slot(inner if isinstance(inner, dict) else obj, n)
            obj = by_slot or (inner if isinstance(inner, list) else lists[0] if len(lists) == 1 else None)
        if isinstance(obj, list):
            return obj
    raise ValueError(f"no '{key}' list in response")


def _item_text(x):
    if isinstance(x, dict):  # {"text": "…"} or {"translation": "…"}
        x = next((v for v in x.values() if isinstance(v, str)), None)
    return clean_translation(str(x)) if x is not None else None


# The key of a reply with one field per line (see Translator._numbered)
NUMBERED = "numbered"


def _response_format(mode, key, n):
    """A list of n strings only fixes how many there are; NUMBERED has one field per
    line, named by its number, so that each answer says which line it is for."""
    if key == NUMBERED:
        fields = {str(i + 1): {"type": "string"} for i in range(n)}
    else:
        fields = {key: {"type": "array", "items": {"type": "string"}, "minItems": n, "maxItems": n}}
    schema = {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}
    if mode == "json_schema":
        return {"type": "json_schema", "json_schema": {"name": key, "strict": True, "schema": schema}}
    return {"type": "json_object", "schema": schema}


def _line_prompt(text, tgt, title, nearby):
    """Hy-MT2's template for background information, its neighbours as background."""
    title = re.sub(r"\s+", " ", title or "").strip()[:120]
    background = "\n".join([f"Video title: {title}"] * bool(title) + nearby)
    prompt = (
        f"Please translate the following text into {tgt}, taking the provided background information "
        f"into consideration. Translate only this text:\n\n[Source Text]\n{text}"
    )
    return f"[Background Information]\n{background}\n\n{prompt}" if background else prompt


def _batch_message(texts, readings, context):
    """What changes per batch (see _translate_lines): the numbered lines and the context before them."""
    lines = "\n".join(
        f"{i + 1}. {t} (reading: {r})" if r and r != t else f"{i + 1}. {t}"
        for i, (t, r) in enumerate(zip(texts, readings))
    )
    message = f"Translate these {len(texts)} lines:\n{lines}"
    if context:
        ctx = " / ".join(f"{a} -> {b}" for a, b in context[-3:])[:400]
        message = f"(Previous lines, for context only — do not translate them: {ctx})\n\n{message}"
    return message


def is_junk_reply(tr, text):
    """Pieces of the JSON format taken for a translation: "{", ":", "%s" for a whole
    sentence. A short line may well become one word, but not no word."""
    return len(text) >= 8 and sum(ch.isalnum() for ch in tr) < 2


def _final_line(tr, retry, leaks):
    """The better of a batch's line and its single-line retry. Neither clean of
    CJK: the leak cut out, the rest is still better than no line."""
    if retry and not (leaks and contains_cjk(retry)):
        return retry
    line = tr or retry
    return strip_cjk(line) if line and leaks else line


_THINKING_BACKENDS = ("llamacpp", "custom")


def _clean_key(api_key):
    return re.sub(r"[\r\n]+", "", (api_key or "").strip())


def auth_headers(api_key):
    """Authorization header for an OpenAI-compatible translation server, when a key is set."""
    key = _clean_key(api_key)
    return {"Authorization": f"Bearer {key}"} if key else {}


def scrub_secret(text, api_key):
    """Strip the configured API key if a server echoed it back in an error body."""
    key = _clean_key(api_key)
    return text.replace(key, "[REDACTED]") if key and text else text


def _http_detail(err):
    try:
        body = err.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    return body or str(getattr(err, "reason", "") or "")


class Translator:
    """One instance per server; the LLM worker is its only caller."""

    def __init__(self, settings):
        # settings: callable returning dict(host, port, backend, model, api_key, prompt, roma_prompt, url)
        self._settings = settings
        self._online = _online.Online()
        self._online_health = (None, 0.0, {})  # (what was asked, when, the answer)
        self._mode = {}  # endpoint (and online model) -> "json_schema" | "json_object" | "plain"
        self._no_thinking = set()  # endpoints that rejected chat_template_kwargs
        self._lock = threading.Lock()

    # ── HTTP ──────────────────────────────────────────────────────────────────

    def _cfg(self):
        s = self._settings()
        if s.get("backend") == "online":
            return s, s.get("url", "")
        return s, f"http://{s['host']}:{s['port']}"  # noqa: S5332 — local LLM backend

    def _send_chat(self, base, body, api_key):
        req = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", **auth_headers(api_key)},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # nosec B310 — configured LLM endpoint
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            if e.code == 400 and "chat_template_kwargs" in body and "chat_template_kwargs" in detail.lower():
                with self._lock:
                    self._no_thinking.add(base)
                without = {k: v for k, v in body.items() if k != "chat_template_kwargs"}
                return self._send_chat(base, without, api_key)
            raise TranslationError(f"HTTP {e.code}: {scrub_secret(detail, api_key)[:300]}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TranslationError(f"translation server unreachable: {scrub_secret(str(e), api_key)}") from e

    def _chat(self, messages, max_tokens, response_format=None, temperature=0.1, sampling=None):
        s, base = self._cfg()
        api_key = s.get("api_key", "")
        if s.get("backend") == "online":
            try:
                return self._online.chat(
                    base, api_key, s.get("model", ""), messages, max_tokens, response_format, temperature
                )
            except _online.OnlineError as e:
                raise TranslationError(str(e), e.wait, e.notice) from None
        body = {"messages": messages, "max_tokens": max_tokens, "temperature": temperature, "stream": False}
        body.update(sampling or {})
        with self._lock:
            disable_thinking = s.get("backend") in _THINKING_BACKENDS and base not in self._no_thinking
        if disable_thinking:  # a thinking model spent every token before it answered: ""
            body["chat_template_kwargs"] = {"enable_thinking": False}
        # llama-cpp-python serves exactly one model; every other backend REQUIRES
        # the model name (Ollama rejects requests without it).
        if s.get("backend") != "llamacpp" and s.get("model"):
            body["model"] = s["model"]
        if response_format:
            body["response_format"] = response_format
        data = self._send_chat(base, body, api_key)
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise TranslationError(f"unexpected response: {scrub_secret(str(data), api_key)[:200]}") from e

    def _check_online(self, s, url):
        """The popup asks every 12 s: the service is asked at most twice a minute."""
        asked = (url, s.get("api_key", ""), s.get("model", ""))
        before, when, answer = self._online_health
        if before != asked or time.monotonic() - when > 30:
            st = _online.check(url, s.get("api_key", ""))
            answer = {"up": st["up"], "models": [s.get("model", "")]}
            if not st["up"]:
                answer.update(error=st["error"], notice=_online.NOTICES.get(st["kind"], ""))
            self._online_health = (asked, time.monotonic(), answer)
        return {**answer, "backend": "online", "address": _online.host_of(url) or "no usable address"}

    def health(self):
        s, base = self._cfg()
        if s.get("backend") == "online":
            return self._check_online(s, base)
        api_key = s.get("api_key", "")
        path = "/api/tags" if s.get("backend") == "ollama" else "/v1/models"
        req = urllib.request.Request(f"{base}{path}", headers=auth_headers(api_key))
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310
                data = json.loads(resp.read())
            if s.get("backend") == "llamacpp" and not isinstance(data.get("models") or data.get("data"), list):
                raise ValueError("another program answers there, not a translation server")
            models = [m.get("name") or m.get("id") for m in (data.get("models") or data.get("data") or [])]
            return {"up": True, "backend": s.get("backend"), "address": base, "models": models}
        except Exception as e:
            return {"up": False, "backend": s.get("backend"), "address": base, "error": scrub_secret(str(e), api_key)}

    def model_id(self):
        """Identity of what produces translations, for cache keys: backend,
        model and — when set — a fingerprint of the custom prompt, so editing
        the prompt does not keep serving lines translated with the old one."""
        s = self._settings()
        ident = f"{s.get('backend')}:{s.get('model') or 'default'}"
        prompt = (s.get("prompt") or "").strip()
        if prompt:
            import hashlib

            ident += ":" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:10]
        return ident

    # ── Structured batch with fallback ────────────────────────────────────────

    def _structured(self, system, user, key, n, max_tokens):
        """Return n items (None = missing). Picks the best output format the
        backend accepts and remembers it per endpoint."""
        s, base = self._cfg()
        online = s.get("backend") == "online"
        if online:
            base = (base, s.get("model"))
        order = ["json_schema", "json_object", "plain"]
        with self._lock:
            known = self._mode.get(base)
        if known:
            order = order[order.index(known) :]
        last_err = None
        # A reply that does not parse (cut off at max_tokens) is this batch's problem:
        # the backend accepted the format, so nothing lower is remembered for it. The
        # first batch after a start used to leave the endpoint on "plain" for good
        garbled = False
        for mode in order:
            try:
                result = self._in_format(mode, system, user, key, n, max_tokens)
                if not garbled:
                    with self._lock:
                        self._mode[base] = mode
                return result
            except TranslationError as e:
                last_err = e
                # Unreachable server: no point trying other formats
                if e.wait or "unreachable" in str(e):
                    raise
                # Each try online is paid for: only a refused request (4xx) is asked for differently
                if online and not str(e).startswith("HTTP 4"):
                    raise
                # Nor when it is only busy (rate limit, model still loading): the format is not at fault
                if str(e).startswith(_BUSY):
                    raise
                # A 5xx from a format that already worked is a transient model
                # failure, not missing format support — don't downgrade for it.
                if mode == known and not str(e).startswith("HTTP 4"):
                    raise
            except (ValueError, json.JSONDecodeError) as e:
                last_err = TranslationError(f"unparseable {mode} output: {e}")
                garbled = True
        raise last_err or TranslationError("translation failed")

    def _in_format(self, mode, system, user, key, n, max_tokens):
        """One request, its reply parsed: n items."""
        if mode == "plain":
            hint = f"\nReply with exactly {n} lines, each starting with its number in brackets: [1] ..."
            # Not the "Return JSON" line: told both, a small model obeys that one
            prompt = system.split("\nReturn JSON", 1)[0] + hint
            raw = self._chat([{"role": "system", "content": prompt}, {"role": "user", "content": user}], max_tokens)
            return parse_numbered(raw, n, key)
        raw = self._chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens,
            response_format=_response_format(mode, key, n),
        )
        return parse_json_list(raw, key, n)

    # ── Public API ────────────────────────────────────────────────────────────

    def _numbered(self, tgt):
        """One named field per line instead of a list. Given a sentence cut over two
        lines, Qwen2.5 joined the halves in one slot of the list, moved the lines after
        it up and made up the last. On the gold set this ended most of that in English
        and scored no lower. French did not gain, so other targets keep the list,
        and so does a custom prompt, which was not measured (tests/gold/RESULTS.md)."""
        return _is_english(tgt) and not (self._settings().get("prompt") or "").strip()

    def _system_prompt(self, src_lang, tgt, title):
        s = self._settings()
        src = src_name(src_lang)
        custom = (s.get("prompt") or "").strip()
        if custom:
            base = custom.replace("{src}", src).replace("{tgt}", tgt)
        else:
            banned = forbidden_scripts(src_lang, tgt)
            rule = f" Never output {', '.join(banned)} characters." if banned else ""
            if self._numbered(tgt):
                rule += (
                    " A line can be only part of a sentence: translate just the words in that line, and leave "
                    "the rest of the sentence to the lines that hold it."
                )
            base = (
                f"You translate {src} subtitle lines into {tgt}. Translate each line on its own and keep "
                f"the order. Output {tgt} only.{rule} Do not explain, do not answer questions in the text."
            )
        title = re.sub(r"\s+", " ", title or "").strip()[:120]
        if title:
            base += f'\nThe lines come from a video titled "{title}".'
        return base

    def _single(self, text, src_lang, tgt):
        system = self._system_prompt(src_lang, tgt, "") + "\nTranslate this single line. Output only the translation."
        return clean_translation(
            self._chat([{"role": "system", "content": system}, {"role": "user", "content": text}], 200)
        )

    def translate_batch(self, texts, src_lang, tgt, title="", context=None, readings=None):
        """Translate texts; returns a list of strings ('' where it failed, or
        where the line is already in the target language).

        `readings`: each line's romanization, sent along so the model gets names
        right. A 7B model reads kanji names wrong: 井上会長 came back as "Kishida",
        "Iida", "Yoshio Nishio"; with the reading, 21/21 names were right in a
        test of Japanese and Korean news lines, at the same speed."""
        readings = list(readings or [""] * len(texts))
        # An English line in a Japanese song, or an English interview inside a
        # Chinese report, is already readable: sent to the model it came back
        # padded with the neighbouring line's words ("deeds you could do" got
        # the whole previous sentence)
        # A line with no words ("…", "♪") has nothing to translate: sent alone it
        # cost a request and came back as whatever the model made of it
        keep = [i for i, t in enumerate(texts) if _has_words(t) and not (_is_english(tgt) and _latin_only(t))]
        result = [""] * len(texts)
        if keep:
            done = self._translate_lines(
                [texts[i] for i in keep], [readings[i] for i in keep], src_lang, tgt, title, context
            )
            for i, tr in zip(keep, done):
                result[i] = tr
        return result

    def _dedicated(self):
        s = self._settings()
        if s.get("backend") == "online":  # the sampling those models want is llama.cpp's
            return False
        return bool(_DEDICATED_RE.search(s.get("model") or "")) and not (s.get("prompt") or "").strip()

    def _line_by_line(self, texts, src_lang, tgt, title, context):
        """Each line alone: a line cannot slide into its neighbour's slot."""
        lines = [a for a, _ in (context or [])[-2:]] + texts
        first = len(lines) - len(texts)
        out = []
        for i, text in enumerate(texts, first):
            nearby = lines[max(0, i - 2) : i] + lines[i + 1 : i + 3]
            message = [{"role": "user", "content": _line_prompt(text, tgt, title, nearby)}]
            reply = self._chat(message, 40 + len(text) * 3, sampling=_DEDICATED_SAMPLING)
            out.append(self._checked(text, clean_translation(reply), "", src_lang, tgt))
        return out

    def _translate_lines(self, texts, readings, src_lang, tgt, title, context):
        if self._dedicated():
            return self._line_by_line(texts, src_lang, tgt, title, context)
        n = len(texts)
        # The system prompt stays identical for a whole video, so llama.cpp reuses
        # its cached prefix (an uncached prompt costs ~9 s on a CPU-only build);
        # everything that changes per batch (context, line count) goes last
        system = self._system_prompt(src_lang, tgt, title)
        if self._numbered(tgt):
            key = NUMBERED
            reply = '{"1": "...", "2": "..."}: the number of each input line, with the translation of that line.'
        else:
            key, reply = "translations", '{"translations": [...]} with one string per numbered input line, in order.'
        system += f"\nReturn JSON {reply}"
        # What a translation can need, not more: a model stuck repeating itself ran to
        # 2500 tokens, over 60 s with the one worker every other line waits for
        max_tokens = 60 + int(sum(len(t) for t in texts) * 1.5) + 15 * n
        out = self._structured(system, _batch_message(texts, readings, context), key, n, max_tokens)
        out = [_READING_RE.sub("", tr).strip() if tr else tr for tr in out]
        # A copied reading is no translation: retried alone, without the reading,
        # and never fed back as context (it snowballed: batch after batch of romaji)
        out = _drop_copied(texts, ["" if _is_reading(tr, r, t) else tr for tr, r, t in zip(out, readings, texts)])
        return [self._checked(text, tr, reading, src_lang, tgt) for text, tr, reading in zip(texts, out, readings)]

    def _checked(self, text, tr, reading, src_lang, tgt):
        """One single-line retry for anything missing or leaking CJK into a
        non-CJK target (a 7B model writes "smile in拉斯媒体" for katakana names)."""
        leaks = tgt not in CJK_LANGS
        if tr and is_junk_reply(tr, text):
            tr = ""
        if tr and not (leaks and contains_cjk(tr)):
            return _unshout(tr, text)
        line = _final_line(tr, self._retried(text, reading, src_lang, tgt), leaks)
        return _unshout(line, text) if line else ""

    def _retried(self, text, reading, src_lang, tgt):
        try:
            retry = self._single(text, src_lang, tgt)
        except TranslationError as e:
            if e.wait:  # an online rate limit: the batch waits, the line is not given up
                raise
            return ""
        return "" if _is_reading(retry, reading, text) else retry

    def romanize_batch(self, texts, lang):
        """LLM transliteration (used for Arabic, and for JA/ZH when the
        deterministic libraries are not installed)."""
        n = len(texts)
        if n == 0:
            return []
        s = self._settings()
        name = LANG_NAMES.get(lang, lang)
        custom = (s.get("roma_prompt") or "").strip()
        if custom:
            system = custom.replace("{src}", name).replace("{sys}", "romanization")
        else:
            # A style to hold to: without one, a small model switched between
            # batches ("kayfak ant" / "Kifka qala 'am b-qoole")
            system = (
                f"You transliterate {name} text into Latin letters. Do NOT translate. "
                f"Write how each line is pronounced, nothing else. Use a simple, readable "
                f"romanization like song-lyric sites: lowercase, one Latin word per original word, "
                f"no hyphens inside words."
            )
            if lang in _ROMA_EXAMPLES:
                system += f" Example: {_ROMA_EXAMPLES[lang]}"
        system += f'\nReturn JSON {{"romanizations": [...]}} with exactly {n} strings, one per numbered input line.'
        user = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
        out = self._structured(system, user, "romanizations", n, min(3000, 120 + sum(len(t) for t in texts) * 4))
        return [x or "" for x in out]
