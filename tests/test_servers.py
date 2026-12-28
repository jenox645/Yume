"""yume/servers.py: the server process core shared by the launcher and the
headless supervisor. Real child processes (tiny Python scripts) stand in for
the Whisper and translation servers."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from yume import servers  # noqa: E402
from yume.constants import IS_WIN, SERVER_DIR  # noqa: E402

CFG = {
    "whisper_host": "127.0.0.1",
    "whisper_port": 5997,
    "translation_host": "127.0.0.1",
    "translation_port": 5996,
}


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(servers, "LOGS_DIR", tmp_path)
    monkeypatch.setattr("yume.ports.stop_bgutil_server", lambda: None)
    monkeypatch.setattr("yume.ports.kill_port_process", lambda port, interactive=True: True)
    return tmp_path


def _child(code: str) -> list[str]:
    return [sys.executable, "-c", code]


# ── crash diagnosis ───────────────────────────────────────────────────────────


def test_diagnosis_from_the_log():
    oom = ["Traceback ...", "RuntimeError: CUDA failed with error out of memory"]
    assert "VRAM" in servers.diagnose("Whisper", oom)[0]
    assert "VRAM" in servers.diagnose("Translation", oom)[0]
    cudnn = ["Could not load library cudnn_ops64_9.dll"]
    assert "CUDA libraries" in servers.diagnose("Whisper", cudnn)[0]
    assert servers.diagnose("Translation", cudnn) == []  # a Whisper-only cause
    assert servers.diagnose("Whisper", ["all good"]) == []


def test_start_result_message_carries_the_diagnosis():
    r = servers.StartResult(error="Whisper: exited with code 1", diagnosis=["The GPU is out of VRAM.", "Do X."])
    assert not r.ok and r.message() == "Whisper: exited with code 1 — The GPU is out of VRAM."
    assert servers.StartResult().ok and servers.StartResult().message() == ""


# ── waiting ───────────────────────────────────────────────────────────────────


def test_wait_ready_outcomes(monkeypatch):
    monkeypatch.setattr(servers.time, "sleep", lambda s: None)
    assert servers.wait_ready(None, lambda: None, 5) == ("", False)
    assert servers.wait_ready(None, lambda: "the model failed to load: x", 5) == ("the model failed to load: x", False)
    assert servers.wait_ready(None, lambda: "", 5, stop=lambda: True) == ("stop requested", False)
    ticks = []
    clock = iter(range(1000))
    monkeypatch.setattr(servers.time, "time", lambda: next(clock))
    err, timed_out = servers.wait_ready(None, lambda: "", 3, tick=ticks.append)
    assert timed_out and "in time" in err and ticks  # the spinner was driven


def test_wait_ready_notices_an_exited_process(logs):
    procs = servers.Processes()
    p = procs.spawn("Whisper", _child("raise SystemExit(3)"), "w.log", env=None)
    assert servers.wait_ready(p, lambda: "", 30) == ("exited with code 3", False)
    procs.stop(CFG)


# ── starting ──────────────────────────────────────────────────────────────────


def test_start_whisper_waits_for_the_model(logs, monkeypatch):
    calls = iter(["", "", None])  # loading, loading, ready
    monkeypatch.setattr(servers, "whisper_up", lambda cfg: False)
    monkeypatch.setattr(servers, "whisper_command", lambda cfg: _child("import time; time.sleep(30)"))
    monkeypatch.setattr(servers, "whisper_ready", lambda cfg: next(calls))
    monkeypatch.setattr(servers.time, "sleep", lambda s: None)
    procs = servers.Processes()
    r = servers.start_whisper(CFG, procs, env=None)
    assert r.ok and not r.already_running and procs.names() == ["Whisper"]
    procs.stop(CFG, timeout=5)
    assert procs.dead()  # stopped


def test_a_crash_is_explained_from_its_log(logs, monkeypatch):
    monkeypatch.setattr(servers, "whisper_up", lambda cfg: False)
    crash = "print('RuntimeError: CUDA failed with error out of memory', flush=True); raise SystemExit(1)"
    monkeypatch.setattr(servers, "whisper_command", lambda cfg: _child(crash))
    monkeypatch.setattr(servers, "whisper_ready", lambda cfg: "")
    procs = servers.Processes()
    r = servers.start_whisper(CFG, procs, env=None)
    procs.stop(CFG)
    assert r.error == "Whisper: exited with code 1" and not r.timed_out
    assert "VRAM" in r.diagnosis[0] and "VRAM" in r.message()
    assert any("out of memory" in line for line in servers.log_tail(servers.WHISPER_LOG))


def test_a_running_server_is_used_not_restarted(logs, monkeypatch):
    monkeypatch.setattr(servers, "whisper_up", lambda cfg: True)
    procs = servers.Processes()
    r = servers.start_whisper(CFG, procs, env=None)
    assert r.ok and r.already_running and not procs  # and never stopped by Yume


def test_a_busy_port_is_left_alone(logs, monkeypatch):
    monkeypatch.setattr(servers, "whisper_up", lambda cfg: False)
    monkeypatch.setattr(servers, "whisper_command", lambda cfg: ["x"])
    monkeypatch.setattr("yume.ports.kill_port_process", lambda port, interactive=True: False)
    r = servers.start_whisper(CFG, servers.Processes(), env=None)
    assert "used by another program" in r.error


def test_llamacpp_needs_a_model(logs, monkeypatch):
    monkeypatch.setattr(servers, "translation_state", lambda cfg, bi: {"up": False, "data": {}})
    monkeypatch.setattr(servers, "resolve_gguf", lambda cfg: None)
    assert ".gguf" in servers.start_llamacpp(CFG, {}, servers.Processes(), env=None).error


# ── stopping and logs ─────────────────────────────────────────────────────────


def test_stop_ends_children_and_the_po_token_helper(logs, monkeypatch):
    stopped = []
    monkeypatch.setattr("yume.ports.stop_bgutil_server", lambda: stopped.append("bgutil"))
    procs = servers.Processes()
    procs.spawn("Whisper", _child("import time; time.sleep(30)"), "w.log", env=None)
    procs.spawn("Translation", _child("import time; time.sleep(30)"), "t.log", env=None)
    procs.stop(CFG, timeout=5)
    assert len(procs.dead()) == 2 and stopped == ["bgutil"]
    assert all(lh.closed for lh in procs.logs)


def test_children_never_read_the_launchers_keys(logs, monkeypatch):
    seen = {}
    real = servers.subprocess.Popen

    def popen(cmd, **kw):
        seen.update(kw)
        return real(cmd, **kw)

    monkeypatch.setattr(servers.subprocess, "Popen", popen)
    procs = servers.Processes()
    procs.spawn("Whisper", _child("pass"), "w.log", env=None)
    procs.stop(CFG)
    assert seen["stdin"] is servers.subprocess.DEVNULL


def test_logs_rotate_past_5_mb(logs):
    big = logs / "whisper_server.log"
    big.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
    servers.open_rotating_log("whisper_server.log").close()
    assert (logs / "whisper_server.log.1").stat().st_size > 5 * 1024 * 1024
    assert big.stat().st_size == 0


def test_ollama_is_started_from_where_it_was_found(logs, monkeypatch):
    spawned = []

    def spawn(self, name, cmd, log_name, env):
        spawned.append(cmd)
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr("yume.network.check_server", lambda *a: {"up": False, "data": {}})
    monkeypatch.setattr(servers.Processes, "spawn", spawn)
    monkeypatch.setattr(servers, "find_ollama", lambda: "/Applications/Ollama.app/Contents/Resources/ollama")
    r = servers.start_ollama(CFG, servers.Processes(), {})
    assert spawned == [["/Applications/Ollama.app/Contents/Resources/ollama", "serve"]]
    assert "not installed" in r.error
    monkeypatch.setattr(servers, "find_ollama", lambda: None)
    r = servers.start_ollama(CFG, servers.Processes(), {})
    assert len(spawned) == 1 and "ollama.com/download" in r.error


# ── what a stopped server leaves behind ───────────────────────────────────────

# A server in the middle of a song: its audio is on disk, nobody deletes it any more
BUSY = f"""
import sys, time
sys.path.insert(0, {str(SERVER_DIR)!r})
import _audio
for name in ("full_audio.wav", "segment.wav"):
    folder = _audio.temp_dir()
    f = open(folder + "/" + name, "wb"); f.write(b"x" * 1000); f.flush()
open(sys.argv[1], "w").close()
time.sleep(60)
"""


@pytest.fixture
def temp(logs, monkeypatch):
    """An empty temp folder, for the servers and for the one that stops them."""
    folder = logs / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    for key in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(key, str(folder))
    monkeypatch.setattr(servers, "TEMP_WAIT_S", 3)
    return folder


def _wait(ready, seconds=20):
    end = time.time() + seconds
    while not ready():
        assert time.time() < end, "timed out"
        time.sleep(0.05)


def _busy_server(folder, name="Whisper"):
    """(its Processes, its temp folders) of a server that is working on a song."""
    before, up = set(folder.iterdir()), folder.parent / f"up-{time.time_ns()}"
    procs = servers.Processes()
    procs.spawn(name, [*_child(BUSY), str(up)], f"{up.name}.log", env=None)
    _wait(up.exists)
    return procs, set(folder.iterdir()) - before


def test_a_stopped_server_leaves_no_temp_folder(temp):
    procs, mine = _busy_server(temp)
    assert len(mine) == 2 and all(d.name.startswith("yume_") for d in mine)
    procs.stop(CFG, timeout=5)
    assert list(temp.iterdir()) == []


def test_a_crashed_server_leaves_no_temp_folder(temp):
    procs, _mine = _busy_server(temp)
    for _name, p in procs:
        p.kill()
        p.wait(5)
    procs.stop(CFG)
    assert list(temp.iterdir()) == []


def test_only_the_stopped_servers_folders_go(temp):
    (temp / "yume_from_an_older_yume").mkdir()
    (temp / "someone_elses").mkdir()
    (temp / "yume_note.txt").write_text("a file")
    foreign = set(temp.iterdir())
    a, _a_dirs = _busy_server(temp)
    b, b_dirs = _busy_server(temp)
    a.stop(CFG, timeout=5)
    try:
        assert set(temp.iterdir()) == foreign | b_dirs
        assert all(list(d.iterdir()) for d in b_dirs)  # with their audio
    finally:
        b.stop(CFG, timeout=5)
    assert set(temp.iterdir()) == foreign


def test_a_file_still_locked_is_tried_again(temp):
    procs, mine = _busy_server(temp)
    held = open(next(iter(mine)) / "held.part", "wb")  # what a dying ffmpeg or a virus scanner does
    threading.Timer(1, held.close).start()
    procs.stop(CFG, timeout=5)
    assert list(temp.iterdir()) == []


@pytest.mark.skipif(not IS_WIN, reason="only Windows keeps an open file from being deleted")
def test_a_file_that_stays_locked_does_not_hold_up_the_stop(temp, caplog):
    procs, mine = _busy_server(temp)
    locked = next(iter(mine))
    t0 = time.time()
    with open(locked / "held.part", "wb"), caplog.at_level(logging.WARNING, logger="pocket_yume"):
        procs.stop(CFG, timeout=5)
        assert time.time() - t0 < 10
        assert [f.name for d in temp.iterdir() for f in d.iterdir()] == ["held.part"]  # the rest is gone
    assert locked.name in caplog.text


def test_a_server_that_does_not_end_keeps_its_folders(temp, monkeypatch):
    procs, mine = _busy_server(temp)
    monkeypatch.setattr("yume.ports.is_port_free", lambda port: False)  # still answering after the stop
    procs.stop(CFG, timeout=5)
    assert set(temp.iterdir()) == mine


def test_downloads_end_with_their_server(temp):
    """yt-dlp went on for the length of the video after Yume had stopped, and
    made its folder again."""
    started = temp.parent / "helper"
    beat = "import sys, time\nwhile True: open(sys.argv[1], 'a').write('.'); time.sleep(0.05)"
    code = f"""
import signal, subprocess, sys, time
sys.path.insert(0, {str(SERVER_DIR)!r})
import _startup
_startup.end_downloads_with_server()
signal.signal(signal.SIGTERM, _startup.shutdown_handler)
subprocess.Popen([sys.executable, "-c", {beat!r}, {str(started)!r}])
time.sleep(60)
"""
    procs = servers.Processes()
    procs.spawn("Whisper", _child(code), "w.log", env=None)
    _wait(started.exists)
    procs.stop(CFG, timeout=5)
    time.sleep(0.5)
    size = os.path.getsize(started)
    time.sleep(0.5)
    assert os.path.getsize(started) == size
