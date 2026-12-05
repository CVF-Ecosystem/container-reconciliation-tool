# File: core_logic.py — @2026 v1.0
import os
import json
import pickle
import sqlite3
import tempfile
from datetime import datetime
import logging
from pathlib import Path
import pandas as pd
from typing import Dict, Any, Callable, Optional

# Custom exceptions for better error handling
from utils.exceptions import (
    ReconciliationError,
    DataLoadError,
    ValidationError,
    ConfigurationError,
    ReportGenerationError
)

# Import tất cả các module xử lý của dự án
import config
from data.data_loader import load_all_data
from data.data_validator import validate_dataframes_structure, validate_dataframes_quality
from core.reconciliation_engine import perform_reconciliation
from core.advanced_checker import perform_simple_reconciliation
from core.inventory_checker import compare_inventories
from core.duplicate_checker import run_all_duplicate_checks
from reports.operator_analyzer import analyze_by_operator
from reports.report_generator import create_reports
from core.delta_checker import perform_delta_analysis
from reports.email_notifier import send_report_email
from config import Col, REQUIRED_COLUMNS_PER_FILE, DATA_VALIDATION_RULES
from utils.cache_utils import is_cache_valid, save_cache_metadata, get_input_files_hashes
from utils.history_db import HistoryDatabase

# --- HÀM LƯU VÀ TẢI KẾT QUẢ TRUNG GIAN ---
RESULTS_FILENAME = "latest_results.pkl"
RESULTS_METADATA_FILENAME = "latest_results.json"
RESULTS_DB_FILENAME = "latest_results.sqlite3"
RESULTS_SCHEMA_VERSION = 1


def _atomic_write_bytes(path: Path, data: bytes):
    """Write bytes atomically to avoid corrupt shared state on interruption."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(delete=False, dir=path.parent, prefix=f".{path.name}.", suffix=".tmp") as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def _atomic_write_text(path: Path, text: str):
    _atomic_write_bytes(path, text.encode("utf-8"))


def _result_metadata(results: Dict[str, Any], checksum: str | None = None) -> Dict[str, Any]:
    """Create a schema-versioned, JSON-safe snapshot for API/server mode."""
    summary_df = results.get("summary_df")
    if isinstance(summary_df, pd.DataFrame):
        summary_records = summary_df.to_dict(orient="records")
    else:
        summary_records = []

    report_folder = results.get("report_folder")
    run_timestamp = results.get("run_timestamp")

    return {
        "schema_version": RESULTS_SCHEMA_VERSION,
        "saved_at": datetime.now().isoformat(),
        "run_timestamp": run_timestamp.isoformat() if hasattr(run_timestamp, "isoformat") else str(run_timestamp or ""),
        "report_folder": str(report_folder) if report_folder else None,
        "summary": summary_records,
        "quality_warnings": results.get("quality_warnings", []),
        "checksum_sha256": checksum,
    }


def _save_result_record(metadata: Dict[str, Any], output_dir: Path):
    db_path = output_dir / RESULTS_DB_FILENAME
    output_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS latest_results (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                schema_version INTEGER NOT NULL,
                saved_at TEXT NOT NULL,
                run_timestamp TEXT,
                report_folder TEXT,
                summary_json TEXT NOT NULL,
                checksum_sha256 TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO latest_results (
                id, schema_version, saved_at, run_timestamp,
                report_folder, summary_json, checksum_sha256
            )
            VALUES (1, ?, ?, ?, ?, ?, ?)
            """,
            (
                metadata["schema_version"],
                metadata["saved_at"],
                metadata.get("run_timestamp"),
                metadata.get("report_folder"),
                json.dumps(metadata.get("summary", []), ensure_ascii=False),
                metadata.get("checksum_sha256"),
            ),
        )
        conn.commit()


def load_result_metadata(output_dir: Path, *, resolve_publication: bool = True) -> Dict[str, Any] | None:
    """Load the JSON/SQLite latest-result metadata without unpickling arbitrary objects."""
    if resolve_publication:
        from core.rc_publish import current_state
        output_dir = current_state(output_dir)
    metadata_path = output_dir / RESULTS_METADATA_FILENAME
    if metadata_path.exists():
        try:
            with open(metadata_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logging.error(f"Lỗi đọc metadata kết quả: {e}")

    db_path = output_dir / RESULTS_DB_FILENAME
    if not db_path.exists():
        return None

    try:
        with sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True) as conn:
            row = conn.execute(
                """
                SELECT schema_version, saved_at, run_timestamp, report_folder,
                       summary_json, checksum_sha256
                FROM latest_results WHERE id = 1
                """
            ).fetchone()
        if not row:
            return None
        schema_version, saved_at, run_timestamp, report_folder, summary_json, checksum = row
        return {
            "schema_version": schema_version,
            "saved_at": saved_at,
            "run_timestamp": run_timestamp,
            "report_folder": report_folder,
            "summary": json.loads(summary_json),
            "checksum_sha256": checksum,
        }
    except Exception as e:
        logging.error(f"Lỗi đọc database metadata kết quả: {e}")
        return None


def _local_pickle_enabled() -> bool:
    mode = os.getenv("APP_MODE", "").strip().lower()
    return mode not in {"api-server", "api_server", "server"} and os.getenv("DISABLE_PICKLE_STATE") != "1"


def save_results(results: Dict[str, Any], output_dir: Path):
    import hashlib
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = pickle.dumps(results) if _local_pickle_enabled() else None
    checksum = hashlib.sha256(payload).hexdigest() if payload is not None else None
    metadata = _result_metadata(results, checksum=checksum)
    _save_result_record(metadata, output_dir)
    if payload is not None:
        _atomic_write_bytes(output_dir / RESULTS_FILENAME, payload)
    _atomic_write_text(output_dir / RESULTS_METADATA_FILENAME, json.dumps(metadata, ensure_ascii=False, indent=2))

def load_results(
    output_dir: Path, allow_pickle: bool | None = None, *, resolve_publication: bool = True
) -> Dict[str, Any] | None:
    """
    Load previously saved reconciliation results from a pickle file.
    
    Args:
        output_dir: Directory where latest_results.pkl was saved.
    
    Returns:
        Dictionary containing all reconciliation results, or None if file not found.
    """
    if allow_pickle is False or not _local_pickle_enabled():
        logging.warning("Pickle result loading is disabled.")
        return None

    if resolve_publication:
        from core.rc_publish import current_state
        output_dir = current_state(output_dir)
    results_path = output_dir / RESULTS_FILENAME
    if not results_path.exists():
        logging.warning("Không tìm thấy file kết quả trung gian (latest_results.pkl).")
        return None
    try:
        import hashlib
        payload = results_path.read_bytes()
        metadata = load_result_metadata(output_dir, resolve_publication=False)
        if not metadata or metadata.get("checksum_sha256") != hashlib.sha256(payload).hexdigest():
            logging.error("Pickle checksum missing/mismatch; regenerate results from trusted input.")
            return None
        folder = metadata.get("report_folder")
        manifest = Path(folder) / "run_manifest.json" if folder else None
        if manifest and manifest.is_file() and json.loads(manifest.read_text(encoding="utf-8")).get("status") != "SUCCESS":
            logging.error("Latest run is not published SUCCESS.")
            return None
        # A checksum detects corruption, not a malicious actor with write access to both files.
        results = pickle.loads(payload)
        logging.info(f"Đã tải thành công kết quả từ: {results_path}")
        return results
    except (IOError, OSError) as e:
        logging.error(f"Lỗi đọc file kết quả trung gian: {e}")
    except (pickle.UnpicklingError, EOFError) as e:
        logging.error(f"File kết quả bị lỗi hoặc không hợp lệ: {e}")
    except Exception as e:
        logging.error(f"Lỗi không xác định khi tải kết quả: {e}")
        return None

def find_input_files_from_dir(input_dir: Path, *, require_current_stock: bool = True,
                              stock_files: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    from core.batch_processor import identify_file_type, is_checked_stock_reference, is_source_workbook
    if not input_dir.is_dir():
        raise DataLoadError(f"Thư mục đầu vào không tồn tại: {input_dir}")
    stock_files = stock_files or {}
    unknown_roles = stock_files.keys() - set(config.STOCK_SOURCE_ROLES)
    if unknown_roles:
        raise ValidationError(f"Vai trò file tồn không hợp lệ: {', '.join(sorted(unknown_roles))}.")
    root = input_dir.resolve()
    candidates = {}
    for path in sorted(input_dir.iterdir(), key=lambda item: item.name.casefold()):
        if path.is_file() and is_checked_stock_reference(path.name):
            logging.info("Giữ riêng bản tồn đã kiểm tra: %s", path.name)
            continue
        if not path.is_file() or not is_source_workbook(path.name):
            continue
        key = identify_file_type(path.name)
        if not key:
            logging.warning("Không nhận diện file: %s", path.name)
            continue
        candidates.setdefault(key, []).append(path.name)
    for role, filename in stock_files.items():
        resolved = (root / filename).resolve()
        if (filename not in candidates.get(role, []) or not resolved.is_relative_to(root)
                or is_checked_stock_reference(resolved.name)):
            raise ValidationError(
                f"{role}: không thể dùng file tồn '{filename}'. Các file phù hợp: {candidates.get(role, [])}.",
                {"source_reason": "INVALID_STOCK_FILE_SELECTION", "role": role},
            )
    found = {}
    for role, names in candidates.items():
        if role in stock_files:
            found[role] = stock_files[role]
        elif len(names) == 1:
            found[role] = names[0]
        else:
            details = {"source_reason": "AMBIGUOUS_SOURCE_ROLE", "role": role, "candidates": names}
            flag = f" --{role.replace('_', '-')}-file" if role in config.STOCK_SOURCE_ROLES else ""
            raise ValidationError(f"Trùng nguồn {role}: {', '.join(names)}. Chọn một file{flag}.", details)
    if require_current_stock and any(key not in found for key in config.REQUIRED_FILES):
        raise DataLoadError("Thiếu file TỒN MỚI.")
    return found

def create_summary_dataframe(main_results: Dict, simple_results: Dict, inventory_change_results: Dict) -> pd.DataFrame:
    """Tạo DataFrame summary từ các kết quả đối soát để tái sử dụng."""
    main_counts = main_results.get('counts', {})
    raw_data = main_results.get('raw_data', {})
    main_thieu_set = set(main_results.get('thieu', pd.DataFrame({Col.CONTAINER: []}))[Col.CONTAINER])
    simple_thieu_set = simple_results.get('thieu', set())
    df_da_roi_bai = inventory_change_results.get('da_roi_bai', pd.DataFrame())
    
    df_xuat_chung_tu = pd.concat([raw_data.get(key, pd.DataFrame()) for key in config.OUTBOUND_KEYS])
    set_xuat_chung_tu = set()
    if not df_xuat_chung_tu.empty and Col.CONTAINER in df_xuat_chung_tu.columns:
        set_xuat_chung_tu = set(df_xuat_chung_tu[Col.CONTAINER])
    
    cont_roi_bai_khong_chung_tu = []
    if Col.CONTAINER in df_da_roi_bai.columns:
        cont_roi_bai_khong_chung_tu = list(set(df_da_roi_bai[Col.CONTAINER]).difference(set_xuat_chung_tu))

    def get_len(key: str) -> int:
        return len(raw_data.get(key, pd.DataFrame()))

    # Tính toán các giá trị
    khop_chuan = main_counts.get('khop_chuan', 0)
    dao_chuyen = main_counts.get('dao_chuyen_noi_bai', 0)
    sai_thong_tin = main_counts.get('sai_thong_tin', 0)
    chenh_lech_am = main_counts.get('chenh_lech_am', 0)
    chenh_lech_duong = main_counts.get('chenh_lech_duong', 0)
    van_ton = main_counts.get('van_ton', 0)
    
    # Tính TỔNG để verify với Tồn Mới
    # Công thức: Khớp + Đảo chuyển + Sai thông tin + Thừa = Tồn Mới
    tong_ket_qua = khop_chuan + dao_chuyen + sai_thong_tin + chenh_lech_duong
    
    # Gộp "Đổi F/E hợp lệ" vào "Khớp hoàn toàn" vì đây là biến động hợp lệ
    khop_hoan_toan_total = khop_chuan + main_counts.get('van_ton_ok', 0)
    
    # Chỉ hiện CẢNH BÁO nếu có lỗi thật
    van_ton_thuc_count = main_counts.get('xuat_tau_van_ton', 0)
    
    # Chỉ giữ lại các chỉ số quan trọng cho nghiệp vụ
    
    dao_chuyen_total = dao_chuyen
    
    tong_ton_bai = khop_hoan_toan_total + dao_chuyen_total + chenh_lech_duong
    
    data_rows = [
        ('Ton cu (baseline)', get_len('ton_cu')),
        ('Ton moi (thoi diem kiem tra)', get_len('ton_moi')),
        ('Tong giao dich NHAP', get_len('gate_in') + get_len('nhap_tau') + get_len('nhap_shifting')),
        ('Tong giao dich XUAT', get_len('gate_out') + get_len('xuat_tau') + get_len('xuat_shifting')),
        ('Container da roi bai', len(df_da_roi_bai)),
        ('Container moi vao bai', len(inventory_change_results.get('moi_vao_bai', pd.DataFrame()))),
        ('Roi bai khong co chung tu', len(cont_roi_bai_khong_chung_tu)),
        ('Khop hoan toan', khop_hoan_toan_total),
        ('Dao chuyen vi tri', dao_chuyen_total),
        ('Sai thong tin', sai_thong_tin),
        ('Chenh lech am', chenh_lech_am),
        ('Bien dong FE CFS (can kiem tra)', main_counts.get('bien_dong_fe', 0)),
        ('Ton bai chua co du lieu nguon', chenh_lech_duong),
        ('TONG TON BAI', get_len('ton_moi')),
    ]
    if 'ton_phat_lai' in main_counts:
        data_rows.append(('Tong ton phat lai VTOS', main_counts['ton_phat_lai']))
    
    future_moves = main_counts.get('future_moves', 0)
    suspicious_dates = main_counts.get('suspicious_dates', 0)
    if future_moves > 0:
        data_rows.append(('Ngay tuong lai (CANH BAO)', future_moves))
    if suspicious_dates > 0:
        data_rows.append(('Ngay thang dang ngo (CANH BAO)', suspicious_dates))
    
    # Thêm CẢNH BÁO nếu có lỗi
    if van_ton_thuc_count > 0:
        data_rows.insert(13, ('CANH BAO: XUAT VAN TON', van_ton_thuc_count))
    
    # Lọc bỏ các dòng có giá trị = 0 nếu muốn gọn hơn (optional)
    # data_rows = [(k, v) for k, v in data_rows if v != 0]
    
    hang_muc = [r[0] for r in data_rows]
    so_luong = [r[1] for r in data_rows]
    
    return pd.DataFrame({'Hang muc': hang_muc, 'So luong': so_luong})

# <<< NÂNG CẤP: Thêm các hàm callback để giao tiếp với GUI >>>
def run_full_reconciliation_process(input_dir: Path, output_dir: Path,
        update_status=None, update_progress=None, confirm_missing_ton_cu=None,
        period_date=None, time_slot=None, *, stock_files=None, stock_sheets=None, vtos_period=None,
        vtos_gate_window=None, vtos_gate_source=None, manual_decisions_path=None) -> Path:
    from core.pipeline import PipelineContext, ReconciliationPipeline
    from core.rc_integrity import period_for_slot
    period = {}
    if vtos_period is None and any(value is not None for value in (vtos_gate_window, vtos_gate_source, manual_decisions_path)):
        raise ValidationError("Khai báo nguồn GATE hoặc quyết định B14 cần một kỳ VTOS.")
    if vtos_period is not None:
        if (period_date is not None and period_date != vtos_period.closing.date()
                or time_slot is not None and time_slot != vtos_period.slot):
            raise ValidationError("Ngày/ca đã chọn không khớp mốc tồn cuối VTOS.")
        period = dict(run_time=vtos_period.closing, period_start=vtos_period.opening,
                      period_end=vtos_period.closing, time_slot=vtos_period.slot, vtos_period=vtos_period)
    elif period_date is not None:
        start, end = period_for_slot(period_date, time_slot)
        period = dict(run_time=end, period_start=start, period_end=end, time_slot=time_slot)
    elif time_slot is not None:
        raise ValidationError('Cần ngày đối soát khi chọn ca.')
    ctx = PipelineContext(input_dir=input_dir, output_dir=output_dir,
        update_status=update_status, update_progress=update_progress,
          confirm_missing_ton_cu=confirm_missing_ton_cu,
          stock_files=stock_files or {}, stock_sheets=stock_sheets or {}, vtos_gate_window=vtos_gate_window,
          vtos_gate_source=vtos_gate_source, manual_decisions_path=manual_decisions_path, **period)
    result = ReconciliationPipeline().run(ctx)
    if result.report_folder is None:
        raise ReconciliationError("Pipeline completed without report folder")
    return result.report_folder
