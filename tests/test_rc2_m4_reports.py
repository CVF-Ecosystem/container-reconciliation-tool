"""Verify report contents and publication through the ordinary application entry points."""
import errno
import json
import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest
from openpyxl import load_workbook

from config import Col
from core.pipeline import ReconciliationPipeline
from core.rc_manifest import inspect_reports
from core.rc_publish import POINTER, current_state
from tests.test_rc2_integration import context, fixture_sources
from utils.rc_excel import report_io_path


@pytest.fixture
def completed(tmp_path, monkeypatch):
    monkeypatch.setenv('APP_MODE', 'desktop')
    monkeypatch.delenv('DISABLE_PICKLE_STATE', raising=False)
    inp, out = tmp_path / 'in', tmp_path / 'out'
    fixture_sources(inp)
    return ReconciliationPipeline().run(context(inp, out))


@pytest.mark.parametrize('column', [Col.FE, Col.ISO, Col.LOCATION, 'SourceRow'])
def test_changed_stock_attribute_detected_with_same_container(completed, column):
    folder = completed.report_folder
    file = folder / '2. TON_BAI_CHUAN.xlsx'
    book = load_workbook(file)
    sheet = book['Ton_Chuan']
    headers = [v.value for v in sheet[1]]
    sheet.cell(2, headers.index(column + '_thucte') + 1, 'wrong')
    book.save(file)
    book.close()
    with pytest.raises(RuntimeError, match='Ton_Chuan.*values differ'):
        inspect_reports(report_io_path(folder), completed.final_results)


@pytest.mark.parametrize('failure', [PermissionError(errno.EACCES, 'file locked'),
                                     OSError(errno.ENOSPC, 'disk full')])
def test_required_write_failure_visible_to_cli_and_gui(completed, monkeypatch, failure):
    import app_gui
    import main
    import reports.report_generator as generator
    previous = (completed.output_dir / POINTER).read_bytes()
    state = current_state(completed.output_dir)
    original = generator._write_sheet

    def write_sheet(writer, frame, sheet_name, *args, **kwargs):
        if sheet_name == 'Ton_Chuan':
            raise failure
        original(writer, frame, sheet_name, *args, **kwargs)

    monkeypatch.setattr(generator, '_write_sheet', write_sheet)
    monkeypatch.setattr(main.config, 'INPUT_DIR', completed.input_dir)
    monkeypatch.setattr(main.config, 'OUTPUT_DIR', completed.output_dir)
    monkeypatch.setattr(sys, 'argv', ['main.py', '--date', '2026-01-08', '--slot', '15H'])
    assert main.main() == 1
    callbacks, errors = [], []
    window = SimpleNamespace(recon_date=completed.run_time.date(), recon_slot='15H',
                             on_finished=lambda: pytest.fail('GUI reported success'),
                             set_gui_state=lambda **kwargs: None,
                             after=lambda _, fn, *args: callbacks.append((fn, args)))
    window.on_error = lambda message: app_gui.App.on_error(window, message)
    monkeypatch.setattr(app_gui.messagebox, 'showerror', lambda title, body: errors.append(body))
    app_gui.App.processing_worker(window)
    assert len(callbacks) == 1
    fn, args = callbacks.pop()
    fn(*args)
    assert len(errors) == 1
    failed = [json.loads(path.read_text(encoding='utf8'))
              for path in completed.output_dir.glob('Report_*/run_manifest.json')
              if path.parent != completed.report_folder]
    assert len(failed) == 2
    assert all(m['status'] == 'PARTIAL' and
               any(str(failure) in detail for detail in m['report_errors']) for m in failed)
    assert (completed.output_dir / POINTER).read_bytes() == previous
    assert current_state(completed.output_dir) == state


@pytest.mark.skipif(os.name != 'nt', reason='Windows path limit')
def test_windows_long_carrier_workbook(tmp_path, monkeypatch):
    inp = tmp_path / 'inputs'
    fixture_sources(inp)
    import config
    profile = next(name for name, aliases in config.OPERATOR_MAPPING.items() if "VMC" in aliases)
    aliases = config.OPERATOR_MAPPING[profile]
    monkeypatch.delitem(config.OPERATOR_MAPPING, profile)
    monkeypatch.setitem(config.OPERATOR_MAPPING, "Long internal test carrier " + "L" * 45, aliases)
    padding = max(1, 166 - len(str(tmp_path)))
    out = tmp_path / ('o' * padding)
    completed = ReconciliationPipeline().run(context(inp, out))
    manifest = json.loads((completed.report_folder / 'run_manifest.json').read_text(encoding='utf8'))
    long_files = [name for name in manifest['reports'] if len(str(completed.report_folder / name)) >= 260]
    assert manifest['status'] == 'SUCCESS' and long_files
    assert all((report_io_path(completed.report_folder) / name).is_file() for name in long_files)
    assert current_state(out).is_dir()


def test_history_compare_exports_literal_text(tmp_path, monkeypatch):
    from export_data import compare_dates
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'data_output').mkdir()
    frame = pd.DataFrame({Col.CONTAINER: ['=sample']})
    db = SimpleNamespace(compare_two_dates=lambda *_: dict.fromkeys(('moi_vao', 'da_roi', 'van_ton'), frame))
    compare_dates(db, SimpleNamespace(date1='2026-01-07', date2='2026-01-08', export=True))
    book = load_workbook(next((tmp_path / 'data_output').glob('*.xlsx')))
    try:
        assert len(book.worksheets) == 3
        for sheet in book:
            assert sheet['A2'].value == '=sample' and sheet['A2'].data_type == 's'
    finally:
        book.close()
