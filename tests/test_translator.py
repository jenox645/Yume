"""The LLM client: structured output, fallbacks, reading what local models reply."""

from __future__ import annotations

import email.message
import io
import sys
import json
import types
import urllib.error
import urllib.request
from contextlib import ExitStack, suppress
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "server"))

import _translate  # noqa: E402
from pipeline_fakes import JSON_REPLY, _translator  # noqa: E402


def test_forbidden_scripts_never_ban_target():
    assert _translate.forbidden_scripts("ko", "Japanese") == []
    assert _translate.forbidden_scripts("ja", "Chinese") == []
    assert _translate.forbidden_scripts("ja", "English") == ["Chinese", "Japanese"]
    assert _translate.forbidden_scripts("ru", "English") == ["Russian", "Chinese", "Japanese"]
    assert _translate.forbidden_scripts("auto", "English") == ["Chinese", "Japanese"]


def test_parse_numbered_and_json():
    assert _translate.parse_numbered("[1] hello\n[2] world", 2) == ["hello", "world"]
    assert _translate.parse_numbered("[1] hello\n[2]", 2) == ["hello", None]  # bare marker is not a line
    assert _translate.parse_numbered("hello\nworld", 2) == ["hello", "world"]  # positional fallback
    assert _translate.parse_json_list('```json\n{"translations": ["a", "b"]}\n```', "translations", 3) == [
        "a",
        "b",
        None,
    ]
    with pytest.raises(ValueError):
        _translate.parse_json_list("no json here", "translations", 1)


def test_structured_output_used_and_remembered():
    tr = _translator()
    calls = []

    def fake_chat(messages, max_tokens, response_format=None, temperature=0.1):
        calls.append(response_format["type"] if response_format else "plain")
        return json.dumps({"translations": ["Hello", "World"]})

    with patch.object(tr, "_chat", side_effect=fake_chat):
        assert tr.translate_batch(["こんにちは", "世界"], "ja", "English") == ["Hello", "World"]
        tr.translate_batch(["あ", "い"], "ja", "English")
    assert calls == ["json_schema", "json_schema"]


def test_falls_back_when_backend_rejects_response_format():
    tr = _translator()
    calls = []

    def fake_chat(messages, max_tokens, response_format=None, temperature=0.1):
        kind = response_format["type"] if response_format else "plain"
        calls.append(kind)
        if kind != "plain":
            raise _translate.TranslationError("HTTP 400: response_format not supported")
        return "[1] Hello\n[2] World"

    with patch.object(tr, "_chat", side_effect=fake_chat):
        assert tr.translate_batch(["あ", "い"], "ja", "English") == ["Hello", "World"]
        calls.clear()
        tr.translate_batch(["あ", "い"], "ja", "English")
    assert calls == ["plain"]  # remembered: no more failing attempts


def test_missing_line_retried_once_and_cjk_leak_stripped():
    tr = _translator()

    def fake_chat(messages, max_tokens, response_format=None, temperature=0.1):
        if response_format:
            return json.dumps({"translations": ["", "smile in拉斯媒体"]})
        return "拉斯"  # single-line retry still leaks

    with patch.object(tr, "_chat", side_effect=fake_chat):
        out = tr.translate_batch(["ラ", "スマイル"], "ja", "English")
    assert out[1] == "smile in"
    assert not _translate.contains_cjk(out[0])


def test_model_sent_only_for_backends_that_need_it():
    for backend, model, expect in (("llamacpp", "x.gguf", False), ("ollama", "qwen2.5:7b", True)):
        tr = _translator(backend, model)
        sent = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

        def fake_urlopen(req, timeout=None):
            sent.update(json.loads(req.data))
            return Resp()

        with patch("urllib.request.urlopen", fake_urlopen):
            tr._chat([{"role": "user", "content": "x"}], 10)
        assert ("model" in sent) is expect, backend


def test_unreachable_server_raises_without_trying_other_formats():
    tr = _translator()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
        with pytest.raises(_translate.TranslationError, match="unreachable"):
            tr.translate_batch(["あ"], "ja", "English")


@pytest.mark.parametrize(
    "reply",
    [
        '<think>\nThe user wants {"x": 1}. 1. first\n</think>\n{"translations": ["a", "b"]}',  # Qwen3, R1
        '{"translations": ["a", "b"]}\nNote: I kept {names} as they are.',  # text after the JSON
        '{"lines": ["a", "b"]}',  # json_object mode: another key
        '["a", "b"]',  # a bare list
        '{"translations": [{"text": "a"}, {"translation": "b"}]}',  # objects for strings
    ],
)
def test_json_replies_small_models_really_give_are_parsed(reply):
    assert _translate.parse_json_list(reply, "translations", 2) == ["a", "b"]  # each was an error or "{'text': 'a'}"


def test_numbered_replies_in_other_styles_are_parsed():
    assert _translate.parse_numbered("**1.** a\n**2.** b", 2) == ["a", "b"]  # was "**1.** a"
    assert _translate.parse_numbered("1: a\n2: b", 2) == ["a", "b"]
    assert _translate.parse_numbered("<think>\n1. hmm\n2. hmm\n</think>\n1. a\n2. b", 2) == ["a", "b"]
    assert _translate.parse_numbered("3:30 at the station\nsee you", 2) == ["3:30 at the station", "see you"]


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("'Cause I love you", "'Cause I love you"),  # was "Cause I love you"
        ("I keep on dreamin'", "I keep on dreamin'"),  # was "dreamin"
        ("「君の名は」という映画", "「君の名は」という映画"),  # was "君の名は」という映画"
        ('"Hello" he said', '"Hello" he said'),
        ('"Hello there"', "Hello there"),
        ("'Hello there'", "Hello there"),
        ("「こんにちは」", "こんにちは"),
        ('"Hello there', "Hello there"),  # a lone quote at an end
        ("Rock 'n' roll", "Rock 'n' roll"),
    ],
)
def test_only_quotes_around_the_whole_translation_are_removed(raw, clean):
    assert _translate.clean_translation(raw) == clean


def test_a_cut_off_reply_does_not_downgrade_the_format_for_good():
    tr = _translator()
    calls = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        calls.append(response_format["type"] if response_format else "plain")
        if len(calls) == 2:
            return '{"translations": ["a", "b'  # cut off at max_tokens
        return json.dumps({"translations": ["a", "b"]})

    tr._chat = chat
    assert tr.translate_batch(["一", "二"], "zh", "French") == ["a", "b"]
    assert tr.translate_batch(["三", "四"], "zh", "French") == ["a", "b"]  # json_object took over once
    calls.clear()
    tr.translate_batch(["五", "六"], "zh", "French")
    assert calls == ["json_schema"]  # was json_object from then on


def test_lines_without_words_are_not_sent():
    tr = _translator()
    sent = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        sent.append(messages[-1]["content"])
        return json.dumps({"translations": ["I love you"]})

    tr._chat = chat
    assert tr.translate_batch(["…", "♪", "愛してる", "  "], "ja", "French") == ["", "", "I love you", ""]
    assert len(sent) == 1 and "♪" not in sent[0]


def test_all_caps_translations_are_sentence_cased():
    assert _translate._unshout("IN THE PROVINCE", "くらさきに") == "In the province"
    assert _translate._unshout("SOMARU MACHIBAN", "SOMARU MACHIBAN") == "SOMARU MACHIBAN"  # source was caps
    assert _translate._unshout("I want you", "x") == "I want you"
    assert _translate._unshout("OK", "はい") == "OK"  # too short to be shouting


def test_system_prompt_is_the_same_for_every_batch():
    seen = []
    tr = _translator()

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        seen.append(messages[0]["content"])
        return json.dumps({"translations": [f"x{i}" for i in range(20)]})

    tr._chat = chat
    tr.translate_batch(["あ", "い"], "ja", "English", "Title", None)
    tr.translate_batch(["う"] * 5, "ja", "English", "Title", [("a", "b")])
    assert len(set(seen)) == 1  # llama.cpp can reuse the cached prompt prefix


def test_copied_translations_are_retried_line_by_line():
    tr = _translator()
    batch = {"translations": ["These men were arrested.", "These men were arrested.", "Chorus", "Chorus"]}
    singles = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        if response_format:
            return json.dumps(batch)
        singles.append(messages[-1]["content"])
        return "single"

    tr._chat = chat
    out = tr.translate_batch(["이들은 또한", "5대의 차량과", "사랑해", "사랑해"], "ko", "English")
    assert out == ["single", "single", "Chorus", "Chorus"]
    assert len(singles) == 2  # the chorus (the same line twice) may share a translation


# The end of a real talk (3Nu7vjkXJwY, 541-560 s): one sentence cut over lines 2 and 3
CUT_SENTENCE = [
    "ですから、コンテクストをよく理解してください。",
    "次にすることは、",
    "大切な言葉のピッチを上げることです。",
    "最後に、句頭点のところにポーズを入れてください。",
]


def test_a_sentence_cut_in_two_does_not_push_translations_onto_other_lines():
    """Both replies are what Qwen2.5-7B really answered. Asked for a list of four,
    it joined the two halves in one slot, moved the next line up and made up a last one."""
    asked = []

    def qwen(messages, max_tokens, response_format=None, temperature=0.1):
        fields = response_format["json_schema"]["schema"]["properties"]
        asked.append(messages[0]["content"])
        if list(fields) == ["1", "2", "3", "4"]:
            return json.dumps(
                {
                    "1": "So, please understand the context well.",
                    "2": "Next is to,",
                    "3": "raise the pitch of important words.",
                    "4": "Finally, add a pause at the comma.",
                }
            )
        return json.dumps(
            {
                "translations": [
                    "So, please understand the context well.",
                    "Next, is to raise the pitch of important words.",
                    "Finally, please add a pause at the beginning of sentences.",
                    "Please pause at the beginning of the sentence there.",
                ]
            }
        )

    tr = _translator()
    tr._chat = qwen
    out = tr.translate_batch(CUT_SENTENCE, "ja", "English")
    assert "pitch" not in out[1]
    assert "pitch" in out[2]  # it was on the line before
    assert "pause" in out[3] and "pause" not in out[2]
    assert "only part of a sentence" in asked[0]


@pytest.mark.parametrize(("target", "prompt"), [("French", ""), ("English", "Translate {src} to {tgt}.")])
def test_numbered_replies_are_asked_for_only_where_they_scored_better(target, prompt):
    """French did not gain on the gold set, and a custom prompt was not measured."""
    asked = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        asked.append((messages[0]["content"], response_format["json_schema"]["schema"]["properties"]))
        return json.dumps({"translations": ["Next is", "practice."]})

    tr = _translator()
    settings = tr._settings
    tr._settings = lambda: {**settings(), "prompt": prompt}
    tr._chat = chat
    assert tr.translate_batch(["次にすることは、", "練習です。"], "ja", target) == ["Next is", "practice."]
    system, fields = asked[0]
    assert list(fields) == ["translations"] and "part of a sentence" not in system


@pytest.mark.parametrize(
    ("reply", "read_as"),
    [
        ('{"1": "a", "2": "b", "3": "c"}', ["a", "b", "c"]),
        ('{"3": "c", "1": "a"}', ["a", None, "c"]),  # a missing number leaves its own line empty
        ('{"translations": {"1": "a", "2": "b"}}', ["a", "b", None]),  # json_object mode: nested
        ('{"1": "a", "2": "", "99999999999": "x"}', ["a", None, None]),
    ],
)
def test_a_numbered_reply_goes_to_the_lines_it_names(reply, read_as):
    assert _translate.parse_json_list(reply, "translations", 3) == read_as


def test_english_lines_are_not_sent_for_an_english_translation():
    tr = _translator()
    sent = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        sent.append(messages[-1]["content"])
        return json.dumps({"translations": ["I love you"]})

    tr._chat = chat
    out = tr.translate_batch(["One more kiss", "愛してる", "deeds you could do, don't they?"], "ja", "English")
    assert out == ["", "I love you", ""]
    assert len(sent) == 1 and "One more kiss" not in sent[0]
    assert tr.translate_batch(["Hello"], "ja", "English") == [""]  # no request at all
    assert len(sent) == 1


def test_each_line_is_sent_with_its_reading_for_names():
    tr = _translator()
    sent = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        sent.append(messages[-1]["content"])
        return json.dumps({"translations": ["NHK chairman Inoue said", "it is deeply regrettable."]})

    tr._chat = chat
    out = tr.translate_batch(
        ["NHKの井上会長は、", "痛恨の極みだ。"], "ja", "English", readings=["NHK no Inoue kaichou wa,", ""]
    )
    assert out == ["NHK chairman Inoue said", "it is deeply regrettable."]
    assert "1. NHKの井上会長は、 (reading: NHK no Inoue kaichou wa,)" in sent[0]
    assert "2. 痛恨の極みだ。\n" in sent[0] + "\n"  # no reading: the line alone


def test_a_copied_reading_is_retried_without_it_and_never_kept():
    tr = _translator()
    calls = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        calls.append(messages[-1]["content"])
        if response_format:  # the batch: the model copied the readings
            return json.dumps({"translations": ["Iradachi wo arawa ni shita", "Hoka no hou yoroshii desu ka?"]})
        return "He showed his irritation." if "苛立ち" in messages[-1]["content"] else "hoka no hou yoroshii desu ka"

    tr._chat = chat
    readings = ["Iradachi wo arawa ni shita", "Hoka no hou yoroshii desu ka?"]
    out = tr.translate_batch(["苛立ちをあらわにした", "他の方よろしいですか?"], "ja", "English", readings=readings)
    assert out == ["He showed his irritation.", ""]  # the second copied it again: original only
    assert all("reading" not in c for c in calls[1:])  # retries go without the reading


@pytest.mark.parametrize(
    "reply",
    [JSON_REPLY, JSON_REPLY + "}", "```json\n" + JSON_REPLY + "}\n```"],
    ids=["no closing brace", "complete", "fenced"],
)
def test_a_numbered_reply_that_is_really_json_is_read_as_json(reply):
    out = _translate.parse_numbered(reply, 3)
    assert out == ["It targeted reinforcements", "And the children", "and the hospital"]


def test_json_cut_off_in_a_numbered_reply_never_becomes_a_subtitle():
    out = _translate.parse_numbered('{"translations": ["[1] One", "[2] Tw', 3)
    assert out == ["One", None, None]  # the rest is retried line by line
    assert _translate.parse_numbered("[1] One\n[2] Two", 2) == ["One", "Two"]  # plain lists still work
    assert _translate.parse_numbered("One\nTwo", 2) == ["One", "Two"]


@pytest.mark.parametrize(
    "line, read_as",
    [
        ("it\\'s fine", "it's fine"),  # JSON has no \'
        ("one\ntwo", "one\ntwo"),  # a raw newline inside a string
        ('a\\"b', 'a"b'),
        ("a\\u12", "a\\u12"),  # cut short
    ],
    ids=["bad escape", "raw newline", "good escape", "short unicode escape"],
)
def test_a_broken_json_reply_keeps_its_lines(line, read_as):
    """One such line used to fail the whole batch ("unparseable plain output")."""
    assert _translate.parse_numbered(f'{{"translations": ["{line}", "next"', 2) == [read_as, "next"]


def test_a_failed_single_line_retry_keeps_the_batch_line():
    tr = _translator()
    with patch.object(tr, "_single", side_effect=_translate.TranslationError("HTTP 500: x")):
        assert tr._checked("拉斯", "smile in拉斯", "", "ja", "English") == "smile in"
        assert tr._checked("拉斯", None, "", "ja", "English") == ""


def test_a_garbled_first_reply_does_not_leave_the_endpoint_on_plain():
    """The first batch after a start, cut off at max_tokens, walked down to "plain"
    and remembered it: every later batch was asked for lines, and answered in JSON."""
    tr = _translator()
    replies = iter(['{"translations": ["cut', '{"translations": ["cut'])
    seen = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        seen.append(response_format["type"] if response_format else "plain")
        if response_format:
            return next(replies, json.dumps({"translations": ["Later"]}))
        return "[1] Plain"

    with patch.object(tr, "_chat", side_effect=chat):
        assert tr.translate_batch(["あ"], "ja", "English") == ["Plain"]
        assert tr.translate_batch(["い"], "ja", "English") == ["Later"]
    assert seen == ["json_schema", "json_object", "plain", "json_schema"]


@pytest.mark.parametrize("busy", ["HTTP 429: too many requests", "HTTP 503: server busy"])
@pytest.mark.parametrize("batches_before", [0, 1])
def test_a_busy_translator_does_not_lose_its_output_format(busy, batches_before):
    """One refusal for being busy sent the endpoint down to a weaker format for good."""
    tr = _translator()
    seen, refuse = [], []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        seen.append(response_format["type"] if response_format else "plain")
        if refuse:
            raise _translate.TranslationError(refuse.pop())
        return json.dumps({"translations": ["Hello"]})

    with patch.object(tr, "_chat", side_effect=chat):
        for _ in range(batches_before):
            tr.translate_batch(["あ"], "ja", "English")
        refuse.append(busy)
        with suppress(_translate.TranslationError):
            tr.translate_batch(["い"], "ja", "English")
        seen.clear()
        assert tr.translate_batch(["う"], "ja", "English") == ["Hello"]
    assert seen == ["json_schema"]


def test_plain_mode_does_not_ask_for_json():
    tr = _translator()
    prompts = []

    def chat(messages, max_tokens, response_format=None, temperature=0.1):
        if response_format:
            raise _translate.TranslationError("HTTP 400: response_format not supported")
        prompts.append(messages[0]["content"])
        return "[1] One"

    with patch.object(tr, "_chat", side_effect=chat):
        tr.translate_batch(["あ"], "ja", "English")
    assert "Return JSON" not in prompts[0] and "[1]" in prompts[0]


@pytest.mark.parametrize("reply", ["{", "}'}", ":", "[", "%s", "  "])
def test_pieces_of_the_format_are_no_translation(reply):
    assert _translate.is_junk_reply(reply, "Сначала маршрут разминирует.")


@pytest.mark.parametrize(
    ("reply", "text"), [("Yes", "Да, конечно."), ("1930", "Тысяча девятьсот тридцатый"), ("好", "はい"), (":", "ね")]
)
def test_a_short_answer_can_be_a_real_one(reply, text):
    assert not _translate.is_junk_reply(reply, text)


def test_a_batch_cannot_generate_far_past_what_it_needs():
    asked = []

    class T(_translate.Translator):
        def _structured(self, system, message, key, n, max_tokens, *a, **k):
            asked.append(max_tokens)
            return ["ok"] * n

    t = T(lambda: {"host": "h", "port": 1, "backend": "llamacpp", "model": "", "prompt": "", "roma_prompt": ""})
    t.translate_batch(["Сначала маршрут разминирует." * 2] * 10, "ru", "English")
    assert asked[0] < 1100  # it was 2800: the batches that ran away reached 2500 tokens


def _dedicated(prompt=""):
    tr = _translator()
    settings = tr._settings
    tr._settings = lambda: {**settings(), "model": "Hy-MT2-7B-Q4_K_M.gguf", "prompt": prompt}
    calls = []

    def fake_chat(messages, max_tokens, response_format=None, temperature=0.1, sampling=None):
        calls.append({"messages": messages, "format": response_format, "sampling": sampling})
        return "line"

    return tr, calls, fake_chat


def test_a_dedicated_model_gets_each_line_alone_with_its_own_settings():
    tr, calls, fake = _dedicated()
    with patch.object(tr, "_chat", side_effect=fake):
        assert tr.translate_batch(["一行目", "二行目", "三行目"], "ja", "English") == ["line"] * 3
    assert len(calls) == 3
    assert all(c["format"] is None and c["sampling"]["top_k"] == 20 for c in calls)
    assert all([m["role"] for m in c["messages"]] == ["user"] for c in calls)


def test_a_line_sees_its_neighbours_only_as_background():
    tr, calls, fake = _dedicated()
    with patch.object(tr, "_chat", side_effect=fake):
        tr.translate_batch(["一行目", "二行目", "三行目"], "ja", "English", "題名", [("前の行", "before")])
    prompt = calls[1]["messages"][0]["content"]
    background, source = prompt.split("[Source Text]")
    assert source.strip() == "二行目"
    assert all(t in background for t in ("Video title: 題名", "前の行", "一行目", "三行目"))


def test_the_first_line_of_a_video_has_no_empty_background():
    tr, calls, fake = _dedicated()
    with patch.object(tr, "_chat", side_effect=fake):
        tr.translate_batch(["一行目"], "ja", "English")
    assert "[Background Information]" not in calls[0]["messages"][0]["content"]


def test_a_custom_prompt_keeps_the_ordinary_route():
    tr, calls, _ = _dedicated(prompt="Translate {src} to {tgt}.")

    def fake(messages, max_tokens, response_format=None, temperature=0.1, sampling=None):
        calls.append(messages)
        return json.dumps({"translations": ["Hello", "World"]})

    with patch.object(tr, "_chat", side_effect=fake):
        assert tr.translate_batch(["一行目", "二行目"], "ja", "English") == ["Hello", "World"]
    assert len(calls) == 1 and calls[0][0]["role"] == "system"


def test_a_cjk_leak_from_a_dedicated_model_is_retried():
    tr, calls, _ = _dedicated()
    replies = iter(["smile in拉斯", "smile in Las Vegas"])
    with patch.object(tr, "_chat", side_effect=lambda *a, **k: next(replies)):
        assert tr.translate_batch(["ラスベガスで笑顔"], "ja", "English") == ["smile in Las Vegas"]


@pytest.mark.parametrize(
    ("backend", "sent"),
    [
        ("llamacpp", True),
        ("custom", True),
        ("ollama", False),
        ("lmstudio", False),
        ("textgenwebui", False),
    ],
)
def test_thinking_is_turned_off_where_the_server_understands_it(backend, sent):
    tr = _translator()
    settings = tr._settings
    tr._settings = lambda: {**settings(), "backend": backend}
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "x"}}]}).encode()

    def urlopen(request, timeout=None):
        seen.update(json.loads(request.data))
        return Reply()

    with patch.object(urllib.request, "urlopen", urlopen):
        tr._chat([{"role": "user", "content": "x"}], 10)
    assert ("chat_template_kwargs" in seen) is sent
    if sent:
        assert seen["chat_template_kwargs"] == {"enable_thinking": False}


def _http_err(code: int, body: str):
    return urllib.error.HTTPError(
        "http://127.0.0.1:1/v1/chat/completions",
        code,
        "Bad Request",
        email.message.Message(),
        io.BytesIO(body.encode("utf-8")),
    )


def test_http_400_mentioning_chat_template_kwargs_retries_once_and_remembers_per_endpoint():
    host = "127.0.0.1"
    tr = _translate.Translator(
        lambda: {
            "host": host,
            "port": 1,
            "backend": "custom",
            "model": "qwen3",
            "api_key": "",
            "prompt": "",
            "roma_prompt": "",
        }
    )
    bodies = []

    def urlopen(req, timeout=None):
        payload = json.loads(req.data)
        bodies.append((req.full_url, "chat_template_kwargs" in payload, payload.get("response_format", {}).get("type")))
        if req.full_url.startswith("http://127.0.0.1:1") and "chat_template_kwargs" in payload:
            raise _http_err(400, '{"error": {"message": "Unrecognized request argument: chat_template_kwargs"}}')
        reply = {"choices": [{"message": {"content": json.dumps({"translations": ["Hello"]})}}]}
        return io.BytesIO(json.dumps(reply).encode("utf-8"))

    with patch.object(urllib.request, "urlopen", urlopen):
        assert tr.translate_batch(["こんにちは"], "ja", "English") == ["Hello"]
        # Second batch to the same endpoint goes straight without chat_template_kwargs
        assert tr.translate_batch(["世界"], "ja", "English") == ["Hello"]
        # Another endpoint has not rejected it: still gets chat_template_kwargs
        host = "10.0.0.2"
        assert tr.translate_batch(["世界"], "ja", "English") == ["Hello"]

    assert bodies == [
        ("http://127.0.0.1:1/v1/chat/completions", True, "json_schema"),
        ("http://127.0.0.1:1/v1/chat/completions", False, "json_schema"),
        ("http://127.0.0.1:1/v1/chat/completions", False, "json_schema"),
        ("http://10.0.0.2:1/v1/chat/completions", True, "json_schema"),
    ]


def test_other_http_400_does_not_disable_thinking_for_endpoint():
    tr = _translator("custom", "qwen3")
    bodies = []

    def urlopen(req, timeout=None):
        payload = json.loads(req.data)
        bodies.append("chat_template_kwargs" in payload)
        if payload.get("response_format"):
            raise _http_err(400, '{"error": "response_format is not supported"}')
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "[1] Hello"}}]}).encode("utf-8"))

    with patch.object(urllib.request, "urlopen", urlopen):
        assert tr.translate_batch(["こんにちは"], "ja", "English") == ["Hello"]
    # json_schema, json_object, plain — every attempt kept chat_template_kwargs
    assert bodies == [True, True, True]


@pytest.mark.parametrize(("api_key", "expected"), [("", None), ("sk-secret-key-9876", "Bearer sk-secret-key-9876")])
def test_authorization_header_sent_on_chat_health_and_models_when_configured(monkeypatch, api_key, expected):
    import _api
    import _state
    import yume.menus.translation as tl_menu
    import yume.network as net

    tr = _translate.Translator(
        lambda: {
            "host": "10.0.0.5",
            "port": 8080,
            "backend": "custom",
            "model": "qwen3",
            "api_key": api_key,
            "prompt": "",
            "roma_prompt": "",
        }
    )
    auth_seen = []

    def urlopen(req, timeout=None):
        auth_seen.append((req.full_url, req.get_header("Authorization")))
        if req.full_url.endswith("/v1/chat/completions"):
            body = {"choices": [{"message": {"content": "Hello"}}]}
        else:
            body = {"data": [{"id": "qwen3"}]}
        return io.BytesIO(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr(_api, "jsonify", lambda d: d)
    monkeypatch.setattr(_api._settings, "reload_config", lambda: None)
    monkeypatch.setattr(_state, "translation_backend", "custom")
    monkeypatch.setattr(_state, "translation_host", "10.0.0.5")
    monkeypatch.setattr(_state, "translation_port", 8080)
    monkeypatch.setattr(_state, "translation_api_key", api_key)

    with patch.object(urllib.request, "urlopen", urlopen):
        assert tr._chat([{"role": "user", "content": "x"}], 20) == "Hello"
        assert tr.health()["up"] is True
        assert _api.list_translation_models()["models"] == [{"id": "qwen3", "name": "qwen3"}]
        assert net.check_translation_server("10.0.0.5", 8080, {"hp": "/v1/models"}, api_key)["up"] is True
        with patch.object(tl_menu, "info", MagicMock()):
            chat_url = "http://10.0.0.5:8080/v1/chat/completions"
            assert tl_menu._ask_llm(chat_url, "qwen3", "hi", api_key, "custom") == "Hello"

    assert [hdr for _url, hdr in auth_seen] == [expected] * 5


def test_api_key_redaction_shows_only_last_four_characters():
    from yume.menus.translation import redact_api_key

    assert redact_api_key("") == ""
    assert redact_api_key("   ") == ""
    assert redact_api_key(None) == ""
    assert redact_api_key("abc") == "****"
    assert redact_api_key("abcd") == "****"
    assert redact_api_key("abcde") == "****bcde"
    masked = redact_api_key("sk-live-super-secret-9876")
    assert masked == "****9876"
    assert "sk-live" not in masked and "super-secret" not in masked


def test_api_key_never_leaks_in_errors_reload_logs_or_extension_endpoints(tmp_path, monkeypatch, capsys):
    import _api
    import _settings
    import _state

    secret = "sk-top-secret-token-4321"
    cfg_path = tmp_path / "yume_config.json"
    cfg_path.write_text(json.dumps({"translation_api_key": secret, "translation_backend": "custom"}), encoding="utf-8")

    monkeypatch.setattr(_state, "config_file", str(cfg_path))
    monkeypatch.setattr(_state, "config_mtime", 0.0)
    monkeypatch.setattr(_state, "translation_api_key", "")
    monkeypatch.setattr(_state, "translation_backend", "llamacpp")
    monkeypatch.setattr(_state, "model", object())
    monkeypatch.setattr(_state, "load_error", "")
    monkeypatch.setattr(_api._ytdlp, "check_ytdlp", lambda: True)
    monkeypatch.setattr(_api, "get_gpu_stats", lambda: None)

    settings = _settings.translation_settings(reload=True)
    assert settings["api_key"] == secret
    assert secret not in capsys.readouterr().out

    # Echoed key in a 401 body from a remote server is scrubbed before raising or returning
    tr = _translate.Translator(lambda: {**settings, "host": "10.0.0.5", "port": 8080})
    with patch.object(urllib.request, "urlopen", side_effect=_http_err(401, f"Incorrect API key provided: {secret}")):
        with pytest.raises(_translate.TranslationError) as exc:
            tr._chat([{"role": "user", "content": "x"}], 10)
        assert secret not in str(exc.value) and "[REDACTED]" in str(exc.value)

    with patch.object(urllib.request, "urlopen", side_effect=RuntimeError(f"auth failed for {secret}")):
        h = tr.health()
        assert h["up"] is False and secret not in h["error"]
        monkeypatch.setattr(_api, "jsonify", lambda d: d)
        _api.list_translation_models()
        assert secret not in capsys.readouterr().out

    # /health and /stats never expose translation_api_key to the extension; Host check unchanged
    assert _api.ALLOWED_HOSTS == {"127.0.0.1", "localhost"}
    fake_req = types.SimpleNamespace(headers={"X-API-Token": _state.API_TOKEN, "Origin": ""})
    with patch.object(_api, "request", fake_req), patch.object(_api, "jsonify", lambda d: d):
        health_body, health_code = _api.health()
        stats_body = _api.stats()
    assert health_code == 200
    dumped = json.dumps({"health": health_body, "stats": stats_body})
    assert secret not in dumped and "4321" not in dumped and "translation_api_key" not in dumped


def test_translation_menu_sets_clears_and_redacts_api_key():
    import yume.menus.translation as tl_menu

    secret_old = "sk-old-secret-1111"
    secret_new = "sk-new-secret-9999"
    cfg = {
        "translation_backend": "custom",
        "translation_host": "10.0.0.5",
        "translation_port": 8080,
        "translation_api_key": secret_old,
    }
    printed = []
    input_defaults = []
    saved = MagicMock()
    # In _menu_backend: 2 -> API key (0 -> Set API key), 2 -> API key (1 -> Clear API key), 5 -> Back
    arrows = iter([2, 0, 2, 1, 5])

    def fake_arrow(prompt, opts, default=0, **kw):
        for label, desc in opts:
            printed.append(f"{label}: {desc}")
        return next(arrows)

    def fake_input(prompt, default=""):
        input_defaults.append(default)
        return secret_new

    say = lambda msg="", *a, **k: printed.append(str(msg))  # noqa: E731
    with ExitStack() as stack:
        stack.enter_context(patch.object(tl_menu, "ask_arrow", fake_arrow))
        stack.enter_context(patch.object(tl_menu, "ask_input", fake_input))
        stack.enter_context(patch.object(tl_menu, "header", MagicMock()))
        stack.enter_context(patch.object(tl_menu, "pause", MagicMock()))
        stack.enter_context(patch.object(tl_menu, "translator_state", lambda *a: {"up": True, "data": {}}))
        for fn_name in ("info", "warn", "error", "success"):
            stack.enter_context(patch.object(tl_menu, fn_name, say))
        stack.enter_context(patch("config.save_config", saved))
        tl_menu._menu_backend(cfg)

    output = "\n".join(printed)
    assert "****1111" in output and "****9999" in output
    assert secret_old not in output and secret_new not in output
    assert input_defaults == [""]  # never passes the current key as ask_input's default
    assert cfg["translation_api_key"] == ""
    assert saved.call_count == 2
