from __future__ import annotations

import asyncio
import logging
import sys

from .bot import (
    create_bot,
    create_dispatcher,
    deliver_notifications,
    scheduler_loop,
    set_bot_commands,
)
from .config import ConfigError, Settings
from .dikidi import DikidiClient
from .logging_setup import configure_logging
from .service import BookingService
from .storage import StateStorage

logger = logging.getLogger(__name__)


async def run_bot(settings: Settings) -> None:
    storage = StateStorage(settings.db_path)
    dikidi = DikidiClient(settings)
    service = BookingService(settings, storage, dikidi)
    bot = create_bot(settings)
    dispatcher = create_dispatcher(service, settings)
    stop_event = asyncio.Event()
    scheduler_task: asyncio.Task | None = None
    try:
        startup_notes = await service.initialize()
        if startup_notes:
            await deliver_notifications(bot, startup_notes, settings)
        await set_bot_commands(bot)
        scheduler_task = asyncio.create_task(
            scheduler_loop(service, bot, settings, stop_event),
            name="dikidi-scheduler",
        )
        logger.info("Бот запущен, начинаю long polling Telegram через настроенный прокси")
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    finally:
        stop_event.set()
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Ошибка при остановке планировщика")
        try:
            await bot.session.close()
        except Exception:
            logger.warning("Не удалось штатно закрыть сессию Telegram")
        await dikidi.aclose()
        logger.info("Бот остановлен")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 78
    configure_logging(settings.log_level, settings.log_dir)
    try:
        settings.validate_runtime()
    except ConfigError as exc:
        logger.error("Запуск невозможен: %s", exc)
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 78
    logger.info("Запуск dikidi-booking-bot, часовой пояс %s", settings.timezone)
    try:
        asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        logger.info("Остановка по сигналу")
        return 0
    except Exception:
        logger.exception("Аварийное завершение работы бота")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
