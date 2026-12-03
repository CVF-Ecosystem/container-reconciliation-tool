# File: delta_checker.py (phiên bản sửa lỗi ValueError)
import pandas as pd
from pathlib import Path
import logging
from typing import Dict

def _previous_summary(output_dir: Path, current_report_folder_name: str,
                      current_timestamp=None, current_slot=None):
    """Find the latest earlier business period in the published history snapshot.

    No timestamp means there is no trustworthy period to compare. Same-date,
    same-slot reruns are excluded; a backfill never sees a later period.
    """
    try:
        import hashlib
        import json
        import sqlite3
        from contextlib import closing
        from core.rc_publish import current_publication
        from utils.history_db import HistoryDatabase

        output_dir = Path(output_dir).resolve()
        if current_timestamp is None:
            current_folder = (output_dir / current_report_folder_name).resolve()
            current_manifest = (current_folder / 'run_manifest.json').resolve()
            if (not current_folder.is_relative_to(output_dir) or current_folder == output_dir or
                    not current_manifest.is_relative_to(current_folder)):
                return None
            identity = json.loads(current_manifest.read_text(encoding='utf-8'))
            if not identity.get('run_id') or not identity.get('business_timestamp'):
                return None
            current_timestamp = identity.get('period_end') or identity['business_timestamp']
            current_slot = identity.get('time_slot')
        current = pd.Timestamp(current_timestamp)
        publication = current_publication(output_dir)
        if publication is None:
            return None
        db = (publication.state_dir / HistoryDatabase.DB_FILENAME).resolve()
        if not db.is_relative_to(output_dir):
            return None
        if not db.is_file():
            return None
        with closing(sqlite3.connect(f'{db.as_uri()}?mode=ro', uri=True)) as conn:
            rows = conn.execute('SELECT id, run_timestamp, report_folder, time_slot FROM runs').fetchall()
        eligible = []
        for row_id, timestamp, folder_name, slot in rows:
            try:
                folder = Path(folder_name).resolve()
                if not folder.is_relative_to(output_dir) or folder.name == current_report_folder_name:
                    continue
                business_time = pd.Timestamp(timestamp)
                if business_time >= current or (business_time.date() == current.date() and slot == current_slot):
                    continue
                eligible.append((business_time, row_id, folder, slot))
            except (OSError, ValueError, TypeError, KeyError):
                continue
        if not eligible:
            return None
        business_time, _, folder, slot = max(eligible, key=lambda item: (item[0], item[1]))
        manifest = (folder / 'run_manifest.json').resolve()
        summary = (folder / '1. SUMMARY.xlsx').resolve()
        if not manifest.is_relative_to(folder) or not summary.is_relative_to(folder):
            return None
        data = json.loads(manifest.read_text(encoding='utf-8'))
        if (data.get('status') != 'SUCCESS' or
                pd.Timestamp(data['business_timestamp']) != business_time or
                data.get('time_slot') != slot or
                pd.Timestamp(data.get('period_end') or data['business_timestamp']) >= current):
            return None
        expected = data.get('reports', {}).get('1. SUMMARY.xlsx')
        content = summary.read_bytes()
        if not expected or hashlib.sha256(content).hexdigest() != expected:
            return None
        return folder, content
    except Exception as e:
        logging.error(f"Lỗi khi tìm thư mục báo cáo cũ: {e}")
        return None


def find_latest_report_folder(output_dir: Path, current_report_folder_name: str,
                              current_timestamp=None, current_slot=None) -> Path | None:
    previous = _previous_summary(output_dir, current_report_folder_name, current_timestamp, current_slot)
    return previous[0] if previous else None

def read_summary_from_report(report_folder: Path, content=None) -> pd.DataFrame | None:
    """Đọc file 0. Summary.xlsx từ một thư mục báo cáo."""
    summary_path = report_folder / "1. SUMMARY.xlsx"
    if not summary_path.exists():
        return None
    try:
        from io import BytesIO
        df = pd.read_excel(BytesIO(content) if content is not None else summary_path, sheet_name='1_Tong_Hop_Chinh').set_index('Hang muc')
        return df
    except Exception as e:
        logging.error(f"Lỗi khi đọc file summary cũ từ {summary_path}: {e}")
        return None

def perform_delta_analysis(
    current_summary_indexed_df: pd.DataFrame, # Đổi tên để rõ ràng hơn
    output_dir: Path, 
    current_report_folder_name: str,
    current_timestamp=None,
    current_slot=None,
) -> pd.DataFrame:
    """Thực hiện phân tích Delta giữa lần chạy hiện tại và lần chạy trước."""
    logging.info("--- BẮT ĐẦU PHÂN TÍCH DELTA (SO SÁNH VỚI LẦN CHẠY TRƯỢC) ---")
    
    previous = _previous_summary(output_dir, current_report_folder_name, current_timestamp, current_slot)
    
    if not previous:
        return pd.DataFrame()
    latest_report_folder, content = previous
        
    logging.info(f"[Delta Analysis] Tìm thấy báo cáo cũ để so sánh: {latest_report_folder.name}")
    
    df_old_summary = read_summary_from_report(latest_report_folder, content)
    if df_old_summary is None:
        return pd.DataFrame()

    # <<< SỬA LỖI: Không cần set_index nữa vì đã được thực hiện bên ngoài >>>
    df_current_numeric = current_summary_indexed_df[pd.to_numeric(current_summary_indexed_df['So luong'], errors='coerce').notna()]

    df_comparison = pd.merge(
        df_current_numeric.rename(columns={'So luong': 'Hien tai'}),
        df_old_summary.rename(columns={'So luong': 'Lan truoc'}),
        left_index=True,
        right_index=True,
        how='outer'
    )
    
    df_comparison['Hien tai'] = pd.to_numeric(df_comparison['Hien tai'], errors='coerce')
    df_comparison['Lan truoc'] = pd.to_numeric(df_comparison['Lan truoc'], errors='coerce')
    df_comparison = df_comparison.fillna(0).astype(int)
    df_comparison['Chenh lech'] = df_comparison['Hien tai'] - df_comparison['Lan truoc']
    
    # <<< CẢI TIẾN: Lọc bỏ các dòng toàn số 0 không cần thiết >>>
    df_comparison = df_comparison[
        (df_comparison['Hien tai'] != 0) | (df_comparison['Lan truoc'] != 0)
    ]
    
    # Sắp xếp lại theo thứ tự của file summary hiện tại
    category_order = current_summary_indexed_df.index.tolist()
    df_comparison = df_comparison.reset_index()
    # Chỉ giữ lại các hạng mục có trong category_order để tránh lỗi
    df_comparison = df_comparison[df_comparison['Hang muc'].isin(category_order)]
    df_comparison['Hang muc'] = pd.Categorical(df_comparison['Hang muc'], categories=category_order, ordered=True)
    df_comparison = df_comparison.sort_values('Hang muc')
    
    logging.info("--- KẾT THÚC PHÂN TÍCH DELTA ---")
    return df_comparison
