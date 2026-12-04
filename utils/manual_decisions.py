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
        rows = iter(book["B14_Cases"].values)
        header = next(rows, ())
        fields = ("case_id", "action", "reason")
        if any(header.count(field) != 1 for field in fields):
            raise ValueError("Trang B14_Cases cần ba cột case_id, action và reason.")
        columns = [header.index(field) for field in fields]
        decisions = []
        for row in rows:
            case_id, action, reason = (row[idx] for idx in columns)
            if not action and not reason:
                continue
            decisions.append({"case_id": case_id, "action": action, "reason": reason})
        return {"schemaVersion": "vtos.manual-decisions@1", "decisions": decisions}
    finally:
        book.close()
