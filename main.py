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
    args = parser.parse_args()
    try:
        report = run_full_reconciliation_process(config.INPUT_DIR, config.OUTPUT_DIR, period_date=args.date, time_slot=args.slot)
        logging.info('Hoàn tất xử lý. Kiểm tra data_status trong manifest: %s', report)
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