"""RC2: deterministic date parsing and evidence-based movement classification."""
import logging
import re
from datetime import date, datetime
import pandas as pd
from unidecode import unidecode
from config import Col, TIME_PRIORITY_COLS, BUSINESS_RULES
from datetime import time as clock_time


def _norm(value):
    return re.sub(r'\s+', ' ', unidecode(str(value)).upper()).strip()


def normalize_vietnamese_text(series: pd.Series) -> pd.Series:
    return series.map(lambda v: _norm(v) if pd.notna(v) else v)


def clean_column_names(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [re.sub(r'\s+', ' ', str(c)).strip() for c in df.columns]
    return df


def _parse_datetime(value):
    if pd.isna(value):
        return pd.NaT
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(value) if pd.Timestamp(value).tzinfo is None else pd.NaT
    if not isinstance(value, str):
        return pd.NaT  # unformatted numeric Excel serial: require source profile
    value = value.strip()
    match = re.fullmatch(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})(.*)', value)
    if match:
        year, month, day, rest = match.groups()
    else:
        match = re.fullmatch(r'(\d{1,2})([./-])(\d{1,2})\2(\d{4})(.*)', value)
        if not match:
            return pd.NaT
        day, _, month, year, rest = match.groups()
    try:
        d = date(int(year), int(month), int(day))
        if rest and not rest.startswith((' ', 'T')):
            return pd.NaT
        ts = pd.to_datetime(d.isoformat() + rest, errors='coerce')
        return ts if pd.notna(ts) and ts.tzinfo is None else pd.NaT
    except (ValueError, TypeError, OverflowError):
        return pd.NaT


def _has_explicit_time(value):
    if pd.isna(value):
        return False
    if isinstance(value, datetime):
        return True  # Excel reader records format-derived precision separately.
    return isinstance(value, str) and bool(re.search(r"[ T]\d{1,2}:\d{2}", value))


def standardize_datetime_columns(df: pd.DataFrame) -> pd.DataFrame:
    for col in TIME_PRIORITY_COLS:
        if col in df:
            precision = f'TimePrecise:{col}'
            if precision not in df:
                df[precision] = df[col].map(_has_explicit_time)
            df[col] = pd.to_datetime(df[col].map(_parse_datetime), errors='coerce')
    return df


def assign_transaction_time(df: pd.DataFrame) -> pd.DataFrame:
    """Use direction-specific precise time; a date alone is not an event timestamp."""
    df[Col.TRANSACTION_TIME] = pd.NaT
    df['TransactionTimeField'] = ''
    priorities = {
        'OUT': [Col.NGAY_RA_BAI, Col.XE_RA_CONG, Col.CONT_RA_BAI],
        'IN': [Col.XE_VAO_CONG, Col.CONT_VAO_BAI, Col.NGAY_NHAP_BAI],
    }
    if Col.MOVE_TYPE not in df:
        return df
    for direction, cols in priorities.items():
        for col in cols:
            if col not in df:
                continue
            precise = df.get(f'TimePrecise:{col}', df[col].map(_has_explicit_time)).fillna(False).astype(bool)
            mask = df[Col.MOVE_TYPE].eq(direction) & df[Col.TRANSACTION_TIME].isna() & precise & df[col].notna()
            df.loc[mask, Col.TRANSACTION_TIME] = df.loc[mask, col]
            df.loc[mask, 'TransactionTimeField'] = col
    return df


def direction_conflicts(df: pd.DataFrame, expected, *, source_key=None) -> pd.Series:
    """Compare source direction to *independent* explicit direction and complete method rules."""
    if expected not in ('IN', 'OUT'):
        return pd.Series(False, index=df.index)
    opposite = 'OUT' if expected == 'IN' else 'IN'
    inbound = {
        'VAO', 'IN', 'NHAP', 'IMPORT', 'NHAP TAU', 'DISCHARGE', 'SHIFTING DISCHARGE',
        'N-RESTOW', 'RESTOW IN', 'SHIFTING NHAP',
    }
    outbound = {
        'RA', 'OUT', 'XUAT', 'EXPORT', 'XUAT TAU', 'LOADING', 'SHIFTING LOADING',
        'X-RESTOW', 'RESTOW OUT', 'SHIFTING XUAT',
    }
    aliases = {'VAO/RA', 'VAORA', 'DIRECTION', 'IN/OUT'}
    if source_key in {'nhap_tau', 'xuat_tau'}:
        aliases.add('HUONG')
    elif source_key in {'nhap_shifting', 'xuat_shifting'}:
        aliases.update({'HUONGCONGVIEC', 'SHIFTTYPE', 'TYPE', 'LOAI'})
    conflict = pd.Series(False, index=df.index)
    opposite_values = outbound if opposite == 'OUT' else inbound
    for col in df:
        if _norm(col).replace(' ', '') in aliases:
            conflict |= normalize_vietnamese_text(df[col]).isin(opposite_values)
    for rule in BUSINESS_RULES:
        conditions = rule['conditions']
        if Col.SOURCE_KEY in conditions or not conditions or not all(c in df for c in conditions):
            continue
        if rule['action']['move_type'] != opposite:
            continue
        mask = pd.Series(True, index=df.index)
        for col, vals in conditions.items():
            mask &= normalize_vietnamese_text(df[col]).isin([_norm(v) for v in vals])
        conflict |= mask
    return conflict


def apply_business_rules(df: pd.DataFrame) -> pd.DataFrame:
    df[Col.MOVE_TYPE] = 'UNKNOWN'
    for rule in BUSINESS_RULES:
        conditions, action = rule['conditions'], rule['action']
        if not conditions or not all(col in df for col in conditions):
            continue
        mask = df[Col.MOVE_TYPE].eq('UNKNOWN')
        for col, values in conditions.items():
            mask &= normalize_vietnamese_text(df[col]).isin([_norm(v) for v in values])
        df.loc[mask, Col.MOVE_TYPE] = action['move_type']
    if df[Col.MOVE_TYPE].eq('UNKNOWN').any():
        logging.warning('Có giao dịch chưa đủ căn cứ phân loại.')
    return df
