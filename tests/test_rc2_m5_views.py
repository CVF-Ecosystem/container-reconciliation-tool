"""Exercise the dashboard, desktop and workbook consumers of publication state."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

import config
from config import Col
from core.rc_publish import POINTER, current_publication, prepare_state, publish_state
from core_logic import load_result_metadata, save_results
from utils.history_db import HistoryDatabase
from utils.powerbi_export import export_for_powerbi
from utils.published_view import LegacySnapshotSchemaError
from utils.streamlit_shared import load_dashboard_data


ROOT = Path(__file__).resolve().parents[1]
DAY = datetime(2026, 1, 8, 15)


def _report_dir(output_dir, run_id, status, when, slot):
    folder = output_dir / f"Report_{run_id}"
    folder.mkdir()
    (folder / "7_Email_Templates").mkdir()
    manifest = {
        "run_id": run_id,
        "status": status,
        "period_end": when.isoformat(),
        "period_start": (when - timedelta(hours=7)).isoformat(),
        "time_slot": slot,
    }
    (folder / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


def _save_generation(output_dir, run_id, when, slot, container):
    report_dir = _report_dir(output_dir, run_id, "SUCCESS", when, slot)
    state_dir = prepare_state(output_dir, run_id, HistoryDatabase.DB_FILENAME)
    history = HistoryDatabase(state_dir)
    history.save_daily_snapshot_with_slot(pd.DataFrame({
        Col.CONTAINER: [container],
        Col.OPERATOR: [container],
        Col.FE: ["E"],
        Col.ISO: ["22G1"],
        Col.NGAY_NHAP_BAI: [when.date().isoformat()],
    }), when, slot)
    save_results({
        "run_timestamp": when,
        "report_folder": report_dir,
        "summary_df": pd.DataFrame({"Hang muc": [container], "So luong": [1]}),
    }, state_dir)
    publish_state(output_dir, run_id, report_dir)
    return current_publication(output_dir)


@pytest.fixture
def output_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_MODE", "desktop")
    monkeypatch.delenv("DISABLE_PICKLE_STATE", raising=False)
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    return tmp_path


def test_dashboard_rerun_and_desktop_keep_using_the_published_run(output_dir, monkeypatch):
    from app_gui import App
    from gui.compare_dialog import CompareFilesDialog

    first = _save_generation(output_dir, "a" * 32, DAY, "15H", "FIRST")
    assert load_dashboard_data(str(output_dir))["summary_df"]["Hang muc"].tolist() == ["FIRST"]
    opened = []
    monkeypatch.setattr("app_gui.os.startfile", opened.append, raising=False)
    overview = AppTest.from_file(str(ROOT / "app.py")).run()
    assert not overview.exception
    assert first.run_id in overview.success[0].value
    assert first.published_at in overview.success[0].value
    assert "FIRST" in overview.dataframe[-1].value["Hang muc"].tolist()

    _report_dir(output_dir, "e" * 32, "PREVIEW", DAY, None)
    _report_dir(output_dir, "f" * 32, "PARTIAL", DAY, None)
    overview.run()
    assert first.run_id in overview.success[0].value
    App.open_output_folder(SimpleNamespace())
    assert opened == [str(first.report_folder)]
    assert CompareFilesDialog._get_latest_email_templates_dir(None) == first.report_folder / "7_Email_Templates"

    second = _save_generation(output_dir, "b" * 32, DAY + timedelta(days=1), "15H", "SECOND")
    overview.run()
    assert not overview.exception
    assert second.run_id in overview.success[0].value
    assert second.published_at in overview.success[0].value
    assert "SECOND" in overview.dataframe[-1].value["Hang muc"].tolist()
    assert any("2026-01-08" in entry.value and "2026-01-09" in entry.value for entry in overview.info)
    overview.switch_page("pages/2_Operator.py").run()
    assert not overview.exception
    assert second.run_id in overview.success[0].value


def _export_contents(path):
    with closing(load_workbook(path, read_only=True)) as book:
        metadata = dict(list(book["_Metadata"].values)[1:])
        rows = list(book["Current_Inventory"].values)
        carriers = list(book["By_Operator"].values)
    return metadata, rows, carriers


def test_bi_and_powerbi_use_exact_published_shift_and_refresh(output_dir):
    from BI_Dashboard import bi_app

    first = _save_generation(output_dir, "a" * 32, DAY.replace(hour=8), "8H", "OPENSHIFT")
    first_db = bi_app.get_database(first.state_dir)
    with closing(first_db.connect()) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE forbidden (id INTEGER)")

    bi = AppTest.from_file(str(ROOT / "BI_Dashboard" / "bi_app.py")).run()
    assert not bi.exception
    assert first.run_id in bi.caption[0].value
    assert bi.dataframe[-1].value["Số Container"].tolist() == ["OPENSHIFT"]

    second = _save_generation(output_dir, "b" * 32, DAY, "15H", "CLOSESHIFT")
    _report_dir(output_dir, "f" * 32, "PARTIAL", DAY, None)
    bi.run()
    assert not bi.exception
    assert second.run_id in bi.caption[0].value
    assert bi.dataframe[-1].value["Số Container"].tolist() == ["CLOSESHIFT"]

    # A new publication during the render must not change that render's export.
    first_export = export_for_powerbi(output_dir, 30, db=first_db, publication=first)
    second_export = export_for_powerbi(output_dir, 30)
    assert first_export != second_export
    for book, run, container in ((first_export, first, "OPENSHIFT"),
                                 (second_export, second, "CLOSESHIFT")):
        metadata, inventory, carriers = _export_contents(book)
        assert metadata["Run_ID"] == run.run_id
        assert metadata["Published_At"] == run.published_at
        assert metadata["Publication_Status"] == "Published"
        assert inventory[0][0] == "Container_ID"
        assert [row[0] for row in inventory[1:]] == [container]
        assert [row[:2] for row in carriers[1:]] == [(container, 1)]


def test_legacy_state_is_labelled_and_old_pointer_uses_saved_time(output_dir):
    save_results({"run_timestamp": DAY, "marker": "legacy"}, output_dir)
    overview = AppTest.from_file(str(ROOT / "app.py")).run()
    assert not overview.exception
    assert "Dữ liệu cũ" in overview.success[0].value
    assert not (output_dir / HistoryDatabase.DB_FILENAME).exists()
    assert load_dashboard_data(str(output_dir))["marker"] == "legacy"

    publication = _save_generation(output_dir, "a" * 32, DAY, "15H", "MIGRATED")
    pointer = output_dir / POINTER
    payload = json.loads(pointer.read_text(encoding="utf-8"))
    payload.pop("published_at")
    pointer.write_text(json.dumps(payload), encoding="utf-8")
    overview.run()
    saved_at = load_result_metadata(publication.state_dir)["saved_at"]
    assert publication.run_id in overview.success[0].value
    assert saved_at in overview.success[0].value


def test_bi_rejects_legacy_database_without_a_shift_schema(output_dir):
    db_path = output_dir / HistoryDatabase.DB_FILENAME
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE container_snapshots (snapshot_date DATE, container_id TEXT)")
        conn.execute("INSERT INTO container_snapshots VALUES ('2026-01-08', 'LEGACY')")
    legacy_bytes = db_path.read_bytes()

    bi = AppTest.from_file(str(ROOT / "BI_Dashboard" / "bi_app.py")).run()
    assert not bi.exception
    assert "chuyển đổi trên bản sao" in bi.warning[0].value
    with pytest.raises(LegacySnapshotSchemaError, match="chuyển đổi trên bản sao"):
        export_for_powerbi(output_dir)
    assert not (output_dir / "BI_Data").exists()
    assert db_path.read_bytes() == legacy_bytes


def test_bi_backfill_current_metric_uses_published_period(output_dir):
    today = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
    _save_generation(output_dir, "a" * 32, today.replace(hour=8), "8H", "MORNING")
    _save_generation(output_dir, "b" * 32, today, "15H", "AFTERNOON")
    yesterday = today - timedelta(days=1)
    backfill = _save_generation(output_dir, "c" * 32, yesterday, "15H", "BACKFILL")

    bi = AppTest.from_file(str(ROOT / "BI_Dashboard" / "bi_app.py")).run()
    assert not bi.exception
    assert backfill.run_id in bi.caption[0].value
    metrics = {metric.label: metric.value for metric in bi.metric}
    assert metrics[f"Tồn đã công bố ({yesterday:%d/%m/%Y} · 15H)"] == "1"
    assert metrics["Bản ghi ngày gần nhất"] == "2"
    assert bi.dataframe[-1].value["Số Container"].tolist() == ["BACKFILL"]
