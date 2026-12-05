# File: core/pipeline.py — @2026 v1.0
"""
Reconciliation Pipeline using the Pipeline/Chain-of-Responsibility pattern.

Replaces the monolithic run_full_reconciliation_process() function with
composable, testable pipeline steps.

Usage:
    pipeline = ReconciliationPipeline()
    result = pipeline.run(PipelineContext(input_dir=..., output_dir=...))
"""

import logging
from uuid import uuid4
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from core.vtos_period import VTOSPeriod
from typing import Optional, Callable, Dict, Any, List
import pandas as pd

from utils.rc_excel import report_io_path
from utils.exceptions import (
    DataLoadError, ValidationError, ReconciliationError, ReportGenerationError
)


# ============ PIPELINE CONTEXT ============

@dataclass
class PipelineContext:
    """
    Shared context passed between pipeline steps.
    
    Each step reads from and writes to this context.
    """
    # Inputs
    input_dir: Path
    output_dir: Path
    
    # Callbacks for GUI integration
    update_status: Optional[Callable[[str], None]] = None
    update_progress: Optional[Callable[[int], None]] = None
    confirm_missing_ton_cu: Optional[Callable[[str], bool]] = None
    
    # Runtime state (populated by steps)
    run_time: datetime = field(default_factory=datetime.now)
    selected_files: Optional[Dict[str, str]] = None
    period_start: Optional[datetime] = None
    period_end: Optional[datetime] = None
    time_slot: Optional[str] = None
    opening_snapshot: Optional[pd.DataFrame] = None
    run_id: str = field(default_factory=lambda: uuid4().hex)
    input_manifest: Dict[str, Any] = field(default_factory=dict)
    source_accounting: Dict[str, Any] = field(default_factory=dict)
    loaded_rows: Dict[str, int] = field(default_factory=dict)
    report_hashes: Dict[str, str] = field(default_factory=dict)
    baseline_origin: str = "unresolved"
    report_folder: Optional[Path] = None
    files_to_process: Dict[str, str] = field(default_factory=dict)
    file_dfs: Dict[str, pd.DataFrame] = field(default_factory=dict)
    ton_cu_from_db: Optional[pd.DataFrame] = None
    quality_warnings: List[str] = field(default_factory=list)
    main_results: Dict[str, Any] = field(default_factory=dict)
    simple_results: Dict[str, Any] = field(default_factory=dict)
    inventory_change_results: Dict[str, Any] = field(default_factory=dict)
    operator_analysis_result: Dict[str, Any] = field(default_factory=dict)
    delta_analysis_result: Any = None
    v51_check_results: Dict[str, Any] = field(default_factory=dict)
    current_summary_df: Optional[pd.DataFrame] = None
    final_results: Dict[str, Any] = field(default_factory=dict)
    stock_files: Dict[str, str] = field(default_factory=dict)
    stock_sheets: Dict[str, str] = field(default_factory=dict)
    import_sheets: Dict[str, str] = field(default_factory=dict)
    imported_sources: Optional[Dict[str, Any]] = None
    import_gate_complete: Optional[bool] = None
    import_diagnostic_only: bool = False
    vtos_period: Optional[VTOSPeriod] = None
    vtos_evidence: Dict[str, Any] = field(default_factory=dict)
    prior_replay: Optional[pd.DataFrame] = None
    prior_gate_events: set = field(default_factory=set)
    early_gate_rows: List[pd.DataFrame] = field(default_factory=list)
    vtos_gate_window: Optional[tuple[datetime, datetime]] = None
    carrier_gate_coverage: Optional[tuple[datetime, datetime, str]] = None
    vtos_gate_source: Optional[str] = None
    vtos_gate_roles: tuple[str, ...] = ()
    manual_decisions_path: Optional[Path] = None
    period_exceptions: List[pd.DataFrame] = field(default_factory=list)
    sequence_exceptions: List[pd.DataFrame] = field(default_factory=list)

    @property
    def manual_list_replay(self):
        return self.vtos_gate_roles == ("gate_in", "gate_out")

    @property
    def manual_approval_pending(self):
        return self.vtos_period is not None and (not self.main_results.get("manual_stock_approved", False) or self.import_gate_complete is False or self.import_diagnostic_only)
    
    def notify(self, message: str, progress: Optional[int] = None):
        """Send status update and optional progress."""
        logging.info(message)
        if self.update_status:
            self.update_status(message)
        if progress is not None and self.update_progress:
            self.update_progress(progress)


# ============ PIPELINE STEP BASE ============

class PipelineStep(ABC):
    """Abstract base class for pipeline steps."""
    
    @property
    @abstractmethod
    def name(self) -> str:
        """Step name for logging."""
        pass
    
    @abstractmethod
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        """
        Execute this step.
        
        Args:
            ctx: Pipeline context with current state
            
        Returns:
            Updated pipeline context
            
        Raises:
            Any exception to abort the pipeline
        """
        pass
    
    def __repr__(self):
        return f"<{self.__class__.__name__}>"


def _import_manifest_origins(ctx, manifest):
    """Bind staged bytes to their original physical files in every source manifest."""
    if ctx.imported_sources is None:
        return manifest
    from core.rc_manifest import sha256
    if set(ctx.imported_sources) != set(ctx.files_to_process):
        raise ValidationError("Nguồn nhập Excel không khớp vai trò đã chọn.")
    for role, origin in ctx.imported_sources.items():
        path = Path(origin["path"])
        if sha256(path) != origin["sha256"] or manifest[role]["sha256"] != origin["sha256"]:
            raise DataLoadError("File nguồn đã thay đổi trong khi nhập Excel.")
        manifest[role]["original_path"] = str(path)
        manifest[role]["original_name"] = path.name
    return manifest


# ============ CONCRETE STEPS ============

class SetupStep(PipelineStep):
    """Step 1: Setup output directory and run timestamp."""
    
    @property
    def name(self) -> str:
        return "Setup"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from core.rc_manifest import write_manifest
        if ctx.vtos_period is not None:
            expected = (ctx.vtos_period.opening, ctx.vtos_period.closing, ctx.vtos_period.closing, ctx.vtos_period.slot)
            if (ctx.period_start, ctx.period_end, ctx.run_time, ctx.time_slot) != expected:
                raise ValidationError("Mốc tồn VTOS không khớp với kỳ đang chạy.")
            if ctx.period_start is None and (ctx.imported_sources is None or not ctx.import_diagnostic_only):
                raise ValidationError("Thiếu giờ tồn đầu cho kỳ báo cáo.")
            ctx.vtos_evidence = ctx.vtos_period.evidence()
            ctx.vtos_evidence["manual_workflow"] = True
            if ctx.imported_sources is not None:
                ctx.vtos_evidence["source_mode"] = "SELECTED_EXCEL_IMPORT"
                ctx.vtos_evidence["opening_stock_source"] = ctx.imported_sources.get("ton_cu")
                ctx.vtos_evidence["opening_clock_confirmed"] = ctx.period_start is not None
                ctx.vtos_evidence["diagnostic_only"] = ctx.import_diagnostic_only
                ctx.vtos_evidence["complete_gate_export_confirmed"] = ctx.import_gate_complete is True
                ctx.vtos_evidence["declared_gate_export_window"] = (
                    [value.isoformat() for value in ctx.vtos_gate_window] if ctx.vtos_gate_window else None
                )
                ctx.vtos_evidence["imported_sources"] = ctx.imported_sources
            from reports.carrier_scope import declared_gate_coverage
            ctx.carrier_gate_coverage = declared_gate_coverage(ctx.input_dir, ctx.vtos_period, ctx.vtos_gate_window)
            start, end, declaration = ctx.carrier_gate_coverage
            ctx.vtos_evidence["carrier_gate_export"] = {
                "window": [start.isoformat(), end.isoformat()], "declaration": declaration,
            }
        ctx.notify("Bắt đầu quy trình đối soát...", progress=0)
        stamp = ctx.run_time.strftime("N%d.%m.%Y")
        slot = f"_{ctx.time_slot}" if ctx.time_slot else ""
        ctx.report_folder = ctx.output_dir / f"Report_{stamp}{slot}_{datetime.now():%Hh%M%S}_{ctx.run_id[:12]}"
        report_io_path(ctx.report_folder).mkdir(parents=True, exist_ok=False)
        write_manifest(ctx, "RUNNING")
        return ctx


class FindFilesStep(PipelineStep):
    """Step 2: Scan input directory for data files."""
    
    @property
    def name(self) -> str:
        return "FindFiles"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from config import STOCK_SOURCE_ROLES
        from core.batch_processor import is_checked_stock_reference
        from core_logic import find_input_files_from_dir
        from core.rc_manifest import source_manifest
        ctx.notify("Đang tìm kiếm file đầu vào...", progress=5)
        if ctx.selected_files is not None and ctx.stock_files:
            raise ValidationError("Chọn file tồn qua một cơ chế duy nhất.")
        ctx.files_to_process = (
            dict(ctx.selected_files) if ctx.selected_files is not None
            else find_input_files_from_dir(ctx.input_dir, require_current_stock=False, stock_files=ctx.stock_files)
        )
        if ctx.vtos_period is not None:
            from reports.carrier_scope import select_gate_sources
            ctx.vtos_gate_roles = select_gate_sources(ctx.files_to_process, ctx.input_dir, ctx.vtos_gate_source)
            ignored_gate = {"gate_combined", "gate_in", "gate_out"} - set(ctx.vtos_gate_roles)
            ctx.vtos_evidence["gate_source_roles"] = list(ctx.vtos_gate_roles)
            ctx.vtos_evidence["ignored_gate_sources"] = {
                role: ctx.files_to_process.pop(role) for role in sorted(ignored_gate) if role in ctx.files_to_process
            }
        from data.data_loader import initialize_source_accounting
        initialize_source_accounting(ctx.source_accounting, ctx.files_to_process)
        if 'ton_moi' not in ctx.files_to_process:
            ctx.source_accounting['ton_moi'] = {
                'file': None, 'sha256': None, 'status': 'error', 'complete': False,
                'error': 'MISSING_REQUIRED_SOURCE', 'sheets': [],
            }
            raise DataLoadError("Thiếu file TỒN MỚI.")
        if any(ctx.files_to_process.get(k) for k in ('duplicate_warnings', 'conflict_warnings')):
            conflicts = {k: ctx.files_to_process[k] for k in ('duplicate_warnings', 'conflict_warnings')
                         if ctx.files_to_process.get(k)}
            raise ValidationError("Có nguồn trùng/xung đột; phải chọn lại file trước khi chạy.", conflicts)
        for role, value in ctx.files_to_process.items():
            if role in ('duplicate_warnings', 'conflict_warnings'):
                continue
            for name in value if isinstance(value, list) else [value]:
                path = ctx.input_dir / name
                if is_checked_stock_reference(path.name) or is_checked_stock_reference(path.resolve().name):
                    ctx.source_accounting[role].update(status="error", error="CHECKED_STOCK_REFERENCE")
                    raise ValidationError(f"Giữ riêng bản tồn đã kiểm tra: {name}.")
        invalid_sheet_roles = ctx.stock_sheets.keys() - (ctx.files_to_process.keys() & set(STOCK_SOURCE_ROLES))
        if invalid_sheet_roles:
            raise ValidationError(f"Không có file tồn tương ứng: {', '.join(sorted(invalid_sheet_roles))}.")
        invalid_import_sheets = ctx.import_sheets.keys() - ctx.files_to_process.keys()
        if invalid_import_sheets or (ctx.import_sheets and ctx.imported_sources is None):
            raise ValidationError("Lựa chọn sheet nhập Excel không khớp tệp đã chọn.")
        if ctx.vtos_period is not None:
            if "ton_cu" not in ctx.files_to_process:
                raise ValidationError("Kỳ VTOS cần tệp tồn đầu độc lập tại mốc đã khai báo.")
        ctx.input_manifest = _import_manifest_origins(ctx, source_manifest(
            ctx.input_dir, ctx.files_to_process, source_accounting=ctx.source_accounting, gate_window=ctx.vtos_gate_window,
            manual_decisions=ctx.manual_decisions_path,
        ))
        return ctx


class HandleMissingTonCuStep(PipelineStep):
    """Step 3: Handle missing TON CU file (load from DB if available)."""
    
    @property
    def name(self) -> str:
        return "HandleMissingTonCu"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from core.rc_integrity import exact_previous_snapshot
        from core.rc_manifest import verify_saved_snapshot
        from utils.history_db import HistoryDatabase
        has_excel = 'ton_cu' in ctx.files_to_process
        if has_excel:
            ctx.baseline_origin = 'excel'
        if ctx.vtos_period is not None and ctx.imported_sources is not None:
            if not has_excel:
                raise DataLoadError("Bộ Excel thiếu tệp TỒN CŨ.")
            ctx.vtos_evidence["predecessor"] = None
            return ctx
        if ctx.vtos_period is not None:
            from core.rc_publish import current_publication
            from core.vtos_period import verified_vtos_predecessor
            prior = current_publication(ctx.output_dir)
            ctx.prior_replay, ctx.prior_gate_events, ctx.vtos_evidence["predecessor"] = (
                verified_vtos_predecessor(ctx.output_dir, prior, ctx.vtos_period)
            )
            return ctx
        if ctx.opening_snapshot is not None and not ctx.opening_snapshot.empty:
            if has_excel:
                return ctx  # LoadData compares both sources after reading Excel.
            ctx.ton_cu_from_db = ctx.opening_snapshot.copy()
            ctx.baseline_origin = 'previous_successful_period'
            return ctx
        if not has_excel and ctx.period_start is None:
            if ctx.confirm_missing_ton_cu is None or not ctx.confirm_missing_ton_cu(
                    'Thiếu TỒN CŨ. Có muốn dùng snapshot full-day đúng ngày hôm trước không?'):
                raise DataLoadError('Thiếu TỒN CŨ; không tự suy đoán baseline.')
        db = HistoryDatabase(ctx.output_dir, read_only=True)
        snapshot = None
        if db.supports_snapshot_recovery():
            snapshot = exact_previous_snapshot(db, ctx.run_time.date(), ctx.time_slot)
        if snapshot is None or snapshot.empty:
            if has_excel:
                return ctx
            raise DataLoadError('Không có snapshot chính xác của kỳ liền trước; cần file TỒN CŨ.')
        if not verify_saved_snapshot(db, ctx.run_time.date(), ctx.time_slot, snapshot):
            if has_excel:
                return ctx
            raise DataLoadError('Snapshot kỳ trước chưa có bằng chứng SUCCESS/hash khớp; dùng file TỒN CŨ đã xác minh.')
        if has_excel:
            ctx.opening_snapshot = snapshot
            return ctx
        ctx.ton_cu_from_db = snapshot
        ctx.baseline_origin = 'exact_previous_verified_database_snapshot'
        return ctx


class LoadDataStep(PipelineStep):
    """Step 4: Load and transform all data files (with parallel loading if available)."""
    
    @property
    def name(self) -> str:
        return "LoadData"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from data.data_loader import load_all_data
        from core.rc_integrity import snapshot_digest
        from core.rc_manifest import source_manifest
        ctx.notify("Đang tải và làm sạch dữ liệu...", progress=10)
        # Sequential path until safe parallel split/validation parity is proven.
        ctx.file_dfs = load_all_data(
            ctx.files_to_process, ctx.input_dir, report_io_path(ctx.report_folder),
            source_accounting=ctx.source_accounting, stock_sheets={**ctx.stock_sheets, **ctx.import_sheets},
            manual_vtos=ctx.vtos_period is not None, legacy_meridiem=ctx.vtos_gate_roles == ("gate_in", "gate_out"),
        )
        if _import_manifest_origins(ctx, source_manifest(ctx.input_dir, ctx.files_to_process,
                           source_accounting=ctx.source_accounting, gate_window=ctx.vtos_gate_window,
                           manual_decisions=ctx.manual_decisions_path)) != ctx.input_manifest:
            raise DataLoadError('File nguồn thay đổi trong quá trình đọc.')
        if ctx.ton_cu_from_db is not None:
            ctx.file_dfs['ton_cu'] = ctx.ton_cu_from_db.copy()
        if 'ton_cu' in ctx.files_to_process and ctx.opening_snapshot is not None:
            prior_digest = snapshot_digest(ctx.opening_snapshot)
            excel_digest = snapshot_digest(ctx.file_dfs['ton_cu'])
            if prior_digest != excel_digest:
                raise ValidationError(
                    'TỒN CŨ không khớp TỒN MỚI kỳ liền trước (mã hoặc thuộc tính); '
                    f'cần đối chiếu nguồn. SHA-256 Excel={excel_digest}, kỳ trước={prior_digest}.'
                )
        ctx.loaded_rows = {key: len(value) for key, value in ctx.file_dfs.items()}
        return ctx


class ValidateDataStep(PipelineStep):
    """Step 5: Validate data structure and quality."""
    
    @property
    def name(self) -> str:
        return "ValidateData"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from data.data_validator import validate_dataframes_structure, validate_dataframes_quality
        from config import Col, REQUIRED_COLUMNS_PER_FILE, DATA_VALIDATION_RULES, INBOUND_KEYS, OUTBOUND_KEYS
        from core.rc_integrity import validate_and_scope, stock_attribute_issues
        ctx.notify("Đang kiểm tra chất lượng dữ liệu...", progress=30)
        if ctx.vtos_period is not None:
            for key, frame in ctx.file_dfs.items():
                if key in {"ton_cu", "ton_moi"} or "Hãng KT" not in frame:
                    continue
                if Col.OPERATOR not in frame:
                    frame[Col.OPERATOR] = frame["Hãng KT"]
                else:
                    from core.rc_integrity import blank_values
                    primary, alias = frame[Col.OPERATOR], frame["Hãng KT"]
                    missing = blank_values(primary)
                    conflicts = ~missing & ~blank_values(alias) & primary.astype(str).str.strip().ne(alias.astype(str).str.strip())
                    if conflicts.any():
                        from data.data_loader import record_source_rows
                        from utils.rc_excel import write_text_excel
                        record_source_rows(ctx.source_accounting, frame.loc[conflicts], "rejected", "VTOS_CARRIER_ALIAS_CONFLICT")
                        write_text_excel(frame.loc[conflicts], report_io_path(ctx.report_folder / "vtos_carrier_alias_conflicts.xlsx"))
                        raise ValidationError(f"{key}: Hãng khai thác và Hãng KT mâu thuẫn. Xem chứng từ nguồn.")
                    frame[Col.OPERATOR] = primary.where(~missing, alias)
            from reports.carrier_scope import carrier_gate_time_issues
            issues = carrier_gate_time_issues(ctx.file_dfs, ctx.vtos_period.closing, include_invalid=True)
            if issues:
                ctx.final_results["carrier_reports"] = {
                    name: {"status": "BLOCKED", "reasons": list(reasons),
                           "boundary_rows": reasons.get("UNRESOLVED_REPORT_BOUNDARY", []),
                           "invalid_time_rows": reasons.get("INVALID_GATE_TIME", [])}
                    for name, reasons in issues.items()
                }
        ctx.file_dfs = validate_and_scope(
            ctx.file_dfs, report_io_path(ctx.report_folder), ctx.period_start, ctx.period_end or ctx.run_time,
            source_accounting=ctx.source_accounting, vtos_period=ctx.vtos_period,
            gate_warnings=ctx.early_gate_rows, prior_gate_events=ctx.prior_gate_events,
            manual_list_replay=ctx.manual_list_replay, period_exceptions=ctx.period_exceptions,
            sequence_exceptions=ctx.sequence_exceptions,
        )
        if not validate_dataframes_structure(ctx.file_dfs, REQUIRED_COLUMNS_PER_FILE):
            raise ValidationError("Dữ liệu không đủ cấu trúc tối thiểu.")
        ctx.quality_warnings = validate_dataframes_quality(ctx.file_dfs, DATA_VALIDATION_RULES)
        ctx.quality_warnings.extend(stock_attribute_issues(ctx.file_dfs))
        if ctx.period_exceptions:
            count = sum(map(len, ctx.period_exceptions))
            ctx.vtos_evidence["unresolved_period_rows"] = count
            ctx.quality_warnings.append(f"{count} dòng chưa xác định được kỳ. Xem outside_period.xlsx.")
        if ctx.sequence_exceptions:
            count = sum(map(len, ctx.sequence_exceptions))
            ctx.vtos_evidence["sequence_review_rows"] = count
            ctx.quality_warnings.append(f"{count} lượt cần so chuỗi chứng từ. Xem manual_sequence_review.xlsx.")
        if ctx.vtos_period is not None:
            from core.vtos_period import gate_event_keys
            ctx.vtos_evidence["gate_event_keys"] = sorted(
                digest for role in ("gate_in", "gate_out") for digest in gate_event_keys(ctx.file_dfs[role], role)
            )
            count = sum(map(len, ctx.early_gate_rows))
            ctx.vtos_evidence["gate_before_opening"] = count if ctx.period_start else None
            if count:
                policy = ("danh sách GATE chưa xác nhận đầy đủ; kết quả chỉ để kiểm tra"
                          if ctx.import_gate_complete is False else "danh sách VTOS đã xác nhận")
                ctx.quality_warnings.append(
                    f"{count} dòng GATE có giờ trước mốc tồn đầu, được giữ theo {policy}."
                )
        if ctx.period_start is None:
            warning = ("Dùng danh sách TỒN CŨ trong bộ Excel. Giờ tồn đầu chưa được xác nhận."
                       if ctx.imported_sources is not None else "Chưa có mốc đầu kỳ tường minh; xác minh bộ file nguồn.")
            ctx.quality_warnings.append(warning)
        missing = [key for key in (*INBOUND_KEYS, *OUTBOUND_KEYS) if key not in ctx.file_dfs]
        if missing:
            ctx.quality_warnings.append('Nguồn không cung cấp (cần xác nhận không phát sinh): ' + ', '.join(missing))
        for key in ('ton_cu', 'ton_moi'):
            required = (Col.FE, Col.ISO, Col.LOCATION)
            absent = [col for col in required if col not in ctx.file_dfs[key]]
            if absent:
                ctx.quality_warnings.append(f'{key}: chưa đủ thuộc tính kiểm tra: {absent}')
        return ctx


class ReconcileStep(PipelineStep):
    """Step 6: Run main reconciliation (Rule Engine)."""
    
    @property
    def name(self) -> str:
        return "Reconcile"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        ctx.notify("Đang chạy đối soát chính (Rule Engine)...", progress=40)
        
        from core.reconciliation_engine import perform_reconciliation
        ctx.main_results = perform_reconciliation(
            ctx.file_dfs, report_io_path(ctx.report_folder), ctx.run_time,
            period_scoped=ctx.period_end is not None and (ctx.period_start is not None or ctx.vtos_period is not None),
            retain_replay_stock=ctx.vtos_period is not None,
            manual_list_replay=ctx.manual_list_replay,
        )
        
        if not ctx.main_results:
            raise ReconciliationError(
                "Quá trình đối soát chính không thành công.",
                {"step": "perform_reconciliation", "run_time": str(ctx.run_time)}
            )
        if ctx.vtos_period is not None:
            from config import Col
            from core.vtos_period import stock_attribute_differences
            from core.rc_integrity import snapshot_digest
            from utils.rc_excel import write_text_excel
            main = ctx.main_results
            replay, raw = main["vtos_replayed_stock"], ctx.file_dfs["ton_moi"]
            from core.manual_reconciliation import calculate_manual_stock, evaluate_manual_reconciliation
            manual_stock = replay if ctx.manual_list_replay else calculate_manual_stock(ctx.file_dfs)
            main["manual_b11"] = manual_stock
            ctx.vtos_evidence["b11_stock_rows"] = len(manual_stock)
            reviewed = evaluate_manual_reconciliation(
                ctx.file_dfs, manual_stock, decisions_path=ctx.manual_decisions_path,
                period_exceptions=pd.concat(ctx.period_exceptions, ignore_index=True) if ctx.period_exceptions else None,
                sequence_exceptions=pd.concat(ctx.sequence_exceptions, ignore_index=True) if ctx.sequence_exceptions else None,
            )
            if ctx.import_gate_complete is False or ctx.import_diagnostic_only:
                reviewed["b14_decisions_complete"] = reviewed["approved_stock"] is not None
                reviewed["approved_stock"] = None
                reviewed["approval_digest"] = None
                ctx.quality_warnings.append("Kết quả chỉ để kiểm tra: nguồn GATE hoặc bàn giao kỳ trước chưa được xác minh.")
            main["manual_reconciliation"] = reviewed
            main["manual_approved_stock"] = reviewed["approved_stock"]
            main["manual_stock_approved"] = reviewed["approved_stock"] is not None
            main["manual_approval_digest"] = reviewed["approval_digest"]
            ctx.vtos_evidence["manual_reconciliation"] = {
                "status": "APPROVED" if main["manual_stock_approved"] else "PENDING",
                "pending_count": reviewed["pending_count"],
                "approval_digest": reviewed["approval_digest"],
            }
            ctx.vtos_evidence["manual_stock_approved"] = main["manual_stock_approved"]
            ctx.vtos_evidence["manual_approval_digest"] = main["manual_approval_digest"]
            if ctx.manual_approval_pending:
                ctx.quality_warnings.append("Còn chứng từ cần xử lý đến B14. Kết quả dùng để kiểm tra, chưa chốt tồn.")
            raw_delta = stock_attribute_differences(replay, raw)
            main["vtos_attribute_differences"] = raw_delta
            main["vtos_gate_warnings"] = (
                pd.concat(ctx.early_gate_rows, ignore_index=True) if ctx.early_gate_rows else pd.DataFrame()
            ).reindex(columns=[Col.CONTAINER, Col.MOVE_TYPE, Col.SOURCE_FILE, "SourceSheet",
                               "SourceRow", "SourceSHA256", Col.TRANSACTION_TIME, "TransactionTimeField",
                               "OriginalTransactionTime", "WarningReason"])
            main["counts"]["ton_phat_lai"] = len(replay)
            ctx.vtos_evidence.update(
                replay_stock_rows=len(replay),
                replay_snapshot_digest=snapshot_digest(replay),
                raw_vtos_stock_rows=len(raw),
                raw_vtos_snapshot_digest=snapshot_digest(raw),
                closing_attribute_differences=raw_delta["ThuocTinh"].value_counts().to_dict(),
            )
            if not raw_delta.empty:
                ctx.quality_warnings.append(f"{len(raw_delta)} thuộc tính khác nhau giữa tồn phát lại và tồn VTOS.")
            if ctx.prior_replay is not None:
                opening = ctx.file_dfs["ton_cu"]
                prior_ids = set(ctx.prior_replay[Col.CONTAINER])
                opening_ids = set(opening[Col.CONTAINER])
                missing = sorted(prior_ids - opening_ids)
                extra = sorted(opening_ids - prior_ids)
                ctx.vtos_evidence["handover"] = {
                    "prior_rows": len(prior_ids), "opening_rows": len(opening_ids),
                    "missing": len(missing), "extra": len(extra),
                }
                if missing or extra:
                    differences = pd.DataFrame(
                        [(cid, "MISSING_IN_OPENING") for cid in missing] + [(cid, "EXTRA_IN_OPENING") for cid in extra],
                        columns=[Col.CONTAINER, "Exception"],
                    )
                    write_text_excel(differences, report_io_path(ctx.report_folder / "vtos_handover_ids.xlsx"))
                    raise ValidationError("Danh sách tồn đầu khác tồn phát lại kỳ trước. Xem vtos_handover_ids.xlsx.")
                handover = stock_attribute_differences(ctx.prior_replay, opening)
                main["vtos_handover_differences"] = handover
                ctx.vtos_evidence["handover"]["attribute_differences"] = handover["ThuocTinh"].value_counts().to_dict()
                if not handover.empty:
                    ctx.quality_warnings.append(f"{len(handover)} thuộc tính thay đổi giữa hai bản bàn giao.")
        
        return ctx


class CrossCheckStep(PipelineStep):
    """Step 7: Cross-check with SourceKey method."""
    
    @property
    def name(self) -> str:
        return "CrossCheck"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        ctx.notify("Đang chạy kiểm tra chéo (SourceKey)...", progress=60)
        
        from core.advanced_checker import perform_simple_reconciliation
        if ctx.manual_list_replay:
            from config import Col
            from core.manual_reconciliation import calculate_manual_stock
            from core.rc_integrity import verify_inventory_counts
            computed = calculate_manual_stock(ctx.file_dfs)
            calculated = set(computed[Col.CONTAINER])
            raw = set(ctx.file_dfs["ton_moi"][Col.CONTAINER])
            ctx.simple_results = {"khop": calculated & raw, "thieu": calculated - raw, "thua": raw - calculated}
            verify_inventory_counts(ctx.main_results, ctx.simple_results)
            return ctx
        ctx.simple_results = perform_simple_reconciliation(ctx.file_dfs)
        from core.rc_integrity import verify_inventory_counts
        verify_inventory_counts(ctx.main_results, ctx.simple_results)
        from core.rc_integrity import movement_sequence
        replay = movement_sequence(ctx.file_dfs)
        if replay['balance'] != ctx.main_results['counts']['ton_ly_thuyet'] or replay['expected'] != (set(ctx.simple_results['khop']) | set(ctx.simple_results['thieu'])):
            raise ValidationError('Đối soát trạng thái không khớp chuỗi giao dịch.')
        
        return ctx


class AnalyzeStep(PipelineStep):
    """Step 8: Analyze inventory changes and operators."""
    
    @property
    def name(self) -> str:
        return "Analyze"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        ctx.notify("Đang phân tích biến động tồn bãi...", progress=70)
        
        from core.inventory_checker import compare_inventories
        from reports.operator_analyzer import analyze_by_operator
        from core.duplicate_checker import run_all_duplicate_checks
        from config import Col
        
        ctx.inventory_change_results = compare_inventories(ctx.file_dfs)
        ctx.operator_analysis_result = analyze_by_operator(
            ctx.file_dfs,
            operator_mismatch=ctx.main_results.get('operator_mismatch'),
        )
        carrier_exceptions = ctx.operator_analysis_result['carrier_scope'].exceptions
        if not carrier_exceptions.empty:
            held = carrier_exceptions[Col.CONTAINER].nunique()
            ctx.quality_warnings.append(f'{held} container giữ lại để xác minh hãng hoặc nguồn giao dịch.')
        
        ctx.notify("Đang chạy kiểm tra lỗi nâng cao...", progress=75)
        ctx.v51_check_results = run_all_duplicate_checks(ctx.file_dfs)
        if ctx.main_results.get('counts', {}).get('operator_mismatch', 0):
            ctx.quality_warnings.append('Hãng khai thác giữa tồn lý thuyết và thực tế chưa khớp; cần xác minh.')
        
        return ctx


class SummarizeStep(PipelineStep):
    """Step 9: Create summary DataFrame and delta analysis."""
    
    @property
    def name(self) -> str:
        return "Summarize"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        ctx.notify("Đang tạo tóm tắt và phân tích Delta...", progress=80)
        
        from core_logic import create_summary_dataframe
        from core.delta_checker import perform_delta_analysis
        import config
        
        ctx.current_summary_df = create_summary_dataframe(
            ctx.main_results, ctx.simple_results, ctx.inventory_change_results
        )
        
        ctx.delta_analysis_result = perform_delta_analysis(
            ctx.current_summary_df.set_index('Hang muc'),
            ctx.output_dir,
            ctx.report_folder.name,
            ctx.period_end or ctx.run_time,
            ctx.time_slot,
        )
        
        return ctx


class BuildResultsStep(PipelineStep):
    """Step 10: Assemble final results dictionary."""
    
    @property
    def name(self) -> str:
        return "BuildResults"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        ctx.main_results['v51_checks'] = ctx.v51_check_results
        
        ctx.final_results = {
            "main_results": ctx.main_results,
            "simple_results": ctx.simple_results,
            "inventory_change_results": ctx.inventory_change_results,
            "operator_analysis_result": ctx.operator_analysis_result,
            "delta_analysis_result": ctx.delta_analysis_result,
            "summary_df": ctx.current_summary_df,
            "quality_warnings": ctx.quality_warnings,
            "report_folder": ctx.report_folder,
            "run_timestamp": ctx.run_time,
            "time_slot": ctx.time_slot,
            "run_id": ctx.run_id
        }
        if ctx.vtos_period is not None:
            from reports.carrier_scope import earliest_carrier_movement_start, gate_export_inputs, matching_stock_source, prior_report_sources
            start, end, declaration = ctx.carrier_gate_coverage
            earliest = earliest_carrier_movement_start(ctx.vtos_period.closing)
            relevant_prior = prior_report_sources(ctx.output_dir, ctx.vtos_evidence["predecessor"], earliest)
            ctx.final_results["carrier_report_context"] = {
                "closing": ctx.vtos_period.closing,
                "opening": ctx.vtos_period.opening,
                "stock_source": matching_stock_source(ctx.input_manifest.get("ton_moi"), ctx.vtos_period.closing),
                "approved_stock": None if ctx.import_gate_complete is False or ctx.import_diagnostic_only else ctx.main_results["manual_approved_stock"],
                "approval_digest": None if ctx.import_gate_complete is False or ctx.import_diagnostic_only else ctx.main_results["manual_approval_digest"],
                "sources": [{
                    "opening": start,
                    "closing": end,
                    "declaration": declaration,
                    "source": gate_export_inputs(ctx.input_manifest),
                }, *relevant_prior],
            }
        
        return ctx


class GenerateReportsStep(PipelineStep):
    """Step 11: Generate Excel reports."""
    
    @property
    def name(self) -> str:
        return "GenerateReports"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from reports.report_generator import create_reports
        from core.rc_manifest import inspect_reports
        ctx.notify("Đang tạo các file báo cáo...", progress=85)
        io_folder = report_io_path(ctx.report_folder)
        try:
            ctx.final_results['report_folder'] = io_folder
            create_reports(ctx.final_results)
            if any(report["status"] == "BLOCKED" for report in ctx.final_results.get("carrier_reports", {}).values()):
                ctx.quality_warnings.append("Có báo cáo hãng chưa đủ căn cứ. Xem Pham_Vi_Hang trong báo cáo tổng hợp theo hãng.")
            ctx.report_hashes = inspect_reports(io_folder, ctx.final_results)
            if ctx.vtos_period is not None:
                ctx.vtos_evidence["carrier_gate_audit"] = True
        finally:
            ctx.final_results['report_folder'] = ctx.report_folder
        if ctx.final_results.get('report_errors'):
            raise ReportGenerationError('Một số báo cáo chưa hoàn tất.', {'errors': ctx.final_results['report_errors']})
        return ctx


class NotifyAndSaveStep(PipelineStep):
    """Step 12: Send email, save results, update history DB."""
    
    @property
    def name(self) -> str:
        return "NotifyAndSave"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from core_logic import save_results
        from utils.history_db import HistoryDatabase
        from core.rc_publish import prepare_state
        from config import Col
        if ctx.period_start is None or ctx.period_end is None:
            ctx.notify('Chỉ xem trước; không cập nhật lịch sử hoặc kết quả chính thức.', progress=95)
            return ctx
        if ctx.manual_approval_pending:
            ctx.notify("Giữ kết quả để kiểm tra B14, chưa cập nhật tồn bàn giao.", progress=95)
            return ctx
        ctx.notify('Chuẩn bị trạng thái mới (chưa công bố)...', progress=90)
        state_dir = prepare_state(ctx.output_dir, ctx.run_id, HistoryDatabase.DB_FILENAME)
        history = HistoryDatabase(state_dir, migrate_legacy=True)
        snapshot = ctx.main_results["manual_approved_stock"] if ctx.vtos_period is not None else ctx.file_dfs['ton_moi']
        saved = history.save_daily_snapshot_with_slot(snapshot, ctx.run_time, ctx.time_slot)
        if saved != len(snapshot):
            raise ReportGenerationError('Snapshot không lưu đủ số container.')
        moves = ctx.main_results.get('master_log', pd.DataFrame())
        if not moves.empty:
            history.save_transactions(moves[moves[Col.SOURCE_KEY] != 'ton_cu'], ctx.run_time)
        history.save_run(ctx.final_results)
        saved_results = ctx.final_results.copy()
        saved_results.pop('carrier_report_expected', None)
        saved_results.pop('carrier_report_context', None)
        saved_results['operator_analysis_result'] = ctx.operator_analysis_result.copy()
        saved_results['operator_analysis_result'].pop('carrier_scope', None)
        save_results(saved_results, state_dir)
        ctx.notify('Đã chuẩn bị trạng thái mới; email tự động tắt.', progress=95)
        return ctx


# ============ PIPELINE ============

class ReconciliationPipeline:
    """
    Orchestrates the full reconciliation workflow as a series of steps.
    
    Each step is independent and testable. Steps can be added, removed,
    or replaced without modifying other steps.
    
    Usage:
        pipeline = ReconciliationPipeline()
        ctx = pipeline.run(PipelineContext(
            input_dir=Path('./data_input'),
            output_dir=Path('./data_output')
        ))
        print(f"Report saved to: {ctx.report_folder}")
    """
    
    DEFAULT_STEPS = [
        SetupStep,
        FindFilesStep,
        HandleMissingTonCuStep,
        LoadDataStep,
        ValidateDataStep,
        ReconcileStep,
        CrossCheckStep,
        AnalyzeStep,
        SummarizeStep,
        BuildResultsStep,
        GenerateReportsStep,
        NotifyAndSaveStep,
    ]
    
    def __init__(self, steps: Optional[List] = None):
        """
        Initialize pipeline with steps.
        
        Args:
            steps: List of PipelineStep classes. Defaults to DEFAULT_STEPS.
        """
        step_classes = steps or self.DEFAULT_STEPS
        self.steps: List[PipelineStep] = [cls() for cls in step_classes]
    
    def run(self, ctx: PipelineContext) -> PipelineContext:
        from core.rc_manifest import write_manifest, data_status
        from core.rc_publish import current_publication, publication_lock, publish_state
        # One writer for the whole workflow; readers continue using the last published state.
        with publication_lock(ctx.output_dir):
            for step in self.steps:
                try:
                    ctx = step.execute(ctx)
                except Exception as exc:
                    logging.exception('Pipeline step %s failed', step.name)
                    try:
                        write_manifest(ctx, 'PARTIAL' if step.name in ('GenerateReports', 'NotifyAndSave') else 'FAILED', exc)
                    except Exception:
                        logging.exception('Could not write failure manifest')
                    if isinstance(exc, (DataLoadError, ValidationError, ReconciliationError, ReportGenerationError)):
                        raise
                    raise ReconciliationError(f"Pipeline step '{step.name}' failed: {exc}") from exc
            try:
                if ctx.manual_approval_pending:
                    write_manifest(ctx, "REVIEW_REQUIRED")
                elif ctx.period_start is None or ctx.period_end is None:
                    write_manifest(ctx, 'PREVIEW')
                else:
                    write_manifest(ctx, 'SUCCESS')
                    publish_state(ctx.output_dir, ctx.run_id, ctx.report_folder)
            except Exception as exc:
                # If the swap completed before an error surfaced, the new manifest is live.
                generation = current_publication(ctx.output_dir)
                if generation is None or generation.run_id != ctx.run_id:
                    try:
                        write_manifest(ctx, 'PARTIAL', exc)
                    except Exception:
                        logging.exception('Could not mark failed publication')
                    raise ReportGenerationError('Không công bố được kết quả mới.') from exc
                logging.warning('Kết quả đã công bố trước khi ghi nhận lỗi: %s', exc)
            try:
                ctx.notify('Đã xử lý: ' + data_status(ctx), progress=100)
            except Exception:
                logging.exception('Không thể thông báo tiến độ sau khi đã ghi kết quả.')
            return ctx
    
    def add_step(self, step: PipelineStep, position: Optional[int] = None):
        """Add a step to the pipeline."""
        if position is None:
            self.steps.append(step)
        else:
            self.steps.insert(position, step)
    
    def remove_step(self, step_name: str) -> bool:
        """Remove a step by name."""
        for i, step in enumerate(self.steps):
            if step.name == step_name:
                self.steps.pop(i)
                return True
        return False
