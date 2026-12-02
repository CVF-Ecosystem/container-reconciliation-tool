from datetime import datetime

import pandas as pd
import pytest
from openpyxl import Workbook

from config import Col
from core.rc_integrity import validate_and_scope
from data.data_loader import load_all_data
from utils.exceptions import DataLoadError, ValidationError


def write_rows(path, headers, rows, *, extra_sheet=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "Movements"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    if extra_sheet:
        other = book.create_sheet("Second")
        other.append(headers)
        other.append(rows[0])
    book.save(path)
    book.close()


def stock(container):
    return pd.DataFrame({Col.CONTAINER: [container], Col.OPERATOR: ["VMC"]})


def scope(movements, tmp_path, accounting):
    return validate_and_scope(
        {"ton_cu": stock("MSCU1234567"), "ton_moi": stock("MSCU1234568"), **movements},
        tmp_path,
        datetime(2026, 1, 8, 8),
        datetime(2026, 1, 8, 15),
        source_accounting=accounting,
    )


@pytest.mark.parametrize(
    ("role", "direction_column", "values", "partition"),
    [
        ("gate_combined", "Vào/Ra", ["IN", "OUT"], ["gate_in", "gate_out"]),
        ("shifting_combined", "ShiftType", ["DISCHARGE", "LOADING"], ["nhap_shifting", "xuat_shifting"]),
        ("nhapxuat_combined", "Hướng", ["IMPORT", "EXPORT"], ["nhap_tau", "xuat_tau"]),
    ],
)
def test_combined_source_counts_physical_rows_and_retains_identity(tmp_path, role, direction_column, values, partition):
    name = "input.xlsx"
    headers = [Col.CONTAINER, direction_column, Col.XE_VAO_CONG, Col.XE_RA_CONG]
    write_rows(
        tmp_path / name,
        headers,
        [
            ["MSCU1234568", values[0], datetime(2026, 1, 8, 8), None],
            [None, None, None, None],
            ["MSCU1234567", values[1], None, datetime(2026, 1, 8, 14, 59)],
        ],
    )
    accounting = {}
    loaded = load_all_data({role: name}, tmp_path, tmp_path, source_accounting=accounting)
    sheet = accounting[role]["sheets"][0]
    assert sheet["counts"] == {"physical": 3, "blank": 1, "unprocessed": 2, "accepted": 0, "rejected": 0}
    result = scope(loaded, tmp_path, accounting)
    assert [(key, result[key][Col.MOVE_TYPE].tolist(), result[key]["SourceRow"].tolist())
            for key in partition] == [(partition[0], ["IN"], [2]), (partition[1], ["OUT"], [4])]
    assert result[partition[1]]["SourceSheet"].tolist() == ["Movements"]
    assert result[partition[1]]["SourceSHA256"].tolist() == [accounting[role]["sha256"]]
    assert sheet["counts"] == {"physical": 3, "blank": 1, "unprocessed": 0, "accepted": 2, "rejected": 0}
    assert [(row["row"], row["status"], row["reason"]) for row in sheet["rows"]] == [
        (2, "accepted", None), (3, "blank", "BLANK_ROW"), (4, "accepted", None),
    ]


@pytest.mark.parametrize(
    ("extra_headers", "reason"),
    [
        (["  sòurce rOw "], "RESERVED_HEADER"),
        (["  Time Precise: injected "], "RESERVED_HEADER"),
        (["Direction"], "AMBIGUOUS_DIRECTION_HEADER"),
        (["Vao / Ra"], "INVALID_HEADER"),
    ],
)
def test_ambiguous_headers_are_refused_with_file_evidence(tmp_path, extra_headers, reason):
    name = "source.xlsx"
    write_rows(tmp_path / name, [Col.CONTAINER, Col.VAO_RA, *extra_headers], [["MSCU1234568", "IN", "OUT"]])
    accounting = {}
    with pytest.raises(ValidationError):
        load_all_data({"gate_combined": name}, tmp_path, tmp_path, source_accounting=accounting)
    entry = accounting["gate_combined"]
    assert entry["status"] == "error"
    assert entry["error"] == reason
    assert sum(sheet["counts"]["accepted"] for sheet in entry["sheets"]) == 0


def test_split_failure_does_not_count_other_rows_or_sources_as_accepted(tmp_path):
    name = "gate.xlsx"
    write_rows(tmp_path / name, [Col.CONTAINER, Col.VAO_RA], [["MSCU1234568", "IN"], ["MSCU1234569", "?"]])
    write_rows(tmp_path / "stock.xlsx", [Col.CONTAINER, Col.OPERATOR], [["MSCU1234567", "VMC"]])
    accounting = {}
    with pytest.raises(ValidationError, match="không phân loại"):
        load_all_data({"gate_combined": name, "ton_cu": "stock.xlsx"}, tmp_path, tmp_path, source_accounting=accounting)
    rows = accounting["gate_combined"]["sheets"][0]["rows"]
    assert [(row["status"], row["reason"]) for row in rows] == [
        ("unprocessed", None), ("rejected", "UNCLASSIFIED_DIRECTION"),
    ]
    assert accounting["ton_cu"]["sheets"][0]["counts"]["accepted"] == 0


@pytest.mark.parametrize(
    ("timestamp", "explicit", "reason"),
    [
        ("08.01.2026", "IN", "MISSING_OR_INVALID_TIME"),
        (datetime(2026, 1, 8, 15), "IN", "OUTSIDE_PERIOD"),
        (datetime(2026, 1, 8, 9), "OUT", "CONFLICTING_DIRECTION"),
    ],
)
def test_rejected_scope_rows_keep_reason_without_accepting_earlier_rows(tmp_path, timestamp, explicit, reason):
    name = "gate-in.xlsx"
    write_rows(
        tmp_path / name,
        [Col.CONTAINER, "Direction", Col.XE_VAO_CONG],
        [["MSCU1234568", "IN", datetime(2026, 1, 8, 8)], ["MSCU1234569", explicit, timestamp]],
    )
    accounting = {}
    loaded = load_all_data({"gate_in": name}, tmp_path, tmp_path, source_accounting=accounting)
    with pytest.raises(ValidationError):
        scope(loaded, tmp_path, accounting)
    rows = accounting["gate_in"]["sheets"][0]["rows"]
    assert [(row["status"], row["reason"]) for row in rows] == [
        ("unprocessed", None), ("rejected", reason),
    ]
    assert rows[1]["warning"] == "ISO_6346"


@pytest.mark.parametrize(("suffix", "reason"), [(".xls", "UNSUPPORTED_FORMAT"), (".xlsx", "UNREADABLE_WORKBOOK")])
def test_unsupported_or_unreadable_source_counts_no_body_rows(tmp_path, monkeypatch, suffix, reason):
    monkeypatch.setattr("data.data_loader.time.sleep", lambda _: None)
    source = tmp_path / f"gate{suffix}"
    source.write_bytes(b"invalid local sample content")
    accounting = {}
    with pytest.raises(DataLoadError):
        load_all_data({"gate_combined": source.name, "ton_moi": "later.xlsx"}, tmp_path, tmp_path, source_accounting=accounting)
    assert accounting["gate_combined"]["error"] == reason
    assert accounting["gate_combined"]["sheets"] == []
    assert accounting["gate_combined"]["complete"] is False
    assert accounting["ton_moi"]["status"] == "unprocessed"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("missing", "INCOMPLETE_PROVENANCE"),
        ("unknown", "UNKNOWN_PHYSICAL_SOURCE_ROW"),
        ("dropped", "UNACCOUNTED_SOURCE_ROWS"),
    ],
)
def test_validation_holds_when_selected_excel_provenance_is_incomplete(tmp_path, change, reason):
    name = "gate-in.xlsx"
    write_rows(
        tmp_path / name,
        [Col.CONTAINER, Col.XE_VAO_CONG],
        [["MSCU1234568", datetime(2026, 1, 8, 8)]],
    )
    accounting = {}
    loaded = load_all_data({"gate_in": name}, tmp_path, tmp_path, source_accounting=accounting)
    if change == "missing":
        loaded["gate_in"] = loaded["gate_in"].drop(columns="SourceSheet")
    elif change == "unknown":
        loaded["gate_in"]["SourceRow"] = 3
    else:
        loaded["gate_in"] = loaded["gate_in"].iloc[:0]
    with pytest.raises(ValidationError) as error:
        scope(loaded, tmp_path, accounting)
    assert error.value.details["source_reason"] == reason
    assert accounting["gate_in"]["status"] == "error"
    assert accounting["gate_in"]["sheets"][0]["counts"]["unprocessed"] == 1


@pytest.mark.parametrize(
    ("role", "independent_header", "explicit", "rejected"),
    [
        ("shifting_combined", True, "OUT", True),
        ("shifting_combined", True, "IN", False),
        ("nhap_shifting", False, "OUT", True),
        ("nhap_tau", False, "OUT", True),
        ("nhapxuat_combined", False, "IMPORT", False),
    ],
)
def test_role_and_independent_direction_are_checked_before_acceptance(
    tmp_path, role, independent_header, explicit, rejected,
):
    name = "moves.xlsx"
    headers = [Col.CONTAINER, Col.XE_VAO_CONG, "Direction"]
    row = ["MSCU1234568", datetime(2026, 1, 8, 9), explicit]
    if independent_header:
        headers.append("ShiftType")
        row.append("DISCHARGE")
    write_rows(tmp_path / name, headers, [row])
    accounting = {}
    loaded = load_all_data({role: name}, tmp_path, tmp_path, source_accounting=accounting)
    source_row = accounting[role]["sheets"][0]["rows"][0]
    if rejected:
        with pytest.raises(ValidationError):
            scope(loaded, tmp_path, accounting)
        assert (source_row["status"], source_row["reason"]) == ("rejected", "CONFLICTING_DIRECTION")
    else:
        scope(loaded, tmp_path, accounting)
        assert (source_row["status"], source_row["reason"]) == ("accepted", None)
