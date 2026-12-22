"""Translation through an online service (OpenAI-compatible, https only), with the user's own key.

Off by default. What leaves the PC: subtitle lines, their romanization and the video's title.
The standard library only, and no other module of the server: the CLI loads this file too
(yume/online.py), so the rules for where the key may go exist once.

Every service takes slightly different parameters. Nothing here depends on a list of models:
a request that is refused for one of the optional parameters is sent again without it, and
what worked is remembered per model.
"""

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_S = 90
MAX_REPLY_BYTES = 8 * 1024 * 1024
# A model that thinks counts its thinking against max_tokens
THINKING_ROOM = 4000

_SHOWN = "showing the original text only"
_WHERE = "Check Settings → Translation settings in Yume."
NOTICES = {
    "address": f"The online translator's address is not usable — {_SHOWN}. {_WHERE}",
    "key": f"The online translator refused the API key — {_SHOWN}. {_WHERE}",
    "credit": f"The online translator has no credit left for this key — {_SHOWN}.",
    "model": f"The online translator does not have the chosen model — {_SHOWN}. {_WHERE}",
    "limit": "The online translator's rate limit is reached — the translation goes on as soon as it answers again.",
    "away": f"The online translator cannot be reached — {_SHOWN} until it answers again.",
}


class OnlineError(Exception):
    """`kind` is a key of NOTICES when the service as a whole does not answer (the lines
    are not at fault and wait `wait` seconds), else ""."""

    def __init__(self, message, kind="", wait=None, detail=""):
        super().__init__(message)
        self.detail = detail  # all the service said, when it refused a request
        self.kind = kind
        self.wait = wait if wait is not None or not kind else 30

    @property
    def notice(self):
        return NOTICES.get(self.kind, "")


# ── Where the key may go ──────────────────────────────────────────────────────


def clean_url(url):
    """The service's base address, without a slash at the end. ValueError says what is wrong."""
    text = str(url or "").strip().rstrip("/")
    if not text:
        raise ValueError("no address is set")
    try:
        parts = urllib.parse.urlsplit(text)
        host, _port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("this is not a web address") from None
    if parts.scheme.lower() != "https":
        raise ValueError("the address must start with https://, or the key would travel unprotected")
    if not host or re.search(r"[^\x21-\x7e]|\\", text):
        raise ValueError("this is not a web address")
    if parts.username is not None or parts.password is not None:
        raise ValueError("the address must not contain a user name or a password")
    if parts.query or parts.fragment:
        raise ValueError("the address must not contain ? or #")
    path = parts.path.rstrip("/").removesuffix("/chat/completions")  # pasted from a service's docs
    return f"https://{parts.netloc.lower()}{path}"


def host_of(url):
    """Who gets the text: the address without its path ("" when it is not usable)."""
    try:
        return urllib.parse.urlsplit(clean_url(url)).netloc
    except ValueError:
        return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib sends the Authorization header along to wherever a redirect points."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _open(request, timeout):
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def _clean_key(key):
    return "".join(c for c in str(key or "") if "!" <= c <= "~")  # a header takes ASCII only


def _headers(url, key):
    headers = {"Content-Type": "application/json", "User-Agent": "Yume"}  # Python's own name gets blocked
    key = _clean_key(key)
    if key:
        headers["Authorization"] = f"Bearer {key}"
        if host_of(url) == "api.anthropic.com":  # its /models is not part of the OpenAI-compatible layer
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    return headers


def _scrub(text, key):
    key = _clean_key(key)
    return text.replace(key, "[REDACTED]") if key else text


# ── One request ───────────────────────────────────────────────────────────────

_BAD_KEY_RE = re.compile(r"api[ _-]?key|unauthori[sz]ed|authentication", re.I)
_NO_MODEL_RE = re.compile(
    r"invalid model|unknown model|not a valid model|model.{0,80}(not exist|not found)|not_found.{0,80}model",
    re.I | re.S,
)
# Not "billing": Gemini says "check your plan and billing details" at its free rate limit
_NO_CREDIT_RE = re.compile(r"insufficient|credit|balance", re.I)
_MODERATED_RE = re.compile(r"moderat|flagged|content.?policy", re.I)


def _refusal(code, detail, retry_after=""):
    """What an HTTP error means: (kind, seconds to wait), kind "" when this request is at fault."""
    if 300 <= code < 400:
        return "address", 30
    if code == 402:
        return "credit", 30
    if code in (401, 403):
        return ("", None) if _MODERATED_RE.search(detail) else ("key", 30)
    if code in (400, 404) and _NO_MODEL_RE.search(detail):
        return "model", 30
    if code == 404:
        return "address", 30
    if code == 400 and _BAD_KEY_RE.search(detail):  # Gemini: "API key not valid"
        return "key", 30
    if code == 400 and re.search(r"credit balance|insufficient balance", detail, re.I):  # Claude
        return "credit", 30
    if code == 429:
        if _NO_CREDIT_RE.search(detail):
            return "credit", 30
        return "limit", min(120, max(5, int(retry_after))) if retry_after.isdigit() else 15
    if code in (502, 503, 504, 529):
        return "away", 15
    return "", None


def _request(url, key, path, body=None, timeout=TIMEOUT_S):
    """One https request to the service, its JSON reply. OnlineError otherwise, never with the key in it."""
    try:
        base = clean_url(url)
    except ValueError as e:
        raise OnlineError(f"online translator: {e}", "address") from None
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(base + path, data=data, headers=_headers(base, key))
    try:
        with _open(request, timeout) as resp:
            raw = resp.read(MAX_REPLY_BYTES)
    except urllib.error.HTTPError as e:
        raise _http_error(e, key) from None
    except (OSError, http.client.HTTPException) as e:  # URLError and TimeoutError are OSErrors
        raise OnlineError(f"online translator unreachable: {_scrub(str(e), key)}", "away") from None
    try:
        return json.loads(raw)
    except ValueError:
        raise OnlineError("online translator: the reply is not JSON — is the address right?", "address") from None


def _http_error(e, key):
    try:
        detail = e.read(MAX_REPLY_BYTES).decode("utf-8", "replace")
    except Exception:
        detail = ""
    kind, wait = _refusal(e.code, detail, str((e.headers or {}).get("Retry-After") or ""))
    text = re.sub(r"\s+", " ", _scrub(detail or str(e.reason or ""), key))
    return OnlineError(f"HTTP {e.code}: {text[:300]}", kind, wait, detail)


# ── A chat request that adapts ────────────────────────────────────────────────


def _less_thinking(host):
    """How to ask for no (or little) thinking, first choice first: subtitles have to be quick.
    None at the end: the service's own default."""
    if host == "openrouter.ai":
        return [{"reasoning": {"effort": e}} for e in ("none", "minimal", "low")] + [None]
    if host in ("api.deepseek.com", "api.anthropic.com"):
        return [{"thinking": {"type": "disabled"}}, None]
    return [{"reasoning_effort": e} for e in ("none", "minimal", "low")] + [None]


# What a request starts with. `thinking` is a position in _less_thinking()
_START = {"tokens": "max_tokens", "temperature": True, "room": True, "counts": True, "thinking": 0}


def _adapted(how, detail, steps):
    """`how` changed for what a 400 complains about, or None when nothing is left to give up."""
    text = detail.lower()
    if how["tokens"] == "max_tokens" and "max_completion_tokens" in text:
        return {**how, "tokens": "max_completion_tokens"}
    if how["room"] and re.search(r"max_(completion_)?tokens", text):  # more than this model may write
        return {**how, "room": False}
    if how["temperature"] and "temperature" in text:
        return {**how, "temperature": False}
    if how["counts"] and re.search(r"minitems|maxitems", text):
        return {**how, "counts": False}
    if how["thinking"] < steps - 1 and re.search(r"reasoning|thinking|effort", text):
        return {**how, "thinking": how["thinking"] + 1}
    if re.search(r"response_format|json_schema|json_object", text):  # the caller has other formats to try
        return None
    # "Request contains an invalid argument": it does not say which, so all of them go
    plain = {**how, "temperature": False, "counts": False, "thinking": steps - 1}
    return plain if plain != how else None


def _without_counts(schema):
    """The schema without minItems/maxItems, which some services do not take."""
    if isinstance(schema, dict):
        return {k: _without_counts(v) for k, v in schema.items() if k not in ("minItems", "maxItems")}
    return [_without_counts(x) for x in schema] if isinstance(schema, list) else schema


def _format(response_format, counts):
    if response_format.get("type") == "json_object":
        return {"type": "json_object"}  # the schema next to it is llama.cpp's own
    return response_format if counts else _without_counts(response_format)


class Online:
    """Chat requests to online services. Remembers per service and model what they accept."""

    def __init__(self):
        self._how = {}  # (address, model) -> like _START

    def chat(self, url, key, model, messages, max_tokens, response_format=None, temperature=0.1):
        """The reply's text."""
        if not model:
            raise OnlineError("online translator: no model is chosen", "model")
        steps = _less_thinking(host_of(url))
        how = self._how.get((url, model), _START)
        while True:
            body = {"model": model, "messages": messages, "stream": False}
            body[how["tokens"]] = max_tokens + (THINKING_ROOM if how["room"] else 0)
            if how["temperature"]:
                body["temperature"] = temperature
            body.update(steps[how["thinking"]] or {})
            if response_format:
                body["response_format"] = _format(response_format, how["counts"])
            try:
                reply = _request(url, key, "/chat/completions", body)
            except OnlineError as e:
                how = (
                    None if e.kind or not re.match(r"HTTP 4(00|22)\b", str(e)) else _adapted(how, e.detail, len(steps))
                )
                if how is None:
                    raise
                continue
            self._how[(url, model)] = how  # only what worked: another reply format may be the one refused
            return _content(reply, key)


def _content(reply, key):
    try:
        return reply["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        raise OnlineError(f"unexpected response: {_scrub(str(reply), key)[:200]}") from None


def check(url, key, timeout=6):
    """Does the service answer, and does it take the key? {"up", "models", "error"}.
    A service without a model list is up as long as it answers."""
    try:
        data = _request(url, key, "/models", timeout=timeout)
    except OnlineError as e:
        if re.match(r"HTTP 40[45]\b", str(e)):
            return {"up": True, "models": [], "error": ""}
        return {"up": False, "models": [], "error": str(e), "kind": e.kind}
    items = data.get("data") if isinstance(data, dict) else data
    # Gemini lists "models/gemini-…" and takes the name without it
    names = [str(m["id"]).removeprefix("models/") for m in items or [] if isinstance(m, dict) and m.get("id")]
    return {"up": True, "models": names, "error": ""}
