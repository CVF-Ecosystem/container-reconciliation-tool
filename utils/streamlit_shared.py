# File: utils/streamlit_shared.py — @2026 v1.0
"""
Shared utilities for the Streamlit multi-page dashboard.

This module intentionally lives outside `pages/` so Streamlit does not expose it
as a blank user-facing page in the sidebar.
"""

import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional

import streamlit as st

import config
from core.rc_publish import current_publication
from core_logic import load_results
from utils.history_db import HistoryDatabase
from utils.published_view import publication_label
from utils.translation import translator_instance


SHARED_CSS = """
<style>
    .stDataFrame thead th {
        text-align: center !important;
        font-weight: bold !important;
    }
    .stDataFrame tbody td {
        text-align: left !important;
    }
    .stDataFrame tbody td:nth-child(n+3) {
        text-align: right !important;
    }
    .stDataFrame td, .stDataFrame th {
        padding: 4px 8px !important;
        white-space: nowrap !important;
    }
    .stDataFrame table {
        width: auto !important;
        table-layout: auto !important;
    }
</style>
"""


def setup_page(page_title: str = "Báo cáo tồn bãi"):
    """Common page setup: CSS and language selector."""
    st.markdown(SHARED_CSS, unsafe_allow_html=True)

    st.sidebar.title("Language / Ngôn ngữ")
    selected_language_code = st.sidebar.selectbox(
        "Choose a language / Chọn ngôn ngữ",
        options=["vi", "en"],
        format_func=lambda x: "Tiếng Việt" if x == "vi" else "English",
        key="language_selector",
    )
    translator_instance.set_language(selected_language_code or "vi")
    return translator_instance.get_translator()


@st.cache_data(ttl=300, show_spinner=False)
def _load_published_dashboard_data(
    state_dir_str: str, run_id: str, report_folder_str: str
) -> Optional[Dict[str, Any]]:
    """Cache only published, immutable generations, keyed by directory and run ID."""
    results = load_results(Path(state_dir_str), resolve_publication=False)
    if results is None:
        return None
    # Earlier generations omit run_id in the saved result but include report_folder.
    saved_folder = results.get("report_folder")
    if (results.get("run_id", run_id) != run_id or not saved_folder
            or Path(saved_folder).resolve() != Path(report_folder_str).resolve()):
        raise RuntimeError("Dashboard data does not belong to the published run")
    return results


def load_dashboard_data(output_dir_str: str) -> Optional[Dict[str, Any]]:
    """Read the current state without letting a cache hide pointer updates."""
    return load_dashboard_view(Path(output_dir_str))[0]


def load_dashboard_view(output_dir: Path):
    publication = current_publication(output_dir)
    if publication is None:
        results = load_results(output_dir, resolve_publication=False)
        return results, output_dir, None
    results = _load_published_dashboard_data(
        str(publication.state_dir), publication.run_id, str(publication.report_folder)
    )
    return results, publication.state_dir, publication


def get_results(auto_refresh_seconds: int = 0, *, t=None) -> Optional[Dict[str, Any]]:
    """Get cached results with manual and optional auto-refresh."""
    col1, col2 = st.sidebar.columns([2, 1])

    with col1:
        if st.button("🔄 Tải lại dữ liệu", key="reload_btn", use_container_width=True):
            _load_published_dashboard_data.clear()
            st.rerun()

    with col2:
        auto_refresh = st.checkbox("Auto", key="auto_refresh_toggle", value=False)

    if auto_refresh:
        refresh_interval = st.sidebar.slider(
            "Refresh mỗi (giây)",
            min_value=30,
            max_value=600,
            value=auto_refresh_seconds or 300,
            step=30,
            key="refresh_interval",
        )

        placeholder = st.sidebar.empty()
        last_refresh_key = "last_refresh_time"
        if last_refresh_key not in st.session_state:
            st.session_state[last_refresh_key] = time.time()

        elapsed = time.time() - st.session_state[last_refresh_key]
        remaining = max(0, refresh_interval - elapsed)
        placeholder.caption(f"⏱️ Tự động tải lại sau {remaining:.0f}s")

        if elapsed >= refresh_interval:
            st.session_state[last_refresh_key] = time.time()
            _load_published_dashboard_data.clear()
            st.rerun()

    try:
        results, state_dir, publication = load_dashboard_view(config.OUTPUT_DIR)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        logging.warning("Unable to open published dashboard results: %s", exc)
        st.error("Không mở được kết quả đã công bố. Hãy kiểm tra thư mục kết quả.")
        st.stop()
    if results is not None and t is not None:
        show_data_info(state_dir, publication, t)
    return results


def show_data_info(state_dir, publication, t):
    """Show provenance and available dates from the same selected state."""
    st.success(publication_label(publication))
    try:
        history_db = HistoryDatabase(state_dir, read_only=True, resolve_publication=False)
        if not history_db.db_path.is_file():
            return
        available_dates = history_db.get_available_dates(limit=100)
        if available_dates:
            dates_count = len(available_dates)
            first_date = available_dates[-1]
            last_date = available_dates[0]
            date_range = first_date if dates_count == 1 else f"{first_date} → {last_date}"
            st.info(f"📊 **{t('data_available')}** {dates_count} {t('days')} ({date_range})")
    except Exception as e:
        logging.debug(f"Could not load history database dates: {e}")
