"""What the server does around Whisper at startup: the yt-dlp self-update, Deno
auth and the bgutil server. Subprocesses and the clock are faked."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "server"))

import _bgutil  # noqa: E402
import _startup  # noqa: E402
import _state  # noqa: E402

OLD = "2026.01.02"


def _reply(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# ── yt-dlp self-update ────────────────────────────────────────────────────────


@pytest.fixture
def ytdlp_exe(monkeypatch, tmp_path):
    exe = tmp_path / "yt-dlp"
    exe.write_text("")
    monkeypatch.setattr(_startup.shutil, "which", lambda name: str(exe))
    monkeypatch.setattr(_startup._ytdlp, "bundled_ytdlp", lambda: None)
    monkeypatch.setattr(_state, "youtube_auth_method", "cookies")
    return exe


def _ytdlp_answers(monkeypatch, update, version=OLD):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return update if cmd[-1] == "-U" else _reply(0, stdout=f"{version}\n")

    monkeypatch.setattr(_startup.subprocess, "run", run)
    return calls


def test_a_version_that_is_no_date_is_left_alone(monkeypatch):
    def run(cmd, **kw):
        raise AssertionError("no update for an unknown version")

    monkeypatch.setattr(_startup.subprocess, "run", run)
    assert _startup.maybe_update_ytdlp("?") == "?"


def test_a_pip_install_is_left_to_the_cli_which_is_told(monkeypatch, ytdlp_exe):
    calls = _ytdlp_answers(monkeypatch, _reply(0))
    monkeypatch.setattr(_state, "youtube_auth_method", "deno")
    assert "pip install -U yt-dlp" in _startup.maybe_update_ytdlp(OLD)
    assert calls == []


def test_no_standalone_yt_dlp_means_nothing_to_update(monkeypatch, ytdlp_exe):
    calls = _ytdlp_answers(monkeypatch, _reply(0))
    monkeypatch.setattr(_startup.shutil, "which", lambda name: None)
    assert _startup.maybe_update_ytdlp(OLD) == OLD
    assert calls == []


def test_an_update_reports_the_new_version_and_stamps_the_day(monkeypatch, ytdlp_exe):
    _ytdlp_answers(monkeypatch, _reply(0), version="2026.09.01")
    assert _startup.maybe_update_ytdlp(OLD) == f"2026.09.01 (updated from {OLD})"
    assert ytdlp_exe.with_name(".yt-dlp-update-check").exists()


def test_a_stamp_from_yesterday_allows_another_check(monkeypatch, ytdlp_exe):
    stamp = ytdlp_exe.with_name(".yt-dlp-update-check")
    stamp.touch()
    os.utime(stamp, (time.time() - 90000, time.time() - 90000))
    calls = _ytdlp_answers(monkeypatch, _reply(0))
    assert _startup.maybe_update_ytdlp(OLD) == f"{OLD} (latest)"
    assert [cmd[-1] for cmd in calls] == ["-U", "--version"]


def test_a_failed_update_says_so_and_does_not_stamp(monkeypatch, ytdlp_exe, capsys):
    _ytdlp_answers(monkeypatch, _reply(1, stdout="line 1\n", stderr="ERROR: no permission\n"))
    assert _startup.maybe_update_ytdlp(OLD) == f"{OLD} (could not update — Tools → yt-dlp)"
    assert "update failed: ERROR: no permission" in capsys.readouterr().out
    assert not ytdlp_exe.with_name(".yt-dlp-update-check").exists()


def test_a_silent_failed_update_is_reported_too(monkeypatch, ytdlp_exe, capsys):
    _ytdlp_answers(monkeypatch, _reply(1))
    _startup.maybe_update_ytdlp(OLD)
    assert "update failed: no output" in capsys.readouterr().out


@pytest.mark.parametrize("error", [OSError("cannot run"), subprocess.TimeoutExpired("yt-dlp", 180)])
def test_an_update_that_blows_up_keeps_the_version(monkeypatch, ytdlp_exe, capsys, error):
    def run(cmd, **kw):
        raise error

    monkeypatch.setattr(_startup.subprocess, "run", run)
    assert _startup.maybe_update_ytdlp(OLD) == f"{OLD} (could not update — Tools → yt-dlp)"
    assert "update failed:" in capsys.readouterr().out


def _replacing_itself(monkeypatch, exe, meanwhile=lambda: None, new=("new", "2026.09.01")):
    """`yt-dlp -U` as it is: the file it was started from is moved away and written anew."""
    exe.write_text("old")

    def run(cmd, **kw):
        program = Path(cmd[0])
        if cmd[-1] == "-U":
            program.write_text("half")
            meanwhile()
            program.write_text(new[0])
            return _reply(0)
        return _reply(0, stdout=(new[1] if program.read_text() == new[0] else OLD) + "\n")

    monkeypatch.setattr(_startup.subprocess, "run", run)


def test_a_download_during_the_update_finds_a_whole_yt_dlp(monkeypatch, ytdlp_exe):
    """One-click start sends the first video while yt-dlp updates itself: 3 of 9 starts of
    the real one crashed ("failed to open archive file!"), and a talk lost its category."""
    found = []
    _replacing_itself(monkeypatch, ytdlp_exe, lambda: found.append(ytdlp_exe.read_text()))
    assert _startup.maybe_update_ytdlp(OLD) == f"2026.09.01 (updated from {OLD})"
    assert found == ["old"]
    assert ytdlp_exe.read_text() == "new"
    assert sorted(p.name for p in ytdlp_exe.parent.iterdir()) == [".yt-dlp-update-check", "yt-dlp"]


def test_the_new_yt_dlp_waits_for_the_running_download(monkeypatch, ytdlp_exe):
    _replacing_itself(monkeypatch, ytdlp_exe)
    said = []
    update = threading.Thread(target=lambda: said.append(_startup.maybe_update_ytdlp(OLD)), daemon=True)
    with _startup._ytdlp.in_use():
        update.start()
        update.join(0.5)
        assert update.is_alive() and ytdlp_exe.read_text() == "old"
        with _startup._ytdlp.in_use():  # the next download does not wait for the update
            pass
    update.join(10)
    assert said == [f"2026.09.01 (updated from {OLD})"] and ytdlp_exe.read_text() == "new"


def test_a_yt_dlp_never_free_is_updated_another_time(monkeypatch, ytdlp_exe, capsys):
    _replacing_itself(monkeypatch, ytdlp_exe)
    monkeypatch.setattr(_startup, "YTDLP_SWAP_WAIT_S", 0.2)
    with _startup._ytdlp.in_use():
        assert "could not update" in _startup.maybe_update_ytdlp(OLD)
    assert "in use" in capsys.readouterr().out
    assert sorted(p.name for p in ytdlp_exe.parent.iterdir()) == ["yt-dlp"]  # no stamp: the next start tries again


def test_a_file_windows_still_holds_is_tried_again(monkeypatch, ytdlp_exe):
    """A stopped download's own child can outlive it for a moment."""
    _replacing_itself(monkeypatch, ytdlp_exe)
    replace, refused = os.replace, []

    def held(src, dst):
        if len(refused) < 2:
            refused.append(dst)
            raise PermissionError("in use by another process")
        replace(src, dst)

    monkeypatch.setattr(_startup._ytdlp.os, "replace", held)
    assert "updated from" in _startup.maybe_update_ytdlp(OLD)
    assert len(refused) == 2 and ytdlp_exe.read_text() == "new"


def test_an_update_that_does_not_start_is_not_swapped_in(monkeypatch, ytdlp_exe):
    _replacing_itself(monkeypatch, ytdlp_exe, new=("broken", ""))
    assert "could not update" in _startup.maybe_update_ytdlp(OLD)
    assert ytdlp_exe.read_text() == "old"


@pytest.mark.parametrize("use", ["download", "stream url", "preview", "check"])
def test_every_run_of_yt_dlp_holds_off_the_swap(monkeypatch, tmp_path, use):
    import _download
    import _stream

    held = []

    def run(cmd, **kw):
        held.append(_startup._ytdlp._users)
        raise OSError("stop here")

    for module in (_download, _stream, _startup._ytdlp):
        monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(_stream.subprocess, "Popen", run)
    monkeypatch.setitem(_startup._ytdlp._ytdlp_cache, "available", None)
    url = "https://example.com/v"
    if use == "download":
        _download._ytdlp_format_passes(url, "no-auth", [], "o", "o.wav", "")
    elif use == "stream url":
        _stream._resolve_stream_url(url)
    elif use == "preview":
        with pytest.raises(OSError):
            _stream._pipe_segment(url, 0, 30, str(tmp_path / "s.wav"))
    else:
        _startup._ytdlp.check_ytdlp()
    assert held and all(n == 1 for n in held)
    assert _startup._ytdlp._users == 0


# ── Deno auth ─────────────────────────────────────────────────────────────────


@pytest.fixture
def deno_mode(monkeypatch):
    monkeypatch.setattr(_state, "youtube_auth_method", "deno")
    monkeypatch.setattr(_state, "cookies_browser", "chrome")
    registered = []
    monkeypatch.setattr(_startup.atexit, "register", registered.append)
    return registered


def test_other_auth_methods_never_look_for_deno(monkeypatch):
    def run(cmd, **kw):
        raise AssertionError("deno must not run")

    monkeypatch.setattr(_state, "youtube_auth_method", "cookies")
    monkeypatch.setattr(_startup.subprocess, "run", run)
    _startup.setup_deno_auth(None)


@pytest.mark.parametrize("system, browser", [("Linux", "firefox"), ("Windows", "chrome")])
def test_without_deno_auth_switches_to_cookies(monkeypatch, deno_mode, capsys, system, browser):
    def run(cmd, **kw):
        raise FileNotFoundError("deno")

    monkeypatch.setattr(_startup.subprocess, "run", run)
    monkeypatch.setattr(_startup.platform, "system", lambda: system)
    _startup.setup_deno_auth(None)
    assert _state.youtube_auth_method == "cookies" and _state.cookies_browser == browser
    assert f"Now using: cookies ({browser})" in capsys.readouterr().out


def test_a_deno_that_fails_counts_as_missing(monkeypatch, deno_mode):
    monkeypatch.setattr(_startup.subprocess, "run", lambda cmd, **kw: _reply(1))
    _startup.setup_deno_auth(None)
    assert _state.youtube_auth_method == "cookies"


def test_with_deno_the_bgutil_server_starts_and_stops_at_exit(monkeypatch, deno_mode, capsys):
    monkeypatch.setattr(_startup.subprocess, "run", lambda cmd, **kw: _reply(0, stdout="deno 2.1.4\nv8 12\n"))
    monkeypatch.setattr(_bgutil, "start_bgutil_server", lambda: True)
    _startup.setup_deno_auth(None)
    assert _state.youtube_auth_method == "deno"
    assert _bgutil.stop_bgutil_server in deno_mode
    assert "Deno:             deno 2.1.4\n" in capsys.readouterr().out


def test_a_bgutil_that_timed_out_is_still_stopped_at_exit(monkeypatch, deno_mode):
    """It may yet come up, so it keeps running; nothing used to stop it when the server exits."""
    monkeypatch.setattr(_startup.subprocess, "run", lambda cmd, **kw: _reply(0, stdout="deno 2.1.4\n"))
    monkeypatch.setattr(_bgutil, "start_bgutil_server", lambda: False)
    _startup.setup_deno_auth(None)
    assert _bgutil.stop_bgutil_server in deno_mode


def test_missing_deno_packages_are_named(monkeypatch, deno_mode, capsys):
    monkeypatch.setattr(_startup.subprocess, "run", lambda cmd, **kw: _reply(0, stdout="deno 2.1.4\n"))
    monkeypatch.setattr(_bgutil, "start_bgutil_server", lambda: True)
    monkeypatch.setitem(sys.modules, "yt_dlp", None)  # import raises ImportError
    monkeypatch.setitem(sys.modules, "yt_dlp_plugins", None)
    _startup.setup_deno_auth(None)
    out = capsys.readouterr().out
    assert "Deno auth needs yt-dlp (pip), bgutil-ytdlp-pot-provider — run:" in out


# ── bgutil server ─────────────────────────────────────────────────────────────


class FakeProc:
    returncode = None

    def __init__(self, exits_with=None):
        self.exits_with = exits_with

    def poll(self):
        self.returncode = self.exits_with
        return self.exits_with


@pytest.fixture
def bgutil_dir(monkeypatch, tmp_path):
    """The bgutil checkout and logs under tmp_path, the clock not waiting."""
    monkeypatch.setattr(_bgutil, "__file__", str(tmp_path / "server" / "_bgutil.py"))
    monkeypatch.setattr(_bgutil, "_bgutil_proc", None)
    monkeypatch.setattr(_bgutil.time, "sleep", lambda s: None)
    monkeypatch.setattr(_bgutil, "is_bgutil_server_ready", lambda: False)
    main_ts = _bgutil.bgutil_server_dir() / "src" / "main.ts"
    main_ts.parent.mkdir(parents=True)
    main_ts.write_text("")
    return tmp_path


def _spawns(monkeypatch, proc, log_text=""):
    spawned = []

    def popen(cmd, **kw):
        spawned.append((cmd, kw))
        kw["stdout"].write(log_text)
        return proc

    monkeypatch.setattr(_bgutil.subprocess, "Popen", popen)
    return spawned


def test_a_running_bgutil_server_is_reused(monkeypatch, bgutil_dir):
    spawned = _spawns(monkeypatch, FakeProc())
    monkeypatch.setattr(_bgutil, "is_bgutil_server_ready", lambda: True)
    assert _bgutil.start_bgutil_server() is True
    assert spawned == []


def test_bgutil_without_its_source_cannot_start(monkeypatch, bgutil_dir, capsys):
    (_bgutil.bgutil_server_dir() / "src" / "main.ts").unlink()
    spawned = _spawns(monkeypatch, FakeProc())
    assert _bgutil.start_bgutil_server() is False
    assert spawned == []
    assert "main.ts not found" in capsys.readouterr().out


def test_bgutil_runs_from_the_server_dir_and_logs_to_a_file(monkeypatch, bgutil_dir):
    answers = iter([False, False, True])  # already running? / first poll / second poll
    monkeypatch.setattr(_bgutil, "is_bgutil_server_ready", lambda: next(answers))
    spawned = _spawns(monkeypatch, FakeProc(), "up\n")
    assert _bgutil.start_bgutil_server() is True
    ((cmd, kw),) = spawned
    assert cmd[:2] == ["deno", "run"] and cmd[-2:] == ["--port", "4416"]
    assert Path(kw["cwd"]) == _bgutil.bgutil_server_dir()
    # By its full path: how `yume stop` tells it from another program's Deno
    assert Path(cmd[cmd.index("--allow-sys") + 1]) == _bgutil.bgutil_server_dir() / "src" / "main.ts"
    assert kw["stderr"] == subprocess.STDOUT
    assert kw["stdout"].closed  # the child has its own handle
    assert (bgutil_dir / "logs" / "bgutil_server.log").read_text() == "up\n"


def test_bgutil_runs_from_node_modules_when_installed(monkeypatch, bgutil_dir):
    (_bgutil.bgutil_server_dir() / "node_modules").mkdir()
    answers = iter([False, True])
    monkeypatch.setattr(_bgutil, "is_bgutil_server_ready", lambda: next(answers))
    spawned = _spawns(monkeypatch, FakeProc())
    assert _bgutil.start_bgutil_server() is True
    assert Path(spawned[0][1]["cwd"]) == _bgutil.bgutil_server_dir() / "node_modules"


def test_a_bgutil_that_exits_is_reported_with_its_output(monkeypatch, bgutil_dir, capsys):
    _spawns(monkeypatch, FakeProc(exits_with=1), "deno: bad import\n")
    assert _bgutil.start_bgutil_server() is False
    out = capsys.readouterr().out
    assert "process exited with code 1" in out and "output: deno: bad import" in out
    assert _bgutil._bgutil_proc is None


def test_a_bgutil_that_never_answers_times_out(monkeypatch, bgutil_dir, capsys):
    polls = []
    monkeypatch.setattr(_bgutil, "is_bgutil_server_ready", lambda: polls.append(1) or False)
    proc = FakeProc()
    _spawns(monkeypatch, proc)
    assert _bgutil.start_bgutil_server() is False
    assert "timed out waiting for port 4416" in capsys.readouterr().out
    assert len(polls) == 31  # the check before starting, then 30 s
    assert _bgutil._bgutil_proc is proc  # still ours to stop


def test_a_bgutil_that_cannot_spawn_is_reported(monkeypatch, bgutil_dir, capsys):
    def popen(cmd, **kw):
        raise FileNotFoundError("deno")

    monkeypatch.setattr(_bgutil.subprocess, "Popen", popen)
    assert _bgutil.start_bgutil_server() is False
    assert "start failed: deno" in capsys.readouterr().out
