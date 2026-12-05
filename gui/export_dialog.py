# File: gui/export_dialog.py
"""Dialog xuất báo cáo theo hãng tàu với time slot"""

import calendar
from datetime import datetime
import hashlib
from io import BytesIO
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import tkinter as tk
from tkinter import messagebox

import pandas as pd

try:
    import ttkbootstrap as ttkb
    from ttkbootstrap.constants import *
except ImportError:
    pass

import config
from core.rc_integrity import period_for_slot
from core.rc_publish import current_publication
from reports.carrier_scope import CarrierRegistry
from reports.email_template_exporter import write_template_workbook
from utils.gui_translator import t
from utils.rc_excel import report_io_path


SHIFT_SLOTS = {"morning": "8H", "afternoon": "15H", "full": None}
SHIFT_SUFFIXES = {"morning": "Ca_Sang", "afternoon": "Ca_Chieu", "full": "Ca_Ngay"}


def _published_carrier_package(output_dir, profile, period, slot):
    """Read the exact checked workbook for the current published period."""
    if not profile.external_recipient:
        raise ValueError("Hãng chỉ theo dõi nội bộ.")
    publication = current_publication(output_dir)
    if publication is None:
        raise ValueError("Chưa có kết quả công bố. Hãy chạy đối soát cho kỳ đã chọn.")
    report_dir = report_io_path(publication.report_folder)
    manifest = publication.manifest
    published_period = tuple(
        datetime.fromisoformat(manifest[key]) for key in ("period_start", "period_end")
    )
    assess = manifest.get("carrier_reports")
    if assess is None:
        raise ValueError("Kỳ chưa có xác nhận tồn B14. Hãy đối soát kỳ VTOS trước khi xuất báo cáo hãng.")
    correct_period = published_period[1] == period[1] if assess is not None else published_period == period
    if manifest.get("time_slot") != slot or not correct_period:
        raise ValueError("Kết quả hiện tại không thuộc ngày và ca đã chọn. Hãy chạy đối soát cho kỳ đó.")
    window = period
    if assess is not None:
        report = assess.get(profile.name, {})
        if report.get("status") == "COMPLETE" and (report.get("stock_basis") != "B14_APPROVED" or not report.get("approval_digest")):
            raise ValueError("Cần chạy lại đối soát và chốt tồn theo B14.")
        if report.get("status") != "COMPLETE":
            reasons = {
                "MANUAL_STOCK_PENDING": "Tồn cuối kỳ đang chờ xử lý các dòng B14",
                "CARRIER_SCHEDULE_UNVERIFIED": "Chưa xác nhận lịch báo cáo hãng",
                "CARRIER_SCHEDULE_INVALID": "Cấu hình giờ của hãng không hợp lệ",
                "INCOMPLETE_GATE_COVERAGE": "Danh sách GATE chưa đủ khoảng giờ",
                "GATE_COVERAGE_UNCONFIRMED": "Chưa khai báo khoảng giờ đã xuất GATE",
                "UNRESOLVED_REPORT_BOUNDARY": "Chưa xác nhận cách tính lượt đúng giờ chốt",
                "INVALID_GATE_TIME": "Có lượt GATE thiếu giờ hoặc giờ không hợp lệ",
                "MATCHING_STOCK_MISSING": "Thiếu tồn đúng giờ chốt",
                "UNRESOLVED_CARRIER_ROWS": "Còn dòng chưa xác định được hãng",
                "AMBIGUOUS_GATE_COVERAGE": "Khoảng xuất GATE bị chồng nhau",
            }
            description = "; ".join(reasons.get(reason, reason) for reason in report.get("reasons", ()))
            missing = ", ".join(" → ".join(pair) for pair in report.get("missing_intervals", ()))
            raise ValueError(f"Báo cáo hãng chưa sẵn sàng. {description}. {missing}".strip())
        window = tuple(datetime.fromisoformat(value) for value in report["window"])

    relative = f"6_Ton_Theo_Hang/{profile.stock_filename}"
    expected_hash = manifest.get("reports", {}).get(relative)
    if not expected_hash:
        return {}, window
    contents = (report_dir / relative).read_bytes()
    if hashlib.sha256(contents).hexdigest() != expected_hash:
        raise ValueError("Tệp theo hãng đã thay đổi sau khi đối soát. Hãy tạo lại báo cáo.")
    return pd.read_excel(BytesIO(contents), sheet_name=None, dtype=object, keep_default_na=False), window


def _published_carrier_sheets(output_dir, profile, period, slot):
    return _published_carrier_package(output_dir, profile, period, slot)[0]


class HangTauExportDialog(ttkb.Toplevel):
    """V5.1.5: Dialog xuất báo cáo riêng theo hãng tàu với lựa chọn time slot"""
    
    def __init__(self, parent):
        super().__init__(parent)
        self.title(t("gui_hang_tau_title"))
        self.geometry("600x720")
        self.transient(parent)
        self.parent_app = parent
        self.create_widgets()
    
    def create_widgets(self):
        main_frame = ttkb.Frame(self, padding=20)
        main_frame.pack(expand=True, fill=tk.BOTH)
        
        # Header
        ttkb.Label(main_frame, text=t("gui_hang_tau_header"), 
                   font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0, 15))
        
        # Hãng tàu selection
        hang_frame = ttkb.LabelFrame(main_frame, text=t("gui_hang_tau_select"), padding=10)
        hang_frame.pack(fill="x", pady=(0, 10))
        
        self.carriers = CarrierRegistry()
        self.hang_var = tk.StringVar(value=next(iter(self.carriers.recipients), ""))
        for name in self.carriers.recipients:
            ttkb.Radiobutton(
                hang_frame, text=name, variable=self.hang_var, value=name,
                bootstyle="info-toolbutton"
            ).pack(anchor="w", pady=3)
        
        # Time slot selection
        self.ca_frame = ttkb.LabelFrame(main_frame, text=t("gui_hang_tau_shift"), padding=10)
        self.ca_frame.pack(fill="x", pady=(0, 10))
        
        self.ca_var = tk.StringVar(value="full")
        ca_options = [
            (t("gui_hang_tau_morning"), "morning"),
            (t("gui_hang_tau_afternoon"), "afternoon"),
            (t("gui_hang_tau_fullday"), "full")
        ]
        
        self.shift_buttons = {}
        for text, value in ca_options:
            button = ttkb.Radiobutton(
                self.ca_frame, text=text, variable=self.ca_var, value=value,
                bootstyle="success-toolbutton"
            )
            button.pack(anchor="w", pady=3)
            self.shift_buttons[value] = button
        
        # Date selection with calendar button
        date_frame = ttkb.LabelFrame(main_frame, text=t("gui_hang_tau_date"), padding=10)
        date_frame.pack(fill="x", pady=(0, 10))
        
        ttkb.Label(date_frame, text="Ngày (DD-MM-YYYY):").pack(side="left")
        
        self.date_var = tk.StringVar(value=datetime.now().strftime('%d-%m-%Y'))
        self.date_entry = ttkb.Entry(date_frame, textvariable=self.date_var, width=12)
        self.date_entry.pack(side="left", padx=5)
        
        # Calendar button
        ttkb.Button(date_frame, text="📅", command=self.show_calendar, 
                    width=3, bootstyle=(INFO, OUTLINE)).pack(side="left")
        
        # Buttons
        btn_frame = ttkb.Frame(main_frame)
        btn_frame.pack(pady=20)
        
        ttkb.Button(btn_frame, text=t("gui_hang_tau_export"), command=self.export_report,
                    width=20, bootstyle=SUCCESS).pack(side="left", padx=5)
        ttkb.Button(btn_frame, text=t("gui_hang_tau_close"), command=self.destroy,
                    width=15, bootstyle=SECONDARY).pack(side="left", padx=5)
        
        # Bind event to show/hide ca selection
        self.hang_var.trace_add('write', self.on_hang_change)
        self.on_hang_change()
    
    def show_calendar(self):
        """Show calendar popup to select date - Custom implementation"""
        # Create popup window
        cal_window = ttkb.Toplevel(self)
        cal_window.title("Chọn ngày")
        cal_window.geometry("320x320")
        cal_window.transient(self)
        cal_window.grab_set()
        
        # Parse current date
        try:
            current = datetime.strptime(self.date_var.get(), '%d-%m-%Y')
        except:
            current = datetime.now()
        
        selected_year = tk.IntVar(value=current.year)
        selected_month = tk.IntVar(value=current.month)
        selected_day = tk.IntVar(value=current.day)
        
        # Header with month/year navigation
        header_frame = ttkb.Frame(cal_window)
        header_frame.pack(fill="x", padx=10, pady=10)
        
        # Calendar frame
        cal_frame = ttkb.Frame(cal_window)
        cal_frame.pack(padx=10, pady=5)
        
        def update_calendar():
            # Clear calendar frame
            for widget in cal_frame.winfo_children():
                widget.destroy()
            
            year = selected_year.get()
            month = selected_month.get()
            
            # Day headers
            days = ['T2', 'T3', 'T4', 'T5', 'T6', 'T7', 'CN']
            for i, day in enumerate(days):
                lbl = ttkb.Label(cal_frame, text=day, width=4, font=("Segoe UI", 9, "bold"))
                lbl.grid(row=0, column=i, padx=1, pady=2)
            
            # Get calendar for month
            cal = calendar.Calendar(firstweekday=0)
            month_days = cal.monthdayscalendar(year, month)
            
            for row_idx, week in enumerate(month_days):
                for col_idx, day in enumerate(week):
                    if day == 0:
                        lbl = ttkb.Label(cal_frame, text="", width=4)
                        lbl.grid(row=row_idx+1, column=col_idx, padx=1, pady=1)
                    else:
                        btn = ttkb.Button(
                            cal_frame, text=str(day), width=4,
                            command=lambda d=day: select_day(d),
                            bootstyle="outline" if day != selected_day.get() else "primary"
                        )
                        btn.grid(row=row_idx+1, column=col_idx, padx=1, pady=1)
        
        def prev_month():
            m = selected_month.get() - 1
            if m < 1:
                m = 12
                selected_year.set(selected_year.get() - 1)
            selected_month.set(m)
            month_label.config(text=f"{selected_month.get():02d}/{selected_year.get()}")
            update_calendar()
        
        def next_month():
            m = selected_month.get() + 1
            if m > 12:
                m = 1
                selected_year.set(selected_year.get() + 1)
            selected_month.set(m)
            month_label.config(text=f"{selected_month.get():02d}/{selected_year.get()}")
            update_calendar()
        
        def select_day(day):
            selected_day.set(day)
            date_str = f"{day:02d}-{selected_month.get():02d}-{selected_year.get()}"
            self.date_var.set(date_str)
            cal_window.destroy()
        
        def select_today():
            today = datetime.now()
            self.date_var.set(today.strftime('%d-%m-%Y'))
            cal_window.destroy()
        
        # Navigation buttons
        ttkb.Button(header_frame, text="◀", command=prev_month, width=3).pack(side="left")
        month_label = ttkb.Label(header_frame, text=f"{selected_month.get():02d}/{selected_year.get()}", 
                                  font=("Segoe UI", 11, "bold"))
        month_label.pack(side="left", expand=True)
        ttkb.Button(header_frame, text="▶", command=next_month, width=3).pack(side="right")
        
        update_calendar()
        
        # Today button
        ttkb.Button(cal_window, text="📅 Hôm nay", command=select_today, 
                    bootstyle=INFO).pack(pady=10)
    
    def on_hang_change(self, *args):
        profile = self.carriers.recipients.get(self.hang_var.get())
        split = profile is not None and profile.time_policy().get("mode") == "split"
        for shift in ("morning", "afternoon"):
            self.shift_buttons[shift].configure(state="normal" if split else "disabled")
        if not split:
            self.ca_var.set("full")

    def export_report(self):
        """Export only the selected carrier's checked rows for the published period."""
        name = self.hang_var.get()
        ca = self.ca_var.get()
        date_str = self.date_var.get()
        try:
            target_date = datetime.strptime(date_str, "%d-%m-%Y").date()
        except ValueError:
            messagebox.showerror(t("msg_title_error"), t("gui_export_invalid_date"), parent=self)
            return

        profile = self.carriers.recipients.get(name)
        if profile is None:
            messagebox.showerror(t("msg_title_error"), "Hãy chọn một hãng đã được đăng ký.", parent=self)
            return
        slot = SHIFT_SLOTS[ca]
        period = period_for_slot(target_date, slot)
        try:
            output_dir = getattr(getattr(self, "parent_app", None), "source_output", config.OUTPUT_DIR)
            selected = getattr(getattr(self, "parent_app", None), "selected_report", None)
            if selected is not None:
                publication = current_publication(output_dir)
                if publication is None or Path(publication.report_folder).resolve() != selected.resolve():
                    raise ValueError("Báo cáo đang xem chưa được chốt để xuất cho hãng.")
            sheets, (start, end) = _published_carrier_package(output_dir, profile, period, slot)
            time_range = f"{start:%d/%m %H:%M} - {end:%d/%m %H:%M}"
            if not sheets:
                messagebox.showwarning(t("msg_title_warning"), "Kỳ đã chọn không có dữ liệu đủ điều kiện xuất cho hãng này.", parent=self)
                return
            confirmation = t("gui_hang_tau_confirm").format(name, ca, date_str, time_range)
            if not messagebox.askyesno(t("msg_title_confirm"), confirmation, parent=self):
                return

            opening = sheets.get("Ton_Cu", pd.DataFrame())
            closing = sheets.get("Ton_Moi", pd.DataFrame())
            movements = sheets.get("Bien_Dong", pd.DataFrame(columns=["Loai_BD"]))
            arrivals = movements[movements["Loai_BD"].eq("VÀO")]
            departures = movements[movements["Loai_BD"].eq("RA")]
            suffix = SHIFT_SUFFIXES[ca]
            summary = pd.DataFrame({
                "Hạng mục": [
                    f"📊 Tồn Cũ ({name})" if "Ton_Cu" in sheets else "Tồn đầu của khung báo cáo chưa đối chiếu",
                    f"📊 Tồn Mới ({name})",
                    f"📥 VÀO trong ca ({suffix})",
                    f"📤 RA trong ca ({suffix})",
                    "━━━━━━━━━━━━━━━━━━━━",
                    f"⏰ Time range: {time_range}",
                    f"📅 Ngày: {date_str}",
                    f"🏢 Hãng: {name} ({', '.join(profile.aliases)})",
                ],
                "Số lượng": [len(opening) if "Ton_Cu" in sheets else "", len(closing),
                             len(arrivals), len(departures), "", "", "", ""],
            })

            export_folder = output_dir / "Export_Theo_Hang"
            report_io_path(export_folder).mkdir(exist_ok=True)
            carrier_slug = profile.stock_filename.removeprefix("TON_").removesuffix(".xlsx")
            export_filename = f"{carrier_slug}_{target_date.isoformat()}_{suffix}.xlsx"
            export_path = report_io_path(export_folder / export_filename)
            export_sheets = {"Tong_Hop": summary}
            export_sheets.update({
                name: frame for name, frame in (
                    ("Ton_Cu", opening), ("Ton_Moi", closing), ("Bien_Dong", movements),
                    ("Chi_Tiet_VAO", arrivals), ("Chi_Tiet_RA", departures),
                ) if not frame.empty
            })
            with NamedTemporaryFile(dir=export_path.parent, suffix=".xlsx", delete=False) as staging_file:
                staging_path = Path(staging_file.name)
            try:
                write_template_workbook(staging_path, export_sheets)
                staging_path.replace(export_path)
            finally:
                staging_path.unlink(missing_ok=True)

            logging.info("[Export] Đã xuất file: %s", export_path)
            if messagebox.askyesno(
                "✅ Thành công",
                f"Đã xuất báo cáo:\n\n📁 {export_filename}\n🏢 Hãng: {name}\n"
                f"⏰ Ca: {suffix}\n🕐 {time_range}\n\nBạn có muốn mở thư mục không?",
                parent=self,
            ):
                os.startfile(str(export_folder))
        except Exception as error:
            logging.error("[Export] Lỗi: %s", error)
            messagebox.showerror(t("msg_title_error"), f"Không thể xuất báo cáo.\n{error}", parent=self)
