import hashlib
import json
import os
import sqlite3
from datetime import datetime

import pandas as pd

from core.delta_checker import perform_delta_analysis
from core.rc_publish import POINTER, STATES
from utils.history_db import HistoryDatabase


def _history(root, entries):
    run_id = 'a' * 32
    state = root / STATES / run_id
    state.mkdir(parents=True)
    db = state / HistoryDatabase.DB_FILENAME
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE runs (id INTEGER PRIMARY KEY, run_timestamp TEXT, report_folder TEXT, time_slot TEXT)')
        for index, (date, value, slot) in enumerate(entries):
            folder = root / f'Report_{index}'
            folder.mkdir()
            summary = folder / '1. SUMMARY.xlsx'
            pd.DataFrame({'Hang muc': ['Containers'], 'So luong': [value]}).to_excel(
                summary, sheet_name='1_Tong_Hop_Chinh', index=False)
            manifest = {'status': 'SUCCESS', 'run_id': run_id, 'business_timestamp': date,
                        'period_end': date, 'time_slot': slot,
                        'reports': {summary.name: hashlib.sha256(summary.read_bytes()).hexdigest()}}
            (folder / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            conn.execute('INSERT INTO runs VALUES (?, ?, ?, ?)', (index + 1, date, str(folder), slot))
    (root / POINTER).write_text(json.dumps({'run_id': run_id, 'report_folder': str(folder)}), encoding='utf-8')
    return root


def _delta(root, when, slot=None):
    current = pd.DataFrame({'So luong': [7]}, index=pd.Index(['Containers'], name='Hang muc'))
    return perform_delta_analysis(current, root, 'Report_current', datetime.fromisoformat(when), slot)


def test_rollover_uses_business_period_not_mtime(tmp_path):
    root = _history(tmp_path, [('2026-11-30T08:00:00', 2, '8H'),
                               ('2026-12-01T08:00:00', 5, '8H')])
    os.utime(root / 'Report_0' / 'run_manifest.json', (2000000000, 2000000000))
    result = _delta(root, '2026-12-02T08:00:00', '8H')
    assert result.iloc[0]['Lan truoc'] == 5
    assert result.iloc[0]['Chenh lech'] == 2


def test_backfill_and_rerun_exclude_later_and_same_period(tmp_path):
    root = _history(tmp_path, [('2026-11-30T08:00:00', 2, '8H'),
                               ('2026-12-01T08:00:00', 5, '8H'),
                               ('2026-12-02T08:00:00', 9, '8H')])
    result = _delta(root, '2026-12-01T08:00:00', '8H')
    assert result.iloc[0]['Lan truoc'] == 2


def test_untrusted_or_missing_history_is_not_compared(tmp_path):
    root = _history(tmp_path, [('2026-11-30T08:00:00', 2, '8H'),
                               ('2026-12-01T08:00:00', 5, '8H')])
    (root / 'Report_1' / '1. SUMMARY.xlsx').write_bytes(b'tampered')
    assert _delta(root, '2026-12-02T08:00:00', '8H').empty
    assert _delta(root, '2026-11-30T08:00:00', '8H').empty


def test_legacy_signature_uses_current_manifest_not_folder_name(tmp_path):
    root = _history(tmp_path, [('2026-12-01T08:00:00', 5, '8H')])
    current_folder = root / 'Report_current'
    current_folder.mkdir()
    (current_folder / 'run_manifest.json').write_text(json.dumps({
        'run_id': 'b' * 32, 'business_timestamp': '2026-12-02T08:00:00',
        'period_end': '2026-12-02T08:00:00', 'time_slot': '8H',
    }), encoding='utf-8')
    current = pd.DataFrame({'So luong': [7]}, index=pd.Index(['Containers'], name='Hang muc'))
    result = perform_delta_analysis(current, root, 'Report_current')
    assert result.iloc[0]['Chenh lech'] == 2
    assert perform_delta_analysis(current, root, 'Report_02.12.2026_missing').empty
