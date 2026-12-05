"""Shared correctness gates. No inference of missing inventory or transaction times."""
from datetime import datetime, timedelta, time
from pathlib import Path
import pandas as pd
from config import Col, INBOUND_KEYS, OUTBOUND_KEYS
from utils.exceptions import ValidationError
from data.data_loader import finalize_source_accounting, record_source_rows
from data.data_transformer import direction_conflicts
from utils.rc_excel import write_text_excel


def normalize_baseline(frame: pd.DataFrame, source='snapshot') -> pd.DataFrame:
    """An opening snapshot is state evidence, not an ordinary IN transaction."""
    df = frame.copy()
    aliases = {'Trạng thái': Col.FE, 'Kích cỡ': Col.ISO, 'Vị trí bãi': Col.LOCATION}
    df.rename(columns={k: v for k, v in aliases.items() if v not in df}, inplace=True)
    if Col.CONTAINER not in df:
        raise ValidationError('Tồn đầu kỳ thiếu mã container.')
    if Col.TRANSACTION_TIME in df and 'OriginalTransactionTime' not in df:
        df['OriginalTransactionTime'] = df[Col.TRANSACTION_TIME]
    if Col.SOURCE_FILE in df and 'OriginalSourceFile' not in df:
        df['OriginalSourceFile'] = df[Col.SOURCE_FILE]
    df[Col.SOURCE_FILE] = source
    df[Col.SOURCE_KEY] = 'ton_cu'
    df[Col.MOVE_TYPE] = 'IN'
    df['IsOpeningSnapshot'] = True
    # Ordering sentinel for opening state ONLY, never used for actual movement.
    df[Col.TRANSACTION_TIME] = pd.Timestamp('1900-01-01')
    return df


def period_for_slot(day, slot):
    """Documented existing convention: end-label 8H/15H, full day 08→08."""
    if slot not in (None, '8H', '15H'):
        raise ValidationError(f'Không nhận diện ca: {slot}')
    if slot == '15H':
        return datetime.combine(day, time(8)), datetime.combine(day, time(15))
    return datetime.combine(day - timedelta(days=1), time(15 if slot == '8H' else 8)), datetime.combine(day, time(8))


def exact_previous_snapshot(db, day, slot):
    if slot == '15H':
        return db.get_snapshot_for_date_slot(day, '8H')
    if slot == '8H':
        return db.get_snapshot_for_date_slot(day - timedelta(days=1), '15H')
    if slot is None:
        return db.get_snapshot_for_date_slot(day - timedelta(days=1), None)
    raise ValidationError(f'Không nhận diện ca: {slot}')


def validate_and_scope(file_dfs, report_folder: Path, start=None, end=None, *,
                       allow_outside=False, source_accounting=None, vtos_period=None,
                       gate_warnings=None, prior_gate_events=(), manual_list_replay=False,
                       period_exceptions=None, sequence_exceptions=None):
    """Fail closed; keep rejected/out-of-window rows for inspection.

    Known batch periods use [start, end). Single mode has no explicit lower bound:
    the caller must identify the correct source period; use end as safety cutoff.
    """
    data = dict(file_dfs)
    if vtos_period is not None and (start, end) != (vtos_period.opening, vtos_period.closing):
        raise ValidationError("Mốc đối soát và mốc tồn VTOS không khớp.")
    for key in ('ton_cu', 'ton_moi'):
        if key not in data or data[key].empty:
            # Legacy reports cannot distinguish an absent snapshot from a genuine zero.
            reason = "SOURCE_MISSING" if key not in data else "EMPTY_STOCK_REQUIRES_REVIEW"
            if source_accounting is not None and key in source_accounting:
                source_accounting[key].update(status="error", error=reason)
            raise ValidationError(
                f'{key}: thiếu/rỗng; phải xác minh tồn bằng 0 trước khi hỗ trợ tự động.',
                {"role": key, "source_reason": reason},
            )
        frame = data[key]
        for col in (Col.CONTAINER, Col.OPERATOR):
            if col not in frame:
                record_source_rows(source_accounting, frame, "rejected", "MISSING_REQUIRED_HEADER")
                raise ValidationError(f'{key}: thiếu cột {col}.')
        missing_id = blank_values(frame[Col.CONTAINER])
        duplicates = frame[Col.CONTAINER].duplicated(keep=False) & ~missing_id
        if vtos_period is not None and key == "ton_moi" and duplicates.any() and sequence_exceptions is not None:
            repeated = frame.loc[duplicates]
            fields = [col for col in frame if col not in ("SourceRow", "OriginalSourceRow")]
            identical = [cid for cid, rows in repeated.groupby(Col.CONTAINER) if len(rows[fields].drop_duplicates()) == 1]
            if identical:
                sequence_exceptions.append(repeated[repeated[Col.CONTAINER].isin(identical)].assign(RejectReason="TH2_IDENTICAL_CLOSING_ROW"))
                frame = frame.loc[~(frame[Col.CONTAINER].isin(identical) & frame[Col.CONTAINER].duplicated())]
                data[key] = frame
                missing_id = blank_values(frame[Col.CONTAINER])
                duplicates = frame[Col.CONTAINER].duplicated(keep=False) & ~missing_id
        bad = missing_id | duplicates
        if bad.any():
            record_source_rows(source_accounting, frame.loc[missing_id], "rejected", "MISSING_CONTAINER")
            record_source_rows(source_accounting, frame.loc[duplicates], "rejected", "DUPLICATE_STOCK_CONTAINER")
            write_text_excel(frame.loc[bad], report_folder / f'rejected_{key}_duplicate.xlsx')
            raise ValidationError(f'{key}: mã container trống hoặc trùng; không tự chọn một dòng.')
        missing_operator = blank_values(frame[Col.OPERATOR])
        if missing_operator.any():
            record_source_rows(source_accounting, frame.loc[missing_operator], "rejected", "MISSING_OPERATOR")
            write_text_excel(frame.loc[missing_operator], report_folder / f'rejected_{key}_operator.xlsx')
            raise ValidationError(f'{key}: hãng khai thác trống; chưa đủ căn cứ xuất theo hãng.')
    data['ton_cu'] = normalize_baseline(data['ton_cu'], 'opening_snapshot')
    rejected = []
    outside = []
    unassigned = []
    manual_conflicts = []
    for key, frame in list(data.items()):
        if key in ('ton_cu', 'ton_moi') or frame.empty:
            continue
        required = {Col.CONTAINER, Col.TRANSACTION_TIME, Col.MOVE_TYPE, Col.SOURCE_KEY}
        if not required.issubset(frame.columns):
            record_source_rows(source_accounting, frame, "rejected", "MISSING_MOVEMENT_FIELD")
            raise ValidationError(f'{key}: thiếu cột giao dịch {sorted(required - set(frame.columns))}.')
        expected = 'IN' if key in INBOUND_KEYS else 'OUT' if key in OUTBOUND_KEYS else None
        ts = pd.to_datetime(frame[Col.TRANSACTION_TIME], errors='coerce')
        reason = pd.Series(None, index=frame.index, dtype="object")
        for failures, label in (
            (blank_values(frame[Col.CONTAINER]), "MISSING_CONTAINER"),
            (direction_conflicts(frame, expected, source_key=key), "CONFLICTING_DIRECTION"),
            (~frame[Col.MOVE_TYPE].isin([expected]) | ~frame[Col.SOURCE_KEY].eq(key), "UNCLASSIFIED_DIRECTION"),
            (ts.isna() | ts.le(pd.Timestamp('1970-01-01')), "MISSING_OR_INVALID_TIME"),
        ):
            reason.loc[reason.isna() & failures] = label
        if vtos_period is not None and key in {"gate_in", "gate_out"}:
            from core.vtos_period import gate_event_keys
            keys = gate_event_keys(frame, key)
            duplicate_in_export = keys.duplicated(keep=False)
            repeated = keys.isin(prior_gate_events)
            if manual_list_replay and sequence_exceptions is not None:
                disputed = frame.loc[reason.isna() & duplicate_in_export & ~repeated]
                if not disputed.empty:
                    manual_conflicts.append(disputed.assign(RejectReason="TH2_IDENTICAL_GATE_EVENT"))
            else:
                repeated |= duplicate_in_export
            reason.loc[reason.isna() & repeated] = "REPEATED_VTOS_GATE_EVENT"
        bad = reason.notna()
        if bad.any():
            invalid = frame.loc[bad].assign(RejectReason=reason.loc[bad])
            for label, rows in invalid.groupby("RejectReason", sort=False):
                record_source_rows(source_accounting, rows, "rejected", label)
            rejected.append(invalid)
        mask = ~bad
        if start is not None:
            mask &= ts.ge(start)
        if end is not None:
            mask &= ts.lt(end)
        if vtos_period is not None and start is not None and key in {"gate_in", "gate_out"}:
            early = ~bad & ts.lt(start)
            if early.any():
                flagged = frame.loc[early].assign(WarningReason="GATE_BEFORE_OPENING")
                from core.vtos_period import record_gate_timing_warning
                record_gate_timing_warning(source_accounting, flagged)
                if gate_warnings is not None:
                    gate_warnings.append(flagged)
                mask |= early
        if (~bad & ~mask).any():
            unresolved = ~bad & ~mask
            if manual_list_replay and key in {"nhap_tau", "xuat_tau", "nhap_shifting", "xuat_shifting"}:
                later = unresolved & ts.ge(end)
                if later.any():
                    held = frame.loc[later].assign(RejectReason="UNRESOLVED_PERIOD_PLACEMENT")
                    record_source_rows(source_accounting, held, "rejected", "UNRESOLVED_PERIOD_PLACEMENT")
                    unassigned.append(held)
                unresolved &= ~later
            if unresolved.any():
                out_of_period = frame.loc[unresolved].assign(RejectReason='OUTSIDE_PERIOD')
                record_source_rows(source_accounting, out_of_period, "rejected", "OUTSIDE_PERIOD")
                outside.append(out_of_period)
        data[key] = frame.loc[mask].copy()
    if rejected:
        write_text_excel(pd.concat(rejected, ignore_index=True), report_folder / 'rejected_movements.xlsx')
        raise ValidationError('Giao dịch thiếu thời gian hoặc hướng; xem rejected_movements.xlsx.')
    if outside or unassigned:
        write_text_excel(pd.concat(outside + unassigned, ignore_index=True), report_folder / 'outside_period.xlsx')
        if period_exceptions is not None:
            period_exceptions.extend(unassigned)
        # Source files sometimes cover longer periods. Until an explicit, verified profile
        # exists, do not silently discard rows or propagate an incorrectly scoped snapshot.
        if outside and (vtos_period is not None or not allow_outside):
            raise ValidationError('Có giao dịch ngoài kỳ; xem outside_period.xlsx và xác minh khoảng thời gian nguồn.')
    moves = [f for k, f in data.items() if k not in ('ton_cu', 'ton_moi') and not f.empty]
    if moves:
        combined = pd.concat(moves, ignore_index=True)
        grouped = combined.groupby([Col.CONTAINER, Col.TRANSACTION_TIME], dropna=False)
        conflicts = grouped[Col.MOVE_TYPE].transform('nunique').gt(1)
        for col in (Col.SOURCE_KEY, Col.FE, Col.ISO, Col.OPERATOR, Col.LOCATION):
            if col in combined:
                conflicts |= grouped[col].transform(lambda values: values.nunique(dropna=False)).gt(1)
        if conflicts.any():
            same_time = combined.loc[conflicts]
            if manual_list_replay and sequence_exceptions is not None:
                manual_conflicts.append(same_time.assign(RejectReason="CONFLICTING_SAME_TIME"))
            else:
                record_source_rows(source_accounting, same_time, "rejected", "CONFLICTING_SAME_TIME")
                write_text_excel(same_time, report_folder / 'rejected_time_conflicts.xlsx')
                raise ValidationError('Giao dịch cùng thời điểm có hướng/nguồn/thuộc tính xung đột; chưa xác định được thứ tự.')
    sequence = movement_sequence(data)
    if not sequence['issues'].empty:
        if manual_list_replay and sequence_exceptions is not None:
            manual_conflicts.append(sequence["issues"])
        else:
            for label, rows in sequence["issues"].groupby("RejectReason", sort=False):
                record_source_rows(source_accounting, rows, "rejected", label)
            write_text_excel(sequence['issues'], report_folder / 'rejected_sequence.xlsx')
            raise ValidationError('Chuỗi IN/OUT không hợp lệ; xem rejected_sequence.xlsx. Không tự xóa sự kiện.')
    if manual_conflicts:
        review = pd.concat(manual_conflicts, ignore_index=True)
        sequence_exceptions.append(review)
        write_text_excel(review, report_folder / "manual_sequence_review.xlsx")
    if not manual_list_replay and len(sequence["expected"]) != sequence["balance"]:
        raise ValidationError('Số tồn phát lại không cân bằng với tồn đầu và số dòng IN/OUT.')
    finalize_source_accounting(source_accounting, {**data, "ton_cu": file_dfs["ton_cu"]})
    return data


def blank_values(series):
    return series.astype('string').fillna('').str.strip().str.lower().isin(['', 'nan', 'nat', 'none', '<na>'])


def stock_attribute_issues(data):
    issues = []
    for key in ('ton_cu', 'ton_moi'):
        frame = data[key]
        for col in (Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION):
            missing = len(frame) if col not in frame else int(blank_values(frame[col]).sum())
            if missing:
                issues.append(f'{key}: {missing} dòng thiếu {col}; chưa xác minh thuộc tính.')
    return issues


def movement_sequence(data):
    """Replay presence independently of latest-row sorting, preserve each questionable event."""
    present = set(data['ton_cu'][Col.CONTAINER])
    moves = [f for k,f in data.items() if k not in ('ton_cu','ton_moi') and not f.empty]
    issues = []
    n_in = n_out = 0
    if moves:
        events = pd.concat(moves, ignore_index=True).sort_values(Col.TRANSACTION_TIME, kind='stable')
        for row in events.to_dict('records'):
            cid, direction = row[Col.CONTAINER], row[Col.MOVE_TYPE]
            if direction == 'IN':
                n_in += 1
                if cid in present:
                    issues.append(dict(row, RejectReason='IN_WHILE_PRESENT'))
                present.add(cid)
            elif direction == 'OUT':
                n_out += 1
                if cid not in present:
                    issues.append(dict(row, RejectReason='OUT_WHILE_ABSENT'))
                present.discard(cid)
    expected = len(data['ton_cu']) + n_in - n_out
    return {'expected': present, 'balance': expected, 'issues': pd.DataFrame(issues)}


def snapshot_digest(frame):
    """Canonical stock evidence used to verify DB recovery, not a signature."""
    import hashlib
    import json
    normalized = normalize_baseline(frame)
    fields = [Col.CONTAINER, Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION]
    def token(value):
        if pd.isna(value):
            return ''
        value = str(value).strip()
        return '' if value.lower() in ('nan', 'nat', 'none', '<na>') else value
    rows = sorted(tuple(token(row.get(c, '')) for c in fields) for row in normalized.to_dict('records'))
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def verify_inventory_counts(main, simple):
    counts = main['counts']
    common = counts['khop_chuan'] + counts['sai_thong_tin'] + counts['dao_chuyen_noi_bai']
    if common + counts['chenh_lech_duong'] != counts['ton_moi']:
        raise ValidationError('Tồn thực tế không khớp tổng các nhóm đối soát.')
    if common + counts['chenh_lech_am'] != counts['ton_ly_thuyet']:
        raise ValidationError('Tồn lý thuyết không khớp tổng các nhóm đối soát.')
    expected = {'khop': common, 'thieu': counts['chenh_lech_am'], 'thua': counts['chenh_lech_duong']}
    if any(len(simple.get(k, set())) != n for k, n in expected.items()):
        raise ValidationError('Kiểm tra chéo SourceKey không khớp kết quả chính.')
    # Validate identities as well as counts, so swapped errors cannot cancel.
    for key, frame_keys in {'khop': ['ton_chuan', 'sai_thong_tin', 'dao_chuyen_noi_bai'],
                            'thieu': ['chenh_lech_am'], 'thua': ['chenh_lech_duong']}.items():
        ids = set()
        for name in frame_keys:
            frame = main.get(name, pd.DataFrame())
            if Col.CONTAINER in frame:
                ids.update(frame[Col.CONTAINER])
        if ids != set(simple.get(key, set())):
            raise ValidationError(f'Kiểm tra chéo sai danh sách container: {key}.')
