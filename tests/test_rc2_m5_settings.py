"""Local settings and pickle regressions. Fixtures contain only synthetic values."""
import configparser
import runpy
import shutil
from types import SimpleNamespace

import pytest

import config
from core_logic import load_results, save_results
from gui import dialogs


@pytest.mark.parametrize('mode,disabled', [('api-server', '0'), ('api_server', '0'),
                                            ('server', '0'), ('desktop', '1')])
def test_local_pickle_opt_in_respects_disabled_mode(tmp_path, monkeypatch, mode, disabled):
    monkeypatch.setenv('APP_MODE', 'desktop')
    monkeypatch.delenv('DISABLE_PICKLE_STATE', raising=False)
    sample = {'marker': 'local synthetic fixture'}
    save_results(sample, tmp_path)
    assert load_results(tmp_path, allow_pickle=True) == sample
    monkeypatch.setenv('APP_MODE', mode)
    monkeypatch.setenv('DISABLE_PICKLE_STATE', disabled)
    assert load_results(tmp_path, allow_pickle=True) is None
    assert load_results(tmp_path) is None


def test_disabled_mail_accepts_old_ini(tmp_path, monkeypatch):
    source = tmp_path / 'config.py'
    shutil.copyfile(config.__file__, source)
    monkeypatch.delenv('APP_EMAIL_PASSWORD', raising=False)
    (tmp_path / 'gui_settings.ini').write_text(
        '[Email]\nenabled=yes\nsender_password=old%synthetic\nsmtp_port=oops\n', encoding='utf8')
    mail = runpy.run_path(str(source))['EMAIL_SETTINGS']
    assert mail['enabled'] is False
    assert mail['sender_password'] == ''
    assert mail['smtp_port'] == 587


@pytest.mark.parametrize('appearance', [False, True])
def test_gui_writers_scrub_old_passwords_and_keep_preferences(tmp_path, monkeypatch, appearance):
    def field(value):
        return SimpleNamespace(get=lambda: value)
    ini = tmp_path / 'gui_settings.ini'
    ini.write_text('[DEFAULT]\nsmtp_password=legacy%default\n[Email]\nsender_password=old%local\n'
                   'custom_setting=keep\n[Other]\nlabel=tiếng Việt\n', encoding='utf8')
    monkeypatch.setattr(dialogs, 'SETTINGS_FILE', ini)
    monkeypatch.setattr(dialogs.messagebox, 'showinfo', lambda *a, **kw: None)
    obj = SimpleNamespace(config_path=ini, config=configparser.ConfigParser(interpolation=None),
                          theme_var=field('litera'), language_var=field('vi'),
                          schedule_enabled_var=field(False), schedule_time_var=field('08:00'),
                          email_enabled_var=field(True), recipient_email_var=field('demo@example.invalid'),
                          smtp_server_var=field('localhost'), smtp_port_var=field('587'),
                          smtp_user_var=field('demo'), smtp_pass_var=field('new-synthetic'),
                          destroy=lambda: None)
    if appearance:
        dialogs.AppearanceDialog.save_and_close(obj)
    else:
        dialogs.SettingsDialog.save_settings(obj)
    contents = ini.read_text('utf8')
    for value in ('legacy%default', 'old%local', 'new-synthetic'):
        assert value not in contents
    parsed = configparser.ConfigParser(interpolation=None)
    parsed.read_string(contents)
    assert parsed['Other']['label'] == 'tiếng Việt'
    assert parsed['Email']['custom_setting'] == 'keep'


def test_failed_settings_save_preserves_existing_ini(tmp_path, monkeypatch):
    ini = tmp_path / 'gui_settings.ini'
    initial = b'[Appearance]\ntheme=litera\n'
    ini.write_bytes(initial)
    parsed = configparser.ConfigParser(interpolation=None)
    parsed.read(ini, encoding='utf-8')
    parsed['Appearance']['theme'] = 'darkly'

    def locked(source, destination):
        raise PermissionError('synthetic file lock')

    monkeypatch.setattr('os.replace', locked)
    with pytest.raises(PermissionError):
        dialogs.write_gui_settings(parsed, ini)
    assert ini.read_bytes() == initial
    assert list(tmp_path.iterdir()) == [ini]


def test_gui_and_desktop_scheduler_use_same_settings_outside_app_directory(tmp_path, monkeypatch):
    from utils.scheduler import TaskScheduler

    monkeypatch.chdir(tmp_path)
    assert dialogs.SETTINGS_FILE.resolve() == TaskScheduler().config_path.resolve()
