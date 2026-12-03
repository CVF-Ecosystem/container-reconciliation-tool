"""Export source-derived values as literal text, never executable formulas."""
from datetime import date, datetime, time
from numbers import Real
import os
from pathlib import Path
import pandas as pd


def _csv_text(value):
    if isinstance(value, str):
        if value.startswith(('\t', '\r', '\n')) or value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
    return value


def spreadsheet_csv_bytes(frame):
    """Keep source text literal in spreadsheet downloads and preserve numeric values."""
    safe = frame.copy()
    for column in safe.select_dtypes(include=['object', 'string', 'category']):
        safe[column] = pd.Series(
            [_csv_text(value) for value in safe[column]], index=safe.index, dtype=object,
        )
    safe.columns = [_csv_text(column) for column in safe.columns]
    # Both CR and LF inside fields must be quoted on every platform.
    return safe.to_csv(index=False, lineterminator='\r\n').encode('utf-8')


def literalize_sheet(writer, sheet_name):
    # openpyxl turns leading '=' strings into formulas automatically.
    # These reports contain values, not authored formulas.
    if writer.engine == 'openpyxl':
        for row in writer.sheets[sheet_name].iter_rows():
            for cell in row:
                if cell.data_type == 'f':
                    cell.data_type = 's'


def write_text_excel(frame, destination, *, sheet_name='Sheet1', index=False):
    if isinstance(destination, pd.ExcelWriter):
        frame.to_excel(destination, sheet_name=sheet_name, index=index)
        literalize_sheet(destination, sheet_name)
    else:
        with pd.ExcelWriter(Path(destination), engine='xlsxwriter', engine_kwargs={
            'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            frame.to_excel(writer, sheet_name=sheet_name, index=index)



def report_io_path(path):
    """Use the Windows extended path namespace for nested report files."""
    path = Path(path)
    if os.name != 'nt':
        return path
    absolute = str(path.resolve())
    if absolute.startswith('\\\\?\\'):
        return Path(absolute)
    if absolute.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + absolute[2:])
    return Path('\\\\?\\' + absolute)


def excel_cell_token(value):
    if value is None or (pd.api.types.is_scalar(value) and pd.isna(value)) or (isinstance(value, str) and not value):
        return ('blank', '')
    if isinstance(value, datetime):
        # Excel readers round datetimes to milliseconds.
        timestamp = pd.Timestamp(value).round('ms')
        # XlsxWriter encodes the 1900-01-01 baseline as a time-only serial.
        if timestamp.date() == date(1900, 1, 1):
            return ('time', timestamp.time().isoformat())
        return ('date', timestamp.isoformat())
    if isinstance(value, date):
        return ('date', datetime.combine(value, time()).isoformat())
    if isinstance(value, time):
        return ('time', value.isoformat())
    if isinstance(value, bool):
        return ('boolean', value)
    if isinstance(value, Real):
        return ('number', format(value, '.15g'))
    return ('text', str(value))
