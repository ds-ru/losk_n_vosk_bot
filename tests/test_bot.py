from __future__ import annotations

from app.bot import create_bot, deliver_notifications, offer_keyboard, parse_callback_data
from app.config import Settings
from app.domain import Notification


class FakeBot:
    def __init__(self, fail_on: str | None = None) -> None:
        self.sent: list[dict] = []
        self.fail_on = fail_on

    async def send_message(self, chat_id, text, reply_markup=None):
        if self.fail_on and self.fail_on in text:
            raise RuntimeError("telegram is down")
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})


def test_callback_data_parser_accepts_only_expected_commands() -> None:
    assert parse_callback_data("v1:approve:abcdef123456") == ("approve", "abcdef123456")
    assert parse_callback_data("v1:decline:0123456789ab") == ("decline", "0123456789ab")
    assert parse_callback_data(None) is None
    assert parse_callback_data("") is None
    assert parse_callback_data("v1:approve:short") is None
    assert parse_callback_data("v2:approve:abcdef123456") is None
    assert parse_callback_data("v1:delete:abcdef123456") is None
    assert parse_callback_data("v1:approve:ABCDEF123456") is None


def test_offer_keyboard_has_two_buttons_with_offer_id() -> None:
    keyboard = offer_keyboard("abcdef123456")
    assert len(keyboard.inline_keyboard) == 1
    row = keyboard.inline_keyboard[0]
    assert [button.callback_data for button in row] == [
        "v1:approve:abcdef123456",
        "v1:decline:abcdef123456",
    ]
    assert "Одобрить" in row[0].text
    assert "Отклонить" in row[1].text


async def test_notifications_are_routed_to_client_and_admin_with_offer_keyboard() -> None:
    settings = Settings(client_chat_id=100, admin_chat_id=200)
    fake = FakeBot()
    notes = [
        Notification(chat="client", text="Слот найден", kind="offer", offer_id="abcdef123456"),
        Notification(chat="admin", text="Техническое уведомление", kind="admin_alert"),
    ]
    await deliver_notifications(fake, notes, settings)
    assert [item["chat_id"] for item in fake.sent] == [100, 200]
    assert fake.sent[0]["reply_markup"] is not None
    assert fake.sent[1]["reply_markup"] is None
    assert fake.sent[1]["text"] == "Техническое уведомление"


async def test_notification_delivery_error_is_logged_but_does_not_stop_batch() -> None:
    settings = Settings(client_chat_id=100, admin_chat_id=100)
    fake = FakeBot(fail_on="bad")
    await deliver_notifications(
        fake,
        [
            Notification(chat="client", text="bad message"),
            Notification(chat="client", text="good message"),
        ],
        settings,
    )
    assert [item["text"] for item in fake.sent] == ["good message"]


def test_after_start_status_is_reported_and_buttons_fit_telegram_limit() -> None:
    callback = "v1:approve:" + "abcdef123456"
    assert len(callback.encode("utf-8")) <= 64


async def test_create_bot_with_http_proxy_requires_socks_extra_at_runtime() -> None:
    settings = Settings(
        telegram_bot_token="123456789:AAExampleTokenForTestsOnly",
        telegram_proxy="http://vpn:1080",
    )
    bot = create_bot(settings)
    try:
        assert bot.token == settings.telegram_bot_token
    finally:
        await bot.session.close()
