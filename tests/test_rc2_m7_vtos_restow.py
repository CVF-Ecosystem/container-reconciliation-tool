from datetime import datetime

import pandas as pd
import pytest
from openpyxl import Workbook

from config import Col
from data.data_loader import load_all_data


@pytest.mark.parametrize("combined", [False, True])
def test_restow_completion_is_direction_specific_and_traceable(tmp_path, combined):
    book = Workbook()
    ws = book.active
    ws.append(["Container", "Hướng công việc", Col.RESTOW_COMPLETED, Col.CONT_VAO_BAI])
    for direction, stamp in [
        ("Shifting Discharge", "19/11/2026 14:59:59"),
        ("Shifting Loading", "19/11/2026 15:00:01"),
        ("Shifting Discharge", "19/11/2026"),
        ("Shifting Discharge", "invalid"),
        ("Shifting Discharge", None),
        ("Shifting Discharge", "19/11/2026 14:59:59"),
    ]:
        ws.append(["TEST123", direction, stamp, datetime(2026,11,19,13)])
    if not combined:
        ws.delete_rows(3)
    book.save(tmp_path / "rows.xlsx")
    files = {"shifting_combined" if combined else "nhap_shifting": "rows.xlsx"}
    result = load_all_data(files, tmp_path, tmp_path / "out")
    inbound = result["nhap_shifting"]
    assert inbound[Col.TRANSACTION_TIME].isna().tolist() == [False, True, True, True, False]
    assert inbound.iloc[0][Col.TRANSACTION_TIME] == pd.Timestamp("2026-11-19 14:59:59")
    assert inbound.iloc[0]["SourceRow"] == 2
    assert inbound.iloc[0]["TransactionTimeField"] == Col.RESTOW_COMPLETED
    original = inbound[Col.RESTOW_COMPLETED]
    assert original.isna().tolist() == [False, False, False, True, False]
    assert original.dropna().tolist() == [
        "19/11/2026 14:59:59", "19/11/2026", "invalid", "19/11/2026 14:59:59",
    ]
    if combined:
        outbound = result["xuat_shifting"].iloc[0]
        assert outbound[Col.TRANSACTION_TIME] == pd.Timestamp("2026-11-19 15:00:01")
        assert outbound["SourceRow"] == 3
        assert outbound["TransactionTimeField"] == Col.RESTOW_COMPLETED


@pytest.mark.parametrize("role", ["xuat_shifting", "gate_out"])
def test_completion_column_only_overrides_outbound_restow(tmp_path, role):
    book = Workbook()
    ws = book.active
    ws.append(["Container", Col.RESTOW_COMPLETED, Col.NGAY_RA_BAI])
    ws.append(["TEST123", "19/11/2026 15:00:01", "19/11/2026 14:00:00"])
    book.save(tmp_path / "rows.xlsx")
    row = load_all_data({role: "rows.xlsx"}, tmp_path, tmp_path / "out")[role].iloc[0]
    expected_time, expected_field = ("2026-11-19 15:00:01", Col.RESTOW_COMPLETED) if role == "xuat_shifting" else (
        "2026-11-19 14:00:00", Col.NGAY_RA_BAI,
    )
    assert row[Col.TRANSACTION_TIME] == pd.Timestamp(expected_time)
    assert row["TransactionTimeField"] == expected_field
    assert row[Col.RESTOW_COMPLETED] == "19/11/2026 15:00:01"
