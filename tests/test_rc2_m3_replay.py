"""Synthetic workbook-level M3 replay checks; no live data or network."""

from datetime import date, datetime
import json
import pandas as pd
import pytest
from config import Col
from core.batch_processor import BatchProcessor, DateSlot
from core.pipeline import PipelineContext, ReconciliationPipeline


def stock():
    return pd.DataFrame(
        {
            Col.CONTAINER: ["C1"],
            Col.OPERATOR: ["VMC"],
            Col.FE: ["E"],
            Col.ISO: ["22G1"],
            Col.LOCATION: ["A01"],
        }
    )


def fixture(
    path, ship_time=datetime(2026, 1, 7, 10), gate_time=datetime(2026, 1, 7, 11)
):
    path.mkdir(parents=True)
    stock().to_excel(path / "TON CU.xlsx", index=False)
    stock().to_excel(path / "TON MOI.xlsx", index=False)
    common = {
        Col.CONTAINER: ["C1"],
        Col.OPERATOR: ["VMC"],
        Col.FE: ["E"],
        Col.ISO: ["22G1"],
        Col.LOCATION: ["A01"],
    }
    pd.DataFrame({**common, Col.NGAY_RA_BAI: [ship_time]}).to_excel(
        path / "XUAT TAU.xlsx", index=False
    )
    pd.DataFrame({**common, Col.XE_VAO_CONG: [gate_time]}).to_excel(
        path / "GATE IN.xlsx", index=False
    )


@pytest.mark.parametrize(
    "ship_time,gate_time",
    [
        (datetime(2026, 1, 7, 10), datetime(2026, 1, 7, 11)),
        (datetime(2026, 1, 7, 23), datetime(2026, 1, 8, 1)),
    ],
)
def test_ship_departure_then_gate_reentry_single_batch(
    tmp_path, monkeypatch, ship_time, gate_time
):
    monkeypatch.setenv("APP_MODE", "desktop")
    root = tmp_path / "input"
    folder = root / "N08.01.2026"
    fixture(folder, ship_time, gate_time)
    begin, end = datetime(2026, 1, 7, 8), datetime(2026, 1, 8, 8)
    single = ReconciliationPipeline().run(
        PipelineContext(
            input_dir=folder,
            output_dir=tmp_path / "single",
            run_time=end,
            period_start=begin,
            period_end=end,
        )
    )
    batch = BatchProcessor(root, tmp_path / "batch")
    result = batch.run_batch_slots([DateSlot(date(2026, 1, 8), None)])
    assert result[0]["success"], result[0]
    for report in (single.report_folder, result[0]["report_folder"]):
        manifest = json.loads(
            (report / "run_manifest.json").read_text(encoding="utf-8")
        )
        counts = manifest["counts"]
        assert (
            counts["khop_chuan"],
            counts["xuat_tau_van_ton"],
            counts["chenh_lech_am"],
            counts["chenh_lech_duong"],
        ) == (1, 0, 0, 0)
        matched = pd.read_excel(
            report / "2. TON_BAI_CHUAN.xlsx", sheet_name="Ton_Chuan"
        )
        ship = pd.read_excel(
            report / "3. CHENH_LECH.xlsx", sheet_name="Xuat_Tau_Van_Ton_LOI"
        )
        assert matched[Col.CONTAINER].tolist() == ["C1"]
        assert ship.empty
        moves = pd.read_excel(report / "8. MASTER_LOG.xlsx", sheet_name="All_Moves")
        moves = moves[moves[Col.SOURCE_KEY] != "ton_cu"].sort_values(
            Col.TRANSACTION_TIME
        )
        assert list(zip(moves[Col.SOURCE_KEY], moves[Col.MOVE_TYPE])) == [
            ("xuat_tau", "OUT"),
            ("gate_in", "IN"),
        ]


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("repeated_in", "IN_WHILE_PRESENT"),
        ("out_when_absent", "OUT_WHILE_ABSENT"),
        ("future", "OUTSIDE_PERIOD"),
        ("same_time", "CONFLICTING_SAME_TIME"),
    ],
)
@pytest.mark.parametrize("mode", ["single", "batch"])
def test_invalid_or_ambiguous_sequence_preserves_evidence_and_no_publish(
    tmp_path, kind, expected, mode
):
    from utils.exceptions import ValidationError

    root = tmp_path / "input"
    folder = root / "N08.01.2026"
    folder.mkdir(parents=True)
    stock().to_excel(folder / "TON CU.xlsx", index=False)
    stock().to_excel(folder / "TON MOI.xlsx", index=False)
    cid = "C2" if kind == "out_when_absent" else "C1"
    if kind in ("out_when_absent", "future", "same_time"):
        timestamp = (
            datetime(2026, 1, 9, 10) if kind == "future" else datetime(2026, 1, 7, 10)
        )
        pd.DataFrame({Col.CONTAINER: [cid], Col.NGAY_RA_BAI: [timestamp]}).to_excel(
            folder / "GATE OUT.xlsx", index=False
        )
    if kind in ("repeated_in", "same_time"):
        pd.DataFrame(
            {Col.CONTAINER: ["C1"], Col.XE_VAO_CONG: [datetime(2026, 1, 7, 10)]}
        ).to_excel(folder / "GATE IN.xlsx", index=False)
    out = tmp_path / "out"
    end = datetime(2026, 1, 8, 8)
    if mode == "single":
        with pytest.raises(ValidationError):
            ReconciliationPipeline().run(
                PipelineContext(
                    input_dir=folder,
                    output_dir=out,
                    run_time=end,
                    period_start=datetime(2026, 1, 7, 8),
                    period_end=end,
                )
            )
    else:
        result = BatchProcessor(root, out).run_batch_slots(
            [DateSlot(date(2026, 1, 8), None)]
        )
        assert not result[0]["success"]
    m = json.loads(
        next(out.glob("Report_*/run_manifest.json")).read_text(encoding="utf-8")
    )
    rejected = [
        r
        for item in m["source_accounting"].values()
        for sheet in item.get("sheets", [])
        for r in sheet["rows"]
        if r["status"] == "rejected"
    ]
    assert any(row["reason"] == expected for row in rejected), rejected
    assert not (out / "rc2_current.json").exists()


def test_gate_out_with_empty_gate_in_remains_review_candidate():
    from core.duplicate_checker import check_th3_missing_transaction_line

    outgoing = pd.DataFrame(
        [{Col.CONTAINER: "C1", Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 10:00")}]
    )
    result = check_th3_missing_transaction_line(
        {"gate_out": outgoing, "gate_in": pd.DataFrame()}
    )
    assert result[Col.CONTAINER].tolist() == ["C1"]


def test_gate_out_then_later_gate_in_not_stale_out_warning():
    from core.duplicate_checker import check_th4_gateout_but_still_in_inventory

    outgoing = pd.DataFrame(
        [
            {
                Col.CONTAINER: "C1",
                Col.CONT_RA_BAI: pd.Timestamp("2026-01-07 10:00"),
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 10:00"),
            }
        ]
    )
    incoming = pd.DataFrame(
        [{Col.CONTAINER: "C1", Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 11:00")}]
    )
    result = check_th4_gateout_but_still_in_inventory(
        {"gate_out": outgoing, "gate_in": incoming, "ton_moi": stock()}
    )
    assert result.empty


def test_pending_restow_requires_latest_relevant_movement():
    from core.reconciliation_engine import identify_pending_shifting

    moves = pd.DataFrame(
        [
            {
                Col.CONTAINER: "C1",
                Col.SOURCE_KEY: "nhap_shifting",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 09:00"),
            },
            {
                Col.CONTAINER: "C1",
                Col.SOURCE_KEY: "gate_out",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 10:00"),
            },
            {
                Col.CONTAINER: "C1",
                Col.SOURCE_KEY: "gate_in",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 11:00"),
            },
        ]
    )
    assert identify_pending_shifting(moves.iloc[:1], stock())[
        Col.CONTAINER
    ].tolist() == ["C1"]
    assert identify_pending_shifting(moves, stock()).empty


def test_cfs_candidate_with_missing_optional_method_remains_unexplained(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("APP_MODE", "desktop")
    folder = tmp_path / "input"
    folder.mkdir()
    stock().to_excel(folder / "TON CU.xlsx", index=False)
    closing = stock()
    closing[Col.FE] = "F"
    closing.to_excel(folder / "TON MOI.xlsx", index=False)
    base = {
        Col.CONTAINER: ["C1"],
        Col.OPERATOR: ["VMC"],
        Col.ISO: ["22G1"],
        Col.LOCATION: ["A01"],
    }
    pd.DataFrame(
        {**base, Col.FE: ["E"], Col.NGAY_RA_BAI: [datetime(2026, 1, 7, 9)]}
    ).to_excel(folder / "GATE OUT.xlsx", index=False)
    pd.DataFrame(
        {**base, Col.FE: ["F"], Col.XE_VAO_CONG: [datetime(2026, 1, 7, 10)]}
    ).to_excel(folder / "GATE IN.xlsx", index=False)
    pd.DataFrame(
        {**base, Col.FE: ["F"], Col.NGAY_RA_BAI: [datetime(2026, 1, 7, 11)]}
    ).to_excel(folder / "XUAT TAU.xlsx", index=False)
    end = datetime(2026, 1, 8, 8)
    ctx = ReconciliationPipeline().run(
        PipelineContext(
            input_dir=folder,
            output_dir=tmp_path / "out",
            run_time=end,
            period_start=datetime(2026, 1, 7, 8),
            period_end=end,
        )
    )
    assert ctx.main_results["chenh_lech_duong"][Col.CONTAINER].tolist() == ["C1"]


@pytest.mark.parametrize("mode", ["single", "batch"])
def test_last_ship_out_still_in_stock_is_reported(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("APP_MODE", "desktop")
    root = tmp_path / "input"
    folder = root / "N08.01.2026"
    folder.mkdir(parents=True)
    stock().to_excel(folder / "TON CU.xlsx", index=False)
    stock().to_excel(folder / "TON MOI.xlsx", index=False)
    pd.DataFrame(
        {Col.CONTAINER: ["C1"], Col.NGAY_RA_BAI: [datetime(2026, 1, 7, 10)]}
    ).to_excel(folder / "XUAT TAU.xlsx", index=False)
    out = tmp_path / "out"
    end = datetime(2026, 1, 8, 8)
    if mode == "single":
        ctx = ReconciliationPipeline().run(
            PipelineContext(
                input_dir=folder,
                output_dir=out,
                run_time=end,
                period_start=datetime(2026, 1, 7, 8),
                period_end=end,
            )
        )
        report = ctx.report_folder
    else:
        result = BatchProcessor(root, out).run_batch_slots(
            [DateSlot(date(2026, 1, 8), None)]
        )
        assert result[0]["success"], result[0]
        report = result[0]["report_folder"]
    manifest = json.loads((report / "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["xuat_tau_van_ton"] == 1
    assert manifest["counts"]["chenh_lech_duong"] == 1
    row = pd.read_excel(
        report / "3. CHENH_LECH.xlsx", sheet_name="Xuat_Tau_Van_Ton_LOI"
    )
    assert row[Col.CONTAINER].tolist() == ["C1"]
    assert row[Col.SOURCE_KEY].tolist() == ["xuat_tau"]
    assert row["SourceRow"].tolist() == [2]


def test_th3_distinguishes_each_departure_and_prior_inbound():
    from core.duplicate_checker import check_th3_missing_transaction_line

    incoming = pd.DataFrame(
        [
            {
                Col.CONTAINER: "C1",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 08:00"),
                "SourceRow": 2,
            }
        ]
    )
    outgoing = pd.DataFrame(
        [
            {
                Col.CONTAINER: "C1",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 09:00"),
                "SourceRow": 2,
            },
            {
                Col.CONTAINER: "C1",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 11:00"),
                "SourceRow": 5,
            },
        ]
    )
    ship_in = pd.DataFrame(
        [
            {
                Col.CONTAINER: "C1",
                Col.TRANSACTION_TIME: pd.Timestamp("2026-01-07 10:00"),
                "SourceRow": 2,
            }
        ]
    )
    result = check_th3_missing_transaction_line(
        {
            "gate_in": incoming,
            "gate_out": outgoing,
            "nhap_tau": ship_in,
            "ton_cu": stock(),
        }
    )
    assert result["SourceRow"].tolist() == [5]
    assert result["OpeningOrPriorInboundEvidence"].tolist() == [True]


def test_cfs_pair_is_candidate_only_even_when_fe_matches_closing(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_MODE", "desktop")
    folder = tmp_path / "input"
    folder.mkdir()
    stock().to_excel(folder / "TON CU.xlsx", index=False)
    closing = stock()
    closing[Col.FE] = "F"
    closing.to_excel(folder / "TON MOI.xlsx", index=False)
    common = {
        Col.CONTAINER: ["C1"],
        Col.OPERATOR: ["VMC"],
        Col.ISO: ["22G1"],
        Col.LOCATION: ["A01"],
    }
    pd.DataFrame(
        {**common, Col.FE: ["E"], Col.NGAY_RA_BAI: [datetime(2026, 1, 7, 9)]}
    ).to_excel(folder / "GATE OUT.xlsx", index=False)
    pd.DataFrame(
        {**common, Col.FE: ["F"], Col.XE_VAO_CONG: [datetime(2026, 1, 7, 10)]}
    ).to_excel(folder / "GATE IN.xlsx", index=False)
    end = datetime(2026, 1, 8, 8)
    ctx = ReconciliationPipeline().run(
        PipelineContext(
            input_dir=folder,
            output_dir=tmp_path / "out",
            run_time=end,
            period_start=datetime(2026, 1, 7, 8),
            period_end=end,
        )
    )
    candidate = ctx.main_results["bien_dong_fe"]
    assert candidate[Col.CONTAINER].tolist() == ["C1"]
    assert candidate["F/E_OUT"].tolist() == ["E"] and candidate["F/E_NOW"].tolist() == [
        "F"
    ]
    assert candidate["SourceRow_OUT"].tolist() == [2] and candidate[
        "SourceRow_IN"
    ].tolist() == [2]
    assert "chưa xác nhận" in candidate["LyDo"].iloc[0]
    assert ctx.main_results["ton_chuan"][Col.CONTAINER].tolist() == ["C1"]
