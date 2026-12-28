"""Translation menus: backend, address, model, and a test sentence."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from yume.constants import (
    BACKEND_INFO,
    CHAT_PATH,
    DEFAULT_OLLAMA_MODEL,
    GGUF_DIR,
    GiB,
    ONLINE_BACKEND,
    backend_info,
    is_online,
    use_backend,
)
from yume.menus.hf_browser import browse_hf
from yume.menus.online import go_local, menu_online, redact_api_key
from yume.network import check_ollama_models, translator_address, translator_state, translator_word
from yume.online import client
from yume.ports import find_free_port, get_port_process, is_port_free
from yume.ui import C, ask_arrow, ask_input, ask_yn, bullet, error, header, info, pause, success, warn
from yume.utils import find_gguf_models


def _show_install_steps(cur: str, bi: dict) -> None:
    from yume.installers import install_llamacpp_python, install_ollama

    header(f"Install {bi.get('name', cur)}")
    print(f"\n  {C.BOLD}{bi.get('name', cur)}{C.RESET}\n  {bi.get('desc', '')}\n\n  {C.BOLD}Installation:{C.RESET}")
    for line in bi.get("inst", "").split("\n"):
        print(f"  {line}")
    if cur == "llamacpp":
        print()
        if ask_yn("Install llama-cpp-python now?"):
            install_llamacpp_python()
    elif cur == "ollama":
        print()
        if ask_yn("Auto-install Ollama now?"):
            install_ollama()
    pause()


def _menu_api_key(cfg: dict) -> None:
    from config import save_config

    header("Translation API Key")
    current = cfg.get("translation_api_key", "")
    masked = redact_api_key(current)
    info("Sent as Authorization: Bearer <key> to your translation server (e.g. llama-server --api-key).")
    info(f"Current: {C.CYAN + masked + C.RESET if masked else C.DIM + 'not set' + C.RESET}")
    ch = ask_arrow(
        "Options:",
        [
            ("Set API key", "Enter or replace the Bearer token"),
            ("Clear API key", "Remove the saved key"),
            ("Back", None),
        ],
        default=2 if masked else 0,
    )
    if ch == 0:
        key = "".join(ask_input("API key", "").splitlines()).strip()
        if key:
            cfg["translation_api_key"] = key
            save_config(cfg)
            success(f"API key saved ({redact_api_key(key)})")
        pause()
    elif ch == 1:
        cfg["translation_api_key"] = ""
        save_config(cfg)
        success("API key cleared.")
        pause()


def _menu_backend(cfg: dict) -> None:
    from config import DEFAULT_TRANSLATION_PORT

    while True:
        if is_online(cfg):
            menu_online(cfg)
            if is_online(cfg):
                return
        header("Translation Backend")
        cur = cfg.get("translation_backend", "llamacpp")
        bi = backend_info(cur)
        key = cfg.get("translation_api_key", "")
        masked = redact_api_key(key)
        info(f"Current: {C.BOLD}{bi.get('name', cur)}{C.RESET}")
        info(
            f"Address: {C.CYAN}{cfg.get('translation_host', '127.0.0.1')}:"
            f"{cfg.get('translation_port', DEFAULT_TRANSLATION_PORT)}{C.RESET}"
        )
        info(f"API key: {C.CYAN + masked + C.RESET if masked else C.DIM + 'not set' + C.RESET}")
        st = translator_state(cfg)
        word = translator_word(st, "not running")
        (success if word == "running" else warn)(f"Status: {word}")

        ch = ask_arrow(
            "Options:",
            [
                ("Change backend", "llama.cpp, Ollama, LM Studio, WebUI, Custom, or an online service"),
                ("Change address", f"Currently {cfg.get('translation_host')}:{cfg.get('translation_port')}"),
                ("API key", f"Currently {masked}" if masked else "Optional Bearer token (--api-key)"),
                ("Install instructions", f"How to set up {bi.get('name', cur)}"),
                ("Manage model", "Pull, change, browse, or download models"),
                ("Back", None),
            ],
            default=5,
        )
        if ch == -1 or ch == 5:
            return
        elif ch == 0:
            _select_backend(cfg)
        elif ch == 1:
            _change_addr(cfg, "translation")
        elif ch == 2:
            _menu_api_key(cfg)
        elif ch == 3:
            _show_install_steps(cur, bi)
        elif ch == 4:
            _manage_model(cfg)


def _select_backend(cfg: dict) -> None:
    from config import save_config

    header("Select Backend")
    keys = list(BACKEND_INFO.keys())
    opts = [(BACKEND_INFO[k]["name"], BACKEND_INFO[k]["desc"]) for k in keys]
    opts += [(ONLINE_BACKEND["name"], ONLINE_BACKEND["desc"]), ("Back", None)]
    cur = cfg.get("translation_backend", "llamacpp")
    di = keys.index(cur) if cur in keys else 0
    ch = ask_arrow("Choose:", opts, default=di)
    if ch == len(keys):
        menu_online(cfg)
        return
    if not 0 <= ch < len(keys):
        return
    bi = go_local(cfg, keys[ch])
    save_config(cfg)
    success(f"Backend: {bi['name']}  ({bi['dh']}:{bi['dp']})")
    print(f"\n  {C.BOLD}Installation:{C.RESET}")
    for line in bi["inst"].split("\n"):
        print(f"  {line}")
    pause()


def _ask_host(prefix: str, current: str) -> str:
    from config import validate_host

    if prefix == "whisper":
        # The Whisper server binds 127.0.0.1 only and rejects any other Host
        # header (DNS-rebinding defence); the extension can only reach localhost.
        info(f"{C.DIM}The Whisper server always runs on this computer (127.0.0.1) — only the port can change.{C.RESET}")
        return "127.0.0.1"
    host = validate_host(ask_input("Host", current))
    if host is None:
        warn(f"Keeping current host: {current}")
        return current
    return host


def _settle_busy_port(port: int, current: int, host: str) -> int:
    """The port to use when `port` may be taken: it, a free one, or the current one."""
    if is_port_free(port, host):
        return port
    pid, name = get_port_process(port)
    warn(f"Port {port} is in use by {name or 'unknown'} (PID {pid or '?'})")
    if ask_yn(f"Use port {port} anyway?", False):
        return port
    free = find_free_port(port + 1)
    if not free:
        return current
    info(f"Suggestion: port {free} is available")
    return free if ask_yn(f"Use {free} instead?") else current


def _change_addr(cfg: dict, prefix: str) -> None:
    from config import save_config, validate_port

    ch = cfg.get(f"{prefix}_host", "127.0.0.1")
    cp = cfg.get(f"{prefix}_port", 5000)
    print(f"\n  Current: {C.CYAN}{ch}:{cp}{C.RESET}\n")
    host = _ask_host(prefix, ch)
    raw_port = ask_input("Port", str(cp))
    port = validate_port(raw_port, f"{prefix.title()} port")
    # A busy port only matters for servers Yume starts itself (Whisper, llama.cpp);
    # Ollama / LM Studio are SUPPOSED to be listening on theirs.
    launches_it = prefix == "whisper" or cfg.get("translation_backend") == "llamacpp"
    if port is None:
        warn(f"Keeping current port: {cp}")
        port = cp
    elif port != cp and launches_it:
        port = _settle_busy_port(port, cp, host)
    cfg[f"{prefix}_host"] = host
    cfg[f"{prefix}_port"] = port
    save_config(cfg)
    success(f"Set to {host}:{port}")
    if prefix == "whisper" and port != cp:
        warn(f"Also set the Whisper port to {port} in the browser extension popup (Server Settings).")
    pause()


def _show_ollama_models(cfg: dict, active: str) -> None:
    from config import DEFAULT_OLLAMA_PORT

    models = check_ollama_models(
        cfg.get("translation_host", "127.0.0.1"), cfg.get("translation_port", DEFAULT_OLLAMA_PORT)
    )
    if models:
        print()
        info("Ollama models:")
        family = active.split(":")[0]
        for m in models:
            bullet(f"{m}{f' {C.GREEN}<- active{C.RESET}' if m == active or m.startswith(family) else ''}")


def _show_model_status(cfg: dict, ggufs: list) -> None:
    bk = cfg.get("translation_backend", "llamacpp")
    mdl = cfg.get("translation_model", "")
    gp = cfg.get("gguf_model_path", "")
    info(f"Backend: {C.BOLD}{backend_info(bk)['name']}{C.RESET}")
    if mdl:
        info(f"Model:   {C.BOLD}{mdl}{C.RESET}")
    if gp:
        info(f"GGUF:    {gp}")
    if ggufs:
        print()
        info(f"GGUF files in {GGUF_DIR}:")
        for f in ggufs:
            act = f" {C.GREEN}<- active{C.RESET}" if str(f) == gp else ""
            bullet(f"{f.name}  ({f.stat().st_size / GiB:.2f} GB){act}")
    if bk == "ollama":
        _show_ollama_models(cfg, mdl)


def _rename_model(cfg: dict, ggufs: list) -> None:
    from config import save_config

    name = ask_input("Model name", cfg.get("translation_model", ""))
    if name:
        cfg["translation_model"] = name
        save_config(cfg)
        success(f"Model: {name}")
    pause()


def _pull_model(cfg: dict, ggufs: list) -> None:
    from config import save_config
    from yume.installers import pull_ollama_model

    name = ask_input("Ollama model to pull", cfg.get("translation_model", "") or DEFAULT_OLLAMA_MODEL)
    if name and pull_ollama_model(name):  # starts Ollama if needed
        cfg["translation_model"] = name
        save_config(cfg)
    pause()


def _browse_hf(cfg: dict, ggufs: list) -> None:
    browse_hf(cfg)


def _select_gguf(cfg: dict, ggufs: list) -> None:
    from config import save_config

    if not ggufs:
        warn(f"No .gguf files in {GGUF_DIR}")
        pause()
        return
    opts = [(f"{f.name} ({f.stat().st_size / GiB:.2f} GB)", None) for f in ggufs] + [("Back", None)]
    ch = ask_arrow("Select:", opts, default=len(opts) - 1)
    if 0 <= ch < len(ggufs):
        cfg["gguf_model_path"] = str(ggufs[ch])
        success(f"Selected: {ggufs[ch].name}")
        if cfg["translation_backend"] != "llamacpp" and ask_yn("Switch to llama.cpp backend?"):
            use_backend(cfg, "llamacpp")
        # Other backends send translation_model with every request: it must stay theirs
        if cfg["translation_backend"] == "llamacpp":
            cfg["translation_model"] = ggufs[ch].stem
        save_config(cfg)
    pause()


def _manage_model(cfg: dict) -> None:
    while True:
        header("Manage Translation Model")
        ggufs = find_gguf_models()
        _show_model_status(cfg, ggufs)
        entries = [
            ("Change model name", "Enter model name manually", _rename_model),
            ("Pull Ollama model", "Download via ollama pull", _pull_model),
            ("Download GGUF from HuggingFace", "Browse repos and pick files", _browse_hf),
            ("Select local GGUF file", f"{len(ggufs)} file(s) in models/translation/", _select_gguf),
        ]
        ch = ask_arrow(
            "Options:", [(label, desc) for label, desc, _ in entries] + [("Back", None)], default=len(entries)
        )
        if not 0 <= ch < len(entries):
            return
        entries[ch][2](cfg, ggufs)


def _post_test_chat(url: str, body: dict, headers: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310
        return json.loads(resp.read())


def _test_messages(text: str) -> list[dict]:
    return [
        {"role": "system", "content": "You are a translation system. Output ONLY the English translation."},
        {"role": "user", "content": text},
    ]


def _ask_llm(url: str, model: str, text: str, api_key: str = "", backend: str = "") -> str:
    """One test sentence to the backend: the reply's text ("" when it has none)."""
    body: dict = {
        "messages": _test_messages(text),
        "max_tokens": 200,
        "temperature": 0.1,
        "stream": False,
    }
    if model:
        body["model"] = model
    if backend in ("llamacpp", "custom"):
        body["chat_template_kwargs"] = {"enable_thinking": False}
    headers = {"Content-Type": "application/json", "User-Agent": "Yume"}
    clean_key = "".join((api_key or "").splitlines()).strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"
    info("Waiting...")
    try:
        result = _post_test_chat(url, body, headers)
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        detail = detail or str(getattr(e, "reason", "") or "")
        if e.code == 400 and "chat_template_kwargs" in body and "chat_template_kwargs" in detail.lower():
            body.pop("chat_template_kwargs", None)
            result = _post_test_chat(url, body, headers)
        else:
            raise
    if result.get("choices"):
        return result["choices"][0].get("message", {}).get("content", "")
    return result.get("message", {}).get("content", "")


def _test_translation(cfg: dict) -> None:
    header("Test Translation")
    bk = cfg.get("translation_backend", "llamacpp")
    kind = "online" if is_online(cfg) else "translation"  # whose model and key
    m = cfg.get(f"{kind}_model", "")
    key = "".join((cfg.get(f"{kind}_api_key", "") or "").splitlines()).strip()
    address = translator_address(cfg)

    info(f"Backend: {backend_info(bk)['name']} ({address})")
    if m:
        info(f"Model: {m}")
    if key:
        info(f"API key: {redact_api_key(key)}")
    print()

    info("Checking server connectivity...")
    st = translator_state(cfg)
    if not st["up"]:
        if st.get("foreign"):
            error(f"Another program answers at {address}, not a translation server")
            info("Close that program, or change the port in Settings → Server addresses.")
            pause()
            return
        error(f"Server not reachable at {address}" + (f": {st['error']}" if st.get("error") else ""))
        if bk == "llamacpp":
            warn("Make sure you started Yume first (main menu → Start Yume)")
            info(f"{C.DIM}The translation server starts automatically when you launch.{C.RESET}")
        pause()
        return
    if st["data"].get("status") == "silent":
        warn(f"The program at {address} does not answer: a busy translator, or another program")
    else:
        success("Server reachable!")

    txt = ask_input("Test sentence (Japanese)", "\u4eca\u65e5\u306f\u3044\u3044\u5929\u6c17\u3067\u3059\u306d")
    info(f"Sending: {txt}")
    print()
    try:
        if is_online(cfg):
            info("Waiting...")
            tr = client().Online().chat(cfg["online_url"], key, m, _test_messages(txt), 200)
        else:
            url = f"http://{address}{CHAT_PATH}"  # noqa: S5332 — local LLM backend
            # llama-cpp-python serves one model; every other backend needs the name
            tr = _ask_llm(url, "" if bk == "llamacpp" else m, txt, api_key=key, backend=bk)
        if tr:
            print()
            success(f"Translation: {C.BOLD}{tr.strip()}{C.RESET}")
            print()
            success("Pipeline working!")
        else:
            warn("Got response but no translation text")
    except Exception as e:
        msg = str(e).replace(key, "[REDACTED]") if key else str(e)
        error(f"Failed: {msg}")
    pause()
