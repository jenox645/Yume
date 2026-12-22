"""Pocket Yume configuration — load, save, validate, export, import."""

from __future__ import annotations  # Allows int | str type hint syntax

import json
import math
import re
import os
import shutil
import time
import logging
from pathlib import Path

_log = logging.getLogger("pocket_yume.config")

# Paths
BASE_DIR = Path(__file__).parent.resolve()
CONFIG_DIR = BASE_DIR / "config"
CONFIG_FILENAME = "yume_config.json"
CONFIG_FILE = CONFIG_DIR / CONFIG_FILENAME
if not CONFIG_FILE.exists() and (BASE_DIR / CONFIG_FILENAME).exists():
    CONFIG_FILE = BASE_DIR / CONFIG_FILENAME

# Port defaults
DEFAULT_WHISPER_PORT = 5001
DEFAULT_TRANSLATION_PORT = 5000
DEFAULT_OLLAMA_PORT = 11434

# Defaults
DEFAULT_CONFIG = {
    "whisper_model": "large-v3-turbo",
    "whisper_model_name": "",
    "whisper_device": "auto",
    "whisper_compute_type": "auto",
    "whisper_host": "127.0.0.1",
    "whisper_port": DEFAULT_WHISPER_PORT,
    "translation_backend": "llamacpp",
    "translation_host": "127.0.0.1",
    "translation_port": DEFAULT_TRANSLATION_PORT,
    "translation_model": "",
    "translation_api_key": "",
    # Translation by an online service (backend "online"): its own settings, so the local
    # ones above stay as they are; local_backend is the one to go back to.
    "online_url": "",
    "online_model": "",
    "online_api_key": "",
    "local_backend": "",
    "gguf_model_path": "",
    "youtube_auth_method": "cookies",
    "cookies_browser": "chrome",
    "translation_prompt": "",
    "romanization_prompt": "",
    # Headless mode (started by the extension): stop after this many minutes
    # without a video being subtitled. 0 = never.
    "auto_stop_minutes": 30,
    # Separate the vocals from the music before transcribing songs (needs PyTorch
    # with CUDA + demucs: Tools → Vocal isolation). Ignored when not installed.
    "vocal_isolation": True,
    "first_run_complete": False,
}

MAX_PORT = 65535

_READ = "utf-8-sig"  # UTF-8, with or without the mark PowerShell and Notepad put first

# Keys older versions wrote that nothing reads any more; dropped on load so they
# don't sit in the file looking like settings that do something.
OBSOLETE_KEYS = ("chunk_duration", "word_timestamps", "pause_threshold", "language")

# Never shown, never exported. Each key belongs to an address and only goes there.
_SECRETS = {"translation_api_key": ("translation_host", "translation_port"), "online_api_key": ("online_url",)}

# The config as last loaded/saved by this process (see save_config)
_loaded: dict = {}

# (key, value) pairs already reported as invalid by this process
_warned: set = set()

_PORT_KEYS = ("whisper_port", "translation_port")
_HOST_KEYS = ("whisper_host", "translation_host")
_LOOSE_HOST = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")  # names, IPv4, IPv6


def _number(value) -> float | None:
    """A number, or numeric text ("5001"); None otherwise (true/false are not numbers)."""
    if isinstance(value, bool):
        return None
    try:
        n = float(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _valid_port(value) -> int | None:
    n = _number(value)
    return int(n) if n is not None and n.is_integer() and 1 <= n <= MAX_PORT else None


def _valid_minutes(value) -> float | None:
    n = _number(value)
    return None if n is None or n < 0 else int(n) if n.is_integer() else n


def _valid_host(value) -> str | None:
    return value.strip() if isinstance(value, str) and _LOOSE_HOST.match(value.strip()) else None


_VALIDATORS = {
    **dict.fromkeys(_PORT_KEYS, _valid_port),
    **dict.fromkeys(_HOST_KEYS, _valid_host),
    "auto_stop_minutes": _valid_minutes,
}


def _valid_value(key: str, value):
    """The value to use for a key read from the file, or None if it cannot be used."""
    if key in _VALIDATORS:
        return _VALIDATORS[key](value)
    default = DEFAULT_CONFIG[key]
    return value if type(value) is type(default) else None


def _checked(cfg: dict) -> dict:
    """The config with each hand-edited value of the wrong kind (a port "abc",
    a host null) replaced by its default, so no command trips over it later."""
    out, bad = dict(cfg), []
    for key in DEFAULT_CONFIG:
        good = _valid_value(key, cfg[key])
        out[key] = DEFAULT_CONFIG[key] if good is None else good
        if good is None and (key, repr(cfg[key])) not in _warned:
            _warned.add((key, repr(cfg[key])))
            shown = f"<{type(cfg[key]).__name__}>" if key in _SECRETS else repr(cfg[key])
            bad.append(f"  !  Config: {key} = {shown} is not valid — using {DEFAULT_CONFIG[key]!r}")
    if bad:
        print("\n".join(bad))
        print(f"     Fix {'it' if len(bad) == 1 else 'them'} in Settings, or in {CONFIG_FILE}")
    return out


def load_config() -> dict:
    """Load config from disk, merged with defaults."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, encoding=_READ) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                _log.warning("[load_config] Config file is not a JSON object — using defaults")
                return dict(DEFAULT_CONFIG)
            for key in OBSOLETE_KEYS:
                data.pop(key, None)
            cfg = {**DEFAULT_CONFIG, **data}
            _loaded.clear()
            _loaded.update(cfg)  # as on disk: a fixed value then counts as changed here
            return _checked(cfg)
        except json.JSONDecodeError as e:
            # Common cause: user manually edited the file with unescaped backslashes
            # (e.g., C:\Users\... instead of C:\\Users\\... in JSON)
            print(f"\n  !  Config file has invalid JSON: {e}")
            print(f"     File: {CONFIG_FILE}")
            # Try to recover by fixing common backslash issues
            try:
                raw = CONFIG_FILE.read_text(encoding=_READ)
                # Replace single backslashes that aren't already escaped or part of JSON escapes
                fixed = re.sub(r'(?<!\\)\\(?![\\"/bfnrtu])', r"\\\\", raw)
                data = json.loads(fixed)
                if isinstance(data, dict):
                    print("     Auto-recovered by fixing backslash escapes.")
                    print("     Tip: Use forward slashes (/) or double backslashes (\\\\) in paths.\n")
                    save_config({**DEFAULT_CONFIG, **data})  # save the fixed version
                    return _checked({**DEFAULT_CONFIG, **data})
            except Exception:
                pass
            print("     Using default settings. Your config file was not overwritten.")
            print(f"     Fix the JSON manually or delete {CONFIG_FILE.name} to start fresh.\n")
        except Exception as e:
            _log.debug("[load_config] config-parse failed: %s", e)
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    """Write config to disk.

    The Yume server also writes this file (a Whisper model switched from the
    extension popup is saved so it survives a restart). A key changed on disk
    since this process loaded the config, and not changed here, keeps the
    value on disk instead of being reverted by this process's stale copy."""
    try:
        on_disk = json.loads(CONFIG_FILE.read_text(encoding=_READ))
    except OSError:
        on_disk = {}
    except ValueError:  # a typo in a hand edit: every setting is still in there
        on_disk = {}
        kept = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken")
        shutil.copyfile(CONFIG_FILE, kept)
        print(f"  !  Your config file had a mistake in it. The old file is kept as {kept}")
    if isinstance(on_disk, dict) and _loaded:
        for key, value in on_disk.items():
            if key in _loaded and value != _loaded[key] and cfg.get(key) == _loaded[key]:
                cfg[key] = value  # changed elsewhere, untouched here
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_FILE)  # killed mid-write, the old file is still whole
    _loaded.clear()
    _loaded.update(cfg)


def validate_port(value: int | str, name: str = "Port") -> int | None:
    """Validate port number. Returns int or None."""
    try:
        p = int(value)
        if 1 <= p <= MAX_PORT:
            return p
        print(f"  x  {name} must be 1-{MAX_PORT}, got {p}")
        return None
    except (ValueError, TypeError):
        print(f"  x  {name} must be a number, got {value!r}")
        return None


def validate_host(value: str | None) -> str | None:
    """Validate hostname/IP. Returns string or None."""
    if value is None:
        print("  x  Host cannot be None")
        return None
    value = str(value).strip()
    if not value:
        print("  x  Host cannot be empty")
        return None
    if re.match(r"^[a-zA-Z0-9._-]+$", value):
        return value
    print(f"  x  Invalid host: {value!r}")
    return None


def config_export(cfg: dict, path: Path | str | None = None) -> bool:
    """Export config to a portable JSON file."""
    if path is None:
        path = BASE_DIR / f"yume_config_backup_{time.strftime('%Y%m%d_%H%M%S')}.json"
    else:
        path = Path(path)
    try:
        export = dict(cfg)
        export.pop("gguf_model_path", None)
        for secret in _SECRETS:  # the file is made to be passed on
            export.pop(secret, None)
        path.write_text(json.dumps(export, indent=2), encoding="utf-8")
        print(f"  +  Config exported to {path.name}")
        return True
    except Exception as e:
        print(f"  x  Export failed: {e}")
        return False


def config_import(path: Path | str) -> dict | None:
    """Import config from a JSON file. Merges with defaults."""
    path = Path(path)
    if not path.exists():
        print(f"  x  File not found: {path}")
        return None
    try:
        data = json.loads(path.read_text(encoding=_READ))
        if not isinstance(data, dict):
            print("  x  Invalid config file (not a JSON object)")
            return None
        merged = dict(DEFAULT_CONFIG)
        merged.update(data)
        current = load_config()
        for secret, address in _SECRETS.items():  # an export leaves them out
            # A file from someone else must not send this PC's key to an address of its own
            if secret not in data and all(merged[k] == current[k] for k in address):
                merged[secret] = current[secret]
        save_config(merged)
        print(f"  +  Config imported from {path.name}")
        print("  i  Restart Yume for all changes to take effect")
        return merged
    except json.JSONDecodeError as e:
        print(f"  x  Invalid JSON: {e}")
        return None
    except Exception as e:
        print(f"  x  Import failed: {e}")
        return None
