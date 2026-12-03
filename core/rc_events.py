"""Source-event evidence and provenance-preserving history, shared by RC2 exports."""
from datetime import datetime
import hashlib
import json
import pandas as pd
from config import Col


MOVEMENT_LABELS = {'nhap_tau':'Tàu Nhập','nhap_shifting':'Shifting (N-Restow)','gate_in':'Cổng (Gate In)',
                   'xuat_tau':'Tàu Xuất','xuat_shifting':'Shifting (X-Restow)','gate_out':'Cổng (Gate Out)'}
GATE_DIRECTIONS = {'gate_in': 'IN', 'gate_out': 'OUT'}
LEGACY_GATE_KEYS = {label: key for key, labels in {
    'gate_in': ('GATE IN', 'CỔNG VÀO', 'CỔNG (GATE IN)'),
    'gate_out': ('GATE OUT', 'CỔNG RA', 'CỔNG (GATE OUT)'),
}.items() for label in labels}
LINK_COLS = {'MovementSourceKey':Col.SOURCE_KEY, 'MovementTime':Col.TRANSACTION_TIME,
             'MovementSourceFile':Col.SOURCE_FILE, 'MovementSourceRow':'SourceRow',
             'MovementSourceSheet':'SourceSheet', 'MovementSourceSHA256':'SourceSHA256'}


def ordered_movement_rows(events):
    """Order dated physical movements while excluding opening-stock rows."""
    required = {Col.CONTAINER, Col.TRANSACTION_TIME, Col.SOURCE_KEY}
    if events.empty or not required.issubset(events):
        return pd.DataFrame()
    return events.loc[events[Col.SOURCE_KEY].isin(MOVEMENT_LABELS)].dropna(
        subset=[Col.TRANSACTION_TIME]
    ).sort_values(Col.TRANSACTION_TIME, kind="stable")


def latest_movement_rows(events):
    """Keep the latest movement only when its timing identifies a unique row."""
    ordered = ordered_movement_rows(events)
    if ordered.empty:
        return ordered
    newest = ordered[Col.TRANSACTION_TIME].eq(ordered.groupby(Col.CONTAINER)[Col.TRANSACTION_TIME].transform("max"))
    latest = ordered.loc[newest]
    return latest.loc[~latest[Col.CONTAINER].duplicated(keep=False)]


def gate_fe_candidates(events, closing):
    """Describe a latest Gate OUT/IN pair without endorsing a business exception."""
    ordered = ordered_movement_rows(events)
    if ordered.empty or Col.FE not in ordered:
        return pd.DataFrame()
    provenance = [col for col in (Col.SOURCE_FILE, "SourceSheet", "SourceRow", "SourceSHA256") if col in ordered]
    columns = [Col.SOURCE_KEY, Col.TRANSACTION_TIME, Col.FE, *provenance]
    by_container = ordered.groupby(Col.CONTAINER, sort=False)
    prior = by_container[columns].shift()
    eligible = (
        ordered[Col.SOURCE_KEY].eq("gate_in")
        & prior[Col.SOURCE_KEY].eq("gate_out")
        & prior[Col.TRANSACTION_TIME].lt(ordered[Col.TRANSACTION_TIME])
        & ordered[Col.FE].isin(["F", "E"])
        & prior[Col.FE].isin(["F", "E"])
        & ordered[Col.FE].ne(prior[Col.FE])
        & ordered.index.isin(latest_movement_rows(ordered).index)
    )
    matches = ordered.loc[eligible, [Col.CONTAINER, Col.TRANSACTION_TIME, Col.FE]].copy()
    if matches.empty:
        return pd.DataFrame()
    matches = matches.rename(columns={Col.TRANSACTION_TIME: "Time_IN", Col.FE: "F/E_NOW"})
    matches["Time_OUT"] = prior.loc[eligible, Col.TRANSACTION_TIME]
    matches["F/E_OUT"] = prior.loc[eligible, Col.FE]
    for col in provenance:
        matches[f"{col}_IN"] = ordered.loc[eligible, col]
        matches[f"{col}_OUT"] = prior.loc[eligible, col]
    if Col.PHUONG_AN in ordered:
        matches["PhuongAn_IN"] = ordered.loc[eligible, Col.PHUONG_AN]
        matches["PhuongAn_OUT"] = by_container[Col.PHUONG_AN].shift().loc[eligible]
    else:
        matches["PhuongAn_IN"] = ""
        matches["PhuongAn_OUT"] = ""
    matches["LyDo"] = "Ứng viên CFS đổi F/E qua Gate OUT → IN; chưa xác nhận ngoại lệ"
    return closing.merge(matches, on=Col.CONTAINER, how="inner")


def token(value):
    return '' if pd.isna(value) else str(value).strip()


def link_inventory_change(frame, data, direction):
    if frame.empty or Col.CONTAINER not in frame:
        return frame.copy()
    result = frame.copy()
    result['NguonGoc'] = 'Không rõ'
    for col in LINK_COLS:
        result[col] = pd.Series([None]*len(result), index=result.index, dtype='object')
    frames = [f for k,f in data.items() if k in MOVEMENT_LABELS and not f.empty]
    if not frames:
        return result
    moves = pd.concat(frames, ignore_index=True)
    if not {Col.CONTAINER,Col.TRANSACTION_TIME,Col.MOVE_TYPE,Col.SOURCE_KEY}.issubset(moves):
        return result
    moves = moves.dropna(subset=[Col.TRANSACTION_TIME]).sort_values(Col.TRANSACTION_TIME, kind='stable')
    # Latest evidence of the requested direction must also be the latest physical event.
    latest = moves.drop_duplicates(Col.CONTAINER, keep='last').set_index(Col.CONTAINER)
    for idx,row in result.iterrows():
        cid = row[Col.CONTAINER]
        if cid not in latest.index:
            continue
        event = latest.loc[cid]
        if event[Col.MOVE_TYPE] != direction:
            continue
        peers = moves[(moves[Col.CONTAINER] == cid) & (moves[Col.TRANSACTION_TIME] == event[Col.TRANSACTION_TIME])]
        if len(peers) != 1:
            continue
        result.at[idx,'NguonGoc'] = MOVEMENT_LABELS.get(event[Col.SOURCE_KEY], 'Không rõ')
        for dest,source in LINK_COLS.items():
            result.at[idx,dest] = event.get(source)
    return result


def gate_only(frame):
    """No fail-open on zero matching rows. Snapshot SourceKey is not movement provenance."""
    if frame.empty:
        return frame.copy()
    if 'MovementSourceKey' in frame:
        return frame[frame['MovementSourceKey'].isin(['gate_in','gate_out'])].copy()
    if Col.SOURCE_KEY in frame:
        # Snapshot-level labels cannot establish a gate event; legacy NguonGoc can.
        keys = frame[Col.SOURCE_KEY].astype('string').str.lower()
        known = keys.isin(list(MOVEMENT_LABELS))
        gate = keys.isin(['gate_in','gate_out'])
    else:
        known = pd.Series(False,index=frame.index)
        gate = known.copy()
    if 'NguonGoc' in frame:
        legacy = frame['NguonGoc'].astype('string').str.strip().str.upper().isin(LEGACY_GATE_KEYS)
        gate |= ~known & legacy
    return frame.loc[gate].copy()


def find_gate_event(row, source, key):
    """Require the linked role, direction, timestamp and every available source coordinate."""
    if key not in GATE_DIRECTIONS or row.get('MovementSourceKey') != key:
        raise ValueError('Linked gate event has conflicting direction')
    required = {Col.CONTAINER, Col.TRANSACTION_TIME, Col.SOURCE_KEY, Col.MOVE_TYPE}
    if source is None or source.empty or not required.issubset(source):
        raise ValueError('Linked gate event is missing from source data')
    stamp = row.get('MovementTime')
    if pd.isna(stamp):
        raise ValueError('Linked gate event lacks exact timestamp')
    candidates = source.loc[
        source[Col.CONTAINER].eq(row[Col.CONTAINER]) & source[Col.TRANSACTION_TIME].eq(stamp)
        & source[Col.SOURCE_KEY].eq(key) & source[Col.MOVE_TYPE].eq(GATE_DIRECTIONS[key])
    ]
    for dest, col in LINK_COLS.items():
        if dest in ('MovementSourceKey', 'MovementTime'):
            continue
        value = row.get(dest)
        if pd.notna(value):
            if col not in candidates:
                raise ValueError('Linked gate event lacks source coordinates')
            candidates = candidates.loc[candidates[col].eq(value)]
    if len(candidates) != 1:
        raise ValueError('Gate event linkage is missing or ambiguous')
    return candidates.iloc[0]


def enrich_gate_evidence(frame, gate_in, gate_out):
    """Join exactly one event by source row/sheet/file/hash or unique timestamp; never by ID alone."""
    result = frame.copy()
    if result.empty:
        return result
    from reports.carrier_scope import CarrierRegistry
    registry = CarrierRegistry()
    columns = [Col.XE_VAO_CONG,Col.CONT_VAO_BAI,Col.CONT_RA_BAI,Col.XE_RA_CONG,'Cổng vào','Cổng ra',
               'Phương tiện','Số xe / Sà lan','Số rơmooc','Tình trạng Container','PTGN','ĐTTT','HTTT','Số hóa đơn','Số PTC']
    for idx,row in result.iterrows():
        key = row.get('MovementSourceKey')
        if key not in GATE_DIRECTIONS:
            continue
        source = gate_in if key == 'gate_in' else gate_out
        event = find_gate_event(row, source, key)
        owner = registry.resolve(row.get(Col.OPERATOR))
        if owner is None or registry.resolve(event.get(Col.OPERATOR)) != owner:
            raise ValueError('Gate event operator does not match inventory change operator')
        # Snapshot values are not transaction evidence; use the linked event's fields.
        for col in columns:
            if col in event:
                if col not in result:
                    result[col] = None
                result.at[idx,col] = event[col]
    return result


def persist_events(conn, frame, transaction_date=None):
    """Deduplicate only the exact same physical source row, never equivalent business values."""
    inserted = 0
    for row in frame.to_dict('records'):
        def value(col): return token(row.get(col,''))
        cid, source = value(Col.CONTAINER), value(Col.SOURCE_KEY)
        if not cid or source == 'ton_cu':
            continue
        ts = pd.to_datetime(row.get(Col.TRANSACTION_TIME), errors='coerce')
        stamp = ts.isoformat() if pd.notna(ts) else None
        day = ts.date().isoformat() if stamp else (transaction_date or datetime.now()).date().isoformat()
        sha, filename, sheet, line = (value(c) for c in ('SourceSHA256',Col.SOURCE_FILE,'SourceSheet','SourceRow'))
        # Same bytes, sheet and physical row denote the same evidence across reruns.
        # Rows without full provenance are deliberately not collapsed.
        if line:
            try:
                line = str(int(float(line)))
            except ValueError:
                pass
        event_key = hashlib.sha256(json.dumps([sha,sheet,line,source],ensure_ascii=False).encode()).hexdigest() if sha and sheet and line else None
        fields = [cid,value(Col.MOVE_TYPE),source,value(Col.PHUONG_AN),value(Col.FE),value(Col.ISO),value(Col.OPERATOR),value(Col.LOCATION)]
        cursor = conn.execute('''INSERT INTO container_transactions
            (transaction_date,container_id,move_type,source_key,phuong_an,fe,iso,operator,location,transaction_timestamp,event_key,source_hash,source_file,source_sheet,source_row)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key) DO NOTHING''',
            (day,*fields,stamp,event_key,sha,filename,sheet,line))
        inserted += cursor.rowcount
    return inserted
