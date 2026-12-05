# File: gui/batch_dialog.py
"""Dialog xử lý batch nhiều ngày"""

import tkinter as tk
from tkinter import filedialog, messagebox
import logging
from pathlib import Path
from datetime import datetime
import threading
import os
import configparser
import time

try:
    import ttkbootstrap as ttkb
    from ttkbootstrap.constants import *
except ImportError:
    pass

import config
from core.batch_processor import BatchProcessor, extract_date_from_filename, extract_date_slot_from_filename, DateSlot, format_slot_chain_validation_message
from utils.gui_translator import t
from utils.gui_translator import t


class BatchModeDialog(ttkb.Toplevel):
    """Dialog để xử lý batch nhiều ngày"""
    
    def __init__(self, parent, *, vtos=False):
        super().__init__(parent)
        self.title("Đối soát nhiều kỳ VTOS" if vtos else t("gui_batch_title"))
        if not vtos:
            self.geometry("750x680")
        self.transient(parent)
        self.parent_app = parent
        self.processor = None
        self.vtos = vtos
        self.vtos_config_path = None
        self.batch_running = False
        self.selected_slots = []  # V5.1: Lí DateSlot thay vì date
        self.slot_vars = {}  # {DateSlot: BooleanVar}
        self.protocol("WM_DELETE_WINDOW", self.close_dialog)
        self.create_widgets()
        if vtos:
            self.wait_visibility()
            self.grab_set()
        else:
            self.scan_files()
    
    def create_widgets(self):
        main_frame = ttkb.Frame(self, padding=15)
        main_frame.pack(expand=True, fill=tk.BOTH)
        btn_frame = ttkb.Frame(main_frame)
        
        if self.vtos:
            # Reserve the action row before the content can grow around a long path.
            btn_frame.pack(side=tk.BOTTOM, fill="x", pady=10)
            self.create_vtos_input(main_frame)
        else:
            self.create_date_input(main_frame)

        # Summary
        self.summary_label = ttkb.Label(main_frame, text="", font=("Segoe UI", 9), bootstyle="info", wraplength=685)
        self.summary_label.pack(anchor="w", pady=5)
        
        # Progress
        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttkb.Progressbar(main_frame, variable=self.progress_var, maximum=100)
        self.progress_bar.pack(fill="x", pady=10)
        
        # Status
        self.status_label = ttkb.Label(main_frame, text=t("gui_batch_ready"), font=("Segoe UI", 10))
        self.status_label.pack(anchor="w")
        
        if self.vtos:
            self.browse_btn = ttkb.Button(btn_frame, text="Chọn tệp JSON…", command=self.choose_vtos_config)
            self.browse_btn.pack(side="left", padx=3)
            self.run_btn = ttkb.Button(btn_frame, text="Chạy đối soát", command=self.run_vtos_batch,
                                      state=tk.DISABLED, bootstyle=SUCCESS)
            self.run_btn.pack(side="left", padx=3)
            ttkb.Button(btn_frame, text="Đóng", command=self.close_dialog).pack(side="right", padx=3)
            return

        btn_frame.pack(fill="x", pady=10)
        self.run_btn = ttkb.Button(btn_frame, text="▶ Chạy Xử Lý", command=self.run_batch, width=15, bootstyle=SUCCESS)
        self.run_btn.pack(side="left", padx=3)
        
        # Other buttons
        self.browse_btn = ttkb.Button(btn_frame, text="🔄 Quét lại", command=self.scan_files, width=11, bootstyle=INFO)
        self.browse_btn.pack(side="left", padx=3)
        ttkb.Button(btn_frame, text="☑ Chọn tất cả", command=self.select_all, width=13, bootstyle=SECONDARY).pack(side="left", padx=3)
        ttkb.Button(btn_frame, text="✕ Bỏ chọn", command=self.deselect_all, width=11, bootstyle=(SECONDARY, OUTLINE)).pack(side="left", padx=3)

    def create_date_input(self, master):
        ttkb.Label(master, text=t("gui_batch_header"), font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0, 10))
        ttkb.Label(master, text=t("gui_batch_logic"), font=("Segoe UI", 9)).pack(anchor="w")
        dates_frame = ttkb.LabelFrame(master, text=t("gui_batch_dates_found"), padding=10)
        dates_frame.pack(fill="both", expand=True, pady=10)
        canvas = tk.Canvas(dates_frame, highlightthickness=0)
        scrollbar = ttkb.Scrollbar(dates_frame, orient="vertical", command=canvas.yview)
        self.checkbox_frame = ttkb.Frame(canvas)
        self.checkbox_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.checkbox_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def create_vtos_input(self, master):
        ttkb.Label(master, text="Chọn tệp JSON (UTF-8) liệt kê các kỳ theo thứ tự thời gian.",
                   font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(0, 8))
        ttkb.Label(master, text=("Mỗi kỳ có một thư mục con trực tiếp trong thư mục dữ liệu đầu vào. "
                                 "Đặt complete_gate_export là true khi danh sách Gate In/Out của kỳ đã đầy đủ. "
                                 "Mốc tồn cuối của kỳ trước phải bằng mốc tồn đầu của kỳ sau."),
                   wraplength=685).pack(anchor="w")
        ttkb.Label(master, text=(f"Thư mục dữ liệu đầu vào\n{config.INPUT_DIR}"), wraplength=685).pack(anchor="w", pady=8)
        ttkb.Label(master, text=('[{"folder": "Ky-cuoi-tuan", "opening": "2026-11-20 08:00",\n'
                                 '  "closing": "2026-11-23 08:00", "complete_gate_export": true}]'),
                   font=("Consolas", 10), wraplength=685).pack(anchor="w", pady=(0, 10))

    def choose_vtos_config(self):
        chosen = filedialog.askopenfilename(parent=self, title="Chọn danh sách kỳ VTOS", filetypes=[("JSON", "*.json")])
        if chosen:
            self.vtos_config_path = Path(chosen)
            self.summary_label.config(text=str(self.vtos_config_path))
            self.run_btn.config(state=tk.NORMAL)

    def run_vtos_batch(self):
        if self.vtos_config_path is None or self.batch_running:
            return
        processor = BatchProcessor(config.INPUT_DIR, config.OUTPUT_DIR)
        config_path = self.vtos_config_path
        self.start_batch_worker(processor, lambda: processor.run_vtos_batch(config_path))

    def close_dialog(self):
        if not self.batch_running:
            self.destroy()
    
    def scan_files(self):
        """Quét files trong data_input và nhóm theo DateSlot (ngày + time slot)"""
        # Clear existing checkboxes
        for widget in self.checkbox_frame.winfo_children():
            widget.destroy()
        self.slot_vars.clear()
        self.status_label.config(text=t("gui_processing"))
        
        try:
            self.processor = BatchProcessor(config.INPUT_DIR, config.OUTPUT_DIR)
            self.processor.scan_files()
            slots = self.processor.get_available_slots()  # V5.1: Dùng slots thay vì dates
            
            # V4.8: Check for files WITHOUT dates (warning)
            try:
                all_files = os.listdir(config.INPUT_DIR)
                files_without_date = []
                for fname in all_files:
                    if fname.endswith(('.xlsx', '.xls', '.csv')):
                        if extract_date_slot_from_filename(fname) is None:
                            files_without_date.append(fname)
                
                if files_without_date:
                    warning_msg = (
                        t("gui_batch_no_date_warning_title") + "\n\n"
                        + "\n".join(f"  • {f}" for f in files_without_date[:5])
                    )
                    if len(files_without_date) > 5:
                        warning_msg += f"\n  ... và {len(files_without_date) - 5} file khác"
                    warning_msg += (
                        "\n\n🔹 Các file này sẽ KHÔNG được xử lý.\n"
                        "🔹 Đặt tên folder theo format: 8H N7.1 - 15H N7.1 hoặc N8.1.2026"
                    )
                    messagebox.showwarning(t("msg_title_warning"), warning_msg)
            except Exception:
                pass
            
            if not slots:
                self.status_label.config(text="Không tìm thấy file nào có ngày trong tên. Vui lòng đổi tên file/folder.")
                messagebox.showinfo(
                    "Hướng dẫn đặt tên folder",
                    "Để hệ thống nhận diện đúng ngày, vui lòng đặt tên folder theo format:\n\n"
                    "• 8H N7.1 - 15H N7.1  (→ slot 15H ngày 7/1)\n"
                    "• 15H N7.1 - 8H N8.1  (→ slot 8H ngày 8/1)\n"
                    "• N8.1.2026           (→ nguyên ngày 8/1/2026)\n\n"
                    "Hoặc đặt file trực tiếp: TON MOI N7.1.2026.xlsx"
                )
                return
            
            # Create checkbox for each slot
            for i, slot in enumerate(slots):
                files = self.processor.grouped_files_slot.get(slot, {})
                # V5.2.1: Bỏ qua key đặc biệt khi hiển thị
                actual_files = {k: v for k, v in files.items() if k != 'duplicate_warnings'}
                file_types = ", ".join(actual_files.keys())
                
                var = tk.BooleanVar(value=True)  # Selected by default
                self.slot_vars[slot] = var
                
                # Create a frame for each row
                row_frame = ttkb.Frame(self.checkbox_frame)
                row_frame.pack(fill="x", pady=2)
                
                # V5.1: Hiển thị slot label
                cb = ttkb.Checkbutton(
                    row_frame, 
                    text=f"📅 {slot.display_label()}", 
                    variable=var,
                    bootstyle="success-round-toggle"
                )
                cb.pack(side="left")
                
                # File info label
                info_label = ttkb.Label(
                    row_frame, 
                    text=f" - {len(actual_files)} files ({file_types})",
                    font=("Segoe UI", 9),
                    bootstyle="secondary"
                )
                info_label.pack(side="left", padx=5)
            
            # V5.1: Kiểm tra mix format (full-day và half-day cùng ngày)
            dates_with_slots = {}  # {date: [slots]}
            for slot in slots:
                if slot.date_value not in dates_with_slots:
                    dates_with_slots[slot.date_value] = []
                dates_with_slots[slot.date_value].append(slot.slot)
            
            mixed_dates = []
            for d, slot_list in dates_with_slots.items():
                has_full_day = None in slot_list
                has_half_day = any(s is not None for s in slot_list)
                if has_full_day and has_half_day:
                    mixed_dates.append(d.strftime('%d/%m/%Y'))
            
            if mixed_dates:
                warning_msg = (
                    t("gui_batch_mixed_format_warning_title") + "\n\n"
                    + "\n".join(f"  • {d}" for d in mixed_dates)
                    + "\n\nĐiều này có thể gây trùng dữ liệu!\n"
                    + "Khuyến nghị: Dùng ĐỒNG NHẤT một format cho tất cả ngày.\n"
                    + "• Full-day: 8H N7.1 - 8H N8.1\n"
                    + "• Half-day: 8H N7.1 - 15H N7.1 VÀ 15H N7.1 - 8H N8.1"
                )
                messagebox.showwarning(t("msg_title_warning"), warning_msg)
            
            # V5.2.1: Kiểm tra duplicate files trong cùng slot
            all_duplicates = []
            for slot in slots:
                files = self.processor.grouped_files_slot.get(slot, {})
                if 'duplicate_warnings' in files:
                    for dup in files['duplicate_warnings']:
                        all_duplicates.append({
                            'slot': slot.display_label(),
                            'type': dup['type'],
                            'using': dup['existing'].split('\\')[-1] if '\\' in dup['existing'] else dup['existing'],
                            'skipped': dup['duplicate'].split('\\')[-1] if '\\' in dup['duplicate'] else dup['duplicate']
                        })
            
            if all_duplicates:
                # V5.2.1: Hàm helper để tính range ngày từ filename
                import re
                from datetime import date, datetime
                
                def get_range_days(fname):
                    """Tính số ngày từ time range trong filename"""
                    range_pattern = r'N?(\d{1,2})\.(\d{1,2})(?:\.\d{4})?\s*-\s*\d*H?\s*N?(\d{1,2})\.(\d{1,2})'
                    match = re.search(range_pattern, fname)
                    if match:
                        start_day, start_month = int(match.group(1)), int(match.group(2))
                        end_day, end_month = int(match.group(3)), int(match.group(4))
                        year = datetime.now().year
                        try:
                            start = date(year, start_month, start_day)
                            end = date(year, end_month, end_day)
                            return (end - start).days
                        except:
                            return 0
                    return 0
                
                # Tạo message chi tiết
                dup_details = []
                for d in all_duplicates[:5]:  # Chỉ hiển thị 5 đầu tiên
                    using_days = get_range_days(d['using'])
                    skipped_days = get_range_days(d['skipped'])
                    dup_details.append(
                        f"• [{d['slot']}] {d['type'].upper()}:\n"
                        f"   ✅ Dùng: {d['using']} (range: {using_days} ngày)\n"
                        f"   ❌ Bỏ qua: {d['skipped']} (range: {skipped_days} ngày)"
                    )
                
                if len(all_duplicates) > 5:
                    dup_details.append(t("gui_batch_duplicate_more", len(all_duplicates) - 5))
                
                warning_msg = (
                    t("gui_batch_duplicate_warning_title") + "\n\n"
                    + t("gui_batch_duplicate_warning_msg") + "\n\n"
                    + "\n\n".join(dup_details)
                    + "\n\n" + t("gui_batch_duplicate_continue_yes") + "\n"
                    + t("gui_batch_duplicate_continue_no")
                )
                
                result = messagebox.askyesno(t("msg_title_warning"), warning_msg)
                if not result:
                    self.status_label.config(text=t("gui_batch_stopped"))
                    return
            
            self.summary_label.config(text=t("gui_batch_found_summary", len(slots)))
            self.status_label.config(text=t("gui_batch_ready"))
            self.selected_slots = slots
        except Exception as e:
            self.status_label.config(text=f"{t('msg_title_error')}: {e}")
    
    def select_all(self):
        for var in self.slot_vars.values():
            var.set(True)
    
    def deselect_all(self):
        for var in self.slot_vars.values():
            var.set(False)
    
    def run_batch(self):
        """Chạy batch processing"""
        if self.batch_running:
            return
        if not self.processor or not self.selected_slots:
            messagebox.showwarning(t("msg_title_warning"), t("gui_batch_no_data"))
            return
        
        # V5.1: Get selected slots from checkboxes
        slots_to_process = [s for s, var in self.slot_vars.items() if var.get()]
        slots_to_process.sort()  # Sort by DateSlot
        
        if not slots_to_process:
            messagebox.showwarning(t("msg_title_warning"), t("gui_batch_select_one"))
            return
        
        # V5.5: Kiểm tra toàn diện tính hợp lệ của slots
        validation = self.processor.validate_slots(slots_to_process)
        
        warnings = validation.get('warnings', [])
        chain_results = validation.get('chain_results', [])
        gaps = validation.get('gaps', [])
        duplicates = validation.get('duplicates', [])
        has_critical_issues = validation.get('has_critical_issues', False)
        
        # Nếu có lỗi nghiêm trọng (thiếu TON MOI), không cho tiếp tục
        if has_critical_issues:
            messagebox.showerror(
                t("gui_batch_critical_error_title"),
                t("gui_batch_critical_error_msg") + "\n\n" + 
                "\n".join([w for w in warnings if w.startswith("❌")])
            )
            return
        
        # Tổng hợp tất cả cảnh báo
        all_warnings = []
        
        # 1. Cảnh báo GAP (thiếu slots trong chuỗi)
        if gaps:
            non_weekend_gaps = [g for g in gaps if not g.get('is_weekend_gap', False)]
            if non_weekend_gaps:
                all_warnings.append(t("gui_batch_gap_header"))
                for gap in non_weekend_gaps:
                    all_warnings.append(
                        t("gui_batch_gap_item", 
                          gap['slot_before'].display_label(),
                          gap['slot_after'].display_label(),
                          gap['gap_description'])
                    )
                all_warnings.append("")
        
        # 2. Cảnh báo TRÙNG LẶP với database
        if duplicates:
            all_warnings.append(t("gui_batch_duplicate_db_header"))
            for dup in duplicates:
                all_warnings.append(
                    t("gui_batch_duplicate_db_item",
                      dup['slot'].display_label(),
                      dup['existing_count'])
                )
            all_warnings.append(t("gui_batch_duplicate_db_overwrite"))
            all_warnings.append("")
        
        # 3. Cảnh báo TON CU không khớp TON MOI
        if chain_results:
            missing_ton_cu = sum(1 for r in chain_results if r['status'] == 'missing_ton_cu')
            mismatch = sum(1 for r in chain_results if r['status'] == 'mismatch')
            mostly_match = sum(1 for r in chain_results if r['status'] == 'mostly_match')
            
            if missing_ton_cu > 0 or mismatch > 0 or mostly_match > 0:
                all_warnings.append(t("gui_batch_chain_header"))
                for r in chain_results:
                    slot_n = r['slot_n'].display_label()
                    slot_n1 = r['slot_n1'].display_label()
                    match_pct = f"{r['match_rate']:.1f}"
                    
                    if r['status'] == 'match':
                        all_warnings.append(t("gui_batch_chain_match", slot_n, slot_n1, match_pct))
                    elif r['status'] == 'mostly_match':
                        all_warnings.append(t("gui_batch_chain_mostly_match", slot_n, slot_n1, match_pct))
                    elif r['status'] == 'mismatch':
                        all_warnings.append(t("gui_batch_chain_mismatch", slot_n, slot_n1, match_pct))
                    elif r['status'] == 'missing_ton_cu':
                        all_warnings.append(t("gui_batch_chain_missing_ton_cu", slot_n, slot_n1))
                        all_warnings.append(t("gui_batch_chain_use_ton_moi", slot_n))
                all_warnings.append("")
        
        # 4. Các cảnh báo khác
        other_warnings = [w for w in warnings if not w.startswith("❌")]
        if other_warnings and not all_warnings:  # Chỉ thêm nếu chưa có warning trên
            all_warnings.extend(other_warnings)
        
        # Hiển thị tổng hợp cảnh báo nếu có
        if all_warnings:
            warning_text = "\n".join(all_warnings)
            warning_text += "\n\n" + "═" * 40
            warning_text += f"\n{t('gui_batch_logic_header')}\n"
            warning_text += f"{t('gui_batch_logic_8h')}\n"
            warning_text += f"{t('gui_batch_logic_15h')}\n"
            warning_text += f"{t('gui_batch_logic_weekend')}\n"
            warning_text += f"\n{t('gui_batch_continue_question')}"
            
            result = messagebox.askyesno(
                t("gui_batch_validation_title"),
                warning_text,
                icon='warning'
            )
            
            if not result:
                self.status_label.config(text=t("gui_batch_stopped"))
                return
        
        # The processor requires a fresh explicit confirmation for discontinuous periods.
        from core.rc_integrity import period_for_slot
        gap_pairs = [(a,b) for a,b in zip(slots_to_process, slots_to_process[1:])
                     if period_for_slot(a.date_value,a.slot)[1] != period_for_slot(b.date_value,b.slot)[0]]
        if gap_pairs:
            gaps_text = '\n'.join(f'{a.display_label()} -> {b.display_label()}' for a,b in gap_pairs)
            if not messagebox.askyesno('Xác nhận chuỗi có khoảng trống',
                    'Mỗi kỳ sau khoảng trống phải có TỒN CŨ độc lập. Xác nhận các khoảng dưới đây?\n' + gaps_text):
                return
        processor = self.processor
        self.start_batch_worker(processor, lambda: processor.run_batch_slots(
            slots_to_process, confirm_callback=lambda _msg: bool(gap_pairs),
        ))

    def set_batch_running(self, running):
        self.batch_running = running
        state = tk.DISABLED if running else tk.NORMAL
        self.run_btn.config(state=state)
        self.browse_btn.config(state=state)

    def start_batch_worker(self, processor, process):
        self.set_batch_running(True)
        self.progress_var.set(0)
        self.status_label.config(text=t("gui_processing"))
        self.batch_start_time = time.time()
        
        def update_status(msg):
            self.after(0, lambda: self.status_label.config(text=msg))
        
        def update_progress(val):
            self.after(0, lambda: self.progress_var.set(val))
        
        processor.update_status = update_status
        processor.update_progress = update_progress
        
        def run_thread():
            try:
                results = process()
                self.after(0, lambda: self.on_batch_complete(results))
            except Exception as e:
                self.after(0, lambda msg=str(e): self.on_batch_error(msg))
        
        threading.Thread(target=run_thread, daemon=True).start()
    
    def on_batch_complete(self, results):
        self.set_batch_running(False)
        success = sum(1 for r in results if r.get('success'))
        total = len(results)
        
        # V5.7: Calculate processing time
        elapsed_time = time.time() - getattr(self, 'batch_start_time', time.time())
        time_str = self._format_elapsed_time(elapsed_time)
        
        # V5.0: Send email notification if enabled
        # RC2: no automatic SMTP path from batch completion.
        
        complete_msg = t("gui_batch_complete_msg", success, total)
        complete_msg += f"\n\n{t('gui_batch_complete_time', time_str)}"
        review = sum(r.get('data_status') != 'NO_KNOWN_EXCEPTION' for r in results if r.get('success'))
        if success != total or review:
            failure = next((r for r in results if not r.get('success')), None)
            if failure and failure.get('error'):
                complete_msg += f"\n\nLỗi đầu tiên: {failure['error']}"
            messagebox.showwarning('Batch cần xác minh', complete_msg + f"\n{review} kỳ đã xử lý nhưng cần xác minh. Email tự động tắt.")
        else:
            messagebox.showinfo(t("gui_batch_complete"), complete_msg)
    
    def _format_elapsed_time(self, seconds):
        """V5.7: Format elapsed time to human readable string"""
        if seconds < 60:
            return f"{seconds:.1f} giây"
        elif seconds < 3600:
            mins = int(seconds // 60)
            secs = int(seconds % 60)
            return f"{mins} phút {secs} giây"
        else:
            hours = int(seconds // 3600)
            mins = int((seconds % 3600) // 60)
            return f"{hours} giờ {mins} phút"
    
    def _send_email_notification(self, results, success_count, total_count):
        logging.info('RC2: email tự động tắt; chỉ xuất file xem trước.')
        return None
    
    def on_batch_error(self, error_msg):
        self.set_batch_running(False)
        self.status_label.config(text=t("msg_title_error"))
        messagebox.showerror(t("gui_batch_error_title"), f"{t('gui_batch_error_msg')}\n{error_msg}")
