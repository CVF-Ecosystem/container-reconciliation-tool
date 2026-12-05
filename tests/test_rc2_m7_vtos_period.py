"""VTOS stock window, complete Gate export and normal CLI/batch integration."""

import json
import sys

import pytest
from openpyxl import Workbook, load_workbook

import main
from config import Col
from core.batch_processor import BatchProcessor
from core.rc_manifest import read_manifest
from core.vtos_period import INVENTORY_BOOK, REPLAY_SHEET, VTOSPeriod, load_vtos_batch, parse_local_timestamp
from utils.exceptions import ValidationError


A, B, C, D = "MSCU1234567", "MSCU1234568", "MSCU1234569", "MSCU1234570"
STOCK = [Col.CONTAINER, Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION]
GATE = [Col.CONTAINER, Col.VAO_RA, Col.XE_VAO_CONG, Col.XE_RA_CONG, "Hãng KT", Col.FE, Col.ISO, Col.LOCATION]


def stamp(value):
    return parse_local_timestamp(f"2026-11-{value}")


def write_excel(path, headers, rows):
    book = Workbook()
    book.active.append(headers)
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()


def gate(container, value, direction="IN"):
    return [container, direction, value if direction == "IN" else None,
            value if direction == "OUT" else None, "VMC", "E", "22G1", "B01"]


def fixture_folder(folder, opening=(A,), closing=(A, B), moves=()):
    folder.mkdir(parents=True)
    for name, containers in (("TON CU.xlsx", opening), ("TON VTOS 8H.xlsx", closing)):
        write_excel(folder / name, STOCK, [[item, "VMC", "E", "22G1", "A02"] for item in containers])
    write_excel(folder / "GATE.xlsx", GATE, moves)
    write_excel(folder / "TON MOI (SAU KTRA).xlsx", STOCK, [[D, "VOC", "F", "42G1", "Z99"]])
    return folder


def cli(monkeypatch, input_dir, output_dir, *args):
    monkeypatch.setattr(sys, "argv", ["main.py", "--input-dir", str(input_dir), "--output-dir", str(output_dir), *args])
    return main.main()


def report_dirs(output):
    return sorted(output.glob("Report_*"), key=lambda path: path.stat().st_ctime_ns)


def test_cli_preserves_early_gate_time_and_exports_distinct_replay_stock(tmp_path, monkeypatch):
    source = fixture_folder(
        tmp_path / "in", closing=(A, B, D),
        moves=[gate(B, stamp("20 07:45")), gate(C, stamp("20 08:00")), gate(C, stamp("22 10:10"), "OUT")],
    )
    write_excel(source / "RESTOW.xlsx", STOCK + ["Hướng công việc", Col.RESTOW_COMPLETED], [
        [D, "VMC", "E", "22G1", "A02", "Shifting Discharge", "20/11/2026 14:59:59"],
        [D, "VMC", "E", "22G1", "A02", "Shifting Loading", "20/11/2026 15:00:01"],
    ])
    output = tmp_path / "result"
    assert cli(monkeypatch, source, output, "--date", "2026-11-23", "--slot", "8H") == 1
    assert cli(monkeypatch, source, output, "--vtos-opening", "2026-11-20 08:00",
               "--vtos-closing", "2026-11-23 08:00", "--complete-vtos-gate-export") == 3
    path = next(path for path in report_dirs(output) if read_manifest(path)["status"] == "REVIEW_REQUIRED")
    manifest = read_manifest(path)
    assert manifest["vtos_period"]["gate_before_opening"] == 1
    assert manifest["vtos_period"]["declared_gate_export_window"] == ["2026-11-20T08:00:00", "2026-11-23T08:00:00"]
    assert manifest["vtos_period"]["raw_vtos_stock_rows"] == 3
    assert manifest["vtos_period"]["replay_stock_rows"] == 2
    assert manifest["counts"]["chenh_lech_duong"] == 1
    assert {row["file"] for row in manifest["inputs"].values()} == {
        "GATE.xlsx", "TON CU.xlsx", "TON VTOS 8H.xlsx", "RESTOW.xlsx",
    }
    assert manifest["source_accounting"]["shifting_combined"]["sheets"][0]["counts"]["accepted"] == 2
    timing_row = manifest["source_accounting"]["gate_combined"]["sheets"][0]["rows"][0]
    assert timing_row["period_warning"] == "GATE_BEFORE_OPENING"
    assert timing_row["warning"] == "ISO_6346"
    with (path / INVENTORY_BOOK).open("rb") as stream:
        book = load_workbook(stream, read_only=True, data_only=True)
        headers, *replayed = list(book[REPLAY_SHEET].values)
        assert [row[0] for row in replayed] == [A, B]
        assert replayed[1][headers.index(Col.OPERATOR)] == "VMC"
        assert replayed[0][headers.index(Col.SOURCE_FILE)] == "TON CU.xlsx"
        headings, warning = list(book["Gate_Lech_Gio"].values)
        assert warning[headings.index(Col.TRANSACTION_TIME)] == stamp("20 07:45")
        assert warning[headings.index("TransactionTimeField")] == Col.XE_VAO_CONG
        assert warning[headings.index("SourceRow")] == 2
        assert warning[headings.index("WarningReason")] == "GATE_BEFORE_OPENING"
        assert book["Lech_Thuoc_Tinh"].max_row == 2
        book.close()
    assert cli(monkeypatch, source, output, "--vtos-opening", "2026-11-20 08:00",
               "--vtos-closing", "2026-11-23 08:00", "--complete-vtos-gate-export") == 3


@pytest.mark.parametrize(("value", "reason"), [
    (stamp("20 15:00"), "OUTSIDE_PERIOD"),
    ("2026-11-20", "MISSING_OR_INVALID_TIME"),
    ("invalid", "MISSING_OR_INVALID_TIME"),
])
def test_vtos_refuses_exact_closing_or_invalid_gate_time(tmp_path, monkeypatch, value, reason):
    source = fixture_folder(tmp_path / "in", moves=[gate(B, value)])
    output = tmp_path / "result"
    assert cli(monkeypatch, source, output, "--vtos-opening", "2026-11-20 08:00",
               "--vtos-closing", "2026-11-20 15:00", "--complete-vtos-gate-export") == 1
    manifest = read_manifest(report_dirs(output)[0])
    assert manifest["source_accounting"]["gate_combined"]["sheets"][0]["rows"][0]["reason"] == reason


def test_complete_gate_confirmation_does_not_admit_early_restow(tmp_path, monkeypatch):
    source = fixture_folder(tmp_path / "in", moves=[gate(B, stamp("20 08:00"))])
    write_excel(source / "RESTOW.xlsx", STOCK + ["Hướng công việc", Col.RESTOW_COMPLETED], [
        [C, "VMC", "E", "22G1", "A02", "Shifting Discharge", "20/11/2026 07:59:59"],
    ])
    output = tmp_path / "result"
    assert cli(monkeypatch, source, output, "--vtos-opening", "2026-11-20 08:00",
               "--vtos-closing", "2026-11-20 15:00", "--complete-vtos-gate-export") == 1
    manifest = read_manifest(report_dirs(output)[0])
    assert manifest["source_accounting"]["shifting_combined"]["sheets"][0]["rows"][0]["reason"] == "OUTSIDE_PERIOD"


def test_batch_stop_resume_handover_and_repeated_gate_refusal(tmp_path, monkeypatch):
    first = fixture_folder(tmp_path / "Friday", closing=(A, B),
                           moves=[gate(B, stamp("20 07:55"))])
    second = fixture_folder(tmp_path / "Weekend", opening=(A, B), closing=(A, B, C),
                            moves=[gate(B, stamp("20 07:55")), gate(C, stamp("20 08:00"))])
    fixture_folder(tmp_path / "Monday", opening=(A, B, C), closing=(B, C),
                   moves=[gate(A, stamp("23 08:00"), "OUT")])
    plan = tmp_path / "vtos.json"
    entries = [
        {"folder": folder, "opening": f"2026-11-{opening}", "closing": f"2026-11-{closing}",
         "complete_gate_export": True}
        for folder, opening, closing in (
            ("Friday", "19 08:00", "20 08:00"),
            ("Weekend", "20 08:00", "23 08:00"),
            ("Monday", "23 08:00", "23 15:00"),
        )
    ]
    plan.write_text(json.dumps(entries), encoding="utf-8")
    output = tmp_path / "result"
    processor = BatchProcessor(tmp_path, output)
    before = processor.run_vtos_batch(plan)
    assert [item["status"] for item in before] == ["SUCCESS", "FAILED", "BLOCKED"]
    failed = read_manifest(report_dirs(output)[-1])
    assert failed["source_accounting"]["gate_combined"]["sheets"][0]["rows"][0]["reason"] == "REPEATED_VTOS_GATE_EVENT"
    write_excel(second / "GATE.xlsx", GATE, [gate(C, stamp("20 08:00"))])
    assert cli(monkeypatch, tmp_path, output, "--vtos-batch", str(plan)) == 0
    after = processor.run_vtos_batch(plan)
    assert [item["status"] for item in after] == ["RESUMED"] * 3
    assert after[0]["report_folder"] == before[0]["report_folder"]
    handover = after[1]["vtos_period"]["handover"]
    assert handover["missing"] == handover["extra"] == 0
    assert handover["attribute_differences"] == {}
    assert after[2]["vtos_period"]["replay_stock_rows"] == 2
    previous_workbook = after[1]["report_folder"] / INVENTORY_BOOK
    original = previous_workbook.read_bytes()
    previous_workbook.write_bytes(original + b"modified")
    with pytest.raises(ValidationError, match="không khớp mã băm"):
        processor.run_vtos_batch(plan)
    previous_workbook.write_bytes(original)
    write_excel(first / "GATE.xlsx", GATE, [])
    with pytest.raises(ValidationError, match="đã thay đổi"):
        processor.run_vtos_batch(plan)


def test_reversed_or_unconfirmed_profile_is_rejected(tmp_path, monkeypatch):
    with pytest.raises(ValidationError, match="mốc tồn đầu"):
        VTOSPeriod(stamp("23 15:00"), stamp("23 08:00"))
    with pytest.raises(ValidationError, match="08:00 hoặc 15:00"):
        VTOSPeriod(stamp("20 08:00"), stamp("23 09:00"))
    with pytest.raises(SystemExit) as error:
        cli(monkeypatch, tmp_path, tmp_path, "--vtos-opening", "2026-11-20 08:00")
    assert error.value.code == 2
    config_file = tmp_path / "plan.json"
    config_file.write_text(json.dumps([{"folder": ".", "opening": "2026-11-20 08:00",
                                       "closing": "2026-11-23 08:00", "complete_gate_export": False}]))
    with pytest.raises(ValidationError, match="complete_gate_export=true"):
        load_vtos_batch(config_file, tmp_path)
