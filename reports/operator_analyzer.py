"""Inventory views backed by the shared carrier scope."""
from typing import Any

import pandas as pd

from config import Col
from reports.carrier_scope import build_carrier_scope


def analyze_by_operator(all_dfs, *, operator_mismatch=None) -> dict[str, Any]:
    scope = build_carrier_scope(
        all_dfs, operator_mismatch=operator_mismatch
    )
    opening, closing, leaving, arriving = [], [], [], []
    for carrier in scope.carriers.values():
        opening.append(carrier.opening)
        closing.append(carrier.closing)
        removed, added = carrier.stock_changes()
        leaving.append(removed)
        arriving.append(added)

    def details(frames):
        populated = [frame for frame in frames if not frame.empty]
        return pd.concat(populated, ignore_index=True) if populated else pd.DataFrame(columns=[Col.CONTAINER, 'Lines'])

    opening_details = details(opening)
    closing_details = details(closing)
    opening_summary = details([opening_details, scope.held_opening.assign(Lines='Chờ xác minh')])
    closing_summary = details([closing_details, scope.held_closing.assign(Lines='Chờ xác minh')])
    summary = pd.DataFrame({
        'Tồn Cũ': opening_summary.groupby('Lines')[Col.CONTAINER].nunique(),
        'Tồn Mới': closing_summary.groupby('Lines')[Col.CONTAINER].nunique(),
    }).fillna(0).astype(int)
    summary['Biến Động'] = summary['Tồn Mới'] - summary['Tồn Cũ']
    summary = summary.sort_values(by='Tồn Cũ', ascending=False)

    return {
        'summary': summary,
        'details_ton_cu': opening_details,
        'details_ton_moi': closing_details,
        'details_roi_bai': details(leaving),
        'details_moi_vao': details(arriving),
        'carrier_scope': scope,
    }
