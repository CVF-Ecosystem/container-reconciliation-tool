"""RC2: strict Excel intake, row provenance, lossless combined-file partition."""
import logging
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, Optional
import pandas as pd
from unidecode import unidecode
from config import Col, REQUIRED_COLUMNS_PER_FILE, STOCK_SOURCE_ROLES, TIME_PRIORITY_COLS
from utils.rc_excel import write_text_excel
import hashlib
from openpyxl import load_workbook
from openpyxl.styles.numbers import is_datetime
from datetime import datetime
from utils.exceptions import DataLoadError, InvalidContainerError, ValidationError
from utils.validators import validate_container_id
from data.data_transformer import (clean_column_names, standardize_datetime_columns,
                                   assign_transaction_time, apply_business_rules,
                                   normalize_vietnamese_text)

_PROVENANCE_COLUMNS = [Col.SOURCE_FILE, "SourceSHA256", "SourceSheet", "SourceRow"]
_COMBINED_OUTPUTS = {
    "gate_combined": ("gate_in", "gate_out"),
    "shifting_combined": ("nhap_shifting", "xuat_shifting"),
    "nhapxuat_combined": ("nhap_tau", "xuat_tau"),
}
_SYSTEM_HEADERS = {
    'SourceRow', 'SourceSheetIndex', 'SourceSheet', 'SourceSHA256', 'ContainerRaw',
    'TransactionTimeField', 'OriginalTransactionTime', Col.SOURCE_FILE, Col.SOURCE_KEY, Col.MOVE_TYPE, Col.TRANSACTION_TIME,
}
_HEADER_ERRORS = {
    "INVALID_HEADER": "tiêu đề trống hoặc trùng; xác minh profile.",
    "RESERVED_HEADER": "cột nguồn trùng tên metadata hệ thống.",
}


def ultimate_clean_series(series: pd.Series) -> pd.Series:
    # Keep the original public helper's return-index behavior for existing consumers.
    if not isinstance(series, pd.Series):
        raise TypeError('Đầu vào phải là một pandas Series.')
    s = (series.dropna().astype(str).str.replace(r'\.0$', '', regex=True)
         .str.strip().str.upper().str.replace(r'[^A-Z0-9]', '', regex=True))
    return s.replace('', pd.NA)


def _source_entry(file_name):
    return {"file": file_name, "sha256": None, "status": "unprocessed", "complete": False, "sheets": []}


def initialize_source_accounting(source_accounting, files_config):
    if source_accounting is not None:
        for key, value in files_config.items():
            if key not in ('duplicate_warnings', 'conflict_warnings'):
                name = str(value[0]) if isinstance(value, list) and len(value) == 1 else str(value)
                source_accounting.setdefault(key, _source_entry(name))


def _observe_row(sheet, row, status, reason=None):
    sheet["rows"].append({"row": row, "status": status, "reason": reason})
    sheet["counts"]["physical"] += 1
    sheet["counts"][status] += 1


def record_source_rows(source_accounting, frame, status, reason=None):
    """Classify previously enumerated rows by physical identity."""
    columns = _PROVENANCE_COLUMNS
    if not source_accounting or not set(columns).issubset(frame) or frame.empty:
        return
    entries = {(entry["file"], entry["sha256"]): entry for entry in source_accounting.values()}
    for (file_name, digest, sheet_name), group in frame.groupby(columns[:-1], sort=False):
        entry = entries.get((file_name, digest))
        if entry is None:
            continue
        sheet = next((item for item in entry["sheets"] if item["sheet"] == sheet_name), None)
        if sheet is None:
            continue
        selected = set(group["SourceRow"])
        for row in sheet["rows"]:
            if row["row"] not in selected or row["status"] != "unprocessed":
                continue
            if status == "warning":
                row["warning"] = reason
                continue
            sheet["counts"]["unprocessed"] -= 1
            sheet["counts"][status] += 1
            row.update(status=status, reason=reason)


def finalize_source_accounting(source_accounting, frames):
    """Validate a one-to-one join before marking any enumerated row accepted."""
    if not source_accounting:
        return
    def fail(role, reason, message):
        source_accounting[role].update(status="error", error=reason)
        raise _input_error(f'{role}: {message}', reason)

    for role, entry in source_accounting.items():
        if entry["status"] != "read" or not entry["complete"]:
            fail(role, "INCOMPLETE_SOURCE", "chưa đọc hết nguồn.")
        seen = set()
        expected = {
            (entry["file"], entry["sha256"], sheet["sheet"], row["row"])
            for sheet in entry["sheets"]
            for row in sheet["rows"]
            if row["status"] == "unprocessed"
        }
        outputs = _COMBINED_OUTPUTS.get(role, (role,))
        for output in outputs:
            frame = frames.get(output)
            if frame is None or frame.empty:
                continue
            if not set(_PROVENANCE_COLUMNS).issubset(frame) or frame[_PROVENANCE_COLUMNS].isna().any().any():
                fail(role, "INCOMPLETE_PROVENANCE", "mất thông tin dòng nguồn trong khi kiểm tra.")
            for identity in frame[_PROVENANCE_COLUMNS].itertuples(index=False, name=None):
                if identity not in expected:
                    fail(role, "UNKNOWN_PHYSICAL_SOURCE_ROW", f"không tìm thấy dòng nguồn {identity}.")
                if identity in seen:
                    fail(role, "DUPLICATE_PHYSICAL_SOURCE_ROW", f"dòng nguồn được dùng hai lần {identity}.")
                seen.add(identity)
        if seen != expected:
            fail(role, "UNACCOUNTED_SOURCE_ROWS", f"thiếu {len(expected - seen)} dòng nguồn trong kết quả kiểm tra.")

    for role, entry in source_accounting.items():
        for output in _COMBINED_OUTPUTS.get(role, (role,)):
            frame = frames.get(output)
            if frame is not None:
                record_source_rows(source_accounting, frame, "accepted")
        entry["status"] = "validated"


def _input_error(message, reason, **details):
    return ValidationError(message, {"source_reason": reason, **details})


def _worksheet_header(row):
    values = list(row)
    while values and values[-1] is None:
        values.pop()
    headers = [' '.join(str(value).split()) if value is not None else '' for value in values]
    keys = [_header_key(value) for value in headers]
    if not headers or any(not key for key in keys) or len(set(keys)) != len(keys):
        return headers, "INVALID_HEADER"
    if set(keys) & {_header_key(col) for col in _SYSTEM_HEADERS} or any(
            key.startswith((_header_key("TimePrecise"), _header_key("OriginalTime:"))) for key in keys):
        return headers, "RESERVED_HEADER"
    return headers, None


def _has_cells(row):
    return any(value is not None and str(value).strip() for value in row)


def _stock_header_error(sheet, role):
    headers, reason = _worksheet_header(next(sheet.values, ()))
    if reason:
        return reason
    container_keys = {_header_key("Container"), _header_key(Col.CONTAINER)}
    container_headers = [col for col in headers if _header_key(col) in container_keys]
    if len(container_headers) != 1:
        return "AMBIGUOUS_CONTAINER_HEADER" if container_headers else "MISSING_CONTAINER_HEADER"
    transformed_headers = (set(headers) - set(container_headers)) | {Col.CONTAINER}
    if any(not transformed_headers.intersection(group) for group in REQUIRED_COLUMNS_PER_FILE.get(role, [])):
        return "MISSING_REQUIRED_STOCK_HEADERS"
    return None


def _record_skipped_stock_sheets(source_entry, formulas, selected, reasons):
    if source_entry is None:
        return
    skipped = source_entry["skipped_sheets"] = []
    for sheet in formulas.worksheets:
        if sheet.title in selected:
            continue
        reason = reasons.get(sheet.title) or "NOT_SELECTED_STOCK_SHEET"
        ledger = {"sheet": sheet.title, "reason": reason, "rows": [],
                  "counts": dict.fromkeys(("physical", "blank", "skipped"), 0)}
        for number, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), 2):
            if _has_cells(row):
                _observe_row(ledger, number, "skipped", reason)
            else:
                _observe_row(ledger, number, "blank", "BLANK_ROW")
        skipped.append(ledger)


def _read_source_workbook(path, sheet_names=None, *, source_entry=None, file_key=None):
    """Select a unique inventory schema or one data-bearing movement sheet.

    A low-level profile may explicitly pass several sheets with identical headers.
    Preserve the physical row and sheet for all input records.
    """
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    fingerprint = h.hexdigest()
    if source_entry is not None:
        source_entry["sha256"] = fingerprint
    with closing(load_workbook(path, read_only=True, data_only=True)) as book, \
            closing(load_workbook(path, read_only=True, data_only=False)) as formulas:
        active = [sheet.title for sheet in formulas.worksheets if any(_has_cells(row) for row in sheet.values)]
        if file_key in STOCK_SOURCE_ROLES:
            reasons = {
                name: _stock_header_error(book[name], file_key) if name in active else "EMPTY_SHEET"
                for name in book.sheetnames
            }
            candidates = [name for name, reason in reasons.items() if reason is None]
            if sheet_names is None and len(candidates) > 1:
                raise _input_error(
                    f"{path.name}: có nhiều sheet tồn phù hợp {candidates}. "
                    f"Chọn một sheet bằng --{file_key.replace('_', '-')}-sheet.",
                    "AMBIGUOUS_STOCK_SHEET", role=file_key, candidates=candidates, file=path.name,
                )
            if sheet_names is not None and (
                    not sheet_names or len(set(sheet_names)) != len(sheet_names)
                    or not set(sheet_names).issubset(candidates)):
                raise _input_error(
                    f"{path.name}: lựa chọn sheet tồn không hợp lệ {sheet_names}. "
                    f"Các sheet phù hợp: {candidates}.",
                    "INVALID_SHEET_SELECTION", role=file_key, candidates=candidates, file=path.name,
                )
            if not candidates:
                _record_skipped_stock_sheets(source_entry, formulas, [], reasons)
                if len(active) == 1 and reasons[active[0]] in _HEADER_ERRORS:
                    reason = reasons[active[0]]
                    raise _input_error(f"{path.name}/{active[0]}: {_HEADER_ERRORS[reason]}", reason)
                raise _input_error(
                    f"{path.name}: không có sheet tồn phù hợp. Kiểm tra tiêu đề: {reasons}.",
                    "NO_STOCK_SHEET", role=file_key,
                )
            sheet_names = candidates if sheet_names is None else sheet_names
            _record_skipped_stock_sheets(source_entry, formulas, sheet_names, reasons)
        elif sheet_names is None:
            if len(active) != 1:
                raise _input_error(f'{path.name}: cần chọn sheet dữ liệu rõ ràng: {active}', "AMBIGUOUS_OR_NO_SHEET")
            sheet_names = active
        if not sheet_names or len(set(sheet_names)) != len(sheet_names) or not set(sheet_names).issubset(active):
            raise _input_error(f'{path.name}: lựa chọn sheet không hợp lệ.', "INVALID_SHEET_SELECTION")
        frames = []
        previous_header = None
        for name in sheet_names:
            ledger = None
            if source_entry is not None:
                ledger = {
                    "sheet": name,
                    "rows": [],
                    "counts": dict.fromkeys(("physical", "blank", "unprocessed", "accepted", "rejected"), 0),
                }
                source_entry["sheets"].append(ledger)
            ws = book[name]
            rows = ws.iter_rows()
            headers, header_error = _worksheet_header(cell.value for cell in next(rows, ()))
            if header_error:
                raise _input_error(f"{path.name}/{name}: {_HEADER_ERRORS[header_error]}", header_error)
            if previous_header is not None and headers != previous_header:
                raise _input_error(f'{path.name}: các sheet được chọn có schema khác nhau.', "INCONSISTENT_SHEET_HEADERS")
            previous_header = headers
            records = []
            for row_number, (cells, raw_cells) in enumerate(zip(rows, formulas[name].iter_rows(min_row=2)), 2):
                vals = [c.value for c in cells]
                if any(c.data_type == 'f' and (i >= len(vals) or vals[i] is None) for i,c in enumerate(raw_cells)):
                    if ledger is not None:
                        _observe_row(ledger, row_number, "rejected", "MISSING_FORMULA_CACHE")
                    raise _input_error(f'{path.name}/{name}:{row_number}: công thức thiếu cached value.', "MISSING_FORMULA_CACHE")
                if not _has_cells(vals):
                    if ledger is not None:
                        _observe_row(ledger, row_number, "blank", "BLANK_ROW")
                    continue
                if any(v is not None for v in vals[len(headers):]):
                    if ledger is not None:
                        _observe_row(ledger, row_number, "rejected", "DATA_OUTSIDE_HEADER")
                    raise _input_error(f'{path.name}/{name}:{row_number}: dữ liệu ngoài tiêu đề.', "DATA_OUTSIDE_HEADER")
                if ledger is not None:
                    _observe_row(ledger, row_number, "unprocessed")
                record = dict(zip(headers, (vals + [None] * len(headers))[:len(headers)]))
                for i,col in enumerate(headers):
                    if col in TIME_PRIORITY_COLS and i < len(cells):
                        cell = cells[i]
                        value = cell.value
                        if isinstance(value, datetime):
                            record[f'TimePrecise:{col}'] = is_datetime(cell.number_format) in ('datetime', 'time')
                        else:
                            from data.data_transformer import _has_explicit_time
                            record[f'TimePrecise:{col}'] = _has_explicit_time(value)
                record.update(SourceRow=row_number, SourceSheetIndex=book.sheetnames.index(name), SourceSheet=name)
                records.append(record)
            columns = headers + [f'TimePrecise:{c}' for c in headers if c in TIME_PRIORITY_COLS] + ['SourceRow','SourceSheetIndex','SourceSheet']
            frames.append(pd.DataFrame(records, columns=columns))
        frame = pd.concat(frames, ignore_index=True)
        frame['SourceSHA256'] = fingerprint
        if source_entry is not None:
            source_entry.update(status="read", complete=True)
        return frame


def load_and_transform_one_file(file_path: Path, file_name: str, file_key: str,
                                cleaned_files_dir: Path, max_retries: int = 3,
                                sheet_names=None, *, source_accounting=None,
                                manual_vtos=False, legacy_meridiem=False) -> pd.DataFrame:
    entry = source_accounting.setdefault(file_key, _source_entry(file_name)) if source_accounting is not None else None
    if file_path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise DataLoadError(
            f'Định dạng không hỗ trợ: {file_name}. Hãy xuất lại thành .xlsx hoặc .xlsm.',
            {"source_reason": "UNSUPPORTED_FORMAT"},
        )
    cleaned_files_dir.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, max_retries + 1):
        if entry is not None:
            entry.update(_source_entry(file_name))
        try:
            df = _read_source_workbook(file_path, sheet_names, source_entry=entry, file_key=file_key)
            break
        except ValidationError:
            raise
        except Exception as exc:
            if isinstance(exc, FileNotFoundError) or attempt == max_retries:
                failure = "SOURCE_NOT_FOUND" if isinstance(exc, FileNotFoundError) else "UNREADABLE_WORKBOOK"
                raise DataLoadError(
                    f'Không đọc được file: {file_name}', {'reason': str(exc), 'source_reason': failure},
                ) from exc
            logging.warning('Thử lại %s: %s', file_name, exc)
            time.sleep(attempt)
    else:
        raise DataLoadError(f'Không đọc được file: {file_name}')
    df = clean_column_names(df)
    if df.columns.duplicated().any():
        raise _input_error(f'{file_name}: tên cột trùng sau chuẩn hóa.', "AMBIGUOUS_HEADER")
    df[Col.SOURCE_FILE] = file_name
    df[Col.SOURCE_KEY] = file_key
    try:
        found = _find_column(df, ['Container', Col.CONTAINER])
    except ValidationError:
        record_source_rows(source_accounting, df, "rejected", "AMBIGUOUS_CONTAINER_HEADER")
        raise
    if not found:
        record_source_rows(source_accounting, df, "rejected", "MISSING_CONTAINER_HEADER")
        raise DataLoadError(f'{file_name}: thiếu cột container.', {"source_reason": "MISSING_CONTAINER_HEADER"})
    df.rename(columns={found: Col.CONTAINER}, inplace=True)
    df['ContainerRaw'] = df[Col.CONTAINER]
    df[Col.CONTAINER] = ultimate_clean_series(df[Col.CONTAINER])
    bad = df[Col.CONTAINER].isna()
    if bad.any():
        record_source_rows(source_accounting, df.loc[bad], "rejected", "MISSING_CONTAINER")
        write_text_excel(df.loc[bad], cleaned_files_dir / f'rejected_{file_key}.xlsx')
        raise _input_error(f'{file_name}: {int(bad.sum())} dòng thiếu mã container; xem rejected_{file_key}.xlsx.', "MISSING_CONTAINER")
    if source_accounting is not None:
        unusual = set()
        for container in df[Col.CONTAINER].unique():
            try:
                validate_container_id(container, strict=True)
            except InvalidContainerError:
                unusual.add(container)
        record_source_rows(source_accounting, df[df[Col.CONTAINER].isin(unusual)], "warning", "ISO_6346")
    if file_key in {'gate_in', 'gate_out'}:
        try:
            explicit = _find_vao_ra_column(df)
        except ValidationError:
            record_source_rows(source_accounting, df, "rejected", "AMBIGUOUS_DIRECTION_HEADER")
            raise
        if explicit is not None and explicit != Col.VAO_RA:
            df[Col.VAO_RA] = df[explicit]
    for col in (Col.PHUONG_AN, Col.VAO_RA):
        if col in df:
            df[col] = normalize_vietnamese_text(df[col])
    df = standardize_datetime_columns(
        df, preserve_original=manual_vtos,
        legacy_meridiem=legacy_meridiem and file_key in {"nhap_tau", "xuat_tau", "nhap_shifting", "xuat_shifting"},
    )
    if file_key.endswith('_combined'):
        df[Col.MOVE_TYPE] = 'UNKNOWN'
    else:
        df = apply_business_rules(df)
    df = assign_transaction_time(df, legacy_meridiem=legacy_meridiem, preserve_original=manual_vtos)
    # Avoid categorical ordering affecting tie-breaks and cross-file source changes.
    write_text_excel(df, cleaned_files_dir / f'cleaned_{file_key}.xlsx')
    return df


def load_all_data(files_config: Dict[str, str], input_dir: Path, report_folder: Path,
                  *, source_accounting=None, stock_sheets=None,
                  manual_vtos=False, legacy_meridiem=False) -> Dict[str, pd.DataFrame]:
    cleaned = report_folder / '0a_Cleaned_Files'
    cleaned.mkdir(parents=True, exist_ok=True)
    result = {}
    seen = set()
    stock_sheets = stock_sheets or {}
    initialize_source_accounting(source_accounting, files_config)
    for key, value in files_config.items():
        if key in ('duplicate_warnings', 'conflict_warnings'):
            if value:
                raise ValidationError('Có file trùng hoặc xung đột; cần chọn lại bộ file nguồn.', {'key': key})
            continue
        try:
            if isinstance(value, list):
                if len(value) != 1:
                    raise _input_error(f'{key}: cần chọn đúng một file nguồn.', "AMBIGUOUS_SOURCE_ROLE")
                value = value[0]
            path = (input_dir / value).resolve()
            if not path.is_relative_to(input_dir.resolve()):
                raise DataLoadError('File nằm ngoài thư mục đầu vào.', {"source_reason": "SOURCE_OUTSIDE_INPUT"})
            if path in seen:
                raise _input_error(f'File {value} được gán nhiều vai trò.', "DUPLICATE_SOURCE_ROLE")
            seen.add(path)
            selected_sheet = [stock_sheets[key]] if key in stock_sheets else None
            result[key] = load_and_transform_one_file(
                path, str(value), key, cleaned, sheet_names=selected_sheet, source_accounting=source_accounting,
                manual_vtos=manual_vtos, legacy_meridiem=legacy_meridiem,
            )
        except (DataLoadError, ValidationError) as error:
            if source_accounting is not None:
                source_accounting[key].update(
                    status="error", error=error.details.get("source_reason", "INVALID_SOURCE"),
                )
            raise
    return _split_combined_files(
        result, cleaned, source_accounting=source_accounting, manual_vtos=manual_vtos,
        legacy_meridiem=legacy_meridiem,
    )


def _header_key(value):
    return ''.join(unidecode(str(value)).upper().split())


def _find_column(df, aliases):
    keys = {_header_key(alias) for alias in aliases}
    matches = [column for column in df.columns if _header_key(column) in keys]
    if len(matches) > 1:
        raise _input_error(f'Cột nguồn mơ hồ: {matches}. Cần chọn một cột chuẩn.', "AMBIGUOUS_HEADER")
    return matches[0] if matches else None


def _find_vao_ra_column(df: pd.DataFrame) -> Optional[str]:
    return _find_column(df, ['Vào/Ra', 'VaoRa', 'Direction', 'IN/OUT'])


def _find_huong_column(df: pd.DataFrame) -> Optional[str]:
    return _find_column(df, ['Hướng', 'Direction'])


def _find_shifting_type_column(df: pd.DataFrame) -> Optional[str]:
    return _find_column(df, ['Hướng công việc', 'ShiftType', 'Type', 'Loại'])


def _find_phuong_an_column(df: pd.DataFrame, direction: str) -> Optional[str]:
    return _find_column(df, ['Phương án vào', 'PA_Vao', Col.PHUONG_AN] if direction == 'vào' else ['Phương án ra', 'PA_Ra'])


def _split_combined_files(file_dfs: Dict[str, pd.DataFrame], cleaned_files_dir: Path,
                            *, source_accounting=None, manual_vtos=False,
                            legacy_meridiem=False) -> Dict[str, pd.DataFrame]:
    def reject(key, frame, reason, message):
        if source_accounting is not None:
            source_accounting[key].update(status="error", error=reason)
        record_source_rows(source_accounting, frame, "rejected", reason)
        if not frame.empty:
            write_text_excel(frame.assign(RejectReason=reason), cleaned_files_dir / f'rejected_{key}.xlsx')
        raise _input_error(message, reason)

    profiles = [
        ('gate_combined', _find_vao_ra_column, {'VAO', 'IN', 'NHAP'}, {'RA', 'OUT', 'XUAT'}),
        ('shifting_combined', _find_shifting_type_column,
         {'DISCHARGE', 'SHIFTING DISCHARGE', 'N-RESTOW', 'RESTOW IN', 'SHIFTING NHAP'},
         {'LOADING', 'SHIFTING LOADING', 'X-RESTOW', 'RESTOW OUT', 'SHIFTING XUAT'}),
        ('nhapxuat_combined', _find_huong_column,
         {'IMPORT', 'NHAP', 'NHAP TAU', 'DISCHARGE'}, {'EXPORT', 'XUAT', 'XUAT TAU', 'LOADING'}),
    ]
    for key, find_col, in_values, out_values in profiles:
        if key not in file_dfs:
            continue
        in_key, out_key = _COMBINED_OUTPUTS[key]
        df = file_dfs[key]
        if in_key in file_dfs or out_key in file_dfs:
            reject(key, df, "COMPETING_SOURCE_ROLES", f'{key}: trùng nguồn với file riêng; cần chọn một bộ.')
        try:
            col = find_col(df)
        except ValidationError as error:
            reject(key, df, "AMBIGUOUS_DIRECTION_HEADER", f"{key}: {error.message}")
        if col is None:
            reject(key, df, "MISSING_DIRECTION_HEADER", f'{key}: không tìm thấy cột hướng giao dịch.')
        values = normalize_vietnamese_text(df[col]) if col is not None else pd.Series(index=df.index, dtype='object')
        inbound, outbound = values.isin(in_values), values.isin(out_values)
        invalid = ~(inbound ^ outbound)
        if invalid.any():
            reject(key, df.loc[invalid], "UNCLASSIFIED_DIRECTION",
                   f'{key}: {int(invalid.sum())} dòng không phân loại được; xem rejected_{key}.xlsx.')
        if int(inbound.sum() + outbound.sum()) != len(df):
            raise ValidationError(f'{key}: không bảo toàn số dòng.')
        for new_key, mask in ((in_key, inbound), (out_key, outbound)):
            part = df.loc[mask].copy()
            part[Col.SOURCE_KEY] = new_key
            part = assign_transaction_time(
                apply_business_rules(part), legacy_meridiem=legacy_meridiem, preserve_original=manual_vtos,
            )
            write_text_excel(part, cleaned_files_dir / f'cleaned_{new_key}.xlsx')
            file_dfs[new_key] = part
        del file_dfs[key]
    return file_dfs
