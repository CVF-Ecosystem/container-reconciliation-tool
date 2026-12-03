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


# ============ CONCRETE STEPS ============

class SetupStep(PipelineStep):
    """Step 1: Setup output directory and run timestamp."""
    
    @property
    def name(self) -> str:
        return "Setup"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        from core.rc_manifest import write_manifest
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
        from core_logic import find_input_files_from_dir
        from core.rc_manifest import source_manifest
        ctx.notify("Đang tìm kiếm file đầu vào...", progress=5)
        ctx.files_to_process = (
            dict(ctx.selected_files) if ctx.selected_files is not None
            else find_input_files_from_dir(ctx.input_dir, require_current_stock=False)
        )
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
        ctx.input_manifest = source_manifest(
            ctx.input_dir, ctx.files_to_process, source_accounting=ctx.source_accounting,
        )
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
            source_accounting=ctx.source_accounting,
        )
        if source_manifest(ctx.input_dir, ctx.files_to_process, source_accounting=ctx.source_accounting) != ctx.input_manifest:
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
        from config import REQUIRED_COLUMNS_PER_FILE, DATA_VALIDATION_RULES
        from core.rc_integrity import validate_and_scope, stock_attribute_issues
        ctx.notify("Đang kiểm tra chất lượng dữ liệu...", progress=30)
        ctx.file_dfs = validate_and_scope(
            ctx.file_dfs, report_io_path(ctx.report_folder), ctx.period_start, ctx.period_end or ctx.run_time,
            source_accounting=ctx.source_accounting,
        )
        if not validate_dataframes_structure(ctx.file_dfs, REQUIRED_COLUMNS_PER_FILE):
            raise ValidationError("Dữ liệu không đủ cấu trúc tối thiểu.")
        ctx.quality_warnings = validate_dataframes_quality(ctx.file_dfs, DATA_VALIDATION_RULES)
        ctx.quality_warnings.extend(stock_attribute_issues(ctx.file_dfs))
        if ctx.period_start is None:
            ctx.quality_warnings.append('Single mode: chưa có mốc đầu kỳ tường minh; xác minh bộ file nguồn.')
        from config import Col, INBOUND_KEYS, OUTBOUND_KEYS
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
            period_scoped=ctx.period_start is not None and ctx.period_end is not None,
        )
        
        if not ctx.main_results:
            raise ReconciliationError(
                "Quá trình đối soát chính không thành công.",
                {"step": "perform_reconciliation", "run_time": str(ctx.run_time)}
            )
        
        return ctx


class CrossCheckStep(PipelineStep):
    """Step 7: Cross-check with SourceKey method."""
    
    @property
    def name(self) -> str:
        return "CrossCheck"
    
    def execute(self, ctx: PipelineContext) -> PipelineContext:
        ctx.notify("Đang chạy kiểm tra chéo (SourceKey)...", progress=60)
        
        from core.advanced_checker import perform_simple_reconciliation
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
            ctx.report_hashes = inspect_reports(io_folder, ctx.final_results)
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
        ctx.notify('Chuẩn bị trạng thái mới (chưa công bố)...', progress=90)
        state_dir = prepare_state(ctx.output_dir, ctx.run_id, HistoryDatabase.DB_FILENAME)
        history = HistoryDatabase(state_dir, migrate_legacy=True)
        snapshot = ctx.file_dfs['ton_moi']
        saved = history.save_daily_snapshot_with_slot(snapshot, ctx.run_time, ctx.time_slot)
        if saved != len(snapshot):
            raise ReportGenerationError('Snapshot không lưu đủ số container.')
        moves = ctx.main_results.get('master_log', pd.DataFrame())
        if not moves.empty:
            history.save_transactions(moves[moves[Col.SOURCE_KEY] != 'ton_cu'], ctx.run_time)
        history.save_run(ctx.final_results)
        saved_results = ctx.final_results.copy()
        saved_results.pop('carrier_report_expected', None)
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
                if ctx.period_start is None or ctx.period_end is None:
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
