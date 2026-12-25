from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import unescape
from zoneinfo import ZoneInfo

from .domain import BotPhase, BotState

WEEKDAYS_RU = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
MONTHS_GENITIVE = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

PHASE_LABELS = {
    BotPhase.INIT: "не настроено — ожидается последняя дата визита",
    BotPhase.WATCHING: "наблюдаю за расписанием",
    BotPhase.OFFER_PENDING: "жду вашего решения по найденному слоту",
    BotPhase.AWAITING_CODE: "жду SMS-код подтверждения",
    BotPhase.CONFIRMING: "подтверждаю запись в Dikidi",
    BotPhase.PAUSED: "поиск приостановлен",
}


def ru_date(value: date) -> str:
    return f"{value.day} {MONTHS_GENITIVE[value.month - 1]} {value.year}"


def ru_weekday(value: date) -> str:
    return WEEKDAYS_RU[value.weekday()]


def ru_datetime(value: datetime) -> str:
    return f"{value.strftime('%d.%m.%Y %H:%M')}"


def slot_label(slot: datetime, duration_minutes: int | None = None) -> str:
    if duration_minutes:
        end = slot + timedelta(minutes=int(duration_minutes))
        return f"{slot.strftime('%H:%M')}–{end.strftime('%H:%M')}"
    return slot.strftime("%H:%M")


def format_money(value: str, currency: str = "RUB") -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        number = Decimal(raw.replace("\u00a0", "").replace(" ", "").replace(",", "."))
        text = f"{number:,.2f}".replace(",", " ").replace(".", ",")
        if text.endswith(",00"):
            text = text[:-3]
    except (InvalidOperation, ValueError):
        text = raw
    symbol = "₽" if currency.upper() in {"RUB", "RUR"} else currency.upper()
    return f"{text} {symbol}".strip()


def mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) >= 4:
        return f"…{digits[-4:]}"
    return "указанный номер"


def safe_name(value: str) -> str:
    return unescape(value or "").strip()


def start_text() -> str:
    return (
        "Здравствуйте! Я помогу записаться в салон через Dikidi.\n\n"
        "Правило записи: после визита пропускаются две полные недели, следующая запись — "
        "на пятницу третьей недели после недели визита. Например, визит 05.03.2027 → "
        "запись 26.03.2027. Желаемое время начала — с 16:45 до 17:15.\n\n"
        "Я сама слежу за свободными окнами. Когда появится подходящий слот, пришлю его "
        "на одобрение. От вас нужны только кнопка «Одобрить» и, если Dikidi попросит, "
        "код из SMS.\n\n"
        "Команды: /status — текущее состояние, /cancel — отменить текущее предложение, "
        "/help — помощь."
    )


def help_text() -> str:
    return (
        "Что я умею:\n"
        "• сама проверяю расписание Dikidi по правилу «через 2 недели после приёма, пятница»;\n"
        "• присылаю найденный слот на одобрение или отказ;\n"
        "• после одобрения удерживаю слот, запрашиваю SMS-код и подтверждаю запись;\n"
        "• после успешной записи пересчитываю следующую дату.\n\n"
        "Команды:\n"
        "/status — состояние и последняя ошибка;\n"
        "/cancel — отклонить текущее предложение и освободить слот;\n"
        "/pause — приостановить поиск; /resume — продолжить;\n"
        "/poll — проверить расписание сейчас;\n"
        "/set_last ГГГГ-ММ-ДД — задать дату последнего визита (только администратор).\n\n"
        "Правило дат: после недели визита пропускаются две полные недели; целевая дата — "
        "пятница третьей недели после недели визита. Для визита 05.03.2027 это 26.03.2027."
    )


def offer_text(state: BotState, tz: ZoneInfo) -> str:
    slot = state.offer_slot
    if slot is None:
        return "Найдено предложение записи."
    local = slot.astimezone(tz)
    meta = state.offer_meta or {}
    duration = meta.get("duration_minutes")
    price = format_money(str(meta.get("price") or ""), str(meta.get("currency") or "RUB"))
    lines = [
        "Найдено подходящее окно для записи:",
        f"• {ru_weekday(local.date())}, {ru_date(local.date())}",
        f"• время: {slot_label(local, int(duration) if duration else None)}",
    ]
    if meta.get("master_name"):
        lines.append(f"• мастер: {safe_name(str(meta['master_name']))}")
    if meta.get("service_name"):
        lines.append(f"• услуга: {safe_name(str(meta['service_name']))}")
    if price:
        lines.append(f"• стоимость: {price}")
    place = ", ".join(
        part
        for part in (
            safe_name(str(meta.get("company_name") or "")),
            safe_name(str(meta.get("address") or "")),
        )
        if part
    )
    if place:
        lines.append(f"• место: {place}")
    until = state.offer_expires_at.astimezone(tz).strftime("%H:%M") if state.offer_expires_at else ""
    lines.append("")
    if until:
        lines.append(f"Слот удерживается до {until}. Подтвердите запись или отклоните предложение.")
    else:
        lines.append("Подтвердите запись или отклоните предложение.")
    return "\n".join(lines)


def sms_requested_text(state: BotState, tz: ZoneInfo, phone: str) -> str:
    slot = state.offer_slot.astimezone(tz) if state.offer_slot else None
    until = state.code_deadline.astimezone(tz).strftime("%H:%M") if state.code_deadline else ""
    lines = ["Запись одобрена, слот удерживается."]
    if slot:
        lines.append(f"Время: {ru_weekday(slot.date())}, {ru_date(slot.date())}, {slot.strftime('%H:%M')}.")
    lines.append(f"Dikidi отправил SMS с кодом на номер {mask_phone(phone)}.")
    if until:
        lines.append(f"Пришлите код сюда сообщением до {until}. Это последний шаг для клиента.")
    else:
        lines.append("Пришлите код сюда сообщением. Это последний шаг для клиента.")
    return "\n".join(lines)


def success_text(result, tz: ZoneInfo, next_target: date | None) -> str:
    local = result.slot.astimezone(tz)
    price = format_money(result.cost, result.currency)
    lines = [
        "Есть запись! Dikidi подтвердил бронирование.",
        f"• дата: {ru_weekday(local.date())}, {ru_date(local.date())}",
        f"• время: {local.strftime('%H:%M')}",
    ]
    if result.master_name:
        lines.append(f"• мастер: {safe_name(result.master_name)}")
    if result.service_name:
        lines.append(f"• услуга: {safe_name(result.service_name)}")
    if price:
        lines.append(f"• стоимость: {price}")
    lines.append(f"• номер записи: {result.record_id}")
    place = ", ".join(
        part
        for part in (safe_name(result.company_name), safe_name(result.address))
        if part
    )
    if place:
        lines.append(f"• место: {place}")
    if next_target:
        lines.append("")
        lines.append(f"Следующую запись ищу на {ru_weekday(next_target)}, {ru_date(next_target)}.")
    return "\n".join(lines)


def status_text(state: BotState, tz: ZoneInfo, now: datetime) -> str:
    lines = [f"Статус: {PHASE_LABELS.get(state.phase, state.phase.value)}."]
    if state.last_appointment_date:
        lines.append(f"Последний визит: {ru_date(state.last_appointment_date)}.")
        if state.last_record_id:
            lines.append(f"Номер последней записи Dikidi: {state.last_record_id}.")
    else:
        lines.append("Последний визит: не задан. Администратор может выполнить /set_last ГГГГ-ММ-ДД.")
    if state.target_date:
        lines.append(f"Целевая дата: {ru_weekday(state.target_date)}, {ru_date(state.target_date)}.")
    if state.phase == BotPhase.OFFER_PENDING and state.offer_slot:
        local = state.offer_slot.astimezone(tz)
        until = state.offer_expires_at.astimezone(tz).strftime("%H:%M") if state.offer_expires_at else "—"
        lines.append(
            f"Предложение: {ru_weekday(local.date())}, {ru_date(local.date())}, "
            f"{local.strftime('%H:%M')}; действует до {until}."
        )
    if state.phase == BotPhase.AWAITING_CODE and state.code_deadline:
        lines.append(f"Жду SMS-код до {state.code_deadline.astimezone(tz).strftime('%H:%M')}.")
    if state.suppressed_slot and state.suppressed_until and now < state.suppressed_until:
        lines.append(
            f"Слот {state.suppressed_slot} временно не предлагается до "
            f"{state.suppressed_until.astimezone(tz).strftime('%d.%m %H:%M')}."
        )
    if state.next_poll_at and state.phase == BotPhase.WATCHING:
        if state.next_poll_at <= now:
            lines.append("Следующая проверка: вот-вот.")
        else:
            seconds = max(0, int((state.next_poll_at - now).total_seconds()))
            minutes = max(1, (seconds + 59) // 60)
            lines.append(f"Следующая проверка: примерно через {minutes} мин.")
    if state.error_count:
        lines.append(f"Подряд ошибок: {state.error_count}.")
    if state.last_error:
        lines.append(f"Последняя ошибка: {state.last_error}")
    lines.append("")
    lines.append("Желаемое окно: 16:45–17:15, приоритет — 17:00.")
    return "\n".join(lines)
