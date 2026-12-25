from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date, datetime, timedelta

from .config import ConfigError, Settings
from .dikidi import DikidiClient, sanitize_text
from .formatting import status_text
from .health import heartbeat_age_seconds
from .logging_setup import configure_logging
from .scheduling import candidate_slots, compute_target_friday
from .storage import StateStorage


def _setup_console() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


async def _cmd_schedule(settings: Settings, raw_date: str) -> int:
    target = date.fromisoformat(raw_date)
    async with DikidiClient(settings) as client:
        snapshot = await client.get_schedule(target)
    candidates = candidate_slots(
        snapshot.all_times,
        target,
        settings.tzinfo,
        settings.window_start,
        settings.window_end,
        settings.preferred_time,
        snapshot.duration_minutes,
        min_lead_minutes=0,
    )
    print(f"Dikidi: {snapshot.company_name}, {snapshot.address}")
    print(f"Мастер: {snapshot.master_name}; услуга: {snapshot.service_name}")
    print(f"Дата: {target.isoformat()}; всего слотов: {len(snapshot.all_times)}")
    for value in snapshot.all_times:
        print(f"  {value}")
    print(
        f"Подходящих в окне {settings.window_start.strftime('%H:%M')}–"
        f"{settings.window_end.strftime('%H:%M')}: {len(candidates)}"
    )
    for slot in candidates:
        print(f"  лучший кандидат: {slot.raw}")
    return 0


async def _cmd_doctor(settings: Settings) -> int:
    ok = True
    print("Проверка конфигурации dikidi-booking-bot")
    missing = settings.missing_runtime_fields()
    if missing:
        print("  ВНИМАНИЕ: не заполнены параметры для запуска Telegram-бота: " + ", ".join(missing))
    else:
        print("  Обязательные параметры Telegram-бота заполнены")

    try:
        storage = StateStorage(settings.db_path)
        state = storage.load()
        print(f"  SQLite доступна: {settings.db_path}")
        print(f"  Фаза: {state.phase.value}; последний визит: {state.last_appointment_date}; цель: {state.target_date}")
    except Exception as exc:
        print(f"  ОШИБКА SQLite: {sanitize_text(exc)}")
        return 2

    last = state.last_appointment_date or settings.initial_last_appointment_date
    if last is not None:
        target = compute_target_friday(last)
        print(f"  Расчётная пятница для {last.isoformat()}: {target.isoformat()}")
    else:
        base = date.today() + timedelta(days=14)
        target = base + timedelta(days=(4 - base.weekday()) % 7)
        print(
            f"  Последний визит не задан; для диагностики проверяю {target.isoformat()} "
            "(целевую дату нужно задать через /set_last)"
        )
    try:
        async with DikidiClient(settings) as client:
            snapshot = await client.get_schedule(target)
        candidates = candidate_slots(
            snapshot.all_times,
            target,
            settings.tzinfo,
            settings.window_start,
            settings.window_end,
            settings.preferred_time,
            snapshot.duration_minutes,
            min_lead_minutes=0,
        )
        print(
            f"  Dikidi отвечает: слотов {len(snapshot.all_times)}, подходящих {len(candidates)}; "
            f"мастер {snapshot.master_name or '—'}"
        )
    except Exception as exc:
        print(f"  ОШИБКА Dikidi: {sanitize_text(exc)}")
        ok = False
    return 0 if ok else 2


def _cmd_status(settings: Settings) -> int:
    storage = StateStorage(settings.db_path)
    state = storage.load()
    print(status_text(state, settings.tzinfo, datetime.now(settings.tzinfo)))
    missing = settings.missing_runtime_fields()
    if missing:
        print("Не заполнены для запуска бота: " + ", ".join(missing))
    return 0


def _cmd_health(settings: Settings) -> int:
    age = heartbeat_age_seconds(settings.heartbeat_path)
    if age is None:
        print("heartbeat отсутствует")
        return 1
    if age > settings.heartbeat_max_age_seconds:
        print(f"heartbeat устарел: {age:.0f} с")
        return 1
    print(f"healthy, heartbeat {age:.0f} с назад")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Диагностика dikidi-booking-bot")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="проверить конфигурацию, SQLite и доступ к Dikidi")
    sched = sub.add_parser("schedule", help="показать расписание Dikidi (только чтение)")
    sched.add_argument("--date", required=True, help="дата в формате ГГГГ-ММ-ДД")
    sub.add_parser("status", help="показать сохранённое состояние")
    sub.add_parser("health", help="проверить heartbeat контейнера")
    return parser


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    args = build_parser().parse_args(argv)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    configure_logging(settings.log_level, settings.log_dir)
    try:
        if args.command == "doctor":
            return asyncio.run(_cmd_doctor(settings))
        if args.command == "schedule":
            return asyncio.run(_cmd_schedule(settings, args.date))
        if args.command == "status":
            return _cmd_status(settings)
        if args.command == "health":
            return _cmd_health(settings)
    except Exception as exc:
        print(f"Ошибка: {sanitize_text(exc)}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
