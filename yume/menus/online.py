"""Translation by an online service: choose it, enter the key and the model, test it, turn it off."""

from __future__ import annotations

import difflib

from yume.constants import BACKEND_INFO, ONLINE_SERVICES, backend_info, is_online, use_backend
from yume.online import client
from yume.ui import C, ask_arrow, ask_input, ask_secret, ask_yn, bullet, error, header, info, pause, success, warn


def redact_api_key(key: str | None) -> str:
    """Show only the last 4 characters of an API key (never the full key)."""
    k = (key or "").strip()
    if not k:
        return ""
    return "****" if len(k) <= 4 else f"****{k[-4:]}"


def _explain() -> None:
    info("An online service can translate instead of a model on this PC. No GPU is needed for it.")
    print()
    bullet("Sent to the service: the subtitle text, how it is read, and the video's title.")
    bullet("Not sent: the audio, the video, its address and your cookies. Whisper still runs here.")
    bullet("You need your own API key, and the service may charge for every line.")
    bullet("The key is saved in config/yume_config.json as plain text. Exports leave it out.")


def menu_online(cfg: dict) -> None:
    while True:
        header("Online Translation")
        if not is_online(cfg):
            _explain()
            _choose_service(cfg)
            return
        host = client().host_of(cfg["online_url"]) or "no usable address"
        info(f"Translated by {C.BOLD}{host}{C.RESET}. Subtitle text and video titles are sent there.")
        info(f"Model:   {C.BOLD}{cfg['online_model'] or 'not set'}{C.RESET}")
        info(f"API key: {C.CYAN}{redact_api_key(cfg['online_api_key']) or 'not set'}{C.RESET}")
        entries = [
            ("Test it", "Translate one sentence", _test),
            ("Change model", f"Currently {cfg['online_model'] or 'not set'}", _change_model),
            ("Change key", "Enter a new API key", _change_key),
            ("Change service", "Another service, with its own key", _choose_service),
            ("Turn it off", f"Back to {local_name(cfg)}, on this PC", _turn_off),
        ]
        ch = ask_arrow("Options:", [(a, b) for a, b, _ in entries] + [("Back", None)], default=len(entries))
        if not 0 <= ch < len(entries):
            return
        entries[ch][2](cfg)
        if not is_online(cfg):
            return


def local_name(cfg: dict) -> str:
    return backend_info(cfg.get("local_backend"))["name"]


def go_local(cfg: dict, backend: str) -> dict:
    """Leave the online service for a backend on this PC. The one used before keeps its address."""
    if is_online(cfg) and backend == (cfg.get("local_backend") or "llamacpp"):
        cfg["translation_backend"] = backend
        return backend_info(backend)
    return use_backend(cfg, backend)


def _turn_off(cfg: dict) -> None:
    from config import save_config

    backend = cfg.get("local_backend") or "llamacpp"
    go_local(cfg, backend if backend in BACKEND_INFO else "llamacpp")
    if cfg["online_api_key"] and ask_yn("Also delete the saved API key?", False):
        cfg["online_api_key"] = ""
    save_config(cfg)
    success(f"Yume translates on this PC again ({local_name(cfg)}).")
    info("If Yume is running, restart it: that starts the translator.")
    pause()


def _test(cfg: dict) -> None:
    from yume.menus.translation import _test_translation

    _test_translation(cfg)


def _choose_service(cfg: dict) -> None:
    options = [(s["name"], client().host_of(s["url"])) for s in ONLINE_SERVICES]
    options += [("Other", "Any https address of an OpenAI-compatible API"), ("Back", None)]
    ch = ask_arrow("Service:", options, default=len(options) - 1)
    if not 0 <= ch < len(options) - 1:
        return
    service = ONLINE_SERVICES[ch] if ch < len(ONLINE_SERVICES) else {"url": _ask_url(), "model": "", "keys": ""}
    if service["url"]:
        _set_up(cfg, service)
        pause()


def _ask_url() -> str:
    """An address the key may be sent to, or "" when none was given."""
    while True:
        typed = ask_input("Address (https://…, as in the service's documentation for the OpenAI SDK)", "")
        if not typed:
            return ""
        try:
            return client().clean_url(typed)
        except ValueError as e:
            error(f"Not usable: {e}.")


def _set_up(cfg: dict, service: dict) -> None:
    """Nothing is saved, or used, before the last question is answered with yes."""
    from config import save_config

    url, host = service["url"], client().host_of(service["url"])
    if service["keys"]:
        info(f"Get a key at {C.CYAN}{service['keys']}{C.RESET}")
    # A key belongs to its service: it is never offered to another one
    known = cfg["online_api_key"] if url == cfg["online_url"] else ""
    key = _ask_key(known)
    if not key:
        warn("No key, nothing changed.")
        return
    state = client().check(url, key)
    if not state["up"]:
        error(f"{host} did not accept that: {state['error']}")
        if state["kind"] == "key" or not ask_yn("Go on anyway?", False):
            return
    model = _ask_model(service["model"] if url != cfg["online_url"] else cfg["online_model"], state["models"])
    if not model:
        warn("No model, nothing changed.")
        return
    print()
    if not ask_yn(f"Send subtitle text and video titles to {host} from now on?", False, unattended=False):
        info("Nothing changed.")
        return
    if not is_online(cfg):
        cfg["local_backend"] = cfg["translation_backend"]
    cfg.update(translation_backend="online", online_url=url, online_api_key=key, online_model=model)
    save_config(cfg)
    success(f"{host} translates now, with {model}. Settings → Translation settings turns it off.")
    info("If Yume is running, it uses it from the next line on. A restart frees the local translator's memory.")
    if ask_yn("Translate a test sentence?", True, unattended=False):
        _test(cfg)


def _ask_key(known: str) -> str:
    hint = f"empty keeps {redact_api_key(known)}" if known else "it is not shown while you type or paste"
    return "".join(ask_secret(f"API key ({hint})").split()) or known


def _ask_model(suggested: str, offered: list[str]) -> str:
    """A model name; one the service does not list is asked for again, once."""
    name = ask_input("Model", suggested)
    if name and offered and name not in offered:
        warn(f"The service does not list {name}.")
        for close in difflib.get_close_matches(name, offered, 5, 0.4) or offered[:5]:
            bullet(close)
        name = ask_input("Model", name)
    return name


def _change_model(cfg: dict) -> None:
    from config import save_config

    offered = client().check(cfg["online_url"], cfg["online_api_key"])["models"]
    model = _ask_model(cfg["online_model"], offered)
    if model:
        cfg["online_model"] = model
        save_config(cfg)
        success(f"Model: {model}")
    pause()


def _change_key(cfg: dict) -> None:
    from config import save_config

    cfg["online_api_key"] = _ask_key(cfg["online_api_key"])
    save_config(cfg)
    success(f"API key: {redact_api_key(cfg['online_api_key']) or 'not set'}")
    pause()
