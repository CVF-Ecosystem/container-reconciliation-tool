# File: app_gui.py
"""
Main GUI Application - V5.7
Auto-creates data_input, data_output, logs folders
Refactored: Các dialog được tách ra module gui/
"""

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog
import logging
from pathlib import Path
import os
from datetime import datetime
import queue
import threading
import configparser
import subprocess
import sys
import webbrowser

try:
    import ttkbootstrap as ttkb
    from ttkbootstrap.constants import *
except ImportError:
    messagebox.showerror("Lỗi Thiếu Thư Viện", "Thư viện 'ttkbootstrap' chưa được cài đặt.\nVui lòng chạy: pip install ttkbootstrap")
    sys.exit()

try:
    import config
    from core.rc_publish import current_publication
    from core.vtos_period import VTOSPeriod, parse_local_timestamp
    from core_logic import run_full_reconciliation_process
    from core.batch_processor import BatchProcessor, get_available_dates, group_files_by_date
    from utils.exceptions import ValidationError
    from utils.gui_translator import gui_translator, t, register_language_callback
    
    # Import từ module gui
    from gui import (
        TextHandler, 
        AppearanceDialog, 
        SettingsDialog, 
        ExportDialog,
        HangTauExportDialog,
        BatchModeDialog,
        CompareFilesDialog
    )
except ImportError as e:
    messagebox.showerror("Lỗi Khởi Tạo", f"Không thể import các module cần thiết:\n{e}")
    sys.exit()

# Settings file in same directory as EXE/script
SETTINGS_FILE = config.GUI_SETTINGS_FILE
CARRIER_REPORT_REASONS = {
    "CARRIER_SCHEDULE_UNVERIFIED": "chưa xác nhận giờ báo cáo",
    "GATE_COVERAGE_UNCONFIRMED": "chưa xác nhận khung giờ xuất Gate",
    "MANUAL_STOCK_PENDING": "cần xử lý và chốt tồn B14",
    "INCOMPLETE_GATE_COVERAGE": "thiếu dữ liệu Gate cho khung giờ báo cáo",
    "AMBIGUOUS_GATE_COVERAGE": "dữ liệu Gate chồng lấn hoặc trùng dòng nguồn",
    "UNRESOLVED_REPORT_BOUNDARY": "có giao dịch đúng mốc giờ chưa xác nhận cách tính",
    "MATCHING_STOCK_MISSING": "thiếu tồn bãi tại mốc chốt",
    "UNRESOLVED_CARRIER_ROWS": "có giao dịch chưa xác định được hãng",
}


class VTOSPeriodDialog(simpledialog.Dialog):
    """Collect stock snapshot times and any separately declared Gate export window."""

    def body(self, master):
        ttkb.Label(master, text="Nhập giờ địa phương theo mẫu YYYY-MM-DD HH:MM. Kỳ chốt lúc 08:00 hoặc 15:00.",
                   wraplength=440).grid(row=0, columnspan=2, sticky="w", pady=(0, 8))
        self.opening = ttkb.Entry(master, width=24)
        self.closing = ttkb.Entry(master, width=24)
        for row, (label, entry) in enumerate((("Mốc tồn đầu", self.opening), ("Mốc tồn cuối", self.closing)), 1):
            ttkb.Label(master, text=label).grid(row=row, column=0, sticky="w", padx=(0, 14), pady=4)
            entry.grid(row=row, column=1, sticky="w", pady=4)
        self.complete_gate = tk.BooleanVar(master, value=False)
        ttkb.Checkbutton(master, text="Tôi xác nhận danh sách Gate In/Out xuất từ VTOS đầy đủ cho kỳ này.",
                         variable=self.complete_gate).grid(row=3, columnspan=2, sticky="w", pady=(10, 4))

        ttkb.Separator(master).grid(row=4, columnspan=2, sticky="ew", pady=8)
        ttkb.Label(master, text=("Để lập báo cáo hãng, nhập cả hai mốc giờ đã chọn khi xuất tệp Gate In/Out trên VTOS. "
                                 "Có thể để trống để tiếp tục đối soát tồn."),
                   wraplength=440).grid(row=5, columnspan=2, sticky="w", pady=(0, 4))
        self.gate_opening = ttkb.Entry(master, width=24)
        self.gate_closing = ttkb.Entry(master, width=24)
        for row, (label, entry) in enumerate((("Gate từ", self.gate_opening), ("Gate đến", self.gate_closing)), 6):
            ttkb.Label(master, text=label).grid(row=row, column=0, sticky="w", padx=(0, 14), pady=4)
            entry.grid(row=row, column=1, sticky="w", pady=4)
        self.source_folder = Path(config.INPUT_DIR)
        self.source_label = tk.StringVar(value=str(self.source_folder))
        ttkb.Button(master, text="Chọn thư mục kỳ VTOS…", command=self.choose_folder).grid(row=8, column=0, sticky="w")
        ttkb.Label(master, textvariable=self.source_label, wraplength=270).grid(row=8, column=1, sticky="w")
        self.manual_decisions_path = None
        self.decision_label = tk.StringVar(value="Chưa chọn tệp quyết định")
        ttkb.Button(master, text="Chọn quyết định B14…", command=self.choose_decisions).grid(row=9, column=0, sticky="w")
        ttkb.Label(master, textvariable=self.decision_label, wraplength=240).grid(row=9, column=1)
        self.gate_sources = {"Tự nhận diện": None, "GATE chung": "combined", "GATE IN và GATE OUT": "split"}
        self.gate_choice = tk.StringVar(value="Tự nhận diện")
        ttkb.Label(master, text="Danh sách GATE").grid(row=10, column=0, sticky="w")
        ttkb.Combobox(master, textvariable=self.gate_choice, values=list(self.gate_sources), state="readonly").grid(row=10, column=1)
        return self.opening

    def choose_folder(self):
        folder = filedialog.askdirectory(parent=self, initialdir=str(self.source_folder), mustexist=True)
        if folder:
            self.source_folder = Path(folder)
            self.source_label.set(str(self.source_folder))

    def choose_decisions(self):
        path = filedialog.askopenfilename(parent=self, filetypes=[("Bản sao báo cáo B14", "*.xlsx"), ("Quyết định B14 JSON", "*.json")])
        if path:
            self.manual_decisions_path = Path(path)
            self.decision_label.set(Path(path).name)

    def buttonbox(self):
        buttons = ttkb.Frame(self)
        ttkb.Button(buttons, text="Chạy đối soát", command=self.ok, bootstyle=SUCCESS).pack(side=tk.LEFT, padx=5)
        ttkb.Button(buttons, text="Hủy", command=self.cancel).pack(side=tk.LEFT, padx=5)
        buttons.pack(pady=(0, 10))
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def validate(self):
        try:
            if not self.complete_gate.get():
                raise ValidationError("Xác nhận đã có danh sách Gate In/Out đầy đủ cho kỳ này hoặc chọn Hủy.")
            period = VTOSPeriod(
                parse_local_timestamp(self.opening.get().strip()),
                parse_local_timestamp(self.closing.get().strip()),
            )
            gate_start, gate_end = self.gate_opening.get().strip(), self.gate_closing.get().strip()
            gate_window = None
            if gate_start or gate_end:
                if not gate_start or not gate_end:
                    raise ValidationError("Nhập cả hai mốc Gate hoặc để trống cả hai ô.")
                gate_start, gate_end = parse_local_timestamp(gate_start), parse_local_timestamp(gate_end)
                if gate_end <= gate_start:
                    raise ValidationError("Mốc kết thúc xuất Gate phải sau mốc bắt đầu.")
                if gate_end > period.closing:
                    raise ValidationError("Mốc kết thúc xuất Gate phải trước hoặc đúng mốc tồn cuối.")
                gate_window = (gate_start, gate_end)
            self.result = period, gate_window
        except ValidationError as error:
            messagebox.showerror("Kiểm tra kỳ VTOS", str(error), parent=self)
            return False
        return True


class App(ttkb.Window):
    """Main Application Window"""
    
    def __init__(self):
        # V5.0: Load saved theme
        saved_theme = self._load_saved_theme()
        super().__init__(themename=saved_theme)
        self.title(f"Inventory Reconciliation Tool V{config.APP_VERSION}")
        self.geometry("950x650")
        self.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        self.latest_report_folder = None
        self.log_queue = queue.Queue()
        self.processor_thread = None
        self.streamlit_process = None
        self.settings_window = None
        self.scheduler = None
        
        self.create_widgets()
        self.setup_logging()
        self.setup_keyboard_shortcuts()
        self.run_health_check()
        self.start_scheduler()
        
        # V5.0: Register language callback for live UI updates
        register_language_callback(self.update_language)
        self.after(100, self.process_log_queue)
    
    def _load_saved_theme(self):
        """V5.0: Load theme from settings file."""
        try:
            config_parser = configparser.ConfigParser()
            if SETTINGS_FILE.exists():
                config_parser.read(SETTINGS_FILE)
                return config_parser.get('Appearance', 'theme', fallback='litera')
        except:
            pass
        return 'litera'
    
    def start_scheduler(self):
        """V5.0: Start the background scheduler."""
        try:
            from utils.scheduler import TaskScheduler
            
            self.scheduler = TaskScheduler()
            self.scheduler.set_callback(self.run_scheduled_reconciliation)
            self.scheduler.start()
        except Exception as e:
            logging.warning(f"Could not start scheduler: {e}")
    
    def run_scheduled_reconciliation(self):
        """V5.0: Run reconciliation from scheduler (all available dates)."""
        logging.info("[Scheduler] Running scheduled reconciliation...")
        try:
            processor = BatchProcessor(config.INPUT_DIR, config.OUTPUT_DIR)
            processor.scan_files()
            dates = processor.get_available_dates()
            
            if dates:
                results = processor.run_batch(dates)
                success = sum(1 for r in results if r.get('success'))
                logging.info(f"[Scheduler] Completed: {success}/{len(dates)} days processed")
            else:
                logging.warning("[Scheduler] No dates found to process")
        except Exception as e:
            logging.error(f"[Scheduler] Failed: {e}")
    
    def setup_keyboard_shortcuts(self):
        """V5.0: Setup keyboard shortcuts for quick actions."""
        self.bind('<F5>', lambda e: self.open_excel_import())
        self.bind('<Control-r>', lambda e: self.open_excel_import())
        self.bind('<Control-R>', lambda e: self.open_excel_import())
        self.bind('<Control-o>', lambda e: self.open_output_folder())
        self.bind('<Control-O>', lambda e: self.open_output_folder())
        self.bind('<Control-d>', lambda e: self.open_web_dashboard())
        self.bind('<Control-D>', lambda e: self.open_web_dashboard())
        self.bind('<Control-e>', lambda e: self.open_export_dialog())
        self.bind('<Control-E>', lambda e: self.open_export_dialog())
        self.bind('<F1>', lambda e: self.show_shortcuts_help())
        
        logging.info("[Shortcuts] Keyboard shortcuts enabled. Press F1 for help.")
    
    def show_shortcuts_help(self):
        """Show keyboard shortcuts help dialog."""
        help_text = """⌨️ KEYBOARD SHORTCUTS

F5 / Ctrl+R    Nhập Excel
Ctrl+O         Open Latest Report
Ctrl+D         Open Web Dashboard
Ctrl+E         Export Data
F1             Show this help
"""
        messagebox.showinfo("Keyboard Shortcuts", help_text)
    
    def update_language(self):
        """V5.0: Update all button texts when language changes (live switching)."""
        try:
            self.batch_button.config(text=t("gui_import_excel"))
            self.open_report_button.config(text=t("gui_open_latest_report"))
            self.open_bi_button.config(text=t("gui_open_bi_dashboard"))
            self.open_web_button.config(text=t("gui_open_web_dashboard"))
            self.export_button.config(text=t("gui_export_data"))
            self.compare_button.config(text=t("gui_compare_files"))
            self.clear_data_button.config(text=t("gui_clear_data"))
            self.settings_button.config(text=t("gui_settings"))
            self.appearance_button.config(text=t("gui_appearance"))
            
            if self.log_frame.winfo_viewable():
                self.log_button.config(text=t("gui_hide_log"))
            else:
                self.log_button.config(text=t("gui_show_log"))
            
            self.footer_label.config(text=t("gui_developed_by", "Tien-Tan Thuan Port", config.APP_VERSION, config.APP_YEAR))
            
            logging.info(f"[Language] UI updated to: {gui_translator.get_language()}")
        except Exception as e:
            logging.warning(f"[Language] Could not update UI: {e}")
    
    def run_health_check(self):
        """V5.0: Run health checks on startup with visual feedback."""
        try:
            from utils.health_check import run_all_health_checks, log_health_results
            
            all_passed, results = run_all_health_checks(config.INPUT_DIR, config.OUTPUT_DIR)
            log_health_results(results)
            
            passed_count = sum(1 for r in results if r.passed)
            total_count = len(results)
            
            if not all_passed:
                critical_failures = [r for r in results if not r.passed and r.critical]
                if critical_failures:
                    msg = "Phát hiện vấn đề khi khởi động:\n\n"
                    for r in critical_failures:
                        msg += f"❌ {r.name}: {r.message}\n"
                    msg += "\nỨng dụng vẫn có thể chạy nhưng có thể gặp lỗi."
                    messagebox.showwarning("Health Check Warning", msg)
                    self.status_label.config(text=f"⚠️ Health Check: {passed_count}/{total_count} passed")
                    self.status_icon.config(text="⚠️")
            else:
                self.status_label.config(text=f"✅ Ready - Health Check: {passed_count}/{total_count} OK")
                self.status_icon.config(text="✅")
                logging.info(f"[Health] All {total_count} startup checks passed ✅")
        except Exception as e:
            logging.warning(f"[Health] Could not run health checks: {e}")
            self.status_label.config(text="Ready...")

    def setup_logging(self):
        # Use config.LOG_DIR which is relative to EXE location
        log_folder = config.LOG_DIR
        log_folder.mkdir(parents=True, exist_ok=True)
        log_file = log_folder / f"gui_log_{datetime.now().strftime('%Y%m%d')}.txt"
        
        logging.basicConfig(
            force=True,
            level=logging.INFO, 
            format='%(asctime)s - %(levelname)s: %(message)s',
            handlers=[
                logging.FileHandler(log_file, encoding='utf-8'),
                *([logging.StreamHandler()] if sys.stderr is not None else [])
            ]
        )
        
        text_handler = TextHandler(self.log_queue)
        text_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s: %(message)s', datefmt='%H:%M:%S'))
        logging.getLogger().addHandler(text_handler)
        logging.info("Ứng dụng đã khởi động.")

    def process_log_queue(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log_text_widget.config(state=tk.NORMAL)
                self.log_text_widget.insert(tk.END, msg + "\n")
                self.log_text_widget.see(tk.END)
                self.log_text_widget.config(state=tk.DISABLED)
        except queue.Empty:
            pass
        finally:
            self.after(100, self.process_log_queue)

    def create_widgets(self):
        main_frame = ttkb.Frame(self, padding="15")
        main_frame.pack(expand=True, fill=tk.BOTH)
        main_frame.columnconfigure(0, weight=1)
        main_frame.rowconfigure(2, weight=1)
        
        # Status frame
        status_frame = ttkb.Frame(main_frame)
        status_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        status_frame.columnconfigure(1, weight=1)
        
        self.status_icon = ttkb.Label(status_frame, text="✅", font=("Segoe UI Symbol", 14))
        self.status_icon.grid(row=0, column=0, padx=(0, 10))
        
        self.status_label = ttkb.Label(status_frame, text="Ready...", font=("Segoe UI", 12, "bold"))
        self.status_label.grid(row=0, column=1, sticky="w")
        
        self.progress_bar = ttkb.Progressbar(status_frame, orient="horizontal", mode="indeterminate")
        self.progress_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.progress_bar.grid_remove()
        
        # Button frame - Row 1
        button_frame = ttkb.Frame(main_frame)
        button_frame.grid(row=1, column=0, pady=(10, 20), sticky="w")
        
        self.batch_button = ttkb.Button(button_frame, text=t("gui_import_excel"), command=self.open_excel_import, width=22, bootstyle=PRIMARY)
        self.batch_button.pack(side=tk.LEFT, padx=5)
        
        self.open_report_button = ttkb.Button(button_frame, text=t("gui_open_latest_report"), command=self.open_output_folder, width=22, bootstyle=SECONDARY)
        self.open_report_button.pack(side=tk.LEFT, padx=5)
        
        self.open_bi_button = ttkb.Button(button_frame, text=t("gui_open_bi_dashboard"), command=self.open_bi_dashboard, width=22, bootstyle=SUCCESS)
        self.open_bi_button.pack(side=tk.LEFT, padx=5)
        
        self.open_web_button = ttkb.Button(button_frame, text=t("gui_open_web_dashboard"), command=self.open_web_dashboard, width=25, bootstyle=INFO)
        self.open_web_button.pack(side=tk.LEFT, padx=5)
        
        # Row 2: Secondary buttons
        button_frame2 = ttkb.Frame(main_frame)
        button_frame2.grid(row=2, column=0, pady=(0, 10), sticky="w")
        main_frame.rowconfigure(3, weight=1)
        
        self.export_button = ttkb.Button(button_frame2, text=t("gui_export_data"), command=self.open_export_dialog, width=20, bootstyle=(WARNING, OUTLINE))
        self.export_button.pack(side=tk.LEFT, padx=5)
        
        self.compare_button = ttkb.Button(button_frame2, text=t("gui_compare_files"), command=self.open_compare_dialog, width=20, bootstyle=(INFO, OUTLINE))
        self.compare_button.pack(side=tk.LEFT, padx=5)
        
        self.clear_data_button = ttkb.Button(button_frame2, text=t("gui_clear_data"), command=self.clear_data, width=20, bootstyle=(DANGER, OUTLINE))
        self.clear_data_button.pack(side=tk.LEFT, padx=5)

        # Log frame
        self.log_frame = ttkb.LabelFrame(main_frame, text="Activity Log")
        self.log_frame.grid(row=3, column=0, sticky="nsew")
        self.log_frame.grid_remove()
        self.log_frame.columnconfigure(0, weight=1)
        self.log_frame.rowconfigure(0, weight=1)

        self.log_inner_frame = ttkb.Frame(self.log_frame, padding=10)
        self.log_inner_frame.grid(row=0, column=0, sticky="nsew")
        self.log_inner_frame.columnconfigure(0, weight=1)
        self.log_inner_frame.rowconfigure(0, weight=1)
        
        self.log_text_widget = scrolledtext.ScrolledText(self.log_inner_frame, wrap=tk.WORD, font=("Consolas", 9))
        self.log_text_widget.grid(row=0, column=0, sticky="nsew")
        self.log_text_widget.config(state=tk.DISABLED)
        
        # Footer frame
        footer_frame = ttkb.Frame(main_frame, padding=(0, 10))
        footer_frame.grid(row=4, column=0, sticky="ew")
        footer_frame.columnconfigure(2, weight=1)
        
        self.settings_button = ttkb.Button(footer_frame, text=t("gui_settings"), command=self.open_settings_window, width=15, bootstyle=(DARK, OUTLINE))
        self.settings_button.grid(row=0, column=0, sticky="w", padx=(0, 5))
        
        self.appearance_button = ttkb.Button(footer_frame, text=t("gui_appearance"), command=self.open_appearance_dialog, width=15, bootstyle=(INFO, OUTLINE))
        self.appearance_button.grid(row=0, column=1, sticky="w")
        
        self.log_button = ttkb.Button(footer_frame, text=t("gui_show_log"), command=self.toggle_log, width=15, bootstyle=(INFO, OUTLINE))
        self.log_button.grid(row=0, column=3, sticky="e")
        
        footer_text = t("gui_developed_by", "Tien-Tan Thuan Port", config.APP_VERSION, config.APP_YEAR)
        self.footer_label = ttkb.Label(footer_frame, text=footer_text, font=("Segoe UI", 8))
        self.footer_label.grid(row=0, column=2, sticky="e", padx=20)

    def toggle_log(self):
        if self.log_frame.winfo_viewable():
            self.log_frame.grid_remove()
            self.log_button.config(text="📝 Show Log")
        else:
            self.log_frame.grid()
            self.log_button.config(text="📝 Hide Log")

    def open_settings_window(self):
        if self.settings_window and self.settings_window.winfo_exists():
            self.settings_window.lift()
            return
        self.settings_window = SettingsDialog(self)
    
    def open_appearance_dialog(self):
        """V5.0: Open Appearance dialog for Theme and Language."""
        AppearanceDialog(self)
    
    def open_export_dialog(self):
        """Mở dialog Export Data"""
        ExportDialog(self)
    
    def open_excel_import(self):
        from gui.excel_import_dialog import ExcelImportDialog
        current = getattr(self, "excel_import_window", None)
        if current is not None and current.winfo_exists():
            current.show()
            return
        self.excel_import_window = ExcelImportDialog(self, config.OUTPUT_DIR)

    def open_batch_dialog(self):
        """Mở dialog Batch Mode"""
        BatchModeDialog(self)

    def open_vtos_batch_dialog(self):
        BatchModeDialog(self, vtos=True)
    
    def open_compare_dialog(self):
        """V5.4: Mở dialog So sánh File (App vs TOS)"""
        CompareFilesDialog(self)
    
    def open_bi_dashboard(self):
        """BI Dashboard - Coming Soon (waiting for .pbix file)."""
        result = messagebox.askyesno(
            t("gui_bi_title"),
            t("gui_bi_message"),
            icon='info'
        )
        if result:
            try:
                output_dir = config.OUTPUT_DIR
                if output_dir.exists():
                    os.startfile(str(output_dir))
                    logging.info("Opened data folder for BI")
            except Exception as e:
                logging.error(f"Error opening folder: {e}")
    
    def open_output_folder(self):
        """Mở thư mục của kết quả đang được dùng."""
        try:
            output_dir = config.OUTPUT_DIR
            
            staff = getattr(self, "latest_staff_report", None)
            if staff and Path(staff).is_file():
                os.startfile(str(staff))
                return
            from core.excel_import_run import STAFF_REPORTS_DIR
            reports = output_dir / STAFF_REPORTS_DIR
            if reports.is_dir():
                os.startfile(str(reports))
                return
            publication = current_publication(output_dir)
            if publication is not None:
                os.startfile(str(publication.report_folder))
                logging.info("Đã mở báo cáo công bố %s", publication.run_id)
            elif output_dir.exists():
                os.startfile(str(output_dir))
                logging.info("Đã mở thư mục kết quả cũ chưa có mã lần chạy đã công bố")
            else:
                messagebox.showwarning(
                    "Không tìm thấy báo cáo",
                    "Chưa có báo cáo nào được tạo.\nVui lòng chạy đối soát trước.",
                )
        except Exception as e:
            logging.error(f"Lỗi mở folder: {e}")
            messagebox.showerror("Lỗi", f"Không thể mở folder:\n{e}")

    def clear_data(self):
        messagebox.showwarning('Bảo toàn lịch sử', 'RC2 không xóa output tự động. Sao lưu toàn bộ data_output, đóng ứng dụng rồi để người quản trị xử lý thư mục lưu trữ.')

    def start_vtos_reconciliation(self):
        if self.processor_thread and self.processor_thread.is_alive():
            messagebox.showwarning("Đang xử lý", "Một lần chạy khác đang thực hiện.", parent=self)
            return
        dialog = VTOSPeriodDialog(self, title="Đối soát một kỳ VTOS")
        period_selection = dialog.result
        if period_selection is None:
            return
        self.recon_date = self.recon_slot = None
        self.vtos_input_dir = getattr(dialog, "source_folder", config.INPUT_DIR)
        self.vtos_gate_source = dialog.gate_sources[dialog.gate_choice.get()] if hasattr(dialog, "gate_choice") else None
        self.manual_decisions_path = getattr(dialog, "manual_decisions_path", None)
        self.vtos_period, self.vtos_gate_window = period_selection
        self.set_gui_state(processing=True)
        self.start_stock_processing({}, {})

    def start_reconciliation(self):
        if self.processor_thread and self.processor_thread.is_alive():
            messagebox.showwarning('Đang xử lý', 'Một lần chạy khác đang thực hiện.')
            return
        from datetime import datetime
        day = simpledialog.askstring('Kỳ đối soát', 'Ngày kết thúc kỳ (dd-mm-yyyy). Bỏ trống = chỉ xem trước.', parent=self)
        if day is None:
            return
        self.recon_date = None
        self.recon_slot = None
        self.vtos_period = None
        self.manual_decisions_path = None
        self.vtos_gate_window = None
        if day.strip():
            try:
                self.recon_date = datetime.strptime(day.strip(), '%d-%m-%Y').date()
            except ValueError:
                messagebox.showerror('Ngày không hợp lệ', 'Nhập đúng dd-mm-yyyy.')
                return
            slot = simpledialog.askstring('Ca đối soát', 'Nhập 8H, 15H hoặc FULL (08h hôm trước đến 08h hôm nay).', parent=self)
            if slot is None:
                return
            slot = slot.strip().upper()
            if slot not in ('8H','15H','FULL'):
                messagebox.showerror('Ca không hợp lệ', 'Chọn 8H, 15H hoặc FULL.')
                return
            self.recon_slot = None if slot == 'FULL' else slot
            from core.rc_integrity import period_for_slot
            start, end = period_for_slot(self.recon_date, self.recon_slot)
            if not messagebox.askyesno('Xác nhận kỳ', f'Xác nhận TỒN CŨ tại {start}, TỒN MỚI tại {end}, và file giao dịch thuộc kỳ này?'):
                return
        self.set_gui_state(processing=True)
        self.start_stock_processing({}, {})

    def start_stock_processing(self, stock_files, stock_sheets):
        self.processor_thread = threading.Thread(
            target=self.processing_worker, args=(stock_files, stock_sheets), daemon=True,
        )
        self.processor_thread.start()

    def processing_worker(self, stock_files=None, stock_sheets=None):
        stock_files = {} if stock_files is None else stock_files
        stock_sheets = {} if stock_sheets is None else stock_sheets
        try:
            self.latest_report_folder = run_full_reconciliation_process(
                getattr(self, "vtos_input_dir", config.INPUT_DIR) if getattr(self, "vtos_period", None) else config.INPUT_DIR,
                config.OUTPUT_DIR, period_date=self.recon_date, time_slot=self.recon_slot,
                stock_files=stock_files, stock_sheets=stock_sheets, vtos_period=getattr(self, "vtos_period", None),
                vtos_gate_window=getattr(self, "vtos_gate_window", None),
                **({"vtos_gate_source": self.vtos_gate_source} if getattr(self, "vtos_gate_source", None) and getattr(self, "vtos_period", None) else {}),
                **({"manual_decisions_path": self.manual_decisions_path} if getattr(self, "manual_decisions_path", None) else {}),
            )
            self.after(0, self.on_finished)
        except ValidationError as error:
            role = error.details.get("role")
            reason = error.details.get("source_reason")
            candidates = error.details.get("candidates")
            if (role in config.STOCK_SOURCE_ROLES and candidates
                    and reason in {"AMBIGUOUS_SOURCE_ROLE", "AMBIGUOUS_STOCK_SHEET"}):
                self.after(0, self.choose_stock_source, error, stock_files, stock_sheets)
            else:
                logging.exception("Dữ liệu đối soát không hợp lệ")
                self.after(0, self.on_error, str(error))
        except Exception as e:
            logging.error(f"Lỗi nghiêm trọng trong quá trình xử lý: {e}", exc_info=True)
            self.after(0, self.on_error, str(e))

    def choose_stock_source(self, error, stock_files, stock_sheets):
        role = error.details["role"]
        candidates = error.details["candidates"]
        is_sheet = error.details["source_reason"] == "AMBIGUOUS_STOCK_SHEET"
        label = "tồn cũ" if role == "ton_cu" else "tồn mới"
        title = f"Chọn trang {label}" if is_sheet else f"Chọn tệp {label}"
        if is_sheet:
            title += f" trong {error.details['file']}"
        options = "\n".join(f"{index}. {name}" for index, name in enumerate(candidates, 1))
        choice = simpledialog.askinteger(
            title, f"{options}\n\nNhập số thứ tự của lựa chọn.", minvalue=1, maxvalue=len(candidates), parent=self,
        )
        if choice is None:
            self.set_gui_state(processing=False)
            return
        if is_sheet:
            stock_sheets[role] = candidates[choice - 1]
        else:
            stock_files[role] = candidates[choice - 1]
        self.start_stock_processing(stock_files, stock_sheets)

    def on_finished(self):
        import json
        self.set_gui_state(processing=False)
        manifest = json.loads((self.latest_report_folder / 'run_manifest.json').read_text(encoding='utf-8'))
        status = manifest.get('data_status', 'REVIEW_REQUIRED')
        msg = f"Trạng thái: {status}\nBáo cáo: {self.latest_report_folder}\nEmail tự động tắt."
        blocked_carriers = []
        for carrier, report in manifest.get('carrier_reports', {}).items():
            if report['status'] == 'BLOCKED':
                reasons = ", ".join(CARRIER_REPORT_REASONS.get(reason, reason) for reason in report['reasons'])
                missing = report.get('missing_intervals', [])
                intervals = ", ".join(f"{start.replace('T', ' ')} đến {end.replace('T', ' ')}" for start, end in missing)
                detail = f"\n  Thiếu từ {intervals}" if intervals else ""
                blocked_carriers.append(f"• {carrier} ({reasons}){detail}")
        manual = manifest.get("vtos_period", {}).get("manual_reconciliation", {})
        if manual.get("status") == "PENDING":
            msg += ("\n\nMở bản sao của 2. TON_BAI_CHUAN.xlsx. Xem chứng từ ở B14_Evidence, điền action và reason trong B14_Cases."
                    "\nKEEP_REPLAY = giữ tồn tính, USE_VTOS = dùng dòng tồn VTOS, EXCLUDE = loại mã khỏi tồn."
                    "\nChạy lại cùng kỳ và chọn bản sao đã điền qua nút Chọn quyết định B14.")
        if blocked_carriers:
            msg += "\n\nBáo cáo hãng cần xác minh:\n" + "\n".join(blocked_carriers)
        if not blocked_carriers and status == 'NO_KNOWN_EXCEPTION' and manifest.get('status') == 'SUCCESS':
            messagebox.showinfo('Đã xử lý (chưa phê duyệt nghiệp vụ)', msg)
        else:
            messagebox.showwarning('Cần xác minh / xem trước', msg)

    def on_error(self, error_message):
        self.set_gui_state(processing=False)
        messagebox.showerror("Error", f"An error occurred during processing:\n\n{error_message}")

    def set_gui_state(self, processing: bool):
        state = tk.DISABLED if processing else tk.NORMAL
        self.batch_button.config(state=state)
        self.settings_button.config(state=state)
        
        if processing:
            self.status_icon.config(text="🔄")
            self.status_label.config(text="Processing... Please wait.")
            self.progress_bar.grid()
            self.progress_bar.start(10)
        else:
            self.progress_bar.stop()
            self.progress_bar.grid_remove()
            self.status_icon.config(text="✅")
            self.status_label.config(text="Ready...")

    def open_web_dashboard(self):
        if getattr(sys, "frozen", False):
            messagebox.showinfo(
                "Web Dashboard",
                "Dashboard chạy riêng từ thư mục mã nguồn.\n"
                "Mở terminal tại đó và chạy: python -m streamlit run app.py",
            )
            return
        if self.streamlit_process and self.streamlit_process.poll() is None:
            logging.info("Web Dashboard đã đang chạy. Mở lại trình duyệt.")
            webbrowser.open("http://localhost:8501", new=2)
            return
        
        logging.info("Đang khởi chạy Web Dashboard...")
        try:
            app_path = Path(__file__).parent / 'app.py'
            command = [sys.executable, "-m", "streamlit", "run", str(app_path), "--server.headless", "true"]
            self.streamlit_process = subprocess.Popen(command)
            self.after(3000, lambda: webbrowser.open("http://localhost:8501", new=2))
        except Exception as e:
            logging.error(f"Lỗi khi khởi chạy dashboard: {e}")
            messagebox.showerror("Lỗi", f"Không thể khởi chạy Web Dashboard.\nLỗi: {e}")

    def on_closing(self):
        importer = getattr(self, "excel_import_window", None)
        if importer is not None and importer.winfo_exists() and importer.busy:
            messagebox.showinfo("Đang đối soát", "Đóng cửa sổ Nhập Excel để tiếp tục chạy trong nền. "
                                "Có thể thoát chương trình sau khi báo cáo hoàn tất.", parent=self)
            return
        if self.streamlit_process:
            self.streamlit_process.terminate()
            self.streamlit_process.wait()
        if self.processor_thread and self.processor_thread.is_alive():
            if not messagebox.askyesno("Exit", "A process is running. Are you sure you want to exit?"):
                return
        self.destroy()


if __name__ == "__main__":
    if not hasattr(config, 'APP_VERSION'):
        config.APP_VERSION = "1.0"
    app = App()
    app.mainloop()
