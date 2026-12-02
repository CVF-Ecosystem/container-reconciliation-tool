"""Local-agent integration regressions: requires a full applied baseline checkout."""
from datetime import date, datetime
import pandas as pd
import pytest
from config import Col
from core_logic import find_input_files_from_dir
from core.batch_processor import BatchProcessor, DateSlot
from core.rc_integrity import normalize_baseline
from core.reconciliation_engine import perform_reconciliation
from core.advanced_checker import perform_simple_reconciliation
from utils.exceptions import ValidationError


def test_single_classifier_uses_one_role(tmp_path):
    for name in ('TON MOI.xlsx', 'GATE IN OUT.xlsx'):
        (tmp_path / name).touch()
    assert find_input_files_from_dir(tmp_path) == {'gate_combined': 'GATE IN OUT.xlsx', 'ton_moi': 'TON MOI.xlsx'}


def test_single_classifier_rejects_duplicate_files(tmp_path):
    for name in ('TON MOI.xlsx', 'GATE IN A.xlsx', 'GATE IN B.xlsx'):
        (tmp_path / name).touch()
    with pytest.raises(ValidationError):
        find_input_files_from_dir(tmp_path)


def test_batch_stops_after_failed_period(tmp_path, monkeypatch):
    processor = BatchProcessor(tmp_path, tmp_path)
    slots = [DateSlot(date(2026, 1, d), None) for d in (8, 9, 10)]
    processor.grouped_files_slot = {slot: {'ton_moi': 'placeholder.xlsx'} for slot in slots}
    seen = []
    def process(slot, first):
        seen.append(slot)
        if slot == slots[1]:
            return {'slot': slot, 'date': slot.date_value, 'success': False, 'error': 'fixture failure'}
        return {'slot': slot, 'date': slot.date_value, 'success': True, 'ton_moi_df': pd.DataFrame({Col.CONTAINER: ['DEMO1']})}
    monkeypatch.setattr(processor, '_process_single_slot', process)
    result = processor.run_batch_slots(slots)
    assert seen == slots[:2]
    assert result[2]['status'] == 'BLOCKED'


def test_previous_ton_moi_is_opening_state_for_both_engines(tmp_path):
    stock = pd.DataFrame({Col.CONTAINER: ['DEMO1'], Col.OPERATOR: ['VMC'], Col.FE: ['E'],
                          Col.ISO: ['22G1'], Col.LOCATION: ['A01'], Col.PHUONG_AN: [''],
                          Col.TRANSACTION_TIME: [pd.Timestamp('2026-01-07')], Col.SOURCE_KEY: ['ton_moi'],
                          Col.MOVE_TYPE: ['UNKNOWN'], Col.SOURCE_FILE: ['TON MOI.xlsx']})
    data = {'ton_cu': normalize_baseline(stock), 'ton_moi': stock}
    main = perform_reconciliation(data, tmp_path, datetime(2026, 1, 8, 8))
    assert main['counts']['khop_chuan'] == 1
    assert perform_simple_reconciliation(data)['khop'] == {'DEMO1'}
