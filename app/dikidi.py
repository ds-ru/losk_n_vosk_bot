from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import time
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .captcha import (
    CaptchaChallenge,
    CaptchaError,
    TwoCaptchaSolver,
    parse_captcha_html,
    solve_pow,
)
from .config import Settings
from .domain import (
    BookingResult,
    ContactCheck,
    DikidiContext,
    Reservation,
    ScheduleSnapshot,
)

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


class DikidiError(Exception):
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        if retryable is not None:
            self.retryable = retryable


class DikidiTransportError(DikidiError):
    retryable = True


class DikidiTimeoutError(DikidiError):
    retryable = True


class DikidiHttpError(DikidiError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        operation: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message, operation=operation, retryable=retryable)
        self.status_code = status_code


class DikidiProtocolError(DikidiError):
    pass


class DikidiApiError(DikidiError):
    def __init__(
        self,
        message: str,
        *,
        code: Any = None,
        operation: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message, operation=operation, retryable=retryable)
        self.code = code


class SlotUnavailable(DikidiError):
    pass


class CaptchaRequired(DikidiError):
    def __init__(self, challenge: CaptchaChallenge) -> None:
        super().__init__(
            "Dikidi требует пройти reCAPTCHA перед отправкой SMS", operation="send_code"
        )
        self.challenge = challenge


class CaptchaSolvingError(DikidiError):
    pass


class SmsCodeInvalid(DikidiError):
    pass


def sanitize_text(value: Any, limit: int = 500) -> str:
    text = str(value or "")
    text = re.sub(
        r"(?i)\b(session|phone|code|token|social_key|pow|password)=([^&\s]+)", r"\1=***", text
    )
    text = re.sub(r"\+?\d[\d\s\-()]{7,}\d", "+***", text)
    text = text.replace("\r", " ").replace("\n", " ")
    return text[:limit]


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    try:
        return int(value or 0) == 1
    except (TypeError, ValueError):
        return bool(value)


class DikidiClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self._http = httpx.AsyncClient(
            timeout=settings.http_timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "ru-RU,ru;q=0.9",
            },
            transport=transport,
            trust_env=False,
        )
        self._unique_num = 0

    @property
    def base_url(self) -> str:
        return self.settings.dikidi_base_url.rstrip("/")

    @property
    def booking_page_url(self) -> str:
        return f"{self.base_url}/ru/mobile/newrecord/"

    @property
    def can_solve_captcha(self) -> bool:
        return bool(self.settings.twocaptcha_api_key)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "DikidiClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ cookies
    def reset_cookies(self) -> None:
        self._http.cookies = httpx.Cookies()

    def export_cookies(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for cookie in self._http.cookies.jar:
            result.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                }
            )
        return result

    def import_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self._http.cookies = httpx.Cookies()
        for item in cookies or []:
            try:
                self._http.cookies.set(
                    str(item["name"]),
                    str(item["value"]),
                    domain=str(item.get("domain") or ""),
                    path=str(item.get("path") or "/"),
                )
            except (KeyError, TypeError, ValueError):
                logger.warning("Dikidi: пропущена некорректная сохранённая cookie")

    # ------------------------------------------------------------------- HTTP
    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: Any = None,
        data: Any = None,
        operation: str,
        retryable: bool = False,
    ) -> httpx.Response:
        attempts = 1 + (self.settings.http_retries if retryable else 0)
        path = urlsplit(url).path or "/"
        last_error: DikidiError | None = None
        # Dikidi отдаёт пустой HTML страницы записи, если выставлен
        # X-Requested-With: XMLHttpRequest. Заголовки AJAX нужны только
        # остальным (JSON/форма) запросам.
        if operation == "newrecord_page":
            extra_headers = {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": f"{self.base_url}/",
            }
        else:
            extra_headers = {
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": self.booking_page_url,
            }
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                response = await self._http.request(
                    method, url, params=params, data=data, headers=extra_headers
                )
            except httpx.RequestError as exc:
                elapsed_ms = (time.perf_counter() - started) * 1000
                logger.error(
                    "Dikidi: сетевая ошибка operation=%s path=%s attempt=%d/%d elapsed_ms=%.0f type=%s",
                    operation,
                    path,
                    attempt,
                    attempts,
                    elapsed_ms,
                    type(exc).__name__,
                )
                last_error = DikidiTransportError(
                    f"Сетевая ошибка при обращении к Dikidi ({operation}): {type(exc).__name__}",
                    operation=operation,
                )
                if attempt < attempts:
                    await asyncio.sleep(
                        self.settings.http_retry_backoff_seconds * (2 ** (attempt - 1))
                    )
                    continue
                raise last_error from exc

            elapsed_ms = (time.perf_counter() - started) * 1000
            status = response.status_code
            if status == 429 or status >= 500:
                logger.error(
                    "Dikidi: HTTP %d operation=%s path=%s attempt=%d/%d elapsed_ms=%.0f",
                    status,
                    operation,
                    path,
                    attempt,
                    attempts,
                    elapsed_ms,
                )
                last_error = DikidiHttpError(
                    f"Dikidi временно недоступен (HTTP {status}, операция {operation})",
                    status_code=status,
                    operation=operation,
                    retryable=True,
                )
                if retryable and attempt < attempts:
                    await asyncio.sleep(
                        self.settings.http_retry_backoff_seconds * (2 ** (attempt - 1))
                    )
                    continue
                raise last_error
            if status >= 400:
                logger.error(
                    "Dikidi: HTTP %d operation=%s path=%s attempt=%d/%d elapsed_ms=%.0f",
                    status,
                    operation,
                    path,
                    attempt,
                    attempts,
                    elapsed_ms,
                )
                raise DikidiHttpError(
                    f"Dikidi вернул HTTP {status} (операция {operation})",
                    status_code=status,
                    operation=operation,
                )
            logger.debug(
                "Dikidi: HTTP %d operation=%s path=%s attempt=%d/%d elapsed_ms=%.0f",
                status,
                operation,
                path,
                attempt,
                attempts,
                elapsed_ms,
            )
            return response
        raise last_error or DikidiTransportError("Неизвестная сетевая ошибка Dikidi")

    @staticmethod
    def _json(response: httpx.Response, operation: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            logger.error(
                "Dikidi: не JSON в ответе operation=%s content_type=%s len=%d",
                operation,
                response.headers.get("content-type", "?"),
                len(response.content),
            )
            raise DikidiProtocolError(
                f"Dikidi вернул не JSON (операция {operation})", operation=operation
            ) from exc
        if not isinstance(payload, dict):
            raise DikidiProtocolError(
                f"Dikidi вернул неожиданный JSON (операция {operation})", operation=operation
            )
        return payload

    @staticmethod
    def _maybe_raise(payload: dict[str, Any], operation: str) -> None:
        error = payload.get("error")
        code: Any = None
        message: str | None = None
        is_error = False
        if isinstance(error, dict):
            code = error.get("code")
            try:
                code_int = int(code)
            except (TypeError, ValueError):
                code_int = None
            is_error = bool(error.get("message")) or (code_int not in (None, 0))
            if is_error:
                message = str(error.get("message") or "ошибка Dikidi")
        elif isinstance(error, (int, float)) and not isinstance(error, bool):
            try:
                is_error = int(error) != 0
            except (TypeError, ValueError):
                is_error = bool(error)
            if is_error:
                message = str(payload.get("message") or "ошибка Dikidi")
        elif isinstance(error, bool):
            is_error = error
            if error:
                message = str(payload.get("message") or "ошибка Dikidi")
        elif isinstance(error, str) and error.strip() not in ("", "0"):
            is_error = True
            message = error
        if is_error:
            # Некоторые ответы кладут текст ошибки в message/info вне error.
            text = message or payload.get("message") or payload.get("info") or "ошибка Dikidi"
            raise DikidiApiError(
                sanitize_text(str(text)), code=code, operation=operation
            )
        status = str(payload.get("status") or "").lower()
        if status in {"error", "fail", "failed"} and not payload.get("bookings"):
            text = payload.get("info") or payload.get("message") or "ошибка Dikidi"
            raise DikidiApiError(sanitize_text(str(text)), code=code, operation=operation)

    # ------------------------------------------------------------------- API
    def _page_params(self) -> list[tuple[str, str]]:
        params: list[tuple[str, str]] = [
            ("company", self.settings.dikidi_company_id),
            ("service_id[]", self.settings.dikidi_service_id),
            ("master_id", self.settings.dikidi_master_id),
        ]
        if self.settings.dikidi_reference_record_id:
            params.append(("record_id", self.settings.dikidi_reference_record_id))
        return params

    async def load_booking_context(self) -> DikidiContext:
        response = await self._request(
            "GET",
            self.booking_page_url,
            params=self._page_params(),
            operation="newrecord_page",
            retryable=True,
        )
        text = response.text
        match = re.search(r'"client":\{[^{}]{0,2000}?"session":"([^"]+)"', text)
        if not match:
            logger.error(
                "Dikidi: в странице записи не найдена session (len=%d, status=%d)",
                len(text),
                response.status_code,
            )
            raise DikidiProtocolError(
                "Dikidi не вернул session в странице записи", operation="newrecord_page"
            )
        social = re.search(r'"social":\{"key":"([^"]*)"', text)
        sitekey = re.search(r'"reCAPTCHA":"([^"]+)"', text)
        context = DikidiContext(
            session=html_lib.unescape(match.group(1)),
            social_key=html_lib.unescape(social.group(1)) if social else "",
            recaptcha_sitekey=html_lib.unescape(sitekey.group(1)) if sitekey else "",
        )
        logger.info(
            "Dikidi: контекст записи получен (session=***, social_key=%s, reCAPTCHA=%s)",
            "да" if context.social_key else "нет",
            "да" if context.recaptcha_sitekey else "нет",
        )
        return context

    async def get_schedule(self, target_date: date) -> ScheduleSnapshot:
        params: list[tuple[str, str]] = [
            ("company_id", self.settings.dikidi_company_id),
            ("date", target_date.isoformat()),
            ("service_id[]", self.settings.dikidi_service_id),
            ("master_id", self.settings.dikidi_master_id),
            ("with_first", "false"),
            ("day_month", ""),
        ]
        if self.settings.dikidi_reference_record_id:
            params.append(("record_id", self.settings.dikidi_reference_record_id))
        response = await self._request(
            "GET",
            f"{self.base_url}/ru/mobile/ajax/newrecord/get_datetimes/",
            params=params,
            operation="get_datetimes",
            retryable=True,
        )
        payload = self._json(response, "get_datetimes")
        self._maybe_raise(payload, "get_datetimes")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise DikidiProtocolError(
                "Dikidi не вернул data расписания", operation="get_datetimes"
            )
        company = data.get("company") if isinstance(data.get("company"), dict) else {}
        masters = data.get("masters") if isinstance(data.get("masters"), dict) else {}
        master = masters.get(self.settings.dikidi_master_id) or {}
        raw_times = data.get("times") or {}
        if isinstance(raw_times, dict):
            times = raw_times.get(self.settings.dikidi_master_id) or []
        else:
            times = []
        times = [str(item) for item in times if isinstance(item, str)]
        try:
            duration = int(master.get("time") or 60)
        except (TypeError, ValueError):
            duration = 60
        schedule = company.get("schedule") or []
        snapshot = ScheduleSnapshot(
            target_date=target_date,
            all_times=times,
            company_name=html_lib.unescape(str(company.get("name") or "")),
            address=html_lib.unescape(str(company.get("address") or "")),
            master_name=html_lib.unescape(str(master.get("username") or "")),
            service_name=html_lib.unescape(str(master.get("service_name") or "")),
            price=str(master.get("cost") or master.get("price") or ""),
            currency=str(company.get("currency_abbr") or "RUB"),
            duration_minutes=max(1, duration),
            dates_true=[str(item) for item in (data.get("dates_true") or [])],
            work_schedule=schedule if isinstance(schedule, list) else [],
        )
        logger.info(
            "Dikidi: расписание на %s — слотов у мастера %s: %d",
            target_date.isoformat(),
            self.settings.dikidi_master_id,
            len(times),
        )
        return snapshot

    async def reserve(self, context: DikidiContext, slot: datetime) -> Reservation:
        time_value = slot.strftime("%Y-%m-%d %H:%M:%S")
        params = [
            ("company_id", self.settings.dikidi_company_id),
            ("master_id", self.settings.dikidi_master_id),
            ("services_id[]", self.settings.dikidi_service_id),
            ("time", time_value),
            ("action_source", "direct_link"),
            ("session", context.session),
        ]
        response = await self._request(
            "GET",
            f"{self.base_url}/ru/ajax/newrecord/time_reservation/",
            params=params,
            operation="time_reservation",
            retryable=False,
        )
        payload = self._json(response, "time_reservation")
        self._maybe_raise(payload, "time_reservation")
        record_id = payload.get("record_id")
        if record_id in (None, "", 0, "0"):
            raise SlotUnavailable(
                sanitize_text(
                    payload.get("message")
                    or payload.get("error_message")
                    or "Слот уже недоступен для удержания"
                ),
                operation="time_reservation",
            )
        reservation = Reservation(
            record_id=str(record_id),
            master_id=str(payload.get("master_id") or self.settings.dikidi_master_id),
            duration_string=str(payload.get("duration_string") or ""),
            slot=slot,
        )
        logger.info(
            "Dikidi: слот %s удержан, record_id=%s", time_value, reservation.record_id
        )
        return reservation

    async def clear_reservation(self, context: DikidiContext) -> None:
        response = await self._request(
            "GET",
            f"{self.base_url}/ru/ajax/newrecord/time_reservation_clear/",
            params={"session": context.session, "social_key": context.social_key},
            operation="time_reservation_clear",
            retryable=True,
        )
        payload: dict[str, Any] | None = None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            self._maybe_raise(payload, "time_reservation_clear")
        logger.info("Dikidi: удержание слота снято")

    async def check_contact(
        self,
        context: DikidiContext,
        reservation: Reservation,
    ) -> ContactCheck:
        params = [
            ("company", self.settings.dikidi_company_id),
            ("session", context.session),
            ("social_key", context.social_key),
        ]
        form = {
            "company": self.settings.dikidi_company_id,
            "type": "normal",
            "session": context.session,
            "social_key": context.social_key,
            "share_id": "0",
            "phone": self.settings.client_phone,
            "first_name": self.settings.client_first_name,
            "last_name": self.settings.client_last_name,
            "remind": "",
            "comments": "",
            "promocode_appointment_id": "",
        }
        response = await self._request(
            "POST",
            f"{self.base_url}/ru/mobile/newrecord/check/",
            params=params,
            data=form,
            operation="newrecord_check",
            retryable=True,
        )
        payload = self._json(response, "newrecord_check")
        self._maybe_raise(payload, "newrecord_check")
        if "sms" not in payload:
            raise DikidiProtocolError(
                "Dikidi не вернул способы подтверждения записи", operation="newrecord_check"
            )
        acquiring_type = payload.get("acquiring_type") or []
        if not isinstance(acquiring_type, list):
            acquiring_type = []
        result = ContactCheck(
            sms=_flag(payload.get("sms")),
            telegram=_flag(payload.get("telegram")),
            push=_flag(payload.get("push")),
            captcha=_flag(payload.get("captcha")),
            acquiring_amount=str(payload.get("acquiring_amount") or "0"),
            acquiring_link=str(payload.get("acquiring_link") or ""),
            acquiring_type=[x for x in acquiring_type if isinstance(x, dict)],
            total_cost=str(payload.get("total_cost_records") or ""),
            currency=str(payload.get("company_currency") or "RUB"),
            warning=payload.get("warning"),
        )
        logger.info(
            "Dikidi: check записи %s — sms=%s telegram=%s push=%s captcha=%s prepay=%s",
            reservation.record_id,
            result.sms,
            result.telegram,
            result.push,
            result.captcha,
            result.requires_prepayment,
        )
        return result

    async def send_sms_code(
        self,
        context: DikidiContext,
        reservation: Reservation,
    ) -> None:
        params = {
            "company_id": self.settings.dikidi_company_id,
            "name": self.settings.client_full_name or self.settings.client_first_name,
            "first_name": self.settings.client_first_name,
            "last_name": self.settings.client_last_name,
            "phone": self.settings.client_phone,
            "action_source": "direct_link",
            "session": context.session,
            "push": "0",
            "telegram": "0",
        }
        response = await self._request(
            "GET",
            f"{self.base_url}/ru/ajax/newrecord/send_code/",
            params=params,
            operation="send_code",
            retryable=False,
        )
        payload = self._json(response, "send_code")
        captcha_html = payload.get("captcha")
        if captcha_html:
            try:
                challenge = parse_captcha_html(str(captcha_html))
            except CaptchaError as exc:
                raise DikidiProtocolError(
                    f"Dikidi вернул неразбираемую капчу: {exc}", operation="send_code"
                ) from exc
            logger.warning(
                "Dikidi: для отправки SMS требуется reCAPTCHA (запись %s)",
                reservation.record_id,
            )
            raise CaptchaRequired(challenge)
        self._maybe_raise(payload, "send_code")
        status = str(payload.get("status") or "").lower()
        if status == "error":
            raise DikidiApiError(
                sanitize_text(payload.get("info") or payload.get("message") or "Не удалось отправить SMS"),
                operation="send_code",
            )
        if status == "success" or payload.get("completed"):
            logger.info("Dikidi: SMS-код отправлен (record_id=%s)", reservation.record_id)
            return
        raise DikidiProtocolError(
            "Неожиданный ответ Dikidi на отправку SMS", operation="send_code"
        )

    async def complete_captcha(
        self, context: DikidiContext, challenge: CaptchaChallenge
    ) -> None:
        if not self.can_solve_captcha:
            raise CaptchaSolvingError("Ключ TWOCAPTCHA_API_KEY не задан", operation="captcha")
        sitekey = challenge.sitekey or context.recaptcha_sitekey
        if not sitekey:
            raise CaptchaSolvingError("Dikidi не передал sitekey reCAPTCHA", operation="captcha")
        solver = TwoCaptchaSolver(
            self.settings.twocaptcha_api_key,
            self.settings.twocaptcha_base_url,
            poll_interval=self.settings.twocaptcha_poll_interval_seconds,
            timeout=self.settings.twocaptcha_timeout_seconds,
        )
        try:
            token = await solver.solve_recaptcha(
                sitekey, self.booking_page_url, client=self._http
            )
            pow_token = solve_pow(challenge.pow_source)
        except CaptchaError as exc:
            logger.error("Dikidi: не удалось решить reCAPTCHA: %s", exc)
            raise CaptchaSolvingError(str(exc), operation="captcha") from exc
        form = dict(challenge.hidden_fields)
        form["token"] = token
        form["pow"] = pow_token
        logger.info("Dikidi: отправляю решение reCAPTCHA и proof-of-work")
        response = await self._request(
            "POST",
            challenge.action_url,
            data=form,
            operation="sms_recaptcha",
            retryable=False,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            self._maybe_raise(payload, "sms_recaptcha")
            status = str(payload.get("status") or "").lower()
            if status in {"error", "fail", "failed"}:
                raise CaptchaSolvingError(
                    sanitize_text(payload.get("message") or payload.get("info") or "reCAPTCHA отклонена"),
                    operation="sms_recaptcha",
                )
        await self.wait_for_sms_sent(context)

    async def wait_for_sms_sent(self, context: DikidiContext) -> None:
        attempts = self.settings.sms_status_poll_attempts
        for attempt in range(1, attempts + 1):
            response = await self._request(
                "GET",
                "https://sms.dikidi.ru/api/sms/check/",
                params={"session": context.session},
                operation="sms_status",
                retryable=False,
            )
            payload = self._json(response, "sms_status")
            self._maybe_raise(payload, "sms_status")
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if _flag(data.get("success")):
                logger.info("Dikidi: подтверждение SMS отправлено (попытка %d)", attempt)
                return
            logger.debug("Dikidi: SMS ещё не отправлено (попытка %d/%d)", attempt, attempts)
            if attempt < attempts:
                await asyncio.sleep(self.settings.sms_status_poll_interval_seconds)
        logger.error("Dikidi: не дождались отправки SMS после капчи за %d попыток", attempts)
        raise DikidiTimeoutError(
            "Dikidi не подтвердил отправку SMS после прохождения проверки",
            operation="sms_status",
        )

    async def verify_sms_code(self, context: DikidiContext, code: str) -> None:
        response = await self._request(
            "GET",
            f"{self.base_url}/ru/ajax/newrecord/check_code/",
            params={
                "company_id": self.settings.dikidi_company_id,
                "phone": self.settings.client_phone,
                "code": code,
                "action_source": "direct_link",
                "session": context.session,
            },
            operation="check_code",
            retryable=True,
        )
        payload = self._json(response, "check_code")
        if str(payload.get("status") or "").lower() == "ok":
            logger.info("Dikidi: SMS-код принят")
            return
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            message = error.get("message")
        else:
            message = payload.get("message") or payload.get("info") or "Неверный код"
        logger.warning("Dikidi: SMS-код отклонён: %s", sanitize_text(message))
        raise SmsCodeInvalid(sanitize_text(str(message)), operation="check_code")

    def _build_booking_result(
        self,
        booking: dict[str, Any],
        reservation: Reservation,
        fallback_meta: dict[str, Any] | None,
    ) -> BookingResult:
        meta = fallback_meta or {}
        record_id = booking.get("id") or booking.get("record_id")
        if record_id in (None, "", 0, "0"):
            raise DikidiProtocolError(
                "Dikidi не вернул идентификатор созданной записи", operation="record"
            )
        currency_obj = booking.get("currency")
        if isinstance(currency_obj, dict):
            currency = str(currency_obj.get("abbr") or meta.get("currency") or "RUB")
        else:
            currency = str(currency_obj or meta.get("currency") or "RUB")
        company_obj = booking.get("company") if isinstance(booking.get("company"), dict) else {}
        employees = booking.get("employees") or []
        master_name = ""
        if isinstance(employees, list) and employees and isinstance(employees[0], dict):
            master_name = html_lib.unescape(str(employees[0].get("username") or ""))
        if not master_name:
            master_name = html_lib.unescape(str(meta.get("master_name") or ""))
        services = booking.get("services") or []
        service_names: list[str] = []
        if isinstance(services, list):
            for service in services:
                if isinstance(service, dict) and service.get("name"):
                    service_names.append(html_lib.unescape(str(service["name"])))
        service_name = ", ".join(service_names) or html_lib.unescape(
            str(meta.get("service_name") or "")
        )
        company_name = html_lib.unescape(
            str(company_obj.get("name") or meta.get("company_name") or "")
        )
        address = html_lib.unescape(
            str(company_obj.get("address") or meta.get("address") or "")
        )
        return BookingResult(
            record_id=str(record_id),
            slot=reservation.slot,
            company_name=company_name,
            master_name=master_name,
            service_name=service_name,
            cost=str(booking.get("cost") or meta.get("price") or ""),
            currency=currency,
            address=address,
        )

    async def confirm_booking(
        self,
        context: DikidiContext,
        reservation: Reservation,
        contact: ContactCheck | None,
        code: str,
        action: str,
        *,
        fallback_meta: dict[str, Any] | None = None,
    ) -> BookingResult:
        self._unique_num += 1
        params = {
            "company_id": self.settings.dikidi_company_id,
            "session": context.session,
            "social_key": context.social_key,
            "action": action or "sms_continue_1",
            "unique_num": str(self._unique_num),
        }
        form = {
            "type": "normal",
            "name": self.settings.client_full_name or self.settings.client_first_name,
            "first_name": self.settings.client_first_name,
            "last_name": self.settings.client_last_name,
            "phone": self.settings.client_phone,
            "code": code or "",
            "comments": "",
            "is_show_all_times": "3",
            "captcha_token": "",
            "action_source": "direct_link",
            "session": context.session,
            "social_key": context.social_key,
            "active_cart_id": "0",
            "active_method": "0",
            "agreement": "1",
        }
        response = await self._request(
            "POST",
            f"{self.base_url}/ru/ajax/newrecord/record/",
            params=params,
            data=form,
            operation="record",
            retryable=False,
        )
        payload = self._json(response, "record")
        self._maybe_raise(payload, "record")
        bookings = payload.get("bookings")
        if isinstance(bookings, dict):
            bookings = list(bookings.values())
        if not isinstance(bookings, list) or not bookings:
            message = payload.get("message") or payload.get("info") or "Dikidi не подтвердил запись"
            raise DikidiApiError(sanitize_text(str(message)), operation="record")
        first = bookings[0]
        if not isinstance(first, dict):
            raise DikidiProtocolError(
                "Dikidi вернул некорректные данные записи", operation="record"
            )
        result = self._build_booking_result(first, reservation, fallback_meta)
        logger.info(
            "Dikidi: запись подтверждена, record_id=%s, слот=%s",
            result.record_id,
            reservation.slot.strftime("%Y-%m-%d %H:%M"),
        )
        return result

    async def fetch_final_info(
        self,
        context: DikidiContext,
        reservation: Reservation,
        *,
        fallback_meta: dict[str, Any] | None = None,
    ) -> BookingResult | None:
        """Проверяет, создалась ли запись, если ответ /record потерялся в сети."""
        response = await self._request(
            "GET",
            f"{self.base_url}/ru/mobile/ajax/newrecord/final_info/",
            params={
                "company_id": self.settings.dikidi_company_id,
                "record_id": reservation.record_id,
                "session": context.session,
            },
            operation="final_info",
            retryable=True,
        )
        payload = self._json(response, "final_info")
        self._maybe_raise(payload, "final_info")
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        bookings = data.get("bookings")
        if isinstance(bookings, dict):
            bookings = list(bookings.values())
        if isinstance(bookings, list) and bookings and isinstance(bookings[0], dict):
            return self._build_booking_result(bookings[0], reservation, fallback_meta)
        return None
