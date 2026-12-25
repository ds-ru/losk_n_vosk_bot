from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any


class BotPhase(str, Enum):
    INIT = "init"
    WATCHING = "watching"
    OFFER_PENDING = "offer_pending"
    AWAITING_CODE = "awaiting_code"
    CONFIRMING = "confirming"
    PAUSED = "paused"


@dataclass(slots=True)
class BotState:
    phase: BotPhase = BotPhase.INIT
    last_appointment_date: date | None = None
    last_record_id: str | None = None
    target_date: date | None = None

    offer_id: str | None = None
    offer_slot: datetime | None = None
    offer_expires_at: datetime | None = None
    offer_meta: dict[str, Any] = field(default_factory=dict)
    reservation_record_id: str | None = None

    dikidi_session: str | None = None
    dikidi_social_key: str = ""
    dikidi_recaptcha_sitekey: str = ""
    dikidi_cookies: list[dict[str, Any]] = field(default_factory=list)
    pending_action: str | None = None
    code_deadline: datetime | None = None
    code_attempts: int = 0

    suppressed_slot: str | None = None
    suppressed_until: datetime | None = None
    next_poll_at: datetime | None = None
    error_count: int = 0
    last_error: str | None = None
    last_error_at: datetime | None = None
    pause_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        def conv(value: Any) -> Any:
            if isinstance(value, datetime):
                return value.isoformat()
            if isinstance(value, date):
                return value.isoformat()
            if isinstance(value, Enum):
                return value.value
            return value

        result: dict[str, Any] = {}
        for name in self.__slots__:
            result[name] = conv(getattr(self, name))
        return result

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "BotState":
        raw = raw or {}

        def dt(name: str) -> datetime | None:
            value = raw.get(name)
            return datetime.fromisoformat(value) if value else None

        def d(name: str) -> date | None:
            value = raw.get(name)
            return date.fromisoformat(value) if value else None

        phase_raw = raw.get("phase", BotPhase.INIT.value)
        try:
            phase = BotPhase(phase_raw)
        except ValueError as exc:
            raise ValueError(f"Неизвестная фаза состояния: {phase_raw!r}") from exc

        kwargs: dict[str, Any] = {
            "phase": phase,
            "last_appointment_date": d("last_appointment_date"),
            "last_record_id": raw.get("last_record_id"),
            "target_date": d("target_date"),
            "offer_id": raw.get("offer_id"),
            "offer_slot": dt("offer_slot"),
            "offer_expires_at": dt("offer_expires_at"),
            "offer_meta": raw.get("offer_meta") or {},
            "reservation_record_id": raw.get("reservation_record_id"),
            "dikidi_session": raw.get("dikidi_session"),
            "dikidi_social_key": raw.get("dikidi_social_key") or "",
            "dikidi_recaptcha_sitekey": raw.get("dikidi_recaptcha_sitekey") or "",
            "dikidi_cookies": list(raw.get("dikidi_cookies") or []),
            "pending_action": raw.get("pending_action"),
            "code_deadline": dt("code_deadline"),
            "code_attempts": int(raw.get("code_attempts") or 0),
            "suppressed_slot": raw.get("suppressed_slot"),
            "suppressed_until": dt("suppressed_until"),
            "next_poll_at": dt("next_poll_at"),
            "error_count": int(raw.get("error_count") or 0),
            "last_error": raw.get("last_error"),
            "last_error_at": dt("last_error_at"),
            "pause_reason": raw.get("pause_reason"),
        }
        return cls(**kwargs)


@dataclass(slots=True, frozen=True)
class Slot:
    start: datetime
    end: datetime
    raw: str


@dataclass(slots=True)
class ScheduleSnapshot:
    target_date: date
    all_times: list[str]
    company_name: str
    address: str
    master_name: str
    service_name: str
    price: str
    currency: str
    duration_minutes: int
    dates_true: list[str] = field(default_factory=list)
    work_schedule: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class DikidiContext:
    session: str
    social_key: str
    recaptcha_sitekey: str


@dataclass(slots=True)
class Reservation:
    record_id: str
    master_id: str
    duration_string: str
    slot: datetime


@dataclass(slots=True)
class ContactCheck:
    sms: bool
    telegram: bool
    push: bool
    captcha: bool
    acquiring_amount: str
    acquiring_link: str
    acquiring_type: list[dict[str, Any]]
    total_cost: str
    currency: str
    warning: dict[str, Any] | str | None = None

    @property
    def requires_prepayment(self) -> bool:
        try:
            amount = float((self.acquiring_amount or "0").replace(" ", "").replace(",", "."))
        except ValueError:
            amount = 0.0
        names = {
            str(item.get("name", "")).lower()
            for item in self.acquiring_type
            if isinstance(item, dict)
        }
        return amount > 0 or "prepay" in names


@dataclass(slots=True)
class BookingResult:
    record_id: str
    slot: datetime
    company_name: str
    master_name: str
    service_name: str
    cost: str
    currency: str
    address: str = ""


@dataclass(slots=True)
class Notification:
    chat: str  # "client" или "admin"
    text: str
    kind: str = "info"
    offer_id: str | None = None
