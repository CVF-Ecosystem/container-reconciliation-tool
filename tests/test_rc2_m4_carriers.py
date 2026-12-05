"""Synthetic carrier scope and workbook checks; no production data or email."""

import pandas as pd
import pytest
from openpyxl import load_workbook

from config import Col
from reports.carrier_scope import CarrierRegistry, build_carrier_scope
from reports.email_template_exporter import export_ton_bai_for_operator


def stock(cid, operator, fe='E', iso='22G1', location='A01'):
    return {Col.CONTAINER: cid, Col.OPERATOR: operator, Col.FE: fe,
            Col.ISO: iso, Col.LOCATION: location}


def event(cid, operator, key, time, row):
    return {**stock(cid, operator), Col.SOURCE_KEY: key,
            Col.MOVE_TYPE: 'IN' if key == 'gate_in' else 'OUT',
            Col.TRANSACTION_TIME: pd.Timestamp(time), Col.SOURCE_FILE: 'synthetic.xlsx',
            'SourceSheet': 'Gate', 'SourceRow': row, 'SourceSHA256': 'a' * 64}


def ids(frame):
    return frame[Col.CONTAINER].tolist()


def test_registered_fourth_carrier_alias_and_shared_stock_fields():
    registry = CarrierRegistry({'VIMC Lines': ['VMC'], 'Vinafco': ['VFC'],
                                'Vosco': ['VOC'], 'Fictional Line': ['FLX', 'FL']})
    assert registry.resolve('  fLx  ') == 'Fictional Line'
    rows = pd.DataFrame([stock('A', 'VMC', 'F', '45G1', 'A01'),
                         stock('B', 'VFC', 'E', '22G1', 'B02'),
                         stock('C', 'VOC', 'F', '42G1', 'C03'),
                         stock('D', ' fl ', 'E', '22R1', 'D04')])
    scope = build_carrier_scope({'ton_cu': rows, 'ton_moi': rows.copy()}, registry=registry)
    for name, expected in [('VIMC Lines', 'A'), ('Vinafco', 'B'),
                           ('Vosco', 'C'), ('Fictional Line', 'D')]:
        carrier = scope.carriers[name]
        assert ids(carrier.opening) == [expected]
        assert ids(carrier.closing) == [expected]
        actual = carrier.closing.iloc[0]
        original = rows.set_index(Col.CONTAINER).loc[expected]
        assert [actual[c] for c in (Col.FE, Col.ISO, Col.LOCATION)] == [original[c] for c in (Col.FE, Col.ISO, Col.LOCATION)]
    assert scope.exceptions.empty


def test_collision_unknown_and_disputed_ownership_are_held_with_source():
    registry = CarrierRegistry({'Alpha': ['SHARED', 'AAA'], 'Beta': ['shared', 'BBB']})
    assert registry.resolve('shared') is None
    assert registry.resolve('unknown') is None
    opening = pd.DataFrame([stock('COLLIDE', 'shared'), stock('UNKNOWN', '???'),
                            stock('DISPUTED', 'AAA'), stock('SAFE', 'AAA')])
    opening['SourceRow'] = [2, 3, 4, 5]
    closing = pd.DataFrame([stock('COLLIDE', 'AAA'), stock('UNKNOWN', 'BBB'),
                            stock('DISPUTED', 'BBB'), stock('SAFE', 'AAA')])
    scope = build_carrier_scope({'ton_cu': opening, 'ton_moi': closing}, registry=registry)
    assert ids(scope.carriers['Alpha'].opening) == ['SAFE']
    assert ids(scope.carriers['Alpha'].closing) == ['SAFE']
    assert scope.carriers['Beta'].opening.empty and scope.carriers['Beta'].closing.empty
    evidence = scope.exceptions.set_index([Col.CONTAINER, 'CarrierHoldReason'])
    assert ('COLLIDE', 'AMBIGUOUS_CARRIER') in evidence.index
    assert ('UNKNOWN', 'UNKNOWN_CARRIER') in evidence.index
    assert ('DISPUTED', 'CARRIER_CONFLICT') in evidence.index
    unknown = (scope.exceptions[Col.CONTAINER] == 'UNKNOWN') & (
        scope.exceptions['CarrierHoldReason'] == 'UNKNOWN_CARRIER'
    )
    assert scope.exceptions.loc[unknown, 'SourceRow'].tolist() == [3]


def test_proven_transfer_preserves_gate_direction_and_source_rows():
    registry = CarrierRegistry({'Alpha': ['AAA'], 'Beta': ['BBB']})
    departure = event('T', 'AAA', 'gate_out', '2026-01-01 10:00', 12)
    arrival = event('T', 'BBB', 'gate_in', '2026-01-01 11:00', 28)
    scope = build_carrier_scope({'ton_cu': pd.DataFrame([stock('T', 'AAA')]),
                                 'ton_moi': pd.DataFrame([stock('T', 'BBB')]),
                                 'gate_out': pd.DataFrame([departure]),
                                 'gate_in': pd.DataFrame([arrival])}, registry=registry)
    assert scope.exceptions.empty
    assert ids(scope.carriers['Alpha'].opening) == ['T']
    assert ids(scope.carriers['Beta'].closing) == ['T']
    assert scope.carriers['Alpha'].gate_out['SourceRow'].tolist() == [12]
    assert scope.carriers['Alpha'].gate_in.empty
    assert scope.carriers['Beta'].gate_in['SourceRow'].tolist() == [28]
    assert scope.carriers['Beta'].gate_out.empty


def test_registered_carrier_export_is_scoped_and_spreadsheet_text_is_literal(tmp_path, monkeypatch):
    import config
    monkeypatch.setitem(config.OPERATOR_MAPPING, 'Vosco', ['FLX'])
    rows = pd.DataFrame([stock('=1+1', 'flx', 'E', '22G1', '+A01'),
                         stock('OTHER', 'VMC', 'F', '45G1', 'B02')])
    path = export_ton_bai_for_operator(rows, 'Vosco', 'N01.01.2026', tmp_path)
    assert path.name == 'TON BAI - Vosco - N01.01.2026.xlsx'
    workbook = load_workbook(path, data_only=False)
    try:
        assert workbook.sheetnames == ['TON BAI']
        sheet = workbook['TON BAI']
        headers = {cell.value: cell.column for cell in sheet[1]}
        assert sheet.max_row == 2
        assert sheet.cell(2, headers['Container']).value == '=1+1'
        assert sheet.cell(2, headers['Container']).data_type == 's'
        assert sheet.cell(2, headers['Vị trí trên bãi']).value == '+A01'
        assert sheet.cell(2, headers['F/E']).value == 'E'
        assert sheet.cell(2, headers['Kích cỡ ISO']).value == '22G1'
    finally:
        workbook.close()


def test_four_gate_events_with_zero_net_change_are_in_owner_workbooks(tmp_path, monkeypatch):
    import config
    from reports.report_generator import _write_carrier_reports

    monkeypatch.setitem(config.OPERATOR_MAPPING, 'Vosco', ['AAA'])
    monkeypatch.setitem(config.OPERATOR_MAPPING, 'VIMC', ['BBB'])
    out_a = event('ROUNDTRIP', 'AAA', 'gate_out', '2026-01-01 08:00', 11)
    in_b = event('ROUNDTRIP', 'BBB', 'gate_in', '2026-01-01 09:00', 21)
    out_b = event('ROUNDTRIP', 'BBB', 'gate_out', '2026-01-01 10:00', 12)
    in_a = event('ROUNDTRIP', 'AAA', 'gate_in', '2026-01-01 11:00', 22)
    for item, job in zip([out_a, in_b, out_b, in_a], ['A-OUT', 'B-IN', 'B-OUT', 'A-IN']):
        item[Col.JOB_ORDER] = job
    raw = {'ton_cu': pd.DataFrame([stock('ROUNDTRIP', 'AAA')]),
           'ton_moi': pd.DataFrame([stock('ROUNDTRIP', 'AAA')]),
           'gate_out': pd.DataFrame([out_a, out_b]), 'gate_in': pd.DataFrame([in_b, in_a])}
    results = {'main_results': {}, 'inventory_change_results': {}, 'report_errors': []}
    folder = tmp_path / 'Report_20260101'
    folder.mkdir()
    _write_carrier_reports(folder, results, raw)
    assert results['report_errors'] == []
    assert results['carrier_exceptions'].empty
    assert not list((folder / '7_Email_Templates').glob('*.xlsx'))
    from reports.carrier_scope import VERIFIED_GATE_SHEET
    audit = pd.read_excel(folder / '6_Ton_Theo_Hang' / '0_TONG_HOP_TAT_CA.xlsx', sheet_name=VERIFIED_GATE_SHEET)
    assert sorted(audit[Col.JOB_ORDER]) == ['A-IN', 'A-OUT', 'B-IN', 'B-OUT']


@pytest.mark.parametrize('long_path', [False, True])
def test_gui_fourth_carrier_export_rejects_stale_and_tampered_workbook(tmp_path, monkeypatch, long_path):
    import hashlib
    import json
    from types import SimpleNamespace

    import config
    from core.rc_publish import POINTER
    from gui import export_dialog
    from utils.rc_excel import report_io_path

    output = tmp_path / ('deep_' + 'x' * 100) / ('nested_' + 'y' * 100) if long_path else tmp_path / 'output'
    report_io_path(output).mkdir(parents=True)
    report = output / 'Report_20260101'
    carrier_dir = report / '6_Ton_Theo_Hang'
    report_io_path(carrier_dir).mkdir(parents=True)
    run_id = 'a' * 32
    report_io_path(output / '.rc2_state' / run_id).mkdir(parents=True)
    registry = CarrierRegistry({'Vosco': ['FLX']})
    profile = registry.profiles['Vosco']
    source = carrier_dir / profile.stock_filename
    rows = pd.DataFrame([stock('=SAFE', 'FLX', 'E', '22G1', 'D04')])
    with pd.ExcelWriter(report_io_path(source), engine='xlsxwriter', engine_kwargs={
            'options': {'strings_to_formulas': False}}) as writer:
        rows.to_excel(writer, sheet_name='Ton_Cu', index=False)
        rows.to_excel(writer, sheet_name='Ton_Moi', index=False)
    digest = hashlib.sha256(report_io_path(source).read_bytes()).hexdigest()
    manifest = {'status': 'SUCCESS', 'run_id': run_id, 'time_slot': None,
                'period_start': '2025-12-31T08:00:00', 'period_end': '2026-01-01T08:00:00',
                'reports': {f'6_Ton_Theo_Hang/{profile.stock_filename}': digest}}
    manifest['carrier_reports'] = {'Vosco': {'status': 'COMPLETE', 'stock_basis': 'B14_APPROVED',
                                         'approval_digest': 'a' * 64, 'window': [manifest['period_start'], manifest['period_end']]}}
    report_io_path(report / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    report_io_path(output / POINTER).write_text(json.dumps({'run_id': run_id, 'report_folder': str(report)}), encoding='utf-8')
    monkeypatch.setattr(config, 'OUTPUT_DIR', output)
    answers = iter([True, False, True, True])
    errors, warnings = [], []
    monkeypatch.setattr(export_dialog.messagebox, 'askyesno', lambda *a, **k: next(answers))
    monkeypatch.setattr(export_dialog.messagebox, 'showerror', lambda *a, **k: errors.append(a))
    monkeypatch.setattr(export_dialog.messagebox, 'showwarning', lambda *a, **k: warnings.append(a))
    value = lambda initial: SimpleNamespace(get=lambda: initial)
    dialog = SimpleNamespace(carriers=registry, hang_var=value('Vosco'),
                             ca_var=value('full'), date_var=value('01-01-2026'))
    export_dialog.HangTauExportDialog.export_report(dialog)
    exported = output / 'Export_Theo_Hang' / 'Vosco_2026-01-01_Ca_Ngay.xlsx'
    assert not errors and not warnings
    wb = load_workbook(report_io_path(exported), data_only=False)
    try:
        sheet = wb['Ton_Moi']
        columns = {cell.value: cell.column for cell in sheet[1]}
        assert sheet.cell(2, columns[Col.CONTAINER]).value == '=SAFE'
        assert sheet.cell(2, columns[Col.CONTAINER]).data_type == 's'
        assert sheet.cell(2, columns[Col.ISO]).value == '22G1'
        assert sheet.cell(2, columns[Col.FE]).value == 'E'
    finally:
        wb.close()
    before = hashlib.sha256(report_io_path(exported).read_bytes()).hexdigest()
    dialog.date_var = value('02-01-2026')
    export_dialog.HangTauExportDialog.export_report(dialog)
    assert errors and 'kỳ' in errors[-1][1].lower()
    dialog.date_var = value('01-01-2026')
    report_io_path(source).write_bytes(report_io_path(source).read_bytes() + b'tamper')
    export_dialog.HangTauExportDialog.export_report(dialog)
    assert 'thay đổi' in errors[-1][1].lower()
    assert hashlib.sha256(report_io_path(exported).read_bytes()).hexdigest() == before
