"""Stock-source discovery, worksheet selection and user-facing choice paths."""

import json
import sys
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

import config
import main
from config import Col
from core.pipeline import FindFilesStep, PipelineContext
from core_logic import find_input_files_from_dir
from data.data_loader import finalize_source_accounting, load_all_data
from utils.exceptions import DataLoadError, ValidationError


STOCK_HEADER = ["Container", Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION]
STOCK_ROW = ["MSCU1234567", "VMC", "E", "22G1", "A0101"]


def write_workbook(path, sheets):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets:
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    workbook.save(path)
    workbook.close()


@pytest.mark.parametrize(("main_name", "first"), [("Primary", True), ("Renamed", False)])
def test_schema_selects_inventory_and_accounts_for_skipped_sheet_rows(tmp_path, main_name, first):
    source = "TON VTOS 8H.xlsx"
    primary = (main_name, [STOCK_HEADER, STOCK_ROW, [], STOCK_ROW])
    comparison = ("Auxiliary", [[*STOCK_HEADER, None, *STOCK_HEADER], STOCK_ROW, [], STOCK_ROW])
    write_workbook(tmp_path / source, [primary, comparison] if first else [comparison, primary])
    write_workbook(tmp_path / "TON MOI (SAU KTRA).xlsx", [("Checked", [STOCK_HEADER, STOCK_ROW])])
    write_workbook(tmp_path / "TON CU.xlsx", [("Opening", [STOCK_HEADER, STOCK_ROW])])
    files = find_input_files_from_dir(tmp_path)
    assert files == {"ton_cu": "TON CU.xlsx", "ton_moi": source}

    accounting = {}
    frames = load_all_data(files, tmp_path, tmp_path / "reports", source_accounting=accounting)
    finalize_source_accounting(accounting, frames)
    stock = frames["ton_moi"]
    evidence = accounting["ton_moi"]
    assert stock["SourceFile"].tolist() == [source, source]
    assert stock["SourceSHA256"].tolist() == [evidence["sha256"]] * 2
    assert stock["SourceSheet"].tolist() == [main_name, main_name]
    assert stock["SourceSheetIndex"].tolist() == [int(not first)] * 2
    assert stock["SourceRow"].tolist() == [2, 4]
    assert evidence["sheets"][0]["counts"] == {
        "physical": 3, "blank": 1, "accepted": 2, "unprocessed": 0, "rejected": 0,
    }
    assert evidence["skipped_sheets"] == [{
        "sheet": "Auxiliary", "reason": "INVALID_HEADER",
        "counts": {"physical": 3, "blank": 1, "skipped": 2},
        "rows": [
            {"row": 2, "status": "skipped", "reason": "INVALID_HEADER"},
            {"row": 3, "status": "blank", "reason": "BLANK_ROW"},
            {"row": 4, "status": "skipped", "reason": "INVALID_HEADER"},
        ],
    }]


def test_reference_can_never_supply_current_stock_but_legacy_can(tmp_path):
    reference = "TỒN MỚI (SAU KIỂM TRA).xlsx"
    (tmp_path / reference).touch()
    with pytest.raises(DataLoadError, match="Thiếu file"):
        find_input_files_from_dir(tmp_path)
    legacy = "TON MOI.xlsx"
    (tmp_path / legacy).touch()
    assert find_input_files_from_dir(tmp_path) == {"ton_moi": legacy}
    for name in (reference, f"../{legacy}"):
        with pytest.raises(ValidationError) as error:
            find_input_files_from_dir(tmp_path, stock_files={"ton_moi": name})
        assert error.value.details["source_reason"] == "INVALID_STOCK_FILE_SELECTION"
    context = PipelineContext(tmp_path, tmp_path, selected_files={"ton_moi": reference})
    with pytest.raises(ValidationError, match="Giữ riêng"):
        FindFilesStep().execute(context)
    assert context.input_manifest == {}


def test_stock_selection_rejects_incomplete_schema_and_invalid_explicit_name(tmp_path):
    path = tmp_path / "TON MOI.xlsx"
    only_container = ("Incomplete", [["Container"], [STOCK_ROW[0]]])
    write_workbook(path, [only_container, ("Notes", [["Notes"], ["Information"]])])
    accounting = {}
    config_files = {"ton_moi": path.name}
    with pytest.raises(ValidationError) as error:
        load_all_data(config_files, tmp_path, tmp_path / "reports", source_accounting=accounting)
    assert error.value.details["source_reason"] == "NO_STOCK_SHEET"
    assert accounting["ton_moi"]["sheets"] == []
    assert accounting["ton_moi"]["skipped_sheets"][0]["reason"] == "MISSING_REQUIRED_STOCK_HEADERS"
    write_workbook(path, [("Inventory", [STOCK_HEADER, STOCK_ROW]), only_container])
    with pytest.raises(ValidationError) as error:
        load_all_data(config_files, tmp_path, tmp_path / "reports", stock_sheets={"ton_moi": "Incomplete"})
    assert error.value.details["source_reason"] == "INVALID_SHEET_SELECTION"
    assert error.value.details["candidates"] == ["Inventory"]


def test_header_only_stock_does_not_publish(tmp_path, monkeypatch):
    output = tmp_path / "out"
    write_workbook(tmp_path / "TON CU.xlsx", [("Opening", [STOCK_HEADER, STOCK_ROW])])
    write_workbook(tmp_path / "TON MOI.xlsx", [("Empty inventory", [STOCK_HEADER])])
    monkeypatch.setattr(config, "INPUT_DIR", tmp_path)
    monkeypatch.setattr(config, "OUTPUT_DIR", output)
    monkeypatch.setattr(sys, "argv", ["main.py"])
    assert main.main() == 1
    manifest = json.loads(next(output.glob("Report_*/run_manifest.json")).read_text(encoding="utf-8"))
    assert manifest["status"] == "FAILED"
    assert manifest["source_accounting"]["ton_moi"]["sheets"][0]["counts"]["physical"] == 0


def test_cli_rejects_each_ambiguity_then_reads_the_explicit_stock(tmp_path, monkeypatch):
    raw_file = "TON VTOS 8H.xlsx"
    write_workbook(tmp_path / "TON CU.xlsx", [("Opening", [STOCK_HEADER, STOCK_ROW])])
    write_workbook(tmp_path / "TON MOI.xlsx", [("Legacy", [STOCK_HEADER, STOCK_ROW])])
    write_workbook(tmp_path / raw_file, [
        ("Alternative", [STOCK_HEADER, ["MSCU1234568", *STOCK_ROW[1:]]]),
        ("Chosen sheet", [STOCK_HEADER, STOCK_ROW]),
    ])
    monkeypatch.setattr(config, "INPUT_DIR", tmp_path)
    for stage, options in enumerate((
            [], ["--ton-moi-file", raw_file],
            ["--ton-moi-file", raw_file, "--ton-moi-sheet", "Chosen sheet"],
    )):
        output = tmp_path / f"out{stage}"
        monkeypatch.setattr(config, "OUTPUT_DIR", output)
        monkeypatch.setattr(sys, "argv", ["main.py", *options])
        assert main.main() == (0 if stage == 2 else 1)
        manifest = json.loads(next(output.glob("Report_*/run_manifest.json")).read_text(encoding="utf-8"))
        if stage < 2:
            assert manifest["status"] == "FAILED"
            assert ("--ton-moi-file" if stage == 0 else "--ton-moi-sheet") in manifest["error"]
        else:
            stock = manifest["source_accounting"]["ton_moi"]
            assert manifest["status"] == "PREVIEW"
            assert manifest["inputs"]["ton_moi"]["file"] == raw_file
            assert stock["sheets"][0]["sheet"] == "Chosen sheet"
            assert stock["sheets"][0]["counts"]["accepted"] == 1
            assert stock["skipped_sheets"][0]["reason"] == "NOT_SELECTED_STOCK_SHEET"


def test_desktop_worker_uses_stock_sheet_from_its_dialog(tmp_path, monkeypatch):
    from app_gui import App, simpledialog

    write_workbook(tmp_path / "TON CU.xlsx", [("Opening", [STOCK_HEADER, STOCK_ROW])])
    write_workbook(tmp_path / "TON VTOS 8H.xlsx", [
        ("One", [STOCK_HEADER, STOCK_ROW]), ("Two", [STOCK_HEADER, STOCK_ROW]),
    ])
    monkeypatch.setattr(config, "INPUT_DIR", tmp_path)
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "out")
    notices = []
    def choose(title, prompt, **options):
        assert "TON VTOS 8H.xlsx" in title
        assert "1. One" in prompt and "2. Two" in prompt
        return 2
    monkeypatch.setattr(simpledialog, "askinteger", choose)
    desktop = SimpleNamespace(
        recon_date=None, recon_slot=None, after=lambda _, callback, *args: callback(*args),
        on_finished=lambda: notices.append("finished"), on_error=pytest.fail,
    )
    desktop.choose_stock_source = lambda *args: App.choose_stock_source(desktop, *args)
    desktop.start_stock_processing = lambda *args: App.processing_worker(desktop, *args)
    App.processing_worker(desktop, {}, {})
    manifest = json.loads((desktop.latest_report_folder / "run_manifest.json").read_text(encoding="utf-8"))
    assert notices == ["finished"]
    assert manifest["source_accounting"]["ton_moi"]["sheets"][0]["sheet"] == "Two"
