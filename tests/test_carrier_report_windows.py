from datetime import date, datetime

import pytest

from utils.time_slot_filter import resolve_carrier_report_window


@pytest.mark.parametrize("carrier,start", [
    ("VIMC Lines", datetime(2026, 11, 19, 15)),
    (" svM ", datetime(2026, 11, 19, 15)),
    ("VLC", datetime(2026, 11, 19, 15)),
    ("VOSCO", datetime(2026, 11, 19, 8)),
    ("voc", datetime(2026, 11, 19, 8)),
])
def test_weekday_morning(carrier, start):
    assert resolve_carrier_report_window(carrier, date(2026, 11, 20), "morning") == (
        start, datetime(2026, 11, 20, 8))


@pytest.mark.parametrize("carrier,hour", [("VMC", 15), ("SVC", 8)])
def test_monday_morning_starts_friday(carrier, hour):
    assert resolve_carrier_report_window(carrier, datetime(2026, 11, 23), "morning") == (
        datetime(2026, 11, 20, hour), datetime(2026, 11, 23, 8))


@pytest.mark.parametrize("carrier", ["VIMC Lines", "Vosco"])
@pytest.mark.parametrize("day", [date(2026, 11, 20), date(2026, 11, 23)])
def test_afternoon(carrier, day):
    assert resolve_carrier_report_window(carrier, day, "afternoon") == (
        datetime.combine(day, datetime.min.time()).replace(hour=8),
        datetime.combine(day, datetime.min.time()).replace(hour=15))


@pytest.mark.parametrize("carrier", ["Vinafco", "VFC", "unknown", ""])
def test_unconfirmed_carriers_have_no_confirmed_window(carrier):
    assert resolve_carrier_report_window(carrier, date(2026, 11, 23), "morning") is None


def test_invalid_shift_fails_instead_of_guessing():
    with pytest.raises(ValueError):
        resolve_carrier_report_window("VOSCO", date(2026, 11, 23), "full")
