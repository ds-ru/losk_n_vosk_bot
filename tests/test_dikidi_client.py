from __future__ import annotations

import hashlib
from datetime import datetime
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.captcha import TwoCaptchaSolver
from app.config import Settings
from app.dikidi import (
    CaptchaRequired,
    DikidiApiError,
    DikidiClient,
    DikidiTransportError,
    SmsCodeInvalid,
)

MSK = ZoneInfo("Europe/Moscow")


def make_settings(**overrides) -> Settings:
    base = dict(
        dikidi_base_url="https://dikidi.test",
        client_first_name="Анна",
        client_last_name="Иванова",
        client_phone="79991112233",
        http_retry_backoff_seconds=0.001,
        sms_status_poll_interval_seconds=0.001,
        sms_status_poll_attempts=3,
        twocaptcha_api_key="",
        http_retries=2,
    )
    base.update(overrides)
    return Settings(**base)


PAGE_HTML = (
    '<html><script>window.options = {"client":{"first_name":"","last_name":"",'
    '"phone":"","photo":"","session":"sess-1"},"social":{"key":""},'
    '"reCAPTCHA":"site-key-123"};</script></html>'
)


def schedule_payload() -> dict:
    return {
        "error": {"code": 0, "message": None},
        "data": {
            "company": {
                "name": "Салон «Пример»",
                "address": "Москва, ул. Примерная, 1",
                "currency_abbr": "RUB",
                "schedule": [{"day": "Вт—Вс", "work_from": "09:00", "work_to": "21:00"}],
            },
            "masters": {
                "1001": {
                    "username": "Анна",
                    "service_name": "маникюр",
                    "cost": "1500.00",
                    "time": "60",
                }
            },
            "dates_true": ["2027-01-15"],
            "times": {"1001": ["2027-01-15 08:45:00", "2027-01-15 17:00:00"]},
        },
    }


async def test_load_context_schedule_cookies_and_request_params() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/ru/mobile/newrecord/":
            return httpx.Response(
                200,
                text=PAGE_HTML,
                headers={"set-cookie": "cookie_name=abc~sess-1; Path=/; Domain=.dikidi.test"},
            )
        if request.url.path == "/ru/mobile/ajax/newrecord/get_datetimes/":
            return httpx.Response(200, json=schedule_payload())
        return httpx.Response(404, text="not found")

    client = DikidiClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        context = await client.load_booking_context()
        assert context.session == "sess-1"
        assert context.recaptcha_sitekey == "site-key-123"
        assert requests[0].url.params["company"] == "100000"
        assert requests[0].url.params.get_list("service_id[]") == ["200001"]
        assert requests[0].url.params["master_id"] == "1001"

        cookies = client.export_cookies()
        assert any(cookie["name"] == "cookie_name" for cookie in cookies)
        client.reset_cookies()
        assert client.export_cookies() == []
        client.import_cookies(cookies)
        assert any(cookie["name"] == "cookie_name" for cookie in client.export_cookies())

        snapshot = await client.get_schedule(datetime(2027, 1, 15).date())
        assert snapshot.company_name == "Салон «Пример»"
        assert snapshot.master_name == "Анна"
        assert snapshot.duration_minutes == 60
        assert snapshot.price == "1500.00"
        assert snapshot.all_times == ["2027-01-15 08:45:00", "2027-01-15 17:00:00"]
        schedule_request = requests[-1]
        assert schedule_request.url.params["date"] == "2027-01-15"
        assert schedule_request.url.params["with_first"] == "false"
    finally:
        await client.aclose()


async def test_schedule_api_error_is_raised_and_logged() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"code": 400, "message": "Некорректная дата"}, "data": None},
        )

    client = DikidiClient(make_settings(http_retries=0), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(DikidiApiError) as exc_info:
            await client.get_schedule(datetime(2027, 1, 15).date())
        assert exc_info.value.code == 400
        assert "Некорректная дата" in str(exc_info.value)
    finally:
        await client.aclose()


async def test_idempotent_get_retries_on_503_and_eventually_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, text="temporary")
        return httpx.Response(200, json=schedule_payload())

    client = DikidiClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        snapshot = await client.get_schedule(datetime(2027, 1, 15).date())
        assert calls == 2
        assert len(snapshot.all_times) == 2
    finally:
        await client.aclose()


async def test_network_error_is_wrapped_and_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("connection refused", request=request)

    client = DikidiClient(make_settings(http_retries=1), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(DikidiTransportError):
            await client.get_schedule(datetime(2027, 1, 15).date())
        assert calls == 2
    finally:
        await client.aclose()


async def test_full_sms_booking_sequence_uses_documented_endpoints() -> None:
    seen: list[tuple[str, str, dict]] = []
    code_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal code_calls
        seen.append((request.method, request.url.path, dict(request.url.params)))
        path = request.url.path
        if path == "/ru/mobile/newrecord/":
            return httpx.Response(200, text=PAGE_HTML)
        if path == "/ru/ajax/newrecord/time_reservation/":
            assert request.url.params["services_id[]"] == "200001"
            assert request.url.params["time"] == "2027-01-15 17:00:00"
            assert request.url.params["session"] == "sess-1"
            return httpx.Response(
                200,
                json={"record_id": 555, "master_id": "1001", "duration_string": "1 час"},
            )
        if path == "/ru/mobile/newrecord/check/":
            assert request.method == "POST"
            form = parse_qs(request.content.decode())
            assert form["phone"] == ["79991112233"]
            assert form["first_name"] == ["Анна"]
            assert form["type"] == ["normal"]
            assert request.url.params["company"] == "100000"
            return httpx.Response(
                200,
                json={
                    "error": 0,
                    "sms": 1,
                    "telegram": 0,
                    "push": 0,
                    "captcha": 0,
                    "acquiring": 0,
                    "acquiring_amount": "0",
                    "acquiring_link": "",
                    "total_cost_records": 1500,
                    "company_currency": "RUB",
                },
            )
        if path == "/ru/ajax/newrecord/send_code/":
            assert request.url.params["phone"] == "79991112233"
            assert request.url.params["push"] == "0"
            assert request.url.params["telegram"] == "0"
            return httpx.Response(200, json={"status": "success", "info": "SMS отправлено"})
        if path == "/ru/ajax/newrecord/check_code/":
            code_calls += 1
            assert request.url.params["code"] == "1234"
            return httpx.Response(200, json={"status": "ok"})
        if path == "/ru/ajax/newrecord/record/":
            assert request.method == "POST"
            assert request.url.params["action"] == "sms_continue_1"
            assert request.url.params["unique_num"] == "1"
            form = parse_qs(request.content.decode())
            assert form["code"] == ["1234"]
            assert form["agreement"] == ["1"]
            assert form["type"] == ["normal"]
            assert form["session"] == ["sess-1"]
            return httpx.Response(
                200,
                json={
                    "error": 0,
                    "bookings": [
                        {
                            "id": "777",
                            "time": "2027-01-15 17:00:00",
                            "cost": "1500",
                            "currency": {"abbr": "RUB"},
                            "company": {
                                "name": "Салон «Пример»",
                                "address": "Москва",
                            },
                            "employees": [{"username": "Анна"}],
                            "services": [{"name": "маникюр"}],
                        }
                    ],
                },
            )
        if path == "/ru/ajax/newrecord/time_reservation_clear/":
            return httpx.Response(200, json={"error": {"code": 0}})
        return httpx.Response(404, text="not found")

    client = DikidiClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        context = await client.load_booking_context()
        slot = datetime(2027, 1, 15, 17, 0, tzinfo=MSK)
        reservation = await client.reserve(context, slot)
        assert reservation.record_id == "555"
        contact = await client.check_contact(context, reservation)
        assert contact.sms is True
        assert contact.requires_prepayment is False
        await client.send_sms_code(context, reservation)
        await client.verify_sms_code(context, "1234")
        result = await client.confirm_booking(
            context,
            reservation,
            contact,
            "1234",
            "sms_continue_1",
            fallback_meta={"master_name": "Анна", "price": "1500", "currency": "RUB"},
        )
        assert result.record_id == "777"
        assert result.slot == slot
        assert result.company_name == "Салон «Пример»"
        assert result.master_name == "Анна"
        assert result.service_name == "маникюр"
        assert code_calls == 1
        await client.clear_reservation(context)
        assert [item[1] for item in seen if item[0] == "POST"] == [
            "/ru/mobile/newrecord/check/",
            "/ru/ajax/newrecord/record/",
        ]
    finally:
        await client.aclose()


async def test_send_code_captcha_wins_over_completed_and_can_be_solved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, tail, index = "abc", "def", 7
    target_hash = hashlib.md5(f"{head}{index}{tail}".encode()).hexdigest()
    pow_source = f"{head}:{tail}:{target_hash}:1:sign"
    captcha_html = (
        '<form action="https://sms.dikidi.ru/api/sms/recaptcha/?key=k&amp;lang=ru&amp;session=sess-1" '
        'method="post" class="captcha">'
        '<input type="hidden" name="token"/>'
        f'<input type="hidden" name="pow" data-pow="{pow_source}"/>'
        '<div class="recaptcha" data-sitekey="sitekey"></div>'
        "</form>"
    )
    sms_check_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sms_check_calls
        if request.url.path == "/ru/mobile/newrecord/":
            return httpx.Response(200, text=PAGE_HTML)
        if request.url.path == "/ru/ajax/newrecord/time_reservation/":
            return httpx.Response(
                200,
                json={"record_id": 555, "master_id": "1001", "duration_string": "1 час"},
            )
        if request.url.path == "/ru/ajax/newrecord/send_code/":
            return httpx.Response(
                200,
                json={"captcha": captcha_html, "completed": {"html": "Вам отправлен код"}},
            )
        if request.url.host == "sms.dikidi.ru" and request.url.path == "/api/sms/recaptcha/":
            form = parse_qs(request.content.decode())
            assert form["token"] == ["recaptcha-token"]
            assert form["pow"] == [f"{index}:{head}:{tail}:{target_hash}:1:sign"]
            return httpx.Response(200, json={"status": "success"})
        if request.url.host == "sms.dikidi.ru" and request.url.path == "/api/sms/check/":
            sms_check_calls += 1
            return httpx.Response(
                200,
                json={
                    "error": {"code": 0, "message": None},
                    "data": {"success": 1 if sms_check_calls >= 2 else 0},
                },
            )
        return httpx.Response(404, text="not found")

    async def fake_solver(self, sitekey, page_url, *, client):
        assert sitekey == "sitekey"
        return "recaptcha-token"

    monkeypatch.setattr(TwoCaptchaSolver, "solve_recaptcha", fake_solver)
    settings = make_settings(twocaptcha_api_key="solver-key")
    client = DikidiClient(settings, transport=httpx.MockTransport(handler))
    try:
        context = await client.load_booking_context()
        slot = datetime(2027, 1, 15, 17, 0, tzinfo=MSK)
        reservation = await client.reserve(context, slot)
        with pytest.raises(CaptchaRequired) as exc_info:
            await client.send_sms_code(context, reservation)
        challenge = exc_info.value.challenge
        assert challenge.sitekey == "sitekey"
        await client.complete_captcha(context, challenge)
        assert sms_check_calls == 2
    finally:
        await client.aclose()


async def test_invalid_sms_code_raises_sms_code_invalid() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ru/ajax/newrecord/check_code/":
            return httpx.Response(200, json={"status": "error", "message": "Неверный код"})
        return httpx.Response(404, text="not found")

    client = DikidiClient(make_settings(http_retries=0), transport=httpx.MockTransport(handler))
    try:
        context = __import__("app.domain", fromlist=["DikidiContext"]).DikidiContext(
            session="sess-1", social_key="", recaptcha_sitekey=""
        )
        with pytest.raises(SmsCodeInvalid):
            await client.verify_sms_code(context, "0000")
    finally:
        await client.aclose()


async def test_fetch_final_info_builds_result_when_record_response_was_lost() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ru/mobile/ajax/newrecord/final_info/":
            return httpx.Response(
                200,
                json={
                    "error": {"code": 0, "message": None},
                    "data": {
                        "bookings": [
                            {
                                "id": "999",
                                "cost": "1500",
                                "currency": {"abbr": "RUB"},
                                "employees": [{"username": "Анна"}],
                                "services": [{"name": "маникюр"}],
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404, text="not found")

    from app.domain import DikidiContext, Reservation

    slot = datetime(2027, 1, 15, 17, 0, tzinfo=MSK)
    client = DikidiClient(make_settings(), transport=httpx.MockTransport(handler))
    try:
        result = await client.fetch_final_info(
            DikidiContext("sess-1", "", ""),
            Reservation("555", "1001", "1 час", slot),
            fallback_meta={"company_name": "салон", "address": "Москва"},
        )
        assert result is not None
        assert result.record_id == "999"
        assert result.slot == slot
    finally:
        await client.aclose()
