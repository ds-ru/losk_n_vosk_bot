from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .domain import Slot


def compute_target_friday(last_appointment_date: date) -> date:
    """Пятница третьей полной календарной недели после недели визита.

    Неделя визита не считается: после неё пропускаются две полные недели
    (понедельник–воскресенье), а запись ищется на следующую, третью неделю.
    Например, визит в пятницу 05.03.2027 → пятница 26.03.2027.
    Для любого дня недели результат — пятница; разница составляет 19–25 дней.
    """
    visit_monday = last_appointment_date - timedelta(days=last_appointment_date.weekday())
    target_monday = visit_monday + timedelta(days=21)  # третья неделя после недели визита
    return target_monday + timedelta(days=4)  # пятница


def parse_slot_string(value: str, tz: ZoneInfo) -> datetime:
    """Разбирает время Dikidi как локальное время салона."""
    naive = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    return naive.replace(tzinfo=tz)


def candidate_slots(
    times: list[str],
    target_date: date,
    tz: ZoneInfo,
    window_start: time,
    window_end: time,
    preferred_time: time,
    duration_minutes: int,
    *,
    now: datetime | None = None,
    min_lead_minutes: int = 0,
) -> list[Slot]:
    """Возвращает подходящие слоты, лучший — первым.

    Учитываются только слоты нужной даты, начало которых входит в диапазон
    [window_start, window_end] включительно. Слоты в прошлом отбрасываются.
    Сортировка: минимальное расстояние до preferred_time, затем более ранний.
    """
    preferred_dt = datetime.combine(target_date, preferred_time, tzinfo=tz)
    cutoff = now + timedelta(minutes=min_lead_minutes) if now is not None else None
    result: list[Slot] = []
    for raw in times:
        try:
            start = parse_slot_string(str(raw), tz)
        except (TypeError, ValueError):
            continue
        if start.date() != target_date:
            continue
        local_time = start.timetz().replace(tzinfo=None)
        if not (window_start <= local_time <= window_end):
            continue
        if cutoff is not None and start <= cutoff:
            continue
        result.append(
            Slot(
                start=start,
                end=start + timedelta(minutes=max(duration_minutes, 1)),
                raw=str(raw).strip(),
            )
        )

    def key(slot: Slot) -> tuple[float, datetime]:
        distance = abs((slot.start - preferred_dt).total_seconds())
        return distance, slot.start

    result.sort(key=key)
    return result
