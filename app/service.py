from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Callable

from .config import Settings
from .dikidi import (
    CaptchaRequired,
    DikidiClient,
    DikidiError,
    DikidiHttpError,
    DikidiTransportError,
    SlotUnavailable,
    SmsCodeInvalid,
    sanitize_text,
)
from .domain import (
    BookingResult,
    BotPhase,
    BotState,
    DikidiContext,
    Notification,
    Reservation,
)
from .formatting import (
    offer_text,
    sms_requested_text,
    status_text,
    success_text,
)
from .scheduling import candidate_slots, compute_target_friday
from .storage import StateStorage

logger = logging.getLogger(__name__)


class BookingService:
    """Последовательный автомат записи: наблюдение → оффер → SMS → подтверждение."""

    def __init__(
        self,
        settings: Settings,
        storage: StateStorage,
        dikidi: DikidiClient,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.dikidi = dikidi
        self._now: Callable[[], datetime] = now or (
            lambda: datetime.now(settings.tzinfo)
        )
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ утилиты состояния
    def now(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            return value.replace(tzinfo=self.settings.tzinfo)
        return value

    def _context(self, state: BotState) -> DikidiContext | None:
        if not state.dikidi_session:
            return None
        return DikidiContext(
            session=state.dikidi_session,
            social_key=state.dikidi_social_key,
            recaptcha_sitekey=state.dikidi_recaptcha_sitekey,
        )

    def _store_context(self, state: BotState, context: DikidiContext) -> None:
        state.dikidi_session = context.session
        state.dikidi_social_key = context.social_key
        state.dikidi_recaptcha_sitekey = context.recaptcha_sitekey
        state.dikidi_cookies = self.dikidi.export_cookies()

    def _restore_context(self, state: BotState) -> None:
        self.dikidi.import_cookies(state.dikidi_cookies)

    @staticmethod
    def _slot_raw(slot: datetime | None) -> str | None:
        if slot is None:
            return None
        return slot.strftime("%Y-%m-%d %H:%M:%S")

    def _clear_pending(self, state: BotState) -> None:
        state.offer_id = None
        state.offer_slot = None
        state.offer_expires_at = None
        state.offer_meta = {}
        state.reservation_record_id = None
        state.dikidi_session = None
        state.dikidi_social_key = ""
        state.dikidi_recaptcha_sitekey = ""
        state.dikidi_cookies = []
        state.pending_action = None
        state.code_deadline = None
        state.code_attempts = 0
        self.dikidi.reset_cookies()

    def _save(self, state: BotState) -> None:
        self.storage.save(state)

    def _client(self, notes: list[Notification], text: str, kind: str = "info", offer_id: str | None = None) -> None:
        notes.append(Notification(chat="client", text=text, kind=kind, offer_id=offer_id))

    def _admin(self, notes: list[Notification], text: str, kind: str = "admin_alert") -> None:
        notes.append(Notification(chat="admin", text=text, kind=kind))

    def _client_and_admin(
        self,
        notes: list[Notification],
        client_text: str,
        admin_text: str | None = None,
        *,
        kind: str = "info",
    ) -> None:
        self._client(notes, client_text, kind=kind)
        if admin_text and self.settings.admin_chat_id != self.settings.client_chat_id:
            self._admin(notes, admin_text, kind="admin_alert")

    def _manual_pause_notes(self, client_text: str, admin_text: str) -> list[Notification]:
        if self.settings.admin_chat_id == self.settings.client_chat_id:
            text = client_text
            if admin_text and admin_text not in text:
                text = f"{text}\n\n{admin_text}" if text else admin_text
            return [Notification(chat="client", text=text, kind="admin_alert")]
        return [
            Notification(chat="client", text=client_text),
            Notification(chat="admin", text=admin_text, kind="admin_alert"),
        ]

    @staticmethod
    def _reservation_from_state(state: BotState) -> Reservation | None:
        if state.offer_slot is None or not state.reservation_record_id:
            return None
        return Reservation(
            record_id=state.reservation_record_id,
            master_id="",
            duration_string=str(state.offer_meta.get("duration_string") or ""),
            slot=state.offer_slot,
        )

    # ---------------------------------------------------------------- жизненный цикл
    async def initialize(self) -> list[Notification]:
        """Загружает состояние, применяет первичную дату и восстанавливает сбойный запуск."""
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            notes: list[Notification] = []
            changed = False
            if state.phase == BotPhase.CONFIRMING:
                text = (
                    "Предыдущий процесс был прерван во время подтверждения записи. "
                    "Проверьте запись в Dikidi вручную; автоматический поиск приостановлен."
                )
                self._clear_pending(state)
                state.phase = BotPhase.PAUSED
                state.pause_reason = "crash_during_confirmation"
                state.last_error = text
                state.last_error_at = now
                state.next_poll_at = None
                changed = True
                notes.append(Notification(chat="admin", text=text, kind="admin_alert"))
                logger.error("Восстановление после сбоя: %s", text)
            elif state.phase == BotPhase.INIT and state.last_appointment_date is not None:
                state.target_date = compute_target_friday(state.last_appointment_date)
                state.phase = BotPhase.WATCHING
                state.next_poll_at = now
                changed = True
                logger.info(
                    "Восстановлено наблюдение: последний визит %s, цель %s",
                    state.last_appointment_date,
                    state.target_date,
                )
            if (
                state.phase == BotPhase.INIT
                and state.last_appointment_date is None
                and self.settings.initial_last_appointment_date is not None
            ):
                state.last_appointment_date = self.settings.initial_last_appointment_date
                state.target_date = compute_target_friday(state.last_appointment_date)
                state.phase = BotPhase.WATCHING
                state.next_poll_at = now
                state.error_count = 0
                state.last_error = None
                changed = True
                logger.info(
                    "Первичная дата последнего визита из окружения: %s, цель: %s",
                    state.last_appointment_date,
                    state.target_date,
                )
            if changed:
                self._save(state)
            return notes

    async def status(self) -> str:
        async with self._lock:
            state = self.storage.load()
            return status_text(state, self.settings.tzinfo, self.now())

    async def set_last_appointment(self, raw_date: str) -> tuple[bool, str, list[Notification]]:
        try:
            last = date.fromisoformat((raw_date or "").strip())
        except ValueError:
            return False, "Неверный формат даты. Пример: /set_last 2026-12-27", []
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            if state.phase in (BotPhase.OFFER_PENDING, BotPhase.AWAITING_CODE, BotPhase.CONFIRMING):
                return (
                    False,
                    "Сейчас есть активное предложение или подтверждение. Сначала выполните /cancel.",
                    [],
                )
            target = compute_target_friday(last)
            if target < now.date():
                return (
                    False,
                    f"Для даты {last.isoformat()} расчётная пятница {target.isoformat()} уже прошла. "
                    "Укажите более свежую дату последнего визита.",
                    [],
                )
            self._clear_pending(state)
            state.last_appointment_date = last
            state.last_record_id = None
            state.target_date = target
            state.phase = BotPhase.WATCHING
            state.next_poll_at = now
            state.error_count = 0
            state.last_error = None
            state.last_error_at = None
            state.pause_reason = None
            state.suppressed_slot = None
            state.suppressed_until = None
            self._save(state)
            logger.info(
                "Администратор задал последний визит %s, цель %s", last, target
            )
            return (
                True,
                f"Последний визит: {last.isoformat()}. "
                f"Целевая дата: {target.isoformat()} (пятница). Начинаю проверять расписание.",
                [],
            )

    async def set_paused(self, paused: bool) -> tuple[bool, str, list[Notification]]:
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            notes: list[Notification] = []
            if paused:
                if state.phase in (BotPhase.OFFER_PENDING, BotPhase.AWAITING_CODE):
                    await self._release_hold(state)
                    self._clear_pending(state)
                state.phase = BotPhase.PAUSED
                state.pause_reason = "manual"
                state.next_poll_at = None
                self._save(state)
                logger.info("Поиск приостановлен пользователем")
                return True, "Поиск приостановлен. Команда /resume продолжит работу.", notes
            if state.phase != BotPhase.PAUSED:
                return True, "Поиск уже активен.", notes
            if state.last_appointment_date is None:
                return False, "Не задана дата последнего визита. Используйте /set_last ГГГГ-ММ-ДД.", notes
            target = compute_target_friday(state.last_appointment_date)
            if target < now.date():
                return (
                    False,
                    f"Целевая дата {target.isoformat()} уже прошла. Укажите новую дату последнего визита.",
                    notes,
                )
            state.phase = BotPhase.WATCHING
            state.target_date = target
            state.next_poll_at = now
            state.pause_reason = None
            state.error_count = 0
            state.last_error = None
            state.last_error_at = None
            state.suppressed_slot = None
            state.suppressed_until = None
            self._save(state)
            logger.info("Поиск возобновлён, цель %s", target)
            return True, f"Поиск возобновлён. Целевая дата: {target.isoformat()}.", notes

    async def force_poll(self) -> tuple[bool, str, list[Notification]]:
        async with self._lock:
            state = self.storage.load()
            if state.phase == BotPhase.WATCHING:
                state.next_poll_at = self.now()
                self._save(state)
                return True, "Проверю расписание в ближайшие несколько секунд.", []
            if state.phase == BotPhase.PAUSED:
                return False, "Поиск на паузе. Сначала выполните /resume.", []
            if state.phase == BotPhase.INIT:
                return False, "Не задана дата последнего визита. Используйте /set_last ГГГГ-ММ-ДД.", []
            return False, "Сейчас идёт подтверждение записи — проверка расписания недоступна.", []

    # ---------------------------------------------------------------- удержание/сброс
    async def _release_hold(self, state: BotState) -> None:
        context = self._context(state)
        if context is None:
            return
        self._restore_context(state)
        try:
            await self.dikidi.clear_reservation(context)
        except DikidiError as exc:
            logger.error("Dikidi: не удалось освободить удержание: %s", sanitize_text(exc))
        except Exception as exc:
            logger.exception("Непредвиденная ошибка при освобождении удержания: %s", type(exc).__name__)

    async def _abandon_hold_locked(
        self,
        state: BotState,
        now: datetime,
        *,
        client_text: str,
        reason: str,
        admin_text: str | None = None,
        suppress_slot: bool = False,
        next_poll_seconds: int | None = None,
        error_text: str | None = None,
    ) -> list[Notification]:
        slot_raw = self._slot_raw(state.offer_slot)
        await self._release_hold(state)
        self._clear_pending(state)
        state.phase = BotPhase.WATCHING
        state.pause_reason = None
        state.next_poll_at = now + timedelta(
            seconds=next_poll_seconds
            if next_poll_seconds is not None
            else self.settings.poll_interval_seconds
        )
        if suppress_slot and slot_raw and self.settings.slot_cooldown_minutes > 0:
            state.suppressed_slot = slot_raw
            state.suppressed_until = now + timedelta(
                minutes=self.settings.slot_cooldown_minutes
            )
        if error_text:
            state.last_error = sanitize_text(error_text)
            state.last_error_at = now
            state.error_count = max(1, state.error_count)
        self._save(state)
        logger.info("Активное удержание сброшено: %s", reason)
        notes: list[Notification] = []
        self._add_abandon_notes(notes, client_text, admin_text)
        return notes

    def _add_abandon_notes(
        self, notes: list[Notification], client_text: str, admin_text: str | None
    ) -> None:
        if self.settings.admin_chat_id == self.settings.client_chat_id:
            text = client_text
            if admin_text and admin_text not in text:
                text = f"{text}\n\n{admin_text}" if text else admin_text
            if text:
                notes.append(Notification(chat="client", text=text))
            return
        if client_text:
            self._client(notes, client_text)
        if admin_text:
            self._admin(notes, admin_text)

    async def _pause_manual_locked(
        self,
        state: BotState,
        now: datetime,
        *,
        reason: str,
        admin_text: str,
        client_text: str,
        release: bool = True,
    ) -> tuple[bool, str, list[Notification]]:
        if release:
            await self._release_hold(state)
        self._clear_pending(state)
        state.phase = BotPhase.PAUSED
        state.pause_reason = reason
        state.last_error = sanitize_text(admin_text)
        state.last_error_at = now
        state.next_poll_at = None
        self._save(state)
        logger.error("Оформление остановлено (%s): %s", reason, sanitize_text(admin_text))
        return False, admin_text, self._manual_pause_notes(client_text, admin_text)

    # ---------------------------------------------------------------- опрос Dikidi
    async def tick(self) -> list[Notification]:
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            if state.phase == BotPhase.WATCHING:
                return await self._tick_watching(state, now)
            if state.phase == BotPhase.OFFER_PENDING:
                if state.offer_expires_at is not None and now >= state.offer_expires_at:
                    logger.warning("Истекло время подтверждения слота %s", state.offer_slot)
                    notes = await self._abandon_hold_locked(
                        state,
                        now,
                        client_text=(
                            "Время на подтверждение истекло — слот освобождён. "
                            "Продолжаю следить за расписанием."
                        ),
                        reason="offer_timeout",
                        suppress_slot=True,
                    )
                    return notes
                return []
            if state.phase == BotPhase.AWAITING_CODE:
                if state.code_deadline is not None and now >= state.code_deadline:
                    logger.warning("Истекло время ввода SMS-кода для слота %s", state.offer_slot)
                    return await self._abandon_hold_locked(
                        state,
                        now,
                        client_text=(
                            "Время на ввод SMS-кода истекло — слот освобождён. "
                            "Продолжаю следить за расписанием."
                        ),
                        reason="sms_code_timeout",
                        suppress_slot=True,
                    )
                return []
            return []

    async def _tick_watching(self, state: BotState, now: datetime) -> list[Notification]:
        if state.last_appointment_date is None:
            state.phase = BotPhase.INIT
            self._save(state)
            return []
        target = state.target_date or compute_target_friday(state.last_appointment_date)
        if state.target_date != target:
            state.target_date = target
            self._save(state)
        if state.suppressed_until is not None and state.suppressed_until <= now:
            state.suppressed_slot = None
            state.suppressed_until = None
            self._save(state)
        if target < now.date():
            state.phase = BotPhase.PAUSED
            state.pause_reason = "target_in_past"
            state.last_error = (
                f"Целевая пятница {target.isoformat()} уже прошла, запись не оформлена."
            )
            state.last_error_at = now
            state.next_poll_at = None
            self._save(state)
            message = (
                f"Целевая дата {target.strftime('%d.%m.%Y')} уже прошла, а запись не оформлена. "
                "Автоматический поиск остановлен. Укажите дату последнего визита командой "
                "/set_last ГГГГ-ММ-ДД."
            )
            logger.error("Наблюдение остановлено: %s", state.last_error)
            return [Notification(chat="admin", text=message, kind="admin_alert")]
        if state.next_poll_at is not None and now < state.next_poll_at:
            return []

        try:
            snapshot = await self.dikidi.get_schedule(target)
            candidates = candidate_slots(
                snapshot.all_times,
                target,
                self.settings.tzinfo,
                self.settings.window_start,
                self.settings.window_end,
                self.settings.preferred_time,
                snapshot.duration_minutes,
                now=now,
                min_lead_minutes=self.settings.min_lead_minutes,
            )
            if (
                state.suppressed_slot
                and state.suppressed_until is not None
                and now < state.suppressed_until
            ):
                candidates = [slot for slot in candidates if slot.raw != state.suppressed_slot]

            if not candidates:
                logger.info(
                    "Dikidi: на %s подходящих слотов нет (всего у мастера: %d, окно %s–%s)",
                    target,
                    len(snapshot.all_times),
                    self.settings.window_start.strftime("%H:%M"),
                    self.settings.window_end.strftime("%H:%M"),
                )
                notes: list[Notification] = []
                if state.error_count:
                    notes.append(
                        Notification(
                            chat="admin",
                            text=(
                                "Связь с Dikidi восстановлена, расписание снова проверяется "
                                f"(до этого ошибок подряд: {state.error_count})."
                            ),
                            kind="info",
                        )
                    )
                state.error_count = 0
                state.last_error = None
                state.last_error_at = None
                state.next_poll_at = now + timedelta(seconds=self.settings.poll_interval_seconds)
                self._save(state)
                return notes

            chosen = candidates[0]
            logger.info(
                "Dikidi: найдено подходящее окно %s (кандидатов: %d)",
                chosen.start.isoformat(),
                len(candidates),
            )
            self.dikidi.reset_cookies()
            context = await self.dikidi.load_booking_context()
            reservation = await self.dikidi.reserve(context, chosen.start)
            offer_id = uuid.uuid4().hex[:12]
            state.phase = BotPhase.OFFER_PENDING
            state.offer_id = offer_id
            state.offer_slot = chosen.start
            state.offer_expires_at = now + timedelta(
                minutes=self.settings.offer_ttl_minutes
            )
            state.pending_action = None
            state.code_deadline = None
            state.code_attempts = 0
            state.offer_meta = {
                "company_name": snapshot.company_name,
                "address": snapshot.address,
                "master_name": snapshot.master_name,
                "service_name": snapshot.service_name,
                "price": snapshot.price,
                "currency": snapshot.currency,
                "duration_minutes": snapshot.duration_minutes,
                "duration_string": reservation.duration_string,
            }
            state.reservation_record_id = reservation.record_id
            self._store_context(state, context)
            state.error_count = 0
            state.last_error = None
            state.last_error_at = None
            state.next_poll_at = None
            state.pause_reason = None
            self._save(state)
            notes = []
            self._client(notes, offer_text(state, self.settings.tzinfo), kind="offer", offer_id=offer_id)
            logger.info(
                "Клиенту отправлено предложение %s: %s, record_id=%s",
                offer_id,
                chosen.start.isoformat(),
                reservation.record_id,
            )
            if self.settings.admin_chat_id != self.settings.client_chat_id:
                self._admin(
                    notes,
                    f"Найден и удержан слот {chosen.start.strftime('%d.%m.%Y %H:%M')}. "
                    "Предложение отправлено клиенту на одобрение.",
                    kind="info",
                )
            return notes
        except SlotUnavailable as exc:
            logger.warning("Dikidi: слот %s уже недоступен: %s", target, sanitize_text(exc))
            # Это штатная гонка за слотом, а не ошибка связи: скоро попробуем снова.
            state.next_poll_at = now + timedelta(
                seconds=min(self.settings.poll_interval_seconds, 60)
            )
            self._save(state)
            return []
        except DikidiError as exc:
            return self._handle_poll_error(state, now, exc)
        except Exception as exc:
            logger.exception("Непредвиденная ошибка при проверке расписания Dikidi")
            return self._handle_poll_error(
                state, now, DikidiError(f"Непредвиденная ошибка: {type(exc).__name__}")
            )

    def _handle_poll_error(
        self, state: BotState, now: datetime, exc: Exception
    ) -> list[Notification]:
        safe = sanitize_text(exc)
        state.error_count += 1
        state.last_error = safe
        state.last_error_at = now
        delay = min(
            self.settings.poll_interval_seconds * (2 ** min(state.error_count - 1, 4)),
            3600,
        )
        state.next_poll_at = now + timedelta(seconds=delay)
        self._save(state)
        logger.error(
            "Ошибка проверки расписания Dikidi (подряд %d, следующая попытка через %d с): %s",
            state.error_count,
            delay,
            safe,
        )
        notes: list[Notification] = []
        if state.error_count == 1 or state.error_count % 5 == 0:
            self._admin(
                notes,
                "Не удалось проверить расписание Dikidi "
                f"(ошибок подряд: {state.error_count}). Повторю автоматически через "
                f"{max(1, delay // 60)} мин. Причина: {safe}",
                kind="admin_alert",
            )
        return notes

    # ---------------------------------------------------------------- одобрение
    async def approve_offer(self, offer_id: str) -> tuple[bool, str, list[Notification]]:
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            if state.phase != BotPhase.OFFER_PENDING or state.offer_id != offer_id:
                logger.info("Одобрение устаревшего предложения %s (фаза %s)", offer_id, state.phase)
                return False, "Предложение уже неактуально.", []
            if state.offer_expires_at is not None and now >= state.offer_expires_at:
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text=(
                        "Срок подтверждения истёк — слот освобождён. "
                        "Продолжаю следить за расписанием."
                    ),
                    reason="approval_timeout",
                    suppress_slot=True,
                )
                return False, "Срок подтверждения истёк.", notes
            context = self._context(state)
            reservation = self._reservation_from_state(state)
            if context is None or reservation is None:
                logger.error("Нет данных удержания для оффера %s", offer_id)
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text="Данные удержания потеряны. Продолжаю поиск.",
                    reason="missing_hold_data",
                    admin_text="В состоянии отсутствуют session/reservation_record_id для оффера.",
                    suppress_slot=False,
                    error_text="Потеряны данные удержания слота",
                )
                return False, "Не удалось подтвердить удержание слота.", notes

            self._restore_context(state)
            logger.info(
                "Клиент одобрил предложение %s: %s, record_id=%s. Этап 1/4: проверка контактов",
                offer_id,
                state.offer_slot,
                reservation.record_id,
            )
            try:
                contact = await self.dikidi.check_contact(context, reservation)
                self._store_context(state, context)
                if contact.requires_prepayment:
                    return await self._pause_manual_locked(
                        state,
                        now,
                        reason="prepayment_required",
                        admin_text=(
                            "Dikidi требует предоплату "
                            f"{contact.acquiring_amount} {contact.currency}. "
                            f"Ссылка: {sanitize_text(contact.acquiring_link)}"
                        ),
                        client_text=(
                            "Для этой записи Dikidi требует предоплату. "
                            "Автоматически оплатить её я не могу; администратор уведомлён."
                        ),
                        release=True,
                    )

                if contact.sms:
                    logger.info("Этап 2/4: запрашиваю отправку SMS-кода")
                    try:
                        await self.dikidi.send_sms_code(context, reservation)
                    except CaptchaRequired as captcha_exc:
                        if not self.dikidi.can_solve_captcha:
                            return await self._pause_manual_locked(
                                state,
                                now,
                                reason="captcha_required",
                                admin_text=(
                                    "Dikidi требует reCAPTCHA перед отправкой SMS. "
                                    "Задайте TWOCAPTCHA_API_KEY в .env и выполните /resume."
                                ),
                                client_text=(
                                    "Dikidi запросил дополнительную проверку reCAPTCHA. "
                                    "Без настроенного решателя автоматическая отправка SMS "
                                    "невозможна; администратор уведомлён."
                                ),
                                release=True,
                            )
                        logger.info("Dikidi требует reCAPTCHA — решаю через 2Captcha")
                        try:
                            await self.dikidi.complete_captcha(context, captcha_exc.challenge)
                        except DikidiError as solve_exc:
                            return await self._pause_manual_locked(
                                state,
                                now,
                                reason="captcha_failed",
                                admin_text=(
                                    "Не удалось автоматически пройти reCAPTCHA Dikidi: "
                                    f"{sanitize_text(solve_exc)}. Проверьте TWOCAPTCHA_API_KEY "
                                    "и выполните /resume."
                                ),
                                client_text=(
                                    "Не удалось автоматически пройти проверку Dikidi. "
                                    "Администратор уведомлён; поиск приостановлен."
                                ),
                                release=True,
                            )
                    self._store_context(state, context)
                    state.phase = BotPhase.AWAITING_CODE
                    state.offer_expires_at = None
                    state.code_deadline = now + timedelta(
                        minutes=self.settings.sms_code_ttl_minutes
                    )
                    state.code_attempts = 0
                    state.pending_action = "sms_continue_1"
                    state.error_count = 0
                    state.last_error = None
                    state.last_error_at = None
                    self._save(state)
                    logger.info("Этап 3/4: SMS отправлено, ожидаю код от клиента")
                    notes = []
                    self._client_and_admin(
                        notes,
                        sms_requested_text(state, self.settings.tzinfo, self.settings.client_phone),
                        (
                            f"Клиент одобрил запись на {state.offer_slot.strftime('%d.%m.%Y %H:%M')}. "
                            "SMS отправлено, ждём код."
                            if self.settings.admin_chat_id != self.settings.client_chat_id
                            else None
                        ),
                    )
                    return True, "SMS отправлено, ожидаю код.", notes

                if not (contact.telegram or contact.push or contact.captcha):
                    logger.info("SMS не требуется — подтверждаю запись сразу")
                    state.phase = BotPhase.CONFIRMING
                    state.pending_action = "info_continue_1"
                    self._save(state)
                    return await self._confirm_and_finalize_locked(
                        state, context, reservation, None, "", now
                    )
                return await self._pause_manual_locked(
                    state,
                    now,
                    reason="unsupported_confirmation",
                    admin_text=(
                        "Dikidi не предлагает SMS-подтверждение, доступны только "
                        "push/telegram/другой канал. Нужна ручная проверка."
                    ),
                    client_text=(
                        "Dikidi не предлагает подтверждение по SMS для этого номера. "
                        "Администратор уведомлён; поиск приостановлен."
                    ),
                    release=True,
                )
            except DikidiError as exc:
                if exc.retryable:
                    self._store_context(state, context)
                    state.error_count += 1
                    state.last_error = sanitize_text(exc)
                    state.last_error_at = now
                    self._save(state)
                    logger.error(
                        "Временная ошибка при одобрении (удержание сохранено): %s",
                        sanitize_text(exc),
                    )
                    notes = []
                    self._client(
                        notes,
                        "Сбой связи с Dikidi при оформлении. Слот ещё удерживается — "
                        "нажмите «Одобрить» ещё раз через минуту.",
                    )
                    if self.settings.admin_chat_id != self.settings.client_chat_id:
                        self._admin(
                            notes,
                            f"Временная ошибка Dikidi при одобрении: {sanitize_text(exc)}",
                        )
                    return False, "Временная ошибка Dikidi. Попробуйте ещё раз.", notes
                logger.error("Необратимая ошибка при одобрении: %s", sanitize_text(exc))
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text=(
                        "Не удалось оформить запись по этому слоту. "
                        "Удержание снято, продолжаю поиск."
                    ),
                    reason="approval_failed",
                    admin_text=f"Ошибка Dikidi при одобрении: {sanitize_text(exc)}",
                    suppress_slot=False,
                    error_text=str(exc),
                )
                return False, sanitize_text(exc), notes
            except Exception as exc:
                logger.exception("Непредвиденная ошибка при одобрении")
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text=(
                        "Внутренняя ошибка при оформлении. Удержание снято, "
                        "продолжаю поиск; администратор уведомлён."
                    ),
                    reason="unexpected_approval_error",
                    admin_text=f"Непредвиденная ошибка при одобрении: {type(exc).__name__}",
                    suppress_slot=False,
                    error_text=f"Непредвиденная ошибка: {type(exc).__name__}",
                )
                return False, "Внутренняя ошибка.", notes

    async def decline_offer(self, offer_id: str) -> tuple[bool, str, list[Notification]]:
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            if state.phase != BotPhase.OFFER_PENDING or state.offer_id != offer_id:
                return False, "Предложение уже неактуально.", []
            if state.offer_expires_at is not None and now >= state.offer_expires_at:
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text="Срок подтверждения уже истёк — слот освобождён. Продолжаю поиск.",
                    reason="approval_timeout",
                    suppress_slot=True,
                )
                return False, "Срок подтверждения истёк.", notes
            notes = await self._abandon_hold_locked(
                state,
                now,
                client_text=(
                    "Предложение отклонено, слот освобождён. Продолжаю поиск по правилу."
                ),
                reason="declined_by_client",
                admin_text=(
                    f"Клиент отклонил слот {state.offer_slot.strftime('%d.%m.%Y %H:%M')}"
                    if state.offer_slot
                    else None
                ),
                suppress_slot=True,
            )
            return True, "Предложение отклонено.", notes

    async def cancel_active(self) -> tuple[bool, str, list[Notification]]:
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            if state.phase not in (BotPhase.OFFER_PENDING, BotPhase.AWAITING_CODE):
                return False, "Сейчас нет активного предложения или ожидания SMS-кода.", []
            notes = await self._abandon_hold_locked(
                state,
                now,
                client_text="Текущее предложение отменено, слот освобождён. Продолжаю поиск.",
                reason="cancelled_by_client",
                admin_text=(
                    f"Клиент отменил активное оформление слота {state.offer_slot.strftime('%d.%m.%Y %H:%M')}"
                    if state.offer_slot
                    else None
                ),
                suppress_slot=True,
            )
            return True, "Текущее предложение отменено.", notes

    # ---------------------------------------------------------------- SMS и финал
    async def submit_code(self, raw_code: str) -> tuple[bool, str, list[Notification]]:
        code = re.sub(r"\s+", "", raw_code or "")
        async with self._lock:
            state = self.storage.load()
            now = self.now()
            if state.phase != BotPhase.AWAITING_CODE:
                return False, "Сейчас SMS-код не требуется.", []
            if state.code_deadline is not None and now >= state.code_deadline:
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text="Время на ввод SMS-кода истекло — слот освобождён. Продолжаю поиск.",
                    reason="sms_code_timeout",
                    suppress_slot=True,
                )
                return False, "Срок действия кода истёк.", notes
            if not re.fullmatch(r"\d{4,8}", code):
                return False, "Код должен состоять из 4–8 цифр. Пришлите только цифры из SMS.", []
            context = self._context(state)
            reservation = self._reservation_from_state(state)
            if context is None or reservation is None:
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text="Данные удержания потеряны. Продолжаю поиск.",
                    reason="missing_hold_data",
                    admin_text="Потеряны session/reservation_record_id при вводе SMS-кода.",
                    error_text="Потеряны данные удержания слота",
                )
                return False, "Данные удержания потеряны.", notes
            self._restore_context(state)
            try:
                await self.dikidi.verify_sms_code(context, code)
            except SmsCodeInvalid as exc:
                state.code_attempts += 1
                remaining = max(0, self.settings.max_code_attempts - state.code_attempts)
                logger.warning(
                    "Неверный SMS-код (попытка %d/%d): %s",
                    state.code_attempts,
                    self.settings.max_code_attempts,
                    sanitize_text(exc),
                )
                if remaining <= 0:
                    notes = await self._abandon_hold_locked(
                        state,
                        now,
                        client_text=(
                            "Слишком много неверных кодов — слот освобождён, поиск приостановлен. "
                            "Проверьте номер и выполните /resume, чтобы попробовать снова."
                        ),
                        reason="too_many_code_attempts",
                        admin_text=(
                            "Превышено число попыток ввода SMS-кода "
                            f"({self.settings.max_code_attempts}). Удержание снято."
                        ),
                        suppress_slot=True,
                        error_text="Превышено число попыток ввода SMS-кода",
                    )
                    # Слишком много неверных кодов — не оставляем автоматический поиск.
                    current = self.storage.load()
                    current.phase = BotPhase.PAUSED
                    current.pause_reason = "too_many_code_attempts"
                    current.next_poll_at = None
                    self._save(current)
                    return False, "Слишком много неверных кодов.", notes
                self._store_context(state, context)
                state.last_error = f"Неверный SMS-код: {sanitize_text(exc)}"
                state.last_error_at = now
                self._save(state)
                return (
                    False,
                    f"Неверный SMS-код. Осталось попыток: {remaining}.",
                    [],
                )
            except DikidiError as exc:
                if exc.retryable:
                    self._store_context(state, context)
                    state.error_count += 1
                    state.last_error = sanitize_text(exc)
                    state.last_error_at = now
                    self._save(state)
                    logger.error("Временная ошибка проверки SMS-кода: %s", sanitize_text(exc))
                    return (
                        False,
                        "Не удалось проверить код из-за сбоя связи с Dikidi. Пришлите код ещё раз.",
                        [],
                    )
                logger.error("Ошибка проверки SMS-кода: %s", sanitize_text(exc))
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text="Не удалось подтвердить SMS-код. Удержание снято, продолжаю поиск.",
                    reason="code_verification_failed",
                    admin_text=f"Ошибка Dikidi при проверке кода: {sanitize_text(exc)}",
                    error_text=str(exc),
                )
                return False, sanitize_text(exc), notes
            except Exception as exc:
                logger.exception("Непредвиденная ошибка при проверке SMS-кода")
                notes = await self._abandon_hold_locked(
                    state,
                    now,
                    client_text=(
                        "Внутренняя ошибка при проверке кода. Удержание снято, "
                        "продолжаю поиск; администратор уведомлён."
                    ),
                    reason="unexpected_code_error",
                    admin_text=f"Непредвиденная ошибка при проверке кода: {type(exc).__name__}",
                    error_text=f"Непредвиденная ошибка: {type(exc).__name__}",
                )
                return False, "Внутренняя ошибка.", notes

            logger.info("Этап 4/4: код принят, подтверждаю запись в Dikidi")
            self._store_context(state, context)
            state.phase = BotPhase.CONFIRMING
            state.pending_action = "sms_continue_1"
            self._save(state)
            return await self._confirm_and_finalize_locked(
                state, context, reservation, None, code, now
            )

    async def _confirm_and_finalize_locked(
        self,
        state: BotState,
        context: DikidiContext,
        reservation: Reservation,
        contact,
        code: str,
        now: datetime,
    ) -> tuple[bool, str, list[Notification]]:
        action = state.pending_action or "sms_continue_1"
        try:
            result = await self.dikidi.confirm_booking(
                context,
                reservation,
                contact,
                code,
                action,
                fallback_meta=state.offer_meta,
            )
        except DikidiError as exc:
            # Если ответ потерялся из-за сети/5xx, запись могла успеть создаться.
            uncertain = isinstance(exc, DikidiTransportError) or (
                isinstance(exc, DikidiHttpError) and exc.retryable
            )
            if uncertain:
                logger.error(
                    "Ответ Dikidi на подтверждение записи потерян (%s). Проверяю final_info.",
                    sanitize_text(exc),
                )
                try:
                    final = await self.dikidi.fetch_final_info(
                        context, reservation, fallback_meta=state.offer_meta
                    )
                except DikidiError as check_exc:
                    logger.error(
                        "Не удалось проверить final_info: %s", sanitize_text(check_exc)
                    )
                    final = None
                if final is not None:
                    logger.info("Запись всё же создана: record_id=%s", final.record_id)
                    return self._finalize_success_locked(state, final, now)
                message = (
                    "Не удалось получить подтверждение записи от Dikidi, и проверка "
                    "не нашла созданную запись. Возможна неопределённость — проверьте "
                    "запись в Dikidi вручную."
                )
                self._clear_pending(state)
                state.phase = BotPhase.PAUSED
                state.pause_reason = "confirm_uncertain"
                state.last_error = message
                state.last_error_at = now
                state.next_poll_at = None
                self._save(state)
                notes = self._manual_pause_notes(
                    "Не удалось автоматически подтвердить результат записи. "
                    "Проверьте запись в Dikidi; администратор уже уведомлён.",
                    message,
                )
                return False, "Результат подтверждения неопределён.", notes
            logger.error("Ошибка подтверждения записи: %s", sanitize_text(exc))
            # Для явной ошибки API запись не создана; удержание больше не нужно.
            slot_raw = self._slot_raw(state.offer_slot)
            await self._release_hold(state)
            self._clear_pending(state)
            state.phase = BotPhase.WATCHING
            state.next_poll_at = now + timedelta(seconds=self.settings.poll_interval_seconds)
            state.last_error = sanitize_text(exc)
            state.last_error_at = now
            state.error_count = max(1, state.error_count)
            if slot_raw and self.settings.slot_cooldown_minutes > 0:
                state.suppressed_slot = slot_raw
                state.suppressed_until = now + timedelta(
                    minutes=self.settings.slot_cooldown_minutes
                )
            self._save(state)
            notes = []
            self._add_abandon_notes(
                notes,
                "Dikidi не подтвердил запись по этому слоту. Удержание снято, продолжаю поиск.",
                f"Ошибка подтверждения записи: {sanitize_text(exc)}",
            )
            return False, sanitize_text(exc), notes
        except Exception as exc:
            logger.exception("Непредвиденная ошибка при подтверждении записи")
            await self._release_hold(state)
            self._clear_pending(state)
            state.phase = BotPhase.PAUSED
            state.pause_reason = "unexpected_confirm_error"
            state.last_error = f"Непредвиденная ошибка подтверждения: {type(exc).__name__}"
            state.last_error_at = now
            state.next_poll_at = None
            self._save(state)
            notes = self._manual_pause_notes(
                "Внутренняя ошибка при подтверждении записи. Проверьте запись в Dikidi.",
                f"Непредвиденная ошибка подтверждения: {type(exc).__name__}",
            )
            return False, "Внутренняя ошибка.", notes
        return self._finalize_success_locked(state, result, now)

    def _finalize_success_locked(
        self, state: BotState, result: BookingResult, now: datetime
    ) -> tuple[bool, str, list[Notification]]:
        self._clear_pending(state)
        state.last_appointment_date = result.slot.astimezone(self.settings.tzinfo).date()
        state.last_record_id = result.record_id
        state.target_date = compute_target_friday(state.last_appointment_date)
        state.phase = BotPhase.WATCHING
        state.next_poll_at = now + timedelta(seconds=self.settings.poll_interval_seconds)
        state.error_count = 0
        state.last_error = None
        state.last_error_at = None
        state.pause_reason = None
        state.suppressed_slot = None
        state.suppressed_until = None
        self._save(state)
        logger.info(
            "Запись успешно оформлена: record_id=%s, дата=%s, следующая цель=%s",
            result.record_id,
            result.slot.isoformat(),
            state.target_date,
        )
        notes: list[Notification] = []
        text = success_text(result, self.settings.tzinfo, state.target_date)
        self._client(notes, text, kind="success")
        if self.settings.admin_chat_id != self.settings.client_chat_id:
            self._admin(
                notes,
                f"Запись создана: record_id={result.record_id}, "
                f"{result.slot.strftime('%d.%m.%Y %H:%M')}. Следующая цель: {state.target_date}.",
                kind="info",
            )
        return True, "Запись подтверждена.", notes
