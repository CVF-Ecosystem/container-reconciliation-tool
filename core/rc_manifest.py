"""Small run manifest; authoritative publication state is separate from report existence."""
import hashlib
import json
import os
from time import sleep
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from utils.rc_excel import excel_cell_token
from config import APP_VERSION
from core.rc_integrity import snapshot_digest, period_for_slot, stock_attribute_issues
from config import Col
from collections import Counter
import pandas as pd

REQUIRED_REPORTS = {
    '1. SUMMARY.xlsx': {'1_Tong_Hop_Chinh'},
    '2. TON_BAI_CHUAN.xlsx': {'Ton_Chuan'},
    '3. CHENH_LECH.xlsx': {'Co_Lenh_Chua_Ve', 'Ton_Chua_Co_Lenh', 'Bien_Dong_FE_CFS', 'Sai_Thong_Tin', 'Xuat_Tau_Van_Ton_LOI', 'Doi_Hang_Can_Xac_Minh'},
    '4. DAO_CHUYEN_NOI_BAI.xlsx': {'Dao_Chuyen_Vi_Tri', 'Restow_Dang_Cho'},
    '5. BIEN_DONG_CHI_TIET.xlsx': {'Chi_Tiet_Moi_Vao', 'Chi_Tiet_Da_Roi'},
    '6_Ton_Theo_Hang/0_TONG_HOP_TAT_CA.xlsx': {'Tong_Hop'},
    '8. MASTER_LOG.xlsx': {'All_Moves', 'Timeline'},
    '9. MOVEMENT_SUMMARY.xlsx': {'Can_Doi'},
}


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def source_manifest(input_dir, selected, *, source_accounting=None, gate_window=None, manual_decisions=None):
    root = Path(input_dir).resolve()
    result = {}
    for key, value in selected.items():
        if key in ('duplicate_warnings', 'conflict_warnings'):
            continue
        if isinstance(value, list):
            if len(value) != 1:
                raise ValueError(f'{key}: multiple source files')
            value = value[0]
        path = (root / value).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f'{key}: source outside input directory')
        try:
            result[key] = {'file': str(value), 'sha256': sha256(path), 'bytes': path.stat().st_size}
            if source_accounting is not None and key in source_accounting:
                entry = source_accounting[key]
                if entry['status'] == 'unprocessed':
                    entry['sha256'] = result[key]['sha256']
        except OSError as exc:
            from utils.exceptions import DataLoadError
            reason = 'SOURCE_NOT_FOUND' if isinstance(exc, FileNotFoundError) else 'SOURCE_UNREADABLE'
            if source_accounting is not None:
                entry = source_accounting.setdefault(key, {
                    'file': str(value), 'sha256': None, 'complete': False, 'sheets': [],
                })
                entry.update(status='error', error=reason)
            raise DataLoadError(f'Không đọc được nguồn {value}.', {'role': key, 'reason': reason}) from exc
    carrier_coverage = root / "vtos_gate_coverage.json"
    if carrier_coverage.is_file():
        if carrier_coverage.resolve().parent != root:
            raise ValueError("Khai báo giờ xuất GATE nằm ngoài thư mục nguồn.")
        result["carrier_gate_coverage"] = {
            "file": carrier_coverage.name, "sha256": sha256(carrier_coverage),
            "bytes": carrier_coverage.stat().st_size,
        }
    elif gate_window is not None:
        result["carrier_gate_coverage"] = {
            "file": None, "declared_window": [value.isoformat() for value in gate_window],
        }
    if manual_decisions is not None:
        path = Path(manual_decisions)
        result["manual_decisions"] = {"file": path.name, "sha256": sha256(path), "bytes": path.stat().st_size}
    return result


def _check_sheet_values(name, sheet, header, body, frame):
    if list(frame.columns) != header:
        raise RuntimeError(f'{name}/{sheet}: headers differ from computed result')
    def rows(values):
        return Counter(tuple(excel_cell_token(value) for value in row) for row in values)
    if rows(body) != rows(frame.itertuples(index=False, name=None)):
        raise RuntimeError(f'{name}/{sheet}: values differ from computed result')


def inspect_reports(folder, results=None):
    """Verify required sheets, their computed rows, carrier scope and literal workbook cells."""
    from openpyxl import load_workbook
    folder = Path(folder)
    expected = {}
    required_reports = dict(REQUIRED_REPORTS)
    if results is not None:
        main = results['main_results']
        inv = results['inventory_change_results']
        expected = {
            ('2. TON_BAI_CHUAN.xlsx','Ton_Chuan'): main.get('ton_chuan'),
            ('3. CHENH_LECH.xlsx','Co_Lenh_Chua_Ve'): main.get('chenh_lech_am'),
            ('3. CHENH_LECH.xlsx','Ton_Chua_Co_Lenh'): main.get('chenh_lech_duong'),
            ('3. CHENH_LECH.xlsx','Bien_Dong_FE_CFS'): main.get('bien_dong_fe'),
            ('3. CHENH_LECH.xlsx','Doi_Hang_Can_Xac_Minh'): main.get('operator_mismatch'),
            ('3. CHENH_LECH.xlsx','Sai_Thong_Tin'): main.get('sai_thong_tin'),
            ('3. CHENH_LECH.xlsx','Xuat_Tau_Van_Ton_LOI'): main.get('xuat_tau_van_ton'),
            ('4. DAO_CHUYEN_NOI_BAI.xlsx','Dao_Chuyen_Vi_Tri'): main.get('dao_chuyen_noi_bai'),
            ('4. DAO_CHUYEN_NOI_BAI.xlsx','Restow_Dang_Cho'): main.get('pending_shifting'),
            ('5. BIEN_DONG_CHI_TIET.xlsx','Chi_Tiet_Moi_Vao'): inv.get('moi_vao_bai'),
            ('5. BIEN_DONG_CHI_TIET.xlsx','Chi_Tiet_Da_Roi'): inv.get('da_roi_bai'),
            ('8. MASTER_LOG.xlsx','All_Moves'): main.get('master_log'),
            ('8. MASTER_LOG.xlsx','Timeline'): main.get('timeline'),
        }
        if "vtos_replayed_stock" in main:
            from core.vtos_period import INVENTORY_BOOK, REPLAY_SHEET
            vtos_sheets = {
                REPLAY_SHEET: main["vtos_replayed_stock"],
                "Lech_Thuoc_Tinh": main["vtos_attribute_differences"],
                "Gate_Lech_Gio": main["vtos_gate_warnings"],
            }
            if "vtos_handover_differences" in main:
                vtos_sheets["Lech_Ban_Giao"] = main["vtos_handover_differences"]
            required_reports[INVENTORY_BOOK] = required_reports[INVENTORY_BOOK] | vtos_sheets.keys()
            expected.update({(INVENTORY_BOOK, sheet): frame for sheet, frame in vtos_sheets.items()})
    for name, sheets in required_reports.items():
        path = folder / name
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f'Missing required report: {name}')
        book = load_workbook(path, read_only=True, data_only=False)
        try:
            if not sheets.issubset(book.sheetnames):
                raise RuntimeError(f'{name}: missing sheets {sorted(sheets - set(book.sheetnames))}')
            for sheet in sheets:
                rows = list(book[sheet].iter_rows(values_only=True))
                if not rows or not any(x is not None for x in rows[0]):
                    raise RuntimeError(f'{name}/{sheet}: missing header')
                header, body = list(rows[0]), [r for r in rows[1:] if any(x is not None for x in r)]
                frame = expected.get((name,sheet))
                if frame is not None:
                    if len(body) != len(frame):
                        raise RuntimeError(f'{name}/{sheet}: row count differs from computed result')
                    if not frame.empty:
                        if Col.CONTAINER not in header or Col.CONTAINER not in frame:
                            raise RuntimeError(f'{name}/{sheet}: missing container ID')
                        j = header.index(Col.CONTAINER)
                        if Counter(excel_cell_token(r[j]) for r in body) != Counter(excel_cell_token(v) for v in frame[Col.CONTAINER]):
                            raise RuntimeError(f'{name}/{sheet}: container IDs differ from computed result')
                    if len(frame.columns):
                        _check_sheet_values(name, sheet, header, body, frame)
                if sheet in ('1_Tong_Hop_Chinh','Can_Doi') and not body:
                    raise RuntimeError(f'{name}/{sheet}: required summary is empty')
                if results is not None and sheet == '1_Tong_Hop_Chinh':
                    summary = results['summary_df']
                    _check_sheet_values(name, sheet, header, body, summary)
                if results is not None and sheet == 'Can_Doi':
                    from config import INBOUND_KEYS, OUTBOUND_KEYS
                    raw = results['main_results']['raw_data']
                    old, new = len(raw['ton_cu']), len(raw['ton_moi'])
                    n_in = sum(len(raw.get(k, ())) for k in INBOUND_KEYS if k != 'ton_cu')
                    n_out = sum(len(raw.get(k, ())) for k in OUTBOUND_KEYS)
                    theory = old + n_in - n_out
                    bal = {'ton_cu': old, 'nhap':n_in, 'xuat':n_out, 'ton_moi_du_kien':theory, 'ton_moi_thuc_te':new, 'chenh_lech':new-theory}
                    actual = {str(r[0]): r[1] for r in body if len(r)>1}
                    mapping = {'Tồn cũ':'ton_cu','Nhập (Gate In + Nhập tàu)':'nhap','Xuất (Gate Out + Xuất tàu)':'xuat','Tồn mới dự kiến':'ton_moi_du_kien','Tồn mới thực tế':'ton_moi_thuc_te','Chênh lệch':'chenh_lech'}
                    bal['status'] = '✅ CÂN ĐỐI' if theory == new else '❌ CHƯA CÂN ĐỐI'
                    mapping['Trạng thái'] = 'status'
                    if len(body) != len(mapping) or any(actual.get(k) != bal[v] for k,v in mapping.items()):
                        raise RuntimeError('Movement balance values differ from computed balance')
        finally:
            book.close()
    if results is not None:
        from reports.report_generator import inspect_carrier_reports
        issues = inspect_carrier_reports(folder, results)
        if issues:
            raise RuntimeError('Carrier reports: ' + '; '.join(issues))
    files = sorted(folder.rglob('*.xlsx'))
    for path in files:
        book = load_workbook(path, read_only=True, data_only=False)
        try:
            if any(cell.data_type == 'f' for ws in book.worksheets for row in ws.iter_rows() for cell in row):
                raise RuntimeError(f'{path.name}: unexpected Excel formula in generated data report')
        finally:
            book.close()
    return {p.relative_to(folder).as_posix(): sha256(p) for p in files if p.is_file()}


def data_status(ctx):
    counts = ctx.main_results.get('counts', {})
    issues = list(ctx.quality_warnings)
    if all(k in ctx.file_dfs for k in ('ton_cu','ton_moi')):
        issues.extend(stock_attribute_issues(ctx.file_dfs))
    elif 'ton_moi' in ctx.file_dfs:
        issues.append('Missing opening stock evidence')
    if ctx.period_start is None or ctx.period_end is None:
        return 'REVIEW_REQUIRED' if getattr(ctx, 'import_diagnostic_only', False) else 'PREVIEW_ONLY'
    actionable_duplicates = counts.get("duplicates_found", 0) > counts.get("explained_documentary_gaps", 0)
    if issues or actionable_duplicates or any(counts.get(k, 0) for k in (
        'chenh_lech_am', 'chenh_lech_duong', 'sai_thong_tin', 'operator_mismatch',
        'xuat_tau_van_ton', 'bien_dong_fe',
    )):
        return 'REVIEW_REQUIRED'
    return 'NO_KNOWN_EXCEPTION'


def write_manifest(ctx, status, error=None):
    folder = ctx.report_folder
    if folder is None:
        return
    digest = None
    if 'ton_moi' in ctx.file_dfs and Col.CONTAINER in ctx.file_dfs['ton_moi'] and not ctx.file_dfs['ton_moi'].empty:
        digest = snapshot_digest(ctx.file_dfs['ton_moi'])
    payload = {
        'schema_version': 2, 'application_version': APP_VERSION, 'run_id': ctx.run_id,
        'status': status, 'period_start': ctx.period_start, 'period_end': ctx.period_end,
        'business_timestamp': ctx.run_time, 'time_slot': ctx.time_slot,
        'inputs': ctx.input_manifest, 'baseline_origin': ctx.baseline_origin,
        'source_accounting': ctx.source_accounting,
        'loaded_rows': ctx.loaded_rows,
        'scoped_rows': {k: len(v) for k, v in ctx.file_dfs.items()},
        'snapshot_digest': digest,
        'data_status': data_status(ctx),
        'quality_warnings': ctx.quality_warnings, 'counts': ctx.main_results.get('counts', {}),
        'reports': ctx.report_hashes, 'error': str(error) if error else None,
        'report_errors': ctx.final_results.get('report_errors', []),
    }
    if ctx.vtos_evidence:
        payload["vtos_period"] = ctx.vtos_evidence
        if ctx.main_results.get("manual_stock_approved"):
            payload["snapshot_digest"] = snapshot_digest(ctx.main_results["manual_approved_stock"])
        elif "replay_snapshot_digest" in ctx.vtos_evidence:
            payload["snapshot_digest"] = ctx.vtos_evidence["replay_snapshot_digest"]
    if ctx.final_results.get("carrier_reports"):
        payload["carrier_reports"] = ctx.final_results["carrier_reports"]
    temp_path = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump(payload, temp, ensure_ascii=False, indent=2, default=str)
            temp.flush(); os.fsync(temp.fileno())
        target = folder / 'run_manifest.json'
        # Windows can briefly hold the previous manifest open while a reader finishes.
        for delay in (0.05, 0.10, 0.20, None):
            try:
                os.replace(temp_path, target)
                break
            except PermissionError:
                if delay is None:
                    raise
                sleep(delay)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def read_manifest(folder):
    from utils.rc_excel import report_io_path
    return json.loads(report_io_path(Path(folder) / "run_manifest.json").read_text(encoding="utf-8"))


def verify_saved_snapshot(db, day, slot, frame):
    """Require an exact successful run and matching stock evidence for auto recovery."""
    import sqlite3
    from datetime import timedelta
    if slot == '15H':
        prev_day, prev_slot = day, '8H'
    elif slot == '8H':
        prev_day, prev_slot = day - timedelta(days=1), '15H'
    else:
        prev_day, prev_slot = day - timedelta(days=1), None
    uri = Path(db.db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        row = conn.execute('SELECT report_folder FROM runs WHERE date(run_timestamp)=? AND time_slot IS ? ORDER BY id DESC LIMIT 1', (prev_day.isoformat(), prev_slot)).fetchone()
    if not row:
        return False
    try:
        manifest = json.loads((Path(row[0]) / 'run_manifest.json').read_text(encoding='utf-8'))
        if not isinstance(manifest, dict):
            return False
        start, end = period_for_slot(prev_day, prev_slot)
        return (manifest.get('status') == 'SUCCESS'
                and not manifest.get("vtos_period")
                and manifest.get('data_status') == 'NO_KNOWN_EXCEPTION'
                and manifest.get('time_slot') == prev_slot
                and pd.Timestamp(manifest.get('period_start')) == pd.Timestamp(start)
                and pd.Timestamp(manifest.get('period_end')) == pd.Timestamp(end)
                and pd.Timestamp(manifest.get('business_timestamp')) == pd.Timestamp(end)
                and manifest.get('snapshot_digest') == snapshot_digest(frame))
    except (OSError, ValueError, TypeError, KeyError):
        return False
