from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


class ConfigError(ValueError):
    """Ошибка в конфигурации приложения."""


def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    if value is None:
        return default
    return str(value).strip()


def _parse_int(env: Mapping[str, str], name: str, default: int, *, minimum: int = 0) -> int:
    raw = _env(env, name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}: ожидалось целое число, получено {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name}: значение должно быть не меньше {minimum}")
    return value


def _parse_float(
    env: Mapping[str, str], name: str, default: float, *, minimum: float = 0.0
) -> float:
    raw = _env(env, name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}: ожидалось число, получено {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name}: значение должно быть не меньше {minimum}")
    return value


def _parse_time(env: Mapping[str, str], name: str, default: time) -> time:
    raw = _env(env, name)
    if not raw:
        return default
    try:
        return time.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}: ожидалось время ЧЧ:ММ, получено {raw!r}") from exc


def _parse_date(value: str) -> date | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ConfigError(
            "INITIAL_LAST_APPOINTMENT_DATE: ожидалась дата ГГГГ-ММ-ДД"
        ) from exc


def normalize_phone(value: str) -> str:
    """Оставляет только цифры: Dikidi принимает телефон без + и разделителей."""
    return re.sub(r"\D", "", value or "")


@dataclass(slots=True)
class Settings:
    # Telegram
    telegram_bot_token: str = ""
    telegram_proxy: str | None = None
    client_chat_id: int | None = None
    admin_chat_id: int | None = None

    # Клиент
    client_first_name: str = ""
    client_last_name: str = ""
    client_phone: str = ""

    # Dikidi
    dikidi_base_url: str = "https://dikidi.ru"
    dikidi_company_id: str = "100000"
    dikidi_master_id: str = "1001"
    dikidi_service_id: str = "200001"
    dikidi_reference_record_id: str = ""
    initial_last_appointment_date: date | None = None

    # Правило расписания
    timezone: str = "Europe/Moscow"
    window_start: time = time(16, 45)
    window_end: time = time(17, 15)
    preferred_time: time = time(17, 0)
    poll_interval_seconds: int = 300
    scheduler_tick_seconds: float = 5.0
    offer_ttl_minutes: int = 10
    sms_code_ttl_minutes: int = 8
    max_code_attempts: int = 5
    slot_cooldown_minutes: int = 60
    min_lead_minutes: int = 15

    # HTTP
    http_timeout_seconds: float = 20.0
    http_retries: int = 2
    http_retry_backoff_seconds: float = 1.0
    sms_status_poll_attempts: int = 10
    sms_status_poll_interval_seconds: float = 3.0

    # Опциональное решение reCAPTCHA (2Captcha-совместимый API)
    twocaptcha_api_key: str = ""
    twocaptcha_base_url: str = "https://2captcha.com"
    twocaptcha_poll_interval_seconds: float = 5.0
    twocaptcha_timeout_seconds: int = 180

    # Инфраструктура
    db_path: Path = Path("data/bot.db")
    log_dir: Path = Path("logs")
    heartbeat_path: Path = Path("data/heartbeat")
    heartbeat_max_age_seconds: int = 120
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        if environ is None:
            load_dotenv()
            environ = os.environ
        env = environ
        client_chat = _env(env, "CLIENT_CHAT_ID")
        admin_chat = _env(env, "ADMIN_CHAT_ID")
        if not admin_chat:
            admin_chat = client_chat
        base_url = _env(env, "DIKIDI_BASE_URL", "https://dikidi.ru").rstrip("/")
        settings = cls(
            telegram_bot_token=_env(env, "TELEGRAM_BOT_TOKEN"),
            telegram_proxy=_env(env, "TELEGRAM_PROXY") or None,
            client_chat_id=int(client_chat) if client_chat else None,
            admin_chat_id=int(admin_chat) if admin_chat else None,
            client_first_name=_env(env, "CLIENT_FIRST_NAME"),
            client_last_name=_env(env, "CLIENT_LAST_NAME"),
            client_phone=normalize_phone(_env(env, "CLIENT_PHONE")),
            dikidi_base_url=base_url,
            dikidi_company_id=_env(env, "DIKIDI_COMPANY_ID", "100000"),
            dikidi_master_id=_env(env, "DIKIDI_MASTER_ID", "1001"),
            dikidi_service_id=_env(env, "DIKIDI_SERVICE_ID", "200001"),
            dikidi_reference_record_id=_env(env, "DIKIDI_REFERENCE_RECORD_ID", ""),
            initial_last_appointment_date=_parse_date(
                _env(env, "INITIAL_LAST_APPOINTMENT_DATE")
            ),
            timezone=_env(env, "TIMEZONE", "Europe/Moscow"),
            window_start=_parse_time(env, "DESIRED_WINDOW_START", time(16, 45)),
            window_end=_parse_time(env, "DESIRED_WINDOW_END", time(17, 15)),
            preferred_time=_parse_time(env, "PREFERRED_TIME", time(17, 0)),
            poll_interval_seconds=_parse_int(env, "POLL_INTERVAL_SECONDS", 300, minimum=10),
            scheduler_tick_seconds=_parse_float(env, "SCHEDULER_TICK_SECONDS", 5.0, minimum=1.0),
            offer_ttl_minutes=_parse_int(env, "OFFER_TTL_MINUTES", 10, minimum=1),
            sms_code_ttl_minutes=_parse_int(env, "SMS_CODE_TTL_MINUTES", 8, minimum=1),
            max_code_attempts=_parse_int(env, "MAX_CODE_ATTEMPTS", 5, minimum=1),
            slot_cooldown_minutes=_parse_int(env, "SLOT_COOLDOWN_MINUTES", 60, minimum=0),
            min_lead_minutes=_parse_int(env, "MIN_LEAD_MINUTES", 15, minimum=0),
            http_timeout_seconds=_parse_float(env, "HTTP_TIMEOUT_SECONDS", 20.0, minimum=1.0),
            http_retries=_parse_int(env, "HTTP_RETRIES", 2, minimum=0),
            http_retry_backoff_seconds=_parse_float(
                env, "HTTP_RETRY_BACKOFF_SECONDS", 1.0, minimum=0.0
            ),
            sms_status_poll_attempts=_parse_int(env, "SMS_STATUS_POLL_ATTEMPTS", 10, minimum=1),
            sms_status_poll_interval_seconds=_parse_float(
                env, "SMS_STATUS_POLL_INTERVAL_SECONDS", 3.0, minimum=0.1
            ),
            twocaptcha_api_key=_env(env, "TWOCAPTCHA_API_KEY"),
            twocaptcha_base_url=_env(
                env, "TWOCAPTCHA_BASE_URL", "https://2captcha.com"
            ).rstrip("/"),
            twocaptcha_poll_interval_seconds=_parse_float(
                env, "TWOCAPTCHA_POLL_INTERVAL_SECONDS", 5.0, minimum=0.1
            ),
            twocaptcha_timeout_seconds=_parse_int(
                env, "TWOCAPTCHA_TIMEOUT_SECONDS", 180, minimum=10
            ),
            db_path=Path(_env(env, "DB_PATH", "data/bot.db")),
            log_dir=Path(_env(env, "LOG_DIR", "logs")),
            heartbeat_path=Path(_env(env, "HEARTBEAT_PATH", "data/heartbeat")),
            heartbeat_max_age_seconds=_parse_int(
                env, "HEARTBEAT_MAX_AGE_SECONDS", 120, minimum=10
            ),
            log_level=_env(env, "LOG_LEVEL", "INFO").upper(),
        )
        settings.validate_common()
        return settings

    @property
    def tzinfo(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"TIMEZONE: неизвестная зона {self.timezone!r}") from exc

    @property
    def client_full_name(self) -> str:
        return " ".join(
            part for part in (self.client_first_name.strip(), self.client_last_name.strip()) if part
        )

    def validate_common(self) -> None:
        _ = self.tzinfo  # проверка часового пояса
        if self.window_start > self.window_end:
            raise ConfigError("DESIRED_WINDOW_START не может быть позже DESIRED_WINDOW_END")
        if not (self.window_start <= self.preferred_time <= self.window_end):
            raise ConfigError("PREFERRED_TIME должно входить в желаемый диапазон")
        missing = [
            name
            for name, value in (
                ("DIKIDI_COMPANY_ID", self.dikidi_company_id),
                ("DIKIDI_MASTER_ID", self.dikidi_master_id),
                ("DIKIDI_SERVICE_ID", self.dikidi_service_id),
            )
            if not value
        ]
        if missing:
            raise ConfigError("Не заполнены параметры Dikidi: " + ", ".join(missing))

    def missing_runtime_fields(self) -> list[str]:
        missing: list[str] = []
        if not self.telegram_bot_token or ":" not in self.telegram_bot_token:
            missing.append("TELEGRAM_BOT_TOKEN")
        if self.client_chat_id is None:
            missing.append("CLIENT_CHAT_ID")
        if not self.client_first_name:
            missing.append("CLIENT_FIRST_NAME")
        if not self.client_phone:
            missing.append("CLIENT_PHONE")
        elif not (10 <= len(self.client_phone) <= 15):
            missing.append("CLIENT_PHONE (ожидается 10–15 цифр)")
        if self.admin_chat_id is None:
            missing.append("ADMIN_CHAT_ID")
        return missing

    def validate_runtime(self) -> None:
        missing = self.missing_runtime_fields()
        if missing:
            raise ConfigError("Не заполнены обязательные параметры: " + ", ".join(missing))
