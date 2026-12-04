"""Desktop package contracts that also run from a source checkout."""

from types import SimpleNamespace
from unittest.mock import Mock

import app_gui
import config
from utils.gui_translator import GUITranslator
from utils.translation import Translator


def test_bundled_locales_resolve_outside_application_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(GUITranslator, "_instance", None)
    desktop = GUITranslator()
    assert desktop.t("gui_run_reconciliation") == desktop.translations["vi"]["gui_run_reconciliation"]
    assert "gui_run_reconciliation" in Translator().translations["vi"]
    assert config.GUI_SETTINGS_FILE.parent == config.BASE_DIR


def test_frozen_dashboard_explains_separate_launch(monkeypatch):
    monkeypatch.setattr(app_gui.sys, "frozen", True, raising=False)
    notice = Mock()
    monkeypatch.setattr(app_gui.messagebox, "showinfo", notice)
    app_gui.App.open_web_dashboard(None)
    assert "python -m streamlit run app.py" in notice.call_args.args[1]


def test_source_dashboard_launches_python_module(monkeypatch):
    monkeypatch.delattr(app_gui.sys, "frozen", raising=False)
    launch = Mock()
    monkeypatch.setattr(app_gui.subprocess, "Popen", launch)
    desktop = SimpleNamespace(streamlit_process=None, after=Mock())
    app_gui.App.open_web_dashboard(desktop)
    cmd = launch.call_args.args[0]
    assert cmd[:4] == [app_gui.sys.executable, "-m", "streamlit", "run"]
    assert app_gui.Path(cmd[4]).is_file()
    assert desktop.streamlit_process is launch.return_value


def test_carrier_time_mapping_uses_application_file(tmp_path, monkeypatch):
    from utils.time_slot_filter import load_time_config

    application_file = tmp_path / "app" / "config_mappings.json"
    application_file.parent.mkdir()
    monkeypatch.setattr(config, "MAPPING_CONFIG_FILE", application_file)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config_mappings.json").write_text('{"HANG_TAU_TIME_CONFIG":{"wrong":{}}}')
    assert load_time_config() == {}
    application_file.write_text('{"HANG_TAU_TIME_CONFIG":{"VMC":{"mode":"split"}}}')
    assert load_time_config() == {"VMC": {"mode": "split"}}
