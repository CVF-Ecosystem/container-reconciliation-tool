"""M1 integration checks using synthetic Excel files and an isolated SQLite store."""
import json
from datetime import datetime

import pandas as pd
import pytest

from config import Col
from core.pipeline import PipelineContext, ReconciliationPipeline
from core.rc_publish import POINTER
from utils.exceptions import DataLoadError, ValidationError
from utils.history_db import HistoryDatabase


def m1_stock(location='A15'):
    return pd.DataFrame({
        Col.CONTAINER: ['TEST001', 'TEST002'], Col.OPERATOR: ['VMC', 'VMC'],
        Col.FE: ['E', 'E'], Col.ISO: ['22G1', '22G1'],
        Col.LOCATION: [location, location],
    })


def m1_inputs(path, *, opening=True, opening_location='A15', current_location='A15'):
    path.mkdir()
    m1_stock(current_location).to_excel(path / 'TON MOI.xlsx', index=False)
    if opening:
        m1_stock(opening_location).to_excel(path / 'TON CU.xlsx', index=False)
    for name in ('GATE IN', 'GATE OUT', 'NHAP TAU', 'XUAT TAU', 'N-RESTOW', 'X-RESTOW'):
        pd.DataFrame(columns=[Col.CONTAINER, Col.OPERATOR, Col.FE, Col.PHUONG_AN,
                              Col.VAO_RA]).to_excel(path / (name + '.xlsx'), index=False)
    return path


def m1_run(inp, out, start, end, slot):
    return ReconciliationPipeline().run(PipelineContext(
        input_dir=inp, output_dir=out, run_time=end,
        period_start=start, period_end=end, time_slot=slot))


def m1_prior(tmp_path):
    out = tmp_path / 'out'
    prior = m1_run(m1_inputs(tmp_path / 'prior'), out,
                   datetime(2026, 1, 8, 8), datetime(2026, 1, 8, 15), '15H')
    manifest = json.loads((prior.report_folder / 'run_manifest.json').read_text(encoding='utf-8'))
    assert manifest['status'] == 'SUCCESS'
    assert manifest['data_status'] == 'NO_KNOWN_EXCEPTION'
    return out, prior


def test_m1_pipeline_shift_snapshots_and_recovery_match_excel(tmp_path, monkeypatch):
    monkeypatch.setenv('APP_MODE', 'desktop')
    monkeypatch.delenv('DISABLE_PICKLE_STATE', raising=False)
    out = tmp_path / 'out'
    for name, start, end, slot, location in (
        ('shift8', datetime(2026, 1, 7, 15), datetime(2026, 1, 8, 8), '8H', 'A08'),
        ('shift15', datetime(2026, 1, 8, 8), datetime(2026, 1, 8, 15), '15H', 'A15'),
        ('daily', datetime(2026, 1, 7, 8), datetime(2026, 1, 8, 8), None, 'ADAY'),
    ):
        opening = 'A08' if name == 'shift15' else location
        ctx = m1_run(m1_inputs(tmp_path / name, opening_location=opening,
                               current_location=location), out, start, end, slot)
        counts = ctx.main_results['counts']
        assert counts['khop_chuan'] + counts['dao_chuyen_noi_bai'] == 2
        assert ctx.main_results['counts']['future_moves'] == 0
        assert ctx.main_results['counts']['suspicious_dates'] == 0
    db = HistoryDatabase(out)
    for slot, location in (('8H', 'A08'), ('15H', 'A15'), (None, 'ADAY')):
        frame = db.get_snapshot_for_date_slot(datetime(2026, 1, 8), slot)
        assert set(frame[Col.CONTAINER]) == {'TEST001', 'TEST002'}
        assert set(frame['Vị trí bãi']) == {location}
    start, end = datetime(2026, 1, 8, 15), datetime(2026, 1, 9, 8)
    recovered = m1_run(m1_inputs(tmp_path / 'recovered', opening=False), out, start, end, '8H')
    explicit = m1_run(m1_inputs(tmp_path / 'explicit'), out, start, end, '8H')
    assert recovered.baseline_origin == 'exact_previous_verified_database_snapshot'
    assert explicit.baseline_origin == 'excel'
    for ctx in (recovered, explicit):
        counts = ctx.main_results['counts']
        assert (counts['khop_chuan'], counts['chenh_lech_duong'], counts['chenh_lech_am']) == (2, 0, 0)
        assert counts['future_moves'] == counts['suspicious_dates'] == 0


def test_m1_conflicting_explicit_opening_holds_prior_publication(tmp_path, monkeypatch):
    monkeypatch.setenv('APP_MODE', 'desktop')
    out, _ = m1_prior(tmp_path)
    pointer = (out / POINTER).read_bytes()
    inp = m1_inputs(tmp_path / 'conflict', opening_location='OTHER')
    with pytest.raises(ValidationError, match='TỒN CŨ không khớp'):
        m1_run(inp, out, datetime(2026, 1, 8, 15), datetime(2026, 1, 9, 8), '8H')
    assert (out / POINTER).read_bytes() == pointer


@pytest.mark.parametrize('bad_manifest', ['bad_digest', [], 'not-an-object', {}])
def test_m1_unverified_prior_manifest_refused(tmp_path, monkeypatch, bad_manifest):
    monkeypatch.setenv('APP_MODE', 'desktop')
    out, prior = m1_prior(tmp_path)
    m1_run(m1_inputs(tmp_path / 'daily'), out, datetime(2026, 1, 7, 8),
           datetime(2026, 1, 8, 8), None)
    pointer = (out / POINTER).read_bytes()
    manifest_path = prior.report_folder / 'run_manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if bad_manifest == 'bad_digest':
        manifest['snapshot_digest'] = 'incorrect'
    else:
        manifest = bad_manifest
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    with pytest.raises(DataLoadError):
        m1_run(m1_inputs(tmp_path / 'recover', opening=False), out,
               datetime(2026, 1, 8, 15), datetime(2026, 1, 9, 8), '8H')
    assert (out / POINTER).read_bytes() == pointer


def test_m1_preview_preserves_prior_publication(tmp_path, monkeypatch):
    monkeypatch.setenv('APP_MODE', 'desktop')
    out, _ = m1_prior(tmp_path)
    pointer = (out / POINTER).read_bytes()
    inp = m1_inputs(tmp_path / 'preview')
    ctx = ReconciliationPipeline().run(PipelineContext(input_dir=inp, output_dir=out))
    manifest = json.loads((ctx.report_folder / 'run_manifest.json').read_text(encoding='utf-8'))
    assert manifest['status'] == 'PREVIEW'
    assert (out / POINTER).read_bytes() == pointer



def m1_legacy_source(root, *, altered=False, extra=False):
    import sqlite3
    root.mkdir()
    path = root / HistoryDatabase.DB_FILENAME
    with sqlite3.connect(path) as conn:
        conn.execute('''CREATE TABLE container_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_date DATE NOT NULL,
            container_id TEXT NOT NULL, fe TEXT, iso TEXT, operator TEXT,
            location TEXT, job_order TEXT, ngay_nhap_bai DATE,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(snapshot_date, container_id))''')
        if altered:
            conn.execute('ALTER TABLE container_snapshots ADD COLUMN time_slot TEXT')
        if extra:
            conn.execute('ALTER TABLE container_snapshots ADD COLUMN unrecognized TEXT')
        conn.execute("INSERT INTO container_snapshots (id,snapshot_date,container_id,fe) VALUES (15,'2026-01-01','RETAIN','F')")
        conn.execute("INSERT INTO container_snapshots (id,snapshot_date,container_id) VALUES (40,'2026-01-02','DELETED')")
        conn.execute('DELETE FROM container_snapshots WHERE id=40')
    return path


@pytest.mark.parametrize('altered', [False, True])
def test_m1_staged_legacy_migration_preserves_source_and_slot_data(tmp_path, altered):
    import hashlib
    import sqlite3
    from core.rc_publish import prepare_state
    root = tmp_path / 'legacy'
    source = m1_legacy_source(root, altered=altered)
    original = hashlib.sha256(source.read_bytes()).hexdigest()
    staged = prepare_state(root, 'a' * 32, HistoryDatabase.DB_FILENAME)
    db = HistoryDatabase(staged, migrate_legacy=True)
    with sqlite3.connect(db.db_path) as conn:
        assert conn.execute('SELECT id, container_id, fe FROM container_snapshots').fetchall() == [(15, 'RETAIN', 'F')]
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='container_snapshots'").fetchone()[0] >= 40
    when = datetime(2026, 1, 8)
    expected = {
        '8H': ('A08', {'OVERLAP', 'EIGHT'}),
        '15H': ('A15', {'OVERLAP', 'FIFTEEN'}),
        None: ('ADAY', {'OVERLAP', 'DAILY'}),
    }
    for slot, (location, ids) in expected.items():
        frame = m1_stock(location)
        frame[Col.CONTAINER] = sorted(ids)
        assert db.save_daily_snapshot_with_slot(frame, when, slot) == 2
    replacement = m1_stock('REWRITE')
    replacement[Col.CONTAINER] = ['OVERLAP', 'EIGHT_NEW']
    assert db.save_daily_snapshot_with_slot(replacement, when, '8H') == 2
    expected['8H'] = ('REWRITE', {'OVERLAP', 'EIGHT_NEW'})
    for slot, (location, ids) in expected.items():
        result = db.get_snapshot_for_date_slot(when, slot)
        assert set(result[Col.CONTAINER]) == ids
        assert set(result['Vị trí bãi']) == {location}
    HistoryDatabase(staged, migrate_legacy=True)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original
    with sqlite3.connect(db.db_path) as conn:
        assert conn.execute("SELECT container_id FROM container_snapshots WHERE id=15").fetchone() == ('RETAIN',)


def test_m1_unknown_legacy_schema_refuses_atomically(tmp_path):
    import sqlite3
    from core.rc_publish import prepare_state
    root = tmp_path / 'legacy'
    source = m1_legacy_source(root, extra=True)
    original = source.read_bytes()
    staged = prepare_state(root, 'b' * 32, HistoryDatabase.DB_FILENAME)
    staged_path = staged / HistoryDatabase.DB_FILENAME
    before = staged_path.read_bytes()
    with pytest.raises(sqlite3.DatabaseError, match='Unrecognized legacy snapshot schema'):
        HistoryDatabase(staged, migrate_legacy=True)
    assert staged_path.read_bytes() == before
    assert source.read_bytes() == original


def test_m1_read_only_missing_database_creates_nothing(tmp_path):
    missing = tmp_path / 'does-not-exist'
    db = HistoryDatabase(missing, read_only=True)
    assert not db.supports_snapshot_recovery()
    assert not missing.exists()


def test_m1_in_memory_conflict_with_excel_preserves_publication(tmp_path, monkeypatch):
    monkeypatch.setenv('APP_MODE', 'desktop')
    out, _ = m1_prior(tmp_path)
    pointer = (out / POINTER).read_bytes()
    inp = m1_inputs(tmp_path / 'memory-conflict', opening_location='OTHER')
    ctx = PipelineContext(input_dir=inp, output_dir=out,
                          run_time=datetime(2026, 1, 9, 8),
                          period_start=datetime(2026, 1, 8, 15),
                          period_end=datetime(2026, 1, 9, 8), time_slot='8H',
                          opening_snapshot=m1_stock('A15'))
    with pytest.raises(ValidationError, match='TỒN CŨ không khớp'):
        ReconciliationPipeline().run(ctx)
    assert (out / POINTER).read_bytes() == pointer


def test_m1_backdated_recovery_uses_exact_predecessor(tmp_path, monkeypatch):
    monkeypatch.setenv('APP_MODE', 'desktop')
    out, _ = m1_prior(tmp_path)
    m1_run(m1_inputs(tmp_path / 'newer', opening_location='NEW', current_location='NEW'),
           out, datetime(2026, 1, 10, 8), datetime(2026, 1, 10, 15), '15H')
    ctx = m1_run(m1_inputs(tmp_path / 'backdated', opening=False), out,
                 datetime(2026, 1, 8, 15), datetime(2026, 1, 9, 8), '8H')
    assert ctx.baseline_origin == 'exact_previous_verified_database_snapshot'
    assert set(ctx.file_dfs['ton_cu'][Col.LOCATION]) == {'A15'}
    assert ctx.main_results['counts']['khop_chuan'] == 2
    assert ctx.main_results['counts']['chenh_lech_duong'] == 0



def test_m1_batch_stops_on_conflicting_next_opening(tmp_path, monkeypatch):
    from datetime import date
    from core.batch_processor import BatchProcessor, DateSlot
    monkeypatch.setenv('APP_MODE', 'desktop')
    root = tmp_path / 'input'
    root.mkdir()
    first = m1_inputs(root / 'first')
    conflict = m1_inputs(root / 'conflict', opening_location='OTHER')
    keys = {
        'ton_cu': 'TON CU.xlsx', 'ton_moi': 'TON MOI.xlsx',
        'gate_in': 'GATE IN.xlsx', 'gate_out': 'GATE OUT.xlsx',
        'nhap_tau': 'NHAP TAU.xlsx', 'xuat_tau': 'XUAT TAU.xlsx',
        'nhap_shifting': 'N-RESTOW.xlsx', 'xuat_shifting': 'X-RESTOW.xlsx',
    }
    slots = [DateSlot(date(2026, 1, 8), '8H'), DateSlot(date(2026, 1, 8), '15H')]
    out = tmp_path / 'out'
    processor = BatchProcessor(root, out)
    processor.grouped_files_slot = {
        slot: {key: str((folder / filename).relative_to(root)) for key, filename in keys.items()}
        for slot, folder in zip(slots, (first, conflict))
    }
    results = processor.run_batch_slots(slots)
    assert results[0]['success']
    assert not results[1]['success']
    assert 'TỒN CŨ không khớp' in results[1]['error']
    pointer = json.loads((out / POINTER).read_text(encoding='utf-8'))
    assert pointer['report_folder'] == str(results[0]['report_folder'].resolve())
