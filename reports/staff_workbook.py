"""Readable, local warehouse workbook derived from the existing B14 result."""
from pathlib import Path
from datetime import date, datetime
import math
import pandas as pd
import xlsxwriter
from config import Col

STAFF_SHEET = "Cần kiểm tra"
STAFF_ID = "_case_id"
ACTION_LABELS = {
    "KEEP_REPLAY": "Giữ số liệu tính",
    "USE_VTOS": "Dùng số liệu VTOS",
    "EXCLUDE": "Loại khỏi tồn",
}
CASE_LABELS = {
    "B13_ATTRIBUTE_REVIEW": "Khác thông tin giữa số tính và VTOS",
    "B13_REPLAY_ONLY": "Có trong số tính, thiếu trong VTOS",
    "B13_VTOS_ONLY": "Có trong VTOS, thiếu trong số tính",
    "B8_GATE_IN_OUT_REVIEW": "Có cả lượt vào và ra; cần xem chứng từ",
    "B8_DOCUMENTED_EMPTY_REISSUE": "Trả rỗng rồi cấp rỗng",
    "B8_DOCUMENTED_CFS_ISSUE": "Có chứng từ rút hàng và cấp rỗng",
    "TH1_OPERATOR_REVIEW": "Khác hãng khai thác",
    "TH2_POSSIBLE_DUPLICATE": "Có dòng có thể trùng",
    "TH3_MISSING_E_F_REVIEW": "Cần xem lượt đầy/rỗng",
    "TH4_GATE_OUT_BLANK_YARD_EXIT": "Đã có lượt ra, thiếu giờ rời bãi",
    "TH5_METHOD_REVIEW": "Cần kiểm tra phương án",
    "TH6_INCOMING": "Đang làm thủ tục vào",
    "TH6_STACKING": "Đang chờ xếp bãi",
    "TH6_OUTGOING": "Đang làm thủ tục ra",
    "PERIOD_REVIEW": "Cần kiểm tra kỳ của chứng từ",
    "SEQUENCE_REVIEW": "Cần kiểm tra thứ tự chứng từ",
}
ROLE_LABELS = {"ton_cu": "Tồn đầu", "ton_moi": "Tồn VTOS", "gate_in": "Cổng vào", "gate_out": "Cổng ra", "nhap_tau": "Nhập tàu", "xuat_tau": "Xuất tàu", "nhap_shifting": "Nhập đảo chuyển", "xuat_shifting": "Xuất đảo chuyển"}


def _safe(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%d/%m/%Y %H:%M:%S") if isinstance(value, datetime) else value.strftime("%d/%m/%Y")
    return value if isinstance(value, (int, float, bool)) and not (isinstance(value, float) and not math.isfinite(value)) else str(value)


def _frame(value):
    return value if isinstance(value, pd.DataFrame) else pd.DataFrame()


def _index(frame):
    if frame.empty or Col.CONTAINER not in frame:
        return {}
    return {str(row.get(Col.CONTAINER, "")): row for row in frame.to_dict("records")}


def _detail(row):
    if not row:
        return "Không có"
    fields = [("ISO", Col.ISO), ("Đầy/rỗng", Col.FE), ("Hãng", Col.OPERATOR), ("Số lệnh", Col.JOB_ORDER), ("Vị trí", Col.LOCATION)]
    return " · ".join(f"{label}: {_safe(row.get(key))}" for label, key in fields if _safe(row.get(key)) != "") or "Có trong danh sách"


def _cases_text(value):
    labels = []
    for item in str(_safe(value)).split(","):
        item = item.strip()
        if item:
            labels.append(CASE_LABELS.get(item, "Cần xem chứng từ"))
    return "; ".join(dict.fromkeys(labels))


def _basename(value):
    # A Windows source path may be displayed on a different host.
    return str(_safe(value)).replace("\\", "/").split("/")[-1]


def write_staff_workbook(ctx, path):
    """Write only to path; caller handles atomic publication and audit validation."""
    path = Path(path)
    main = ctx.main_results
    manual = main.get("manual_reconciliation")
    if manual is None:
        raise ValueError("Chưa có kết quả đối soát B14 để tạo báo cáo.")
    cases = _frame(manual.get("cases"))
    evidence = _frame(manual.get("evidence"))
    working = _frame(manual.get("working_stock"))
    approved = manual.get("approved_stock")
    approved = approved if isinstance(approved, pd.DataFrame) else None
    b11 = _frame(main.get("manual_b11", main.get("vtos_replayed_stock")))
    raw = _frame(ctx.file_dfs.get("ton_moi"))
    replay_map, raw_map = _index(b11), _index(raw)
    pending = int(manual.get("pending_count", 0))
    with xlsxwriter.Workbook(str(path), {"strings_to_formulas": False, "strings_to_urls": False, "nan_inf_to_errors": False}) as book:
        title = book.add_format({"bold": True, "font_size": 16, "font_color": "#17365D"})
        header = book.add_format({"bold": True, "bg_color": "#DCEAF7", "border": 1, "text_wrap": True, "valign": "top"})
        wrap = book.add_format({"text_wrap": True, "valign": "top"})
        note = book.add_format({"font_color": "#9C5700", "bg_color": "#FFF2CC", "text_wrap": True})
        edit = book.add_format({"bg_color": "#FFF2CC", "text_wrap": True, "valign": "top"})
        summary = book.add_worksheet("Tổng hợp")
        summary.set_column("A:A", 31)
        summary.set_column("B:B", 62)
        summary.write("A1", "ĐỐI SOÁT TỒN BÃI", title)
        summary.write("A3", "Kỳ đối soát", header)
        summary.write("B3", f"{_safe(ctx.period_start) or 'Chưa rõ giờ đầu'}  →  {_safe(ctx.period_end) or 'Chưa rõ giờ cuối'}")
        summary.write("A4", "Trạng thái", header)
        summary.write("B4", "Đã chốt" if approved is not None else "Chưa chốt — cần kiểm tra trước khi bàn giao", note if approved is None else wrap)
        calculated_ids, raw_ids = set(replay_map), set(raw_map)
        figures = [
            ("Tồn đầu", len(_frame(ctx.file_dfs.get("ton_cu")))),
            ("Tồn theo tính toán", len(b11)),
            ("Tồn VTOS tại mốc chốt", len(raw)),
            ("Chỉ có trong VTOS", len(raw_ids - calculated_ids)),
            ("Chỉ có trong số tính", len(calculated_ids - raw_ids)),
            ("Container cần kiểm tra", len(cases)),
            ("Container chờ xử lý", pending),
            ("Tồn đang xử lý", len(working)),
            ("Tồn đã chốt", len(approved) if approved is not None else "Chưa chốt"),
        ]
        for i, (label, value) in enumerate(figures, 5):
            summary.write(i, 0, label, header)
            summary.write(i, 1, value)
        summary.write("A16", "Cách xử lý", header)
        summary.write("B16", "Mở trang Cần kiểm tra, chọn cách xử lý và ghi lý do. Lưu bản sao rồi bấm Nạp bản đã kiểm tra trong cửa sổ Nhập Excel.", wrap)
        summary.set_row(15, 36)
        summary.freeze_panes(3, 0)

        stock = book.add_worksheet("Tồn đối soát")
        stock.write("A1", "TỒN ĐÃ CHỐT" if approved is not None else "TỒN ĐANG XỬ LÝ — CHƯA CHỐT", title)
        stock.write("A2", "Danh sách này chưa phải bàn giao chính thức." if approved is None else "Danh sách sau khi đã xử lý các trường hợp cần kiểm tra.")
        stock_headers = [("Số container", Col.CONTAINER), ("ISO", Col.ISO), ("Đầy/rỗng", Col.FE), ("Hãng khai thác", Col.OPERATOR), ("Số lệnh", Col.JOB_ORDER), ("Vị trí", Col.LOCATION)]
        for col, (label, _) in enumerate(stock_headers): stock.write(3, col, label, header)
        rows = approved if approved is not None else working
        for r, row in enumerate(rows.to_dict("records"), 4):
            for c, (_, key) in enumerate(stock_headers): stock.write(r, c, _safe(row.get(key)), wrap)
        stock.set_column("A:A", 20)
        stock.set_column("B:C", 12)
        stock.set_column("D:F", 19)
        stock.freeze_panes(4, 1)
        stock.autofilter(3, 0, max(4, len(rows)+3), len(stock_headers)-1)

        sheet = book.add_worksheet(STAFF_SHEET)
        sheet.write("A1", "CÁC CONTAINER CẦN KIỂM TRA", title)
        sheet.write("A2", "Chọn cách xử lý và ghi lý do; để trống khi chưa đủ chứng từ.", note)
        columns = ["Số container", "Nội dung cần kiểm tra", "Trường khác nhau", "Số liệu tính", "Số liệu VTOS", "Cách xử lý", "Lý do", STAFF_ID]
        for i, label in enumerate(columns): sheet.write(3, i, label, header)
        for r, case in enumerate(cases.to_dict("records"), 4):
            cid = str(_safe(case.get(Col.CONTAINER)))
            values = [cid, _cases_text(case.get("case_types")), _safe(case.get("differing_fields")),
                      _detail(replay_map.get(cid)), _detail(raw_map.get(cid)),
                      ACTION_LABELS.get(case.get("action"), ""), _safe(case.get("reason")), cid + "|" + str(_safe(case.get("case_id")))]
            for c, value in enumerate(values): sheet.write(r, c, value, edit if c in (5, 6) else wrap)
        last = max(4, len(cases) + 3)
        sheet.data_validation(4, 5, last, 5, {"validate": "list", "source": list(ACTION_LABELS.values()), "error_title": "Chọn trong danh sách", "error_message": "Chọn một cách xử lý có sẵn."})
        sheet.set_column("A:A", 18)
        sheet.set_column("B:B", 38)
        sheet.set_column("C:C", 22)
        sheet.set_column("D:E", 37)
        sheet.set_column("F:F", 23)
        sheet.set_column("G:G", 38)
        sheet.set_column("H:H", None, None, {"hidden": True})
        sheet.freeze_panes(4, 1)
        sheet.autofilter(3, 0, last, 7)

        if not evidence.empty:
            proof = book.add_worksheet("Chứng từ")
            proof.write("A1", "CHỨNG TỪ LIÊN QUAN", title)
            specs = [("Số container", "container"), ("Nguồn", "role"), ("Tên tệp", "OriginalSourceFile"), ("Trang", "SourceSheet"), ("Dòng", "SourceRow"), ("Giờ ghi nhận", Col.TRANSACTION_TIME), ("Hướng", Col.MOVE_TYPE), ("Hãng", Col.OPERATOR), ("Đầy/rỗng", Col.FE), ("ISO", Col.ISO), ("Phương án", Col.PHUONG_AN), ("Số lệnh", Col.JOB_ORDER)]
            for i,(label,_) in enumerate(specs): proof.write(3,i,label,header)
            for r,row in enumerate(evidence.to_dict("records"),4):
                for c,(_, key) in enumerate(specs):
                    value = row.get(key)
                    if key == "OriginalSourceFile": value = _basename(value or row.get(Col.SOURCE_FILE))
                    if key == "role": value = ROLE_LABELS.get(str(value), "Nguồn cần kiểm tra")
                    proof.write(r,c,_safe(value),wrap)
            proof.set_column("A:A", 18)
            proof.set_column("B:B", 19)
            proof.set_column("C:C", 35)
            proof.set_column("D:L", 19)
            proof.freeze_panes(4, 1)
            proof.autofilter(3,0,max(4,len(evidence)+3),len(specs)-1)
    return path
