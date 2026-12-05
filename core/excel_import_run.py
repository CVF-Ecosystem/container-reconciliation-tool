"""Execute a planned selection using isolated byte-verified input staging."""
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import shutil
from itertools import count
import json
import tempfile
from typing import Optional

from core.pipeline import PipelineContext, ReconciliationPipeline
from core.vtos_period import VTOSPeriod


@dataclass
class ImportRunResult:
    key: str
    status: str
    report_folder: Optional[Path] = None
    error: str = ""
    source_mapping: dict = field(default_factory=dict)
    input_fingerprint: str = ""
    staff_workbook: Optional[Path] = None


STAFF_REPORTS_DIR = "Báo cáo đối soát"
STAFF_WORKBOOK = "Đối soát tồn bãi.xlsx"


def _write_staff_report(ctx, output_dir):
    from reports.staff_workbook import write_staff_workbook
    from utils.rc_excel import report_io_path

    reports = output_dir / STAFF_REPORTS_DIR
    reports.mkdir(exist_ok=True)
    label = ctx.period_end.strftime("%Y-%m-%d %Hh%M")
    for revision in count(1):
        location = reports / (label if revision == 1 else f"{label} ({revision})")
        io_location = report_io_path(location)
        try:
            io_location.mkdir()
        except FileExistsError:
            continue
        try:
            draft = io_location / ".dang-tao.xlsx"
            write_staff_workbook(ctx, draft)
            draft.replace(io_location / STAFF_WORKBOOK)
        except Exception:
            draft.unlink(missing_ok=True)
            io_location.rmdir()
            raise
        return location / STAFF_WORKBOOK


def _hash_file(path):
    h = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _stage(group, root):
    root = Path(root)
    selected, origins = {}, {}
    used = set()
    source_by_path = {Path(source.path).resolve(): source for source in group.sources}
    allowed = {"ton_cu", "ton_moi", "gate_in", "gate_out", "gate_combined", "nhap_tau", "xuat_tau", "nhap_shifting", "xuat_shifting", "shifting_combined", "nhapxuat_combined"}
    for role, original in group.files.items():
        if role not in allowed:
            raise ValueError(f"Vai trò nguồn không được hỗ trợ: {role}")
        original = Path(original).resolve(strict=True)
        if original in used:
            raise ValueError("Một workbook không thể được chọn cho hai vai trò.")
        used.add(original)
        source = source_by_path.get(original)
        if source is None or not source.sha256 or _hash_file(original) != source.sha256:
            raise ValueError(f"File đã thay đổi sau khi kiểm tra: {original.name}")
        target = root / role / original.name
        target.parent.mkdir()
        shutil.copyfile(original, target)
        if _hash_file(target) != source.sha256 or _hash_file(original) != source.sha256:
            raise ValueError(f"Không xác minh được bản sao nguồn: {original.name}")
        selected[role] = str(target.relative_to(root))
        origins[role] = {"path": str(original), "sha256": source.sha256}
    return root, selected, origins


def _result_is_published_history(result):
    """Confirm a report remains in the current hash-linked publication chain."""
    from core.rc_publish import current_publication
    from core.vtos_period import _load_predecessor, _verify_replay_workbook
    branch = Path(result.report_folder).parent
    current = current_publication(branch)
    if current is None:
        return False
    folder, manifest = current.report_folder, current.manifest
    seen = set()
    while True:
        if folder.name in seen:
            return False
        seen.add(folder.name)
        _verify_replay_workbook(folder, manifest)
        if folder.resolve() == Path(result.report_folder).resolve():
            return True
        reference = manifest.get("vtos_period", {}).get("predecessor")
        if reference is None:
            return False
        folder, manifest = _load_predecessor(branch, reference)


def run_excel_import(plan, output_dir, *, decisions=None, gate_confirmations=None, prior_results=None,
                     update_status=None, update_progress=None):
    """Run each group using its own opening workbook.

    `decisions` contains explicit group-key-to-B14-path selections; a planner-provided
    selected decision workbook may also be used. `gate_confirmations` are explicit
    booleans; missing is never interpreted as confirmation.
    """
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    staging = output_dir / ".excel-import-staging"
    staging.mkdir(exist_ok=True)
    decisions = decisions or {}
    gate_confirmations = gate_confirmations or {}
    prior_results = prior_results or {}
    groups = sorted(plan.groups, key=lambda group: (group.closing is None, str(group.closing or ""), group.key))
    results = []
    for group in groups:
        if group.issues or group.closing is None or (group.opening is None and "ton_cu" not in group.files):
            result = ImportRunResult(group.key, "NEEDS_INFO", error="; ".join(group.issues) or "Thiếu tệp tồn đầu hoặc giờ tồn cuối.")
            results.append(result)
            continue
        branch = output_dir / ("group_" + sha256((str(group.opening) + "|" + group.key).encode()).hexdigest()[:16])
        ctx = None
        origins = {}
        try:
            diagnostic = group.opening is None
            period = VTOSPeriod(group.opening, group.closing, allow_unknown_opening=diagnostic)
            complete = gate_confirmations.get(group.key, getattr(group, "complete_gate_export", None)) is True
            has_window = group.gate_opening is not None and group.gate_closing is not None
            gate_window = (group.gate_opening, group.gate_closing) if complete and has_window else None
            decision_path = decisions.get(group.key, getattr(group, "manual_decisions", None))
            if decision_path is not None:
                decision_path = Path(decision_path).resolve(strict=True)
            source_by_path = {Path(source.path).resolve(): source for source in group.sources}
            bound = {}
            for role, path in group.files.items():
                original = Path(path).resolve(strict=True)
                source = source_by_path.get(original)
                if source is None or not source.sha256 or _hash_file(original) != source.sha256:
                    raise ValueError(f"File đã thay đổi sau khi kiểm tra: {original.name}")
                bound[role] = {"path": str(original), "sha256": source.sha256}
            fingerprint = sha256(json.dumps({"sources":bound, "sheets":group.sheets,
                "opening":str(group.opening), "closing":str(group.closing),
                "gate_opening":str(group.gate_opening), "gate_closing":str(group.gate_closing),
                "gate_source":group.gate_source, "complete":complete, "opening_mode":"selected_workbook",
                "decision_hash":_hash_file(decision_path) if decision_path else None},
                sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            previous = prior_results.get(group.key)
            reuse = (previous is not None and previous.status in ("SUCCESS", "REVIEW_REQUIRED")
                     and previous.input_fingerprint == fingerprint and previous.report_folder is not None
                     and Path(previous.report_folder).is_dir()
                     and previous.staff_workbook is not None and previous.staff_workbook.is_file())
            if reuse and previous.status == "SUCCESS":
                reuse = _result_is_published_history(previous)
            if reuse:
                result = previous
                results.append(result)
                continue
            with tempfile.TemporaryDirectory(prefix="input_", dir=staging) as temp:
                root, files, origins = _stage(group, Path(temp))
                ctx = PipelineContext(input_dir=root, output_dir=branch,
                    run_time=period.closing, period_start=period.opening, period_end=period.closing,
                    time_slot=period.slot, vtos_period=period, selected_files=files,
                    imported_sources=origins, import_gate_complete=complete, import_diagnostic_only=diagnostic,
                    import_sheets=dict(group.sheets), vtos_gate_source=group.gate_source,
                    vtos_gate_window=gate_window, manual_decisions_path=decision_path,
                    update_status=update_status, update_progress=update_progress)
                ctx = ReconciliationPipeline().run(ctx)
            status = "REVIEW_REQUIRED" if ctx.manual_approval_pending else "SUCCESS"
            result = ImportRunResult(group.key, status, ctx.report_folder, source_mapping=origins,
                                     input_fingerprint=fingerprint)
            if ctx.report_folder is not None:
                try:
                    result.staff_workbook = _write_staff_report(ctx, output_dir)
                except Exception as exc:
                    result.error = f"Đã đối soát nhưng chưa tạo được tệp báo cáo: {exc}"
        except Exception as exc:
            result = ImportRunResult(group.key, "FAILED", getattr(ctx, "report_folder", None), str(exc), origins)
        results.append(result)
    return results
