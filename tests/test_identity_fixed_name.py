import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QLabel

import main
import ui
from core.tasks.engine import default_context
from memory import config_manager
from plugins import telegram_remote


def _use_temp_config(monkeypatch, tmp_path):
    config_file = tmp_path / "api_keys.json"
    monkeypatch.setattr(config_manager, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_manager, "CONFIG_FILE", config_file)
    monkeypatch.setattr(ui, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(ui, "API_FILE", config_file)
    monkeypatch.setattr(main, "API_CONFIG_PATH", config_file)
    config_manager.invalidate_config_cache()
    return config_file


def test_assistant_name_is_always_aura_and_user_name_remains_editable(
    monkeypatch, tmp_path
):
    config_file = _use_temp_config(monkeypatch, tmp_path)
    config_file.write_text(
        json.dumps({"gemini_api_key": "existing", "assistant_name": "JARVIS"}),
        encoding="utf-8",
    )

    assert config_manager.get_assistant_name() == "A.U.R.A"

    config_manager.save_assistant_config("OtherAssistant", "Tony")
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["gemini_api_key"] == "existing"
    assert saved["assistant_name"] == "A.U.R.A"
    assert saved["user_name"] == "Tony"
    assert config_manager.get_assistant_name() == "A.U.R.A"
    assert config_manager.get_user_name() == "Tony"

    config_manager.save_user_name("Pepper")
    assert config_manager.get_user_name() == "Pepper"
    assert config_manager.get_assistant_name() == "A.U.R.A"


_APP = None


def _ensure_app():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    return _APP


def test_customize_overlay_hides_assistant_name_and_updates_user_name(
    monkeypatch, tmp_path
):
    _use_temp_config(monkeypatch, tmp_path)
    _ensure_app()

    ov = ui.CustomizeOverlay(user_name="Tony")
    try:
        assert not hasattr(ov, "_name_input")
        labels = [lbl.text() for lbl in ov.findChildren(QLabel)]
        assert "Assistant name" not in labels
        assert "Your name" in labels
        assert ov._user_input.text() == "Tony"

        emitted = []
        ov.saved.connect(lambda *args: emitted.append(args))
        ov._user_input.setText("Bruce")
        ov._save()

        assert len(emitted) == 1
        assert emitted[0][0] == "Bruce"
    finally:
        ov.close()


def test_apply_name_update_keeps_aura_and_saves_user_name(monkeypatch, tmp_path):
    config_file = _use_temp_config(monkeypatch, tmp_path)
    config_file.write_text(
        json.dumps({"assistant_name": "CustomBot", "user_name": "OldName"}),
        encoding="utf-8",
    )
    _ensure_app()

    logs = []
    fake_win = SimpleNamespace(
        _assistant_name="CustomBot",
        _title_lbl=QLabel(""),
        _sub_lbl=QLabel(""),
        _log=SimpleNamespace(_ai_name_lc="", append_log=logs.append),
        hud=SimpleNamespace(_assistant_name=""),
        on_voice_change=None,
    )

    ui.MainWindow._apply_name_update(fake_win, "Natasha")

    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert fake_win._assistant_name == "A.U.R.A"
    assert fake_win._title_lbl.text() == "A.U.R.A"
    assert fake_win.hud._assistant_name == "A.U.R.A"
    assert fake_win._log._ai_name_lc == "a.u.r.a"
    assert saved["assistant_name"] == "A.U.R.A"
    assert saved["user_name"] == "Natasha"


def test_build_config_ignores_custom_assistant_name_and_keeps_user_name(
    monkeypatch, tmp_path
):
    config_file = _use_temp_config(monkeypatch, tmp_path)
    config_file.write_text(
        json.dumps({"assistant_name": "JARVIS", "user_name": "Alex"}),
        encoding="utf-8",
    )

    aura = object.__new__(main.AuraLive)
    aura._asst_name = "A.U.R.A"
    aura._memory_service = SimpleNamespace(
        context=lambda _q, _b: "",
        protocol_catalog=lambda: "",
    )
    aura._action_registry = SimpleNamespace(get_tool_declarations=lambda: [])
    aura._plugin_registry = SimpleNamespace(get_tool_declarations=lambda: [])
    aura._background_assistant_config = {"conversation_mode": True}
    aura._resume_handle = None
    aura._enhanced_live = False
    aura._tuned_live = False

    monkeypatch.setattr(main, "load_memory", lambda: {"identity": {}})
    monkeypatch.setattr(main, "format_memory_for_prompt", lambda _m: "")
    monkeypatch.setattr(main, "get_memory_config", lambda: {"context_char_budget": 1000})
    monkeypatch.setattr(main, "get_voice", lambda: "Charon")
    monkeypatch.setattr(main, "get_local_llm_config", lambda: {"mode": "gemini", "auto_model_switching": False})

    cfg = aura._build_config()
    instruction = cfg.system_instruction

    assert aura._asst_name == "A.U.R.A"
    assert "Your name is A.U.R.A." in instruction
    assert "Always refer to yourself as A.U.R.A." in instruction
    assert "You are A.U.R.A," in instruction
    assert "ADDRESS: Always call the user 'Alex'." in instruction


def test_task_engine_and_telegram_use_fixed_aura_name(monkeypatch, tmp_path):
    config_file = _use_temp_config(monkeypatch, tmp_path)
    config_file.write_text(
        json.dumps({"assistant_name": "JARVIS", "user_name": "Morgan"}),
        encoding="utf-8",
    )

    ctx = default_context()
    assert ctx["assistant_name"] == "A.U.R.A"
    assert ctx["user_name"] == "Morgan"

    telegram_remote._name_cache[:] = ["", 0.0]
    assert telegram_remote._name_prefix() == "A.U.R.A:"


def test_browser_command_recognises_aura_with_or_without_dots():
    assert ui._parse_browser_command("open youtube in aura", "A.U.R.A")[0] == "open"
    assert ui._parse_browser_command("open youtube in a.u.r.a", "A.U.R.A")[0] == "open"
