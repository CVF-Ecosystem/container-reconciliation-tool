# File: reconciliation_engine.py (phiên bản V4.4 - Tái cấu trúc) — @2026 v1.0
import pandas as pd
from pathlib import Path
import logging
from typing import Dict, Any
from datetime import datetime
from config import Col, COMPARE_COLS_FOR_MISMATCH, START_DATE, END_DATE
from utils.schemas import MainReconResult
from utils.exceptions import ValidationError
from core.duplicate_checker import run_all_duplicate_checks, generate_duplicate_summary
from core.rc_events import gate_fe_candidates, latest_movement_rows
from core.rc_integrity import movement_sequence

def generate_mismatch_notes(row: pd.Series) -> str:
    """Tạo ghi chú chi tiết về các điểm sai lệch thông tin."""
    notes = []
    for col in COMPARE_COLS_FOR_MISMATCH:
        col_lt = f"{col}_lythuyet"
        col_tt = f"{col}_thucte"
        val_lt = str(row.get(col_lt, ''))
        val_tt = str(row.get(col_tt, ''))
        if val_lt != val_tt:
            notes.append(f"Sai {col}: LT='{val_lt}' vs TT='{val_tt}'")
    return '; '.join(notes)

def _find_mismatched_rows(df_merged: pd.DataFrame) -> pd.Series:
    """Tìm các hàng có thông tin bị sai lệch bằng phương pháp vector hóa."""
    mismatch_mask = pd.Series(False, index=df_merged.index)
    for col in COMPARE_COLS_FOR_MISMATCH:
        col_lythuyet = f"{col}_lythuyet"
        col_thucte = f"{col}_thucte"
        
        if col_lythuyet in df_merged.columns and col_thucte in df_merged.columns:
            # <<< SỬA LỖI: Chuyển sang 'str' trước khi fillna >>>
            # Điều này tránh lỗi khi cố gắng fillna một giá trị mới vào cột 'category'
            s1 = df_merged[col_lythuyet].astype(str).fillna('')
            s2 = df_merged[col_thucte].astype(str).fillna('')
            
            mismatch_mask |= (s1 != s2)
            
    return mismatch_mask

def find_suspicious_dates(df: pd.DataFrame, run_time: datetime) -> pd.DataFrame:
    logging.info("Đang kiểm tra các giao dịch có ngày tháng đáng ngờ...")
    time_window = pd.Timedelta(days=60)
    recent_moves = df[(df[Col.TRANSACTION_TIME] > run_time - time_window) & (df[Col.TRANSACTION_TIME] < run_time + time_window)].copy()
    suspicious_mask = (
        (recent_moves[Col.TRANSACTION_TIME].dt.month == run_time.day) &
        (recent_moves[Col.TRANSACTION_TIME].dt.day == run_time.month) &
        (recent_moves[Col.TRANSACTION_TIME].dt.date != run_time.date())
    )
    suspicious_df = recent_moves[suspicious_mask]
    if not suspicious_df.empty:
        logging.warning(f"  -> Phát hiện {len(suspicious_df)} giao dịch có ngày tháng đáng ngờ.")
    return suspicious_df

def correct_future_dates(df: pd.DataFrame, run_time: datetime) -> tuple[pd.DataFrame, pd.DataFrame]:
    logging.info("Đang kiểm tra các giao dịch ngày tương lai (Chế độ: BÁO CÁO - KHÔNG SỬA LỖI)...")
    df_copy = df.copy()
    
    # So sánh theo NGÀY (không phải datetime) để tránh false positive
    # Giao dịch trong cùng ngày với run_time không phải là "tương lai"
    run_date = run_time.date()
    future_mask = df_copy[Col.TRANSACTION_TIME].dt.date > run_date
    df_future_report = df_copy[future_mask].copy()

    if df_future_report.empty:
        return df, df_future_report

    logging.warning(f"  -> Phát hiện {len(df_future_report)} giao dịch ngày tương lai. Vui lòng kiểm tra báo cáo chi tiết.")
    
    # Chỉ tạo báo cáo, KHÔNG tự động sửa dữ liệu gốc
    df_future_report['GhiChu_SuaLoi'] = 'CẢNH BÁO: Ngày giao dịch lớn hơn ngày kiểm tra (Future Date)'
    
    # Trả về df gốc (không sửa) và báo cáo
    return df, df_future_report

def identify_pending_shifting(df_all_moves: pd.DataFrame, df_ton_moi: pd.DataFrame) -> pd.DataFrame:
    """Show pending restow only when its inbound is the latest known movement."""
    if df_all_moves.empty or df_ton_moi.empty:
        return pd.DataFrame()
    latest = latest_movement_rows(df_all_moves)
    if latest.empty:
        return latest
    pending = latest.loc[
        latest[Col.SOURCE_KEY].eq("nhap_shifting")
        & latest[Col.CONTAINER].isin(df_ton_moi[Col.CONTAINER])
    ].copy()
    if not pending.empty:
        pending["GhiChu_Shifting"] = "Hàng đảo chuyển đang nằm bãi (Pending Restow)"
    return pending


def perform_reconciliation(file_dfs: Dict[str, pd.DataFrame], report_folder: Path, run_time: datetime, *,
                           period_scoped: bool = False, retain_replay_stock: bool = False,
                           manual_list_replay: bool = False) -> Dict[str, Any]:
    """
    Execute the main reconciliation logic (Rule Engine).
    
    This function compares theoretical inventory (calculated from transaction history)
    against actual inventory (TON MOI) to identify discrepancies.
    
    Args:
        file_dfs: Dictionary of DataFrames keyed by file type (e.g., 'ton_cu', 'gate_in').
        report_folder: Directory to save intermediate reports.
        run_time: Timestamp considered as 'current time' for date validations.
    
    Returns:
        Dictionary containing:
            - 'ton_chuan': Containers that match perfectly
            - 'khop_sai_info': Containers that exist but have mismatched info
            - 'thieu': Containers missing from actual inventory
            - 'thua': Containers in actual but not in theoretical inventory
            - 'van_ton': Containers still present despite having gate-out records
            - 'counts': Summary statistics
            - 'timeline': Transaction timeline per container
    """
    
    all_moves_list = [df for key, df in file_dfs.items() if key != 'ton_moi' and not df.empty]
    if not all_moves_list: return {}
    
    df_all_moves = pd.concat(all_moves_list, ignore_index=True)

    # <<< V4.3: KIỂM TRA CONTAINER TRÙNG LẶP (B3 CHECKLIST) >>>
    duplicate_check_results = run_all_duplicate_checks(file_dfs)
    duplicate_summary = generate_duplicate_summary(duplicate_check_results)
    logging.info(f"[V4.3] Đã kiểm tra container trùng lặp theo B3 Checklist.")
    # <<< END V4.3 >>>

    physical_moves = df_all_moves.loc[~df_all_moves[Col.SOURCE_KEY].eq("ton_cu")]
    df_suspicious_dates = find_suspicious_dates(physical_moves, run_time)
    _, df_future_report = correct_future_dates(physical_moves, run_time)

    if not period_scoped and START_DATE and END_DATE:
        start = pd.to_datetime(START_DATE, dayfirst=True)
        end = pd.to_datetime(END_DATE, dayfirst=True).replace(hour=23, minute=59, second=59)
        is_transaction = ~df_all_moves[Col.SOURCE_KEY].isin(['ton_cu'])
        is_in_range = (df_all_moves[Col.TRANSACTION_TIME] >= start) & (df_all_moves[Col.TRANSACTION_TIME] <= end)
        df_all_moves = df_all_moves[~is_transaction | is_in_range]

    df_all_moves_sorted = df_all_moves.sort_values(by=[Col.CONTAINER, Col.TRANSACTION_TIME, Col.MOVE_TYPE], ascending=[True, False, False])
    
    timeline_cols = [Col.CONTAINER, Col.TRANSACTION_TIME, Col.MOVE_TYPE, Col.SOURCE_FILE, Col.FE, Col.PHUONG_AN, Col.SOURCE_KEY, "IsOpeningSnapshot", "SourceSheet", "SourceRow", "SourceSHA256"]
    existing_timeline_cols = [col for col in timeline_cols if col in df_all_moves_sorted.columns]
    df_timeline = df_all_moves_sorted[existing_timeline_cols]

    df_final_state = df_all_moves_sorted.drop_duplicates(subset=[Col.CONTAINER], keep='first')
    df_ton_ly_thuyet = df_final_state[df_final_state[Col.MOVE_TYPE] == 'IN']
    if manual_list_replay:
        from core.manual_reconciliation import calculate_manual_stock
        df_ton_ly_thuyet = calculate_manual_stock(file_dfs)
    
    df_ton_moi = file_dfs.get('ton_moi', pd.DataFrame())
    if df_ton_moi.empty: return {}
    df_ton_moi = df_ton_moi.drop_duplicates(subset=[Col.CONTAINER])

    set_lythuyet = set(df_ton_ly_thuyet[Col.CONTAINER])
    set_thucte = set(df_ton_moi[Col.CONTAINER])
    if period_scoped and not manual_list_replay:
        replay = movement_sequence(file_dfs)
        if replay["expected"] != set_lythuyet or replay["balance"] != len(set_lythuyet):
            raise ValidationError("Tồn lý thuyết sai tập container hoặc số lượng theo chuỗi IN/OUT.")

    cont_khop = list(set_lythuyet.intersection(set_thucte))
    cont_thieu = list(set_lythuyet.difference(set_thucte))
    cont_thua = list(set_thucte.difference(set_lythuyet))

    df_khop_lythuyet = df_ton_ly_thuyet[df_ton_ly_thuyet[Col.CONTAINER].isin(cont_khop)]
    df_khop_thucte = df_ton_moi[df_ton_moi[Col.CONTAINER].isin(cont_khop)]
    df_khop_details = pd.merge(df_khop_lythuyet, df_khop_thucte, on=Col.CONTAINER, how='left', suffixes=('_lythuyet', '_thucte'))
    mismatch_mask = _find_mismatched_rows(df_khop_details)
    op_lt, op_tt = f'{Col.OPERATOR}_lythuyet', f'{Col.OPERATOR}_thucte'
    operator_mismatch = pd.DataFrame()
    if op_lt in df_khop_details and op_tt in df_khop_details:
        from reports.carrier_scope import CarrierRegistry, carrier_token
        registry = CarrierRegistry()
        a = df_khop_details[op_lt].map(lambda value: registry.resolve(value) or carrier_token(value))
        b = df_khop_details[op_tt].map(lambda value: registry.resolve(value) or carrier_token(value))
        operator_mismatch = df_khop_details[a.ne(b)].copy()
    df_khop_sai_info = df_khop_details[mismatch_mask].copy()
    df_ton_chuan = df_khop_details[~mismatch_mask].copy()
    
    # Initialize GhiChu column
    df_ton_chuan['GhiChu'] = ''

    # <<< V4.5: Tách Đảo Chuyển Nội Bãi (Position Shift) >>>
    df_dao_chuyen_noi_bai = pd.DataFrame()
    df_sai_thong_tin_thuc = pd.DataFrame()  # Sai thông tin thực sự (không phải đổi vị trí)
    
    if not df_khop_sai_info.empty:
        # Kiểm tra xem sai lệch có phải CHỈ là vị trí hay không
        location_col_lt = f"{Col.LOCATION}_lythuyet"
        location_col_tt = f"{Col.LOCATION}_thucte"
        
        if location_col_lt in df_khop_sai_info.columns and location_col_tt in df_khop_sai_info.columns:
            # Container chỉ sai vị trí = Đảo chuyển nội bãi
            only_location_diff = (
                (df_khop_sai_info[location_col_lt].astype(str) != df_khop_sai_info[location_col_tt].astype(str))
            )
            
            # Kiểm tra các cột khác có giống nhau không
            other_mismatch = pd.Series(False, index=df_khop_sai_info.index)
            for col in COMPARE_COLS_FOR_MISMATCH:
                if col == Col.LOCATION:
                    continue  # Bỏ qua vị trí
                col_lt = f"{col}_lythuyet"
                col_tt = f"{col}_thucte"
                if col_lt in df_khop_sai_info.columns and col_tt in df_khop_sai_info.columns:
                    other_mismatch |= (df_khop_sai_info[col_lt].astype(str).fillna('') != 
                                       df_khop_sai_info[col_tt].astype(str).fillna(''))
            
            # Đảo chuyển nội bãi = Chỉ sai vị trí, các thông tin khác đúng
            is_position_shift = only_location_diff & ~other_mismatch
            
            df_dao_chuyen_noi_bai = df_khop_sai_info[is_position_shift].copy()
            df_sai_thong_tin_thuc = df_khop_sai_info[~is_position_shift].copy()
            
            if not df_dao_chuyen_noi_bai.empty:
                df_dao_chuyen_noi_bai['GhiChu'] = 'Đảo chuyển nội bãi (Position Shift)'
                logging.info(f"  -> Phát hiện {len(df_dao_chuyen_noi_bai)} container đảo chuyển nội bãi.")
            
            if not df_sai_thong_tin_thuc.empty:
                df_sai_thong_tin_thuc['GhiChuSaiLech'] = df_sai_thong_tin_thuc.apply(generate_mismatch_notes, axis=1)
                logging.warning(f"  -> Phát hiện {len(df_sai_thong_tin_thuc)} container sai lệch thông tin thực sự.")
        else:
            # Không có cột vị trí để so sánh
            df_sai_thong_tin_thuc = df_khop_sai_info.copy()
            df_sai_thong_tin_thuc['GhiChuSaiLech'] = df_sai_thong_tin_thuc.apply(generate_mismatch_notes, axis=1)
            logging.warning(f"  -> Phát hiện {len(df_sai_thong_tin_thuc)} container sai lệch thông tin.")
    # <<< END V4.5 >>>

    # <<< V4.4: Smart Shifting Logic (Restow via Quay) >>>
    df_pending_shifting = identify_pending_shifting(df_all_moves, df_ton_moi)
    
    # Cập nhật ghi chú vào df_ton_chuan nếu là pending shifting
    if not df_pending_shifting.empty:
        pending_set = set(df_pending_shifting[Col.CONTAINER])
        mask_pending = df_ton_chuan[Col.CONTAINER].isin(pending_set)
        if mask_pending.any():
            df_ton_chuan.loc[mask_pending, 'GhiChu'] = 'Hàng đảo chuyển qua cầu tàu (Restow via Quay)'
    # <<< END V4.4 >>>

    df_chenh_lech_am = df_ton_ly_thuyet[df_ton_ly_thuyet[Col.CONTAINER].isin(cont_thieu)].copy()  # Có lệnh chưa về
    df_chenh_lech_duong_raw = df_ton_moi[df_ton_moi[Col.CONTAINER].isin(cont_thua)].copy()  # Chưa có lệnh (raw)
    
    # A possible CFS pair annotates the evidence without changing any inventory group.
    df_bien_dong_fe = gate_fe_candidates(df_all_moves, df_ton_moi)
    df_chenh_lech_duong = df_chenh_lech_duong_raw.assign(
        TrangThai="Tồn bãi chưa có lệnh trong ngày"
    )

    latest_movement = latest_movement_rows(df_all_moves)
    df_xuat_tau_van_ton = pd.DataFrame()
    if not latest_movement.empty:
        df_xuat_tau_van_ton = latest_movement.loc[
            latest_movement[Col.SOURCE_KEY].eq("xuat_tau")
            & latest_movement[Col.MOVE_TYPE].eq("OUT")
            & latest_movement[Col.CONTAINER].isin(set_thucte)
        ].copy()
        if not df_xuat_tau_van_ton.empty:
            df_xuat_tau_van_ton["LyDo"] = "XUẤT TÀU NHƯNG VẪN TỒN - LỖI NGHIÊM TRỌNG"
            logging.error("Phát hiện %d container xuất tàu nhưng vẫn tồn.", len(df_xuat_tau_van_ton))

    documentary_gaps = duplicate_check_results.get("TH3_missing_gate_record", pd.DataFrame())
    explained_documentary_gaps = (
        int(documentary_gaps["OpeningOrPriorInboundEvidence"].sum())
        if "OpeningOrPriorInboundEvidence" in documentary_gaps else 0
    )

    # Hide the ordering sentinel from exported event-time observations.
    df_all_moves_sorted = df_all_moves_sorted.copy()
    df_all_moves_sorted.loc[df_all_moves_sorted[Col.SOURCE_KEY].eq('ton_cu'), Col.TRANSACTION_TIME] = pd.NaT
    df_timeline = df_all_moves_sorted[existing_timeline_cols].copy()
    result = {
        "ton_chuan": df_ton_chuan,
        "operator_mismatch": operator_mismatch,
        "sai_thong_tin": df_sai_thong_tin_thuc,
        "dao_chuyen_noi_bai": df_dao_chuyen_noi_bai,
        "chenh_lech_am": df_chenh_lech_am,
        "chenh_lech_duong": df_chenh_lech_duong,
        "bien_dong_fe": df_bien_dong_fe,
        "xuat_tau_van_ton": df_xuat_tau_van_ton,  # V5.1.2: Lỗi nghiêm trọng (Xuất tàu nhưng vẫn tồn)
        "master_log": df_all_moves_sorted,
        "future_moves_report": df_future_report,
        "suspicious_dates": df_suspicious_dates,
        "timeline": df_timeline,
        "pending_shifting": df_pending_shifting,
        "raw_data": file_dfs,
        "duplicate_check_results": duplicate_check_results,
        "duplicate_summary": duplicate_summary,
        "counts": {
            "khop_chuan": len(df_ton_chuan),
            "operator_mismatch": len(operator_mismatch),
            "sai_thong_tin": len(df_sai_thong_tin_thuc),
            "dao_chuyen_noi_bai": len(df_dao_chuyen_noi_bai),
            "chenh_lech_am": len(cont_thieu), 
            "chenh_lech_duong": len(df_chenh_lech_duong),
            "bien_dong_fe": len(df_bien_dong_fe),
            "xuat_tau_van_ton": len(df_xuat_tau_van_ton),
            "ton_ly_thuyet": len(df_ton_ly_thuyet),
            "ton_moi": len(df_ton_moi), 
            "future_moves": len(df_future_report),
            "suspicious_dates": len(df_suspicious_dates),
            "duplicates_found": sum(len(df) for df in duplicate_check_results.values() if not df.empty),
            "explained_documentary_gaps": explained_documentary_gaps,
        }
    }
    if retain_replay_stock:
        from core.vtos_period import canonical_replay_stock
        result["vtos_replayed_stock"] = canonical_replay_stock(df_ton_ly_thuyet)
    return result
