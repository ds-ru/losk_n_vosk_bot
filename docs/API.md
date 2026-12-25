# HTTP-контракт Dikidi

Клиент `app/dikidi.py` воспроизводит последовательность запросов мобильного сайта
Dikidi. В примерах используются идентификаторы салона `100000`, мастера `1001` и
услуги `200001`; замените их на значения своего салона. Запросы идут на
`https://dikidi.ru` (базовый URL настраивается `DIKIDI_BASE_URL`), SMS-проверка — на
`https://sms.dikidi.ru`.

## Общие правила

- `User-Agent` — обычный браузерный; `Accept-Language: ru-RU,ru;q=0.9`.
- Для JSON/AJAX-запросов: `X-Requested-With: XMLHttpRequest`, `Referer:
  https://dikidi.ru/ru/mobile/newrecord/`, `Accept: application/json, text/javascript, */*; q=0.01`.
- Для GET страницы `/ru/mobile/newrecord/` заголовок `X-Requested-With` **не**
  отправляется: с ним Dikidi отдаёт HTTP 200 и пустое тело.
- Dikidi привязывает шаги к `session` (непрозрачная строка сессии), которую нужно
  передавать в query/форме, и к cookies (`lang`, `cid`, `cookie_name`). `httpx`-клиент
  хранит cookies, а `BookingService` сериализует их в SQLite, чтобы пережить рестарт.
- Ошибки: `{"error":{"code":0,"message":null}}` — успех; `code != 0` или непустой
  `message` — ошибка. В `check` поле `error` может быть числом `0`; в `check_code`
  ошибка выражается `status != "ok"`.
- Значения времени в ответах трактуются как локальное время салона (`Europe/Moscow`).

Все запросы ниже, кроме отмеченных, идемпотентны и могут ретраиться при сетевых
ошибках/HTTP 429/5xx с задержкой `HTTP_RETRY_BACKOFF_SECONDS * 2^(attempt-1)`.
`time_reservation`, `send_code`, `record` не повторяются автоматически.

## 1. Страница записи и сессия

```http
GET /ru/mobile/newrecord/?company=100000&service_id%5B%5D=200001&master_id=1001&record_id=9000000001
```

Параметр `record_id` — референс из ручной ссылки; он передаётся в расписание как
контекст, но правило «третья неделя» обеспечивает сам бот (Dikidi его не проверяет).

Из HTML извлекаются:

- `"client":{...,"session":"<session>"}` → `DikidiContext.session`;
- `"social":{"key":""}` → `social_key` (в примере пустой);
- `"reCAPTCHA":"<RECAPTCHA_SITEKEY>"` → sitekey для капчи.

Ответ также устанавливает cookies; их набор сохраняется в состоянии бота. Если
сессия не найдена, выбрасывается `DikidiProtocolError`, ошибка пишется в лог.

## 2. Свободные даты и время

```http
GET /ru/mobile/ajax/newrecord/get_datetimes/?company_id=100000&date=2027-03-05&service_id%5B%5D=200001&master_id=1001&with_first=false&day_month=&record_id=9000000001
```

Ключевые поля ответа:

```json
{
  "error": {"code": 0, "message": null},
  "data": {
    "company": {"name": "Салон «Пример»", "address": "Москва, ул. Примерная, 1", "currency_abbr": "RUB"},
    "masters": {"1001": {"username": "Анна", "cost": "1500.00", "time": "60", "service_name": "маникюр..."}},
    "dates_true": ["2027-03-05", "2027-03-09"],
    "times": {"1001": ["2027-03-05 08:45:00", "2027-03-05 17:00:00"]}
  }
}
```

Бот берёт **только** `data.times[master_id]` для запрошенной даты. `dates_true` —
подсказка виджета, по ней запись не выбирается. Пример ручного ответа Dikidi на
10.03.2027 (`17:45`, `19:30`) не проходит фильтр окна 16:45–17:15 — это ожидаемо.

## 3. Удержание слота

```http
GET /ru/ajax/newrecord/time_reservation/?company_id=100000&master_id=1001&services_id%5B%5D=200001&time=2027-03-05+17%3A00%3A00&action_source=direct_link&session=<session>
```

Обратите внимание на имя параметра: здесь `services_id[]` (во множественном числе), в
`get_datetimes` — `service_id[]`.

Успех:

```json
{"record_id": 9000000002, "master_id": "1001", "duration_string": "1 час"}
```

`record_id` — идентификатор временного удержания (не окончательная запись). Если
`record_id` отсутствует или пришла ошибка — `SlotUnavailable`; бот не считает это
сбоем связи и повторяет опрос через 60 секунд.

Снятие удержания (отказ, таймаут, ошибка на этапе `check`/`send_code`/`record`):

```http
GET /ru/ajax/newrecord/time_reservation_clear/?session=...&social_key=
```

## 4. Проверка контактов и способов подтверждения

```http
POST /ru/mobile/newrecord/check/?company=100000&session=...&social_key=
Content-Type: application/x-www-form-urlencoded
```

Форма:

| Поле | Значение |
|---|---|
| `company` | `100000` |
| `type` | `normal` |
| `session`, `social_key` | из контекста |
| `share_id` | `0` |
| `phone` | телефон цифрами, например `79990000000` |
| `first_name`, `last_name` | имя и фамилия клиента |
| `remind`, `comments`, `promocode_appointment_id` | пустые строки |

Ответ (сокращённо):

```json
{
  "error": 0,
  "sms": 1, "telegram": 0, "push": 0, "captcha": 0,
  "acquiring": 0, "acquiring_amount": "0", "acquiring_link": "",
  "total_cost_records": 1500, "company_currency": "RUB",
  "cancellation": {"...": "..."},
  "warning": {"...": "..."}
}
```

`sms=1` означает, что доступно SMS-подтверждение. Если `acquiring_amount > 0` или в
`acquiring_type` есть `prepay`, автоматическая запись останавливается: бот не платит
и не подтверждает предоплату.

## 5. Отправка SMS и reCAPTCHA

```http
GET /ru/ajax/newrecord/send_code/?company_id=100000&name=...&first_name=...&last_name=...&phone=79990000000&action_source=direct_link&session=...&push=0&telegram=0
```

Возможные ответы:

1. `{"status":"success"}` или `{"completed":{...}}` **без** поля `captcha` — SMS отправлено.
2. `{"status":"error","info":"..."}` — явная ошибка Dikidi.
3. `{"captcha":"<form ...>...</form>", "completed":{...}}` — требуется reCAPTCHA.
   **Наличие `captcha` важнее `completed`**: в ручном проходе Dikidi возвращал оба
   поля, но `completed` — лишь текст, который показывается после проверки.

### 5.1. Разбор капчи

HTML-форма содержит:

- `action` — абсолютный URL вида
  `https://sms.dikidi.ru/api/sms/recaptcha/?key=...&lang=ru&session=...`;
- скрытые поля `token` и `pow`;
- `data-pow="head:tail:hash:time:sign"` у `input[name=pow]`;
- `[data-sitekey]` у блока `.recaptcha`.

Proof-of-work из `sw.sms.getPow`:

```text
найти index от 1 до 1 000 000, для которого
md5(head + str(index) + tail) == hash
pow_token = f"{index}:{head}:{tail}:{hash}:{time}:{sign}"
```

Токен reCAPTCHA получается у Google виджетом в браузере. Автоматически бот может
запросить его через 2Captcha-совместимый API, если задан `TWOCAPTCHA_API_KEY`
(`in.php` с `method=userrecaptcha`, `googlekey`, `pageurl`, затем `res.php` с
`action=get`). После получения обоих значений бот делает:

```http
POST <action из HTML-формы>
Content-Type: application/x-www-form-urlencoded

token=<recaptcha>&pow=<index:head:tail:hash:time:sign>
```

и опрашивает:

```http
GET https://sms.dikidi.ru/api/sms/check/?session=...
```

до `data.success == 1` (по умолчанию до 10 попыток с интервалом 3 с). Только после
этого SMS считается отправленным.

Если ключа решателя нет, бот:

- освобождает слот через `time_reservation_clear`;
- переходит в `paused`, `pause_reason=captcha_required`;
- присылает администратору сообщение с просьбой добавить `TWOCAPTCHA_API_KEY` и
  выполнить `/resume`. Обход капчи без ключа не выполняется.

## 6. Проверка SMS-кода

```http
GET /ru/ajax/newrecord/check_code/?company_id=100000&phone=79990000000&code=1234&action_source=direct_link&session=...
```

Ответ `{"status":"ok"}` — код верный. Иначе бот выбрасывает `SmsCodeInvalid`, считает
попытку (по умолчанию до 5) и просит клиента прислать код ещё раз. При превышении
лимита удержание освобождается, фаза переходит в `paused`.

## 7. Создание записи

```http
POST /ru/ajax/newrecord/record/?company_id=100000&session=...&social_key=&action=sms_continue_1&unique_num=1
Content-Type: application/x-www-form-urlencoded
```

Форма:

| Поле | Значение |
|---|---|
| `type` | `normal` |
| `name`, `first_name`, `last_name`, `phone` | данные клиента |
| `code` | проверенный SMS-код |
| `comments` | пустая строка |
| `is_show_all_times` | `3` |
| `captcha_token` | пустая строка (reCAPTCHA решается только для SMS) |
| `action_source` | `direct_link` |
| `session`, `social_key` | из контекста |
| `active_cart_id`, `active_method` | `0` |
| `agreement` | `1` — согласие с условиями, подтверждённое одобрением клиента |

`unique_num` — монотонный счётчик попыток подтверждения в рамках процесса.
`action` — `info_continue_1` для пути без SMS или `sms_continue_1` после SMS.

Успех содержит `bookings` — непустой массив записей:

```json
{
  "error": 0,
  "bookings": [
    {"id": "1223090000", "time": "2027-03-05 17:00:00", "cost": "1500", "currency": {"abbr": "RUB"},
     "company": {"name": "Салон «Пример»", "address": "Москва, ..."},
     "employees": [{"username": "Анна"}], "services": [{"name": "..."}]}
  ]
}
```

Если `bookings` пуст или пришла ошибка, запись не создана; бот освобождает удержание
и возвращается к наблюдению. Если ответ потерян из-за сети/5xx, вызывается
`final_info` (ниже), чтобы не делать повторный `record` вслепую и не создать дубль.

## 8. Проверка результата после потерянного ответа

```http
GET /ru/mobile/ajax/newrecord/final_info/?company_id=100000&record_id=<id удержания>&session=...
```

Бот ищет `data.bookings[0]`. Если запись найдена — фиксирует успех с её `id`. Если нет
— переводит бота в `paused` (`confirm_uncertain`) и уведомляет администратора:
требуется ручная проверка Dikidi, автоматический повтор может создать дубль.

## 9. Ретраи и коды ошибок

| Ситуация | Исключение | Поведение |
|---|---|---|
| сеть/таймаут | `DikidiTransportError` | ретрай для идемпотентных; иначе алерт/пауза |
| HTTP 429/5xx | `DikidiHttpError(retryable=True)` | ретрай с backoff, если операция идемпотентна |
| HTTP 4xx | `DikidiHttpError` | без повтора, ошибка в лог |
| `error.code != 0` | `DikidiApiError` | сообщение в лог, ветка ошибки операции |
| слот занят | `SlotUnavailable` | не ошибка связи; повтор опроса через 60 с |
| нужна капча | `CaptchaRequired` | решатель или `paused/captcha_required` |
| неверный код | `SmsCodeInvalid` | попытка++, сообщение клиенту |
| неожиданный JSON | `DikidiProtocolError` | ошибка в лог, backoff/пауза |

## Проверка на тестовом стенде

Во время разработки выполнялись read-only запросы `get_datetimes` и безопасный цикл
на тестовом свободном слоте:

- `time_reservation` возвращал `record_id` и `duration_string`;
- `check` возвращал `sms=true, prepay=false, total=1500 RUB`;
- `time_reservation_clear` освобождал слот.

Реальная запись не создавалась, SMS не отправлялось. Идентификаторы, даты, название
салона, имена и телефон в открытой версии заменены примерами.
