import json
import pandas as pd
import pytest
from config import Col
from core.manual_reconciliation import calculate_manual_stock, evaluate_manual_reconciliation
from utils.exceptions import ValidationError


def f(*ids, **values):
    return pd.DataFrame([{Col.CONTAINER: i, "SourceSHA256": "source", "SourceSheet": "S", "SourceRow": n+2, **values} for n,i in enumerate(ids)])


def test_pending_evidence_and_explicit_approval(tmp_path):
    data = {"ton_cu": f("A"), "gate_in": f("B"), "gate_out": f("B"),
            "ton_moi": f("A", "B", "C", **{"Trạng thái": "Incoming"})}
    stock = calculate_manual_stock(data)
    assert set(stock[Col.CONTAINER]) == {"A", "B"}
    pending = evaluate_manual_reconciliation(data, stock)
    assert pending["approved_stock"] is None
    assert set(pending["cases"][Col.CONTAINER]) == {"A", "B", "C"}
    choices = [{"case_id": row["case_id"], "action": "EXCLUDE" if row[Col.CONTAINER] == "C" else "KEEP_REPLAY", "reason": "Staff checked source"} for _, row in pending["cases"].iterrows()]
    path=tmp_path / "decisions.json"
    path.write_text(json.dumps({"schemaVersion":"vtos.manual-decisions@1","decisions":choices}), encoding="utf-8")
    done=evaluate_manual_reconciliation(data,stock,path)
    assert set(done["approved_stock"][Col.CONTAINER]) == {"A", "B"}
    assert done["approval_digest"]
    assert done["approval_digest"] == evaluate_manual_reconciliation(data,stock,path)["approval_digest"]
    data["gate_in"].loc[0,"SourceSHA256"]="changed"
    with pytest.raises(ValidationError): evaluate_manual_reconciliation(data,stock,path)


def test_period_exception_cannot_be_cleared_by_b14():
    data={"ton_cu":f("A"), "ton_moi":f("A")}
    result=evaluate_manual_reconciliation(data,calculate_manual_stock(data),period_exceptions=f("LATE"))
    assert result["approved_stock"] is None and result["pending_count"] == 1


def test_b8_overlap_is_not_silently_subtracted():
    data={"ton_cu":f("A"), "gate_out":f("A"), "gate_in":f("A"), "ton_moi":f("A")}
    stock=calculate_manual_stock(data)
    assert set(stock[Col.CONTAINER]) == {"A"}
    result=evaluate_manual_reconciliation(data,stock)
    assert result["pending_count"] == 1
    assert "B8_GATE_IN_OUT_REVIEW" in result["cases"].iloc[0]["case_types"]


def test_b8_excludes_only_documented_empty_return_then_issue():
    incoming=f("PAIR", **{Col.FE:"E", Col.PHUONG_AN:"Trả rỗng", Col.OPERATOR:"OP", Col.ISO:"22G1", Col.TRANSACTION_TIME:"2025-07-10 09:00"})
    outgoing=f("PAIR", **{Col.FE:"E", Col.PHUONG_AN:"Cấp rỗng", Col.OPERATOR:"OP", Col.ISO:"22G1", Col.TRANSACTION_TIME:"2025-07-10 10:00"})
    data={"ton_cu":f("OTHER"), "gate_in":incoming, "gate_out":outgoing, "ton_moi":f("OTHER")}
    assert set(calculate_manual_stock(data)[Col.CONTAINER]) == {"OTHER"}
    review=evaluate_manual_reconciliation(data, calculate_manual_stock(data))
    assert "B8_DOCUMENTED_EMPTY_REISSUE" in review["cases"].iloc[0]["case_types"]
    outgoing.loc[0,Col.FE]="F"
    assert set(calculate_manual_stock(data)[Col.CONTAINER]) == {"OTHER", "PAIR"}


def test_keep_replay_preserves_replay_attributes(tmp_path):
    data={"ton_cu":f("A", **{Col.FE:"E"}), "gate_in":f("A"), "gate_out":f("A"), "ton_moi":f("A", **{Col.FE:"F"})}
    stock=calculate_manual_stock(data)
    stock[Col.FE]="E"
    first=evaluate_manual_reconciliation(data,stock)
    path=tmp_path/"d.json"
    path.write_text(json.dumps({"schemaVersion":"vtos.manual-decisions@1","decisions":[{"case_id":first["cases"].iloc[0]["case_id"],"action":"KEEP_REPLAY","reason":"checked"}]}),encoding="utf-8")
    assert evaluate_manual_reconciliation(data,stock,path)["approved_stock"].iloc[0][Col.FE] == "E"

def test_attribute_only_difference_requires_a_decision_from_excel(tmp_path):
    replay = f("A", **{Col.FE: "E"})
    data = {"ton_cu": replay, "ton_moi": f("A", **{Col.FE: "F"})}
    pending = evaluate_manual_reconciliation(data, replay)
    cases = pending["cases"].copy()
    assert list(cases["case_types"]) == ["B13_ATTRIBUTE_REVIEW"]
    assert pending["approved_stock"] is None
    cases.loc[0, ["action", "reason"]] = ["USE_VTOS", "Verified against synthetic job record"]
    book = tmp_path / "choices.xlsx"
    cases.to_excel(book, sheet_name="B14_Cases", index=False)
    assert evaluate_manual_reconciliation(data, replay, book)["approved_stock"].iloc[0][Col.FE] == "F"
