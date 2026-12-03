"""M3 batch continuity tests with real Excel inputs and isolated publications."""

import json
from datetime import date

import pytest

from core.batch_processor import BatchProcessor, DateSlot
from core.rc_publish import POINTER
from core_logic import find_input_files_from_dir
from tests.test_rc2_m1_history import m1_inputs


@pytest.mark.parametrize("opening", ["absent", "conflict", "confirmed"])
def test_reviewed_overnight_chain_requires_matching_independent_stock(
    tmp_path, monkeypatch, opening
):
    monkeypatch.setenv("APP_MODE", "desktop")
    root = tmp_path / "input"
    root.mkdir()
    first = m1_inputs(root / "first")
    second = m1_inputs(
        root / "second",
        opening=opening != "absent",
        opening_location="OTHER" if opening == "conflict" else "A15",
    )
    third = m1_inputs(root / "third", opening=False)
    slots = [
        DateSlot(date(2026, 1, 8), "15H"),
        DateSlot(date(2026, 1, 9), "8H"),
        DateSlot(date(2026, 1, 9), "15H"),
    ]
    output = tmp_path / "out"
    batch = BatchProcessor(root, output)
    for slot, folder in zip(slots, (first, second, third)):
        files = find_input_files_from_dir(folder)
        if folder == first:
            files.pop("xuat_tau")  # Missing ship source requires review.
        batch.grouped_files_slot[slot] = {
            key: str((folder / name).relative_to(root)) for key, name in files.items()
        }

    results = batch.run_batch_slots(slots)
    assert results[0]["data_status"] == "REVIEW_REQUIRED"
    pointer = json.loads((output / POINTER).read_text(encoding="utf-8"))
    if opening == "confirmed":
        assert [row["status"] for row in results] == ["SUCCESS"] * 3
        assert results[1]["data_status"] == "NO_KNOWN_EXCEPTION"
        for row, origin in zip(results[1:], ("excel", "previous_successful_period")):
            manifest = json.loads(
                (row["report_folder"] / "run_manifest.json").read_text(encoding="utf-8")
            )
            assert manifest["baseline_origin"] == origin
            assert manifest["counts"]["khop_chuan"] == 2
        assert pointer["report_folder"] == str(results[2]["report_folder"].resolve())
    else:
        assert not results[1]["success"]
        reason = "kỳ trước" if opening == "absent" else "không khớp"
        assert reason in results[1]["error"].lower()
        assert results[2]["status"] == "BLOCKED"
        assert pointer["report_folder"] == str(results[0]["report_folder"].resolve())


def test_explicit_period_replays_events_outside_legacy_config_range(
    tmp_path, monkeypatch
):
    from datetime import datetime
    from config import Col
    from core import reconciliation_engine
    from tests.test_rc2_m1_history import m1_run
    from tests.test_rc2_m2_parity import fixture as write_combined_inputs

    monkeypatch.setenv("APP_MODE", "desktop")
    monkeypatch.setattr(reconciliation_engine, "START_DATE", "01/03/2026")
    monkeypatch.setattr(reconciliation_engine, "END_DATE", "02/03/2026")
    folder = tmp_path / "input"
    write_combined_inputs(folder, "GATE IN OUT.xlsx", Col.VAO_RA, "IN", "OUT")
    ctx = m1_run(
        folder, tmp_path / "out", datetime(2026, 1, 7, 8), datetime(2026, 1, 8, 8), None
    )
    assert ctx.simple_results["khop"] == {"IN0001"}
    assert ctx.main_results["ton_chuan"][Col.CONTAINER].tolist() == ["IN0001"]
    assert ctx.main_results["counts"]["ton_ly_thuyet"] == 1
