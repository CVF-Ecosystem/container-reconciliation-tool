# File: report_generator.py (V5.1 - Enhanced Movement Summary & Checks)
import pandas as pd
from pathlib import Path
import logging
from dataclasses import replace
from itertools import zip_longest
from typing import Dict, Any, Optional
from config import Col
from reports.movement_summary import create_vosco_movement_summary, generate_full_movement_report
from utils.rc_excel import excel_cell_token

def _auto_format_excel(writer: pd.ExcelWriter, df: pd.DataFrame, sheet_name: str) -> None:
    """
    Tự động định dạng file Excel cho dễ đọc.
    V5.6: Compatible with both xlsxwriter and openpyxl engines.
    """
    try:
        workbook = writer.book
        
        # Check if using xlsxwriter (has add_format method)
        if hasattr(workbook, 'add_format'):
            # xlsxwriter engine
            worksheet = writer.sheets[sheet_name]
            
            # Define formats
            header_format = workbook.add_format({
                'bold': True,
                'bg_color': '#4472C4',
                'font_color': 'white',
                'border': 1,
                'align': 'center',
                'valign': 'vcenter'
            })
            
            # Apply header format
            for col_num, value in enumerate(df.columns.values):
                worksheet.write(0, col_num, value, header_format)
            
            # Auto-adjust column widths
            for i, col in enumerate(df.columns):
                max_len = max(
                    df[col].astype(str).apply(len).max(),
                    len(str(col))
                ) + 2
                worksheet.set_column(i, i, min(max_len, 50))
            
            # Freeze top row
            worksheet.freeze_panes(1, 0)
            
        else:
            # openpyxl engine - use different formatting approach
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
            from openpyxl.utils import get_column_letter
            
            worksheet = writer.sheets[sheet_name]
            
            # Header formatting
            header_font = Font(bold=True, color='FFFFFF')
            header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
            header_align = Alignment(horizontal='center', vertical='center')
            thin_border = Border(
                left=Side(style='thin'),
                right=Side(style='thin'),
                top=Side(style='thin'),
                bottom=Side(style='thin')
            )
            
            # Apply header format
            for col_num, value in enumerate(df.columns.values, 1):
                cell = worksheet.cell(row=1, column=col_num)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_align
                cell.border = thin_border
            
            # Auto-adjust column widths
            for i, col in enumerate(df.columns, 1):
                max_len = max(
                    df[col].astype(str).apply(len).max(),
                    len(str(col))
                ) + 2
                worksheet.column_dimensions[get_column_letter(i)].width = min(max_len, 50)
            
            # Freeze top row
            worksheet.freeze_panes = 'A2'
        
    except Exception as e:
        logging.warning(f"Could not apply Excel formatting: {e}")

def _add_total_row(df: pd.DataFrame) -> pd.DataFrame:
    """Thêm dòng TOTAL vào cuối DataFrame cho các cột số."""
    if df.empty:
        return df
    
    # Tìm các cột số để tính tổng
    numeric_cols = df.select_dtypes(include=['int64', 'float64', 'int32', 'float32']).columns.tolist()
    
    if not numeric_cols:
        return df
    
    # Tạo dòng tổng
    total_row = {}
    for col in df.columns:
        if col in numeric_cols:
            total_row[col] = df[col].sum()
        elif col == df.columns[0]:
            total_row[col] = 'TỔNG CỘNG'
        else:
            total_row[col] = ''
    
    # Thêm dòng tổng vào DataFrame
    df_with_total = pd.concat([df, pd.DataFrame([total_row])], ignore_index=True)
    return df_with_total

def _write_sheet(writer: pd.ExcelWriter, df: pd.DataFrame, sheet_name: str, include_index: bool = False, add_total: bool = False) -> None:
    """Helper để ghi 1 sheet với format và dòng tổng."""
    if df is None or (df.empty and not len(df.columns)):
        df = pd.DataFrame(columns=['Status'])
    sheet_name_clean = sheet_name.replace(" ", "_")[:31]
    
    # Thêm dòng tổng nếu cần
    if add_total:
        df_to_write = _add_total_row(df.copy())
    else:
        df_to_write = df
    
    df_to_write.to_excel(writer, sheet_name=sheet_name_clean, index=include_index)
    from utils.rc_excel import literalize_sheet
    literalize_sheet(writer, sheet_name_clean)
    _auto_format_excel(writer, df_to_write if not include_index else df_to_write.reset_index(), sheet_name_clean)


def _carrier_stock_sheets(carrier, report=None):
    opening, closing = carrier.opening, carrier.closing
    if report is not None:
        window = report["window"]
        moves = carrier.gate_movements
        directions = moves.get(Col.MOVE_TYPE, pd.Series(dtype="string"))
        return {
            "Tong_Hop": pd.DataFrame({
                "Hạng mục": ["Tồn chốt", "Vào", "Ra", "Từ", "Đến", "Mốc tồn", "Nguồn tồn", "Loại nguồn tồn"],
                "Số lượng": [len(closing), int(directions.eq("IN").sum()), int(directions.eq("OUT").sum()),
                             *window, report["stock_as_of"], report["stock_source"]["file"], "Tồn chốt B14"],
            }),
            "Ton_Moi": closing,
            "Bien_Dong": moves.assign(Loai_BD=directions.map({"IN": "VÀO", "OUT": "RA"})),
        }
    leaving, arriving = carrier.stock_changes()
    summary = pd.DataFrame({
        'Hạng mục': ['Tồn Cũ', 'Tồn Mới', 'VÀO (Mới)', 'RA (Rời)', 'Biến Động'],
        'Số lượng': [len(opening), len(closing), len(arriving), len(leaving), len(closing) - len(opening)],
    })
    if not opening.empty:
        setting = carrier.profile.time_policy()
        label = '⚠️ Hãng này yêu cầu chia theo CA' if setting.get('mode') == 'split' else '📅 Lấy nguyên ngày (8h-8h)'
        summary = summary.astype({'Số lượng': 'object'})
        summary.loc[len(summary)] = ['', '']
        summary.loc[len(summary)] = [f'{label}: {setting.get("description", "")}', '']

    sheets = {'Tong_Hop': summary}
    for name, frame in (('Ton_Cu', opening), ('Ton_Moi', closing)):
        if not frame.empty:
            sheets[name] = frame
    changes = [frame.assign(Loai_BD=direction) for direction, frame in (('VÀO', arriving), ('RA', leaving)) if not frame.empty]
    if changes:
        sheets['Bien_Dong'] = pd.concat(changes, ignore_index=True)
    return sheets


def _vtos_vosco_coc_summary(scope, assessed, inventory_opening):
    report, carrier = assessed.get("Vosco", (None, None))
    if carrier is None:
        summary = create_vosco_movement_summary({}, scope=replace(scope, carriers={}))
        reason = ", ".join(report["reasons"]) if report else "Chưa có cấu hình VOSCO"
        summary.loc[1:, summary.columns[1:]] = None
        summary.loc[0, "Hạng mục"] = f"Báo cáo VOSCO chưa đủ căn cứ: {reason}"
        return summary

    start, end = report["window"]
    frames = {key: carrier.source_frames[key] for key in ("gate_in", "gate_out", "ton_moi")}
    opening_matches = inventory_opening.isoformat() == start
    if opening_matches:
        frames["ton_cu"] = carrier.opening
    scoped_vosco = replace(carrier, source_frames=frames)
    summary = create_vosco_movement_summary({}, scope=replace(scope, carriers={"Vosco": scoped_vosco}))
    unavailable = {"NHAP TAU (Discharge)": "Chưa xác minh nguồn tàu theo khung hãng",
                   "XUAT TAU (Loading)": "Chưa xác minh nguồn tàu theo khung hãng"}
    if not opening_matches:
        unavailable["TON CU (Dau ky)"] = "Thiếu tồn tại mốc đầu khung hãng"
    for label, note in unavailable.items():
        rows = summary["Hạng mục"].eq(label)
        summary.loc[rows, summary.columns[1:]] = None
        summary.loc[rows, "Hạng mục"] = f"{label} - {note}"
    summary.loc[0, "Hạng mục"] += f" · GATE {start} đến {end} · Tồn chốt {report['stock_as_of']}"
    return summary


def _write_carrier_reports(folder, results, raw_data):
    from reports.email_template_exporter import prepare_carrier_email_workbooks, write_template_workbook
    from reports.operator_analyzer import analyze_by_operator
    from reports.carrier_scope import gate_audit_rows, VERIFIED_GATE_SHEET

    try:
        analysis = results.get('operator_analysis_result', {})
        if 'carrier_scope' not in analysis:
            analysis = analyze_by_operator(
                raw_data,
                operator_mismatch=results['main_results'].get('operator_mismatch'),
            )
        scope = analysis['carrier_scope']
        results['carrier_exceptions'] = scope.exceptions
        summary = _add_total_row(analysis['summary'].reset_index())
        internal = {'Tong_Hop': summary, VERIFIED_GATE_SHEET: gate_audit_rows(scope)}
        if not scope.exceptions.empty:
            internal['Hang_Can_Xac_Minh'] = scope.exceptions
        expected = {'6_Ton_Theo_Hang/0_TONG_HOP_TAT_CA.xlsx': internal}
        attachment_metadata = {}
        date_str = folder.name.removeprefix('Report_').split('_')[0]
        context = results.get("carrier_report_context")
        if context is None:
            reports = ((None, carrier) for carrier in scope.carriers.values())
        else:
            from reports.carrier_scope import assess_carrier_reports
            for sheet, key in (("Ton_Dau_VTOS", "ton_cu"), ("Ton_Cuoi_VTOS", "ton_moi")):
                stock = raw_data.get(key)
                if stock is not None:
                    internal[sheet] = stock
            assessed = assess_carrier_reports(scope, raw_data, context)
            results["carrier_reports"] = {name: report for name, (report, _) in assessed.items()}
            results["vosco_coc_summary"] = _vtos_vosco_coc_summary(scope, assessed, context["opening"])
            internal["Pham_Vi_Hang"] = pd.DataFrame([
                {
                    "Hãng": name, "Trạng thái": report["status"],
                    "Từ": (report["window"] or ["", ""])[0], "Đến": (report["window"] or ["", ""])[1],
                    "Mốc tồn": report["stock_as_of"], "Lý do": ", ".join(report["reasons"]),
                    "Khoảng còn thiếu": ", ".join(" đến ".join(pair) for pair in report["missing_intervals"]),
                }
                for name, (report, _) in assessed.items()
            ])
            boundary = [{"Hãng cần xác minh": name, **row} for name, (report, _) in assessed.items()
                        for row in report.get("boundary_rows", [])]
            if boundary:
                internal["Bien_Gio_Can_Xac_Minh"] = pd.DataFrame(boundary)
            reports = assessed.values()
        for report, carrier in reports:
            if carrier is None:
                continue
            if report is not None or not carrier.opening.empty or not carrier.closing.empty:
                expected[f'6_Ton_Theo_Hang/{carrier.profile.stock_filename}'] = _carrier_stock_sheets(carrier, report)
            if report is None:
                continue
            for filename, sheets in prepare_carrier_email_workbooks(
                    carrier, date_str, confirmed_window=report is not None).items():
                relative = f'7_Email_Templates/{filename}'
                expected[relative] = sheets
                if report is not None:
                    attachment_metadata[relative] = report
        results['carrier_report_expected'] = expected
        results['carrier_attachment_metadata'] = attachment_metadata

        (folder / '6_Ton_Theo_Hang').mkdir(exist_ok=True)
        (folder / '7_Email_Templates').mkdir(exist_ok=True)
        for name, sheets in expected.items():
            path = folder / name
            try:
                if path.parent.name == '7_Email_Templates':
                    write_template_workbook(path, sheets, carrier_report=attachment_metadata.get(name))
                else:
                    with pd.ExcelWriter(path, engine='xlsxwriter', engine_kwargs={'options': {
                        'strings_to_formulas': False, 'strings_to_urls': False
                    }}) as writer:
                        for sheet, frame in sheets.items():
                            _write_sheet(writer, frame, sheet)
            except Exception as error:
                logging.error('Lỗi ghi báo cáo hãng %s: %s', name, error)
                results['report_errors'].append(f'{name}: {error}')
        return scope
    except Exception as error:
        logging.error('Lỗi chuẩn bị báo cáo hãng: %s', error)
        results['report_errors'].append(f'Báo cáo hãng: {error}')


def inspect_carrier_reports(folder, results):
    """Check all planned carrier workbook values and reject unplanned recipient files."""
    from openpyxl import load_workbook

    folder = Path(folder)
    expected = results.get('carrier_report_expected')
    if expected is None:
        if 'carrier_scope' in results.get('operator_analysis_result', {}):
            return ['Missing carrier report plan']
        return []

    errors = []
    for subdir in ('6_Ton_Theo_Hang', '7_Email_Templates'):
        for path in (folder / subdir).glob('*.xlsx'):
            name = path.relative_to(folder).as_posix()
            if name not in expected:
                errors.append(f'{name}: unexpected carrier workbook')

    for name, sheets in expected.items():
        try:
            book = load_workbook(folder / name, read_only=True, data_only=False)
            try:
                report = results.get("carrier_attachment_metadata", {}).get(name)
                if report is not None:
                    from reports.email_template_exporter import carrier_workbook_metadata
                    actual_properties = {prop.name: prop.value for prop in book.custom_doc_props}
                    if actual_properties != carrier_workbook_metadata(report):
                        errors.append(f'{name}: carrier attachment metadata differs from computed result')
                if list(book.sheetnames) != list(sheets):
                    errors.append(f'{name}: carrier sheets differ from computed result')
                    continue
                for sheet, frame in sheets.items():
                    rows = iter(book[sheet].values)
                    if tuple(frame.columns) != next(rows, ()):
                        errors.append(f'{name}/{sheet}: carrier columns differ from computed result')
                        continue
                    for actual, computed in zip_longest(rows, frame.itertuples(index=False, name=None)):
                        if actual is None or computed is None or tuple(map(excel_cell_token, actual)) != tuple(map(excel_cell_token, computed)):
                            errors.append(f'{name}/{sheet}: carrier values or container IDs differ from computed result')
                            break
            finally:
                book.close()
        except Exception as error:
            errors.append(f'{name}: cannot read required carrier workbook ({error})')
    return errors


def _create_phuong_an_breakdown(raw_data: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """
    V4.5.1: Tạo bảng thống kê chi tiết theo nguồn và Phương án.
    """
    breakdown_data = []
    
    # Mapping source key to readable name - Việt hóa hoàn toàn
    source_names = {
        'ton_cu': 'TỒN ĐẦU KỲ (Baseline)',
        'ton_moi': 'TỒN HIỆN TẠI',
        'gate_in': 'CỔNG VÀO (Gate In)',
        'gate_out': 'CỔNG RA (Gate Out)',
        'nhap_tau': 'NHẬP TÀU (Discharge)',
        'xuat_tau': 'XUẤT TÀU (Loading)',
        'nhap_shifting': 'SHIFTING NHẬP (Tàu→Bãi)',
        'xuat_shifting': 'SHIFTING XUẤT (Bãi→Tàu)',
    }
    
    for source_key, source_name in source_names.items():
        df = raw_data.get(source_key, pd.DataFrame())
        if df.empty:
            continue
            
        total_count = len(df)
        
        # Thống kê theo Phương án
        if Col.PHUONG_AN in df.columns:
            phuong_an_counts = df[Col.PHUONG_AN].value_counts()
            for phuong_an, count in phuong_an_counts.items():
                if pd.isna(phuong_an) or str(phuong_an).strip() == '':
                    phuong_an = '(Không có phương án)'
                breakdown_data.append({
                    'Nguồn': source_name,
                    'Phương án': str(phuong_an),
                    'Số lượng': count,
                    'Hướng': 'VÀO' if source_key in ['ton_cu', 'gate_in', 'nhap_tau', 'nhap_shifting', 'ton_moi'] else 'RA'
                })
        else:
            # Không có cột Phương án
            breakdown_data.append({
                'Nguồn': source_name,
                'Phương án': '(Tổng)',
                'Số lượng': total_count,
                'Hướng': '-'
            })
    
    if not breakdown_data:
        return pd.DataFrame()
    
    df_breakdown = pd.DataFrame(breakdown_data)
    # Sắp xếp theo nguồn, rồi theo số lượng giảm dần
    df_breakdown = df_breakdown.sort_values(['Nguồn', 'Số lượng'], ascending=[True, False])
    
    return df_breakdown

def _create_summary_by_source(raw_data: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """
    Tạo bảng tổng hợp theo nguồn (không chi tiết phương án).
    """
    summary_data = []
    
    # Group 1: TỒN BÃI
    summary_data.append({'Nhóm': 'TỒN BÃI', 'Loại': 'Tồn đầu kỳ (Baseline)', 'Số lượng': len(raw_data.get('ton_cu', pd.DataFrame()))})
    summary_data.append({'Nhóm': 'TỒN BÃI', 'Loại': 'Tồn hiện tại', 'Số lượng': len(raw_data.get('ton_moi', pd.DataFrame()))})
    
    # Group 2: CỔNG (GATE)
    summary_data.append({'Nhóm': 'CỔNG', 'Loại': 'Cổng vào', 'Số lượng': len(raw_data.get('gate_in', pd.DataFrame()))})
    summary_data.append({'Nhóm': 'CỔNG', 'Loại': 'Cổng ra', 'Số lượng': len(raw_data.get('gate_out', pd.DataFrame()))})
    
    # Group 3: TÀU
    summary_data.append({'Nhóm': 'TÀU', 'Loại': 'Nhập tàu (Discharge)', 'Số lượng': len(raw_data.get('nhap_tau', pd.DataFrame()))})
    summary_data.append({'Nhóm': 'TÀU', 'Loại': 'Xuất tàu (Loading)', 'Số lượng': len(raw_data.get('xuat_tau', pd.DataFrame()))})
    
    # Group 4: SHIFTING
    summary_data.append({'Nhóm': 'SHIFTING', 'Loại': 'Shifting nhập (Tàu→Bãi)', 'Số lượng': len(raw_data.get('nhap_shifting', pd.DataFrame()))})
    summary_data.append({'Nhóm': 'SHIFTING', 'Loại': 'Shifting xuất (Bãi→Tàu)', 'Số lượng': len(raw_data.get('xuat_shifting', pd.DataFrame()))})
    
    return pd.DataFrame(summary_data)

def _create_inventory_change_summary(inventory_change_results: Dict) -> pd.DataFrame:
    """
    Tổng hợp biến động TỒN CŨ vs TỒN MỚI theo nguồn gốc.
    """
    summary_data = []
    
    df_moi_vao = inventory_change_results.get('moi_vao_bai', pd.DataFrame())
    df_da_roi = inventory_change_results.get('da_roi_bai', pd.DataFrame())
    df_van_ton = inventory_change_results.get('van_con_ton', pd.DataFrame())
    
    # Tổng quan
    summary_data.append({'Hạng mục': 'Container MỚI VÀO bãi', 'Số lượng': len(df_moi_vao)})
    summary_data.append({'Hạng mục': 'Container ĐÃ RỜI bãi', 'Số lượng': len(df_da_roi)})
    summary_data.append({'Hạng mục': 'Container VẪN TỒN', 'Số lượng': len(df_van_ton)})
    
    # Chi tiết nguồn gốc MỚI VÀO
    if not df_moi_vao.empty and 'NguonGoc' in df_moi_vao.columns:
        summary_data.append({'Hạng mục': '--- Chi tiết MỚI VÀO ---', 'Số lượng': ''})
        for source, count in df_moi_vao['NguonGoc'].value_counts().items():
            # Nếu là "Không rõ", liệt kê chi tiết các container
            if source == 'Không rõ' and count > 0:
                containers = df_moi_vao[df_moi_vao['NguonGoc'] == 'Không rõ'][Col.CONTAINER].tolist()
                cont_list = ', '.join(containers[:10])  # Hiện tối đa 10
                if len(containers) > 10:
                    cont_list += f'... (+{len(containers)-10})'
                summary_data.append({'Hạng mục': f'  + {source}', 'Số lượng': f'{count} [{cont_list}]'})
            else:
                summary_data.append({'Hạng mục': f'  + {source}', 'Số lượng': count})
    
    # Chi tiết nguồn gốc ĐÃ RỜI
    if not df_da_roi.empty and 'NguonGoc' in df_da_roi.columns:
        summary_data.append({'Hạng mục': '--- Chi tiết ĐÃ RỜI ---', 'Số lượng': ''})
        for source, count in df_da_roi['NguonGoc'].value_counts().items():
            # Nếu là "Không rõ", liệt kê chi tiết các container
            if source == 'Không rõ' and count > 0:
                containers = df_da_roi[df_da_roi['NguonGoc'] == 'Không rõ'][Col.CONTAINER].tolist()
                cont_list = ', '.join(containers[:10])  # Hiện tối đa 10
                if len(containers) > 10:
                    cont_list += f'... (+{len(containers)-10})'
                summary_data.append({'Hạng mục': f'  - {source}', 'Số lượng': f'{count} [{cont_list}]'})
            else:
                summary_data.append({'Hạng mục': f'  - {source}', 'Số lượng': count})
    
    return pd.DataFrame(summary_data)

def create_reports(all_results: Dict[str, Any]) -> None:
    """
    V4.5.1: Tạo báo cáo với SUMMARY chi tiết theo Phương án.
    """
    all_results["report_errors"] = []
    report_folder = all_results["report_folder"]
    main_results = all_results["main_results"]
    delta_analysis_result = all_results["delta_analysis_result"]
    summary_df = all_results["summary_df"]
    quality_warnings = all_results["quality_warnings"]
    inventory_change_results = all_results["inventory_change_results"]
    raw_data = main_results.get('raw_data', {})
    
    logging.info(f"--- GIAI ĐOẠN 3: TẠO BÁO CÁO TẠI {report_folder} ---")
    
    # ========================================
    # FILE 1: SUMMARY.xlsx - Tổng hợp tất cả
    # ========================================
    summary_path = report_folder / "1. SUMMARY.xlsx"
    try:
        with pd.ExcelWriter(summary_path, engine='openpyxl') as writer:
            # Sheet 1: Tổng hợp chính
            _write_sheet(writer, summary_df, "1_Tong_Hop_Chinh")
            
            # Sheet 2: Thống kê theo nguồn dữ liệu
            df_source_summary = _create_summary_by_source(raw_data)
            _write_sheet(writer, df_source_summary, "2_Theo_Nguon")
            
            # Sheet 3: Chi tiết theo Phương án
            df_phuong_an = _create_phuong_an_breakdown(raw_data)
            _write_sheet(writer, df_phuong_an, "3_Chi_Tiet_Phuong_An")
            
            # Sheet 4: Biến động tồn bãi
            df_inventory_summary = _create_inventory_change_summary(inventory_change_results)
            _write_sheet(writer, df_inventory_summary, "4_Bien_Dong_Ton_Bai")
            
            # Sheet 5: Delta Analysis (so sánh lần trước)
            if delta_analysis_result is not None and not delta_analysis_result.empty:
                _write_sheet(writer, delta_analysis_result, "5_So_Sanh_Lan_Truoc")
            
            # Sheet 6: Cảnh báo chất lượng
            df_quality = pd.DataFrame(quality_warnings, columns=['Vấn đề Chất lượng Dữ liệu'])
            df_future = main_results.get('future_moves_report', pd.DataFrame())
            df_suspicious = main_results.get('suspicious_dates', pd.DataFrame())
            if not df_quality.empty:
                _write_sheet(writer, df_quality, "6_Canh_Bao_Chat_Luong")
            
            # Sheet 7: Chi tiết Ngày tương lai (QUAN TRỌNG để kiểm tra)
            if not df_future.empty:
                # Chỉ giữ các cột cần thiết để tra cứu
                cols_to_keep = [Col.CONTAINER, Col.SOURCE_FILE, Col.SOURCE_KEY, Col.TRANSACTION_TIME, 
                               Col.PHUONG_AN, Col.OPERATOR, 'GhiChu_SuaLoi']
                cols_available = [c for c in cols_to_keep if c in df_future.columns]
                df_future_export = df_future[cols_available].copy()
                df_future_export = df_future_export.sort_values(Col.TRANSACTION_TIME, ascending=False)
                _write_sheet(writer, df_future_export, "7_Ngay_Tuong_Lai_CHI_TIET", add_total=False)
                logging.warning(f"[SUMMARY] Đã xuất {len(df_future)} container có ngày tương lai để kiểm tra!")
            
            # Sheet 8: Chi tiết Ngày đáng ngờ (tháng/ngày bị đảo?)
            if not df_suspicious.empty:
                cols_to_keep = [Col.CONTAINER, Col.SOURCE_FILE, Col.SOURCE_KEY, Col.TRANSACTION_TIME, 
                               Col.PHUONG_AN, Col.OPERATOR]
                cols_available = [c for c in cols_to_keep if c in df_suspicious.columns]
                df_suspicious_export = df_suspicious[cols_available].copy()
                _write_sheet(writer, df_suspicious_export, "8_Ngay_Dang_Ngo_CHI_TIET", add_total=False)
                
    except Exception as e:
        logging.error(f"Lỗi khi tạo SUMMARY: {e}")
        all_results["report_errors"].append(f"SUMMARY: {e}")
    
    # ========================================
    # FILE 2: TON_BAI_CHUAN.xlsx - Container khớp
    # ========================================
    ton_chuan_path = report_folder / "2. TON_BAI_CHUAN.xlsx"
    try:
        with pd.ExcelWriter(ton_chuan_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            _write_sheet(writer, main_results.get('ton_chuan'), "Ton_Chuan")
            if "vtos_replayed_stock" in main_results:
                from core.vtos_period import REPLAY_SHEET
                _write_sheet(writer, main_results["vtos_replayed_stock"], REPLAY_SHEET)
                _write_sheet(writer, main_results["vtos_attribute_differences"], "Lech_Thuoc_Tinh")
                _write_sheet(writer, main_results["vtos_gate_warnings"], "Gate_Lech_Gio")
                manual = main_results.get("manual_reconciliation")
                if manual is not None:
                    _write_sheet(writer, main_results["manual_b11"], "Ton_B11")
                    _write_sheet(writer, manual["cases"], "B14_Cases")
                    _write_sheet(writer, manual["evidence"], "B14_Evidence")
                    _write_sheet(writer, manual["working_stock"], "Ton_Dang_Xu_Ly")
                    if manual["approved_stock"] is not None:
                        _write_sheet(writer, manual["approved_stock"], "Ton_Da_Chot")
                    if not manual["period_exceptions"].empty:
                        _write_sheet(writer, manual["period_exceptions"], "Ngoai_Ky_Cho_Xu_Ly")
                    if not manual["sequence_exceptions"].empty:
                        _write_sheet(writer, manual["sequence_exceptions"], "Trinh_Tu_Cho_Xu_Ly")
                if "vtos_handover_differences" in main_results:
                    _write_sheet(writer, main_results["vtos_handover_differences"], "Lech_Ban_Giao")
    except Exception as e:
        logging.error(f"Lỗi khi tạo TON_BAI_CHUAN: {e}")
        all_results["report_errors"].append(f"TON_BAI_CHUAN: {e}")
    
    # ========================================
    # FILE 3: CHENH_LECH.xlsx - Container (+) và (-)
    # ========================================
    chenh_lech_path = report_folder / "3. CHENH_LECH.xlsx"
    try:
        with pd.ExcelWriter(chenh_lech_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            _write_sheet(writer, main_results.get('chenh_lech_am'), "Co_Lenh_Chua_Ve")
            _write_sheet(writer, main_results.get('chenh_lech_duong'), "Ton_Chua_Co_Lenh")
            _write_sheet(writer, main_results.get('bien_dong_fe'), "Bien_Dong_FE_CFS")
            _write_sheet(writer, main_results.get('sai_thong_tin'), "Sai_Thong_Tin")
            _write_sheet(writer, main_results.get('operator_mismatch'), "Doi_Hang_Can_Xac_Minh")
            _write_sheet(writer, main_results.get('xuat_tau_van_ton'), "Xuat_Tau_Van_Ton_LOI")
    except Exception as e:
        logging.error(f"Lỗi khi tạo CHENH_LECH: {e}")
        all_results["report_errors"].append(f"CHENH_LECH: {e}")
    
    # ========================================
    # FILE 4: DAO_CHUYEN_NOI_BAI.xlsx - Position Shift
    # ========================================
    dao_chuyen_path = report_folder / "4. DAO_CHUYEN_NOI_BAI.xlsx"
    try:
        with pd.ExcelWriter(dao_chuyen_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            _write_sheet(writer, main_results.get('dao_chuyen_noi_bai'), "Dao_Chuyen_Vi_Tri")
            _write_sheet(writer, main_results.get('pending_shifting'), "Restow_Dang_Cho")
    except Exception as e:
        logging.error(f"Lỗi khi tạo DAO_CHUYEN_NOI_BAI: {e}")
        all_results["report_errors"].append(f"DAO_CHUYEN_NOI_BAI: {e}")
    
    # ========================================
    # FILE 5: BIEN_DONG_CHI_TIET.xlsx - VÀO/RA theo nguồn
    # ========================================
    bien_dong_path = report_folder / "5. BIEN_DONG_CHI_TIET.xlsx"
    try:
        with pd.ExcelWriter(bien_dong_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            df_moi_vao = inventory_change_results.get('moi_vao_bai', pd.DataFrame())
            df_da_roi = inventory_change_results.get('da_roi_bai', pd.DataFrame())
            
            # Summary by Phương án for VÀO
            if not df_moi_vao.empty and Col.PHUONG_AN in df_moi_vao.columns:
                vao_by_pa = df_moi_vao.groupby(Col.PHUONG_AN).size().reset_index(name='Số lượng')
                vao_by_pa.columns = ['Phương án', 'Số lượng']
                vao_by_pa = vao_by_pa.sort_values('Số lượng', ascending=False)
                _write_sheet(writer, vao_by_pa, "Vao_Theo_Phuong_An")
            
            # Summary by Phương án for RA  
            if not df_da_roi.empty and Col.PHUONG_AN in df_da_roi.columns:
                ra_by_pa = df_da_roi.groupby(Col.PHUONG_AN).size().reset_index(name='Số lượng')
                ra_by_pa.columns = ['Phương án', 'Số lượng']
                ra_by_pa = ra_by_pa.sort_values('Số lượng', ascending=False)
                _write_sheet(writer, ra_by_pa, "Ra_Theo_Phuong_An")
            
            _write_sheet(writer, df_moi_vao, "Chi_Tiet_Moi_Vao")
            _write_sheet(writer, df_da_roi, "Chi_Tiet_Da_Roi")
            
            # Sheet riêng cho container "Không rõ" nguồn gốc
            if not df_moi_vao.empty and 'NguonGoc' in df_moi_vao.columns:
                df_khong_ro_vao = df_moi_vao[df_moi_vao['NguonGoc'] == 'Không rõ']
                if not df_khong_ro_vao.empty:
                    _write_sheet(writer, df_khong_ro_vao, "Khong_Ro_Vao_KIEM_TRA")
                    logging.warning(f"[BIEN_DONG] {len(df_khong_ro_vao)} container VÀO không rõ nguồn gốc!")
            
            if not df_da_roi.empty and 'NguonGoc' in df_da_roi.columns:
                df_khong_ro_ra = df_da_roi[df_da_roi['NguonGoc'] == 'Không rõ']
                if not df_khong_ro_ra.empty:
                    _write_sheet(writer, df_khong_ro_ra, "Khong_Ro_Ra_KIEM_TRA")
                    logging.warning(f"[BIEN_DONG] {len(df_khong_ro_ra)} container RA không rõ nguồn gốc!")
                    
    except Exception as e:
        logging.error(f"Lỗi khi tạo BIEN_DONG_CHI_TIET: {e}")
        all_results["report_errors"].append(f"BIEN_DONG_CHI_TIET: {e}")
    
    # ========================================
    # FILE 6 & 7: Prepare both carrier outputs from the same validated ownership scope.
    carrier_scope = _write_carrier_reports(report_folder, all_results, raw_data)

    # ========================================
    # FILE 8: MASTER_LOG.xlsx - Tra cứu
    # ========================================
    master_log_path = report_folder / "8. MASTER_LOG.xlsx"
    try:
        df_master = main_results.get('master_log', pd.DataFrame())
        if not df_master.empty:
            with pd.ExcelWriter(master_log_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
                _write_sheet(writer, df_master, "All_Moves")
                _write_sheet(writer, main_results.get('timeline'), "Timeline")
    except Exception as e:
        logging.error(f"Lỗi khi tạo MASTER_LOG: {e}")
        all_results["report_errors"].append(f"MASTER_LOG: {e}")
    
    # ========================================
    # FILE 9: V5.1 MOVEMENT_SUMMARY.xlsx - Biến động chi tiết
    # ========================================
    movement_path = report_folder / "9. MOVEMENT_SUMMARY.xlsx"
    try:
        df_movement, balance_info = generate_full_movement_report(raw_data)
        with pd.ExcelWriter(movement_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
            # Sheet 1: Tổng hợp biến động
            _write_sheet(writer, df_movement, "Tong_Hop_Bien_Dong", add_total=False)

            # Sheet 2: Thông tin cân đối
            balance_df = pd.DataFrame([{
                'Hạng mục': 'Tồn cũ',
                'Giá trị': balance_info['ton_cu']
            }, {
                'Hạng mục': 'Nhập (Gate In + Nhập tàu)',
                'Giá trị': balance_info['nhap']
            }, {
                'Hạng mục': 'Xuất (Gate Out + Xuất tàu)',
                'Giá trị': balance_info['xuat']
            }, {
                'Hạng mục': 'Tồn mới dự kiến',
                'Giá trị': balance_info['ton_moi_du_kien']
            }, {
                'Hạng mục': 'Tồn mới thực tế',
                'Giá trị': balance_info['ton_moi_thuc_te']
            }, {
                'Hạng mục': 'Chênh lệch',
                'Giá trị': balance_info['chenh_lech']
            }, {
                'Hạng mục': 'Trạng thái',
                'Giá trị': '✅ CÂN ĐỐI' if balance_info['can_doi'] else '❌ CHƯA CÂN ĐỐI'
            }])
            _write_sheet(writer, balance_df, "Can_Doi", add_total=False)

            if carrier_scope is None:
                raise ValueError('Thiếu dữ liệu dùng chung cho báo cáo hãng.')
            df_vosco = all_results.pop("vosco_coc_summary", None)
            if df_vosco is None:
                df_vosco = create_vosco_movement_summary(raw_data, scope=carrier_scope)
            _write_sheet(writer, df_vosco, "Vosco_COC_Only", add_total=False)
            all_results['carrier_report_expected'][movement_path.name] = {
                'Tong_Hop_Bien_Dong': df_movement,
                'Can_Doi': balance_df,
                'Vosco_COC_Only': df_vosco,
            }

        logging.info(f"Đã tạo file Movement Summary: {movement_path}")
    except Exception as e:
        logging.error(f"Lỗi khi tạo MOVEMENT_SUMMARY: {e}")
        all_results["report_errors"].append(f"MOVEMENT_SUMMARY: {e}")


    # ========================================
    # FILE 10: V5.1 ERRORS_V51.xlsx - Kiểm tra lỗi V5.1
    # ========================================
    v51_results = main_results.get('v51_checks', {})
    if v51_results:
        v51_path = report_folder / "10. ERRORS_V51.xlsx"
        try:
            with pd.ExcelWriter(v51_path, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
                has_data = False
                
                # Sheet: Container thiếu phương án
                df_missing_pa = v51_results.get('V51_missing_phuong_an', pd.DataFrame())
                if not df_missing_pa.empty:
                    _write_sheet(writer, df_missing_pa, "Thieu_Phuong_An")
                    has_data = True
                
                # Sheet: Container đổi OPR
                df_opr = v51_results.get('V51_opr_changes', pd.DataFrame())
                if not df_opr.empty:
                    _write_sheet(writer, df_opr, "Doi_OPR")
                    has_data = True
                
                # Sheet: Container đổi Size (NGHIÊM TRỌNG)
                df_size = v51_results.get('V51_size_changes', pd.DataFrame())
                if not df_size.empty:
                    _write_sheet(writer, df_size, "Doi_Size_NGHIEM_TRONG")
                    has_data = True
                
                # Sheet: Container đổi F/E
                df_fe = v51_results.get('V51_fe_changes', pd.DataFrame())
                if not df_fe.empty:
                    _write_sheet(writer, df_fe, "Doi_FE")
                    has_data = True
                
                if has_data:
                    logging.info(f"Đã tạo file Errors V5.1: {v51_path}")
                else:
                    logging.info("V5.1: Không có lỗi nào được phát hiện.")
        except Exception as e:
            logging.error(f"Lỗi khi tạo ERRORS_V51: {e}")
            all_results["report_errors"].append(f"ERRORS_V51: {e}")
    
    logging.info(f"Hoàn tất! Báo cáo đã được tạo tại: {report_folder}")
