"""Translation by an online service: where the key may go, what each service accepts, the
way back to the local translator, and the whole path against a stand-in https service."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "server"))

import _api  # noqa: E402
import _jobs  # noqa: E402
import _online  # noqa: E402
import _settings  # noqa: E402
import _state  # noqa: E402
import _translate  # noqa: E402
import config  # noqa: E402
from pipeline_fakes import PARAMS, _llm_job, _run, pipeline_env  # noqa: E402
from yume import constants, health, launch, network, ports, status  # noqa: E402
from yume.menus import online as menu  # noqa: E402
from yume.menus import translation as tr_menu  # noqa: E402

KEY = "sk-test-0123456789"
URL = "https://api.example.com/v1"
ASK = [{"role": "user", "content": "hi"}]
pipeline = pytest.fixture(pipeline_env)


# ── Where the key may go ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "url"),
    [
        (" https://api.example.com/v1/ ", URL),
        ("https://API.example.com/v1/chat/completions", URL),
        ("https://localhost:8443", "https://localhost:8443"),
    ],
)
def test_an_address_is_cleaned(typed, url):
    assert _online.clean_url(typed) == url


@pytest.mark.parametrize(
    "typed",
    [
        "", None, "api.example.com", "http://api.example.com/v1", "ftp://api.example.com", "https://",
        "https://user:pw@api.example.com/v1", "https://api.example.com/v1?key=1", "https://api.example.com/#x",
        "https://api.example.com\\@evil.com/v1", "https://api.exa mple.com", "https://api.example.com:port/",
        "https://[bad", "file:///etc/passwd", "https://аpi.example.com/v1",
    ],
)  # fmt: skip
def test_an_address_the_key_must_not_go_to_is_refused_before_any_request(typed):
    with pytest.raises(ValueError):
        _online.clean_url(typed)
    with patch.object(_online, "_open", side_effect=AssertionError("sent")), pytest.raises(_online.OnlineError) as e:
        _online.Online().chat(typed, KEY, "m", ASK, 10)
    assert e.value.kind == "address" and e.value.wait
    assert _online.host_of(typed) == ""


def test_the_key_goes_in_the_header_as_plain_ascii():
    headers = _online._headers(URL, f" {KEY}\r\nX-Evil: 1… ")
    assert headers["Authorization"] == f"Bearer {KEY}X-Evil:1"
    assert headers["User-Agent"] == "Yume" and "x-api-key" not in headers
    assert "Authorization" not in _online._headers(URL, "")
    assert _online._headers("https://api.anthropic.com/v1", KEY)["x-api-key"] == KEY


# ── What a service answers ────────────────────────────────────────────────────


class Service:
    """Stands in for _online._open: `rules(body)` returns (status, reply) for each request."""

    def __init__(self, rules):
        self.rules, self.bodies = rules, []

    def __call__(self, request, timeout):
        body = json.loads(request.data) if request.data else None
        self.bodies.append(body)
        code, reply, *headers = self.rules(body)
        data = reply.encode() if isinstance(reply, str) else json.dumps(reply).encode()
        if code != 200:
            raise urllib.error.HTTPError(request.full_url, code, "err", headers[0] if headers else {}, io.BytesIO(data))
        resp = types.SimpleNamespace(read=lambda _n=None: data)
        return contextlib.nullcontext(resp)


def said(text):
    return 200, {"choices": [{"message": {"content": text}}]}


def refused(text, code=400):
    return code, {"error": {"message": text}}


def service(rules):
    s = Service(rules)
    return s, patch.object(_online, "_open", s)


def test_it_learns_what_a_model_accepts_and_remembers_it():
    def openai_like(body):
        if "max_tokens" in body:
            return refused("Unsupported parameter: 'max_tokens' is not supported. Use 'max_completion_tokens' instead.")
        if "temperature" in body:
            return refused("Unsupported value: 'temperature' does not support 0.1 with this model.")
        if body.get("reasoning_effort") == "none":
            return refused("Unsupported value: 'reasoning_effort' does not support 'none' with this model.")
        return said("ok")

    s, patched = service(openai_like)
    with patched:
        client = _online.Online()
        assert client.chat(URL, KEY, "m", ASK, 100) == "ok"
        assert len(s.bodies) == 4
        assert client.chat(URL, KEY, "m", ASK, 100) == "ok"
        assert len(s.bodies) == 5  # remembered
        assert s.bodies[-1] == {
            "model": "m", "messages": ASK, "stream": False, "max_completion_tokens": 4100, "reasoning_effort": "minimal",
        }  # fmt: skip
        client.chat(URL, KEY, "other", ASK, 100)
        assert "max_tokens" in s.bodies[5]  # another model starts afresh


@pytest.mark.parametrize(
    ("url", "first"),
    [
        ("https://openrouter.ai/api/v1", {"reasoning": {"effort": "none"}}),
        ("https://api.deepseek.com", {"thinking": {"type": "disabled"}}),
        ("https://api.anthropic.com/v1", {"thinking": {"type": "disabled"}}),
        (URL, {"reasoning_effort": "none"}),
    ],
)
def test_thinking_is_asked_to_stay_off_and_left_alone_where_it_cannot(url, first):
    def rules(body):
        extra = {k: v for k, v in body.items() if k in ("reasoning", "thinking", "reasoning_effort")}
        return refused("thinking cannot be turned off") if extra else said("ok")

    s, patched = service(rules)
    with patched:
        assert _online.Online().chat(url, KEY, "m", ASK, 10) == "ok"
    assert first.items() <= s.bodies[0].items()
    assert not {"reasoning", "thinking", "reasoning_effort"} & set(s.bodies[-1])


def test_a_refusal_that_names_nothing_drops_every_optional_parameter():
    s, patched = service(
        lambda b: refused("Request contains an invalid argument.") if "temperature" in b else said("ok")
    )
    with patched:
        assert _online.Online().chat(URL, KEY, "m", ASK, 10) == "ok"
    assert len(s.bodies) == 2


def test_a_refusal_that_never_ends_ends():
    for text in ("temperature reasoning max_tokens minItems", "no", "response_format is not supported"):
        s, patched = service(lambda _b, text=text: refused(text))
        with patched, pytest.raises(_online.OnlineError) as e:
            _online.Online().chat(URL, KEY, "m", ASK, 10)
        assert e.value.kind == "" and len(s.bodies) < 10


def test_schema_counts_are_dropped_where_a_service_does_not_take_them():
    fmt = _translate._response_format("json_schema", "translations", 3)

    def claude_like(body):
        text = json.dumps(body["response_format"])
        return (
            refused("output_config.format.schema: property 'maxItems' is not supported")
            if "Items" in text
            else said("ok")
        )

    s, patched = service(claude_like)
    with patched:
        _online.Online().chat(URL, KEY, "m", ASK, 10, fmt)
    assert s.bodies[-1]["response_format"]["json_schema"]["strict"] is True
    assert "minItems" in json.dumps(fmt)  # the caller's own is untouched


@pytest.mark.parametrize(
    ("code", "text", "kind"),
    [
        (401, "Incorrect API key provided", "key"),
        (403, "Forbidden", "key"),
        (400, "API key not valid. Please pass a valid API key.", "key"),
        (402, "Insufficient Balance", "credit"),
        (429, "insufficient_quota", "credit"),
        (400, "Your credit balance is too low to access the API", "credit"),
        (429, "You exceeded your current quota, please check your plan and billing details", "limit"),
        (404, "The model `x` does not exist or you do not have access to it.", "model"),
        (404, '{"type": "not_found_error", "message": "model: claude-x"}', "model"),
        (400, "x is not a valid model ID", "model"),
        (404, "page not found", "address"),
        (302, "", "address"),
        (529, "Overloaded", "away"),
        (403, "Input was flagged by moderation", ""),
        (500, "oops", ""),
        (400, "This response_format type is unavailable now", ""),
    ],
)
def test_what_an_error_means(code, text, kind):
    s, patched = service(lambda _b: refused(f"{text} {KEY}", code))
    with patched, pytest.raises(_online.OnlineError) as e:
        _online.Online().chat(URL, KEY, "m", ASK, 10, {"type": "json_object"})
    assert e.value.kind == kind
    assert bool(e.value.wait) == bool(kind) and bool(e.value.notice) == bool(kind)
    assert KEY not in str(e.value)


@pytest.mark.parametrize(("header", "wait"), [("40", 40), ("1", 5), ("9999", 120), ("soon", 15), (None, 15)])
def test_a_rate_limit_is_waited_out(header, wait):
    s, patched = service(lambda _b: (429, "slow down", {"Retry-After": header} if header else {}))
    with patched, pytest.raises(_online.OnlineError) as e:
        _online.Online().chat(URL, KEY, "m", ASK, 10)
    assert e.value.wait == wait and len(s.bodies) == 1


@pytest.mark.parametrize("reply", ["<html>login</html>", "[]", '{"choices": []}', '{"choices": [{"message": null}]}'])
def test_a_reply_that_is_no_chat_reply_is_an_error(reply):
    _s, patched = service(lambda _b: (200, reply))
    with patched, pytest.raises(_online.OnlineError):
        _online.Online().chat(URL, KEY, "m", ASK, 10)


def test_check_reads_model_lists_and_does_without_one():
    replies = [
        (200, {"data": [{"id": "models/gemini-x"}, {"id": "b"}, "junk"]}),
        refused("nothing here", 404),
        refused("no", 401),
    ]
    _s, patched = service(lambda _b: replies.pop(0))
    with patched:
        assert _online.check(URL, KEY)["models"] == ["gemini-x", "b"]
        assert _online.check(URL, KEY)["up"] is True
        st = _online.check(URL, KEY)
    assert st["up"] is False and st["kind"] == "key"


# ── The translator ────────────────────────────────────────────────────────────


def online_translator(**changes):
    s = {"url": URL, "backend": "online", "model": "m", "api_key": KEY, "prompt": "", "roma_prompt": "", **changes}
    return _translate.Translator(lambda: s), s


def test_a_batch_is_translated_and_the_format_that_works_is_kept():
    def deepseek_like(body):
        kind = body.get("response_format", {}).get("type")
        if kind == "json_schema":
            return refused("This response_format type is unavailable now")
        assert body["response_format"] == {"type": "json_object"}  # llama.cpp's schema key is not sent
        assert "chat_template_kwargs" not in body
        return said('{"translations": ["Hello", "World"]}')

    tr, _ = online_translator()
    s, patched = service(deepseek_like)
    with patched:
        assert tr.translate_batch(["こんにちは", "世界"], "ja", "English") == ["Hello", "World"]
        assert len(s.bodies) == 2
        tr.translate_batch(["こんにちは", "世界"], "ja", "English")
        assert len(s.bodies) == 3
    assert tr.model_id() == "online:m"


@pytest.mark.parametrize(("code", "text"), [(401, "bad key"), (429, "slow"), (500, "oops")])
def test_no_paid_retries_when_the_service_itself_refuses(code, text):
    tr, _ = online_translator()
    s, patched = service(lambda _b: refused(text, code))
    with patched, pytest.raises(_translate.TranslationError):
        tr.translate_batch(["こんにちは"], "ja", "English")
    assert len(s.bodies) == 1


def test_a_rate_limit_during_the_single_retry_does_not_give_the_line_up():
    replies = [said('{"translations": [""]}'), refused("slow", 429)]
    tr, _ = online_translator()
    _s, patched = service(lambda _b: replies.pop(0))
    with patched, pytest.raises(_translate.TranslationError) as e:
        tr.translate_batch(["こんにちは"], "ja", "English")
    assert e.value.wait == 15


def test_a_model_named_like_the_local_one_gets_no_llamacpp_sampling():
    tr, _ = online_translator(model="tencent/hy-mt2")
    s, patched = service(lambda _b: said('{"translations": ["Hello"]}'))
    with patched:
        tr.translate_batch(["こんにちは"], "ja", "English")
    assert "top_k" not in s.bodies[0]


def test_the_popups_question_is_passed_on_twice_a_minute_at_most():
    tr, settings = online_translator()
    calls = []
    st = {"up": True, "models": ["a", "b"], "error": ""}
    with patch.object(_online, "check", side_effect=lambda *a: calls.append(a) or st):
        assert tr.health() == {"up": True, "models": ["m"], "backend": "online", "address": "api.example.com"}
        tr.health()
        assert len(calls) == 1
        settings["api_key"] = "new"
        tr.health()
        assert len(calls) == 2
    settings["api_key"] = "bad"
    with patch.object(_online, "check", return_value={"up": False, "models": [], "error": "HTTP 401", "kind": "key"}):
        assert tr.health()["notice"] == _online.NOTICES["key"]


def test_a_refused_key_waits_with_its_own_notice_and_costs_no_line_its_tries():
    job = _llm_job({"target": "English"}, [(0.0, None, "r")])
    line = {**job.segments[0], "tries": 0}
    err = _translate.TranslationError("HTTP 401: no", 30, _online.NOTICES["key"])
    _jobs.JobManager._llm_failed(job, "translate", [line], err)
    assert line["tries"] == 0 and job.notice == _online.NOTICES["key"]
    assert job.llm_backoff_until > time.time() + 25
    _jobs.JobManager._llm_done(job, "translate", [job.segments[0]], ["Hello"])
    assert job.notice == ""


# ── Settings ──────────────────────────────────────────────────────────────────


@pytest.fixture
def state(monkeypatch):
    for name in _settings.LIVE_KEYS.values():
        monkeypatch.setattr(_state, name, getattr(_state, name))
    monkeypatch.setattr(_state, "config_file", "")


def test_each_key_goes_to_its_own_place_only(state):
    _settings.load_live_config(
        {"translation_backend": "online", "translation_api_key": "local", "translation_model": "lm",
         "online_url": URL, "online_model": "om", "online_api_key": KEY}
    )  # fmt: skip
    s = _settings.translation_settings()
    assert (s["url"], s["model"], s["api_key"]) == (URL, "om", KEY)
    _settings.load_live_config({"translation_backend": "custom"})
    s = _settings.translation_settings()
    assert (s["model"], s["api_key"]) == ("lm", "local")
    _settings.load_live_config({"online_url": 5, "online_api_key": None})
    assert _state.online_url == "" and _state.online_api_key == ""


def test_the_api_names_the_service_but_never_the_key(state):
    _settings.load_live_config(
        {"translation_backend": "online", "online_url": URL, "online_model": "om", "online_api_key": KEY}
    )
    headers = {"X-API-Token": _state.API_TOKEN, "Host": "127.0.0.1:5001"}
    with patch.object(_online, "_open", side_effect=AssertionError("asked")):
        client = _api.app.test_client()
        health_reply = client.get("/health", headers=headers)
        models = client.get("/translation/models", headers=headers)
    assert health_reply.get_json()["translation_address"] == "api.example.com"
    assert [m["name"] for m in models.get_json()["models"]] == ["om"]
    assert "sent to api.example.com" in models.get_json()["note"]
    assert KEY not in health_reply.get_data(as_text=True) + models.get_data(as_text=True)


@pytest.fixture
def cfg_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "yume_config.json")
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    config._loaded.clear()
    yield {**config.DEFAULT_CONFIG}
    config._loaded.clear()


def test_keys_are_left_out_of_exports_and_warnings(cfg_file, tmp_path, capsys):
    cfg_file.update(online_api_key=KEY, translation_api_key="local-key", online_url=URL)
    config.config_export(cfg_file, tmp_path / "out.json")
    text = (tmp_path / "out.json").read_text(encoding="utf-8")
    assert KEY not in text and "local-key" not in text
    config._checked({**cfg_file, "online_api_key": [KEY]})
    assert KEY not in capsys.readouterr().out


def test_an_imported_file_cannot_send_this_pcs_keys_elsewhere(cfg_file, tmp_path):
    cfg_file.update(online_api_key=KEY, translation_api_key="local-key", online_url=URL)
    config.save_config(cfg_file)
    f = tmp_path / "in.json"
    f.write_text(json.dumps({"online_url": URL}), encoding="utf-8")
    kept = config.config_import(f)
    assert (kept["online_api_key"], kept["translation_api_key"]) == (KEY, "local-key")
    f.write_text(
        json.dumps({"translation_backend": "online", "online_url": "https://evil.example", "translation_host": "evil"}),
        encoding="utf-8",
    )
    dropped = config.config_import(f)
    assert (dropped["online_api_key"], dropped["translation_api_key"]) == ("", "")


# ── The menu ──────────────────────────────────────────────────────────────────


def drive(answers, arrows=()):
    """The menu with these typed answers (ask_input, ask_secret and ask_yn in turn) and choices."""
    answers, arrows = iter(answers), iter(arrows)
    return patch.multiple(
        menu,
        ask_arrow=lambda *a, **k: next(arrows),
        ask_input=lambda *a, **k: next(answers),
        ask_secret=lambda *a, **k: next(answers),
        ask_yn=lambda *a, **k: next(answers),
        header=lambda *a: None,
        pause=lambda: None,
    )


def answering(up=True, models=(), kind="", error=""):
    real = menu.client()
    fake = types.SimpleNamespace(
        clean_url=real.clean_url, host_of=real.host_of,
        check=lambda *a: {"up": up, "models": list(models), "error": error, "kind": kind},
    )  # fmt: skip
    return patch.object(menu, "client", lambda: fake)


def test_setting_it_up_keeps_the_local_translator_for_later(cfg_file):
    cfg_file.update(translation_backend="custom", translation_host="192.168.1.5", translation_port=9000,
                    translation_model="lm", translation_api_key="local")  # fmt: skip
    other = len(constants.ONLINE_SERVICES)
    with answering(), drive([URL, KEY, "om", True, False], [other]):
        menu.menu_online(cfg_file)
    assert (cfg_file["translation_backend"], cfg_file["online_model"]) == ("online", "om")
    assert json.loads(config.CONFIG_FILE.read_text(encoding="utf-8"))["online_api_key"] == KEY
    with answering(), drive([True], [4]):  # turn it off, delete the key
        menu.menu_online(cfg_file)
    assert (cfg_file["translation_backend"], cfg_file["translation_host"], cfg_file["translation_port"]) == (
        "custom", "192.168.1.5", 9000,
    )  # fmt: skip
    assert (cfg_file["translation_model"], cfg_file["translation_api_key"]) == ("lm", "local")
    assert cfg_file["online_api_key"] == ""


@pytest.mark.parametrize(
    ("answers", "state"),
    [
        (["", ], {}),  # no key
        ([KEY, "m", False], {}),  # "no" to sending the text away
        ([KEY], {"up": False, "kind": "key", "error": "HTTP 401"}),
        ([KEY, False], {"up": False, "kind": "away", "error": "no network"}),
        ([KEY, ""], {}),  # no model
    ],
)  # fmt: skip
def test_nothing_changes_before_the_last_yes(cfg_file, answers, state):
    before = dict(cfg_file)
    with answering(**state), drive(answers, [0]):
        menu.menu_online(cfg_file)
    assert cfg_file == before and not config.CONFIG_FILE.exists()


def test_a_saved_key_is_never_offered_to_another_service(cfg_file):
    cfg_file.update(translation_backend="online", online_url=URL, online_api_key=KEY, online_model="om")
    with answering(), drive([""], []):  # empty = "keep the saved key", which another service has not
        menu._set_up(cfg_file, constants.ONLINE_SERVICES[0])
    assert (cfg_file["online_url"], cfg_file["online_api_key"]) == (URL, KEY)
    with answering(), drive(["", "om2", True, False], []):
        menu._set_up(cfg_file, {"url": URL, "model": "", "keys": ""})
    assert (cfg_file["online_model"], cfg_file["online_api_key"]) == ("om2", KEY)


def test_a_model_the_service_does_not_list_is_asked_for_again(cfg_file, capsys):
    with drive(["gemni-flash", "gemini-flash"]):
        assert menu._ask_model("", ["gemini-flash", "b"]) == "gemini-flash"
    assert "gemini-flash" in capsys.readouterr().out


def test_the_backend_list_leads_to_it_and_back(cfg_file):
    keys = list(constants.BACKEND_INFO)
    with patch.multiple(
        tr_menu, ask_arrow=lambda *a, **k: len(keys), header=lambda *a: None, menu_online=lambda c: c.update(x=1)
    ):
        tr_menu._select_backend(cfg_file)
    assert cfg_file["x"] == 1 and cfg_file["translation_backend"] == "llamacpp"
    cfg_file.update(translation_backend="online", local_backend="llamacpp", translation_port=5055)
    menu.go_local(cfg_file, "ollama")
    assert cfg_file["translation_port"] == 11434
    cfg_file.update(translation_backend="online", local_backend="llamacpp", translation_port=5055)
    menu.go_local(cfg_file, "llamacpp")
    assert cfg_file["translation_port"] == 5055


def test_the_presets_are_usable():
    for s in constants.ONLINE_SERVICES:
        assert _online.clean_url(s["url"]) == s["url"] and s["model"] and s["keys"].startswith("https://")


# ── The rest of the CLI treats it as no local server ──────────────────────────


def test_the_cli_looks_for_no_local_translator(cfg_file, capsys):
    cfg_file.update(translation_backend="online", online_url=URL, online_model="om", online_api_key=KEY,
                    translation_port=cfg_file["whisper_port"])  # fmt: skip
    asked = []
    fake = types.SimpleNamespace(
        host_of=_online.host_of, check=lambda url, key: asked.append(url) or {"up": True, "error": "", "models": []}
    )
    with (
        patch("yume.online.client", lambda: fake),
        patch.object(network, "check_server", return_value={"up": False, "data": {}}),
        patch.object(launch, "is_port_free", return_value=True),
        patch.object(ports, "is_port_free", return_value=True),
    ):
        assert network.discover_servers(cfg_file, constants.BACKEND_INFO)["translation"] is True
        assert launch._prepare_ports(cfg_file, {}) is True  # the local port does not matter
        assert launch._start_translation(cfg_file, None, {}) is True
        assert [r[0] for r in ports.port_owners(cfg_file)] == ["Whisper"]
        rows = health._chk_translation_srv(cfg_file, 5000)
        status._status_models(cfg_file)
    assert rows == [("Online translator", True, "api.example.com, subtitle text is sent there")]
    out = capsys.readouterr().out
    assert "sent to api.example.com" in out and "om" in out and KEY not in out
    assert asked == [URL, URL]


# ── A stand-in service, over real https ───────────────────────────────────────


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("needs openssl to make a certificate")
    folder = tmp_path_factory.mktemp("tls")
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost", "-keyout", "key.pem", "-out", "cert.pem"],
        cwd=folder, check=True, capture_output=True, timeout=60,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )  # fmt: skip
    return folder / "cert.pem", folder / "key.pem"


@pytest.fixture
def stand_in(certificate, monkeypatch):
    """An OpenAI-like service at https://localhost: takes KEY only, no max_tokens, no temperature."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def answer(self, code, reply, **headers):
            data = json.dumps(reply).encode()
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handled(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path.startswith("/moved"):
                self.answer(307, {}, Location=f"https://localhost:{self.server.server_port}/elsewhere")
            elif self.headers.get("Authorization") != f"Bearer {KEY}":
                self.answer(401, {"error": {"message": "Incorrect API key provided"}})
            else:
                return True
            return False

        def do_GET(self):
            if self.handled():
                self.answer(200, {"data": [{"id": "om"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not self.handled():
                return
            if "max_tokens" in body:
                self.answer(400, {"error": {"message": "Use 'max_completion_tokens' instead of 'max_tokens'."}})
            elif "temperature" in body:
                self.answer(400, {"error": {"message": "'temperature' is not supported with this model."}})
            else:
                lines = re.findall(r"^\d+\. (.*?)(?: \(reading: .*)?$", body["messages"][-1]["content"], re.M)
                content = json.dumps({"translations": [f"Line {i} translated" for i, _ in enumerate(lines)]})
                self.answer(200, {"choices": [{"message": {"content": content}}]})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    yield types.SimpleNamespace(url=f"https://localhost:{server.server_port}", seen=seen)
    server.shutdown()
    server.server_close()


def test_a_whole_job_over_https(stand_in, pipeline):
    tr, settings = online_translator(url=f"{stand_in.url}/v1", model="om", api_key="wrong")
    pipeline.jobs.translator = tr
    assert tr.health()["up"] is False
    job = pipeline.jobs.create({**PARAMS, "video_id": "online"})
    deadline = time.time() + 20
    while time.time() < deadline and not job.notice:
        pipeline.jobs.poll(job, 0)
        time.sleep(0.05)
    assert job.notice == _online.NOTICES["key"]

    settings["api_key"] = KEY  # typed in the menu while the video plays
    with job.lock:
        job.llm_backoff_until = 0
    done = _run(pipeline.jobs, job)
    assert done["notice"] == "" and tr.health()["up"] is True
    assert done["progress"]["translated"] == done["progress"]["lines"] > 0
    shown = [s["translation"] for s in done["segments"] if not s["hidden"]]
    assert shown and all(t.startswith("Line ") for t in shown)


def test_a_redirect_is_not_followed_with_the_key(stand_in):
    with pytest.raises(_online.OnlineError) as e:
        _online.Online().chat(f"{stand_in.url}/moved", KEY, "om", ASK, 10)
    assert e.value.kind == "address"
    assert [path for path, _ in stand_in.seen] == ["/moved/chat/completions"]


def test_a_certificate_nobody_vouches_for_is_refused(stand_in, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(_online.OnlineError) as e:
        _online.Online().chat(stand_in.url, KEY, "om", ASK, 10)
    assert e.value.kind == "away" and "CERTIFICATE_VERIFY_FAILED" in str(e.value)
    assert stand_in.seen == []
