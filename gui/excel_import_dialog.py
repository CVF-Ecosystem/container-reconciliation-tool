"""Desktop intake for selected VTOS workbooks and folders."""
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import os
import json
from hashlib import sha256
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from core.excel_import import plan_excel_import
from core.excel_import_run import run_excel_import

ROLE_NAMES = {
    "ton_cu": "Tồn đầu", "ton_moi": "Tồn VTOS cuối", "gate_combined": "GATE tổng",
    "gate_in": "GATE IN", "gate_out": "GATE OUT", "nhapxuat_combined": "Nhập xuất tàu",
    "nhap_tau": "Nhập tàu", "xuat_tau": "Xuất tàu", "shifting_combined": "RESTOW",
    "nhap_shifting": "Nhập shifting", "xuat_shifting": "Xuất shifting",
    "manual_decisions": "Quyết định B14", "ignore": "Bỏ qua tệp",
}
STATUS = {"SUCCESS": "Đã xử lý", "REVIEW_REQUIRED": "Cần kiểm tra",
          "FAILED": "Có lỗi", "BLOCKED_DEPENDENCY": "Chờ tồn kỳ trước",
          "REVIEW_HANDOVER": "Chờ xác nhận bàn giao", "NEEDS_INFO": "Thiếu thông tin", "RESUMED": "Đã xử lý trước đó"}


def display_time(value):
    return value.strftime("%d/%m/%Y %H:%M") if value else ""


def read_time(text):
    if not text.strip():
        return None
    for fmt in ("%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            pass
    raise ValueError("Nhập ngày giờ theo mẫu 18/11/2026 08:00.")


class ExcelImportDialog(tk.Toplevel):
    def __init__(self, app, output_dir):
        super().__init__(app)
        self.title("Nhập Excel")
        self.transient(app)
        self.geometry("880x570")
        self.minsize(660, 430)
        self.output_dir = Path(output_dir)
        self.paths = []
        self.overrides = {}
        self.decisions = {}
        self.plan = None
        self.results = {}
        self.completed_inputs = {}
        self.items = {}
        self.busy = False
        self.messages = Queue()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        bar = ttk.Frame(self, padding=10)
        bar.grid(sticky="ew")
        self.add_files = ttk.Button(bar, text="Chọn tệp Excel…", command=self.pick_files)
        self.add_folder = ttk.Button(bar, text="Chọn thư mục…", command=self.pick_folder)
        self.add_files.pack(side="left", padx=3)
        self.add_folder.pack(side="left", padx=3)
        panel = ttk.Frame(self, padding=(12, 0))
        panel.grid(row=1, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(panel, columns=("closing", "status"), selectmode="browse")
        self.tree.heading("#0", text="Bộ báo cáo")
        self.tree.heading("closing", text="Mốc tồn cuối")
        self.tree.heading("status", text="Trạng thái")
        self.tree.column("#0", width=320, minwidth=155)
        self.tree.column("closing", width=145, stretch=False)
        self.tree.column("status", width=170, minwidth=100)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(panel, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.selection_changed())
        self.details = tk.StringVar(value="Chọn các tệp đã xuất, hoặc chọn thư mục chứa các tệp.")
        notes = ttk.Frame(self, padding=(12, 5))
        notes.grid(row=2, sticky="ew")
        self.notes = tk.Text(notes, height=4, wrap="word", state="disabled", borderwidth=0)
        self.notes.pack(side="left", fill="x", expand=True)
        notes_scroll = ttk.Scrollbar(notes, command=self.notes.yview)
        notes_scroll.pack(side="right", fill="y")
        self.notes.configure(yscrollcommand=notes_scroll.set)
        self.details.trace_add("write", self.update_notes)
        self.update_notes()
        footer = ttk.Frame(self, padding=10)
        footer.grid(row=3, sticky="ew")
        self.edit = ttk.Button(footer, text="Thông tin nguồn…", command=self.edit_selection)
        self.edit.pack(side="left", padx=3)
        self.open_result = ttk.Button(footer, text="Mở báo cáo Excel", command=self.open_report)
        self.open_result.pack(side="left", padx=3)
        self.apply_decisions = ttk.Button(footer, text="Nạp bản đã kiểm tra…", command=self.load_decisions)
        self.apply_decisions.pack(side="left", padx=3)
        ttk.Button(footer, text="Đóng", command=self.close).pack(side="right", padx=3)
        self.controls()
        self.after(100, self.poll)

    def update_notes(self, *_):
        self.notes.configure(state="normal")
        self.notes.delete("1.0", "end")
        self.notes.insert("1.0", self.details.get())
        self.notes.configure(state="disabled")

    def close(self):
        self.withdraw()

    def show(self):
        self.deiconify()
        self.lift()

    def controls(self):
        item = self.items.get(self.tree.focus())
        for button in (self.add_files, self.add_folder):
            button.state(["disabled" if self.busy else "!disabled"])
        self.edit.state(["!disabled" if item and not self.busy else "disabled"])
        result = self.results.get(item[0].key) if item else None
        report_ready = result and result.staff_workbook and not self.busy
        self.open_result.state(["!disabled" if report_ready else "disabled"])
        can_review = report_ready and result.status == "REVIEW_REQUIRED"
        self.apply_decisions.state(["!disabled" if can_review else "disabled"])

    def pick_files(self):
        chosen = filedialog.askopenfilenames(parent=self, title="Chọn tệp để nhập",
                    filetypes=[("Tệp Excel và khai báo", "*.xlsx *.xls *.xlsm *.json"), ("Tất cả tệp", "*.*")])
        if chosen:
            self.add(chosen)

    def pick_folder(self):
        folder = filedialog.askdirectory(parent=self, title="Chọn thư mục báo cáo", mustexist=True)
        if folder:
            self.add([folder])

    def add(self, paths):
        self.paths = list(dict.fromkeys([*self.paths, *(Path(p).resolve() for p in paths)]))
        self.scan()

    def background(self, kind, fn):
        self.busy = True
        self.master.status_label.configure(text="Đang nhận diện Excel…" if kind == "plan" else "Đang đối soát…")
        self.controls()
        def work():
            try:
                self.messages.put((kind, fn()))
            except Exception as exc:
                self.messages.put(("error", str(exc)))
        Thread(target=work, daemon=True).start()

    def scan(self):
        self.plan = None
        self.details.set("Đang nhận diện các tệp đã chọn…")
        self.background("plan", lambda: plan_excel_import(self.paths, overrides=self.overrides))

    def run(self):
        if self.busy or not self.plan:
            return
        self.details.set("Đang đối chiếu theo tệp tồn đầu của từng bộ…")
        plan = self.plan
        def execute():
            signatures = {}
            for group in plan.groups:
                decision = self.decisions.get(group.key) or group.manual_decisions
                digest = None
                if decision:
                    with Path(decision).open("rb") as stream:
                        hasher = sha256()
                        for block in iter(lambda: stream.read(1024 * 1024), b""):
                            hasher.update(block)
                        digest = hasher.hexdigest()
                signatures[group.key] = (group, digest)
            reusable = {}
            for group in plan.groups:
                old = self.results.get(group.key)
                if (old and old.status in ("SUCCESS", "REVIEW_REQUIRED") and old.report_folder and
                        (Path(old.report_folder) / "run_manifest.json").is_file() and
                        self.completed_inputs.get(group.key) == signatures[group.key]):
                    reusable[group.key] = old
            runs = run_excel_import(plan, self.output_dir, decisions=self.decisions, prior_results=reusable)
            return runs, signatures
        self.background("results", execute)

    def poll(self):
        try:
            kind, value = self.messages.get_nowait()
        except Empty:
            pass
        else:
            self.busy = False
            if kind == "error":
                self.details.set(value)
                self.master.status_label.configure(text="Nhập Excel gặp lỗi")
                if self.winfo_viewable():
                    messagebox.showerror("Nhập Excel", value, parent=self)
            elif kind == "plan":
                self.plan = value
                self.redraw()
                if any(not group.issues for group in value.groups):
                    self.run()
                else:
                    self.master.status_label.configure(text="Cần bổ sung tệp hoặc thông tin")
            else:
                runs, self.completed_inputs = value
                self.results = {r.key: r for r in runs}
                for r in runs:
                    if r.staff_workbook:
                        self.master.latest_report_folder = Path(r.report_folder)
                        self.master.latest_staff_report = Path(r.staff_workbook)
                count = sum(bool(r.staff_workbook) for r in runs)
                self.master.status_label.configure(text=f"Đã tạo {count} báo cáo" if count else "Cần kiểm tra dữ liệu")
                self.redraw()
            self.controls()
        self.after(100, self.poll)

    def redraw(self):
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        first = None
        for g in self.plan.groups:
            result = self.results.get(g.key) if self.completed_inputs.get(g.key, (None,))[0] == g else None
            state = STATUS.get(result.status, result.status) if result else ("Cần bổ sung" if g.issues else "Sẵn sàng")
            if result and result.report_folder and result.error and not result.staff_workbook:
                state = "Chưa tạo được file Excel"
            label = g.folder.name or g.key
            node = self.tree.insert("", "end", text=label, values=(display_time(g.closing), state))
            self.items[node] = (g, None)
            first = first or node
            for src in g.sources:
                role = "Bỏ qua" if src.ignored else ROLE_NAMES.get(src.role, src.role or "Chưa xác định")
                child = self.tree.insert(node, "end", text=src.path.name, values=("",role))
                self.items[child] = (g, src)
        if first:
            self.tree.focus(first)
            self.tree.selection_set(first)
        self.selection_changed()

    def selection_changed(self):
        if self.busy:
            return
        item = self.items.get(self.tree.focus())
        info = list(self.plan.issues) if self.plan else []
        if item:
            group, source = item
            if source:
                info.extend([source.path.name, *source.issues])
            else:
                if group.opening and group.closing:
                    info.append(f"{display_time(group.opening)} → {display_time(group.closing)}")
                if not group.opening and "ton_cu" in group.files:
                    info.append(group.evidence.get("opening", "Dùng tồn đầu trong bộ Excel."))
                info.extend(group.issues)
            result = self.results.get(group.key)
            if result:
                if result.error:
                    info.append(str(result.error))
                if result.report_folder:
                    manifest_file = Path(result.report_folder) / "run_manifest.json"
                    try:
                        with manifest_file.open(encoding="utf-8") as stream:
                            manifest = json.load(stream)
                        period = manifest.get("vtos_period", {})
                        manual = period.get("manual_reconciliation", {})
                        if period.get("b11_stock_rows") is not None:
                            info.append(f"Tồn tính theo danh sách: {period['b11_stock_rows']:,} container. "
                                        f"Chứng từ cần xem: {manual.get('pending_count', 0):,} mã.".replace(",", "."))
                        if period.get("complete_gate_export_confirmed") is False:
                            info.append("Danh sách GATE chưa được xác nhận đầy đủ.")
                    except (OSError, ValueError):
                        pass
        self.details.set("\n".join(dict.fromkeys(map(str,info))) or "Chọn nguồn dữ liệu để xem chi tiết.")
        self.controls()

    def open_report(self):
        item = self.items.get(self.tree.focus())
        result = self.results.get(item[0].key) if item else None
        if result and result.staff_workbook:
            try:
                os.startfile(str(result.staff_workbook))
                self.master.latest_report_folder = Path(result.report_folder)
                self.master.latest_staff_report = Path(result.staff_workbook)
            except OSError as exc:
                messagebox.showerror("Mở báo cáo Excel", str(exc), parent=self)

    def load_decisions(self):
        item = self.items.get(self.tree.focus())
        if item and not self.busy:
            selected = filedialog.askopenfilename(parent=self, title="Chọn bản Excel đã kiểm tra",
                                                  filetypes=[("Bản đã kiểm tra", "*.xlsx *.json")])
            if selected:
                self.decisions[item[0].key] = Path(selected)
                self.scan()

    def edit_selection(self):
        item = self.items.get(self.tree.focus())
        if item and not self.busy:
            EditSource(self, *item)


class EditSource(tk.Toplevel):
    def __init__(self, dialog, group, source):
        super().__init__(dialog)
        self.dialog, self.group, self.source = dialog, group, source
        self.transient(dialog)
        self.grab_set()
        self.title("Thông tin tệp" if source else "Thông tin báo cáo")
        self.body = ttk.Frame(self, padding=14)
        self.body.pack(fill="both", expand=True)
        self.fields = {}
        self.selected_decision = dialog.decisions.get(group.key, getattr(group, "manual_decisions", None))
        if source:
            from core.excel_import import IMPORT_ROLES
            ttk.Label(self.body, text=str(source.path), wraplength=465).pack(anchor="w")
            roles = tuple(dict.fromkeys([*source.candidates, *IMPORT_ROLES, "ignore"]))
            self.role_labels = {ROLE_NAMES.get(key,key):key for key in roles}
            current_role = "ignore" if source.ignored else source.role
            self.field("role", "Loại dữ liệu", ROLE_NAMES.get(current_role,current_role or ""), tuple(self.role_labels))
            self.field("sheet", "Trang tính", group.sheets.get(current_role, ""), tuple(["", *source.sheets]))
            self.field("group", "Nhóm tệp cùng lần xuất", source.group)
        else:
            self.optional_rows = []
            missing_clock = not group.opening or not group.closing
            for key, label in (("opening","Tồn đầu"),("closing","Tồn cuối"),
                               ("gate_opening","GATE từ"),("gate_closing","GATE đến")):
                row = self.field(key, f"{label} (ngày/tháng/năm giờ:phút)", display_time(getattr(group,key)))
                if missing_clock and (key.startswith("gate_") or getattr(group,key) is not None):
                    self.optional_rows.append(row)
            self.gates = {"Tự nhận diện": "", "GATE tổng": "combined", "GATE IN và GATE OUT": "split"}
            self.optional_rows.append(self.field("gate_source","Nguồn GATE", next((k for k,v in self.gates.items() if v==group.gate_source),"Tự nhận diện"),tuple(self.gates)))
            self.complete = tk.BooleanVar(value=bool(getattr(group,"complete_gate_export",False)))
            checkbox = ttk.Checkbutton(self.body, variable=self.complete, text="Đã xác nhận danh sách GATE đầy đủ cho khoảng giờ khai báo")
            checkbox.pack(anchor="w",pady=6)
            self.optional_rows.append(checkbox)
            self.decision_label = tk.StringVar(value=Path(self.selected_decision).name if self.selected_decision else "")
            ttk.Button(self.body, text="Chọn tệp B14 đã xử lý…", command=self.pick_decisions).pack(anchor="w")
            ttk.Label(self.body,textvariable=self.decision_label).pack(anchor="w")
            if missing_clock:
                for widget in self.optional_rows:
                    widget.pack_forget()
                self.expand = ttk.Button(self.body, text="Xem thêm thông tin nguồn", command=self.expand_fields)
                self.expand.pack(anchor="w")
        bar = ttk.Frame(self.body)
        bar.pack(fill="x",pady=(12,0))
        ttk.Button(bar,text="Áp dụng",command=self.apply).pack(side="right")
        ttk.Button(bar,text="Hủy",command=self.destroy).pack(side="right",padx=6)

    def expand_fields(self):
        for widget in self.optional_rows:
            widget.pack(fill="x", before=self.expand, pady=3)
        self.expand.destroy()

    def field(self, key, label, value, choices=None):
        row = ttk.Frame(self.body)
        row.pack(fill="x",pady=3)
        ttk.Label(row,text=label).pack(anchor="w")
        var = tk.StringVar(value=value)
        self.fields[key] = var
        widget = ttk.Combobox(row,textvariable=var,values=choices,state="readonly") if choices else ttk.Entry(row,textvariable=var)
        widget.pack(fill="x")
        return row

    def pick_decisions(self):
        value = filedialog.askopenfilename(parent=self,filetypes=[("Quyết định B14", "*.xlsx *.json")])
        if value:
            self.selected_decision = Path(value)
            self.decision_label.set(Path(value).name)

    def apply(self):
        values = {k:v.get().strip() for k,v in self.fields.items()}
        dialog, group = self.dialog,self.group
        if self.source:
            source = self.source
            key = values["group"] or group.key
            if key != group.key:
                dialog.overrides.setdefault("__groups__", {})[str(source.path)] = key
            settings = dialog.overrides.setdefault(key,{})
            role = self.role_labels.get(values["role"])
            if role:
                settings.setdefault("roles",{})[str(source.path)] = role
                if values["sheet"]:
                    settings.setdefault("sheets",{})[role] = values["sheet"]
        else:
            try:
                times = {key:read_time(values[key]) for key in ("opening","closing","gate_opening","gate_closing")}
                for start,end in (("opening","closing"),("gate_opening","gate_closing")):
                    if times[start] and times[end] and times[start] >= times[end]:
                        raise ValueError("Giờ kết thúc phải sau giờ bắt đầu.")
                if bool(times["gate_opening"]) != bool(times["gate_closing"]):
                    raise ValueError("Điền cả hai mốc GATE hoặc để trống cả hai.")
            except ValueError as exc:
                messagebox.showerror("Kiểm tra ngày giờ",str(exc),parent=self)
                return
            settings = dialog.overrides.setdefault(group.key,{})
            for key,value in times.items():
                if value != getattr(group,key):
                    if value is None:
                        settings.pop(key,None)
                    else:
                        settings[key] = value
            gate = self.gates[values["gate_source"]]
            if gate:
                settings["gate_source"] = gate
            else:
                settings.pop("gate_source",None)
            if self.complete.get() != bool(getattr(group,"complete_gate_export",False)):
                settings["complete_gate_export"] = self.complete.get()
            if self.selected_decision:
                dialog.decisions[group.key] = self.selected_decision
        self.destroy()
        dialog.scan()
