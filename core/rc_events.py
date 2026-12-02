"""Source-event evidence and provenance-preserving history, shared by RC2 exports."""
from datetime import datetime
import hashlib
import json
import pandas as pd
from config import Col


MOVEMENT_LABELS = {'nhap_tau':'Tàu Nhập','nhap_shifting':'Shifting (N-Restow)','gate_in':'Cổng (Gate In)',
                   'xuat_tau':'Tàu Xuất','xuat_shifting':'Shifting (X-Restow)','gate_out':'Cổng (Gate Out)'}
LINK_COLS = {'MovementSourceKey':Col.SOURCE_KEY, 'MovementTime':Col.TRANSACTION_TIME,
             'MovementSourceFile':Col.SOURCE_FILE, 'MovementSourceRow':'SourceRow',
             'MovementSourceSheet':'SourceSheet', 'MovementSourceSHA256':'SourceSHA256'}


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
        legacy = frame['NguonGoc'].astype('string').str.strip().str.upper().isin(['GATE IN','GATE OUT','CỔNG VÀO','CỔNG RA','CỔNG (GATE IN)','CỔNG (GATE OUT)'])
        gate |= ~known & legacy
    return frame.loc[gate].copy()


def enrich_gate_evidence(frame, gate_in, gate_out):
    """Join exactly one event by source row/sheet/file/hash or unique timestamp; never by ID alone."""
    result = frame.copy()
    if result.empty:
        return result
    columns = [Col.XE_VAO_CONG,Col.CONT_VAO_BAI,Col.CONT_RA_BAI,Col.XE_RA_CONG,'Cổng vào','Cổng ra',
               'Phương tiện','Số xe / Sà lan','Số rơmooc','Tình trạng Container','PTGN','ĐTTT','HTTT','Số hóa đơn','Số PTC']
    for idx,row in result.iterrows():
        key = row.get('MovementSourceKey')
        if key not in ('gate_in','gate_out'):
            continue
        source = gate_in if key == 'gate_in' else gate_out
        if source is None or source.empty or Col.CONTAINER not in source:
            raise ValueError('Linked gate event is missing from source data')
        candidates = source[source[Col.CONTAINER].eq(row[Col.CONTAINER])]
        stamp = row.get('MovementTime')
        if pd.notna(stamp) and Col.TRANSACTION_TIME in candidates:
            candidates = candidates[candidates[Col.TRANSACTION_TIME].eq(stamp)]
        else:
            raise ValueError('Linked gate event lacks exact timestamp')
        for dest,col in LINK_COLS.items():
            if dest in ('MovementSourceKey','MovementTime'):
                continue
            value = row.get(dest)
            if pd.notna(value) and col in candidates:
                candidates = candidates[candidates[col].eq(value)]
        if len(candidates) != 1:
            raise ValueError('Gate event linkage is missing or ambiguous')
        event = candidates.iloc[0]
        # Enrichment must never copy shipment details between carriers. Exact aliases
        # are conservatively held for local TOS mapping acceptance.
        if Col.OPERATOR in event and Col.OPERATOR in row:
            left, right = token(row[Col.OPERATOR]).upper(), token(event[Col.OPERATOR]).upper()
            if not left or not right or left != right:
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
