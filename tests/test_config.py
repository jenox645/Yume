"""Tests for config.py — load, save, validate, export, import."""

import json
import sys
import tempfile
from pathlib import Path

import pytest

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config import DEFAULT_CONFIG, validate_port, validate_host, config_export, config_import


def test_default_config_has_required_keys():
    required = [
        "whisper_model",
        "whisper_device",
        "whisper_compute_type",
        "whisper_host",
        "whisper_port",
        "translation_backend",
        "translation_host",
        "translation_port",
        "translation_prompt",
        "first_run_complete",
    ]
    for key in required:
        assert key in DEFAULT_CONFIG, f"Missing required key: {key}"


def test_default_config_no_dead_fields():
    """Config should not contain fields no code reads."""
    # word_timestamps / pause_threshold / chunk_duration / language were stored and
    # shown but never reached the code that transcribes or chunks audio.
    dead_fields = [
        "use_batched_pipeline",
        "batch_size",
        "word_timestamps",
        "pause_threshold",
        "chunk_duration",
        "language",
    ]
    for field in dead_fields:
        assert field not in DEFAULT_CONFIG, f"Dead field still in config: {field}"


def test_default_config_values_match_server():
    """Config defaults must match server hardcoded defaults."""
    assert DEFAULT_CONFIG["whisper_port"] == 5001
    assert DEFAULT_CONFIG["translation_port"] == 5000


def test_validate_port_valid():
    assert validate_port(5001) == 5001
    assert validate_port("8080") == 8080
    assert validate_port(1) == 1
    assert validate_port(65535) == 65535


def test_validate_port_invalid():
    assert validate_port(0, "test") is None
    assert validate_port(-1, "test") is None
    assert validate_port(70000, "test") is None
    assert validate_port("abc", "test") is None


def test_validate_host_valid():
    assert validate_host("127.0.0.1") == "127.0.0.1"
    assert validate_host("localhost") == "localhost"
    assert validate_host("my-server.local") == "my-server.local"


def test_validate_host_invalid():
    assert validate_host(None) is None
    assert validate_host("") is None
    assert validate_host("evil host; rm -rf /") is None


def test_save_and_load_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        cfg_file = Path(tmp) / "test_config.json"
        cfg = {**DEFAULT_CONFIG, "whisper_model": "tiny"}

        # Manually save
        cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Manually load
        loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert loaded["whisper_model"] == "tiny"
        assert loaded["whisper_port"] == 5001


def test_config_export_import_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = {**DEFAULT_CONFIG, "whisper_model": "small", "language": "zh"}
        export_path = Path(tmp) / "backup.json"

        # Export
        result = config_export(cfg, export_path)
        assert result is True
        assert export_path.exists()

        # Verify exported content
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        assert exported["whisper_model"] == "small"
        assert exported["language"] == "zh"
        # gguf_model_path should be stripped on export
        assert "gguf_model_path" not in exported


def test_an_exported_config_does_not_give_away_the_api_key(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "yume_config.json")
    monkeypatch.setattr(config, "_loaded", {})
    cfg = {**DEFAULT_CONFIG, "translation_api_key": "sk-secret", "whisper_model": "small"}
    config.save_config(cfg)
    backup = tmp_path / "backup.json"
    assert config_export(cfg, backup)
    assert "sk-secret" not in backup.read_text(encoding="utf-8")
    assert config_import(backup)["translation_api_key"] == "sk-secret"  # this PC's own key stays


def test_config_import_nonexistent():
    result = config_import("/nonexistent/path.json")
    assert result is None


def test_obsolete_keys_dropped_on_load(tmp_path, monkeypatch):
    import config

    f = tmp_path / "yume_config.json"
    f.write_text(json.dumps({"whisper_model": "small", "chunk_duration": 30, "word_timestamps": False}))
    monkeypatch.setattr(config, "CONFIG_FILE", f)
    cfg = config.load_config()
    assert cfg["whisper_model"] == "small"
    assert not any(k in cfg for k in config.OBSOLETE_KEYS)


def test_save_keeps_a_value_another_process_changed(tmp_path, monkeypatch):
    """The server saves a Whisper model switched from the popup; the CLI's
    stale copy of the config must not revert it on its next save."""
    import config

    f = tmp_path / "yume_config.json"
    f.write_text(json.dumps({"whisper_model": "tiny", "cookies_browser": "chrome"}))
    monkeypatch.setattr(config, "CONFIG_FILE", f)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    cli = config.load_config()
    f.write_text(json.dumps({"whisper_model": "large-v3-turbo", "cookies_browser": "chrome"}))  # the server
    cli["cookies_browser"] = "firefox"  # the CLI's own change
    config.save_config(cli)
    saved = json.loads(f.read_text())
    assert saved["whisper_model"] == "large-v3-turbo" and saved["cookies_browser"] == "firefox"
    cli["whisper_model"] = "small"  # changed here on purpose: this one wins
    config.save_config(cli)
    assert json.loads(f.read_text())["whisper_model"] == "small"


def _load(tmp_path, monkeypatch, data):
    import config

    f = tmp_path / "yume_config.json"
    f.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", f)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "_warned", set())
    return config.load_config()


def test_hand_edited_wrong_types_fall_back_to_the_defaults(tmp_path, monkeypatch, capsys):
    """A hand-edited config with a wrong value made `ports` show "None:abc in use",
    `autostart status` crash (int('soon')) and `serve` die with a ValueError."""
    cfg = _load(
        tmp_path,
        monkeypatch,
        {"whisper_port": "abc", "translation_port": 70000, "auto_stop_minutes": "soon", "whisper_host": None,
         "translation_host": "local host", "vocal_isolation": "yes", "whisper_model": 3, "first_run_complete": True},
    )  # fmt: skip
    assert cfg["whisper_port"] == DEFAULT_CONFIG["whisper_port"]
    assert cfg["translation_port"] == DEFAULT_CONFIG["translation_port"]
    assert cfg["auto_stop_minutes"] == DEFAULT_CONFIG["auto_stop_minutes"]
    assert cfg["whisper_host"] == cfg["translation_host"] == "127.0.0.1"
    assert cfg["vocal_isolation"] is True and cfg["whisper_model"] == DEFAULT_CONFIG["whisper_model"]
    assert cfg["first_run_complete"] is True  # valid values are kept
    out = capsys.readouterr().out
    assert "whisper_port" in out and "'abc'" in out and "5001" in out and "yume_config.json" in out


def test_numbers_written_as_text_are_accepted(tmp_path, monkeypatch, capsys):
    cfg = _load(tmp_path, monkeypatch, {"whisper_port": "5011", "auto_stop_minutes": "0", "translation_port": 5010.0})
    assert (cfg["whisper_port"], cfg["auto_stop_minutes"], cfg["translation_port"]) == (5011, 0, 5010)
    assert capsys.readouterr().out == ""


def test_valid_config_loads_unchanged_and_silently(tmp_path, monkeypatch, capsys):
    data = {**DEFAULT_CONFIG, "whisper_port": 6001, "auto_stop_minutes": 7.5, "translation_host": "my-pc.local"}
    assert _load(tmp_path, monkeypatch, data) == data
    assert capsys.readouterr().out == ""


def test_a_fixed_value_is_saved_over_the_bad_one(tmp_path, monkeypatch):
    import config

    cfg = _load(tmp_path, monkeypatch, {"whisper_port": "abc"})
    config.save_config(cfg)
    assert json.loads(config.CONFIG_FILE.read_text())["whisper_port"] == 5001


def test_a_bad_value_is_reported_once_per_process(tmp_path, monkeypatch, capsys):
    import config

    _load(tmp_path, monkeypatch, {"whisper_port": "abc"})
    config.load_config()
    assert capsys.readouterr().out.count("whisper_port") == 1


@pytest.mark.parametrize(
    "broken",
    [b'{"translation_prompt": "my own prompt",}', '{"translation_prompt": "caf\u00e9"}'.encode("cp1252")],
    ids=["a comma too many", "saved in the Windows code page"],
)
def test_a_config_yume_cannot_read_is_kept_when_it_saves(tmp_path, monkeypatch, capsys, broken):
    """One typo in a hand edit: Yume carried on with the defaults, and its next save
    (setup, the first menu choice) wrote them over every setting in the file."""
    import config

    f = tmp_path / "yume_config.json"
    f.write_bytes(broken)
    monkeypatch.setattr(config, "CONFIG_FILE", f)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    config.save_config(config.load_config())
    assert json.loads(f.read_text(encoding="utf-8"))["whisper_port"] == 5001
    assert [p.name for p in tmp_path.iterdir() if p.read_bytes() == broken] == ["yume_config.json.broken"]
    assert "yume_config.json.broken" in capsys.readouterr().out


def test_a_config_yume_repairs_is_not_called_unreadable(tmp_path, monkeypatch, capsys):
    import config

    f = tmp_path / "yume_config.json"
    f.write_text(r'{"gguf_model_path": "C:\Models\q.gguf"}'.replace("\\\\", "\\"), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", f)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    assert config.load_config()["gguf_model_path"] == r"C:\Models\q.gguf"
    out = capsys.readouterr().out
    assert "Auto-recovered" in out and "could not read" not in out and "yume_config.json.broken" in out


def test_copies_of_the_config_are_never_committed():
    """They hold everything the config does, a translation API key included."""
    ignored = (Path(__file__).parent.parent / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "yume_config.json*" in ignored


def test_a_config_saved_with_a_bom_is_read(tmp_path, monkeypatch, capsys):
    """PowerShell's `-Encoding utf8` and Notepad's "UTF-8 with BOM" start the file with
    a mark json refuses: every setting was replaced by its default."""
    import codecs

    import config

    f = tmp_path / "yume_config.json"
    monkeypatch.setattr(config, "CONFIG_FILE", f)
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)

    def write(path, text):
        path.write_bytes(codecs.BOM_UTF8 + text.encode())

    write(f, '{"whisper_model": "small"}')
    assert config.load_config()["whisper_model"] == "small"
    write(f, r'{"whisper_model": "D:\models\small"}')  # the backslash repair reads it again
    assert config.load_config()["whisper_model"] == r"D:\models\small"
    write(f, '{"whisper_model": "medium"}')  # changed by hand while Yume had the config open
    config.save_config({**config._loaded, "cookies_browser": "firefox"})
    assert json.loads(f.read_text(encoding="utf-8"))["whisper_model"] == "medium"
    write(tmp_path / "backup.json", '{"whisper_model": "tiny"}')
    assert config_import(tmp_path / "backup.json")["whisper_model"] == "tiny"
