"""Display provenance for a resolved reconciliation publication."""

from datetime import datetime

from core.rc_publish import PublishedRun


def publication_time(publication: PublishedRun) -> str | None:
    """Return the recorded publication time, using the saved time for old pointers."""
    if publication.published_at:
        return publication.published_at
    from core_logic import load_result_metadata

    metadata = load_result_metadata(publication.state_dir, resolve_publication=False)
    return metadata.get("saved_at") if isinstance(metadata, dict) else None


def publication_label(publication: PublishedRun | None) -> str:
    if publication is None:
        return "Dữ liệu cũ chưa có mã lần chạy đã công bố."
    timestamp = publication_time(publication) or "Không ghi nhận"
    return f"Mã lần chạy {publication.run_id} · Thời điểm cập nhật {timestamp}"


def snapshot_period(db, publication: PublishedRun | None) -> tuple[datetime | None, str | None]:
    """Select the publication's exact inventory period or the legacy full-day view."""
    if publication is not None:
        period_end = publication.manifest.get("period_end")
        return (
            datetime.fromisoformat(period_end) if period_end else None,
            publication.manifest.get("time_slot"),
        )
    dates = db.get_available_dates(limit=1)
    return (datetime.fromisoformat(dates[0]) if dates else None, None)


class LegacySnapshotSchemaError(RuntimeError):
    """Legacy history must be copied and migrated before shift analytics can read it."""


def check_analytics_history(db, publication: PublishedRun | None) -> None:
    if publication is None and not db.supports_snapshot_recovery():
        raise LegacySnapshotSchemaError(
            "Lịch sử cũ chưa hỗ trợ chọn ca. Hãy sao lưu cơ sở dữ liệu và chạy "
            "đối soát có ngày, ca xác định để chuyển đổi trên bản sao. "
            "Cơ sở dữ liệu gốc được giữ lại."
        )
