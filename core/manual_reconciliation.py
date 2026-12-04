"""B1-B14 working evidence and explicit staff decisions; no held-out inputs."""
import hashlib
import json
import unicodedata
from pathlib import Path
import pandas as pd
from config import Col
from utils.exceptions import ValidationError

SCHEMA = "vtos.manual-decisions@1"


def _text(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _ids(frame):
    return set(frame[Col.CONTAINER].map(_text)) if Col.CONTAINER in frame else set()



def _norm(value):
    return unicodedata.normalize("NFKD", _text(value).replace("Đ", "D").replace("đ", "d")).encode("ascii", "ignore").decode().upper().strip()


def _documented_b8_exclusions(file_dfs):
    """Only an unambiguous empty-return then empty-issue pair is applied automatically."""
    ins = file_dfs.get("gate_in", pd.DataFrame())
    outs = file_dfs.get("gate_out", pd.DataFrame())
    required = {Col.CONTAINER, Col.FE, Col.PHUONG_AN, Col.OPERATOR, Col.ISO, Col.TRANSACTION_TIME}
    if not required.issubset(ins.columns) or not required.issubset(outs.columns):
        return set()
    other_in = _ids(file_dfs.get("ton_cu", pd.DataFrame())) | _ids(file_dfs.get("nhap_tau", pd.DataFrame())) | _ids(file_dfs.get("nhap_shifting", pd.DataFrame()))
    result = set()
    for cid in (_ids(ins) & _ids(outs)) - other_in:
        a = ins[ins[Col.CONTAINER].map(_text).eq(cid)]
        b = outs[outs[Col.CONTAINER].map(_text).eq(cid)]
        if len(a) != 1 or len(b) != 1:
            continue
        left, right = a.iloc[0], b.iloc[0]
        start = pd.to_datetime(left[Col.TRANSACTION_TIME], errors="coerce")
        end = pd.to_datetime(right[Col.TRANSACTION_TIME], errors="coerce")
        if (all(_norm(row[Col.FE]) in ("E", "EMPTY", "RONG") for row in (left, right))
            and _norm(left[Col.PHUONG_AN]) in ("TRA RONG", "HA RONG")
            and _norm(right[Col.PHUONG_AN]) in ("CAP RONG", "CAP DONG HANG")
            and _norm(left[Col.OPERATOR]) and _norm(left[Col.OPERATOR]) == _norm(right[Col.OPERATOR])
            and _norm(left[Col.ISO]) and _norm(left[Col.ISO]) == _norm(right[Col.ISO])
            and pd.notna(start) and pd.notna(end) and start < end):
            result.add(cid)
    return result

def _documented_cfs_departures(file_dfs):
    """An opening full box stripped to empty on one job, then issued on another."""
    arrivals = [file_dfs[k] for k in ("ton_cu", "nhap_tau", "nhap_shifting") if k in file_dfs and not file_dfs[k].empty]
    if not arrivals:
        return set()
    frames = [pd.concat(arrivals, ignore_index=True), file_dfs.get("gate_in", pd.DataFrame()),
              file_dfs.get("gate_out", pd.DataFrame())]
    required = {Col.CONTAINER, Col.FE, Col.OPERATOR, Col.ISO}
    if any(not required.issubset(frame.columns) for frame in frames):
        return set()
    opening, incoming, outgoing = [dict(tuple(frame.groupby(Col.CONTAINER))) for frame in frames]
    removed = set()
    for cid in opening.keys() & incoming.keys() & outgoing.keys():
        if len(opening[cid]) != 1 or len(incoming[cid]) != 1 or len(outgoing[cid]) != 2:
            continue
        initial, arrival = opening[cid].iloc[0], incoming[cid].iloc[0]
        rows = [initial, arrival, *outgoing[cid].to_dict("records")]
        if any(len({_norm(row.get(field)) for row in rows}) != 1 or not _norm(initial.get(field))
               for field in (Col.OPERATOR, Col.ISO)):
            continue
        method = _norm(arrival.get(Col.PHUONG_AN))
        job = _text(arrival.get(Col.JOB_ORDER))
        if not (job and _norm(initial[Col.FE]) == "F" and _norm(arrival[Col.FE]) == "E"):
            continue
        legs = outgoing[cid].to_dict("records")
        converted = [r for r in legs if _norm(r[Col.FE]) == "F" and (
            (method.startswith("RUT HANG") and _norm(r.get(Col.PHUONG_AN)) == method and _text(r.get(Col.JOB_ORDER)) == job)
            or (method in ("TRA RONG", "HA RONG") and _norm(r.get(Col.PHUONG_AN)) == "LAY NGUYEN"
                and _text(r.get(Col.JOB_ORDER)) not in ("", job)))]
        issued = [r for r in legs if _norm(r[Col.FE]) == "E" and _norm(r.get(Col.PHUONG_AN)) in ("CAP RONG", "CAP DONG HANG")
                  and _text(r.get(Col.JOB_ORDER)) not in ("", job)]
        if converted and issued:
            before, paired, after = [pd.to_datetime(r.get(Col.TRANSACTION_TIME), errors="coerce")
                                     for r in (arrival, converted[0], issued[0])]
            initial_time = pd.to_datetime(initial.get(Col.TRANSACTION_TIME), errors="coerce")
            if (pd.notna(initial_time) and initial_time <= paired <= before < after
                    and _text(issued[0].get(Col.JOB_ORDER)) != _text(converted[0].get(Col.JOB_ORDER))):
                removed.add(cid)
    return removed


def calculate_manual_stock(file_dfs):
    """Reproduce workbook B1-B11 list operations; retain one evidence-bearing row per ID."""
    frames = {k: file_dfs.get(k, pd.DataFrame()) for k in (
        "ton_cu", "nhap_tau", "nhap_shifting", "gate_in", "gate_out", "xuat_tau", "xuat_shifting")}
    incoming = _ids(frames["ton_cu"]) | _ids(frames["nhap_tau"]) | _ids(frames["nhap_shifting"])
    gate_out = _ids(frames["gate_out"])
    b6 = incoming - gate_out
    # B8 is not a blanket subtraction: paired Gate events need documentary review.
    b8 = (b6 | _ids(frames["gate_in"])) - _documented_b8_exclusions(file_dfs) - _documented_cfs_departures(file_dfs)
    b11 = b8 - _ids(frames["xuat_tau"]) - _ids(frames["xuat_shifting"])
    parts = [frames[k].copy() for k in ("ton_cu", "nhap_tau", "nhap_shifting", "gate_in") if not frames[k].empty]
    if not parts:
        return pd.DataFrame(columns=[Col.CONTAINER])
    rows = pd.concat(parts, ignore_index=True, sort=False)
    rows = rows[rows[Col.CONTAINER].map(_text).isin(b11)].copy()
    # Stock values are a working representation; all source legs remain in the evidence table.
    return rows.drop_duplicates(subset=[Col.CONTAINER], keep="last").reset_index(drop=True)


def _stable(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(value):
    return hashlib.sha256(_stable(value).encode("utf-8")).hexdigest()


def _source_rows(file_dfs):
    rows = []
    for role, frame in sorted(file_dfs.items()):
        if Col.CONTAINER not in frame:
            continue
        for _, row in frame.iterrows():
            record = {"role": role, "container": _text(row.get(Col.CONTAINER))}
            for key in (Col.SOURCE_FILE, "OriginalSourceFile", "OriginalTransactionTime", "SourceSHA256", "SourceSheet", "SourceRow", Col.TRANSACTION_TIME,
                        "TransactionTimeField", Col.MOVE_TYPE, Col.OPERATOR, Col.FE, Col.ISO, Col.PHUONG_AN,
                        Col.JOB_ORDER, "Trạng thái", Col.XE_VAO_CONG, Col.CONT_VAO_BAI, Col.CONT_RA_BAI, Col.XE_RA_CONG):
                record[key] = _text(row.get(key))
            rows.append(record)
    return rows


def evaluate_manual_reconciliation(file_dfs, replayed_stock, decisions_path=None, period_exceptions=None, sequence_exceptions=None):
    """Create source-bound B14 cases and require explicit decisions for every mismatch."""
    raw = file_dfs.get("ton_moi", pd.DataFrame()).copy()
    if Col.CONTAINER not in raw or Col.CONTAINER not in replayed_stock:
        raise ValidationError("Thiếu mã container để đối soát B14.")
    if raw[Col.CONTAINER].duplicated().any() or replayed_stock[Col.CONTAINER].duplicated().any():
        raise ValidationError("Danh sách tồn có mã trùng; cần kiểm tra TH2 trước khi chốt.")
    source_rows = _source_rows(file_dfs)
    grouped = {}
    for row in source_rows:
        grouped.setdefault(row["container"], []).append(row)
    expected, actual = _ids(replayed_stock), _ids(raw)
    # The workbook B8 requires evidence to distinguish empty reissue from other paired movements.
    gate_both = (_ids(file_dfs.get("gate_in", pd.DataFrame())) & _ids(file_dfs.get("gate_out", pd.DataFrame()))) - _documented_b8_exclusions(file_dfs)
    cfs_departures = _documented_cfs_departures(file_dfs)
    gate_both -= cfs_departures
    duplicates = set()
    for role in ("gate_in", "gate_out", "ton_moi"):
        frame = file_dfs.get(role, pd.DataFrame())
        if Col.CONTAINER in frame:
            duplicates |= set(frame.loc[frame[Col.CONTAINER].duplicated(keep=False), Col.CONTAINER].map(_text))
    stock_states = {r["container"] for r in source_rows if r["role"] == "ton_moi"
                    and ((_norm(r.get("Trạng thái")) == "INCOMING" and not r.get(Col.CONT_VAO_BAI))
                         or (_norm(r.get("Trạng thái")) == "STACKING" and r["container"] not in expected)
                         or (_norm(r.get("Trạng thái")) == "OUTGOING" and r["container"] not in expected))}
    wrong_methods = {r["container"] for r in source_rows
        if (r["role"] == "gate_in" and _norm(r.get(Col.PHUONG_AN)) in ("XUAT TAU", "LUU RONG", "CAP RONG", "LAY NGUYEN"))
        or (r["role"] == "gate_out" and _norm(r.get(Col.PHUONG_AN)) in ("XUAT TAU", "LUU RONG", "HA BAI", "TRA RONG", "NHAP TAU"))}
    documented_b8 = _documented_b8_exclusions(file_dfs)
    th1, th3, th4 = set(), set(), set()
    for cid, rows in grouped.items():
        outs = [r for r in rows if r["role"] == "gate_out"]
        if outs and len({_norm(r.get(Col.OPERATOR)) for r in rows if _norm(r.get(Col.OPERATOR))}) > 1:
            th1.add(cid)
        if cid in actual and any(not r.get(Col.CONT_RA_BAI) for r in outs):
            th4.add(cid)
        gates = [r for r in rows if r["role"] in ("gate_in", "gate_out")]
        if any(_norm(r.get(Col.PHUONG_AN)) in ("RONG DONG", "RONG RUT", "DONG HANG", "RUT HANG") for r in gates) and not {"E", "F"}.issubset({_norm(r.get(Col.FE)) for r in gates}):
            th3.add(cid)
    exceptions = pd.DataFrame() if period_exceptions is None else period_exceptions.copy()
    sequence = pd.DataFrame() if sequence_exceptions is None else sequence_exceptions.copy()
    exceptional_rows = {}
    for category, table in (("PERIOD_REVIEW", exceptions), ("SEQUENCE_REVIEW", sequence)):
        for row in table.to_dict("records"):
            cid = _text(row.get(Col.CONTAINER))
            if not cid:
                raise ValidationError("Dòng cần kiểm tra thiếu số container.")
            exceptional_rows.setdefault(cid, []).append({
                "category": category, **{str(key): _text(value) for key, value in row.items()}
            })
    compared = [col for col in (Col.ISO, Col.FE, Col.OPERATOR, Col.JOB_ORDER) if col in raw or col in replayed_stock]
    left = replayed_stock.set_index(Col.CONTAINER).reindex(columns=compared)
    right = raw.set_index(Col.CONTAINER).reindex(columns=compared)
    attribute_differences = {}
    for cid in expected & actual:
        differing = [col for col in compared if _norm(left.at[cid, col]) != _norm(right.at[cid, col])]
        if differing:
            attribute_differences[cid] = differing
    candidates = sorted((expected ^ actual) | gate_both | duplicates | stock_states | wrong_methods | th1 | th3 | th4 | documented_b8 | set(exceptional_rows) | set(attribute_differences) | cfs_departures)
    records = []
    for container in candidates:
        rows = sorted(grouped.get(container, []), key=_stable)
        kinds = sorted({row["category"] for row in exceptional_rows.get(container, [])})
        if container in attribute_differences:
            kinds.append("B13_ATTRIBUTE_REVIEW")
        if container in expected ^ actual:
            kinds.append("B13_REPLAY_ONLY" if container in expected else "B13_VTOS_ONLY")
        if container in gate_both:
            kinds.append("B8_GATE_IN_OUT_REVIEW")
        if container in cfs_departures:
            kinds.append("B8_DOCUMENTED_CFS_ISSUE")
        if container in documented_b8:
            kinds.append("B8_DOCUMENTED_EMPTY_REISSUE")
        if container in duplicates or any(str(r.get("RejectReason", "")).startswith("TH2_") for r in exceptional_rows.get(container, [])):
            kinds.append("TH2_POSSIBLE_DUPLICATE")
        if container in wrong_methods:
            kinds.append("TH5_METHOD_REVIEW")
        gate_rows = [r for r in rows if r["role"] in ("gate_in", "gate_out")]
        gate_fes = {_norm(r.get(Col.FE)) for r in gate_rows}
        if any(_norm(r.get(Col.PHUONG_AN)) in ("RONG DONG", "RONG RUT", "DONG HANG", "RUT HANG") for r in gate_rows) and not {"E", "F"}.issubset(gate_fes):
            kinds.append("TH3_MISSING_E_F_REVIEW")
        events_out = [r for r in rows if r["role"] == "gate_out"]
        if container in actual and any(not r.get(Col.CONT_RA_BAI) for r in events_out):
            kinds.append("TH4_GATE_OUT_BLANK_YARD_EXIT")
        ops = {r.get(Col.OPERATOR, "").casefold() for r in rows if r.get(Col.OPERATOR)}
        if events_out and len(ops) > 1:
            kinds.append("TH1_OPERATOR_REVIEW")
        raw_rows = [r for r in rows if r["role"] == "ton_moi"]
        for record in raw_rows:
            state = record.get("Trạng thái", "").casefold()
            if container in stock_states and state in ("incoming", "stacking", "outgoing"):
                kinds.append("TH6_" + state.upper())
        payload = {"container": container, "kinds": kinds, "sources": rows, "exceptions": sorted(exceptional_rows.get(container, []), key=_stable)}
        case_id = _sha(payload)
        records.append({"case_id": case_id, Col.CONTAINER: container, "case_types": ", ".join(kinds),
                        "differing_fields": ", ".join(attribute_differences.get(container, [])), "replay_present": container in expected, "vtos_present": container in actual,
                        "status": "PENDING", "action": "", "reason": ""})
    cases = pd.DataFrame(records, columns=["case_id", Col.CONTAINER, "case_types", "differing_fields", "replay_present", "vtos_present", "status", "action", "reason"])
    valid = {r["case_id"]: r for r in records}
    decisions = []
    if decisions_path is not None:
        try:
            from utils.manual_decisions import read_manual_decisions
            body = read_manual_decisions(decisions_path)
            if set(body) != {"schemaVersion", "decisions"} or body["schemaVersion"] != SCHEMA or not isinstance(body["decisions"], list):
                raise ValueError("schema")
            seen = set()
            for d in body["decisions"]:
                if not isinstance(d, dict) or set(d) != {"case_id", "action", "reason"} or d["case_id"] not in valid or d["case_id"] in seen:
                    raise ValueError("unknown, stale or duplicate case")
                if d["action"] not in ("KEEP_REPLAY", "USE_VTOS", "EXCLUDE") or not isinstance(d["reason"], str) or not d["reason"].strip():
                    raise ValueError("action or rationale")
                seen.add(d["case_id"]); decisions.append(d)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ValidationError(f"Quyết định B14 không hợp lệ hoặc không khớp nguồn: {exc}") from exc
    chosen = set(expected)
    for d in decisions:
        case = valid[d["case_id"]]; container = case[Col.CONTAINER]
        if d["action"] == "USE_VTOS":
            if container not in actual:
                raise ValidationError("Không thể dùng tồn VTOS cho mã không có trong tồn VTOS.")
            chosen.add(container)
        elif d["action"] == "EXCLUDE":
            chosen.discard(container)
        mask = cases["case_id"].eq(d["case_id"])
        cases.loc[mask, ["status", "action", "reason"]] = ["RESOLVED", d["action"], d["reason"].strip()]
    # Prefer the real current snapshot fields where available, retaining source evidence.
    replay_selected = {valid[d["case_id"]][Col.CONTAINER] for d in decisions if d["action"] == "KEEP_REPLAY"} & chosen
    raw_selected = chosen - replay_selected
    working = pd.concat([raw[raw[Col.CONTAINER].map(_text).isin(raw_selected)],
        replayed_stock[replayed_stock[Col.CONTAINER].map(_text).isin(replay_selected | (chosen - actual))]], ignore_index=True, sort=False)
    candidate_ids = set(candidates)
    evidence = pd.DataFrame([r for r in source_rows if r["container"] in candidate_ids])
    pending_count = int(cases["status"].eq("PENDING").sum())
    digest = None if pending_count else _sha({"sources": sorted(source_rows, key=_stable), "decisions": sorted(decisions, key=_stable), "stock": sorted(chosen)})
    return {"cases": cases, "evidence": evidence, "working_stock": working,
            "approved_stock": working.copy() if digest else None, "approval_digest": digest,
            "pending_count": pending_count, "period_exceptions": exceptions, "sequence_exceptions": sequence}
