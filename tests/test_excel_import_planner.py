"""Excel recognition and period metadata do not imply approval or export coverage."""

from datetime import datetime
import json

from openpyxl import Workbook

from config import Col
from core.excel_import import plan_excel_import


STOCK = [Col.CONTAINER, Col.OPERATOR]
GATE = [Col.CONTAINER, "Vào/ Ra", "Xe vào cổng", "Xe ra cổng"]


def _workbook(path, headers, rows=(), title="Rows", *, auxiliary=None):
    book = Workbook()
    book.active.title = title
    book.active.append(headers)
    for row in rows:
        book.active.append(row)
    if auxiliary is not None:
        book.create_sheet("Auxiliary").append(auxiliary)
    book.save(path)
    book.close()
    return path


def _period(folder, *, event="2026-11-18 09:00", split=False):
    folder.mkdir(parents=True, exist_ok=True)
    _workbook(folder / "TON CU.xlsx", STOCK, [["MSCU1234567", "VMC"]])
    _workbook(folder / "TON VTOS 8H.xlsx", STOCK, [["MSCU1234568", "VMC"]],
              title="Inventory", auxiliary=[*STOCK, None, *STOCK])
    if split:
        _workbook(folder / "GATE IN.xlsx", GATE, [["MSCU1234568", "Vào", event, None]])
        _workbook(folder / "GATE OUT.xlsx", GATE)
    else:
        _workbook(folder / "GATE.xlsx", GATE, [["MSCU1234568", "Vào", event, None]])
    return folder


def _write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_same_names_in_folders_deduplicate_selections_and_keep_references_out(tmp_path):
    first = _period(tmp_path / "BD N17.11 - TB N18.11", event="2026-11-18 07:30")
    second = _period(tmp_path / "BD N18.11 - TB N19.11", event="2026-11-19 07:30", split=True)
    held = _workbook(first / "TON MOI (SAU KTRA).xlsx", STOCK, [["OTHER0000001", "VMC"]])
    plan = plan_excel_import([tmp_path, first, first / "TON VTOS 8H.xlsx", held])
    groups = plan.groups
    assert len(plan.sources) == 8 and len(groups) == 2
    assert groups[0].closing == datetime(2026, 11, 18, 8)
    assert groups[0].opening is None
    assert groups[0].issues == ()
    assert groups[1].opening is None
    assert [g.files["ton_cu"] for g in groups] == [first / "TON CU.xlsx", second / "TON CU.xlsx"]
    assert groups[1].closing == datetime(2026, 11, 19, 8)
    assert groups[1].gate_source == "split" and groups[1].issues == ()
    assert groups[0].files["ton_moi"] != groups[1].files["ton_moi"]
    assert all(group.sheets["ton_moi"] == "Inventory" for group in groups)
    assert all(group.gate_opening is None and group.complete_gate_export is None for group in groups)
    assert next(source for source in plan.sources if source.path == held).ignored


def test_opaque_headers_and_explicit_controls_are_separate_from_file_mode(tmp_path):
    opening = _workbook(tmp_path / "x13.xlsx", STOCK, [["MSCU1234567", "VMC"]])
    closing = _workbook(tmp_path / "x14.xlsx", STOCK, [["MSCU1234568", "VMC"]],
                        title="Yard", auxiliary=STOCK)
    gate = _workbook(tmp_path / "x15.xlsx", GATE, [
        ["MSCU1234568", "Vào", "2026-11-18 07:00", None],
        ["MSCU1234567", "Ra", None, "2026-11-18 07:02"],
    ])
    control = _write_json(tmp_path / "vtos_import.json", {"opening": "2026-11-17 08:00", "closing": "2026-11-18 08:00"})
    coverage = _write_json(tmp_path / "vtos_gate_coverage.json", {"opening": "2026-11-17 15:00",
                                                               "closing": "2026-11-18 08:00",
                                                               "complete_gate_export": True})
    first, = plan_excel_import([opening, closing, gate]).groups
    assert first.opening is None and first.gate_opening is None
    assert first.files["gate_combined"] == gate
    assert first.issues
    roles = {str(opening): "ton_cu", str(closing): "ton_moi"}
    overrides = {first.key: {"roles": roles, "sheets": {"ton_moi": "Yard"}}}
    second, = plan_excel_import([opening, closing, gate, control, coverage], overrides=overrides).groups
    assert second.issues == ()
    assert second.complete_gate_export is True
    assert second.opening == datetime(2026, 11, 17, 8)
    assert second.gate_opening == datetime(2026, 11, 17, 15)
    assert second.evidence["opening"] == str(control)
    assert second.evidence["gate_opening"] == str(coverage)


def test_mixed_gate_unknown_and_explicit_cross_directory_group(tmp_path):
    first = _period(tmp_path / "first", split=True)
    unknown = _workbook(first / "unrelated.xlsx", ["notes"], [["hello"]])
    combined = _workbook(first / "GATE.xlsx", GATE)
    second = tmp_path / "second"
    second.mkdir()
    selected_stock = first / "TON VTOS 8H.xlsx"
    moved = selected_stock.replace(second / selected_stock.name)
    result = plan_excel_import([first, second])
    old = next(group for group in result.groups if group.folder == first)
    assert any("GATE chung" in issue for issue in old.issues)
    assert any("unrelated.xlsx" in issue for issue in old.issues)
    paths = [first / name for name in ("TON CU.xlsx", "GATE IN.xlsx", "GATE OUT.xlsx", "GATE.xlsx", "unrelated.xlsx")]
    paths.append(moved)
    selected, = plan_excel_import([first, second], overrides={
        "__groups__": {str(path): "manually-joined" for path in paths},
        "manually-joined": {
            "roles": {str(unknown): "ignore"}, "gate_source": "split",
            "opening": "2026-11-17 08:00", "closing": "2026-11-18 08:00",
        },
    }).groups
    assert selected.key == "manually-joined" and selected.issues == ()
    assert selected.files["ton_moi"] == moved
    assert combined not in selected.files.values()


def test_two_dated_complete_exports_can_share_a_folder_but_undated_collisions_cannot(tmp_path):
    for day in (18, 19):
        suffix = f"N{day}.11.2026"
        _workbook(tmp_path / f"TON CU {suffix}.xlsx", STOCK)
        _workbook(tmp_path / f"TON MOI 8H {suffix}.xlsx", STOCK)
        _workbook(tmp_path / f"GATE {suffix}.xlsx", GATE)
    plan = plan_excel_import([tmp_path])
    assert len(plan.groups) == 2
    assert [group.closing.day for group in plan.groups] == [18, 19]
    _workbook(tmp_path / "TON CU.xlsx", STOCK)
    _workbook(tmp_path / "TON CU b.xlsx", STOCK)
    plan = plan_excel_import([tmp_path])
    unresolved = next(group for group in plan.groups if group.closing is None)
    assert unresolved.files == {}
    assert any("Trùng nguồn ton_cu" in issue for issue in unresolved.issues)
    assert len(plan.groups) == 3


def test_conflicting_snapshot_declarations_and_partial_gate_are_repairable(tmp_path):
    folder = _period(tmp_path / "TON BAI 8H N18.11.2026")
    _write_json(folder / "vtos_import.json", {"opening": "2026-11-17 08:00", "closing": "2026-11-18 15:00"})
    _write_json(folder / "vtos_gate_coverage.json", {"opening": "2026-11-17 15:00", "complete_gate_export": True})
    group, = plan_excel_import([folder]).groups
    assert any(issue.startswith("closing:") for issue in group.issues)
    assert any("cả hai mốc" in issue for issue in group.issues)
    corrected, = plan_excel_import([folder], overrides={group.key: {
        "closing": "2026-11-18 08:00", "gate_closing": "2026-11-18 08:00",
    }}).groups
    assert corrected.issues == ()
    assert corrected.gate_closing == corrected.closing


def test_b14_workbook_attaches_once_and_generated_report_is_excluded(tmp_path):
    folder = _period(tmp_path / "TON BAI 8H N18.11.2026")
    decisions = _workbook(folder / "Staff review.xlsx", ["case_id", "action", "reason"],
                          [["f" * 64, "KEEP_REPLAY", "Checked in VTOS"]], title="B14_Cases")
    report = _workbook(folder / "Report.xlsx", STOCK, title="Ton_Phat_Lai")
    _write_json(folder / "vtos_import.json", {"opening": "2026-11-17 08:00"})
    plan = plan_excel_import([folder])
    group, = plan.groups
    assert group.issues == ()
    assert group.manual_decisions == decisions
    assert decisions not in group.files.values()
    assert next(item for item in plan.sources if item.path == report).ignored
