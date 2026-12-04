"""Production VTOS reports use the recipient's hours and the verified stock source."""

from datetime import datetime
import json
import sys

from openpyxl import Workbook, load_workbook
import pytest

import main
from config import Col
from core.rc_manifest import read_manifest
from core.batch_processor import BatchProcessor
from utils.exceptions import ValidationError


BASELINE = "MSCU1234567"
VIMC_BOX = "MSCU1234568"
VOSCO_BOX = "MSCU1234569"
REPEATED = "MSCU1234570"
STOCK = [Col.CONTAINER, Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION]
GATE = [Col.CONTAINER, Col.VAO_RA, Col.XE_VAO_CONG, Col.XE_RA_CONG, "Hãng KT", Col.FE, Col.ISO, Col.LOCATION]


def timestamp(value):
    return datetime.fromisoformat("2026-11-" + value)


def workbook(path, header, rows):
    book = Workbook()
    book.active.title = "Evidence"
    book.active.append(header)
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()


def stock_row(container, owner):
    return [container, owner, "E", "22G1", "A01"]


def movement(container, owner, time, direction="IN"):
    moment = timestamp(time)
    return [container, direction, moment if direction == "IN" else None,
            moment if direction == "OUT" else None, owner, "E", "22G1", "A01"]


def source(folder, ending, events, *, opening=None, closing=None):
    folder.mkdir()
    baseline = stock_row(BASELINE, "VMC")
    workbook(folder / "TON CU.xlsx", STOCK, [baseline, *(opening or [])])
    workbook(folder / f"TON VTOS {ending}.xlsx", STOCK, [baseline, *(closing or [])])
    workbook(folder / "GATE.xlsx", GATE, events)
    return folder


def run(monkeypatch, folder, output, opening, closing, *, coverage=None, decisions=None):
    args = [
        "main.py", "--input-dir", str(folder), "--output-dir", str(output),
        "--vtos-opening", timestamp(opening).strftime("%Y-%m-%d %H:%M"),
        "--vtos-closing", timestamp(closing).strftime("%Y-%m-%d %H:%M"), "--complete-vtos-gate-export",
    ]
    if decisions:
        args.extend(["--manual-decisions", str(decisions)])
    if coverage:
        args.extend(["--vtos-gate-opening", timestamp(coverage[0]).strftime("%Y-%m-%d %H:%M"),
                     "--vtos-gate-closing", timestamp(coverage[1]).strftime("%Y-%m-%d %H:%M")])
    monkeypatch.setattr(sys, "argv", args)
    code = main.main()
    folder = max(output.glob("Report_*"), key=lambda run: run.stat().st_ctime_ns)
    return code, folder, read_manifest(folder)


def sheet_rows(path, sheet):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        header, *body = list(book[sheet].values)
        return [dict(zip(header, row)) for row in body]
    finally:
        book.close()


def test_failed_manifest_retries_a_temporary_file_lock(tmp_path, monkeypatch):
    from pathlib import Path
    from core import rc_manifest

    bad = movement(VOSCO_BOX, "VOC", "20 10:00:00")
    bad[2] = "invalid time"
    inputs = source(tmp_path / "in", "15H", [bad], closing=[stock_row(VOSCO_BOX, "VOC")])
    atomic_replace = rc_manifest.os.replace
    failed_attempts = []

    def temporarily_locked(src, dst):
        if Path(dst).name == "run_manifest.json":
            payload = json.loads(Path(src).read_text(encoding="utf-8"))
            if payload["status"] == "FAILED":
                failed_attempts.append(payload["status"])
                if len(failed_attempts) == 1:
                    raise PermissionError("simulated temporary manifest lock")
        return atomic_replace(src, dst)

    monkeypatch.setattr(rc_manifest.os, "replace", temporarily_locked)
    monkeypatch.setattr(rc_manifest, "sleep", lambda _: None)
    code, _, manifest = run(monkeypatch, inputs, tmp_path / "out", "20 08:00", "20 15:00",
                            coverage=("20 08:00", "20 15:00"))
    assert code == 1 and manifest["status"] == "FAILED"
    assert failed_attempts == ["FAILED", "FAILED"]


def test_actual_monday_attachments_filter_hours_and_preserve_source_rows(tmp_path, monkeypatch):
    friday_vimc = movement(VIMC_BOX, "vMc", "20 10:00:00")
    friday_vosco = movement(VOSCO_BOX, "vOc", "20 10:00:00")
    first = stock_row(VIMC_BOX, "VMC")
    second = stock_row(VOSCO_BOX, "VOC")
    monday = source(
        tmp_path / "Monday", "8H",
        [friday_vimc, friday_vosco, movement(REPEATED, "SVC", "20 15:00:01"),
         movement(REPEATED, "VOC", "21 15:00:01", "OUT"), movement(REPEATED, "VOC", "22 15:00:01")],
        closing=[first, second, stock_row(REPEATED, "VOC")],
    )
    code, folder, manifest = run(monkeypatch, monday, tmp_path / "out", "20 08:00", "23 08:00",
                                 coverage=("20 08:00", "23 08:00"))
    assert code == 3
    assert not list((folder / "7_Email_Templates").glob("*.xlsx"))
    review = load_workbook(folder / "2. TON_BAI_CHUAN.xlsx", read_only=True)
    rows = iter(review["B14_Cases"].values)
    header = next(rows)
    choices = [{"case_id": row[header.index("case_id")], "action": "KEEP_REPLAY",
                "reason": "Synthetic fixture documents the repeated arrival after departure."} for row in rows]
    review.close()
    import json
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({"schemaVersion": "vtos.manual-decisions@1", "decisions": choices}), encoding="utf-8")
    code, folder, manifest = run(monkeypatch, monday, tmp_path / "out", "20 08:00", "23 08:00",
                                 coverage=("20 08:00", "23 08:00"), decisions=decisions)
    assert code == 0
    assert manifest["carrier_reports"]["VIMC Lines"]["movement_rows"] == 0
    vosco = manifest["carrier_reports"]["Vosco"]
    assert vosco["status"] == "COMPLETE"
    assert vosco["window"] == ["2026-11-20T08:00:00", "2026-11-23T08:00:00"]
    assert vosco["stock_as_of"] == "2026-11-23T08:00:00"
    workbook_path = folder / "7_Email_Templates/BIEN DONG - Vosco - N23.11.2026.xlsx"
    movement_book = load_workbook(workbook_path, read_only=False, data_only=True)
    try:
        props = {prop.name: prop.value for prop in movement_book.custom_doc_props}
        assert props["Carrier"] == "Vosco"
        assert props["WindowStart"] == "2026-11-20T08:00:00"
        assert props["StockBasis"] == "B14_APPROVED"
        assert "2026-11-23 08:00" in movement_book["BIEN DONG"].oddHeader.left.text
    finally:
        movement_book.close()
    movements = sheet_rows(workbook_path, "BIEN DONG")
    assert [row[Col.CONTAINER] for row in movements] == [VOSCO_BOX, REPEATED, REPEATED, REPEATED]
    assert [row["Ngày hoàn tất công việc bãi"] for row in movements] == [
        timestamp("20 10:00:00"), timestamp("20 15:00:01"), timestamp("21 15:00:01"), timestamp("22 15:00:01"),
    ]
    assert [row["Hãng KT"].strip().upper() for row in movements] == ["VOC", "SVC", "VOC", "VOC"]
    assert all(row["F/E"] == "E" and row["Kích cỡ ISO"] == "22G1" for row in movements)
    evidence = sheet_rows(folder / "6_Ton_Theo_Hang/TON_Vosco.xlsx", "Bien_Dong")
    assert [(row[Col.SOURCE_FILE], row["SourceSheet"], row["SourceRow"]) for row in evidence] == [
        ("GATE.xlsx", "Evidence", i) for i in range(3, 7)
    ]
    assert {row["Container"] for row in sheet_rows(
        folder / "7_Email_Templates/TON BAI - Vosco - N23.11.2026.xlsx", "TON BAI"
    )} == {VOSCO_BOX, REPEATED}
    summary = sheet_rows(folder / "9. MOVEMENT_SUMMARY.xlsx", "Vosco_COC_Only")
    assert list(summary[0]) == ["Hạng mục", "20E", "20F", "40E", "40F", "Other", "Total"]
    totals = {item["Hạng mục"]: item["Total"] for item in summary}
    assert totals["GATE IN (Vao)"] == 2
    assert totals["GATE OUT (Ra)"] == 1
    assert totals["TON MOI (Cuoi ky)"] == 2
    assert next(value for label, value in totals.items() if label.startswith("NHAP TAU")) is None
    assert "Vinafco" not in manifest["carrier_reports"]


@pytest.mark.parametrize(("exact", "owner", "blocked", "other"), [
    ("20 08:00:00", "VOC", "Vosco", "VIMC Lines"),
    ("20 15:00:00", "VMC", "VIMC Lines", "Vosco"),
])
def test_exact_report_opening_blocks_only_affected_carrier(tmp_path, monkeypatch, exact, owner, blocked, other):
    folder = source(tmp_path / "source", "8H", [movement(VOSCO_BOX, owner, exact)],
                    closing=[stock_row(VOSCO_BOX, owner)])
    code, output, manifest = run(monkeypatch, folder, tmp_path / "out", "20 08:00", "23 08:00",
                                 coverage=("20 08:00", "23 08:00"))
    assert code == 0
    report = manifest["carrier_reports"][blocked]
    assert report["reasons"] == ["UNRESOLVED_REPORT_BOUNDARY"]
    assert report["boundary_rows"][0]["SourceRow"] == 2
    assert report["boundary_rows"][0]["SourceSheet"] == "Evidence"
    assert manifest["carrier_reports"][other]["status"] == "COMPLETE"
    assert not (output / f"7_Email_Templates/BIEN DONG - {blocked} - N23.11.2026.xlsx").exists()


def test_nominal_export_leaves_vosco_gap_until_adjacent_verified_friday_report(tmp_path, monkeypatch):
    friday = source(tmp_path / "Friday", "15H",
                    [movement(VIMC_BOX, "VLC", "20 10:00:00"), movement(VOSCO_BOX, "SVC", "20 10:00:00")],
                    closing=[stock_row(VIMC_BOX, "VLC"), stock_row(VOSCO_BOX, "SVC")])
    monday = source(tmp_path / "Monday", "8H", [],
                    opening=[stock_row(VIMC_BOX, "VLC"), stock_row(VOSCO_BOX, "SVC")],
                    closing=[stock_row(VIMC_BOX, "VLC"), stock_row(VOSCO_BOX, "SVC")])
    (monday / "vtos_gate_coverage.json").write_text(
        json.dumps({"opening": "2026-11-20 15:00", "closing": "2026-11-23 08:00", "complete_gate_export": True}),
        encoding="utf-8",
    )
    _, _, standalone = run(monkeypatch, monday, tmp_path / "single", "20 15:00", "23 08:00")
    assert standalone["carrier_reports"]["Vosco"]["missing_intervals"] == [
        ["2026-11-20T08:00:00", "2026-11-20T15:00:00"],
    ]
    assert standalone["carrier_reports"]["VIMC Lines"]["status"] == "COMPLETE"
    output = tmp_path / "sequence"
    _, friday_output, friday_manifest = run(monkeypatch, friday, output, "20 08:00", "20 15:00",
                                            coverage=("20 08:00", "20 15:00"))
    assert friday_manifest["carrier_reports"]["VIMC Lines"]["movement_rows"] == 1
    assert friday_manifest["carrier_reports"]["Vosco"]["movement_rows"] == 1
    _, monday_output, monday_manifest = run(monkeypatch, monday, output, "20 15:00", "23 08:00")
    assert monday_manifest["carrier_reports"]["VIMC Lines"]["movement_rows"] == 0
    assert monday_manifest["carrier_reports"]["Vosco"]["movement_rows"] == 1
    assert len(monday_manifest["carrier_reports"]["Vosco"]["source_exports"]) == 2
    assert monday_manifest["carrier_reports"]["Vosco"]["source_exports"][0]["declaration"] == "vtos_gate_coverage.json"
    friday_rows = sheet_rows(friday_output / "6_Ton_Theo_Hang/TON_Vosco.xlsx", "Bien_Dong")
    monday_rows = sheet_rows(monday_output / "6_Ton_Theo_Hang/TON_Vosco.xlsx", "Bien_Dong")
    for key in (Col.CONTAINER, Col.TRANSACTION_TIME, "SourceRow", "SourceSheet", "SourceSHA256"):
        assert friday_rows[0][key] == monday_rows[0][key]


def test_closing_time_boundary_and_missing_physical_afternoon_stock(tmp_path, monkeypatch):
    folder = source(tmp_path / "morning-file", "8H", [movement(VOSCO_BOX, "VOC", "23 15:00:00")],
                    closing=[stock_row(VOSCO_BOX, "VOC")])
    code, _, manifest = run(monkeypatch, folder, tmp_path / "boundary", "23 08:00", "23 15:00")
    assert code == 1
    assert manifest["carrier_reports"]["Vosco"]["reasons"] == ["UNRESOLVED_REPORT_BOUNDARY"]
    workbook(folder / "GATE.xlsx", GATE, [movement(VOSCO_BOX, "VOC", "23 14:59:59")])
    code, _, manifest = run(monkeypatch, folder, tmp_path / "stock", "23 08:00", "23 15:00",
                            coverage=("23 08:00", "23 15:00"))
    assert code == 0
    assert manifest["carrier_reports"]["Vosco"]["reasons"] == ["MATCHING_STOCK_MISSING"]


def test_custom_profile_applies_exact_schedule_with_its_own_provenance(tmp_path, monkeypatch):
    from utils import time_slot_filter

    monkeypatch.setattr(time_slot_filter, "HANG_TAU_TIME_CONFIG", {
        "vmc": {"mode": "split", "ca_sang": {"from": "16:00", "to": "08:00", "cross_day": True}}
    })
    folder = source(tmp_path / "source", "8H", [
        movement(VIMC_BOX, "VMC", "18 15:50:00"), movement(VOSCO_BOX, "VMC", "18 16:00:01"),
    ], closing=[stock_row(VIMC_BOX, "VMC"), stock_row(VOSCO_BOX, "VMC")])
    code, output, manifest = run(monkeypatch, folder, tmp_path / "out", "18 08:00", "19 08:00",
                                 coverage=("18 08:00", "19 08:00"))
    assert code == 0
    report = manifest["carrier_reports"]["VIMC Lines"]
    assert report["schedule_basis"] == "OPERATOR_CONFIGURED"
    assert report["window"][0] == "2026-11-18T16:00:00"
    rows = sheet_rows(output / "6_Ton_Theo_Hang/TON_VIMC_Lines.xlsx", "Bien_Dong")
    assert [row[Col.CONTAINER] for row in rows] == [VOSCO_BOX]


def test_missing_gate_time_keeps_carrier_source_evidence(tmp_path, monkeypatch):
    invalid = movement(VIMC_BOX, "VMC", "23 09:00:00")
    invalid[2] = "not a time"
    folder = source(tmp_path / "source", "15H", [invalid])
    code, _, manifest = run(monkeypatch, folder, tmp_path / "out", "23 08:00", "23 15:00",
                            coverage=("23 08:00", "23 15:00"))
    assert code == 1
    report = manifest["carrier_reports"]["VIMC Lines"]
    assert report["reasons"] == ["INVALID_GATE_TIME"]
    assert report["invalid_time_rows"][0]["SourceFile"] == "GATE.xlsx"
    assert report["invalid_time_rows"][0]["SourceRow"] == 2


def test_no_declaration_blocks_sendable_attachments_and_batch_resume_verifies_sidecar(tmp_path, monkeypatch):
    folder = source(tmp_path / "Monday", "8H", [], closing=[])
    code, output, manifest = run(monkeypatch, folder, tmp_path / "single", "20 08:00", "23 08:00")
    assert code == 0
    assert "GATE_COVERAGE_UNCONFIRMED" in manifest["carrier_reports"]["VIMC Lines"]["reasons"]
    assert not list((output / "7_Email_Templates").glob("*.xlsx"))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([{"folder": "Monday", "opening": "2026-11-20 08:00", "closing": "2026-11-23 08:00",
                                 "complete_gate_export": True}]), encoding="utf-8")
    declaration = {"opening": "2026-11-20 08:00", "closing": "2026-11-23 08:00", "complete_gate_export": True}
    declared = folder / "vtos_gate_coverage.json"
    declared.write_text(json.dumps(declaration), encoding="utf-8")
    processor = BatchProcessor(tmp_path, tmp_path / "batch")
    assert processor.run_vtos_batch(plan)[0]["status"] == "SUCCESS"
    assert processor.run_vtos_batch(plan)[0]["status"] == "RESUMED"
    declared.write_text(json.dumps(dict(declaration, opening="2026-11-20 15:00")), encoding="utf-8")
    with pytest.raises(ValidationError, match="đã thay đổi"):
        processor.run_vtos_batch(plan)


def test_explicit_cli_source_cannot_be_resumed_by_batch_without_envelope(tmp_path, monkeypatch):
    folder = source(tmp_path / "Monday", "8H", [])
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([{"folder": "Monday", "opening": "2026-11-20 08:00", "closing": "2026-11-23 08:00",
                                 "complete_gate_export": True}]), encoding="utf-8")
    output = tmp_path / "batch"
    code, _, _ = run(monkeypatch, folder, output, "20 08:00", "23 08:00",
                     coverage=("20 08:00", "23 08:00"))
    assert code == 0
    with pytest.raises(ValidationError, match="đã thay đổi"):
        BatchProcessor(tmp_path, output).run_vtos_batch(plan)
