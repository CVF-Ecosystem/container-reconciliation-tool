"""Synthetic full-pipeline parity checks prepared for the M2 packet."""

from datetime import date, datetime
import json
import pandas as pd
import pytest
from config import Col
from core.batch_processor import BatchProcessor, DateSlot
from core.pipeline import PipelineContext, ReconciliationPipeline


def stock(cid):
    return pd.DataFrame(
        {
            Col.CONTAINER: [cid],
            Col.OPERATOR: ["VMC"],
            Col.FE: ["E"],
            Col.ISO: ["22G1"],
            Col.LOCATION: ["A01"],
        }
    )


def fixture(root, name, direction_column, in_value, out_value):
    root.mkdir(parents=True)
    stock("OUT001").to_excel(root / "TON CU.xlsx", index=False)
    stock("IN0001").to_excel(root / "TON MOI.xlsx", index=False)
    pd.DataFrame(
        {
            Col.CONTAINER: ["IN0001", "OUT001"],
            Col.OPERATOR: ["VMC", "VMC"],
            Col.FE: ["E", "E"],
            Col.ISO: ["22G1", "22G1"],
            Col.LOCATION: ["A01", "A01"],
            direction_column: [in_value, out_value],
            Col.XE_VAO_CONG: [datetime(2026, 1, 7, 10), None],
            Col.NGAY_RA_BAI: [None, datetime(2026, 1, 7, 11)],
        }
    ).to_excel(root / name, index=False)


@pytest.mark.parametrize(
    "name,direction,in_value,out_value",
    [
        ("GATE IN OUT.xlsx", Col.VAO_RA, "IN", "OUT"),
        ("SHIFTING.xlsx", "Hướng công việc", "DISCHARGE", "LOADING"),
        ("NHAP XUAT.xlsx", "Hướng", "IMPORT", "EXPORT"),
    ],
)
def test_single_batch_combined_parity(
    tmp_path, monkeypatch, name, direction, in_value, out_value
):
    monkeypatch.setenv("APP_MODE", "desktop")
    root = tmp_path / "input"
    folder = root / "N08.01.2026"
    fixture(folder, name, direction, in_value, out_value)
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
    results = batch.run_batch_slots([DateSlot(date(2026, 1, 8), None)])
    assert results[0]["success"], results[0]
    first = single.main_results["master_log"]
    second = pd.read_excel(
        results[0]["report_folder"] / "8. MASTER_LOG.xlsx", sheet_name="All_Moves"
    )
    cols = [
        Col.CONTAINER,
        Col.SOURCE_KEY,
        Col.MOVE_TYPE,
        "SourceSheet",
        "SourceRow",
        "SourceSHA256",
    ]

    def events(df):
        df = df[df[Col.SOURCE_KEY] != "ton_cu"]
        return sorted(tuple(str(row[c]) for c in cols) for _, row in df.iterrows())

    assert events(first) == events(second)
    role = {
        "GATE IN OUT.xlsx": "gate_combined",
        "SHIFTING.xlsx": "shifting_combined",
        "NHAP XUAT.xlsx": "nhapxuat_combined",
    }[name]
    for report in (single.report_folder, results[0]["report_folder"]):
        manifest = json.loads(
            (report / "run_manifest.json").read_text(encoding="utf-8")
        )
        sheets = manifest["source_accounting"][role]["sheets"]
        assert len(sheets) == 1
        assert sheets[0]["counts"] == {
            "physical": 2,
            "blank": 0,
            "unprocessed": 0,
            "accepted": 2,
            "rejected": 0,
        }
        assert [(r["row"], r["status"]) for r in sheets[0]["rows"]] == [
            (2, "accepted"),
            (3, "accepted"),
        ]
    assert len(events(first)) == 2
    assert {(x[0], x[2], x[4]) for x in events(first)} == {
        ("IN0001", "IN", "2"),
        ("OUT001", "OUT", "3"),
    }


@pytest.mark.parametrize("mode", ["single", "batch"])
def test_combined_and_split_source_rejected(tmp_path, monkeypatch, mode):
    from utils.exceptions import ValidationError

    monkeypatch.setenv("APP_MODE", "desktop")
    root = tmp_path / "input"
    folder = root / "N08.01.2026"
    fixture(folder, "GATE IN OUT.xlsx", Col.VAO_RA, "IN", "OUT")
    pd.DataFrame(
        {
            Col.CONTAINER: ["IN0001"],
            Col.VAO_RA: ["IN"],
            Col.XE_VAO_CONG: [datetime(2026, 1, 7, 10)],
        }
    ).to_excel(folder / "GATE IN.xlsx", index=False)
    out = tmp_path / "out"
    end = datetime(2026, 1, 8, 8)
    if mode == "single":
        with pytest.raises(ValidationError, match="trùng nguồn"):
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
        assert not result[0]["success"] and "trùng nguồn" in result[0]["error"]
    assert not (out / "rc2_current.json").exists()


@pytest.mark.parametrize("mode", ["single", "batch"])
def test_recognized_unsupported_xls_refused(tmp_path, monkeypatch, mode):
    from utils.exceptions import DataLoadError, ValidationError

    monkeypatch.setenv("APP_MODE", "desktop")
    root = tmp_path / "input"
    folder = root / "N08.01.2026"
    folder.mkdir(parents=True)
    stock("SAME01").to_excel(folder / "TON CU.xlsx", index=False)
    stock("SAME01").to_excel(folder / "TON MOI.xlsx", index=False)
    (folder / "GATE IN.xls").write_bytes(b"synthetic unsupported binary workbook")
    out = tmp_path / "out"
    end = datetime(2026, 1, 8, 8)
    if mode == "single":
        with pytest.raises((DataLoadError, ValidationError), match=r"(?i)\.xls"):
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
        try:
            result = BatchProcessor(root, out).run_batch_slots(
                [DateSlot(date(2026, 1, 8), None)]
            )
        except (DataLoadError, ValidationError) as exc:
            assert ".xls" in str(exc).lower()
        else:
            assert (
                result
                and not result[0]["success"]
                and ".xls" in result[0]["error"].lower()
            )
    assert not (out / "rc2_current.json").exists()


def test_distinct_physical_rows_with_identical_values_survive_partition(tmp_path):
    from data.data_loader import load_all_data

    folder = tmp_path / "input"
    folder.mkdir()
    name = "GATE IN OUT.xlsx"
    pd.DataFrame(
        {
            Col.CONTAINER: ["DUP001", "DUP001"],
            Col.VAO_RA: ["IN", "IN"],
            Col.XE_VAO_CONG: [datetime(2026, 1, 7, 10)] * 2,
        }
    ).to_excel(folder / name, index=False)
    result = load_all_data({"gate_combined": name}, folder, tmp_path / "reports")
    frame = result["gate_in"]
    assert frame[Col.CONTAINER].tolist() == ["DUP001", "DUP001"]
    assert frame["SourceRow"].tolist() == [2, 3]
    assert frame["SourceSheet"].nunique() == 1 and frame["SourceSHA256"].nunique() == 1
    assert len(result["gate_out"]) == 0


def test_missing_required_stock_has_manifest_reason_no_publication(tmp_path):
    from utils.exceptions import DataLoadError

    folder = tmp_path / "input"
    folder.mkdir()
    stock("SAME01").to_excel(folder / "TON CU.xlsx", index=False)
    out = tmp_path / "out"
    end = datetime(2026, 1, 8, 8)
    with pytest.raises(DataLoadError):
        ReconciliationPipeline().run(
            PipelineContext(
                input_dir=folder,
                output_dir=out,
                run_time=end,
                period_start=datetime(2026, 1, 7, 8),
                period_end=end,
            )
        )
    manifest_path = next(out.glob("Report_*/run_manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["status"] == "FAILED"
    assert (
        manifest["source_accounting"]["ton_moi"]["error"] == "MISSING_REQUIRED_SOURCE"
    )
    assert not (out / "rc2_current.json").exists()


def test_header_only_optional_combined_source_has_zero_body_counts(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("APP_MODE", "desktop")
    folder = tmp_path / "input"
    folder.mkdir()
    stock("SAME01").to_excel(folder / "TON CU.xlsx", index=False)
    stock("SAME01").to_excel(folder / "TON MOI.xlsx", index=False)
    pd.DataFrame(columns=[Col.CONTAINER, Col.VAO_RA]).to_excel(
        folder / "GATE IN OUT.xlsx", index=False
    )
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
    manifest = json.loads(
        (ctx.report_folder / "run_manifest.json").read_text(encoding="utf-8")
    )
    sheets = manifest["source_accounting"]["gate_combined"]["sheets"]
    assert len(sheets) == 1 and sheets[0]["rows"] == []
    assert sheets[0]["counts"] == {
        "physical": 0,
        "blank": 0,
        "unprocessed": 0,
        "accepted": 0,
        "rejected": 0,
    }


def test_explicitly_selected_missing_file_records_role_and_cannot_publish(tmp_path):
    from utils.exceptions import DataLoadError

    folder = tmp_path / "input"
    folder.mkdir()
    stock("SAME01").to_excel(folder / "TON CU.xlsx", index=False)
    selected = {"ton_cu": "TON CU.xlsx", "ton_moi": "missing.xlsx"}
    out = tmp_path / "out"
    end = datetime(2026, 1, 8, 8)
    with pytest.raises(DataLoadError):
        ReconciliationPipeline().run(
            PipelineContext(
                input_dir=folder,
                output_dir=out,
                selected_files=selected,
                run_time=end,
                period_start=datetime(2026, 1, 7, 8),
                period_end=end,
            )
        )
    manifest_path = next(out.glob("Report_*/run_manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["source_accounting"]["ton_moi"]
    assert manifest["status"] == "FAILED"
    assert entry["status"] == "error" and entry["error"] == "SOURCE_NOT_FOUND"
    assert entry["complete"] is False
    assert not (out / "rc2_current.json").exists()
