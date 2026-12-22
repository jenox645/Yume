"""Interactive menus driven with scripted answers and a fake server."""

from __future__ import annotations

import json
import sys
import types
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import yume.benchmark  # noqa: E402
import yume.menus.blacklist as bl_menu  # noqa: E402
import yume.menus.server as srv  # noqa: E402
import yume.menus.whisper_model as wm  # noqa: E402

MODELS = [name for name, *_ in yume.benchmark.WHISPER_MODELS_INFO]


class WhisperMenu:
    """_menu_whisper_model with a fake server (`stats` None = server down)."""

    def __init__(self, choice, *, stats=None, inputs=(), switch=None):
        self.choice = choice
        self.stats = stats
        self.inputs = list(inputs)
        self.switch = switch if switch is not None else {"model": "switched"}
        self.posts: list[dict] = []
        self.saved = MagicMock()
        self.said: list[str] = []
        self.options: list = []
        self.default = None

    def _arrow(self, prompt, opts, default=0, **kw):
        self.options, self.default = opts, default
        return self.choice

    def _post(self, h, p, path, body, timeout=0):
        self.posts.append(body)
        return self.switch

    def go(self, cfg):
        say = lambda msg="", *a, **k: self.said.append(str(msg))  # noqa: E731
        fakes = {
            "_server_get": lambda h, p, path: self.stats,
            "_server_post": self._post,
            "ask_arrow": self._arrow,
            "header": MagicMock(),
            "pause": MagicMock(),
            "info": say,
            "warn": say,
            "error": say,
            "success": say,
        }
        with ExitStack() as stack:
            for name, fake in fakes.items():
                stack.enter_context(patch.object(wm, name, fake))
            stack.enter_context(patch("builtins.input", side_effect=self.inputs))
            stack.enter_context(patch.object(yume.benchmark, "_is_whisper_model_cached", lambda m: m == "small"))
            stack.enter_context(patch("config.save_config", self.saved))
            wm._menu_whisper_model(cfg)
        return self


def _cfg(model="small"):
    return {"whisper_host": "127.0.0.1", "whisper_port": 5001, "whisper_model": model}


def test_offline_switch_only_changes_the_config():
    cfg = _cfg()
    m = WhisperMenu(MODELS.index("medium")).go(cfg)
    assert cfg["whisper_model"] == "medium"
    assert m.posts == []
    m.saved.assert_called_once()
    assert any("applies on next launch" in s for s in m.said)


def test_online_switch_asks_the_server():
    cfg = _cfg()
    m = WhisperMenu(MODELS.index("medium"), stats={"model": "small", "device": "cuda"}, switch={"model": "medium"})
    m.go(cfg)
    assert m.posts == [{"model": "medium"}]
    assert cfg["whisper_model"] == "medium"


def test_a_failed_switch_keeps_the_config():
    cfg = _cfg()
    m = WhisperMenu(MODELS.index("medium"), stats={"model": "small"}, switch={"error": "CUDA out of memory"}).go(cfg)
    assert cfg["whisper_model"] == "small"
    m.saved.assert_not_called()
    assert any("CUDA out of memory" in s for s in m.said)


def test_the_active_model_is_preselected_and_tagged():
    m = WhisperMenu(len(MODELS) + 1, stats={"model": "small"}).go(_cfg())  # Back
    assert m.default == MODELS.index("small")
    label, hint = m.options[MODELS.index("small")]
    assert hint == "active" and "[downloaded]" in label
    assert "[not downloaded]" in m.options[MODELS.index("medium")][0]


def test_choosing_the_active_model_changes_nothing():
    cfg = _cfg()
    m = WhisperMenu(MODELS.index("small")).go(cfg)
    m.saved.assert_not_called()
    assert any("Already active" in s for s in m.said)


def test_custom_model_folder_with_a_friendly_name(tmp_path):
    for f in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
        (tmp_path / f).write_text("x")
    cfg = _cfg()
    WhisperMenu(len(MODELS), inputs=[f'"{tmp_path}"', "My Whisper"]).go(cfg)
    assert cfg["whisper_model"] == str(tmp_path.resolve())
    assert cfg["whisper_model_name"] == "My Whisper"


def test_custom_model_folder_missing_files_is_refused(tmp_path):
    (tmp_path / "model.bin").write_text("x")
    cfg = _cfg()
    m = WhisperMenu(len(MODELS), inputs=[str(tmp_path)]).go(cfg)
    assert cfg["whisper_model"] == "small"
    assert any("missing: config.json, tokenizer.json, vocabulary.txt" in s for s in m.said)


def test_custom_model_cancel_and_bad_folder(tmp_path):
    cfg = _cfg()
    WhisperMenu(len(MODELS), inputs=[""]).go(cfg)
    m = WhisperMenu(len(MODELS), inputs=[str(tmp_path / "nope")]).go(cfg)
    assert cfg["whisper_model"] == "small"
    assert any("Directory not found" in s for s in m.said)


def test_an_active_custom_model_shows_its_name():
    cfg = {**_cfg(str(Path("D:/models/ft-whisper"))), "whisper_model_name": "Fine-tuned"}
    m = WhisperMenu(len(MODELS) + 1).go(cfg)
    assert m.default == len(MODELS)  # the custom entry
    assert m.options[len(MODELS)][1] == "active"
    assert any("Fine-tuned" in s for s in m.said)


# ── Settings menu ─────────────────────────────────────────────────────────────

import yume.menus.settings as st  # noqa: E402

SUBMENUS = ["_set_whisper", "_menu_backend", "_set_addrs", "_menu_translation_prompt",
            "_menu_romanization_prompt", "_menu_yt_auth", "menu_one_click"]  # fmt: skip
BACK = 10


SETTINGS_CFG = {
    "whisper_model": "small", "whisper_device": "auto", "whisper_compute_type": "auto",
    "whisper_host": "127.0.0.1", "whisper_port": 5001, "translation_host": "127.0.0.1",
    "translation_port": 5000, "youtube_auth_method": "cookies", "translation_backend": "ollama",
}  # fmt: skip


def settings(choices, cfg=None, *, inputs=(), yns=(), backups=(), gpu=None, imported=None):
    cfg = cfg or dict(SETTINGS_CFG)
    rows: list = []
    calls = {name: MagicMock() for name in SUBMENUS}
    fakes = {
        "ask_arrow": MagicMock(side_effect=list(choices)),
        "ask_input": MagicMock(side_effect=list(inputs)),
        "ask_yn": MagicMock(side_effect=list(yns)),
        "header": MagicMock(),
        "pause": MagicMock(),
        "info": MagicMock(),
        "bullet": MagicMock(),
        "success": MagicMock(),
        "table": lambda headers, r, **kw: rows.append(r),
        "detect_gpu": lambda: gpu or {"has_nvidia": True, "vram_mb": 12288},
        "_one_click_label": lambda cfg: "on",
        **calls,
    }
    exported, imports, saved = MagicMock(), MagicMock(return_value=imported), MagicMock()
    with ExitStack() as stack:
        for name, fake in fakes.items():
            stack.enter_context(patch.object(st, name, fake))
        stack.enter_context(patch.object(st, "BASE_DIR", MagicMock(glob=lambda pat: list(backups))))
        stack.enter_context(patch("config.config_export", exported))
        stack.enter_context(patch("config.config_import", imports))
        stack.enter_context(patch("config.save_config", saved))
        st.settings_menu(cfg)
    return types.SimpleNamespace(cfg=cfg, rows=rows, calls=calls, exported=exported, imports=imports, saved=saved)


def test_each_entry_opens_its_submenu():
    r = settings([*range(len(SUBMENUS)), BACK])
    for name in SUBMENUS:
        r.calls[name].assert_called_once()


def test_esc_leaves():
    r = settings([-1])
    assert not any(m.called for m in r.calls.values())


def test_auto_device_and_precision_are_resolved_for_display():
    rows = settings([BACK]).rows[0]
    assert "cuda" in rows[1][1] and "float16 (auto)" in rows[1][1]
    rows = settings([BACK], gpu={"has_nvidia": False}).rows[0]
    assert rows[1][1] == "cpu (auto) / int8 (auto)"
    assert rows[8][1] == "cookies (chrome)"


def test_amd_shows_the_cpu_and_the_precision_that_really_runs():
    amd = {"has_nvidia": False, "has_amd": True, "vram_mb": 8192}
    with patch("yume.whisper_cpp.server_path", return_value=None):
        assert settings([BACK], gpu=amd).rows[0][1][1] == "cpu (auto) / int8 (auto)"
        cfg = {**SETTINGS_CFG, "whisper_compute_type": "float16"}
        assert settings([BACK], cfg, gpu=amd).rows[0][1][1] == "cpu (auto) / int8 (float16 needs CUDA)"


def test_amd_with_whisper_cpp_shows_vulkan():
    amd = {"has_nvidia": False, "has_amd": True, "vram_mb": 8192}
    with patch("yume.whisper_cpp.server_path", return_value=Path("whisper-server")):
        shown = settings([BACK], gpu=amd).rows[0][1][1]
    assert "vulkan" in shown and "q5 (auto)" in shown


def test_export_and_import_from_a_listed_backup():
    backups = [Path("yume_config_backup_2.json"), Path("yume_config_backup_1.json")]
    r = settings([7, 8, BACK], inputs=["2"], backups=backups, imported={"whisper_model": "medium"})
    r.exported.assert_called_once()
    r.imports.assert_called_once_with(backups[1])
    assert r.cfg["whisper_model"] == "medium"


def test_import_from_a_typed_path():
    r = settings([8, BACK], inputs=["D:/my.json"], backups=[Path("yume_config_backup_1.json")], imported={"x": 1})
    r.imports.assert_called_once_with("D:/my.json")
    assert r.cfg["x"] == 1
    r = settings([8, BACK], inputs=["D:/my.json"])  # no backups: asks for a path
    r.imports.assert_called_once_with("D:/my.json")


def test_reset_only_when_confirmed():
    r = settings([9, BACK], yns=[False])
    r.saved.assert_not_called()
    r = settings([9, BACK], yns=[True])
    r.saved.assert_called_once()
    from config import DEFAULT_CONFIG

    assert r.cfg["first_run_complete"] is True
    assert r.cfg["whisper_model"] == DEFAULT_CONFIG["whisper_model"]
    assert r.cfg["translation_backend"] == DEFAULT_CONFIG["translation_backend"]


# ── Translation model manager ─────────────────────────────────────────────────

import yume.installers  # noqa: E402
import yume.menus.tools as tools  # noqa: E402
import yume.menus.translation as translation  # noqa: E402
from yume.menus.one_click import cli_one_click  # noqa: E402


def manage(choices, cfg, *, inputs=(), yns=(), ggufs=()):
    pulled, browsed, saved = [], MagicMock(), MagicMock()
    fakes = {
        "ask_arrow": MagicMock(side_effect=list(choices)),
        "ask_input": MagicMock(side_effect=list(inputs)),
        "ask_yn": MagicMock(side_effect=list(yns)),
        "header": MagicMock(),
        "pause": MagicMock(),
        "info": MagicMock(),
        "bullet": MagicMock(),
        "success": MagicMock(),
        "warn": MagicMock(),
        "find_gguf_models": lambda: list(ggufs),
        "check_ollama_models": lambda h, p: ["qwen2.5:7b"],
        "browse_hf": browsed,
    }
    with ExitStack() as stack:
        for name, fake in fakes.items():
            stack.enter_context(patch.object(translation, name, fake))
        stack.enter_context(patch.object(yume.installers, "pull_ollama_model", lambda m: pulled.append(m) or True))
        stack.enter_context(patch("config.save_config", saved))
        translation._manage_model(cfg)
    return types.SimpleNamespace(cfg=cfg, pulled=pulled, browsed=browsed, saved=saved)


def test_model_manager_rename_and_pull():
    r = manage(
        [0, 1, 4],
        {"translation_backend": "ollama", "translation_model": "qwen2.5:7b"},
        inputs=["gemma3:12b", "gemma3:12b"],
    )
    assert r.cfg["translation_model"] == "gemma3:12b"
    assert r.pulled == ["gemma3:12b"]


def test_model_manager_select_a_gguf_and_switch_to_llamacpp(tmp_path):
    a, b = tmp_path / "a.gguf", tmp_path / "qwen-7b.gguf"
    a.write_bytes(b"x")
    b.write_bytes(b"xx")
    cfg = {"translation_backend": "ollama", "translation_host": "10.0.0.2", "translation_port": 11434}
    manage([3, 1, 4], cfg, yns=[True], ggufs=[a, b])
    assert (cfg["gguf_model_path"], cfg["translation_model"]) == (str(b), "qwen-7b")
    assert (cfg["translation_backend"], cfg["translation_host"], cfg["translation_port"]) == (
        "llamacpp",
        "127.0.0.1",
        5000,
    )


def test_selecting_a_gguf_keeps_the_model_of_a_backend_that_stays(tmp_path):
    gguf = tmp_path / "qwen-7b.gguf"
    gguf.write_bytes(b"x")
    cfg = {"translation_backend": "ollama", "translation_model": "qwen2.5:7b"}
    manage([3, 0, 4], cfg, yns=[False], ggufs=[gguf])
    assert (cfg["gguf_model_path"], cfg["translation_model"]) == (str(gguf), "qwen2.5:7b")


def test_model_manager_without_ggufs_and_browse():
    r = manage([3, 2, -1], {"translation_backend": "llamacpp"})
    r.browsed.assert_called_once()
    r.saved.assert_not_called()


# ── HuggingFace browser ───────────────────────────────────────────────────────

import yume.menus.hf_browser as hf  # noqa: E402

GB = 1024**3
FILES = [
    {"name": "qwen-q8_0.gguf", "bytes": int(8.1 * GB), "sha256": "a"},
    {"name": "qwen-q4_k_m.gguf", "bytes": int(4.4 * GB), "sha256": "b"},
    {"name": "qwen-q2_k.gguf", "bytes": int(3.0 * GB), "sha256": "c"},
    {"name": "qwen-f16-00001-of-00002.gguf", "bytes": 8 * GB},
    {"name": "qwen-f16-00002-of-00002.gguf", "bytes": 7 * GB},
]


def browse(choices, cfg, *, yns=(), inputs=(), files=FILES, vram_mb=8192, download_ok=True):
    prompts, downloads = [], []

    def arrow(prompt, opts, default=0, **kw):
        prompts.append((prompt, opts, default))
        ch = choices.pop(0)
        return default if ch == "default" else ch

    fakes = {
        "ask_arrow": arrow,
        "ask_input": MagicMock(side_effect=list(inputs)),
        "ask_yn": MagicMock(side_effect=list(yns)),
        "header": MagicMock(),
        "pause": MagicMock(),
        "info": MagicMock(),
        "warn": MagicMock(),
        "error": MagicMock(),
        "success": MagicMock(),
        "detect_gpu": lambda: {"has_nvidia": vram_mb > 0, "vram_mb": vram_mb, "name": "GPU"},
        "hf_list_gguf": lambda repo: list(files),
        "hf_download": lambda repo, part, sha: downloads.append((repo, part, sha)) or download_ok,
    }
    with ExitStack() as stack:
        for name, fake in fakes.items():
            stack.enter_context(patch.object(hf, name, fake))
        stack.enter_context(patch("config.save_config"))
        hf.browse_hf(cfg)
    return types.SimpleNamespace(cfg=cfg, prompts=prompts, downloads=downloads)


def test_hf_recommends_the_largest_q4_that_fits_and_downloads_it():
    cfg = {"translation_backend": "llamacpp"}
    r = browse([0, "default"], cfg, yns=[True])  # repo 0, then the preselected file
    _prompt, opts, default = r.prompts[1]
    labels = [label for label, _ in opts]
    assert "★ recommended" in labels[default] and labels[default].startswith("qwen-q4_k_m.gguf")
    assert "too large" in labels[-2]  # the 15 GB f16, both parts as one entry
    assert "2 files" in labels[-2]
    assert r.downloads == [("tencent/Hy-MT2-7B-GGUF", "qwen-q4_k_m.gguf", "b")]
    assert cfg["gguf_model_path"].endswith("qwen-q4_k_m.gguf") and cfg["translation_model"] == "qwen-q4_k_m.gguf"


def test_hf_split_model_downloads_every_part_and_offers_llamacpp():
    cfg = {"translation_backend": "ollama"}
    browse([0, 3], cfg, yns=[True, True])  # entry 3: the f16 in two parts
    assert cfg["gguf_model_path"].endswith("qwen-f16-00001-of-00002.gguf")
    assert cfg["translation_backend"] == "llamacpp"


def test_hf_failed_part_stops_and_keeps_the_config():
    cfg = {"translation_backend": "llamacpp"}
    r = browse([0, 3], cfg, yns=[True], download_ok=False)
    assert len(r.downloads) == 1 and "gguf_model_path" not in cfg


def test_hf_other_repo_cpu_mode_and_back():
    cfg = {"translation_backend": "llamacpp"}
    n = len(hf._HF_RECOMMENDED_REPOS)
    r = browse([n, 4, n + 1], cfg, inputs=["me/my-GGUF"], vram_mb=0)  # other repo, Back from files, Back
    labels = [label for label, _ in r.prompts[1][1]]
    assert not any("fits" in lbl or "too large" in lbl for lbl in labels)  # no GPU: no fit tags
    assert "★ recommended" in labels[1]  # largest Q4_K_M; on CPU everything "fits"
    assert r.downloads == []


def test_hf_repo_without_ggufs():
    r = browse([0, len(hf._HF_RECOMMENDED_REPOS) + 1], {"translation_backend": "llamacpp"}, files=[])
    assert len(r.prompts) == 2  # back at the repo list


# ── Blacklist: menu and `blacklist` command, server up or down ───────────────


class Blacklist:
    """The server's list (`server` None = server down: config/blacklist.json in tmp)."""

    def __init__(self, tmp_path, server=None, saved_file=()):
        self.server = None if server is None else list(server)
        self.file = tmp_path / "blacklist.json"
        if saved_file:
            self.file.write_text(json.dumps(list(saved_file)), encoding="utf-8")
        self.said: list[str] = []

    def _get(self, h, p, path):
        return {"blacklist": list(self.server)} if self.server is not None else None

    def _post(self, h, p, path, body, **kw):
        assert path == "/blacklist/update"
        self.server = list(body["blacklist"])
        return {"success": True}

    def saved(self):
        return self.server if self.server is not None else json.loads(self.file.read_text(encoding="utf-8"))

    def run(self, fn, *args, choices=(), inputs=(), yns=()):
        say = lambda msg="", *a, **k: self.said.append(str(msg))  # noqa: E731
        fakes = {
            "_server_get": self._get,
            "_server_post": self._post,
            "_bl_file": lambda: self.file,
            "ask_arrow": MagicMock(side_effect=list(choices)),
            "ask_input": MagicMock(side_effect=list(inputs)),
            "ask_yn": MagicMock(side_effect=list(yns)),
            "header": MagicMock(),
            "pause": MagicMock(),
            **{n: say for n in ("info", "warn", "error", "success", "bullet")},
        }
        with ExitStack() as stack:
            for name, fake in fakes.items():
                stack.enter_context(patch.object(bl_menu, name, fake))
            fn({"whisper_host": "127.0.0.1", "whisper_port": 5001}, *args)
        return self


def test_an_unknown_autostart_command_exits_2():
    with patch("yume.menus.one_click.error") as said, pytest.raises(SystemExit) as e:
        cli_one_click({}, ["onn"])
    assert e.value.code == 2
    said.assert_called_once()


def test_blacklist_command_add_remove_clear_on_the_server(tmp_path):
    b = Blacklist(tmp_path, server=["Subscribe"])
    b.run(bl_menu.cli_blacklist, ["add", "Thank", "you"])
    assert b.saved() == ["Subscribe", "Thank you"]
    b.run(bl_menu.cli_blacklist, ["add", "thank you"])
    assert b.saved() == ["Subscribe", "Thank you"] and any("Already blocked" in s for s in b.said)
    b.run(bl_menu.cli_blacklist, ["rm", "SUBSCRIBE"])
    assert b.saved() == ["Thank you"]
    b.run(bl_menu.cli_blacklist, ["clear"])
    assert b.saved() == []


def test_blacklist_command_edits_the_saved_file_when_the_server_is_down(tmp_path):
    b = Blacklist(tmp_path, saved_file=["Subscribe"])
    b.run(bl_menu.cli_blacklist, ["add", "Thanks"])
    assert b.saved() == ["Subscribe", "Thanks"]
    b.run(bl_menu.cli_blacklist, ["list"])
    assert any("server not running" in s for s in b.said)
    b.run(bl_menu.cli_blacklist, ["remove", "nope"])
    assert any("Not in blacklist" in s for s in b.said)


def test_blacklist_menu_add_remove_clear(tmp_path):
    b = Blacklist(tmp_path, server=["Subscribe"])
    b.run(bl_menu._menu_blacklist, choices=[0, 3], inputs=["Thank you"])
    assert b.saved() == ["Subscribe", "Thank you"]
    b.run(bl_menu._menu_blacklist, choices=[1, 0, 3])  # remove the first
    assert b.saved() == ["Thank you"]
    b.run(bl_menu._menu_blacklist, choices=[2, 3], yns=[False])
    assert b.saved() == ["Thank you"]
    b.run(bl_menu._menu_blacklist, choices=[2, 3], yns=[True])
    assert b.saved() == []


def test_blacklist_menu_offline_and_back_from_remove(tmp_path):
    items = [f"phrase {i}" for i in range(25)]
    b = Blacklist(tmp_path, saved_file=items)
    b.run(bl_menu._menu_blacklist, choices=[1, 20, 3])  # index 20 is "Back" (20 shown), not phrase 20
    assert b.saved() == items
    assert any("Server not running" in s for s in b.said)


def test_blacklist_menu_ignores_case_like_the_command(tmp_path):
    b = Blacklist(tmp_path, server=["Subscribe"])
    b.run(bl_menu._menu_blacklist, choices=[0, 3], inputs=["subscribe"])  # the menu used to add it twice
    assert b.saved() == ["Subscribe"] and "Already blocked" in b.said


def test_tools_menu_opens_each_tool_once():
    names = ["_menu_ytdlp", "_menu_ffmpeg", "_menu_deno", "_menu_backend", "_menu_llama_server", "_vocals_menu",
             "browse_hf", "_menu_pydeps", "_test_translation", "_benchmark", "_fonts", "_extension_help"]  # fmt: skip
    calls = {n: MagicMock() for n in names}
    with ExitStack() as stack:
        for n, m in calls.items():
            stack.enter_context(patch.object(tools, n, m))
        stack.enter_context(patch.object(tools, "ask_arrow", MagicMock(side_effect=[*range(len(names)), -1])))
        stack.enter_context(patch.object(tools, "header", MagicMock()))
        stack.enter_context(patch.object(tools, "find_tool", lambda t: None))
        tools.tools_menu({})
    assert all(m.call_count == 1 for m in calls.values()), {n: m.call_count for n, m in calls.items()}


def test_romanization_libs_are_the_ones_yume_uses_at_their_pinned_versions():
    import yume.installers
    import yume.utils

    ran, said = [], []
    have = {"pykakasi", "jaconv"}
    with ExitStack() as stack:
        stack.enter_context(patch.object(tools, "_importable", lambda m: m in have))
        stack.enter_context(patch.object(tools, "ask_yn", lambda *a, **k: True))
        stack.enter_context(patch.object(yume.installers, "_check_pip", MagicMock()))
        run = lambda cmd, **kw: ran.append(cmd) or types.SimpleNamespace(returncode=0)  # noqa: E731
        stack.enter_context(patch.object(yume.utils, "_run", run))
        for n in ("info", "success", "warn", "section"):
            stack.enter_context(patch.object(tools, n, lambda msg="", *a, **k: said.append(str(msg))))
        tools._romanization_deps()
    # cutlet's MeCab + UniDic (Japanese by word) and pypinyin, pinned as in server/requirements.txt
    assert ran[0][4:7] == ["fugashi==1.5.2", "unidic-lite==1.0.8", "pypinyin==0.55.0"]
    assert any("Restart server" in s for s in said)


def test_stats_and_model_say_how_to_start_a_stopped_server(capsys):
    # `stats` printed "Whisper server not reachable" and exited 0, with no next step
    import pytest

    import yume.cli as cli

    cfg = {"whisper_host": "127.0.0.1", "whisper_port": 5999, "whisper_model": "small"}
    with patch.object(srv, "_server_get", return_value=None), patch.object(wm, "_server_get", return_value=None):
        assert srv.cli_server_stats(cfg) is False
        out = capsys.readouterr().out
        assert "not reachable" in out and "pocket_yume.py launch" in out
        with pytest.raises(SystemExit) as e:
            cli._stats(cfg, [])
        assert e.value.code == 1
        wm.cli_model(cfg, [])
        out = capsys.readouterr().out
        assert "pocket_yume.py launch" in out and "small" in out


def test_model_switch_command_clears_the_old_friendly_name():
    # The server clears it in the config file; saving the stale cfg wrote it back
    cfg = {**_cfg(str(Path("D:/models/ft"))), "whisper_model_name": "Fine-tuned"}
    saved = MagicMock()
    with (
        patch.object(wm, "_server_get", return_value={"model": cfg["whisper_model"]}),
        patch.object(wm, "_server_post", return_value={"status": "ok", "model": "medium"}),
        patch("config.save_config", saved),
    ):
        wm.cli_model(cfg, ["switch", "medium"])
    saved.assert_called_once()
    assert cfg["whisper_model"] == "medium" and cfg["whisper_model_name"] == ""


def test_a_failed_switch_keeps_the_friendly_name():
    path = str(Path("D:/models/ft"))
    cfg = {**_cfg(path), "whisper_model_name": "Fine-tuned"}
    WhisperMenu(MODELS.index("medium"), stats={"model": path}, switch={"error": "CUDA out of memory"}).go(cfg)
    assert cfg["whisper_model_name"] == "Fine-tuned"


def test_a_failed_switch_to_a_custom_model_does_not_rename_the_active_one(tmp_path):
    for f in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
        (tmp_path / f).write_text("x")
    cfg = _cfg()
    WhisperMenu(len(MODELS), stats={"model": "small"}, inputs=[str(tmp_path), "My Whisper"], switch={"error": "x"}).go(
        cfg
    )
    assert cfg["whisper_model"] == "small" and not cfg.get("whisper_model_name")


import yume.menus.prompts as prompts  # noqa: E402


def prompt_menu(fn, choice, answer, cfg):
    saved = MagicMock()
    with (
        patch.object(prompts, "ask_arrow", lambda *a, **k: choice),
        patch("builtins.input", lambda *a: answer),
        patch.object(prompts, "pause", MagicMock()),
        patch("config.save_config", saved),
    ):
        fn(cfg)
    return saved


def test_enter_in_the_prompt_editor_keeps_the_built_in_prompt():
    # Enter returned the offered starter text, saved as a custom prompt: no more script rules
    cfg = {"translation_prompt": ""}
    saved = prompt_menu(prompts._menu_translation_prompt, 0, "", cfg)
    saved.assert_not_called()
    assert cfg["translation_prompt"] == ""


def test_the_prompt_editor_saves_new_text():
    cfg = {"translation_prompt": ""}
    saved = prompt_menu(prompts._menu_translation_prompt, 0, "Translate {src} to {tgt}.", cfg)
    saved.assert_called_once()
    assert cfg["translation_prompt"] == "Translate {src} to {tgt}."


def test_hf_declining_llamacpp_keeps_the_other_backends_model():
    # That backend gets translation_model as its model name; a .gguf name made every request fail
    cfg = {"translation_backend": "ollama", "translation_model": "qwen2.5:7b"}
    browse([0, 1], cfg, yns=[True, False])
    assert cfg["translation_model"] == "qwen2.5:7b" and cfg["translation_backend"] == "ollama"
    assert cfg["gguf_model_path"].endswith("qwen-q4_k_m.gguf")


def test_blacklist_menu_says_when_a_change_was_not_saved(tmp_path):
    b = Blacklist(tmp_path, server=["Subscribe"])
    b._post = lambda *a, **k: {"error": "HTTP 500"}
    b.run(bl_menu._menu_blacklist, choices=[1, 0, 3])
    b.run(bl_menu._menu_blacklist, choices=[2, 3], yns=[True])
    assert b.said.count("Failed to save") == 2


@pytest.mark.parametrize("answer", [4, -1])
def test_keeping_the_current_device_saves_nothing(answer):
    saved, said = MagicMock(), MagicMock()
    with (
        patch.object(st, "ask_arrow", MagicMock(side_effect=[1, answer])),
        patch.object(st, "detect_gpu", lambda: {"has_nvidia": False, "vram_mb": 0}),
        patch.object(st, "header", MagicMock()),
        patch.object(st, "pause", MagicMock()),
        patch.object(st, "success", said),
        patch("config.save_config", saved),
    ):
        st._set_whisper({"whisper_model": "small", "whisper_device": "auto", "whisper_compute_type": "auto"})
    saved.assert_not_called()
    said.assert_not_called()


@pytest.mark.parametrize("fn, args", [("cli_blacklist", ["lsit"]), ("cli_blacklist", ["add"]), ("cli_model", ["lsit"])])
def test_a_typo_in_blacklist_or_model_exits_2(fn, args, capsys):
    cfg = {"whisper_host": "127.0.0.1", "whisper_port": 5999}
    with (
        patch.object(bl_menu, "_server_get", return_value=None),
        patch.object(bl_menu, "_bl_read_offline", return_value=[]),
        pytest.raises(SystemExit) as e,
    ):
        getattr(yume.menus, fn)(cfg, args)
    assert e.value.code == 2
    assert "Usage:" in capsys.readouterr().out


def test_model_switch_with_the_server_down_saves_a_full_path(tmp_path, monkeypatch):
    # A relative path only worked when the server started in the same folder
    (tmp_path / "ft").mkdir()
    monkeypatch.chdir(tmp_path)
    cfg = _cfg()
    with patch.object(wm, "_server_get", return_value=None), patch("config.save_config"):
        wm.cli_model(cfg, ["switch", "ft"])
    assert cfg["whisper_model"] == str((tmp_path / "ft").resolve())


def editor_text(fn):
    said = []
    with patch.object(prompts, "ask_arrow", lambda *a, **k: -1), patch.object(prompts, "info", said.append):
        fn({})
    return "\n".join(said)


def test_the_translation_editor_quotes_rules_the_prompt_has():
    import re

    said = editor_text(prompts._menu_translation_prompt)
    quoted = re.findall(r"• '([^']+)'", said)
    assert len(quoted) == 3
    assert all(rule.lower() in prompts._TRANSLATION_STARTER.lower() for rule in quoted)


def test_the_romanization_editor_describes_what_the_server_does():
    said = editor_text(prompts._menu_romanization_prompt)
    assert "cutlet" in said
    assert "'romanization'" in said and "romaji'" not in said  # the server fills {sys} with that one word


def test_the_model_guide_shows_the_vram_of_the_model_list():
    import yume.guides
    import yume.hardware

    said = []
    with (
        patch.object(yume.guides, "header", MagicMock()),
        patch.object(yume.guides, "pause", MagicMock()),
        patch.object(yume.guides, "section", MagicMock()),
        patch.object(yume.guides, "bullet", said.append),
        patch.object(yume.guides, "info", MagicMock()),
        patch.object(yume.guides, "detect_gpu", lambda: {"has_nvidia": False, "vram_mb": 0}),
    ):
        yume.guides._guide_models({})
    vram = yume.hardware.WHISPER_MODEL_VRAM_MB
    for name in ("small", "large-v3-turbo", "large-v3"):
        line = next(s for s in said if s.startswith(f"{name} "))
        assert f"~{vram[name] / 1000:g} GB" in line


def test_spinner_ticks_in_background_until_finished(capsys):
    import time
    from yume.ui import Spinner

    spin = Spinner("Whisper", "loading small", expected=30)
    spin.start(interval=0.02)
    time.sleep(0.06)
    spin.finish("ok")
    out = capsys.readouterr().out
    assert "loading small" in out and "ready in" in out
    assert spin._thread is None


def test_model_switch_drives_spinner_on_success_and_failure():
    events = []

    class FakeSpin:
        def __init__(self, name, doing="", expected=30):
            events.append(("init", name, doing))

        def start(self):
            events.append(("start",))
            return self

        def finish(self, outcome):
            events.append(("finish", outcome))

    with patch.object(wm, "Spinner", FakeSpin):
        WhisperMenu(MODELS.index("medium"), stats={"model": "small"}, switch={"model": "medium"}).go(_cfg())
    assert ("start",) in events and ("finish", "ok") in events

    events.clear()
    with (
        patch.object(wm, "Spinner", FakeSpin),
        patch.object(wm, "_server_get", return_value={"model": "small"}),
        patch.object(wm, "_server_post", return_value={"error": "OOM"}),
        patch.object(wm, "error"),
    ):
        wm.cli_model(_cfg(), ["switch", "medium"])
    assert ("start",) in events and ("finish", "failed") in events


def test_youtube_auth_menu_prefers_deno_and_avoids_chromium_on_windows(capsys):
    import yume.menus.youtube_auth as yt_auth

    asked = []

    def arrow(prompt, options, default=0, **kw):
        asked.append((prompt, options, default))
        return 3 if len(asked) == 1 else default

    with (
        patch.object(yt_auth, "IS_WIN", True),
        patch.object(yt_auth, "header"),
        patch.object(yt_auth, "ask_arrow", side_effect=arrow),
    ):
        yt_auth._menu_yt_auth({"youtube_auth_method": "deno"})
    out = capsys.readouterr().out.lower()
    assert "windows" in out and "lock" in out and "open" in out
    assert "recommended" in asked[0][1][1][0].lower() and "recommended" not in asked[0][1][0][0].lower()

    asked.clear()
    with (
        patch.object(yt_auth, "IS_WIN", True),
        patch.object(yt_auth, "ask_arrow", side_effect=arrow),
        patch.object(yt_auth, "pause"),
        patch("config.save_config"),
    ):
        yt_auth._use_cookies({"cookies_browser": "chrome"})
    browser_opts, browser_default = asked[0][1], asked[0][2]
    assert browser_opts[browser_default][0].lower() == "firefox"

    asked.clear()
    with (
        patch.object(yt_auth, "IS_WIN", True),
        patch.object(yt_auth, "ask_arrow", side_effect=arrow),
        patch.object(yt_auth, "pause"),
        patch("config.save_config"),
    ):
        yt_auth._use_cookies({"cookies_browser": "edge"})  # picked before: Enter must not change it
    assert asked[0][1][asked[0][2]][0].lower() == "edge"


def test_youtube_auth_can_be_set_to_no_login(capsys):
    from yume.menus import youtube_auth as yt_auth

    cfg = {"youtube_auth_method": "cookies"}
    with (
        patch.object(yt_auth, "header"),
        patch.object(yt_auth, "ask_arrow", side_effect=[2, 3]) as ask,
        patch.object(yt_auth, "pause"),
        patch("config.save_config") as save,
    ):
        yt_auth._menu_yt_auth(cfg)
    assert cfg["youtube_auth_method"] == "none" and save.call_count == 1
    assert ask.call_args_list[1].kwargs["default"] == 2  # the saved choice is the one marked
    assert "never" in capsys.readouterr().out.lower()
