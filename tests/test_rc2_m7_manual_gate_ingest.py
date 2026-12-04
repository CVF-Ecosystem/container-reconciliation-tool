"""Historical split VTOS workbooks share row provenance with combined exports."""

from datetime import datetime
import json

import pytest
from openpyxl import Workbook

from config import Col
from core.pipeline import FindFilesStep, PipelineContext
from core.rc_integrity import validate_and_scope
from core.vtos_period import VTOSPeriod
from data.data_loader import load_all_data
from reports.carrier_scope import gate_export_inputs, select_gate_sources
from utils.exceptions import ValidationError


STOCK = [Col.CONTAINER, Col.OPERATOR, Col.FE, Col.ISO]
GATE = [Col.CONTAINER, "Vào/ Ra", "Hãng KT", Col.XE_VAO_CONG, Col.XE_RA_CONG]
OPEN = datetime(2025, 7, 10, 8)
CLOSE = datetime(2025, 7, 10, 15)
A, B, C = "MSCU1234567", "MSCU1234568", "MSCU1234569"


def _workbook(path, headers, rows):
    book = Workbook()
    book.active.append(headers)
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()


def test_split_and_combined_gate_keep_same_events_and_distinct_physical_sources(tmp_path):
    incoming = [B, "Vào", "VMC", "10/07/2025 08:04:53", None]
    outgoing = [A, "Ra", "VOC", None, "10/07/2025 12:55:21"]
    _workbook(tmp_path / "GATE IN.xlsx", GATE, [incoming])
    _workbook(tmp_path / "GATE OUT.xlsx", GATE, [outgoing])
    _workbook(tmp_path / "GATE.xlsx", GATE, [incoming, outgoing])
    _workbook(tmp_path / "TON CU.xlsx", STOCK, [[A, "VOC", "E", "22G1"]])
    _workbook(tmp_path / "TON MOI.xlsx", STOCK, [[B, "VMC", "E", "22G1"]])
    expected = [(B, datetime(2025, 7, 10, 8, 4, 53)), (A, datetime(2025, 7, 10, 12, 55, 21))]
    for mode in ("combined", "split"):
        ctx = PipelineContext(tmp_path, tmp_path, vtos_period=VTOSPeriod(OPEN, CLOSE), vtos_gate_source=mode)
        FindFilesStep().execute(ctx)
        reports = tmp_path / mode
        accounting = {}
        data = load_all_data(ctx.files_to_process, tmp_path, reports, source_accounting=accounting, manual_vtos=True)
        for index, role in enumerate(("gate_in", "gate_out")):
            row = data[role].iloc[0]
            assert (row[Col.CONTAINER], row[Col.TRANSACTION_TIME]) == expected[index]
            file = f"GATE {('IN', 'OUT')[index]}.xlsx" if mode == "split" else "GATE.xlsx"
            assert row[Col.SOURCE_FILE] == file
            assert row["SourceRow"] == (index + 2 if mode == "combined" else 2)
            assert isinstance(row["OriginalTransactionTime"], str)
            assert row["SourceSHA256"]
        evidence = gate_export_inputs(ctx.input_manifest)
        if mode == "split":
            assert set(evidence) == {"gate_in", "gate_out"}
        else:
            assert evidence["file"] == "GATE.xlsx"


def test_mixed_requires_explicit_family_and_missing_split_side_fails(tmp_path):
    mixed = {"gate_combined": "GATE.xlsx", "gate_in": "GATE IN.xlsx", "gate_out": "GATE OUT.xlsx"}
    with pytest.raises(ValidationError) as error:
        select_gate_sources(mixed, tmp_path)
    assert error.value.details["source_reason"] == "AMBIGUOUS_GATE_SOURCE"
    with pytest.raises(ValidationError) as error:
        select_gate_sources({"gate_in": "GATE IN.xlsx"}, tmp_path)
    assert error.value.details["source_reason"] == "INCOMPLETE_GATE_SOURCE"
    (tmp_path / "vtos_gate_coverage.json").write_text(json.dumps({"gate_source": "split"}), encoding="utf-8")
    assert select_gate_sources(mixed, tmp_path) == ("gate_in", "gate_out")


def test_meridiem_and_postcutoff_leg_keep_original_source_evidence(tmp_path):
    _workbook(tmp_path / "TON CU.xlsx", STOCK, [[A, "VMC", "E", "22G1"]])
    _workbook(tmp_path / "TON MOI.xlsx", STOCK, [[A, "VMC", "E", "22G1"], [B, "VOC", "E", "22G1"]])
    _workbook(tmp_path / "GATE IN.xlsx", GATE, [])
    _workbook(tmp_path / "GATE OUT.xlsx", GATE, [])
    _workbook(tmp_path / "NHAP TAU.xlsx", STOCK + [Col.NGAY_NHAP_BAI], [
        [B, "VOC", "E", "22G1", "7/10/2025 9:21:56 AM"],
        [C, "VOC", "E", "22G1", "7/10/2025 3:03:01 PM"],
    ])
    files = {"ton_cu": "TON CU.xlsx", "ton_moi": "TON MOI.xlsx", "gate_in": "GATE IN.xlsx",
             "gate_out": "GATE OUT.xlsx", "nhap_tau": "NHAP TAU.xlsx"}
    accounting = {}
    report = tmp_path / "report"
    frames = load_all_data(files, tmp_path, report, source_accounting=accounting, manual_vtos=True, legacy_meridiem=True)
    assert frames["gate_in"].empty and frames["gate_out"].empty
    exceptions = []
    scoped = validate_and_scope(
        frames, report, OPEN, CLOSE, vtos_period=VTOSPeriod(OPEN, CLOSE), source_accounting=accounting,
        manual_list_replay=True, period_exceptions=exceptions, sequence_exceptions=[],
    )
    assert scoped["nhap_tau"][Col.TRANSACTION_TIME].tolist() == [datetime(2025, 7, 10, 9, 21, 56)]
    late = exceptions[0].iloc[0]
    assert late[Col.TRANSACTION_TIME] == datetime(2025, 7, 10, 15, 3, 1)
    assert late["OriginalTransactionTime"] == "7/10/2025 3:03:01 PM"
    assert late["SourceRow"] == 3
    assert late["RejectReason"] == "UNRESOLVED_PERIOD_PLACEMENT"
    assert (report / "outside_period.xlsx").exists()
    assert accounting["gate_in"]["sheets"][0]["counts"]["physical"] == 0
    assert [row["reason"] for row in accounting["nhap_tau"]["sheets"][0]["rows"]] == [
        None, "UNRESOLVED_PERIOD_PLACEMENT",
    ]
