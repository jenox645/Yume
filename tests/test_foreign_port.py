"""A port held by another program is not a busy translator: real listeners on real, free ports."""

from __future__ import annotations

import contextlib
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "server"))

import yume.network as net  # noqa: E402
import yume.ports as ports  # noqa: E402
import yume.servers as servers  # noqa: E402
import yume.service as service  # noqa: E402
from yume.constants import BACKEND_INFO  # noqa: E402

LLAMA = BACKEND_INFO["llamacpp"]
MODELS = {"object": "list", "data": [{"id": "qwen"}]}
LOADING = {"error": {"message": "Loading model", "type": "unavailable_error", "code": 503}}
NO_KEY = {"error": {"message": "Invalid API Key", "type": "authentication_error", "code": 401}}


@contextlib.contextmanager
def web(code, body, ctype="application/json"):
    """A program that answers every address the same way."""
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


@contextlib.contextmanager
def listener(greeting=b""):
    """A program that accepts connections and says nothing, or only its greeting."""
    srv = socket.create_server(("127.0.0.1", 0), backlog=16)
    held = []

    def accept():
        with contextlib.suppress(OSError):
            while True:
                c, _ = srv.accept()
                held.append(c)
                if greeting:
                    c.sendall(greeting)

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield srv.getsockname()[1]
    finally:
        srv.close()
        for c in held:
            c.close()


def cfg_for(port):
    return {
        "translation_backend": "llamacpp", "translation_host": "127.0.0.1", "translation_port": port,
        "whisper_host": "127.0.0.1", "whisper_port": 1,
    }  # fmt: skip


@pytest.fixture
def quick(monkeypatch):
    """No long waits, no real process look-up, and proof that nothing is started or stopped."""
    done = []
    monkeypatch.setattr(servers, "SILENT_WAIT_S", 0)
    monkeypatch.setattr(servers, "resolve_gguf", lambda cfg: "m.gguf")
    monkeypatch.setattr(servers.Processes, "spawn", lambda self, name, *a: done.append(f"spawn {name}"))
    monkeypatch.setattr(ports, "kill_port_process", lambda port, interactive=True: done.append(f"kill {port}"))
    monkeypatch.setattr(ports, "get_port_process", lambda port: (4321, "node.exe"))
    return done


FOREIGN = {
    "a web page": (200, b"<html>My app</html>", "text/html"),
    "another JSON service": (200, {"status": "ok"}, "application/json"),
    "a list of other things": (200, {"data": [{"colour": "red"}]}, "application/json"),
    "a server without this address": (404, b"not found", "text/plain"),
    "its own login": (401, {"error": "Unauthorized"}, "application/json"),
    "AirPlay on a Mac": (403, b"", "text/plain"),
    "a broken site": (503, b"<html>down</html>", "text/html"),
    "an endless stream": (200, b": hello\n\n", "text/event-stream"),
}


@pytest.mark.parametrize("reply", FOREIGN.values(), ids=FOREIGN)
def test_a_foreign_program_that_answers_is_not_a_translator(reply):
    with web(*reply) as port:
        st = net.check_translation_server("127.0.0.1", port, LLAMA)
    assert st["up"] is False and st["foreign"] is True


def test_a_program_that_does_not_speak_http_is_not_a_translator():
    with listener(b"SSH-2.0-OpenSSH_9.9\r\n") as port:
        st = net.check_translation_server("127.0.0.1", port, LLAMA)
    assert st["up"] is False and st["foreign"] is True


OURS = {
    "ready": (200, MODELS, None),
    "no model listed": (200, {"object": "list", "data": []}, None),
    "loading": (503, LOADING, "busy"),
    "too many requests": (429, {"error": {"message": "slow down"}}, "busy"),
    "wants a key": (401, NO_KEY, "busy"),
    "llama-cpp-python wants a key": (401, {"detail": "Invalid API key"}, "busy"),
}


@pytest.mark.parametrize("case", OURS.values(), ids=OURS)
def test_a_translator_loading_or_busy_still_counts(case, quick):
    code, body, status = case
    with web(code, body) as port:
        st = net.check_translation_server("127.0.0.1", port, LLAMA)
        r = servers.start_llamacpp(cfg_for(port), LLAMA, servers.Processes(), {})
    assert st["up"] is True and st["data"].get("status") == status and "foreign" not in st
    assert r.ok and r.already_running and not r.notice and quick == []


def test_ollama_counts_on_either_of_its_addresses():
    for body in ({"models": [{"name": "qwen2.5:7b"}]}, {"models": None}, MODELS):
        with web(200, body) as port:
            assert net.check_translation_server("127.0.0.1", port, BACKEND_INFO["ollama"])["up"] is True


def test_a_custom_server_may_have_no_model_list():
    with web(404, {"error": "no such route"}) as port:
        assert net.check_translation_server("127.0.0.1", port, BACKEND_INFO["custom"])["up"] is True
    with web(200, b"<html>My app</html>", "text/html") as port:
        assert net.check_translation_server("127.0.0.1", port, BACKEND_INFO["custom"])["foreign"] is True


def test_the_start_names_the_foreign_program_and_the_way_out(quick):
    with web(200, b"<html>My app</html>", "text/html") as port:
        r = servers.start_llamacpp(cfg_for(port), LLAMA, servers.Processes(), {})
    assert not r.ok and quick == []  # nothing started, nothing stopped
    for part in (f"port {port} is taken by node.exe (PID 4321)", "not a translation server", "settings"):
        assert part in r.message()


def test_ollama_is_not_started_on_a_foreign_program(quick):
    with web(200, b"<html>My app</html>", "text/html") as port:
        cfg = {**cfg_for(port), "translation_backend": "ollama"}
        r = servers.start_ollama(cfg, servers.Processes(), {})
    assert "is taken by node.exe" in r.error and quick == []


def test_a_silent_program_is_used_but_called_by_its_name(quick):
    with listener() as port:
        assert net.check_translation_server("127.0.0.1", port, LLAMA)["data"] == {"status": "silent"}
        r = servers.start_llamacpp(cfg_for(port), LLAMA, servers.Processes(), {})
    assert r.ok and r.already_running and quick == []
    for part in (f"port {port}", "node.exe (PID 4321)", "does not answer", "busy translator", "untranslated"):
        assert part in r.notice


def test_a_silent_translator_of_yumes_own_is_only_busy(quick, monkeypatch):
    monkeypatch.setattr(ports, "get_port_process", lambda port: (4321, "llama-server.exe"))
    with listener() as port:
        r = servers.start_llamacpp(cfg_for(port), LLAMA, servers.Processes(), {})
    assert r.ok and r.already_running and not r.notice


def test_a_silent_program_that_answers_after_all(quick, monkeypatch):
    answers = iter(
        [
            {"up": True, "data": {"status": "silent"}},
            {"up": True, "data": {"status": "silent"}},
            {"up": True, "data": MODELS},
        ]
    )
    monkeypatch.setattr(servers, "SILENT_WAIT_S", 5)
    monkeypatch.setattr(servers.time, "sleep", lambda s: None)
    monkeypatch.setattr(servers, "translation_state", lambda cfg, bk: next(answers))
    r = servers.start_llamacpp(cfg_for(5059), LLAMA, servers.Processes(), {})
    assert r.ok and r.already_running and not r.notice


def test_a_silent_program_that_turns_out_foreign(quick, monkeypatch):
    answers = iter([{"up": True, "data": {"status": "silent"}}, {"up": False, "data": {}, "foreign": True}])
    monkeypatch.setattr(servers, "translation_state", lambda cfg, bk: next(answers))
    r = servers.start_llamacpp(cfg_for(5059), LLAMA, servers.Processes(), {})
    assert "is taken by node.exe" in r.error and quick == []


def test_the_launcher_offers_another_port_for_a_foreign_program():
    with web(200, b"<html>My app</html>", "text/html") as port:
        assert net.discover_servers(cfg_for(port), BACKEND_INFO)["translation"] is False
    with web(503, LOADING) as port:
        assert net.discover_servers(cfg_for(port), BACKEND_INFO)["translation"] is True


def test_the_supervisor_runs_on_with_the_honest_notice(monkeypatch):
    said = []
    sup = service._Supervisor({**cfg_for(5059), "auto_stop_minutes": 0})
    monkeypatch.setattr(sup, "_state", lambda state, message="": said.append((state, message)))
    monkeypatch.setattr(sup, "_supervise", lambda: 0)
    monkeypatch.setattr(servers, "build_server_env", lambda: {})
    silent = servers.StartResult(already_running=True, notice="port 5059: no answer")
    monkeypatch.setattr(servers, "start_llamacpp", lambda *a, **k: silent)

    def whisper(cfg, procs, env, **kw):
        procs.procs.append(("Whisper", None))
        return servers.StartResult()

    monkeypatch.setattr(servers, "start_whisper", whisper)
    assert sup.run() == 0
    assert said[-1] == ("running", "port 5059: no answer")


def test_the_words_for_each_state():
    word = net.translator_word
    assert word({"up": True, "data": MODELS}) == "running"
    assert word({"up": True, "data": {"status": "busy"}}) == "running"
    assert word({"up": True, "data": {"status": "silent"}}) == "no answer"
    assert word({"up": False, "data": {}, "foreign": True}) == "port taken by another program"
    assert word({"up": False, "data": {}}) == "stopped" and word({"up": False, "data": {}}, "down") == "down"


@pytest.mark.parametrize("body", [{"status": "ok"}, {"data": "x"}, [1]])
def test_the_server_tells_the_popup_too(body):
    import _translate

    with web(200, body) as port:
        cfg = {"backend": "llamacpp", "host": "127.0.0.1", "port": port, "model": ""}
        assert _translate.Translator(lambda: cfg).health()["up"] is False
    with web(200, MODELS) as port:
        cfg["port"] = port
        assert _translate.Translator(lambda: cfg).health()["up"] is True
