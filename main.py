# File: main.py — @2026 v1.0
import logging
from datetime import datetime
from pathlib import Path
import sys
from tkinter import messagebox
import config
from core_logic import run_full_reconciliation_process

TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
RUN_TIME = datetime.now()
REPORT_FOLDER = config.OUTPUT_DIR / f"Report_{TIMESTAMP}"
LOG_FILE = config.LOG_DIR / f"log_{TIMESTAMP}.txt"

def setup_initial_directories():
    """Kiểm tra và tạo các thư mục cần thiết khi chương trình khởi động."""
    logging.info("Kiểm tra cấu trúc thư mục dự án...")
    required_dirs = [
        config.INPUT_DIR,
        config.OUTPUT_DIR,
        config.LOG_DIR,
        Path("BI_Dashboard")
    ]
    for dir_path in required_dirs:
        try:
            dir_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logging.error(f"Không thể tạo thư mục '{dir_path}': {e}")
            if getattr(sys, 'frozen', False):
                messagebox.showerror("Lỗi Khởi Tạo", f"Không thể tạo thư mục cần thiết:\n{dir_path}\n\nVui lòng kiểm tra quyền ghi.")
            return False
    return True
def main():
    import argparse
    parser = argparse.ArgumentParser(description='Container Reconciliation RC2')
    parser.add_argument('--date', type=lambda value: datetime.strptime(value, '%Y-%m-%d').date(), help='Ngày kết thúc kỳ, YYYY-MM-DD')
    parser.add_argument('--slot', choices=['8H', '15H'], help='Ca kết thúc; bỏ trống = kỳ nguyên ngày')
    parser.add_argument("--input-dir", type=Path, default=config.INPUT_DIR, help="Thư mục các tệp hoặc kỳ VTOS")
    parser.add_argument("--output-dir", type=Path, default=config.OUTPUT_DIR, help="Thư mục kết quả")
    parser.add_argument("--vtos-opening", help="Mốc tồn đầu VTOS, YYYY-MM-DD HH:MM")
    parser.add_argument("--vtos-closing", help="Mốc tồn cuối VTOS, YYYY-MM-DD HH:MM")
    parser.add_argument("--vtos-gate-opening", help="Mốc bắt đầu của danh sách GATE đã xuất, YYYY-MM-DD HH:MM")
    parser.add_argument("--vtos-gate-closing", help="Mốc kết thúc của danh sách GATE đã xuất, YYYY-MM-DD HH:MM")
    parser.add_argument("--vtos-gate-source", choices=("combined", "split"), help="Chọn GATE chung hoặc cặp GATE IN/OUT")
    parser.add_argument("--manual-decisions", type=Path, help="Tệp quyết định B14 đã xác nhận")
    parser.add_argument("--complete-vtos-gate-export", action="store_true",
                        help="Xác nhận GATE là danh sách VTOS đầy đủ cho cặp mốc tồn này")
    parser.add_argument("--vtos-batch", type=Path,
                        help="Tệp JSON danh sách kỳ {folder, opening, closing, complete_gate_export:true}")
    for role, label in zip(config.STOCK_SOURCE_ROLES, ('tồn cũ', 'tồn mới')):
        flag = role.replace('_', '-')
        parser.add_argument(f'--{flag}-file', help=f'Tên file {label} trong thư mục đầu vào')
        parser.add_argument(f'--{flag}-sheet', help=f'Tên chính xác của sheet {label}')
    args = parser.parse_args()
    stock_files = {role: getattr(args, f'{role}_file') for role in config.STOCK_SOURCE_ROLES
                   if getattr(args, f'{role}_file') is not None}
    stock_sheets = {role: getattr(args, f'{role}_sheet') for role in config.STOCK_SOURCE_ROLES
                    if getattr(args, f'{role}_sheet') is not None}
    try:
        from core.vtos_period import VTOSPeriod, parse_local_timestamp
        options = (args.vtos_opening, args.vtos_closing, args.complete_vtos_gate_export)
        gate_options = (args.vtos_gate_opening, args.vtos_gate_closing)
        if args.vtos_batch is not None:
            if (any(options) or any(gate_options) or args.date is not None or args.slot is not None
                    or args.vtos_gate_source is not None or args.manual_decisions is not None or stock_files or stock_sheets):
                parser.error("--vtos-batch lấy các kỳ từ JSON và không dùng kèm lựa chọn kỳ/file/trang đơn.")
            from core.batch_processor import BatchProcessor
            results = BatchProcessor(args.input_dir, args.output_dir).run_vtos_batch(args.vtos_batch)
            return 0 if all(result["success"] for result in results) else 1
        if any(options) and not all(options):
            parser.error("Kỳ VTOS cần --vtos-opening, --vtos-closing và --complete-vtos-gate-export.")
        if any(gate_options) and (not all(gate_options) or not all(options)):
            parser.error("Cần cả --vtos-gate-opening và --vtos-gate-closing cho kỳ VTOS đã xác nhận.")
        vtos_period = VTOSPeriod(*map(parse_local_timestamp, options[:2])) if all(options) else None
        gate_window = tuple(map(parse_local_timestamp, gate_options)) if all(gate_options) else None
        report = run_full_reconciliation_process(
            args.input_dir, args.output_dir, period_date=args.date, time_slot=args.slot,
            stock_files=stock_files, stock_sheets=stock_sheets, vtos_period=vtos_period, vtos_gate_window=gate_window,
            vtos_gate_source=args.vtos_gate_source, manual_decisions_path=args.manual_decisions,
        )
        logging.info('Hoàn tất xử lý. Kiểm tra data_status trong manifest: %s', report)
        if vtos_period is not None:
            from core.rc_manifest import read_manifest
            if read_manifest(report)["status"] == "REVIEW_REQUIRED":
                logging.warning("Cần xem xét kết quả VTOS trước khi chốt tồn: %s", report)
                return 3
        return 0
    except Exception:
        logging.exception('Đối soát thất bại hoặc chưa hoàn tất.')
        return 1

if __name__ == "__main__":
    log_folder = Path("logs")
    log_folder.mkdir(exist_ok=True)
    log_file = log_folder / "app_log.txt"

    # Configure root logger
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    
    # Format
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    # Handler 1: File (OVERWRITE mode - only keep latest run)
    file_handler = logging.FileHandler(log_file, mode='w', encoding='utf-8')
    file_handler.setFormatter(formatter)
    
    # Handler 2: Console
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    # Clear existing handlers to avoid duplicates if called multiple times
    if logger.hasHandlers():
        logger.handlers.clear()


    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    if not setup_initial_directories():
        sys.exit(1)

    sys.exit(main())
