from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.config import ConfigError, Settings, normalize_phone
from app.domain import BotPhase, BotState
from app.formatting import mask_phone, offer_text, status_text
from app.storage import StateStorage

MSK = ZoneInfo("Europe/Moscow")


def _env(**overrides: str) -> dict[str, str]:
    env = {
        "TELEGRAM_BOT_TOKEN": "123456789:AAExampleTokenForTestsOnly",
        "CLIENT_CHAT_ID": "123456",
        "CLIENT_FIRST_NAME": "Анна",
        "CLIENT_LAST_NAME": "Иванова",
        "CLIENT_PHONE": "+7 (999) 111-22-33",
        "LOG_DIR": "logs-test",
    }
    env.update(overrides)
    return env


def test_settings_from_env_and_defaults() -> None:
    settings = Settings.from_env(_env())
    assert settings.telegram_bot_token.startswith("123456789:")
    assert settings.admin_chat_id == settings.client_chat_id == 123456
    assert settings.client_phone == "79991112233"
    assert settings.client_full_name == "Анна Иванова"
    assert settings.window_start.strftime("%H:%M") == "16:45"
    assert settings.window_end.strftime("%H:%M") == "17:15"
    assert settings.preferred_time.strftime("%H:%M") == "17:00"
    assert settings.validate_runtime() is None
    assert settings.missing_runtime_fields() == []


def test_missing_runtime_fields_are_reported() -> None:
    settings = Settings.from_env({"CLIENT_CHAT_ID": "", "CLIENT_PHONE": ""})
    missing = settings.missing_runtime_fields()
    assert "TELEGRAM_BOT_TOKEN" in missing
    assert "CLIENT_CHAT_ID" in missing
    assert "CLIENT_PHONE" in missing
    with pytest.raises(ConfigError):
        settings.validate_runtime()


def test_bad_window_is_rejected() -> None:
    with pytest.raises(ConfigError):
        Settings.from_env(_env(DESIRED_WINDOW_START="18:00", DESIRED_WINDOW_END="17:00"))
    with pytest.raises(ConfigError):
        Settings.from_env(_env(PREFERRED_TIME="18:30"))


def test_normalize_phone_and_mask() -> None:
    assert normalize_phone("+7 (906) 009-00-91") == "79060090091"
    assert mask_phone("+79991112233") == "…2233"
    assert mask_phone("") == "указанный номер"


def test_state_roundtrip_and_storage(tmp_path) -> None:
    state = BotState(
        phase=BotPhase.OFFER_PENDING,
        last_appointment_date=date(2026, 12, 25),
        last_record_id="42",
        target_date=date(2027, 1, 8),
        offer_id="abcdef123456",
        offer_slot=datetime(2027, 1, 8, 17, 0, tzinfo=MSK),
        offer_expires_at=datetime(2027, 1, 8, 12, 10, tzinfo=MSK),
        offer_meta={"price": "1500", "currency": "RUB"},
        reservation_record_id="555",
        dikidi_session="session-1",
        dikidi_cookies=[{"name": "cookie_name", "value": "v", "domain": ".dikidi.ru", "path": "/"}],
        pending_action="sms_continue_1",
        code_deadline=datetime(2027, 1, 8, 12, 20, tzinfo=MSK),
        error_count=2,
        last_error="тестовая ошибка",
        last_error_at=datetime(2027, 1, 8, 12, 0, tzinfo=MSK),
    )
    assert BotState.from_dict(state.to_dict()).to_dict() == state.to_dict()

    storage = StateStorage(tmp_path / "data" / "bot.db")
    empty = storage.load()
    assert empty.phase == BotPhase.INIT
    storage.save(state)
    loaded = storage.load()
    assert loaded.to_dict() == state.to_dict()
    assert storage.healthcheck() is True


def test_status_and_offer_are_human_readable_and_hide_phone() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=MSK)
    state = BotState(
        phase=BotPhase.OFFER_PENDING,
        last_appointment_date=date(2026, 12, 25),
        target_date=date(2027, 1, 8),
        offer_id="abcdef123456",
        offer_slot=datetime(2027, 1, 8, 17, 0, tzinfo=MSK),
        offer_expires_at=now + timedelta(minutes=10),
        offer_meta={
            "company_name": "Салон «Пример»",
            "address": "Москва",
            "master_name": "Анна",
            "service_name": "маникюр",
            "price": "1500.00",
            "currency": "RUB",
            "duration_minutes": 60,
        },
    )
    offer = offer_text(state, MSK)
    assert "пятница" in offer
    assert "17:00–18:00" in offer
    assert "1 500 ₽" in offer
    assert "Анна" in offer
    status = status_text(state, MSK, now)
    assert "жду вашего решения" in status
    assert "8 января 2027" in status
