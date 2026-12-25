#!/usr/bin/env python3
"""Собирает конфиг Xray-core из VLESS-подписки, не сохраняя ссылку в репозиторий.

Почему Xray, а не sing-box: в проверенной подписке рабочий профиль использует
транспорт XHTTP, которого нет в официальном sing-box 1.14.8. Xray 26.12.22
поддерживает VLESS + REALITY + XHTTP и успешно пропускает Telegram через HTTP-proxy.

Использование:
    VPN_SUBSCRIPTION_URL='https://...' python scripts/generate_xray_config.py
    python scripts/generate_xray_config.py --url-file .vpn_subscription_url
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "v2rayNG/1.10.0"
PRIVATE_NETWORKS = [
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "224.0.0.0/4",
]


class SubscriptionError(RuntimeError):
    pass


def fetch_subscription(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            return response.read().decode("utf-8", errors="replace")
    except Exception as exc:
        raise SubscriptionError(f"не удалось скачать подписку: {type(exc).__name__}") from exc


def decode_subscription(text: str) -> list[str]:
    stripped = text.strip()
    if "://" in stripped:
        lines = stripped.splitlines()
    else:
        padded = stripped + "=" * (-len(stripped) % 4)
        try:
            decoded = base64.b64decode(padded).decode("utf-8", errors="replace")
        except Exception as exc:
            raise SubscriptionError("подписка не похожа ни на base64, ни на список ссылок") from exc
        lines = decoded.splitlines()
    return [line.strip() for line in lines if line.strip()]


def _single(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    return values[0] if values else default


def _build_stream_settings(query: dict[str, list[str]]) -> tuple[str, dict[str, Any], str]:
    transport = _single(query, "type", "tcp").lower() or "tcp"
    security = _single(query, "security", "none").lower()
    stream: dict[str, Any] = {"network": transport}
    if security in {"reality", "tls"}:
        stream["security"] = security
        settings: dict[str, Any] = {}
        sni = _single(query, "sni")
        if sni:
            settings["serverName"] = sni
        fingerprint = _single(query, "fp")
        if fingerprint:
            settings["fingerprint"] = fingerprint
        if security == "reality":
            public_key = _single(query, "pbk")
            if not public_key:
                raise SubscriptionError("в REALITY-профиле нет public key (pbk)")
            settings["publicKey"] = public_key
            settings["shortId"] = _single(query, "sid")
            spider_x = _single(query, "spx")
            if spider_x:
                settings["spiderX"] = spider_x
            stream["realitySettings"] = settings
        else:
            stream["tlsSettings"] = settings
    flow = _single(query, "flow")
    if transport == "tcp" and not flow and "vision" in _single(query, "remarks", "").lower():
        flow = "xtls-rprx-vision"
    if transport == "xhttp":
        xhttp: dict[str, Any] = {
            "path": _single(query, "path", "/"),
            "host": _single(query, "host"),
            "mode": _single(query, "mode", "auto"),
        }
        extra: dict[str, Any] = {}
        raw_extra = _single(query, "extra")
        if raw_extra:
            try:
                parsed_extra = json.loads(raw_extra)
                if isinstance(parsed_extra, dict):
                    extra.update(parsed_extra)
            except ValueError:
                pass
        xhttp["mode"] = _single(query, "mode", str(extra.get("mode") or "auto"))
        extra.pop("mode", None)
        padding = _single(query, "x_padding_bytes")
        if padding:
            extra["xPaddingBytes"] = padding
        if extra:
            xhttp["extra"] = extra
        stream["xhttpSettings"] = xhttp
    elif transport not in {"tcp", "raw", "ws", "grpc", "httpupgrade"}:
        raise SubscriptionError(f"неподдерживаемый транспорт VLESS: {transport}")
    return transport, stream, flow


def _profile(uri: str, index: int) -> tuple[dict[str, Any], str, bool]:
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme.lower() != "vless":
        raise SubscriptionError("поддерживаются только VLESS-ссылки")
    if not parsed.hostname or parsed.port is None:
        raise SubscriptionError("во VLESS-ссылке нет адреса или порта")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    uuid = urllib.parse.unquote(parsed.username or "")
    if not uuid:
        raise SubscriptionError("во VLESS-ссылке нет uuid")
    label = urllib.parse.unquote(parsed.fragment or "")
    # fragments в parse_qs не попадают, но могут содержать слово Vision
    transport, stream, flow = _build_stream_settings(query)
    if transport == "tcp" and not flow and "vision" in label.lower():
        flow = "xtls-rprx-vision"
    settings: dict[str, Any] = {
        "address": parsed.hostname,
        "port": int(parsed.port),
        "id": uuid,
        "encryption": "none",
    }
    if flow and transport in {"tcp", "raw"}:
        settings["flow"] = flow
    outbound: dict[str, Any] = {
        "tag": f"proxy-{index}-{transport}-{parsed.port}",
        "protocol": "vless",
        "settings": settings,
        "streamSettings": stream,
    }
    is_xhttp = transport == "xhttp"
    return outbound, label, is_xhttp


def build_xray_config(links: list[str]) -> dict[str, Any]:
    profiles: list[tuple[dict[str, Any], str, bool]] = []
    for index, link in enumerate(links, start=1):
        parsed = urllib.parse.urlsplit(link)
        if parsed.scheme.lower() != "vless":
            continue
        profiles.append(_profile(link, index))
    if not profiles:
        raise SubscriptionError("в подписке не найдено ни одного VLESS-профиля")
    # В проверенной подписке XHTTP — основной транспорт (порт 8443).
    # TCP/REALITY оставляем как резерв, если XHTTP-профиля нет.
    xhttp_profiles = [item for item in profiles if item[2]]
    chosen = xhttp_profiles[0] if xhttp_profiles else profiles[0]
    proxy = chosen[0]
    proxy["tag"] = "proxy"
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "http-in",
                "listen": "0.0.0.0",
                "port": 1080,
                "protocol": "http",
                "settings": {},
            }
        ],
        "outbounds": [proxy, {"tag": "direct", "protocol": "freedom"}],
        "routing": {
            "domainStrategy": "IPIfNonMatch",
            "rules": [
                {
                    "type": "field",
                    "ip": PRIVATE_NETWORKS,
                    "outboundTag": "direct",
                }
            ],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Сгенерировать xray/config.json из VLESS-подписки")
    parser.add_argument("--url-file", default=".vpn_subscription_url", help="файл с URL подписки")
    parser.add_argument("--output", default="xray/config.json", help="куда записать конфиг")
    args = parser.parse_args()

    url = os.environ.get("VPN_SUBSCRIPTION_URL", "").strip()
    if not url:
        path = Path(args.url_file)
        if path.exists():
            url = path.read_text(encoding="utf-8").strip()
    if not url:
        print(
            "Не задан URL подписки: используйте VPN_SUBSCRIPTION_URL или --url-file",
            file=sys.stderr,
        )
        return 2
    try:
        links = decode_subscription(fetch_subscription(url))
        config = build_xray_config(links)
    except SubscriptionError as exc:
        print(f"Ошибка подписки: {exc}", file=sys.stderr)
        return 2
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(output, 0o600)
    except OSError:
        pass
    stream = config["outbounds"][0]["streamSettings"]
    print(
        f"Готово: {output} (транспорт {stream.get('network')}, "
        f"inbound HTTP :1080)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
