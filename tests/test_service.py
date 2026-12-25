from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.captcha import CaptchaChallenge
from app.config import Settings
from app.dikidi import (
    CaptchaRequired,
    CaptchaSolvingError,
    DikidiTransportError,
    SlotUnavailable,
    SmsCodeInvalid,
)
from app.domain import (
    BookingResult,
    BotPhase,
    ContactCheck,
    DikidiContext,
    Reservation,
    ScheduleSnapshot,
)
from app.scheduling import compute_target_friday
from app.service import BookingService
from app.storage import StateStorage

MSK = ZoneInfo("Europe/Moscow")


class Clock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs) -> None:
        self.value = self.value + timedelta(**kwargs)


class FakeDikidi:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.calls: list[tuple] = []
        self.cookies: list[dict] = []
        self.can_solve_captcha = False
        self.times: list[str] | None = None
        self.schedule_exception: Exception | None = None
        self.reserve_exception: Exception | None = None
        self.check_exception: Exception | None = None
        self.send_exception: Exception | None = None
        self.complete_exception: Exception | None = None
        self.verify_exception: Exception | None = None
        self.confirm_exception: Exception | None = None
        self.captcha_required = False
        self.complete_captcha_called = False
        self.valid_code = "1234"
        self.next_record_id = "777"
        self.final_result: BookingResult | None = None
        self.contact = ContactCheck(
            sms=True,
            telegram=False,
            push=False,
            captcha=False,
            acquiring_amount="0",
            acquiring_link="",
            acquiring_type=[],
            total_cost="1500",
            currency="RUB",
        )
        self.reservation_counter = 0
        self.last_offer_slot: datetime | None = None

    async def get_schedule(self, target: date) -> ScheduleSnapshot:
        self.calls.append(("get_schedule", target))
        if self.schedule_exception:
            raise self.schedule_exception
        times = self.times
        if times is None:
            times = [
                f"{target.isoformat()} 16:30:00",
                f"{target.isoformat()} 16:45:00",
                f"{target.isoformat()} 17:00:00",
                f"{target.isoformat()} 17:15:00",
                f"{target.isoformat()} 17:30:00",
            ]
        return ScheduleSnapshot(
            target_date=target,
            all_times=list(times),
            company_name="Салон «Пример»",
            address="Москва, ул. Примерная, 1",
            master_name="Анна",
            service_name="маникюр",
            price="1500.00",
            currency="RUB",
            duration_minutes=60,
        )

    def reset_cookies(self) -> None:
        self.cookies = []

    def export_cookies(self) -> list[dict]:
        return list(self.cookies)

    def import_cookies(self, cookies: list[dict]) -> None:
        self.cookies = list(cookies)

    async def load_booking_context(self) -> DikidiContext:
        self.calls.append(("load_booking_context",))
        self.cookies = [
            {"name": "cookie_name", "value": "abc~sess", "domain": ".dikidi.ru", "path": "/"}
        ]
        return DikidiContext("sess", "", "sitekey")

    async def reserve(self, context: DikidiContext, slot: datetime) -> Reservation:
        self.calls.append(("reserve", slot))
        if self.reserve_exception:
            raise self.reserve_exception
        self.reservation_counter += 1
        self.last_offer_slot = slot
        return Reservation(
            record_id=f"res-{self.reservation_counter}",
            master_id="1001",
            duration_string="1 час",
            slot=slot,
        )

    async def clear_reservation(self, context: DikidiContext) -> None:
        self.calls.append(("clear_reservation", context.session))

    async def check_contact(self, context: DikidiContext, reservation: Reservation) -> ContactCheck:
        self.calls.append(("check_contact", reservation.record_id))
        if self.check_exception:
            raise self.check_exception
        return self.contact

    async def send_sms_code(self, context: DikidiContext, reservation: Reservation) -> None:
        self.calls.append(("send_sms_code", reservation.record_id))
        if self.send_exception:
            raise self.send_exception
        if self.captcha_required:
            raise CaptchaRequired(
                CaptchaChallenge(
                    action_url="https://sms.dikidi.ru/recaptcha",
                    hidden_fields={"token": "", "pow": ""},
                    pow_source="a:b:c:1:2",
                    sitekey="sitekey",
                )
            )

    async def complete_captcha(self, context: DikidiContext, challenge: CaptchaChallenge) -> None:
        self.calls.append(("complete_captcha",))
        self.complete_captcha_called = True
        if self.complete_exception:
            raise self.complete_exception

    async def verify_sms_code(self, context: DikidiContext, code: str) -> None:
        self.calls.append(("verify_sms_code", code))
        if self.verify_exception:
            raise self.verify_exception
        if code != self.valid_code:
            raise SmsCodeInvalid("Неверный код", operation="check_code")

    async def confirm_booking(
        self,
        context: DikidiContext,
        reservation: Reservation,
        contact: ContactCheck | None,
        code: str,
        action: str,
        *,
        fallback_meta=None,
    ) -> BookingResult:
        self.calls.append(("confirm_booking", reservation.record_id, code, action))
        if self.confirm_exception:
            raise self.confirm_exception
        return BookingResult(
            record_id=self.next_record_id,
            slot=reservation.slot,
            company_name="Салон «Пример»",
            master_name="Анна",
            service_name="маникюр",
            cost="1500",
            currency="RUB",
            address="Москва, ул. Примерная, 1",
        )

    async def fetch_final_info(self, context, reservation, *, fallback_meta=None):
        self.calls.append(("fetch_final_info", reservation.record_id))
        return self.final_result


def make_service(tmp_path, *, initial_last: date | None = date(2026, 12, 25)):
    settings = Settings(
        client_chat_id=100,
        admin_chat_id=100,
        client_first_name="Анна",
        client_last_name="Иванова",
        client_phone="79991112233",
        dikidi_reference_record_id="9000000001",
        initial_last_appointment_date=initial_last,
        db_path=tmp_path / "data" / "bot.db",
        log_dir=tmp_path / "logs",
        heartbeat_path=tmp_path / "data" / "heartbeat",
        poll_interval_seconds=300,
        offer_ttl_minutes=10,
        sms_code_ttl_minutes=8,
        slot_cooldown_minutes=60,
        http_retry_backoff_seconds=0.001,
    )
    storage = StateStorage(settings.db_path)
    fake = FakeDikidi(settings)
    clock = Clock(datetime(2026, 12, 23, 12, 0, tzinfo=MSK))
    service = BookingService(settings, storage, fake, now=clock)
    return service, fake, clock, storage, settings


async def test_full_cycle_from_initial_date_to_sms_and_new_target(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    assert await service.initialize() == []
    state = storage.load()
    assert state.phase == BotPhase.WATCHING
    assert state.last_appointment_date == date(2026, 12, 25)
    assert state.target_date == date(2027, 1, 15)

    notes = await service.tick()
    state = storage.load()
    assert state.phase == BotPhase.OFFER_PENDING
    assert state.offer_id
    assert state.offer_slot == datetime(2027, 1, 15, 17, 0, tzinfo=MSK)
    assert state.reservation_record_id == "res-1"
    assert len(notes) == 1 and notes[0].kind == "offer" and notes[0].chat == "client"
    assert "17:00–18:00" in notes[0].text and "подтвердите" in notes[0].text.lower()
    offer_id = state.offer_id

    clock.advance(minutes=1)
    ok, message, notes = await service.approve_offer(offer_id)
    assert ok is True
    state = storage.load()
    assert state.phase == BotPhase.AWAITING_CODE
    assert state.code_deadline == clock.value + timedelta(minutes=8)
    assert state.offer_expires_at is None
    assert notes and "SMS" in notes[0].text
    assert any(call[0] == "check_contact" for call in fake.calls)
    assert any(call[0] == "send_sms_code" for call in fake.calls)

    wrong_ok, wrong_text, wrong_notes = await service.submit_code("0000")
    assert wrong_ok is False
    assert "Неверный SMS-код" in wrong_text and "Осталось попыток: 4" in wrong_text
    assert wrong_notes == []
    assert storage.load().code_attempts == 1

    ok, message, notes = await service.submit_code("1234")
    assert ok is True and "подтверждена" in message.lower()
    state = storage.load()
    assert state.phase == BotPhase.WATCHING
    assert state.last_appointment_date == date(2027, 1, 15)
    assert state.last_record_id == "777"
    assert state.target_date == compute_target_friday(date(2027, 1, 15)) == date(2027, 2, 5)
    assert state.offer_id is None and state.reservation_record_id is None
    assert notes and notes[0].kind == "success" and "777" in notes[0].text
    assert any(call[0] == "confirm_booking" and call[2] == "1234" for call in fake.calls)
    assert storage.save(state) is None


async def test_decline_releases_hold_and_temporarily_suppresses_slot(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    notes = await service.tick()
    offer_id = storage.load().offer_id
    assert offer_id and notes[0].kind == "offer"

    ok, message, notes = await service.decline_offer(offer_id)
    assert ok is True
    state = storage.load()
    assert state.phase == BotPhase.WATCHING
    assert state.offer_id is None
    assert state.suppressed_slot == "2027-01-15 17:00:00"
    assert any(call[0] == "clear_reservation" for call in fake.calls)
    assert any("отклонено" in note.text.lower() for note in notes)

    clock.advance(minutes=5, seconds=1)  # проходит интервал опроса, но не cooldown
    notes = await service.tick()
    state = storage.load()
    assert state.offer_id and state.offer_id != offer_id
    assert state.offer_slot == datetime(2027, 1, 15, 16, 45, tzinfo=MSK)


async def test_offer_timeout_clears_reservation_and_does_not_spam(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    fake.times = ["2027-01-15 17:00:00"]
    await service.initialize()
    notes = await service.tick()
    assert notes and notes[0].kind == "offer"
    offer_id = storage.load().offer_id
    assert offer_id
    clock.advance(minutes=11)
    notes = await service.tick()
    state = storage.load()
    assert state.phase == BotPhase.WATCHING
    assert state.offer_id is None
    assert state.offer_slot is None
    assert state.suppressed_slot == "2027-01-15 17:00:00"
    assert any(call[0] == "clear_reservation" for call in fake.calls)
    assert any("истекло" in note.text for note in notes)
    # Тот же слот не предлагается сразу после таймаута.
    clock.advance(minutes=5, seconds=1)
    assert await service.tick() == []
    assert storage.load().phase == BotPhase.WATCHING


async def test_stale_offer_buttons_do_not_change_state(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    await service.tick()
    state = storage.load()
    old_offer = state.offer_id
    clock.advance(minutes=11)
    await service.tick()
    calls_before = len(fake.calls)
    ok, text, notes = await service.approve_offer(old_offer)
    assert ok is False and "неактуально" in text and notes == []
    assert len(fake.calls) == calls_before


async def test_captcha_without_solver_pauses_and_releases_slot(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    await service.tick()
    offer_id = storage.load().offer_id
    fake.captcha_required = True
    fake.can_solve_captcha = False

    ok, text, notes = await service.approve_offer(offer_id)
    assert ok is False
    state = storage.load()
    assert state.phase == BotPhase.PAUSED
    assert state.pause_reason == "captcha_required"
    assert "TWOCAPTCHA_API_KEY" in (state.last_error or "")
    assert any(call[0] == "clear_reservation" for call in fake.calls)
    assert any(note.kind == "admin_alert" for note in notes)


async def test_captcha_with_solver_continues_to_sms(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    fake.can_solve_captcha = True
    fake.captcha_required = True
    await service.initialize()
    await service.tick()
    ok, message, notes = await service.approve_offer(storage.load().offer_id)
    assert ok is True
    assert fake.complete_captcha_called is True
    assert storage.load().phase == BotPhase.AWAITING_CODE


async def test_captcha_solver_failure_pauses_with_reason(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    fake.can_solve_captcha = True
    fake.captcha_required = True
    fake.complete_exception = CaptchaSolvingError("нет баланса", operation="captcha")
    await service.initialize()
    await service.tick()
    ok, text, notes = await service.approve_offer(storage.load().offer_id)
    assert ok is False
    state = storage.load()
    assert state.phase == BotPhase.PAUSED
    assert state.pause_reason == "captcha_failed"
    assert any(call[0] == "clear_reservation" for call in fake.calls)


async def test_prepayment_pauses_instead_of_booking(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    fake.contact = replace(
        fake.contact,
        acquiring_amount="500",
        acquiring_link="https://pay.example/abc",
        acquiring_type=[{"name": "prepay"}],
    )
    await service.initialize()
    await service.tick()
    ok, text, notes = await service.approve_offer(storage.load().offer_id)
    assert ok is False
    state = storage.load()
    assert state.phase == BotPhase.PAUSED
    assert state.pause_reason == "prepayment_required"
    assert "предоплат" in text.lower()
    assert any(call[0] == "clear_reservation" for call in fake.calls)


async def test_retryable_error_keeps_offer_for_second_attempt(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    await service.tick()
    offer_id = storage.load().offer_id
    fake.send_exception = DikidiTransportError("timeout", operation="send_code")
    ok, text, notes = await service.approve_offer(offer_id)
    assert ok is False
    state = storage.load()
    assert state.phase == BotPhase.OFFER_PENDING
    assert state.offer_id == offer_id
    assert not any(call[0] == "clear_reservation" for call in fake.calls)
    assert notes and "Сбой связи" in notes[0].text

    fake.send_exception = None
    ok, text, notes = await service.approve_offer(offer_id)
    assert ok is True
    assert storage.load().phase == BotPhase.AWAITING_CODE


async def test_too_many_invalid_codes_pauses_after_releasing_hold(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    settings.max_code_attempts = 2
    await service.initialize()
    await service.tick()
    await service.approve_offer(storage.load().offer_id)
    await service.submit_code("0000")
    ok, text, notes = await service.submit_code("0000")
    assert ok is False
    state = storage.load()
    assert state.phase == BotPhase.PAUSED
    assert state.pause_reason == "too_many_code_attempts"
    assert any(call[0] == "clear_reservation" for call in fake.calls)
    assert any("Слишком много" in note.text for note in notes)


async def test_poll_error_backoff_then_recovery_notification(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    fake.schedule_exception = DikidiTransportError("boom", operation="get_datetimes")
    notes = await service.tick()
    state = storage.load()
    assert state.phase == BotPhase.WATCHING
    assert state.error_count == 1
    assert "boom" in (state.last_error or "")
    assert state.next_poll_at == clock.value + timedelta(minutes=5)
    assert notes and notes[0].kind == "admin_alert"
    calls = len(fake.calls)
    clock.advance(seconds=100)
    assert await service.tick() == []
    assert len(fake.calls) == calls

    fake.schedule_exception = None
    fake.times = []  # успешный ответ без подходящих слотов
    clock.advance(minutes=4, seconds=1)
    notes = await service.tick()
    state = storage.load()
    assert state.error_count == 0
    assert state.last_error is None
    assert any("Связь с Dikidi восстановлена" in note.text for note in notes)
    assert len(fake.calls) == calls + 1


async def test_lost_slot_during_reservation_is_not_an_error(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    fake.reserve_exception = SlotUnavailable("Слот уже занят")
    await service.initialize()
    notes = await service.tick()
    state = storage.load()
    assert notes == []
    assert state.phase == BotPhase.WATCHING
    assert state.error_count == 0
    assert state.next_poll_at == clock.value + timedelta(seconds=60)


async def test_target_in_past_pauses_with_admin_alert(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    clock.value = datetime(2027, 1, 16, 12, 0, tzinfo=MSK)
    await service.initialize()
    notes = await service.tick()
    state = storage.load()
    assert state.phase == BotPhase.PAUSED
    assert state.pause_reason == "target_in_past"
    assert notes and notes[0].kind == "admin_alert"
    assert "прошла" in notes[0].text


async def test_set_last_pause_resume_and_resume_after_cancel(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path, initial_last=None)
    await service.initialize()
    assert storage.load().phase == BotPhase.INIT
    assert await service.tick() == []
    assert storage.load().phase == BotPhase.INIT

    ok, text, _ = await service.set_last_appointment("2027-01-01")
    assert ok is True
    state = storage.load()
    assert state.last_appointment_date == date(2027, 1, 1)
    assert state.target_date == date(2027, 1, 22)
    assert state.phase == BotPhase.WATCHING

    await service.tick()  # создаёт удержание
    assert storage.load().phase == BotPhase.OFFER_PENDING
    ok, text, _ = await service.set_last_appointment("2027-01-08")
    assert ok is False and "активное" in text
    ok, text, _ = await service.cancel_active()
    assert ok is True and storage.load().phase == BotPhase.WATCHING
    assert any(call[0] == "clear_reservation" for call in fake.calls)

    ok, text, _ = await service.set_paused(True)
    assert ok is True and storage.load().phase == BotPhase.PAUSED
    ok, text, _ = await service.set_paused(False)
    assert ok is True and storage.load().phase == BotPhase.WATCHING
    ok, text, _ = await service.force_poll()
    assert ok is True and storage.load().next_poll_at == clock.value
    ok, text, _ = await service.set_last_appointment("2020-01-01")
    assert ok is False and "прошла" in text


async def test_offer_survives_service_restart_and_can_be_approved(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    await service.tick()
    offer_id = storage.load().offer_id
    assert offer_id

    fake2 = FakeDikidi(settings)
    service2 = BookingService(settings, storage, fake2, now=clock)
    await service2.initialize()
    ok, text, notes = await service2.approve_offer(offer_id)
    assert ok is True
    assert storage.load().phase == BotPhase.AWAITING_CODE
    assert any(call[0] == "check_contact" for call in fake2.calls)


async def test_uncertain_confirm_checks_final_info_and_can_recover(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    await service.tick()
    await service.approve_offer(storage.load().offer_id)
    slot = storage.load().offer_slot
    fake.confirm_exception = DikidiTransportError(
        "ответ потерян", operation="record"
    )
    fake.final_result = BookingResult(
        record_id="888",
        slot=slot,
        company_name="Салон «Пример»",
        master_name="Анна",
        service_name="маникюр",
        cost="1500",
        currency="RUB",
    )
    ok, text, notes = await service.submit_code("1234")
    assert ok is True
    assert storage.load().last_record_id == "888"
    assert storage.load().phase == BotPhase.WATCHING
    assert any(call[0] == "fetch_final_info" for call in fake.calls)


async def test_uncertain_confirm_without_final_info_pauses(tmp_path) -> None:
    service, fake, clock, storage, settings = make_service(tmp_path)
    await service.initialize()
    await service.tick()
    await service.approve_offer(storage.load().offer_id)
    fake.confirm_exception = DikidiTransportError("ответ потерян", operation="record")
    fake.final_result = None
    ok, text, notes = await service.submit_code("1234")
    assert ok is False
    state = storage.load()
    assert state.phase == BotPhase.PAUSED
    assert state.pause_reason == "confirm_uncertain"
    assert any(note.kind == "admin_alert" for note in notes)
