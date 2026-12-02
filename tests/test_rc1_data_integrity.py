"""Portable regression suite for new integrity modules (no production data or SMTP)."""
from datetime import date, datetime
from types import SimpleNamespace
import json
import sqlite3

import pandas as pd
import pytest
from openpyxl import Workbook

from config import Col
from data.data_transformer import apply_business_rules, standardize_datetime_columns, assign_transaction_time
from data.data_loader import _split_combined_files, load_and_transform_one_file, load_all_data
from core.rc_integrity import (normalize_baseline, exact_previous_snapshot, period_for_slot,
                               validate_and_scope, verify_inventory_counts, snapshot_digest)
from core.rc_manifest import REQUIRED_REPORTS, inspect_reports, source_manifest, verify_saved_snapshot
from utils.exceptions import ValidationError, DataLoadError


def stock(ids=('DEMO1',)):
    return pd.DataFrame({Col.CONTAINER: list(ids), Col.OPERATOR: ['VMC'] * len(ids),
                         Col.FE: ['E'] * len(ids), Col.ISO: ['22G1'] * len(ids),
                         Col.LOCATION: ['A01'] * len(ids)})


def move(key='gate_in', at='2026-01-08 09:00', cid='DEMO1', direction='IN'):
    df = stock((cid,))
    df[Col.SOURCE_KEY] = key
    df[Col.MOVE_TYPE] = direction
    df[Col.TRANSACTION_TIME] = pd.to_datetime(at)
    return df


def test_missing_direction_does_not_match():
    df = pd.DataFrame({Col.SOURCE_KEY: ['gate_combined'], Col.PHUONG_AN: ['LƯU RỖNG']})
    assert apply_business_rules(df)[Col.MOVE_TYPE].tolist() == ['UNKNOWN']


def test_empty_rule_evidence_is_unknown():
    assert apply_business_rules(pd.DataFrame({'irrelevant': ['x']}))[Col.MOVE_TYPE].tolist() == ['UNKNOWN']


def test_explicit_iso_and_dayfirst_dates():
    df = pd.DataFrame({Col.NGAY_NHAP_BAI: ['2026-01-08', '08/01/2026', datetime(2026, 1, 8),
                                           '31/02/2026', '2026-08-01 09:30', '01.08.2026 09:30']})
    parsed = standardize_datetime_columns(df)[Col.NGAY_NHAP_BAI]
    assert (parsed.iloc[:3] == pd.Timestamp('2026-01-08')).all()
    assert pd.isna(parsed.iloc[3])
    assert (parsed.iloc[4:] == pd.Timestamp('2026-08-01 09:30')).all()


def test_direction_specific_timestamp():
    df = pd.DataFrame({Col.MOVE_TYPE: ['IN', 'OUT', 'IN'], Col.XE_VAO_CONG: pd.to_datetime(['2026-01-08 09:00', '2026-01-08 09:00', None]),
                       Col.NGAY_RA_BAI: pd.to_datetime(['2026-01-08 12:00'] * 3)})
    times = assign_transaction_time(df)[Col.TRANSACTION_TIME]
    assert times.iloc[0] == pd.Timestamp('2026-01-08 09:00')
    assert times.iloc[1] == pd.Timestamp('2026-01-08 12:00')
    assert pd.isna(times.iloc[2])


@pytest.mark.parametrize('key,column,values,in_key,out_key', [
    ('gate_combined', Col.VAO_RA, ['VÀO', 'RA'], 'gate_in', 'gate_out'),
    ('nhapxuat_combined', 'Hướng', ['IMPORT', 'EXPORT'], 'nhap_tau', 'xuat_tau'),
    ('shifting_combined', 'Hướng công việc', ['DISCHARGE', 'LOADING'], 'nhap_shifting', 'xuat_shifting'),
])
def test_combined_reclassifies(tmp_path, key, column, values, in_key, out_key):
    frame = pd.DataFrame({Col.CONTAINER: ['DEMO1', 'DEMO2'], column: values, Col.MOVE_TYPE: ['OUT', 'IN'],
                          'SourceRow': [2, 3]})
    result = _split_combined_files({key: frame}, tmp_path)
    assert result[in_key][Col.MOVE_TYPE].tolist() == ['IN']
    assert result[out_key][Col.MOVE_TYPE].tolist() == ['OUT']
    assert result[in_key]['SourceRow'].tolist() == [2]
    assert result[out_key]['SourceRow'].tolist() == [3]
    assert key not in result


def test_unknown_combined_row_stops_and_keeps_evidence(tmp_path):
    frame = pd.DataFrame({Col.CONTAINER: ['DEMO1', 'DEMO2'], Col.VAO_RA: ['VÀO', '???']})
    with pytest.raises(ValidationError):
        _split_combined_files({'gate_combined': frame}, tmp_path)
    rejected = pd.read_excel(tmp_path / 'rejected_gate_combined.xlsx')
    assert rejected[Col.CONTAINER].tolist() == ['DEMO2']


def test_duplicate_source_refuses_selection(tmp_path):
    frame = pd.DataFrame({Col.CONTAINER: ['DEMO1'], Col.VAO_RA: ['VÀO']})
    with pytest.raises(ValidationError):
        _split_combined_files({'gate_combined': frame, 'gate_in': frame}, tmp_path)


def test_corrupt_file_is_not_valid_empty(tmp_path):
    path = tmp_path / 'GATE IN.xlsx'
    path.write_text('not excel')
    with pytest.raises(DataLoadError):
        load_and_transform_one_file(path, path.name, 'gate_in', tmp_path, max_retries=1)


def test_valid_header_only_file(tmp_path):
    path = tmp_path / 'GATE IN.xlsx'
    pd.DataFrame(columns=[Col.CONTAINER, Col.VAO_RA]).to_excel(path, index=False)
    df = load_and_transform_one_file(path, path.name, 'gate_in', tmp_path, max_retries=1)
    assert df.empty and Col.CONTAINER in df


def test_bad_container_row_preserved(tmp_path):
    path = tmp_path / 'GATE IN.xlsx'
    pd.DataFrame({Col.CONTAINER: ['DEMO1', None], Col.VAO_RA: ['VÀO', 'VÀO']}).to_excel(path, index=False)
    with pytest.raises(ValidationError):
        load_and_transform_one_file(path, path.name, 'gate_in', tmp_path, max_retries=1)
    assert pd.read_excel(tmp_path / 'rejected_gate_in.xlsx')['SourceRow'].tolist() == [3]


def test_same_physical_file_cannot_have_two_roles(tmp_path):
    src = tmp_path / 'source.xlsx'
    stock().to_excel(src, index=False)
    with pytest.raises(ValidationError):
        load_all_data({'ton_cu': src.name, 'ton_moi': src.name}, tmp_path, tmp_path / 'report')


def test_baseline_from_previous_stock_and_db_aliases(tmp_path):
    prior = stock().assign(**{Col.SOURCE_KEY: 'ton_moi', Col.MOVE_TYPE: 'UNKNOWN'})
    db_stock = stock().rename(columns={Col.FE: 'Trạng thái', Col.ISO: 'Kích cỡ', Col.LOCATION: 'Vị trí bãi'})
    assert snapshot_digest(prior) == snapshot_digest(db_stock)
    norm = normalize_baseline(prior)
    assert norm[Col.SOURCE_KEY].tolist() == ['ton_cu']
    assert norm[Col.MOVE_TYPE].tolist() == ['IN']
    assert norm[Col.TRANSACTION_TIME].iloc[0] < pd.Timestamp('2026-01-08')
    assert prior[Col.SOURCE_KEY].tolist() == ['ton_moi']
    result = validate_and_scope({'ton_cu': db_stock, 'ton_moi': prior}, tmp_path)
    assert result['ton_cu'][Col.FE].tolist() == ['E']


def test_duplicate_snapshot_is_not_silently_deduplicated(tmp_path):
    with pytest.raises(ValidationError):
        validate_and_scope({'ton_cu': stock(('DEMO1', 'DEMO1')), 'ton_moi': stock()}, tmp_path)
    assert (tmp_path / 'rejected_ton_cu_duplicate.xlsx').exists()


def test_missing_or_empty_snapshot_blocked(tmp_path):
    with pytest.raises(ValidationError):
        validate_and_scope({'ton_moi': stock()}, tmp_path)
    with pytest.raises(ValidationError):
        validate_and_scope({'ton_cu': stock(), 'ton_moi': stock(())}, tmp_path)


def test_invalid_movement_time_stops(tmp_path):
    with pytest.raises(ValidationError):
        validate_and_scope({'ton_cu': stock(), 'ton_moi': stock(), 'gate_in': move(at=None)}, tmp_path)
    assert (tmp_path / 'rejected_movements.xlsx').is_file()


def test_boundary_and_future_movement_stops(tmp_path):
    start, end = period_for_slot(date(2026, 1, 8), '15H')
    data = {'ton_cu': stock(), 'ton_moi': stock(), 'gate_in': move(at=start, cid='DEMO2')}
    assert len(validate_and_scope(data, tmp_path, start, end)['gate_in']) == 1
    data['gate_in'] = move(at=end)
    with pytest.raises(ValidationError):
        validate_and_scope(data, tmp_path, start, end)
    assert (tmp_path / 'outside_period.xlsx').is_file()


def test_same_timestamp_conflicting_direction_stops(tmp_path):
    with pytest.raises(ValidationError):
        validate_and_scope({'ton_cu': stock(), 'ton_moi': stock(), 'gate_in': move(),
                            'gate_out': move('gate_out', direction='OUT')}, tmp_path)
    assert (tmp_path / 'rejected_time_conflicts.xlsx').is_file()


def test_exact_previous_snapshot_no_today_fallback():
    calls = []
    db = SimpleNamespace(get_snapshot_for_date_slot=lambda day, slot: calls.append((day, slot)) or stock())
    exact_previous_snapshot(db, date(2026, 1, 8), '8H')
    exact_previous_snapshot(db, date(2026, 1, 8), '15H')
    exact_previous_snapshot(db, date(2026, 1, 8), None)
    assert calls == [(date(2026, 1, 7), '15H'), (date(2026, 1, 8), '8H'), (date(2026, 1, 7), None)]


def test_inventory_gate_checks_identifiers_not_just_counts():
    main = {'counts': {'khop_chuan': 1, 'sai_thong_tin': 0, 'dao_chuyen_noi_bai': 0,
                       'chenh_lech_duong': 1, 'chenh_lech_am': 1, 'ton_moi': 2, 'ton_ly_thuyet': 2},
            'ton_chuan': stock(('A',)), 'chenh_lech_am': stock(('B',)), 'chenh_lech_duong': stock(('C',))}
    verify_inventory_counts(main, {'khop': {'A'}, 'thieu': {'B'}, 'thua': {'C'}})
    with pytest.raises(ValidationError):
        verify_inventory_counts(main, {'khop': {'A'}, 'thieu': {'C'}, 'thua': {'B'}})


def test_manifest_hash_and_report_sheet_gate(tmp_path):
    source = tmp_path / 'TON MOI.xlsx'
    stock().to_excel(source, index=False)
    a = source_manifest(tmp_path, {'ton_moi': source.name})
    stock(('DEMO2',)).to_excel(source, index=False)
    assert a != source_manifest(tmp_path, {'ton_moi': source.name})
    with pytest.raises(RuntimeError):
        inspect_reports(tmp_path)
    for name, sheets in REQUIRED_REPORTS.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        book = Workbook()
        book.remove(book.active)
        for sheet in sheets:
            book.create_sheet(sheet)
        book.save(path)
    with pytest.raises(RuntimeError, match='missing header'):
        inspect_reports(tmp_path)
    (tmp_path / '1. SUMMARY.xlsx').unlink()
    with pytest.raises(RuntimeError):
        inspect_reports(tmp_path)


def test_database_recovery_requires_successful_matching_manifest(tmp_path):
    db_path = tmp_path / 'history.db'
    report = tmp_path / 'Report'
    report.mkdir()
    with sqlite3.connect(db_path) as conn:
        conn.execute('CREATE TABLE runs (id INTEGER PRIMARY KEY, report_folder TEXT, run_timestamp TEXT, time_slot TEXT)')
        conn.execute('INSERT INTO runs VALUES (1, ?, ?, ?)', (str(report), '2026-01-07T15:00:00', '15H'))
    db = SimpleNamespace(db_path=db_path)
    manifest = {'status': 'PARTIAL', 'data_status': 'NO_KNOWN_EXCEPTION', 'time_slot':'15H', 'period_start': '2026-01-07T08:00:00', 'period_end':'2026-01-07T15:00:00', 'business_timestamp':'2026-01-07T15:00:00', 'snapshot_digest': snapshot_digest(stock())}
    (report / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    assert not verify_saved_snapshot(db, date(2026, 1, 8), '8H', stock())
    manifest['status'] = 'SUCCESS'
    (report / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    assert verify_saved_snapshot(db, date(2026, 1, 8), '8H', stock())
    assert not verify_saved_snapshot(db, date(2026, 1, 8), '8H', stock(('DEMO2',)))
