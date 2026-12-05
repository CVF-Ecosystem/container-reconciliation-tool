from utils.rc_excel import write_text_excel
# File: reports/email_template_exporter.py
# @2026 v1.0: Xuất file theo template chuẩn BIEN DONG và TON BAI để gửi email cho hãng tàu

import pandas as pd
import logging
from pathlib import Path
from typing import Dict, List, Optional
from datetime import date

from config import Col
from reports.carrier_scope import CarrierRegistry, ScopedCarrierData, build_carrier_scope


# === TEMPLATE COLUMNS ===
# Giữ đúng thứ tự và tên cột như file mẫu để hãng tàu map vào TOS

BIEN_DONG_COLUMNS = [
    'Số Container', 'Số lệnh', 'Kích cỡ nội bộ', 'Kích cỡ ISO', 'F/E', 
    'Hãng KT', 'Vào/ Ra', 'Phương án', 'Phương tiện', 'Số xe / Sà lan',
    'Số rơmooc', 'Lịch trình tàu', 'Chủ hàng', 'Số BILL', 'Số Booking',
    'Hàng hóa', 'Loại hàng', 'Số niêm chì', 'Số niêm chì 1', 'Số niêm chì 2',
    'Trọng lượng', 'Cảng dỡ', 'Cảng đích', 'Vị trí bãi', 'VGM', 'CLASS',
    'UNNO', 'Nhiệt độ', 'Vent', 'Tình trạng Container', 'Cổng vào',
    'Xe vào cổng', 'Container vào bãi', 'Container ra bãi', 'Xe ra cổng',
    'Cổng ra', 'Số ngày lưu bãi', 'Ngày hoàn tất công việc bãi', 'Ghi chú',
    'PTGN', 'ĐTTT', 'HTTT', 'Số hóa đơn', 'Số PTC', 'Hàng nội/ ngoại',
    'Cảng chuyển', 'Cảng giao nhận', 'TLHQ', 'Giao quá hạn lệnh'
]

TON_BAI_COLUMNS = [
    'Hãng khai thác', 'Container', 'Kích cỡ', 'Kích cỡ ISO', 'Ghi chú',
    'Ghi chú nội bộ', 'Tình trạng vỏ', 'Năm sản xuất', 'Số ngày lưu bãi',
    'Lịch trình tàu', 'Tên tàu', 'Chuyến nhập', 'Chuyến xuất', 'Hướng',
    'Trạng thái', 'F/E', 'Phương án', 'Vị trí trên bãi', 'Cảng xếp',
    'Cảng dỡ', 'Cảng đích', 'Ngày nhập bãi', 'Ngày ra bãi', 'Loại Hàng',
    'Hàng Hóa', 'Trọng Lượng', 'Nhóm Trọng Lượng', 'VGM', 'Hủy', 'Nhiệt độ',
    'CLASS', 'UNNO', 'Chủ hàng', 'Số Booking', 'Số Vận Đơn', 'Số niêm chì',
    'Số niêm chì 1', 'Số niêm chì 2', 'Thanh Lý Hải Quan', 'Số tờ khai',
    'Hàng nội/ ngoại', 'Cảng chuyển', 'Cảng giao nhận', 'Số lệnh',
    'Thông gió', 'ĐVT thông gió'
]


# === COLUMN MAPPING ===
# Map từ columns nội bộ sang template columns
# @2026 v1.0: Mở rộng mapping để bao phủ tất cả các cột trong template

BIEN_DONG_MAPPING = {
    # Các cột từ config.Col
    Col.CONTAINER: 'Số Container',
    Col.JOB_ORDER: 'Số lệnh',
    Col.ISO: 'Kích cỡ ISO',
    Col.FE: 'F/E',
    Col.OPERATOR: 'Hãng KT',
    Col.VAO_RA: 'Vào/ Ra',
    Col.PHUONG_AN: 'Phương án',
    Col.LOCATION: 'Vị trí bãi',
    Col.XE_VAO_CONG: 'Xe vào cổng',
    Col.CONT_VAO_BAI: 'Container vào bãi',
    Col.CONT_RA_BAI: 'Container ra bãi',
    Col.XE_RA_CONG: 'Xe ra cổng',
    Col.NGAY_NHAP_BAI: 'Container vào bãi',  # Alias ngày nhập bãi
    Col.NGAY_RA_BAI: 'Container ra bãi',     # Alias ngày ra bãi
    Col.TRANSACTION_TIME: 'Ngày hoàn tất công việc bãi',  # Map thời điểm giao dịch
    
    # Các cột có thể có trong source data - mở rộng V5.4
    'Kích cỡ': 'Kích cỡ nội bộ',
    'Chủ hàng': 'Chủ hàng',
    'Số BILL': 'Số BILL',
    'Số Vận Đơn': 'Số BILL',  # Alias
    'Số Bill': 'Số BILL',  # Alias case-insensitive
    'Số Booking': 'Số Booking',
    'Hàng hóa': 'Hàng hóa',
    'Hàng Hóa': 'Hàng hóa',  # Alias
    'Loại hàng': 'Loại hàng',
    'Loại Hàng': 'Loại hàng',
    'Số niêm chì': 'Số niêm chì',
    'Số niêm chì 1': 'Số niêm chì 1',
    'Số niêm chì 2': 'Số niêm chì 2',
    'Trọng lượng': 'Trọng lượng',
    'Trọng Lượng': 'Trọng lượng',
    'VGM': 'VGM',
    'CLASS': 'CLASS',
    'UNNO': 'UNNO',
    'Nhiệt độ': 'Nhiệt độ',
    'Vent': 'Vent',
    'Thông gió': 'Vent',  # Alias
    'Ghi chú': 'Ghi chú',
    'Lịch trình tàu': 'Lịch trình tàu',
    'Tên tàu': 'Lịch trình tàu',  # Có thể dùng Tên tàu cho Lịch trình
    'Cảng dỡ': 'Cảng dỡ',
    'Cảng đích': 'Cảng đích',
    
    # V5.5: Thêm các cột còn thiếu - map từ source data
    'Hướng': 'Vào/ Ra',  # Hướng = Vào/Ra
    'LoaiGiaoDich': 'Vào/ Ra',  # Internal column
    'NguonGoc': 'Phương tiện',  # Source info
    'Trạng thái': 'Tình trạng Container',
    'Tình trạng vỏ': 'Tình trạng Container',  # Alias
    'ThoiDiemGiaoDich': 'Ngày hoàn tất công việc bãi',  # Internal time column
    'Ngày nhập bãi': 'Container vào bãi',  # Map ngày nhập bãi
    'Ngày ra bãi': 'Container ra bãi',     # Map ngày ra bãi
    'Vị trí trên bãi': 'Vị trí bãi',  # Alias
    'Số ngày lưu bãi': 'Số ngày lưu bãi',
    
    # Thêm các cột còn lại từ template
    'Phương tiện': 'Phương tiện',
    'Số xe / Sà lan': 'Số xe / Sà lan',
    'Số rơmooc': 'Số rơmooc',
    'Tình trạng Container': 'Tình trạng Container',
    'Cổng vào': 'Cổng vào',
    'Cổng ra': 'Cổng ra',
    'Ngày hoàn tất công việc bãi': 'Ngày hoàn tất công việc bãi',
    'PTGN': 'PTGN',
    'ĐTTT': 'ĐTTT',
    'HTTT': 'HTTT',
    'Số hóa đơn': 'Số hóa đơn',
    'Số PTC': 'Số PTC',
    'Hàng nội/ ngoại': 'Hàng nội/ ngoại',
    'Cảng chuyển': 'Cảng chuyển',
    'Cảng giao nhận': 'Cảng giao nhận',
    'TLHQ': 'TLHQ',
    'Thanh Lý Hải Quan': 'TLHQ',  # Alias
    'Giao quá hạn lệnh': 'Giao quá hạn lệnh',
}


TON_BAI_MAPPING = {
    # Các cột từ config.Col
    Col.OPERATOR: 'Hãng khai thác',
    Col.CONTAINER: 'Container',
    Col.ISO: 'Kích cỡ ISO',
    Col.FE: 'F/E',
    Col.PHUONG_AN: 'Phương án',
    Col.LOCATION: 'Vị trí trên bãi',
    Col.NGAY_NHAP_BAI: 'Ngày nhập bãi',
    Col.NGAY_RA_BAI: 'Ngày ra bãi',
    
    # Các cột có thể có trong source data - mở rộng V5.4
    'Kích cỡ': 'Kích cỡ',
    'Ghi chú': 'Ghi chú',
    'Ghi chú nội bộ': 'Ghi chú nội bộ',
    'Tình trạng vỏ': 'Tình trạng vỏ',
    'Năm sản xuất': 'Năm sản xuất',
    'Số ngày lưu bãi': 'Số ngày lưu bãi',
    'Lịch trình tàu': 'Lịch trình tàu',
    'Tên tàu': 'Tên tàu',
    'Chuyến nhập': 'Chuyến nhập',
    'Chuyến xuất': 'Chuyến xuất',
    'Hướng': 'Hướng',
    'Trạng thái': 'Trạng thái',
    'Cảng xếp': 'Cảng xếp',
    'Cảng dỡ': 'Cảng dỡ',
    'Cảng đích': 'Cảng đích',
    'Loại Hàng': 'Loại Hàng',
    'Loại hàng': 'Loại Hàng',  # Alias
    'Hàng Hóa': 'Hàng Hóa',
    'Hàng hóa': 'Hàng Hóa',  # Alias
    'Trọng Lượng': 'Trọng Lượng',
    'Trọng lượng': 'Trọng Lượng',  # Alias
    'VGM': 'VGM',
    'Nhiệt độ': 'Nhiệt độ',
    'CLASS': 'CLASS',
    'UNNO': 'UNNO',
    'Chủ hàng': 'Chủ hàng',
    'Số Booking': 'Số Booking',
    'Số Vận Đơn': 'Số Vận Đơn',
    'Số BILL': 'Số Vận Đơn',  # Alias cho Số Vận Đơn
    'Số niêm chì': 'Số niêm chì',
    'Số niêm chì 1': 'Số niêm chì 1',
    'Số niêm chì 2': 'Số niêm chì 2',
    'Số lệnh': 'Số lệnh',
    
    # V5.4: Thêm các cột còn thiếu
    'Nhóm Trọng Lượng': 'Nhóm Trọng Lượng',
    'Hủy': 'Hủy',
    'Thanh Lý Hải Quan': 'Thanh Lý Hải Quan',
    'TLHQ': 'Thanh Lý Hải Quan',  # Alias
    'Số tờ khai': 'Số tờ khai',
    'Hàng nội/ ngoại': 'Hàng nội/ ngoại',
    'Cảng chuyển': 'Cảng chuyển',
    'Cảng giao nhận': 'Cảng giao nhận',
    'Thông gió': 'Thông gió',
    'ĐVT thông gió': 'ĐVT thông gió',
}


def get_operator_list() -> List[str]:
    """Lấy danh sách các hãng tàu từ config."""
    return list(CarrierRegistry().recipients)


def get_operator_codes(operator_name: str) -> List[str]:
    """Lấy danh sách mã hãng tàu cho một tên hãng."""
    registry = CarrierRegistry()
    profile = registry.profiles.get(registry.resolve(operator_name))
    return list(profile.aliases) if profile is not None else []


def _create_empty_template(columns: List[str]) -> pd.DataFrame:
    """Tạo DataFrame rỗng với đúng columns của template."""
    return pd.DataFrame(columns=columns)


def _map_to_template(df: pd.DataFrame, column_mapping: Dict[str, str], 
                     template_columns: List[str]) -> pd.DataFrame:
    """
    Map DataFrame từ format nội bộ sang format template.
    
    Args:
        df: DataFrame gốc
        column_mapping: Dict mapping từ cột nội bộ -> cột template
        template_columns: List các cột template (theo đúng thứ tự)
        
    Returns:
        DataFrame đã được map với đầy đủ cột template
    """
    if df.empty:
        return _create_empty_template(template_columns)
    
    # Tạo DataFrame mới với tất cả cột template
    result = pd.DataFrame(index=range(len(df)), columns=template_columns)
    
    # Copy data từ các cột có mapping
    for internal_col, template_col in column_mapping.items():
        if internal_col in df.columns and template_col in template_columns:
            values = df[internal_col].reset_index(drop=True).astype('object')
            values = values.mask(values.astype('string').str.strip().eq('').fillna(False))
            result[template_col] = result[template_col].where(result[template_col].notna(), values)
    
    # Đảm bảo giữ đúng thứ tự cột
    result = result.reindex(columns=template_columns)
    
    return result


def enrich_with_raw_gate_data(df_bien_dong: pd.DataFrame, df_gate_in: pd.DataFrame = None, df_gate_out: pd.DataFrame = None) -> pd.DataFrame:
    from core.rc_events import enrich_gate_evidence
    return enrich_gate_evidence(df_bien_dong, df_gate_in, df_gate_out)


def filter_by_operator(df: pd.DataFrame, operator_name: str, 
                       operator_col: str = None) -> pd.DataFrame:
    """
    Lọc DataFrame theo hãng tàu.
    
    Args:
        df: DataFrame cần lọc
        operator_name: Tên hãng (VD: 'VMC', 'VFC')
        operator_col: Tên cột chứa mã hãng (mặc định: Col.OPERATOR hoặc 'Hãng khai thác')
    """
    if df.empty:
        return df
    
    # Tìm cột operator
    if operator_col is None:
        for col in [Col.OPERATOR, 'Hãng khai thác', 'Hãng KT', 'Lines']:
            if col in df.columns:
                operator_col = col
                break
    
    if operator_col is None or operator_col not in df.columns:
        raise ValueError("Không tìm thấy cột hãng; từ chối xuất dữ liệu để tránh lộ chéo hãng.")
    
    registry = CarrierRegistry()
    requested = registry.resolve(operator_name)
    if requested is None:
        return df.iloc[:0].copy()
    carriers = df[operator_col].map(registry.resolve)
    mask = carriers.eq(requested)
    if Col.CONTAINER in df:
        claim_counts = carriers.fillna('').groupby(df[Col.CONTAINER]).transform('nunique')
        mask &= claim_counts.eq(1)
    return df.loc[mask].copy()


def filter_gate_only(df: pd.DataFrame) -> pd.DataFrame:
    from core.rc_events import gate_only
    return gate_only(df)


def export_bien_dong_for_operator(
    df_bien_dong: pd.DataFrame,
    operator_name: str,
    date_str: str,
    output_dir: Path
) -> Optional[Path]:
    """
    Xuất file BIEN DONG theo template cho một hãng tàu.
    
    Args:
        df_bien_dong: DataFrame biến động (từ file 5. BIEN_DONG_CHI_TIET.xlsx)
        operator_name: Tên hãng (VD: 'VMC')
        date_str: Chuỗi ngày (VD: 'N12.1.2026')
        output_dir: Thư mục xuất file
        
    Returns:
        Path đến file đã tạo hoặc None nếu lỗi
    """
    registry = CarrierRegistry()
    if registry.resolve(operator_name) not in registry.recipients:
        return None
    try:
        # Lọc theo hãng
        df_filtered = filter_by_operator(df_bien_dong, operator_name)
        
        # V5.5: Chỉ giữ lại Gate In/Out, loại bỏ nhập/xuất tàu và shifting
        df_filtered = filter_gate_only(df_filtered)
        
        if df_filtered.empty:
            logging.info(f"[EmailExporter] Không có biến động qua cổng cho hãng {operator_name}")
            return None

        
        # Map sang template
        df_template = _map_to_template(df_filtered, BIEN_DONG_MAPPING, BIEN_DONG_COLUMNS)
        
        # Tạo tên file
        filename = f"BIEN DONG - {operator_name} - {date_str}.xlsx"
        filepath = output_dir / filename
        
        # Xuất file
        write_text_excel(df_template, filepath, sheet_name='BIEN DONG')
        logging.info(f"✅ Đã xuất: {filename} ({len(df_filtered)} containers)")
        
        return filepath
        
    except Exception as e:
        logging.error(f"Lỗi xuất TON BAI cho {operator_name}: {e}")
        return None


def filter_stacking_containers(
    df_ton_moi: pd.DataFrame,
    df_ton_cu: pd.DataFrame,
    df_gate_in: pd.DataFrame,
    df_gate_out: pd.DataFrame
) -> pd.DataFrame:
    """
    V5.5: Lọc container Stacking - có trong TON MOI nhưng KHÔNG có trong (Gate In/Out + TON CU).
    
    Container Stacking = chưa hoàn tất thủ tục vào/ra cổng, chỉ đang xếp trên bãi.
    
    Returns:
        DataFrame chứa các container Stacking
    """
    if df_ton_moi.empty or Col.CONTAINER not in df_ton_moi.columns:
        return pd.DataFrame()
    
    # Lấy tập hợp container từ các nguồn
    set_ton_moi = set(df_ton_moi[Col.CONTAINER].dropna())
    
    set_ton_cu = set()
    if not df_ton_cu.empty and Col.CONTAINER in df_ton_cu.columns:
        set_ton_cu = set(df_ton_cu[Col.CONTAINER].dropna())
    
    set_gate_in = set()
    if not df_gate_in.empty and Col.CONTAINER in df_gate_in.columns:
        set_gate_in = set(df_gate_in[Col.CONTAINER].dropna())
    
    set_gate_out = set()
    if not df_gate_out.empty and Col.CONTAINER in df_gate_out.columns:
        set_gate_out = set(df_gate_out[Col.CONTAINER].dropna())
    
    # Stacking = có trong TON MOI nhưng không có trong (gate + tồn cũ)
    set_known = set_ton_cu | set_gate_in | set_gate_out
    set_stacking = set_ton_moi - set_known
    
    if not set_stacking:
        return pd.DataFrame()
    
    df_stacking = df_ton_moi[df_ton_moi[Col.CONTAINER].isin(set_stacking)].copy()
    logging.info(f"[Stacking] Tìm thấy {len(df_stacking)} container Stacking")
    
    return df_stacking


def filter_incoming_containers(
    df_gate_in: pd.DataFrame
) -> pd.DataFrame:
    """
    V5.5: Lọc container Incoming - có phương án Trả rỗng/Hạ bãi nhưng chưa có giờ vào bãi.
    
    Incoming = xe đã vào cổng nhưng container chưa hạ xuống bãi.
    
    Returns:
        DataFrame chứa các container Incoming
    """
    if df_gate_in.empty:
        return pd.DataFrame()
    
    # Cần có cột Phương án và thời gian
    if Col.PHUONG_AN not in df_gate_in.columns:
        return pd.DataFrame()
    
    # Phương án Incoming: Trả rỗng, Hạ bãi (E hoặc F)
    incoming_phuong_an = [
        'TRẢ RỖNG', 'TRA RONG',  # Trả rỗng E
        'HẠ BÃI', 'HA BAI',       # Hạ bãi E/F
        'EMPTY RETURN', 'DROP OFF', 'DROP'
    ]
    
    # Kiểm tra container có phương án incoming
    mask_phuong_an = df_gate_in[Col.PHUONG_AN].astype('string').str.upper().str.contains(
        '|'.join(incoming_phuong_an), na=False
    )
    
    # Container chưa có giờ vào bãi (Incoming)
    mask_no_cont_time = pd.Series([True] * len(df_gate_in), index=df_gate_in.index)
    if Col.CONT_VAO_BAI in df_gate_in.columns:
        completion = df_gate_in[Col.CONT_VAO_BAI].astype('string').fillna('').str.strip()
        mask_no_cont_time = completion.eq('')
    
    # Incoming = có phương án hạ nhưng chưa có giờ vào bãi
    mask_incoming = mask_phuong_an & mask_no_cont_time
    
    df_incoming = df_gate_in[mask_incoming].copy()
    
    if not df_incoming.empty:
        logging.info(f"[Incoming] Tìm thấy {len(df_incoming)} container Incoming (chưa hạ bãi)")
    
    return df_incoming


def _stock_template_sheets(closing, opening, gate_in, gate_out, *, confirmed=False):
    stacking = filter_stacking_containers(closing, opening, gate_in, gate_out)
    incoming = filter_incoming_containers(gate_in)
    if confirmed and not incoming.empty:
        incoming = incoming.loc[incoming[Col.CONTAINER].isin(closing[Col.CONTAINER])
                                & ~incoming[Col.CONTAINER].isin(stacking.get(Col.CONTAINER, []))]
        incoming = incoming.drop_duplicates(Col.CONTAINER, keep="last")
    excluded = set(stacking.get(Col.CONTAINER, ())) | set(incoming.get(Col.CONTAINER, ()))
    main = closing.loc[~closing[Col.CONTAINER].isin(excluded)]
    sheets = {'TON BAI': _map_to_template(main, TON_BAI_MAPPING, TON_BAI_COLUMNS)}
    if not stacking.empty:
        sheets['Stacking'] = _map_to_template(stacking, TON_BAI_MAPPING, TON_BAI_COLUMNS)
    if not incoming.empty:
        sheets['Incoming'] = _map_to_template(incoming, BIEN_DONG_MAPPING, BIEN_DONG_COLUMNS)
    return sheets


def prepare_carrier_email_workbooks(carrier: ScopedCarrierData, date_str: str, *, confirmed_window=False):
    """Apply the existing template layout after ownership and event linkage are settled."""
    workbooks = {}
    if not carrier.profile.external_recipient:
        return {}
    name = carrier.profile.name
    if confirmed_window or not carrier.gate_movements.empty:
        workbooks[f'BIEN DONG - {name} - {date_str}.xlsx'] = {
            'BIEN DONG': _map_to_template(carrier.gate_movements, BIEN_DONG_MAPPING, BIEN_DONG_COLUMNS)
        }
    if confirmed_window or not carrier.closing.empty:
        workbooks[f'TON BAI - {name} - {date_str}.xlsx'] = _stock_template_sheets(
            carrier.closing, carrier.opening, carrier.gate_in, carrier.gate_out, confirmed=confirmed_window
        )
    return workbooks


def carrier_workbook_metadata(report):
    return {
        "Carrier": report["carrier"],
        "WindowStart": report["window"][0],
        "WindowEnd": report["window"][1],
        "StockAsOf": report["stock_as_of"],
        "StockBasis": report["stock_basis"],
        "ApprovalDigest": report["approval_digest"],
        "ScheduleBasis": report["schedule_basis"],
    }


def write_template_workbook(path, sheets, *, carrier_report=None):
    with pd.ExcelWriter(path, engine='xlsxwriter', engine_kwargs={'options': {
        'strings_to_formulas': False, 'strings_to_urls': False
    }}) as writer:
        for name, frame in sheets.items():
            write_text_excel(frame, writer, sheet_name=name)
        if carrier_report is not None:
            metadata = carrier_workbook_metadata(carrier_report)
            for key, value in metadata.items():
                writer.book.set_custom_property(key, value)
            first = metadata["WindowStart"].replace("T", " ")
            last = metadata["WindowEnd"].replace("T", " ")
            for sheet in writer.sheets.values():
                sheet.set_header(f"&LBiến động: {first} đến {last}")
                sheet.set_footer(f"&LTồn chốt: {metadata['StockAsOf'].replace('T', ' ')}")


def export_ton_bai_for_operator_v55(
    df_ton_bai: pd.DataFrame,
    operator_name: str,
    date_str: str,
    output_dir: Path,
    df_ton_cu: pd.DataFrame = None,
    df_gate_in: pd.DataFrame = None,
    df_gate_out: pd.DataFrame = None
) -> Optional[Path]:
    """
    V5.5: Xuất file TON BAI với sheet riêng cho Stacking và Incoming containers.
    
    Args:
        df_ton_bai: DataFrame tồn bãi (từ file TON MOI)
        operator_name: Tên hãng (VD: 'VMC')  
        date_str: Chuỗi ngày (VD: 'N12.1.2026')
        output_dir: Thư mục xuất file
        df_ton_cu: DataFrame tồn cũ (để lọc Stacking)
        df_gate_in: DataFrame Gate In (để lọc Stacking và Incoming)
        df_gate_out: DataFrame Gate Out (để lọc Stacking)
        
    Returns:
        Path đến file đã tạo hoặc None nếu lỗi
    """
    registry = CarrierRegistry()
    if registry.resolve(operator_name) not in registry.recipients:
        return None
    try:
        # Lọc theo hãng
        df_filtered = filter_by_operator(df_ton_bai, operator_name)
        
        if df_filtered.empty:
            logging.info(f"[EmailExporter] Không có tồn bãi cho hãng {operator_name}")
            return None
        
        # Chuẩn bị dữ liệu cho filter Stacking/Incoming
        df_ton_cu_filtered = filter_by_operator(df_ton_cu, operator_name) if df_ton_cu is not None else pd.DataFrame()
        df_gate_in_filtered = filter_by_operator(df_gate_in, operator_name) if df_gate_in is not None else pd.DataFrame()
        df_gate_out_filtered = filter_by_operator(df_gate_out, operator_name) if df_gate_out is not None else pd.DataFrame()
        
        sheets = _stock_template_sheets(df_filtered, df_ton_cu_filtered, df_gate_in_filtered, df_gate_out_filtered)
        filepath = output_dir / f"TON BAI - {operator_name} - {date_str}.xlsx"
        write_template_workbook(filepath, sheets)
        logging.info("Đã xuất: %s (%d dòng tồn)", filepath.name, len(df_filtered))

        return filepath
        
    except Exception as e:
        logging.error(f"Lỗi xuất TON BAI cho {operator_name}: {e}")
        return None


def export_ton_bai_for_operator(
    df_ton_bai: pd.DataFrame,
    operator_name: str,
    date_str: str,
    output_dir: Path
) -> Optional[Path]:
    """
    Xuất file TON BAI theo template cho một hãng tàu.
    
    Args:
        df_ton_bai: DataFrame tồn bãi (từ file TON MOI)
        operator_name: Tên hãng (VD: 'VMC')  
        date_str: Chuỗi ngày (VD: 'N12.1.2026')
        output_dir: Thư mục xuất file
        
    Returns:
        Path đến file đã tạo hoặc None nếu lỗi
    """
    registry = CarrierRegistry()
    if registry.resolve(operator_name) not in registry.recipients:
        return None
    try:
        # Lọc theo hãng
        df_filtered = filter_by_operator(df_ton_bai, operator_name)
        
        if df_filtered.empty:
            logging.info(f"[EmailExporter] Không có tồn bãi cho hãng {operator_name}")
            return None
        
        # Map sang template
        df_template = _map_to_template(df_filtered, TON_BAI_MAPPING, TON_BAI_COLUMNS)
        
        # Tạo tên file
        filename = f"TON BAI - {operator_name} - {date_str}.xlsx"
        filepath = output_dir / filename
        
        # Xuất file
        write_text_excel(df_template, filepath, sheet_name='TON BAI')
        logging.info(f"✅ Đã xuất: {filename} ({len(df_filtered)} containers)")
        
        return filepath
        
    except Exception as e:
        logging.error(f"Lỗi xuất TON BAI cho {operator_name}: {e}")
        return None


def _legacy_carrier_columns(frame):
    if frame is None or frame.empty:
        return pd.DataFrame(columns=[Col.CONTAINER, Col.OPERATOR])
    if Col.OPERATOR not in frame:
        for name in ('Hãng KT', 'Lines'):
            if name in frame:
                return frame.assign(**{Col.OPERATOR: frame[name]})
    return frame

def export_all_operators(
    df_bien_dong: pd.DataFrame,
    df_ton_bai: pd.DataFrame,
    date_str: str,
    output_dir: Path,
    operators: List[str] = None,
    parallel: bool = True,
    chunk_size: int = 50000,
    df_ton_cu: pd.DataFrame = None,
    df_gate_in: pd.DataFrame = None,
    df_gate_out: pd.DataFrame = None,
    enable_stacking_incoming_filter: bool = True
) -> Dict[str, Dict[str, Path]]:
    """
    Xuất file cho tất cả hãng tàu với hỗ trợ parallel processing và chunking.
    
    V5.5: Hỗ trợ tách riêng Stacking/Incoming containers.
    
    Args:
        df_bien_dong: DataFrame biến động
        df_ton_bai: DataFrame tồn bãi
        date_str: Chuỗi ngày
        output_dir: Thư mục xuất
        operators: Danh sách hãng cần xuất (None = tất cả)
        parallel: Sử dụng parallel processing (default: True)
        chunk_size: Số rows tối đa mỗi chunk khi file lớn (default: 50000)
        df_ton_cu: DataFrame tồn cũ (cho Stacking filter)
        df_gate_in: DataFrame Gate In (cho Stacking/Incoming filter)
        df_gate_out: DataFrame Gate Out (cho Stacking filter)
        enable_stacking_incoming_filter: Bật/tắt tách riêng Stacking/Incoming (default: True)
        
    Returns:
        Dict với key=operator, value={'bien_dong': path, 'ton_bai': path}
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    
    registry = CarrierRegistry()
    requested = registry.recipients if operators is None else operators
    operators = list(dict.fromkeys(name for code in requested
                                   if (name := registry.resolve(code)) in registry.recipients))
    
    results = {}
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    
    total_rows = len(df_bien_dong) + len(df_ton_bai)
    logging.info(f"=== BẮT ĐẦU XUẤT FILE EMAIL TEMPLATE CHO {len(operators)} HÃNG ({total_rows:,} rows) ===")
    
    # Determine which export function to use
    use_v55 = enable_stacking_incoming_filter and (df_ton_cu is not None or df_gate_in is not None)
    if use_v55:
        logging.info("[V5.5] Bật chế độ tách riêng Stacking/Incoming containers")

    movements = _legacy_carrier_columns(filter_gate_only(df_bien_dong))
    data = {
        'ton_cu': _legacy_carrier_columns(df_ton_cu),
        'ton_moi': _legacy_carrier_columns(df_ton_bai),
    }
    for key, raw in (('gate_in', df_gate_in), ('gate_out', df_gate_out)):
        if raw is None and Col.SOURCE_KEY in movements:
            raw = movements.loc[movements[Col.SOURCE_KEY].eq(key)]
        data[key] = _legacy_carrier_columns(raw)
    scope = build_carrier_scope(data, registry=registry, legacy_claims=movements, allow_incomplete_movements=True)
    held = scope.exceptions[Col.CONTAINER]
    movements = movements.loc[~movements[Col.CONTAINER].isin(held)]
    movement_carriers = movements[Col.OPERATOR].map(registry.resolve)
    
    def export_single_operator(operator):
        """Export cho một operator."""
        name = registry.resolve(operator)
        if name is None:
            return operator, None, None
        carrier = scope.carriers[name]
        bien_dong_path = export_bien_dong_for_operator(
            movements.loc[movement_carriers.eq(name)], operator, date_str, output_dir
        )
        
        if use_v55:
            # V5.5: Sử dụng function mới với Stacking/Incoming filtering
            ton_bai_path = export_ton_bai_for_operator_v55(
                carrier.closing, operator, date_str, output_dir,
                df_ton_cu=carrier.opening,
                df_gate_in=carrier.gate_in,
                df_gate_out=carrier.gate_out
            )
        else:
            # Legacy: Không tách Stacking/Incoming
            ton_bai_path = export_ton_bai_for_operator(
                carrier.closing, operator, date_str, output_dir
            )
        return operator, bien_dong_path, ton_bai_path
    
    # Parallel processing nếu có nhiều operators và data lớn
    if parallel and len(operators) > 2 and total_rows > 10000:
        max_workers = min(4, len(operators))  # Tối đa 4 threads
        logging.info(f"[PARALLEL] Sử dụng {max_workers} threads")
        
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(export_single_operator, op): op for op in operators}
            
            for future in as_completed(futures):
                try:
                    operator, bien_dong_path, ton_bai_path = future.result()
                    if bien_dong_path or ton_bai_path:
                        results[operator] = {
                            'bien_dong': bien_dong_path,
                            'ton_bai': ton_bai_path
                        }
                except Exception as e:
                    op = futures[future]
                    logging.error(f"Lỗi parallel export cho {op}: {e}")
    else:
        # Sequential processing
        for operator in operators:
            _, bien_dong_path, ton_bai_path = export_single_operator(operator)
            
            if bien_dong_path or ton_bai_path:
                results[operator] = {
                    'bien_dong': bien_dong_path,
                    'ton_bai': ton_bai_path
                }
    
    logging.info(f"=== HOÀN TẤT XUẤT FILE CHO {len(results)} HÃNG ===")
    return results


def export_large_file_chunked(
    df: pd.DataFrame,
    filepath: Path,
    sheet_name: str,
    chunk_size: int = 100000
) -> Path:
    """
    Xuất file Excel lớn theo chunks để tránh memory issues.
    
    Args:
        df: DataFrame cần xuất
        filepath: Đường dẫn file output
        sheet_name: Tên sheet
        chunk_size: Số rows mỗi chunk
        
    Returns:
        Path đến file đã tạo
    """
    import xlsxwriter
    
    total_rows = len(df)
    
    if total_rows <= chunk_size:
        # File nhỏ, xuất bình thường
        write_text_excel(df, filepath, sheet_name=sheet_name)
        return filepath
    
    logging.info(f"[CHUNKED] Xuất file lớn {total_rows:,} rows theo chunks...")
    
    # Sử dụng xlsxwriter cho hiệu suất tốt hơn với file lớn
    with pd.ExcelWriter(filepath, engine='xlsxwriter', engine_kwargs={'options': {'strings_to_formulas': False, 'strings_to_urls': False}}) as writer:
        df.to_excel(writer, index=False, sheet_name=sheet_name)
        
        # Tối ưu memory
        workbook = writer.book
        workbook.set_properties({
            'title': f'Export {total_rows:,} rows',
            'author': 'Container Inventory System',
            'comments': 'Auto-generated large file export'
        })
    
    logging.info(f"[CHUNKED] Hoàn tất xuất {filepath.name}")
    return filepath
