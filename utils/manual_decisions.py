"""Import staff choices from a copy of the B14 workbook or a JSON decision file."""
import json
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from zipfile import BadZipFile


def read_manual_decisions(path):
    path = Path(path)
    if path.suffix.lower() != ".xlsx":
        return json.loads(path.read_text(encoding="utf-8-sig"))
    try:
        book = load_workbook(path, read_only=True, data_only=False)
    except (InvalidFileException, BadZipFile) as exc:
        raise ValueError("Tệp quyết định Excel không đọc được.") from exc
    try:
        if "Cần kiểm tra" in book.sheetnames:
            from reports.staff_workbook import ACTION_LABELS, STAFF_ID
            rows = iter(book["Cần kiểm tra"].values)
            for _ in range(3):
                next(rows, ())
            header = next(rows, ())
            fields = (STAFF_ID, "Cách xử lý", "Lý do")
            if header.count("Số container") != 1:
                raise ValueError("Tệp quyết định thiếu cột Số container.")
            container_column = header.index("Số container")
            action_map = {label: code for code, label in ACTION_LABELS.items()}
        elif "B14_Cases" in book.sheetnames:
            rows = iter(book["B14_Cases"].values)
            header = next(rows, ())
            fields = ("case_id", "action", "reason")
            action_map = {}
            container_column = None
        else:
            raise ValueError("Không tìm thấy trang quyết định B14.")
        if any(header.count(field) != 1 for field in fields):
            raise ValueError("Tệp quyết định thiếu cột xác định, cách xử lý hoặc lý do.")
        columns = [header.index(field) for field in fields]
        decisions = []
        for row in rows:
            case_id, action, reason = (row[idx] for idx in columns)
            if not action and not reason:
                continue
            if container_column is not None:
                visible_id = str(row[container_column] or "").strip()
                compound = str(case_id or "")
                if "|" not in compound:
                    raise ValueError("Không tìm thấy mã gắn với container trong dòng quyết định.")
                bound_id, case_id = compound.split("|", 1)
                if not visible_id or visible_id != bound_id or not case_id:
                    raise ValueError("Container không khớp mã vụ việc; dùng lại báo cáo gốc.")
            decisions.append({"case_id": case_id, "action": action_map.get(action, action), "reason": reason})
        return {"schemaVersion": "vtos.manual-decisions@1", "decisions": decisions}
    finally:
        book.close()
