from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser

import httpx


class CaptchaError(RuntimeError):
    pass


@dataclass(slots=True)
class CaptchaChallenge:
    action_url: str
    hidden_fields: dict[str, str] = field(default_factory=dict)
    pow_source: str = ""
    sitekey: str = ""


class _CaptchaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.action_url: str | None = None
        self.hidden_fields: dict[str, str] = {}
        self.pow_source: str = ""
        self.sitekey: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        data = {name.lower(): (value or "") for name, value in attrs}
        if tag.lower() == "form":
            classes = data.get("class", "").split()
            if "captcha" in classes and data.get("action"):
                self.action_url = html_lib.unescape(data["action"])
        elif tag.lower() == "input":
            name = data.get("name", "")
            if name and data.get("type", "text").lower() == "hidden":
                self.hidden_fields[name] = html_lib.unescape(data.get("value", ""))
            if name == "pow" and data.get("data-pow"):
                self.pow_source = data["data-pow"]
        if "recaptcha" in data.get("class", "").split() and data.get("data-sitekey"):
            self.sitekey = data["data-sitekey"]


def parse_captcha_html(captcha_html: str) -> CaptchaChallenge:
    parser = _CaptchaParser()
    parser.feed(captcha_html)
    if not parser.action_url:
        raise CaptchaError("в HTML капчи не найдена форма с action")
    if not parser.pow_source:
        raise CaptchaError("в HTML капчи не найден data-pow")
    return CaptchaChallenge(
        action_url=parser.action_url,
        hidden_fields=parser.hidden_fields,
        pow_source=parser.pow_source,
        sitekey=parser.sitekey,
    )


def solve_pow(source: str, max_iterations: int = 1_000_000) -> str:
    """Proof-of-work из sw.sms.getPow: md5(head + index + tail) == hash."""
    parts = source.split(":")
    if len(parts) != 5:
        raise CaptchaError("data-pow имеет неожиданный формат")
    head, tail, target_hash, timestamp, sign = parts
    prefix = (head + "%d" + tail).encode("utf-8")
    for index in range(1, max_iterations + 1):
        candidate = prefix % index
        if hashlib.md5(candidate).hexdigest() == target_hash:
            return ":".join((str(index), head, tail, target_hash, timestamp, sign))
    raise CaptchaError("не удалось вычислить proof-of-work за допустимое число попыток")


class TwoCaptchaSolver:
    """Минимальный клиент 2Captcha-совместимого API для reCAPTCHA v2."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://2captcha.com",
        *,
        poll_interval: float = 5.0,
        timeout: int = 180,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.poll_interval = poll_interval
        self.timeout = timeout

    async def solve_recaptcha(
        self, sitekey: str, page_url: str, *, client: httpx.AsyncClient
    ) -> str:
        if not self.api_key:
            raise CaptchaError("TWOCAPTCHA_API_KEY не задан")
        try:
            response = await client.post(
                f"{self.base_url}/in.php",
                data={
                    "key": self.api_key,
                    "method": "userrecaptcha",
                    "googlekey": sitekey,
                    "pageurl": page_url,
                    "json": "1",
                },
            )
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CaptchaError(f"сервис решения капчи недоступен: {type(exc).__name__}") from exc
        if int(payload.get("status", 0)) != 1:
            raise CaptchaError(f"сервис решения капчи отклонил задачу: {payload.get('request')}")
        task_id = str(payload["request"])

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll_interval)
            try:
                response = await client.get(
                    f"{self.base_url}/res.php",
                    params={
                        "key": self.api_key,
                        "action": "get",
                        "id": task_id,
                        "json": "1",
                    },
                )
                payload = response.json()
            except (httpx.HTTPError, ValueError):
                continue
            if int(payload.get("status", 0)) == 1:
                token = str(payload.get("request") or "")
                if not token:
                    raise CaptchaError("сервис решения капчи вернул пустой токен")
                return token
            request = str(payload.get("request") or "")
            if request and request != "CAPCHA_NOT_READY":
                raise CaptchaError(f"сервис решения капчи вернул ошибку: {request}")
        raise CaptchaError("истёк таймаут ожидания решения reCAPTCHA")
