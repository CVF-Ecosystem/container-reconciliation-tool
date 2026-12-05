"""Explicit VTOS stock periods and their separately audited replay evidence."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

import pandas as pd

from config import Col
from utils.exceptions import ValidationError
from utils.rc_excel import excel_cell_token, report_io_path


PROFILE = "VTOS_COMPLETE_GATE_EXPORT"
INVENTORY_BOOK = "2. TON_BAI_CHUAN.xlsx"
REPLAY_SHEET = "Ton_Phat_Lai"
APPROVED_STOCK_SHEET = "Ton_Da_Chot"
ATTRIBUTE_COLUMNS = (Col.OPERATOR, Col.FE, Col.ISO, Col.LOCATION)


def parse_local_timestamp(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError) as exc:
        raise ValidationError("Nhập giờ địa phương dạng YYYY-MM-DD HH:MM.") from exc


@dataclass(frozen=True)
class VTOSPeriod:
    opening: datetime | None
    closing: datetime
    allow_unknown_opening: bool = False

    def __post_init__(self):
        clocks = (self.closing,) if self.opening is None and self.allow_unknown_opening else (self.opening, self.closing)
        if any(not isinstance(value, datetime) or value.tzinfo is not None for value in clocks):
            raise ValidationError("Mốc tồn VTOS phải là ngày giờ địa phương đầy đủ.")
        if self.opening is not None and self.closing <= self.opening:
            raise ValidationError("Mốc tồn cuối phải sau mốc tồn đầu.")
        if self.closing.time() not in (time(8), time(15)):
            raise ValidationError("Mốc tồn cuối phải đúng 08:00 hoặc 15:00.")

    @property
    def slot(self):
        return "8H" if self.closing.hour == 8 else "15H"

    def evidence(self):
        return {
            "profile": PROFILE,
            "opening_snapshot": self.opening.isoformat() if self.opening else None,
            "closing_snapshot": self.closing.isoformat(),
            "declared_gate_export_window": [self.opening.isoformat(), self.closing.isoformat()] if self.opening else None,
            "complete_gate_export_confirmed": self.opening is not None,
            "early_gate_policy": "retain actual time and replay after the opening state",
            "closing_boundary": "exclusive",
        }


def load_vtos_batch(path, input_dir):
    """Load an operator-confirmed list of named subfolders in chronological order."""
    try:
        records = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(records, list) or not records:
            raise ValueError("cần danh sách kỳ đầy đủ")
        root = Path(input_dir).resolve()
        periods = []
        used_folders = set()
        for record in records:
            required = {"folder", "opening", "closing", "complete_gate_export"}
            if (not isinstance(record, dict) or set(record) - {"manual_decisions"} != required
                    or record["complete_gate_export"] is not True):
                raise ValueError("mỗi kỳ cần folder, opening, closing và complete_gate_export=true")
            name = record["folder"]
            if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."}:
                raise ValueError("folder phải là tên thư mục con trực tiếp")
            folder = (root / name).resolve()
            if folder.parent != root or not folder.is_dir() or folder in used_folders:
                raise ValueError(f"thư mục nguồn thiếu, nằm ngoài đầu vào hoặc lặp: {name}")
            used_folders.add(folder)
            period = VTOSPeriod(parse_local_timestamp(record["opening"]), parse_local_timestamp(record["closing"]))
            if periods and periods[-1][1].closing != period.opening:
                raise ValueError("mốc tồn cuối của mỗi kỳ phải bằng mốc tồn đầu của kỳ sau")
            decisions = record.get("manual_decisions")
            decision_path = None
            if decisions is not None:
                if (not isinstance(decisions, str) or Path(decisions).name != decisions
                        or decisions in {"", ".", ".."}):
                    raise ValueError("manual_decisions phải là tên tệp trong thư mục của kỳ")
                decision_path = (folder / decisions).resolve()
                if decision_path.parent != folder or not decision_path.is_file():
                    raise ValueError(f"Không có tệp quyết định B14 trong thư mục của kỳ: {decisions}")
            periods.append((folder, period, decision_path))
        return periods
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Danh sách kỳ VTOS không hợp lệ: {exc}.") from exc


def canonical_replay_stock(frame):
    """Keep the latest replay-derived values and their original physical source."""
    columns = [Col.CONTAINER, *ATTRIBUTE_COLUMNS, Col.SOURCE_KEY, Col.SOURCE_FILE, "SourceSheet",
               "SourceRow", "SourceSHA256", Col.TRANSACTION_TIME, "TransactionTimeField"]
    result = frame.reindex(columns=columns).copy()
    opening_rows = result[Col.SOURCE_KEY].eq("ton_cu")
    if "OriginalSourceFile" in frame:
        result.loc[opening_rows, Col.SOURCE_FILE] = frame.loc[opening_rows, "OriginalSourceFile"]
    result.loc[opening_rows, Col.TRANSACTION_TIME] = pd.NaT
    return result.sort_values(Col.CONTAINER).reset_index(drop=True)


def stock_attribute_differences(replayed, snapshot):
    replay = replayed.set_index(Col.CONTAINER).reindex(columns=ATTRIBUTE_COLUMNS)
    compared = snapshot.set_index(Col.CONTAINER).reindex(columns=ATTRIBUTE_COLUMNS)
    common = replay.index.intersection(compared.index)
    differences = []
    for column in ATTRIBUTE_COLUMNS:
        left = replay.loc[common, column]
        right = compared.loc[common, column]
        changed = left.map(excel_cell_token).ne(right.map(excel_cell_token))
        for container in common[changed.to_numpy()]:
            differences.append((container, column, left[container], right[container]))
    return pd.DataFrame(differences, columns=[Col.CONTAINER, "ThuocTinh", "GiaTriPhatLai", "GiaTriDoiChieu"])


def gate_event_keys(frame, role):
    """Identify each Gate event across exports by container, direction and source time."""
    keys = []
    for container, stamp in frame[[Col.CONTAINER, Col.TRANSACTION_TIME]].itertuples(index=False, name=None):
        key = f"{container}\t{role}\t{pd.Timestamp(stamp).isoformat()}"
        keys.append(hashlib.sha256(key.encode("utf-8")).hexdigest())
    return pd.Series(keys, index=frame.index, dtype="string")


def record_gate_timing_warning(accounting, flagged):
    """Add timing evidence without replacing existing source warnings."""
    if not accounting:
        return
    counts = flagged.groupby([Col.SOURCE_FILE, "SourceSHA256", "SourceSheet"])["SourceRow"].agg(set)
    for entry in accounting.values():
        for sheet in entry["sheets"]:
            identity = (entry["file"], entry["sha256"], sheet["sheet"])
            matches = counts.get(identity, set())
            for row in sheet["rows"]:
                if row["row"] in matches:
                    row["period_warning"] = "GATE_BEFORE_OPENING"


def verified_vtos_predecessor(output_dir, prior, period):
    """Read the current successful replay for a contiguous handover or exact rerun."""
    if prior is None or not prior.manifest.get("vtos_period"):
        return None, set(), None
    from core.rc_manifest import sha256
    manifest = prior.manifest
    folder = prior.report_folder
    old = manifest["vtos_period"]
    replaying = (
        old["opening_snapshot"] == period.opening.isoformat()
        and old["closing_snapshot"] == period.closing.isoformat()
    )
    if not replaying and old["closing_snapshot"] != period.opening.isoformat():
        raise ValidationError("Kỳ VTOS không nối tiếp kỳ đã công bố. Chọn mốc nối tiếp hoặc thư mục kết quả riêng.")
    previous = None
    if replaying:
        previous = old.get("predecessor")
        if previous is None:
            return None, set(), None
        folder, manifest = _load_predecessor(output_dir, previous)
    else:
        previous = {"folder": folder.name, "sha256": sha256(report_io_path(folder / "run_manifest.json"))}
    workbook = _verify_replay_workbook(folder, manifest)
    evidence = manifest["vtos_period"]
    if evidence.get("manual_stock_approved") is not True or not evidence.get("manual_approval_digest"):
        raise ValidationError("Kỳ trước chưa có tồn B14 được chốt; không thể bàn giao.")
    sheet = APPROVED_STOCK_SHEET
    try:
        replayed = pd.read_excel(workbook, sheet_name=sheet, dtype={Col.CONTAINER: str}, keep_default_na=False)
    except ValueError as exc:
        raise ValidationError("Thiếu trang tồn B14 đã chốt trong kết quả kỳ trước.") from exc
    confirmed_events = set()
    seen = {folder.name}
    while True:
        evidence = manifest["vtos_period"]
        confirmed_events.update(evidence["gate_event_keys"])
        reference = evidence.get("predecessor")
        if reference is None:
            break
        folder, manifest = _load_predecessor(output_dir, reference)
        if folder.name in seen:
            raise ValidationError("Bản ghi những kỳ VTOS trước lặp.")
        seen.add(folder.name)
    return replayed, confirmed_events, previous


def completed_vtos_batch_prefix(output_dir, periods):
    """Resume only a contiguous prefix with exact opening/closing and source evidence."""
    from core.rc_manifest import source_manifest
    from core.rc_publish import current_publication
    from core_logic import find_input_files_from_dir
    from reports.carrier_scope import select_gate_sources

    prior = current_publication(output_dir)
    if prior is None or not prior.manifest.get("vtos_period"):
        return []
    manifest, report_folder = prior.manifest, prior.report_folder
    current = manifest["vtos_period"]
    previous_end = current["closing_snapshot"]
    if previous_end == periods[0][1].opening.isoformat():
        return []
    last = next((index for index, (_, period, _) in enumerate(periods)
                 if current["opening_snapshot"] == period.opening.isoformat()
                 and previous_end == period.closing.isoformat()), None)
    if last is None:
        raise ValidationError("Danh sách VTOS không khớp với kỳ đang lưu. Xác minh lại mốc bàn giao.")
    completed = []
    for folder, period, decisions in reversed(periods[:last + 1]):
        evidence = manifest["vtos_period"]
        files = find_input_files_from_dir(folder)
        gate_roles = select_gate_sources(files, folder)
        files = {role: name for role, name in files.items()
                 if role not in {"gate_combined", "gate_in", "gate_out"} or role in gate_roles}
        if (evidence["opening_snapshot"] != period.opening.isoformat()
                or evidence["closing_snapshot"] != period.closing.isoformat()
                or source_manifest(folder, files, manual_decisions=decisions) != manifest["inputs"]):
            raise ValidationError(f"Đầu vào của kỳ đã chạy đã thay đổi: {folder.name}. Dùng thư mục kết quả riêng.")
        _verify_replay_workbook(report_folder, manifest)
        completed.append((report_folder, manifest))
        if len(completed) <= last:
            reference = evidence.get("predecessor")
            if reference is None:
                raise ValidationError("Không đủ bằng chứng cho các kỳ VTOS đã chạy trong danh sách.")
            report_folder, manifest = _load_predecessor(output_dir, reference)
    return list(reversed(completed))


def _verify_replay_workbook(folder, manifest):
    from core.rc_manifest import sha256
    workbook = report_io_path(folder / INVENTORY_BOOK)
    if not workbook.is_file() or manifest.get("reports", {}).get(INVENTORY_BOOK) != sha256(workbook):
        raise ValidationError("Bộ kết quả tồn phát lại trước không khớp mã băm. Kiểm tra bản sao đã lưu.")
    return workbook


def _load_predecessor(output_dir, reference):
    from core.rc_manifest import sha256
    root = Path(output_dir).resolve()
    name = reference["folder"]
    folder = (root / name).resolve()
    if folder.parent != root or Path(name).name != name:
        raise ValidationError("Bản ghi kỳ VTOS trước nằm ngoài thư mục kết quả.")
    path = report_io_path(folder / "run_manifest.json")
    if sha256(path) != reference["sha256"]:
        raise ValidationError("Bản ghi kỳ VTOS trước không khớp mã băm.")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("status") != "SUCCESS" or manifest.get("vtos_period", {}).get("profile") != PROFILE:
        raise ValidationError("Kỳ VTOS trước thiếu kết quả phát lại đã xác minh.")
    return folder, manifest
