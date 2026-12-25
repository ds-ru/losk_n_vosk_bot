from __future__ import annotations

import base64
from urllib.parse import quote

from scripts.generate_xray_config import (
    SubscriptionError,
    build_xray_config,
    decode_subscription,
)

UUID = "00000000-0000-4000-8000-000000000001"


def make_xhttp_uri() -> str:
    extra = quote('{"mode":"stream-one","xPaddingBytes":"100-1000"}')
    return (
        f"vless://{UUID}@rf.example.test:8443?"
        "encryption=none&security=reality&sni=sni.example.test&fp=firefox"
        "&pbk=PUBLIC_KEY_FOR_TEST&sid=12345678&spx=%2Ftest-spx"
        "&type=xhttp&path=%2Ftest-path&mode=stream-one"
        f"&extra={extra}#VLESS-XHTTP-Reality-8443"
    )


def make_tcp_uri() -> str:
    return (
        f"vless://{UUID}@rf.example.test:443?"
        "encryption=none&security=reality&sni=www.example.com&fp=firefox"
        "&pbk=PUBLIC_KEY_FOR_TEST&sid=abcd&type=tcp#VLESS-TCP-Reality-Vision-443"
    )


def test_decode_subscription_supports_base64_and_plain_links() -> None:
    text = "\n".join([make_xhttp_uri(), make_tcp_uri()])
    encoded = base64.b64encode(text.encode()).decode().rstrip("=")
    assert decode_subscription(encoded) == [make_xhttp_uri(), make_tcp_uri()]
    assert decode_subscription(text) == [make_xhttp_uri(), make_tcp_uri()]


def test_build_xray_config_prefers_working_xhttp_profile() -> None:
    config = build_xray_config([make_tcp_uri(), make_xhttp_uri()])
    assert [out["tag"] for out in config["outbounds"]] == ["proxy", "direct"]
    proxy = config["outbounds"][0]
    # Xray 26.12+ требует плоские поля вместо устаревшего vnext.
    assert "vnext" not in proxy["settings"]
    assert proxy["settings"] == {
        "address": "rf.example.test",
        "port": 8443,
        "id": UUID,
        "encryption": "none",
    }
    stream = proxy["streamSettings"]
    assert stream["network"] == "xhttp"
    assert stream["security"] == "reality"
    xhttp = stream["xhttpSettings"]
    assert xhttp["path"] == "/test-path"
    assert xhttp["mode"] == "stream-one"
    assert xhttp["extra"]["xPaddingBytes"] == "100-1000"
    reality = stream["realitySettings"]
    assert reality["serverName"] == "sni.example.test"
    assert reality["fingerprint"] == "firefox"
    assert reality["publicKey"] == "PUBLIC_KEY_FOR_TEST"
    assert reality["shortId"] == "12345678"
    assert reality["spiderX"] == "/test-spx"


def test_build_xray_config_falls_back_to_tcp_vision() -> None:
    config = build_xray_config([make_tcp_uri()])
    proxy = config["outbounds"][0]
    assert proxy["streamSettings"]["network"] == "tcp"
    assert proxy["settings"]["flow"] == "xtls-rprx-vision"
    assert proxy["settings"]["port"] == 443
    assert "xhttpSettings" not in proxy["streamSettings"]


def test_config_has_http_proxy_inbound_and_private_networks_direct() -> None:
    config = build_xray_config([make_xhttp_uri()])
    inbound = config["inbounds"][0]
    assert inbound["protocol"] == "http"
    assert inbound["port"] == 1080
    assert inbound["listen"] == "0.0.0.0"
    rule = config["routing"]["rules"][0]
    assert rule["outboundTag"] == "direct"
    assert "192.168.0.0/16" in rule["ip"]
    assert "127.0.0.0/8" in rule["ip"]


def test_build_xray_config_rejects_non_vless_subscription() -> None:
    try:
        build_xray_config(["trojan://password@example.test:443#node"])
    except SubscriptionError as exc:
        assert "VLESS" in str(exc)
    else:
        raise AssertionError("ожидалась ошибка SubscriptionError")
