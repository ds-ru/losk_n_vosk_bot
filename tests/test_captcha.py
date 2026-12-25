from __future__ import annotations

import hashlib

import pytest

from app.captcha import CaptchaError, parse_captcha_html, solve_pow

CAPTCHA_HTML = """
<form action="https://sms.dikidi.ru/api/sms/recaptcha/?key=test-key&amp;lang=ru&amp;session=abc%3A1"
      method="post" class="captcha" data-perform="sw.sms.recaptcha(this)">
    <input type="hidden" name="token"/>
    <input type="hidden" name="pow" data-pow="HEAD:TAIL:HASH:123.45:SIGN"/>
    <div class="form-group recaptcha" data-sitekey="site-key-123"></div>
</form>
"""


def test_parse_captcha_form_unescapes_url_and_extracts_fields() -> None:
    challenge = parse_captcha_html(CAPTCHA_HTML)
    assert challenge.action_url == (
        "https://sms.dikidi.ru/api/sms/recaptcha/?key=test-key&lang=ru&session=abc%3A1"
    )
    assert challenge.hidden_fields["token"] == ""
    assert "pow" in challenge.hidden_fields
    assert challenge.pow_source == "HEAD:TAIL:HASH:123.45:SIGN"
    assert challenge.sitekey == "site-key-123"


def test_parse_broken_captcha_raises() -> None:
    with pytest.raises(CaptchaError):
        parse_captcha_html("<div>ничего нет</div>")


def test_solve_pow_finds_same_token_as_browser_script() -> None:
    head, tail, index = "head", "tail", 12345
    target_hash = hashlib.md5(f"{head}{index}{tail}".encode()).hexdigest()
    source = f"{head}:{tail}:{target_hash}:1798056540.1473:signature"
    token = solve_pow(source)
    parts = token.split(":")
    assert len(parts) == 6
    assert parts[0] == str(index)
    assert parts[1:] == [head, tail, target_hash, "1798056540.1473", "signature"]


def test_solve_pow_rejects_malformed_or_unsolvable_source() -> None:
    with pytest.raises(CaptchaError):
        solve_pow("too:few:parts")
    with pytest.raises(CaptchaError):
        solve_pow("a:b:00000000000000000000000000000000:1:2", max_iterations=5)
