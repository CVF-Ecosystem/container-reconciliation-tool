from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import pytest
from core.excel_import import ImportGroup, ImportSource, ExcelImportPlan
from core.excel_import_run import run_excel_import


def group(tmp, key, start, end, pending=False, issues=()):
    folder=tmp/key
    folder.mkdir()
    source=folder/"opaque.xlsx"
    source.write_bytes(key.encode())
    (folder/"vtos_gate_coverage.json").write_text("SHOULD_NOT_READ", encoding="utf-8")
    digest=sha256(key.encode()).hexdigest()
    info=ImportSource(source,digest,("ton_moi",),("Data",),"ton_moi",key,False,())
    return ImportGroup(key,folder,(info,),{"ton_moi":source},{"ton_moi":"Data"},start,end,None,None,None,None,None,{},issues)


def test_only_selected_source_staged_with_original_mapping_and_no_guess(tmp_path, monkeypatch):
    from core import excel_import_run as module
    start,end=datetime(2025,7,9,8),datetime(2025,7,10,8)
    g=group(tmp_path,"g",start,end)
    captured=[]
    class Runner:
        def run(self,ctx):
            captured.append(ctx)
            assert not (ctx.input_dir/"vtos_gate_coverage.json").exists()
            assert (ctx.input_dir/ctx.selected_files["ton_moi"]).read_bytes()==b"g"
            ctx.main_results["manual_stock_approved"]=True
            return ctx
    monkeypatch.setattr(module,"ReconciliationPipeline",Runner)
    result=run_excel_import(ExcelImportPlan(g.sources,(g,),()),tmp_path/"out")
    assert result[0].status=="REVIEW_REQUIRED"
    ctx=captured[0]
    assert ctx.import_gate_complete is False and ctx.vtos_gate_window is None
    assert ctx.import_sheets=={"ton_moi":"Data"}
    assert ctx.imported_sources["ton_moi"]["path"]==str(g.files["ton_moi"].resolve())


def test_pending_does_not_block_a_separate_report_group(tmp_path, monkeypatch):
    from core import excel_import_run as module
    a=group(tmp_path,"a",datetime(2025,7,9,8),datetime(2025,7,10,8))
    b=group(tmp_path,"b",datetime(2025,7,10,8),datetime(2025,7,10,15))
    c=group(tmp_path,"c",datetime(2025,7,11,8),datetime(2025,7,11,15))
    seen=[]
    class Runner:
        def run(self,ctx):
            seen.append(ctx)
            ctx.main_results["manual_stock_approved"]=True
            return ctx
    monkeypatch.setattr(module,"ReconciliationPipeline",Runner)
    plan=ExcelImportPlan(a.sources+b.sources+c.sources,(a,b,c),())
    result=run_excel_import(plan,tmp_path/"out",gate_confirmations={"c":True})
    assert [r.status for r in result]==["REVIEW_REQUIRED","REVIEW_REQUIRED","SUCCESS"]
    assert len(seen) == 3 and seen[2].import_gate_complete is True
    assert len({ctx.output_dir for ctx in seen}) == 3


def test_source_changed_after_plan_fails_without_using_it(tmp_path):
    g=group(tmp_path,"g",datetime(2025,7,9,8),datetime(2025,7,10,8))
    g.files["ton_moi"].write_bytes(b"changed")
    result=run_excel_import(ExcelImportPlan(g.sources,(g,),()),tmp_path/"out")
    assert result[0].status=="FAILED" and "thay đổi" in result[0].error


def test_unconfirmed_gate_holds_publication_without_inventing_a_b14_case(tmp_path):
    from openpyxl import Workbook, load_workbook
    from config import Col
    from core.excel_import import plan_excel_import
    from core.rc_manifest import read_manifest

    source = tmp_path / "input"
    source.mkdir()
    stock = [Col.CONTAINER, Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION]
    gate = [Col.CONTAINER, Col.VAO_RA, Col.XE_VAO_CONG, Col.XE_RA_CONG, "Hãng KT", Col.FE, Col.ISO, Col.LOCATION]
    for name, columns in (("TON CU.xlsx", stock), ("TON VTOS 8H.xlsx", stock), ("GATE.xlsx", gate)):
        book = Workbook()
        book.active.append(columns)
        if columns is stock:
            book.active.append(["MSCU1234567", "VMC", "E", "22G1", "A02"])
        book.save(source / name)
        book.close()
    (source / "vtos_import.json").write_text(
        '{"closing":"2026-11-23 08:00"}', encoding="utf-8"
    )
    plan = plan_excel_import([source])
    result, = run_excel_import(plan, tmp_path / "out")
    assert result.status == "REVIEW_REQUIRED"
    manifest = read_manifest(result.report_folder)
    period = manifest["vtos_period"]
    assert period["opening_snapshot"] is None
    assert period["opening_stock_source"]["path"] == str(source / "TON CU.xlsx")
    assert period["manual_reconciliation"]["pending_count"] == 0
    assert result.staff_workbook is not None, result.error
    assert result.staff_workbook.name == "Đối soát tồn bãi.xlsx"
    assert result.staff_workbook.parent.name == "2026-11-23 08h00"
    assert result.staff_workbook.parent.parent.name == "Báo cáo đối soát"
    staff = load_workbook(result.staff_workbook, read_only=True)
    try:
        assert staff.active.title == "Tổng hợp"
        assert "Tồn đối soát" in staff.sheetnames
    finally:
        staff.close()
    reused, = run_excel_import(plan, tmp_path / "out", prior_results={result.key: result})
    assert reused.staff_workbook == result.staff_workbook
    assert period["manual_stock_approved"] is False
    assert period["complete_gate_export_confirmed"] is False
    assert not (result.report_folder.parent / "rc2_current.json").exists()
    assert not list((result.report_folder / "7_Email_Templates").glob("*.xlsx"))
    book = load_workbook(result.report_folder / "2. TON_BAI_CHUAN.xlsx", read_only=True)
    try:
        assert "Ton_Da_Chot" not in book.sheetnames
        assert len(list(book["B14_Cases"].values)) == 1
    finally:
        book.close()
