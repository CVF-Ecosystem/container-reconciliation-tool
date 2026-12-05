"""Read-only inspection of selected Excel sources before normal reconciliation."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import re
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from unidecode import unidecode

from config import Col, TIME_PRIORITY_COLS
from core.batch_processor import extract_date_from_filename, identify_file_type, is_checked_stock_reference
from core.rc_manifest import sha256
from data.data_loader import _header_key, _stock_header_error, _worksheet_header


IMPORT_ROLES = (
    "ton_cu", "ton_moi", "gate_combined", "gate_in", "gate_out",
    "nhapxuat_combined", "nhap_tau", "xuat_tau", "shifting_combined", "nhap_shifting", "xuat_shifting",
)
_STOCK = ("ton_cu", "ton_moi")
_GATE = ("gate_combined", "gate_in", "gate_out")
_CLOCK_FIELDS = ("opening", "closing", "gate_opening", "gate_closing")
_CONTROL_NAMES = {"vtos_import.json", "vtos_period.json", "vtos_gate_coverage.json"}
_SOURCE_EXTS = {".xlsx", ".xlsm", ".xls"}
_PERIOD_TOKEN = re.compile(r"\bN\s*(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?(?!\d)", re.I)
_SLOT = re.compile(r"(?<!\d)(?:0?8|15)\s*H\b", re.I)
_ISO_DAY = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T]|$)")
_PORT_DAY = re.compile(r"^(\d{1,2})([./-])(\d{1,2})\2(\d{4})(?:[ T]|$)")
_IN = {"VAO", "IN", "NHAP", "IMPORT", "DISCHARGE", "SHIFTINGDISCHARGE", "N-RESTOW", "RESTOWIN", "SHIFTINGNHAP"}
_OUT = {"RA", "OUT", "XUAT", "EXPORT", "LOADING", "SHIFTINGLOADING", "X-RESTOW", "RESTOWOUT", "SHIFTINGXUAT"}


@dataclass(frozen=True)
class ImportSource:
    path: Path
    sha256: str | None
    candidates: tuple[str, ...]
    sheets: tuple[str, ...]
    role: str | None
    group: str
    ignored: bool
    issues: tuple[str, ...]


@dataclass(frozen=True)
class ImportGroup:
    key: str
    folder: Path
    sources: tuple[ImportSource, ...]
    files: dict[str, Path]
    sheets: dict[str, str]
    opening: datetime | None
    closing: datetime | None
    gate_opening: datetime | None
    gate_closing: datetime | None
    gate_source: str | None
    complete_gate_export: bool | None
    manual_decisions: Path | None
    evidence: dict[str, str]
    issues: tuple[str, ...]


@dataclass(frozen=True)
class ExcelImportPlan:
    sources: tuple[ImportSource, ...]
    groups: tuple[ImportGroup, ...]
    issues: tuple[str, ...]


@dataclass
class _Reading:
    path: Path
    digest: str | None
    role_sheets: dict[str, tuple[str, ...]]
    auto_role: str | None = None
    dates: tuple[date, ...] = ()
    ignored_reason: str | None = None
    error: str | None = None
    decisions: bool = False


def _word(value):
    return " ".join(unidecode(str(value)).upper().split())


def _is_control_filename(name):
    name = name.casefold()
    return name in _CONTROL_NAMES or (name.endswith(".json") and re.fullmatch(r"(?:vtos[-_]batch|batch[-_](?:known|conditional|vtos))[-_\w]*\.json", name))


def _gather(paths):
    selected = set()
    issues = []
    for value in paths:
        path = Path(value)
        try:
            if path.is_dir():
                found = {item.resolve() for item in path.rglob("*") if not item.is_symlink() and item.is_file()
                         and not item.name.startswith("~$")
                         and (item.suffix.lower() in _SOURCE_EXTS or _is_control_filename(item.name))}
                if not found:
                    issues.append(f"{path}: không có tệp Excel để nhập.")
                selected.update(found)
            elif path.is_file():
                selected.add(path.resolve())
            else:
                issues.append(f"{path}: không tìm thấy tệp hoặc thư mục.")
        except (OSError, RuntimeError) as error:
            issues.append(f"{path}: {error}.")
    return tuple(sorted(selected, key=lambda path: str(path).casefold())), issues


def _movement_header(keys):
    choices = (
        (("Hướng công việc", "ShiftType"), ("shifting_combined", "nhap_shifting", "xuat_shifting")),
        (("Vào/Ra", "VaoRa", "IN/OUT"), _GATE),
        (("Hướng",), ("nhapxuat_combined", "nhap_tau", "xuat_tau")),
    )
    for aliases, roles in choices:
        match = next((_header_key(alias) for alias in aliases if _header_key(alias) in keys), None)
        if match is not None:
            return roles, match
    if {_header_key(Col.XE_VAO_CONG), _header_key(Col.XE_RA_CONG)}.intersection(keys):
        return _GATE, _header_key("Direction")
    return (), None


def _calendar_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if match := _ISO_DAY.match(text):
            year, month, day = map(int, match.groups())
            return date(year, month, day)
        if match := _PORT_DAY.match(text):
            day, separator, month, year = match.groups()
            if separator == "/" and text.upper().endswith((" AM", " PM")):
                day, month = month, day
            return date(int(year), int(month), int(day))
    except ValueError:
        return None
    return None


def _probe(path):
    if path.name.startswith("~$"):
        return _Reading(path, None, {}, ignored_reason="Tệp tạm của Excel.")
    try:
        fingerprint = sha256(path)
    except OSError as error:
        return _Reading(path, None, {}, error=f"Không đọc được tệp: {error}.")
    checked = re.search(r"^TON (?:MOI|VTOS)\b.*\b(?:SAU|DA)\s+(?:KTRA|KIEM TRA|SO SANH|DOI SOAT)\b",
                        _word(path.stem).replace("_", " ").replace("(", " ").replace(")", " "))
    if is_checked_stock_reference(path.name) or checked:
        return _Reading(path, fingerprint, {}, ignored_reason="Bản tồn nhân viên dùng để đối chứng.")
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        return _Reading(path, fingerprint, {}, error="Cần tệp Excel .xlsx hoặc .xlsm.")
    named_role = identify_file_type(path.name)
    if named_role is None and re.match(r"^GATE\s+N\d", _word(path.stem)):
        named_role = "gate_combined"
    role_sheets = defaultdict(list)
    explicit_directions = defaultdict(set)
    observed = set()
    stamp_columns = {_header_key(label) for label in TIME_PRIORITY_COLS}
    try:
        with closing(load_workbook(path, read_only=True, data_only=True)) as book:
            if "B14_Cases" in book.sheetnames or "Cần kiểm tra" in book.sheetnames:
                from utils.manual_decisions import read_manual_decisions

                decisions = path.suffix.lower() == ".xlsx" and bool(read_manual_decisions(path)["decisions"])
                return _Reading(path, fingerprint, {}, decisions=decisions,
                                ignored_reason=None if decisions else "Báo cáo B14 chưa có quyết định để nhập.")
            if set(book.sheetnames) & {"Ton_Phat_Lai", "Ton_Da_Chot", "Ton_Chuan", "All_Moves"} or path.stem.lower().startswith(("cleaned_", "rejected_", "outside_period")):
                return _Reading(path, fingerprint, {}, ignored_reason="Báo cáo do chương trình tạo.")
            if _word(path.name).startswith("CAC BUOC SO SANH") and "SO SANH LIST TON CU VA TON MOI" in book.sheetnames:
                return _Reading(path, fingerprint, {}, ignored_reason="Workbook hướng dẫn đối soát.")
            for sheet in book.worksheets:
                rows = iter(sheet.values)
                headers, error = _worksheet_header(next(rows, ()))
                keys = {_header_key(label): index for index, label in enumerate(headers)}
                if error or not (keys.keys() & {_header_key(Col.CONTAINER), "CONTAINER"}):
                    continue
                roles, direction = _movement_header(keys)
                vessel_markers = {_header_key(label) for label in ("Vị trí tàu", "Phương án vào", "Phương án ra")}
                if roles and roles[0] == "nhapxuat_combined" and not (named_role in roles or keys.keys() & vessel_markers):
                    roles = ()
                if not roles and named_role in IMPORT_ROLES and named_role not in _STOCK:
                    if named_role in _GATE and keys.keys() & stamp_columns:
                        roles = _GATE
                    elif named_role in {"nhap_tau", "xuat_tau"} and keys.keys() & stamp_columns:
                        roles = ("nhapxuat_combined", "nhap_tau", "xuat_tau")
                    elif named_role in {"nhap_shifting", "xuat_shifting"} and _header_key(Col.RESTOW_COMPLETED) in keys:
                        roles = ("shifting_combined", "nhap_shifting", "xuat_shifting")
                if not roles:
                    for role in _STOCK:
                        if _stock_header_error(sheet, role) is None:
                            role_sheets[role].append(sheet.title)
                    continue
                for role in roles:
                    role_sheets[role].append(sheet.title)
                indices = [keys[key] for key in keys.keys() & stamp_columns]
                direction_index = keys.get(direction)
                # Direction recognition uses the whole worksheet. Calendar clues use
                # only parsed transaction fields; stock dates can be many months old.
                for row in rows:
                    if direction_index is not None and direction_index < len(row):
                        value = _header_key(row[direction_index])
                        if value in _IN or value in _OUT:
                            explicit_directions[roles[0]].add("IN" if value in _IN else "OUT")
                        elif row[direction_index] is not None:
                            explicit_directions[roles[0]].add("UNKNOWN")
                    for index in indices:
                        if index < len(row) and row[index] is not None:
                            stamp = _calendar_date(row[index])
                            if stamp is not None:
                                observed.add(stamp)
    except (OSError, InvalidFileException, BadZipFile, ParseError, ValueError, KeyError, IndexError) as error:
        return _Reading(path, fingerprint, {}, error=f"Workbook không đọc được: {error}.")
    role = named_role if named_role in role_sheets else None
    for kinds in (_GATE, ("nhapxuat_combined", "nhap_tau", "xuat_tau"), ("shifting_combined", "nhap_shifting", "xuat_shifting")):
        directions = explicit_directions[kinds[0]]
        if role is None and len(role_sheets) == 3 and kinds[0] in role_sheets and directions:
            role = kinds[1] if directions == {"IN"} else kinds[2] if directions == {"OUT"} else kinds[0]
    return _Reading(path, fingerprint, {role: tuple(sheets) for role, sheets in role_sheets.items()},
                    role, tuple(sorted(observed)))


def _day_tokens(value):
    tokens = [(int(day), int(month), int(year) if year else None) for day, month, year in _PERIOD_TOKEN.findall(value)]
    if not tokens:
        day = extract_date_from_filename(value)
        if day is not None:
            tokens = [(day.day, day.month, day.year)]
    return tokens


def _day_from_token(token, observed, year_hint=None):
    if token is None:
        return None
    day, month, year = token
    matching = {value.year for value in observed if (value.day, value.month) == (day, month)}
    year = year or (next(iter(matching)) if len(matching) == 1 else year_hint if not matching else None)
    try:
        return date(year, month, day) if year is not None else None
    except ValueError:
        return None


def _hours(value):
    return {int(re.sub(r"\D", "", item)) for item in _SLOT.findall(value)}


def _local_stamp(value):
    if isinstance(value, str) and re.search(r"[ T]\d{2}:\d{2}", value):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.tzinfo is not None:
        raise ValueError("nhập ngày giờ địa phương dạng YYYY-MM-DD HH:MM")
    return value


def _controlled_fields(record, path):
    if not isinstance(record, dict):
        raise ValueError("nội dung khai báo phải là một đối tượng")
    control = dict(record)
    if path.name.casefold() == "vtos_gate_coverage.json":
        control = {("gate_" + key if key in {"opening", "closing"} else key): value for key, value in control.items()}
    allowed = {*_CLOCK_FIELDS, "gate_source", "complete_gate_export", "manual_decisions"}
    if set(control) - allowed:
        raise ValueError("có trường khai báo chưa được hỗ trợ")
    if "manual_decisions" in control:
        name = control["manual_decisions"]
        if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError("manual_decisions phải là tên tệp tại thư mục nguồn")
        decision = path.parent / name
        if decision.resolve().parent != path.parent.resolve() or not decision.is_file():
            raise ValueError("không tìm thấy tệp quyết định B14 trong thư mục nguồn")
        control["manual_decisions"] = decision.resolve()
    return control


def _json_inputs(controls):
    declarations = defaultdict(list)
    decisions = []
    issues = defaultdict(list)
    for path in controls:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict) and payload.get("schemaVersion") == "vtos.manual-decisions@1":
                decisions.append(path)
            elif isinstance(payload, list) and _is_control_filename(path.name):
                for record in payload:
                    values = dict(record)
                    name = values.pop("folder")
                    if not isinstance(name, str) or Path(name).name != name or name in {"", ".", ".."}:
                        raise ValueError("folder phải là tên thư mục con")
                    folder = (path.parent / name).resolve()
                    if folder.parent != path.parent or not folder.is_dir():
                        raise ValueError(f"không tìm thấy thư mục kỳ: {name}")
                    declarations[folder].append((_controlled_fields(values, folder / path.name), path))
            elif _is_control_filename(path.name):
                declarations[path.parent].append((_controlled_fields(payload, path), path))
            else:
                issues[path.parent].append(f"{path.name}: tệp JSON không thuộc loại khai báo được hỗ trợ.")
        except (OSError, ValueError, TypeError, KeyError) as error:
            issues[path.parent].append(f"{path.name}: khai báo không hợp lệ ({error}).")
    return declarations, decisions, issues


def _latest_day(value, observed, year_hint=None):
    tokens = _day_tokens(value)
    return _day_from_token(tokens[-1], observed, year_hint) if tokens else None


def _infer_times(folder, files, observed):
    result, evidence, issues = {}, {}, []
    raw_name = files["ton_moi"].name if "ton_moi" in files else ""
    opening_name = files["ton_cu"].name if "ton_cu" in files else ""
    raw_day = _latest_day(raw_name, observed)
    folder_day = _latest_day(folder.name, observed, raw_day.year if raw_day else None)
    if raw_day and folder_day and raw_day != folder_day:
        issues.append("Ngày tồn cuối trong tên tệp khác ngày chốt trong tên thư mục.")
    else:
        day = raw_day or folder_day
        hours = _hours(raw_name)
        folder_hours = _hours(folder.name)
        if len(hours) == 1 and len(folder_hours) == 1 and hours != folder_hours:
            issues.append("Giờ tồn cuối trong tên tệp khác giờ chốt trong tên thư mục.")
        elif day and (len(hours) == 1 or not hours and len(folder_hours) == 1):
            result["closing"] = datetime.combine(day, time(next(iter(hours or folder_hours))))
            evidence["closing"] = f"Nhãn tồn cuối {raw_name} / {folder.name}"
    close = result.get("closing")
    open_day = _latest_day(opening_name, observed, close.year if close else None)
    open_hours = _hours(opening_name)
    if open_day and len(open_hours) == 1:
        result["opening"] = datetime.combine(open_day, time(next(iter(open_hours))))
        evidence["opening"] = f"Nhãn tồn đầu {opening_name}"
    elif (close and close.hour == 8 and _word(folder.parent.name) == "SO SANH LIST TON"
          and _word(folder.name).startswith("TON BAI 8H N") and "LIST CHUAN SAU SO SANH" in _word(opening_name)
          and set(("gate_in", "gate_out")).issubset(files)):
        result["opening"] = close - timedelta(days=1)
        evidence["opening"] = "B1 của quy trình thủ công đã duyệt: tồn chuẩn 08:00 ngày trước."
    return result, evidence, issues


def _partition_flat(readings):
    """Split dated flat exports only when each date owns a complete core source set."""
    groups = {}
    by_folder = defaultdict(list)
    for reading in readings:
        by_folder[reading.path.parent].append(reading)
    for folder, sources in by_folder.items():
        dictated = defaultdict(list)
        for source in sources:
            day = extract_date_from_filename(source.path.name)
            if day:
                dictated[day].append(source)
        keyed = {}
        for day, members in dictated.items():
            close_hours = set().union(*(_hours(source.path.stem) for source in members if source.auto_role == "ton_moi"))
            if len(close_hours) <= 1:
                keyed[day.isoformat()] = members
            else:
                for hour in sorted(close_hours):
                    keyed[f"{day.isoformat()}@{hour:02d}"] = [source for source in members if _hours(source.path.stem) == {hour}]
        complete = {}
        for label, members in keyed.items():
            roles = {source.auto_role for source in members}
            if set(_STOCK).issubset(roles) and ("gate_combined" in roles or {"gate_in", "gate_out"}.issubset(roles)):
                complete[label] = members
        if len(complete) > 1:
            for label, members in complete.items():
                groups.update({member.path: f"{folder}::{label}" for member in members})
    return groups


def _apply_values(inferred, evidence, controls, override, issues):
    selected = dict(inferred)
    proposals = defaultdict(list)
    for values, path in controls:
        for field, value in values.items():
            proposals[field].append((value, str(path)))
    for field in (*_CLOCK_FIELDS, "gate_source", "complete_gate_export", "manual_decisions"):
        try:
            entries = proposals[field]
            if field in override:
                entries = [(override[field], "Người dùng chọn khi nhập")]
            normalized = {}
            for value, attribution in entries:
                if value is not None:
                    if field in _CLOCK_FIELDS:
                        value = _local_stamp(value)
                    elif field == "manual_decisions":
                        value = Path(value).resolve()
                        if not value.is_file():
                            raise ValueError("không tìm thấy tệp quyết định")
                    elif field == "complete_gate_export" and type(value) is not bool:
                        raise ValueError("chỉ chấp nhận true hoặc false")
                    elif field == "gate_source" and value not in ("combined", "split"):
                        raise ValueError("chọn combined hoặc split")
                normalized[value] = attribution
            if len(normalized) > 1:
                raise ValueError("các khai báo đã chọn mâu thuẫn nhau")
            if normalized:
                value, attribution = next(iter(normalized.items()))
                if field not in override and field in inferred and value != inferred[field]:
                    raise ValueError(f"khác với {evidence[field]}")
                selected[field] = value
                evidence[field] = attribution
        except (TypeError, ValueError, OSError) as error:
            issues.append(f"{field}: {error}.")
    return selected


def _source_choice(reading, group_key, overrides):
    role = overrides.get(str(reading.path), reading.auto_role)
    candidates = tuple(key for key in IMPORT_ROLES if key in reading.role_sheets)
    if reading.ignored_reason:
        problem = () if role is None or role == "ignore" else (f"{reading.path.name}: {reading.ignored_reason}",)
        return ImportSource(reading.path, reading.digest, (), (), None, group_key, True, problem)
    if reading.decisions:
        return ImportSource(reading.path, reading.digest, (), (), None, group_key, role == "ignore", ())
    if role == "ignore":
        return ImportSource(reading.path, reading.digest, candidates, (), None, group_key, True, ())
    error = reading.error
    if role is None:
        error = error or "Hãy chọn vai trò hoặc bỏ qua tệp."
    elif role not in candidates:
        error = f"Tiêu đề workbook không phù hợp với vai trò {role}."
    sheets = reading.role_sheets.get(role, tuple(dict.fromkeys(
        sheet for names in reading.role_sheets.values() for sheet in names
    )))
    return ImportSource(reading.path, reading.digest, candidates, sheets, role if not error else None, group_key,
                        False, (f"{reading.path.name}: {error}",) if error else ())


def _select_files(sources, gate_selection, sheet_overrides, issues):
    by_role = defaultdict(list)
    for source in sources:
        if source.role is not None:
            by_role[source.role].append(source)
    combined = bool(by_role["gate_combined"])
    any_split = bool(by_role["gate_in"] or by_role["gate_out"])
    gate_source = gate_selection
    if gate_source is None:
        if any_split and combined:
            issues.append("Có cả GATE chung và GATE tách. Hãy chọn một bộ.")
        else:
            gate_source = "split" if any_split else "combined" if combined else None
    allowed_gate = {"gate_combined"} if gate_source == "combined" else {"gate_in", "gate_out"} if gate_source == "split" else set()
    files, sheets = {}, {}
    for role in IMPORT_ROLES:
        candidates = by_role[role]
        if not candidates or role in _GATE and role not in allowed_gate:
            continue
        if len(candidates) > 1:
            names = ", ".join(str(candidate.path) for candidate in candidates)
            issues.append(f"Trùng nguồn {role}: {names}. Chọn vai trò, nhóm hoặc bỏ qua tệp dư.")
            continue
        source = candidates[0]
        files[role] = source.path
        sheet = sheet_overrides.get(role)
        if sheet is not None and sheet not in source.sheets:
            issues.append(f"{source.path.name}: không có trang '{sheet}' phù hợp.")
        elif sheet:
            sheets[role] = sheet
        elif len(source.sheets) != 1:
            issues.append(f"{source.path.name}: chọn một trang dữ liệu trong {', '.join(source.sheets)}.")
        else:
            sheets[role] = source.sheets[0]
    if "nhapxuat_combined" in files and {"nhap_tau", "xuat_tau"} & files.keys():
        issues.append("Có cả nguồn tàu chung và tách; bỏ qua nguồn dư sau khi xác nhận.")
    if "shifting_combined" in files and {"nhap_shifting", "xuat_shifting"} & files.keys():
        issues.append("Có cả nguồn đảo chuyển chung và tách; bỏ qua nguồn dư sau khi xác nhận.")
    missing = sorted((set(_STOCK) | allowed_gate) - files.keys())
    if missing:
        issues.append("Thiếu nguồn: " + ", ".join(missing) + ".")
    if not combined and not any_split:
        issues.append("Thiếu nguồn GATE.")
    return files, sheets, gate_source


def _make_group(key, members, declarations, selected_decisions, control_issues, folder_groups, override):
    folder = members[0].path.parent
    sources = tuple(_source_choice(reading, key, override.get("roles", {})) for reading in members)
    issues = [message for source in sources for message in source.issues]
    parents = tuple(dict.fromkeys(source.path.parent for source in sources if not source.ignored))
    for parent in parents:
        issues.extend(control_issues[parent])
    controls = []
    group_period = key.rsplit("::", 1)[-1] if "::" in key else ""
    group_day, _, group_hour = group_period.partition("@")
    for parent in parents:
        for values, path in declarations[parent]:
            if len(folder_groups[parent]) == 1:
                controls.append((values, path))
                continue
            try:
                end = _local_stamp(values.get("closing"))
                if end.date().isoformat() == group_day and (not group_hour or end.hour == int(group_hour)):
                    controls.append((values, path))
            except (TypeError, ValueError):
                pass
    decisions = [source.path for source, reading in zip(sources, members) if reading.decisions and not source.ignored]
    for path in selected_decisions:
        if path.parent in parents and len(folder_groups[path.parent]) == 1:
            decisions.append(path)
    controls.extend(({"manual_decisions": path}, path) for path in dict.fromkeys(decisions))
    options = _apply_values({}, {}, controls, override, [])
    files, sheets, gate_source = _select_files(sources, options.get("gate_source"), override.get("sheets", {}), issues)
    observed = {day for reading in members if reading.path in files.values() for day in reading.dates}
    inferred, evidence, inference_issues = _infer_times(folder, files, observed)
    if "closing" not in override:
        issues.extend(inference_issues)
    times = _apply_values(inferred, evidence, controls, override, issues)
    return ImportGroup(
        key=key, folder=folder, sources=sources, files=files, sheets=sheets,
        opening=times.get("opening"), closing=times.get("closing"),
        gate_opening=times.get("gate_opening"), gate_closing=times.get("gate_closing"), gate_source=gate_source,
        complete_gate_export=times.get("complete_gate_export"), manual_decisions=times.get("manual_decisions"),
        evidence=evidence, issues=tuple(dict.fromkeys(issues)),
    )


def _validate_periods(groups):
    validated = []
    for group in groups:
        issues = list(group.issues)
        opening = group.opening
        evidence = dict(group.evidence)
        if opening is None and "ton_cu" in group.files:
            evidence["opening"] = "Dùng tồn đầu trong bộ Excel; tệp chưa xác nhận giờ tồn đầu."
        if group.closing is None:
            issues.append("Thiếu mốc tồn cuối (closing).")
        elif group.closing.time() not in (time(8), time(15)):
            issues.append("Mốc tồn cuối phải đúng 08:00 hoặc 15:00.")
        if opening and group.closing and opening >= group.closing:
            issues.append("Mốc tồn đầu phải trước mốc tồn cuối.")
        start, end = group.gate_opening, group.gate_closing
        if (start is None) != (end is None):
            issues.append("Khoảng xuất GATE cần cả hai mốc hoặc để trống cả hai.")
        elif start and (start >= end or group.closing and end > group.closing):
            issues.append("Khoảng xuất GATE phải tăng dần và kết thúc chậm nhất tại mốc tồn cuối.")
        validated.append(replace(group, opening=opening, evidence=evidence, issues=tuple(dict.fromkeys(issues))))
    return tuple(sorted(validated, key=lambda group: (group.closing or datetime.max, group.key)))


def plan_excel_import(paths, *, overrides=None):
    """Inspect selected paths without writing, changing source data, or running the engine."""
    overrides = overrides or {}
    selection, global_issues = _gather(paths)
    controls = [path for path in selection if path.suffix.lower() == ".json"]
    declarations, decisions, control_issues = _json_inputs(controls)
    readings = [_probe(path) for path in selection if path not in controls]
    auto_groups = _partition_flat(readings)
    grouping = overrides.get("__groups__", {})
    by_group = defaultdict(list)
    for reading in readings:
        key = grouping.get(str(reading.path), auto_groups.get(reading.path, str(reading.path.parent)))
        by_group[key].append(reading)
    folder_groups = defaultdict(set)
    for key, members in by_group.items():
        for member in members:
            if not member.ignored_reason and not member.decisions:
                folder_groups[member.path.parent].add(key)
    all_folders = {reading.path.parent for reading in readings}
    for path in decisions:
        custom = grouping.get(str(path))
        if custom is not None or path.parent not in all_folders or len(folder_groups[path.parent]) > 1:
            by_group[custom or str(path.parent)].append(_Reading(path, sha256(path), {}, decisions=True))
    groups = []
    sources = []
    for key, members in by_group.items():
        group = _make_group(key, members, declarations, decisions, control_issues, folder_groups, overrides.get(key, {}))
        sources.extend(group.sources)
        if not all(source.ignored for source in group.sources):
            groups.append(group)
    for parent, messages in control_issues.items():
        if parent not in all_folders:
            global_issues.extend(messages)
    if not groups and not global_issues:
        global_issues.append("Chưa chọn được bộ Excel có dữ liệu đầu vào.")
    result = _validate_periods(groups)
    return ExcelImportPlan(tuple(sources), result, tuple(dict.fromkeys(global_issues)))
