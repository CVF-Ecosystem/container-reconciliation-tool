"""Export source-derived values as literal text, never executable formulas."""
from pathlib import Path
import pandas as pd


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
