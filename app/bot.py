from __future__ import annotations

import asyncio
import logging
import re

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .config import Settings
from .domain import Notification
from .formatting import help_text, start_text
from .health import write_heartbeat
from .service import BookingService

logger = logging.getLogger(__name__)

_CALLBACK_RE = re.compile(r"^v1:(approve|decline):([0-9a-f]{6,32})$")


def parse_callback_data(data: str | None) -> tuple[str, str] | None:
    if not data:
        return None
    match = _CALLBACK_RE.match(data)
    if not match:
        return None
    return match.group(1), match.group(2)


def offer_keyboard(offer_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Одобрить запись", callback_data=f"v1:approve:{offer_id}"
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить", callback_data=f"v1:decline:{offer_id}"
                ),
            ]
        ]
    )


def create_bot(settings: Settings) -> Bot:
    session = AiohttpSession(proxy=settings.telegram_proxy)
    return Bot(token=settings.telegram_bot_token, session=session)


async def deliver_notifications(
    bot: Bot, notifications: list[Notification], settings: Settings
) -> None:
    for notification in notifications:
        chat_id = (
            settings.admin_chat_id
            if notification.chat == "admin"
            else settings.client_chat_id
        )
        if chat_id is None:
            logger.error("Не задан chat_id для уведомления (%s)", notification.chat)
            continue
        markup = None
        if notification.kind == "offer" and notification.offer_id:
            markup = offer_keyboard(notification.offer_id)
        try:
            await bot.send_message(chat_id, notification.text, reply_markup=markup)
            logger.info(
                "Уведомление отправлено: chat=%s kind=%s len=%d",
                notification.chat,
                notification.kind,
                len(notification.text),
            )
        except Exception as exc:
            logger.error(
                "Не удалось отправить уведомление chat=%s kind=%s: %s",
                notification.chat,
                notification.kind,
                type(exc).__name__,
            )


def create_dispatcher(service: BookingService, settings: Settings) -> Dispatcher:
    router = Router(name="dikidi_booking")
    allowed_chats = {
        chat_id
        for chat_id in (settings.client_chat_id, settings.admin_chat_id)
        if chat_id is not None
    }

    def is_allowed(message: Message) -> bool:
        return message.chat.id in allowed_chats

    async def send_result(
        message: Message,
        result: tuple[bool, str, list[Notification]],
        bot: Bot,
    ) -> None:
        ok, text, notes = result
        if notes:
            await deliver_notifications(bot, notes, settings)
        if text and (not ok or not notes):
            await message.answer(text)

    @router.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        if not is_allowed(message):
            return
        await message.answer(start_text())
        await message.answer(await service.status())

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        if not is_allowed(message):
            return
        await message.answer(help_text())

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not is_allowed(message):
            return
        await message.answer(await service.status())

    @router.message(Command("set_last"))
    async def cmd_set_last(message: Message, command: CommandObject, bot: Bot) -> None:
        if not is_allowed(message):
            return
        if message.chat.id != settings.admin_chat_id:
            await message.answer("Команда /set_last доступна только администратору.")
            return
        ok, text, notes = await service.set_last_appointment((command.args or "").strip())
        await message.answer(text)
        if notes:
            await deliver_notifications(bot, notes, settings)

    @router.message(Command("pause"))
    async def cmd_pause(message: Message, bot: Bot) -> None:
        if not is_allowed(message):
            return
        await send_result(message, await service.set_paused(True), bot)

    @router.message(Command("resume", "retry"))
    async def cmd_resume(message: Message, bot: Bot) -> None:
        if not is_allowed(message):
            return
        await send_result(message, await service.set_paused(False), bot)

    @router.message(Command("poll", "check"))
    async def cmd_poll(message: Message, bot: Bot) -> None:
        if not is_allowed(message):
            return
        await send_result(message, await service.force_poll(), bot)

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, bot: Bot) -> None:
        if not is_allowed(message):
            return
        await send_result(message, await service.cancel_active(), bot)

    @router.callback_query(F.data.startswith("v1:"))
    async def on_callback(callback: CallbackQuery, bot: Bot) -> None:
        parsed = parse_callback_data(callback.data)
        if parsed is None or callback.message is None:
            await callback.answer("Некорректная кнопка.", show_alert=True)
            return
        # Одобряет и отклоняет только клиент в своём личном чате.
        if callback.message.chat.id != settings.client_chat_id:
            await callback.answer("Эта кнопка доступна только клиенту.", show_alert=True)
            return
        action, offer_id = parsed
        if action == "approve":
            await callback.answer("Принято, оформляю запись…")
        else:
            await callback.answer("Отклоняю предложение…")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        except Exception as exc:
            logger.warning("Не удалось убрать клавиатуру оффера: %s", type(exc).__name__)
        try:
            if action == "approve":
                result = await service.approve_offer(offer_id)
            else:
                result = await service.decline_offer(offer_id)
        except Exception:
            logger.exception("Необработанная ошибка в обработчике кнопки записи")
            await callback.message.answer(
                "Внутренняя ошибка при обработке кнопки. Подробности записаны в журнал."
            )
            return
        ok, text, notes = result
        if notes:
            await deliver_notifications(bot, notes, settings)
        elif text and not ok:
            await callback.message.answer(text)

    @router.message(F.text & ~F.text.startswith("/"))
    async def on_text(message: Message, bot: Bot) -> None:
        if not is_allowed(message):
            return
        if message.chat.id != settings.client_chat_id:
            await message.answer("SMS-код вводит клиент в своём чате.")
            return
        ok, text, notes = await service.submit_code(message.text or "")
        if notes:
            await deliver_notifications(bot, notes, settings)
        if text:
            if ok and notes:
                return
            if text == "Сейчас SMS-код не требуется.":
                await message.answer("Не понял сообщение. Доступные команды: /status, /help.")
            elif not ok:
                await message.answer(text)

    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher


async def set_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="status", description="Состояние автоматической записи"),
            BotCommand(command="help", description="Правила и список команд"),
            BotCommand(command="cancel", description="Отменить текущее предложение"),
            BotCommand(command="pause", description="Приостановить поиск"),
            BotCommand(command="resume", description="Возобновить поиск"),
            BotCommand(command="poll", description="Проверить расписание сейчас"),
            BotCommand(command="set_last", description="Задать дату последнего визита (админ)"),
        ]
    )


async def scheduler_loop(
    service: BookingService,
    bot: Bot,
    settings: Settings,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        try:
            write_heartbeat(settings.heartbeat_path)
            notes = await service.tick()
            if notes:
                await deliver_notifications(bot, notes, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Непредвиденная ошибка в фоновом планировщике")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.scheduler_tick_seconds)
        except asyncio.TimeoutError:
            continue
