# File: api/server.py
# @2026 v1.0: REST API Server for Container Inventory Reconciliation
"""
REST API Server using FastAPI.

Provides endpoints for:
- Data reconciliation
- Report generation
- Status monitoring
- File management

Run with: uvicorn api.server:app --reload --port 8000
"""

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

try:
    from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Depends
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse
    from pydantic import BaseModel, Field
    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    logging.warning("FastAPI not installed. Run: pip install fastapi uvicorn python-multipart")

if FASTAPI_AVAILABLE:
    from api.auth_middleware import auth_router, check_rate_limit, require_permission
    from utils.auth import Permission, Role, User

    try:
        import python_multipart  # noqa: F401
        MULTIPART_AVAILABLE = True
    except ImportError:
        try:
            import multipart  # noqa: F401
            MULTIPART_AVAILABLE = True
        except ImportError:
            MULTIPART_AVAILABLE = False
    
    # ============ PYDANTIC MODELS ============
    
    class ReconciliationRequest(BaseModel):
        """Request model for reconciliation."""
        date: str = Field(..., description="Date in format DD.MM.YYYY or YYYY-MM-DD")
        time_slot: Optional[str] = Field(None, description="Time slot: '8H-15H' or '15H-8H'")
        include_cfs: bool = Field(True, description="Include CFS containers")
        
    class ReconciliationResponse(BaseModel):
        """Response model for reconciliation."""
        success: bool
        message: str
        date: str
        summary: Optional[Dict[str, Any]] = None
        report_path: Optional[str] = None
        elapsed_ms: Optional[float] = None
        
    class CompareRequest(BaseModel):
        """Request model for file comparison."""
        file1_path: str = Field(..., description="Workbook identifier from the input or output file list")
        file2_path: str = Field(..., description="Workbook identifier from the input or output file list")
        container_column: str = "Số Container"
        
    class CompareResponse(BaseModel):
        """Response model for file comparison."""
        success: bool
        message: str
        only_in_file1: int = 0
        only_in_file2: int = 0
        in_both: int = 0
        details: Optional[Dict[str, Any]] = None
        
    class HealthResponse(BaseModel):
        """Health check response."""
        status: str
        version: str
        timestamp: str
        uptime_seconds: float
        checks: Dict[str, bool]
        
    class StatusResponse(BaseModel):
        """System status response."""
        status: str
        watcher_running: bool
        last_reconciliation: Optional[str]
        pending_tasks: int
        
    class FileInfo(BaseModel):
        """File information model."""
        name: str
        path: str
        size_bytes: int
        modified: str
        
    class ReportRequest(BaseModel):
        """Request for report generation."""
        date: str
        format: str = "excel"  # excel, pdf, json
        include_charts: bool = True
        operators: Optional[List[str]] = None
        
    # ============ APP INITIALIZATION ============
    
    app = FastAPI(
        title="Container Inventory Reconciliation API",
        description="REST API for container inventory management and reconciliation",
        version="5.4.0",
        docs_url="/docs",
        redoc_url="/redoc"
    )
    
    # CORS middleware — đọc từ env var ALLOWED_ORIGINS (comma-separated)
    # Mặc định chỉ cho phép localhost để tránh lỗ hổng bảo mật
    _raw_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:8501,http://localhost:3000")
    _allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]
    
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key"],
    )

    app.include_router(auth_router)
    
    # Global state
    _start_time = datetime.now()
    _last_reconciliation: Optional[datetime] = None
    _pending_tasks: List[str] = []
    
    
    # ============ HEALTH & STATUS ENDPOINTS ============
    
    @app.get("/", tags=["General"])
    async def root():
        """API root endpoint."""
        return {
            "name": "Container Inventory Reconciliation API",
            "version": "5.4.0",
            "docs": "/docs"
        }
    
    @app.get("/health", response_model=HealthResponse, tags=["General"])
    async def health_check():
        """
        Health check endpoint.
        
        Returns system health status including:
        - API status
        - Database connectivity
        - File system access
        """
        from utils.health_check import run_health_checks

        checks = run_health_checks()
        all_ok = checks.get("critical", all(checks.values()))
        
        return HealthResponse(
            status="healthy" if all_ok else "degraded",
            version="5.4.0",
            timestamp=datetime.now().isoformat(),
            uptime_seconds=(datetime.now() - _start_time).total_seconds(),
            checks=checks
        )
    
    @app.get("/status", response_model=StatusResponse, tags=["General"])
    async def get_status():
        """Get current system status."""
        return StatusResponse(
            status="running",
            watcher_running=False,  # TODO: Get from actual watcher
            last_reconciliation=_last_reconciliation.isoformat() if _last_reconciliation else None,
            pending_tasks=len(_pending_tasks)
        )
    
    
    # ============ RECONCILIATION ENDPOINTS ============
    
    @app.post(
        "/reconcile",
        response_model=ReconciliationResponse,
        tags=["Reconciliation"],
        dependencies=[
            Depends(check_rate_limit),
            Depends(require_permission(Permission.RUN_RECONCILIATION)),
        ],
    )
    async def run_reconciliation(request: ReconciliationRequest):
        """Reject reconciliation submissions until exact-period jobs are supported."""
        raise HTTPException(
            status_code=503,
            detail="RC2: API reconciliation disabled pending date/slot/task isolation acceptance; use desktop/batch.",
        )

    @app.get("/tasks/{task_id}", tags=["Reconciliation"], dependencies=[Depends(check_rate_limit)])
    async def get_task_status(
        task_id: str, user: User = Depends(require_permission(Permission.VIEW_REPORTS)),
    ):
        """Read a legacy task through the administrator role."""
        if user.role is not Role.ADMIN:
            raise HTTPException(status_code=404, detail="Task not found")

        from utils.task_queue import get_task_queue

        task = get_task_queue().get_task_status(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task.to_dict()

    @app.get("/tasks", tags=["Reconciliation"], dependencies=[Depends(check_rate_limit)])
    async def list_tasks(
        limit: int = Query(20, ge=1, le=100),
        user: User = Depends(require_permission(Permission.VIEW_REPORTS)),
    ):
        """List visible tasks. The current queue only has records without owners."""
        if user.role is not Role.ADMIN:
            return {"tasks": []}

        from utils.task_queue import get_task_queue

        queue = get_task_queue()
        if not hasattr(queue, "list_tasks"):
            raise HTTPException(status_code=503, detail="Task listing is unavailable")
        return {"tasks": queue.list_tasks(limit=limit)}

    @app.delete("/tasks/{task_id}", tags=["Reconciliation"], dependencies=[Depends(check_rate_limit)])
    async def cancel_task(
        task_id: str, user: User = Depends(require_permission(Permission.RUN_RECONCILIATION)),
    ):
        """Cancel a pending legacy task through the administrator role."""
        if user.role is not Role.ADMIN:
            raise HTTPException(status_code=404, detail="Task not found")

        from utils.task_queue import get_task_queue

        queue = get_task_queue()
        if not hasattr(queue, "cancel_task"):
            raise HTTPException(status_code=503, detail="Task cancellation is unavailable")
        if not queue.cancel_task(task_id):
            raise HTTPException(
                status_code=400,
                detail="Task cannot be cancelled (missing or no longer pending)",
            )
        return {"message": f"Task {task_id} cancelled"}

    def published_run():
        """Resolve the one publication shared by authorized internal readers."""
        from config import OUTPUT_DIR
        from core.rc_publish import current_publication

        try:
            publication = current_publication(OUTPUT_DIR)
            if publication is not None and not isinstance(publication.manifest.get("reports", {}), dict):
                raise ValueError("Invalid published workbook inventory")
            return publication
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            logging.exception("Could not read the current publication")
            raise HTTPException(status_code=503, detail="Current publication unavailable")

    def spreadsheet_path(root: Path, name: str, extensions: set[str]) -> Path:
        """Resolve a file identifier inside its configured local root."""
        relative = Path(name)
        if (
            relative.anchor or relative.as_posix() != name or ".." in relative.parts
            or ":" in name or Path(name).name.startswith("~$")
        ):
            raise HTTPException(status_code=404, detail="Workbook not found")
        base = root.resolve()
        path = (base / relative).resolve()
        if not path.is_relative_to(base) or path.suffix.lower() not in extensions or not path.is_file():
            raise HTTPException(status_code=404, detail="Workbook not found")
        return path

    def published_workbook(publication, file_id: str) -> Path:
        """Open only workbook identities recorded by this publication."""
        from core.rc_manifest import sha256

        run_id, separator, name = file_id.partition("/")
        if publication is None or not separator or run_id != publication.run_id:
            raise HTTPException(status_code=404, detail="Published workbook not found")
        expected_hash = publication.manifest.get("reports", {}).get(name)
        if not expected_hash:
            raise HTTPException(status_code=404, detail="Published workbook not found")
        try:
            path = spreadsheet_path(publication.report_folder, name, {".xlsx"})
            if sha256(path) != expected_hash:
                raise HTTPException(status_code=409, detail="Published workbook changed")
            return path
        except OSError:
            logging.exception("Could not read a published workbook")
            raise HTTPException(status_code=503, detail="Published workbook unavailable")

    def file_info(path: Path, file_id: str) -> FileInfo:
        stat = path.stat()
        return FileInfo(
            name=path.name,
            path=file_id,
            size_bytes=stat.st_size,
            modified=datetime.fromtimestamp(stat.st_mtime).isoformat(),
        )

    def report_date(date: str):
        for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%d%m%Y"):
            try:
                value = datetime.strptime(date, pattern)
            except ValueError:
                continue
            if value.strftime(pattern) == date:
                return value.date()
        raise HTTPException(status_code=422, detail="Use YYYY-MM-DD, DD.MM.YYYY, or DDMMYYYY")

    @app.post("/compare", response_model=CompareResponse, tags=["Reconciliation"], dependencies=[Depends(check_rate_limit), Depends(require_permission(Permission.EXPORT_DATA))])
    async def compare_files(request: CompareRequest):
        """
        Compare two Excel files for container differences.
        
        Returns containers that are:
        - Only in file 1
        - Only in file 2
        - In both files
        """
        from zipfile import BadZipFile

        from openpyxl.utils.exceptions import InvalidFileException

        from config import INPUT_DIR
        from utils.file_comparator import FileComparator

        if request.container_column != "Số Container":
            raise HTTPException(status_code=422, detail="Custom container-column override not supported in RC2")

        file_ids = [request.file1_path.partition("/"), request.file2_path.partition("/")]
        if any(not separator or scope not in {"input", "output"} for scope, separator, _ in file_ids):
            raise HTTPException(status_code=404, detail="Workbook identifier not found")
        publication = published_run() if any(scope == "output" for scope, _, _ in file_ids) else None

        try:
            paths = [
                spreadsheet_path(Path(INPUT_DIR), name, {".xlsx", ".xlsm", ".xls"})
                if scope == "input" else published_workbook(publication, name)
                for scope, _, name in file_ids
            ]
            if any(path.suffix.lower() == ".xls" for path in paths):
                raise HTTPException(status_code=422, detail="Comparison requires XLSX or XLSM workbooks")
            comparator = FileComparator()
            comparator.load_files(str(paths[0]), str(paths[1]))
            result = comparator.compare()
        except (OSError, ValueError, BadZipFile, InvalidFileException):
            logging.exception("Comparison could not load the requested workbooks")
            raise HTTPException(status_code=422, detail="Could not compare the selected workbooks")

        return CompareResponse(
            success=True,
            message="Comparison completed",
            only_in_file1=result["summary"]["only_in_file1_count"],
            only_in_file2=result["summary"]["only_in_file2_count"],
            in_both=result["summary"]["matching_count"],
            details=result,
        )

    # ============ FILE MANAGEMENT ENDPOINTS ============

    @app.get("/files/input", response_model=List[FileInfo], tags=["Files"], dependencies=[Depends(check_rate_limit), Depends(require_permission(Permission.VIEW_REPORTS))])
    async def list_input_files():
        """List configured shared input workbooks using API file identifiers."""
        from config import INPUT_DIR

        base = Path(INPUT_DIR).resolve()
        files = []
        for path in sorted(base.rglob("*")):
            if path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"} or path.name.startswith("~$"):
                continue
            resolved = path.resolve()
            if resolved.is_relative_to(base) and resolved.is_file():
                files.append(file_info(path, f"input/{path.relative_to(base).as_posix()}"))
        return files

    @app.get("/files/output", response_model=List[FileInfo], tags=["Files"], dependencies=[Depends(check_rate_limit), Depends(require_permission(Permission.VIEW_REPORTS))])
    async def list_output_files(date: Optional[str] = Query(None, description="Filter the shared publication by business date")):
        """List the verified workbooks of the current shared publication."""
        requested_date = report_date(date) if date is not None else None
        publication = published_run()
        if publication is None:
            return []
        if requested_date is not None and requested_date != publication_date(publication):
            return []
        files = []
        for name in sorted(publication.manifest.get("reports", {})):
            file_id = f"{publication.run_id}/{name}"
            files.append(file_info(published_workbook(publication, file_id), f"output/{file_id}"))
        return files

    if MULTIPART_AVAILABLE:
        @app.post(
            "/files/upload",
            tags=["Files"],
            dependencies=[
                Depends(check_rate_limit),
                Depends(require_permission(Permission.EXPORT_DATA)),
            ],
        )
        async def upload_file(file: UploadFile = File(...)):
            """Upload an Excel file to the input directory."""
            from config import INPUT_DIR

            filename = Path(file.filename or "").name
            suffix = Path(filename).suffix.lower()
            allowed_extensions = {".xlsx", ".xls"}
            allowed_content_types = {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "application/vnd.ms-excel",
                "application/octet-stream",
            }
            max_upload_bytes = int(os.getenv("MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))

            if not filename or filename in {".", ".."}:
                raise HTTPException(status_code=400, detail="Invalid filename")

            if suffix not in allowed_extensions:
                raise HTTPException(status_code=400, detail="Only Excel files are allowed")

            if file.content_type and file.content_type not in allowed_content_types:
                raise HTTPException(status_code=400, detail="Invalid Excel content type")

            input_path = Path(INPUT_DIR)
            input_path.mkdir(parents=True, exist_ok=True)

            file_path = input_path / filename
            if file_path.exists():
                raise HTTPException(status_code=409, detail="File already exists")

            try:
                contents = await file.read()
                if len(contents) > max_upload_bytes:
                    raise HTTPException(status_code=413, detail="File is too large")

                if suffix == ".xlsx" and not contents.startswith(b"PK"):
                    raise HTTPException(status_code=400, detail="Invalid XLSX file signature")
                if suffix == ".xls" and not contents.startswith(b"\xd0\xcf\x11\xe0"):
                    raise HTTPException(status_code=400, detail="Invalid XLS file signature")

                with open(file_path, "xb") as f:
                    f.write(contents)

                return {"message": "File uploaded successfully", "path": f"input/{filename}"}
            except HTTPException:
                raise
            except FileExistsError:
                raise HTTPException(status_code=409, detail="File already exists")
            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))
    else:
        @app.post(
            "/files/upload",
            tags=["Files"],
            dependencies=[
                Depends(check_rate_limit),
                Depends(require_permission(Permission.EXPORT_DATA)),
            ],
        )
        async def upload_file_unavailable():
            raise HTTPException(
                status_code=503,
                detail="File upload requires python-multipart. Install dependencies from requirements.txt.",
            )
    
    @app.get("/files/download/{file_path:path}", tags=["Files"], dependencies=[Depends(check_rate_limit), Depends(require_permission(Permission.EXPORT_DATA))])
    async def download_file(file_path: str):
        """Download a verified workbook by the identifier from the output list."""
        if not file_path.startswith("output/"):
            raise HTTPException(status_code=404, detail="Published workbook not found")
        path = published_workbook(published_run(), file_path.removeprefix("output/"))
        return FileResponse(
            path=path,
            filename=path.name,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ============ REPORT ENDPOINTS ============

    @app.post(
        "/reports/generate",
        tags=["Reports"],
        dependencies=[
            Depends(check_rate_limit),
            Depends(require_permission(Permission.EXPORT_DATA)),
        ],
    )
    async def generate_report(request: ReportRequest):
        """Reject generation until exact-period report creation is supported."""
        raise HTTPException(
            status_code=503,
            detail="RC2: API report generation disabled pending exact-period acceptance.",
        )

    def publication_date(publication):
        try:
            return datetime.fromisoformat(publication.manifest["business_timestamp"]).date()
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=503, detail="Published business date unavailable")

    @app.get("/reports/summary/{date}", tags=["Reports"], dependencies=[Depends(check_rate_limit), Depends(require_permission(Permission.VIEW_REPORTS))])
    async def get_summary(
        date: str,
        time_slot: Optional[str] = None,
        run_id: Optional[str] = None,
        format: str = Query("json", description="Published counts are available in JSON"),
    ):
        """Read JSON counts for the exact business date and shift of the shared publication."""
        if format != "json":
            raise HTTPException(status_code=422, detail="Published summaries are available in JSON only")
        requested_date = report_date(date)
        publication = published_run()
        if publication is None or requested_date != publication_date(publication):
            raise HTTPException(status_code=404, detail="No matching published report")
        if run_id is not None and publication.run_id != run_id:
            raise HTTPException(status_code=404, detail="No matching published report")
        manifest = publication.manifest
        if manifest.get("time_slot") != time_slot:
            raise HTTPException(status_code=404, detail="No matching published report for the requested shift")
        if not manifest.get("period_start") or not manifest.get("period_end") or "counts" not in manifest:
            raise HTTPException(status_code=503, detail="Published summary unavailable")
        return {
            "run_id": publication.run_id,
            "date": requested_date.isoformat(),
            "period_start": manifest["period_start"],
            "period_end": manifest["period_end"],
            "time_slot": time_slot,
            "format": "json",
            "summary": manifest["counts"],
        }

    # ============ AUDIT ENDPOINTS ============
    
    @app.get(
        "/audit/logs",
        tags=["Audit"],
        dependencies=[
            Depends(check_rate_limit),
            Depends(require_permission(Permission.VIEW_AUDIT)),
        ],
    )
    async def get_audit_logs(
        limit: int = Query(100, ge=1, le=1000),
        action: Optional[str] = Query(None, description="Filter by action type"),
        start_date: Optional[str] = Query(None, description="Start date (ISO format)")
    ):
        """Get audit log entries."""
        try:
            from utils.audit_trail import get_audit_logger, AuditAction
            from datetime import datetime
            
            logger = get_audit_logger()
            
            entries = logger.query(
                action=action,
                start_date=datetime.fromisoformat(start_date) if start_date else None,
                limit=limit
            )
            
            return {
                "count": len(entries),
                "entries": [e.to_dict() for e in entries]
            }
            
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
    
    @app.get(
        "/audit/statistics",
        tags=["Audit"],
        dependencies=[
            Depends(check_rate_limit),
            Depends(require_permission(Permission.VIEW_AUDIT)),
        ],
    )
    async def get_audit_statistics(days: int = Query(30, ge=1, le=365)):
        """Get audit statistics for the specified period."""
        try:
            from utils.audit_trail import get_audit_logger
            
            logger = get_audit_logger()
            stats = logger.get_statistics(days=days)
            
            return stats
            
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))


# ============ MAIN ENTRY ============

def run_server(host: str = "0.0.0.0", port: int = 8000, reload: bool = False):
    """
    Run the API server.
    
    Args:
        host: Host to bind to
        port: Port to listen on
        reload: Enable auto-reload for development
    """
    if not FASTAPI_AVAILABLE:
        print("FastAPI not installed. Run: pip install fastapi uvicorn python-multipart")
        return
    
    import uvicorn
    uvicorn.run("api.server:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    run_server(reload=True)
