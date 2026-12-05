from datetime import datetime
from types import SimpleNamespace
from pathlib import Path
import pandas as pd
import pytest
from openpyxl import load_workbook
from config import Col
from core.manual_reconciliation import calculate_manual_stock, evaluate_manual_reconciliation
from core.excel_import import plan_excel_import
from reports.staff_workbook import write_staff_workbook
from utils.manual_decisions import read_manual_decisions
from utils.exceptions import ValidationError


def make_context():
    def frame(cid, fe):
        return pd.DataFrame([{Col.CONTAINER:cid, Col.FE:fe, Col.ISO:"22G1", Col.OPERATOR:"VIMC", "SourceSHA256":"abc", "SourceSheet":"Sheet1", "SourceRow":2, Col.SOURCE_FILE:"input.xlsx"}])
    data={"ton_cu":frame("ABCU1234567","E"),"ton_moi":frame("ABCU1234567","F")}
    replay=calculate_manual_stock(data)
    manual=evaluate_manual_reconciliation(data,replay)
    return SimpleNamespace(main_results={"manual_reconciliation":manual,"manual_b11":replay},file_dfs=data,period_start=datetime(2025,7,9,8),period_end=datetime(2025,7,10,8))


def test_staff_workbook_roundtrip_and_stale_source(tmp_path):
    ctx=make_context()
    path=write_staff_workbook(ctx,tmp_path/"test.xlsx")
    book=load_workbook(path)
    assert book.sheetnames[:3]==["Tổng hợp","Tồn đối soát","Cần kiểm tra"]
    sheet=book["Cần kiểm tra"]
    assert sheet.column_dimensions["H"].hidden and sheet.freeze_panes=="B5"
    assert sheet["D5"].value != sheet["E5"].value
    assert sheet["A5"].value=="ABCU1234567"
    assert sheet.data_validations.count==1
    sheet["F5"]="Dùng số liệu VTOS"; sheet["G5"]="Đã đối chiếu chứng từ"
    book.save(path);book.close()
    assert read_manual_decisions(path)["decisions"][0]["action"]=="USE_VTOS"
    resolved=evaluate_manual_reconciliation(ctx.file_dfs,ctx.main_results["manual_b11"],path)
    assert resolved["approved_stock"].iloc[0][Col.FE]=="F"
    ctx.file_dfs["ton_moi"].loc[0,"SourceSHA256"]="changed"
    with pytest.raises(ValidationError): evaluate_manual_reconciliation(ctx.file_dfs,ctx.main_results["manual_b11"],path)
    plan=plan_excel_import([path])
    assert not any(x.role=="ton_moi" for x in plan.sources)


def test_no_formula_or_technical_fields_in_visible_sheets(tmp_path):
    ctx=make_context();ctx.main_results["manual_reconciliation"]["cases"].loc[0,"reason"]="=HYPERLINK(\"https://invalid\")"
    path=write_staff_workbook(ctx,tmp_path/"test.xlsx")
    book=load_workbook(path,data_only=False)
    assert book["Cần kiểm tra"]["G5"].data_type=="s"
    assert not book._external_links
    assert "Chưa chốt" in book["Tổng hợp"]["B4"].value
    for sheet in book:
        for row in sheet:
            for cell in row:
                if not sheet.column_dimensions[cell.column_letter].hidden:
                    assert "SourceSHA256" not in str(cell.value)
    book.close()


def test_legacy_decision_file_still_supported(tmp_path):
    from openpyxl import Workbook
    path=tmp_path/"legacy.xlsx";w=Workbook();s=w.active;s.title="B14_Cases";s.append(["case_id","action","reason"]);s.append(["a","KEEP_REPLAY","ok"]);w.save(path)
    assert read_manual_decisions(path)["decisions"]==[{"case_id":"a","action":"KEEP_REPLAY","reason":"ok"}]


def test_sorted_rows_preserve_identity_and_split_sort_is_rejected(tmp_path):
    ctx=make_context()
    for role in ("ton_cu", "ton_moi"):
        extra=ctx.file_dfs[role].copy()
        extra[Col.CONTAINER]="XYZU7654321"
        ctx.file_dfs[role]=pd.concat([ctx.file_dfs[role],extra],ignore_index=True)
    replay=calculate_manual_stock(ctx.file_dfs)
    ctx.main_results["manual_b11"]=replay
    ctx.main_results["manual_reconciliation"]=evaluate_manual_reconciliation(ctx.file_dfs,replay)
    path=write_staff_workbook(ctx,tmp_path/"sort.xlsx")
    book=load_workbook(path);sheet=book["Cần kiểm tra"]
    assert sheet.auto_filter.ref.endswith("H6")
    rows=[[sheet.cell(r,c).value for c in range(1,9)] for r in (5,6)]
    for c,value in enumerate(rows[1],1): sheet.cell(5,c).value=value
    for c,value in enumerate(rows[0],1): sheet.cell(6,c).value=value
    sheet["F5"]="Giữ số liệu tính";sheet["G5"]="Đã xem"
    book.save(path);book.close()
    assert len(read_manual_decisions(path)["decisions"])==1
    book=load_workbook(path);sheet=book["Cần kiểm tra"]
    sheet["H5"].value=sheet["H6"].value
    book.save(path);book.close()
    with pytest.raises(ValueError,match="không khớp"):
        read_manual_decisions(path)
