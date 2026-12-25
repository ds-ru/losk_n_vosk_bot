# Развёртывание и эксплуатация

## Площадка

| Параметр | Значение |
|---|---|
| Сервер приложения | `<APP_HOST>`, Docker Engine + Compose |
| Каталог | `/opt/dikidi-booking-bot` |
| Git-хостинг | `<GITLAB_URL>/<group>/dikidi-booking-bot` |
| Бот | `@your_bot` (пример) |
| Пользователь сервера | `deploy` (SSH-ключ `~/.ssh/id_ed25519`) |

## Состав стека

```text
┌────────────────────── docker network dikidi-booking-bot_backend ─────────────────────┐
│                                                                                      │
│  dikidi-booking-bot (python:3.12-slim, uid 10001)                                    │
│      aiogram long polling → HTTP proxy :1080                                         │
│      Dikidi HTTP → напрямую (trust_env=False, без прокси)                            │
│      SQLite + heartbeat → ./data (bind mount)                                       │
│                                                                                      │
│  dikidi-booking-vpn (ghcr.io/xtls/xray-core:latest)                                  │
│      HTTP inbound :1080 → VLESS/REALITY/XHTTP → Telegram                             │
└──────────────────────────────────────────────────────────────────────────────────────┘
```

Порты наружу не публикуются: Telegram-бот сам инициирует long polling, а HTTP-прокси
Xray доступен только контейнерам своей Docker-сети.

## Переменные и секреты

На ВМ:

- `/opt/dikidi-booking-bot/.env` — `0600`, владелец `deploy`;
- `/opt/dikidi-booking-bot/xray/config.json` — `0600`, содержит UUID и REALITY-ключи;
- `/opt/dikidi-booking-bot/.vpn_subscription_url` — `0600`, ссылка на подписку;
- `data/`, `logs/` — принадлежат uid `10001` (пользователь внутри образа бота).

В репозиторий не попадают `.env`, `xray/config.json`, `.vpn_subscription_url`, `data/`,
`logs/`. `.env.example` содержит только имена и примеры.

Шаблон `.env`:

```dotenv
TELEGRAM_BOT_TOKEN=<токен @BotFather>
CLIENT_CHAT_ID=<числовой ID>
ADMIN_CHAT_ID=<числовой ID; можно тот же>
CLIENT_FIRST_NAME=<имя>
CLIENT_LAST_NAME=<фамилия>
CLIENT_PHONE=<телефон цифрами>
INITIAL_LAST_APPOINTMENT_DATE=<YYYY-MM-DD>
DIKIDI_COMPANY_ID=100000
DIKIDI_MASTER_ID=1001
DIKIDI_SERVICE_ID=200001
DIKIDI_REFERENCE_RECORD_ID=
DESIRED_WINDOW_START=16:45
DESIRED_WINDOW_END=17:15
PREFERRED_TIME=17:00
TWOCAPTCHA_API_KEY=<опционально>
```

В Docker Compose дополнительно задаются `TELEGRAM_PROXY=http://vpn:1080`,
`DB_PATH=/app/data/bot.db`, `LOG_DIR=/app/logs`, `HEARTBEAT_PATH=/app/data/heartbeat`,
`TZ=Europe/Moscow`.

## Почему Xray, а не sing-box

Первая попытка использовала `ghcr.io/sagernet/sing-box` с TCP/REALITY-профилями из
подписки. В тестовом окружении TCP-профили не устанавливали соединение
(`context deadline exceeded`), а официальный sing-box 1.14.8 не поддерживает XHTTP:

```text
decode config: outbounds[5].transport: unknown transport type: xhttp
```

Рабочим оказался XHTTP-профиль подписки (REALITY).
`ghcr.io/xtls/xray-core:latest` (26.12.22) поддерживает VLESS + REALITY + XHTTP и
пропускает Telegram через локальный HTTP-прокси. Поэтому VPN-сервис в Compose —
Xray-core, а `scripts/generate_xray_config.py` выбирает XHTTP-профиль (TCP оставлен
резервным для других подписок).

### Генерация конфига

```bash
cd /opt/dikidi-booking-bot
python3 scripts/generate_xray_config.py \
  --url-file .vpn_subscription_url \
  --output xray/config.json
docker compose up -d --force-recreate vpn
```

Скрипт:

1. скачивает подписку с `User-Agent: v2rayNG/1.10.0`;
2. декодирует base64 и разбирает VLESS-ссылки;
3. выбирает XHTTP-профиль (при отсутствии — TCP/REALITY);
4. пишет Xray-конфиг с flat-полями `settings.address/port/id/encryption`
   (Xray 26.12+ удалил `settings.vnext`);
5. задаёт HTTP inbound `0.0.0.0:1080`, routing private → direct, final → proxy;
6. выставляет `chmod 0600`.

Xray-образ стартует от непривилегированного пользователя, поэтому в Compose для него
явно задано `user: "0:0"`: так он может прочитать конфиг с правами `0600`. Риск
ограничен контейнером без опубликованных портов.

### Проверка Telegram через прокси

```bash
docker compose run --rm --no-deps --entrypoint python bot -c \
"import os,urllib.request as u, urllib.error as e; p=os.environ['TELEGRAM_PROXY']; o=u.build_opener(u.ProxyHandler({'http':p,'https':p}));
try: o.open('https://api.telegram.org/bot123:invalid/getMe',timeout=15)
except e.HTTPError as x: print('telegram_reachable',x.code,x.read(80))"
```

Ожидаемо: `telegram_reachable 401 ... Unauthorized` — это значит, что HTTPS до
`api.telegram.org` установлен через Xray. С реальным токеном бот отвечает `getMe` и
начинает polling; в логе появляется `Run polling for bot @your_bot`.

## Запуск и проверка

```bash
cd /opt/dikidi-booking-bot
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 bot
```

Ожидаемые контейнеры:

- `dikidi-booking-vpn` — `Up`;
- `dikidi-booking-bot` — `Up ... (healthy)`.

Диагностика:

```bash
# конфигурация, SQLite, доступ к Dikidi (без записи)
docker compose run --rm --no-deps --entrypoint python bot -m app.cli doctor

# сохранённое состояние без Telegram-токена в выводе
docker compose run --rm --no-deps --entrypoint python bot -m app.cli status

# расписание на дату (read-only)
docker compose run --rm --no-deps --entrypoint python bot -m app.cli schedule --date 2027-03-26

# healthcheck контейнера
docker inspect dikidi-booking-bot --format '{{.State.Health.Status}}'
docker exec dikidi-booking-bot python -m app.cli health
```

`health` проверяет свежесть `data/heartbeat` (обновляется фоновым планировщиком каждые
`SCHEDULER_TICK_SECONDS=5`). Docker HEALTHCHECK делает это каждые 60 с.

## Обновление кода

На рабочей машине:

```powershell
git push origin main
git archive --format=tar.gz -o $env:TEMP\dikidi-booking-bot.tar.gz HEAD
scp -i $env:USERPROFILE\.ssh\id_ed25519 $env:TEMP\dikidi-booking-bot.tar.gz deploy@<APP_HOST>:/opt/dikidi-booking-bot/project.tar.gz
```

На ВМ:

```bash
cd /opt/dikidi-booking-bot
tar -xzf project.tar.gz && rm -f project.tar.gz
docker compose build bot
sudo chown -R 10001:10001 data logs
docker compose up -d --force-recreate bot
docker compose logs --tail=50 bot
```

`docker compose up -d --build` пересоберёт образ, если исходники уже на ВМ. `.env`,
`xray/config.json` и база при обновлении не перезаписываются.

## Резервная копия и логи

SQLite использует WAL. Для согласованной копии лучше:

```bash
docker exec dikidi-booking-bot python -c "import sqlite3; s=sqlite3.connect('/app/data/bot.db'); d=sqlite3.connect('/app/data/backup.db'); s.backup(d); d.close(); s.close()"
cp data/backup.db "/var/backups/dikidi-booking-bot-$(date +%F).db"
```

Логи:

- `docker compose logs -f bot` — stdout контейнера;
- `logs/bot.log` — файл с ротацией 5×10 МБ (владелец uid 10001).

В логах не пишутся токен Telegram, телефон, SMS-код, `session` и VPN UUID. Для
`httpx`/`httpcore`/`aiogram.event` уровень поднят до WARNING, чтобы URL Telegram с
токеном не попадали в DEBUG.

## Публикация

Создайте собственный репозиторий и отправьте нужную ветку:

```bash
git remote add origin <GIT_REPOSITORY_URL>
git push -u origin for_open_repo
```

Для открытой версии используйте ветку `for_open_repo`: она содержит один
обезличенный коммит без истории внутренних итераций. В самом репозитории секретов
нет. `.env`, `xray/config.json`, `.vpn_subscription_url`, `data/` и `logs/` должны
оставаться только на сервере.

## Известные ситуации

| Симптом | Причина / действие |
|---|---|
| `telegram=000`, long polling не стартует | проверьте `dikidi-booking-vpn`: `docker logs dikidi-booking-vpn`; пересоздайте конфиг Xray |
| `ModuleNotFoundError: aiohttp_socks` | образ собран со старым `requirements.txt`; пересоберите `docker compose build bot` |
| `permission denied` у Xray | у сервиса `vpn` должна быть строка `user: "0:0"` в Compose |
| `PermissionError` при записи SQLite/логов | `sudo chown -R 10001:10001 data logs` и перезапуск |
| `chat not found` при отправке | клиент не открыл диалог с ботом; отправьте `/start` в `@your_bot` |
| Dikidi отдаёт 0 слотов на целевую дату | расписание салона ещё не открыто; бот опрашивает каждые 5 мин |
| В логе `Требуется reCAPTCHA` | добавьте `TWOCAPTCHA_API_KEY` в `.env`, `docker compose up -d bot`, затем `/resume` в боте |
| `target_in_past` | целевая пятница прошла; администратор задаёт `/set_last ГГГГ-ММ-ДД` |
| не удалось прочитать `.env` | проверьте владельца/права: `.env` должен быть доступен Docker Compose; не публикуйте его |

## Чек-лист после развёртывания

- `dikidi-booking-vpn` запущен, конфиг XHTTP/REALITY прошёл `xray run -test`;
- Telegram через прокси отвечает (`401 Unauthorized` на заведомо неверный токен,
  значит транспорт работает);
- `dikidi-booking-bot` запущен, healthcheck `healthy`, long polling активен;
- клиент открыл диалог с ботом и получил ответ на `/start`;
- в `/status` отображаются корректные последний визит, целевая дата и окно времени;
- 59 тестов проходят, `ruff` без замечаний.
