from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.scheduling import candidate_slots, compute_target_friday, parse_slot_string

MSK = ZoneInfo("Europe/Moscow")


@pytest.mark.parametrize(
    ("last", "expected"),
    [
        (date(2027, 1, 15), date(2027, 2, 5)),   # пример пользователя: пятница → +21 день
        (date(2027, 1, 8), date(2027, 1, 29)),   # пятница → +21 день
        (date(2027, 1, 6), date(2027, 1, 29)),   # среда → третья неделя после визита
        (date(2027, 1, 10), date(2027, 1, 29)),  # воскресенье → +19 дней
        (date(2027, 1, 11), date(2027, 2, 5)),   # понедельник → +25 дней
        (date(2026, 12, 25), date(2027, 1, 15)),
        (date(2027, 1, 7), date(2027, 1, 29)),
    ],
)
def test_compute_target_friday(last: date, expected: date) -> None:
    result = compute_target_friday(last)
    assert result == expected
    assert result.weekday() == 4
    assert 19 <= (result - last).days <= 25


def test_every_weekday_lands_on_friday_in_third_week() -> None:
    monday = date(2027, 3, 1)
    for offset in range(7):
        last = monday + timedelta(days=offset)
        target = compute_target_friday(last)
        assert target.weekday() == 4
        assert last + timedelta(days=19) <= target <= last + timedelta(days=25)


def test_candidate_slots_filters_window_and_orders_by_preference() -> None:
    times = [
        "2027-01-08 16:30:00",
        "2027-01-08 16:45:00",
        "2027-01-08 17:00:00",
        "2027-01-08 17:15:00",
        "2027-01-08 17:30:00",
        "2027-01-09 17:00:00",  # чужая дата
        "мусор",
    ]
    slots = candidate_slots(
        times,
        date(2027, 1, 8),
        MSK,
        time(16, 45),
        time(17, 15),
        time(17, 0),
        duration_minutes=60,
    )
    assert [slot.start.strftime("%H:%M") for slot in slots] == ["17:00", "16:45", "17:15"]
    assert slots[0].start.tzinfo == MSK
    assert slots[0].end == datetime(2027, 1, 8, 18, 0, tzinfo=MSK)
    assert slots[0].raw == "2027-01-08 17:00:00"


def test_window_boundaries_are_inclusive() -> None:
    slots = candidate_slots(
        ["2027-01-08 16:44:00", "2027-01-08 16:45:00", "2027-01-08 17:15:00", "2027-01-08 17:16:00"],
        date(2027, 1, 8),
        MSK,
        time(16, 45),
        time(17, 15),
        time(17, 0),
        60,
    )
    assert [slot.start.strftime("%H:%M") for slot in slots] == ["16:45", "17:15"]


def test_does_not_offer_slots_in_the_past_or_too_close_to_now() -> None:
    now = datetime(2027, 1, 8, 16, 50, tzinfo=MSK)
    slots = candidate_slots(
        ["2027-01-08 16:45:00", "2027-01-08 17:00:00", "2027-01-08 17:15:00"],
        date(2027, 1, 8),
        MSK,
        time(16, 45),
        time(17, 15),
        time(17, 0),
        60,
        now=now,
        min_lead_minutes=15,
    )
    assert [slot.start.strftime("%H:%M") for slot in slots] == ["17:15"]


def test_sample_of_user_manual_schedule_has_no_window_slot() -> None:
    # В ручном проходе 10.01.2027 Dikidi вернул 17:45 и 19:30 — оба вне окна.
    slots = candidate_slots(
        ["2027-01-10 17:45:00", "2027-01-10 19:30:00"],
        date(2027, 1, 10),
        MSK,
        time(16, 45),
        time(17, 15),
        time(17, 0),
        60,
    )
    assert slots == []


def test_parse_slot_string_treats_value_as_salon_local_time() -> None:
    parsed = parse_slot_string("2027-01-15 17:00:00", MSK)
    assert parsed == datetime(2027, 1, 15, 17, 0, tzinfo=MSK)
    assert parsed.utcoffset() == timedelta(hours=3)
