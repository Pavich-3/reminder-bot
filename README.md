# reminder-bot

Навчальний сервіс, створений за допомогою AI: Telegram-бот, який нагадує про справи. Він використовується як ціль для розгортання під час навчання DevOps: його ставлять на Ubuntu-VM під systemd, оновлюють за Git-тегами, моніторять і діагностують збої. Це не продакшен-код, але поводиться як реальний сервіс: фоновий процес, база SQLite, секретний токен, залежність від зовнішнього API, службові адреси для перевірки.

- Python 3.10+ (Ubuntu 22.04 і 24.04), лише стандартна бібліотека, жодних `pip install`.
- Один файл `bot.py`, тести в `tests/`.
- Керовані збої для практики діагностики: [`docs/FAULTS.md`](docs/FAULTS.md).

## Команди бота

| Команда | Що робить |
|---|---|
| `/start`, `/help` | Короткий опис |
| `/ping` | `pong` і версія |
| `/version` | Версія бота (з 1.1.0) |
| `/remind <час> <текст>` | Нагадування, напр. `/remind 10m купити хліб`. Одиниці `s`, `m`, `h`, `d`, максимум 7 днів |
| `/list` | Активні нагадування цього чату з номерами |
| `/cancel <номер>` | Скасувати своє нагадування |

## Створити бота й дізнатися `chat_id`

1. У Telegram відкрий [@BotFather](https://t.me/BotFather), надішли `/newbot`, вкажи назву й username (має закінчуватися на `bot`).
2. BotFather видасть токен вигляду `123456789:AA...`. Це секрет: не коміть його, не вставляй у чати й скріншоти. Якщо токен витік, у BotFather зроби `/revoke`.
3. Напиши своєму боту будь-яке повідомлення.
4. Дізнайся `chat_id` одним зі способів:
   - Поки бот **не запущений**, виконай (токен потрапить в історію shell, тому почни команду з пробілу або потім почисти історію):
     ```bash
     curl -s "https://api.telegram.org/bot$BOT_TOKEN/getUpdates" | python3 -m json.tool
     ```
     Шукай `"chat": {"id": ...}`.
   - Або запусти бота й надішли `/ping`: у лозі буде запис `update processed` з полем `chat_id`. З версії 1.2.0 повідомлення з чату, якого немає в `ALLOWED_CHAT_IDS`, дає `WARNING ignoring update from chat not in ALLOWED_CHAT_IDS` теж із `chat_id`; щоб бот узагалі стартував, можна тимчасово вказати будь-яке число.

**Staging і production — це окремі боти з окремими токенами.** Telegram віддає оновлення лише одному процесу з `getUpdates`: якщо два сервери працюють з одним токеном, вони заважають один одному (помилка 409 Conflict) і крадуть повідомлення. До того ж окремий токен означає, що витік зі staging не зачепить production.

> **Оновлення до 1.2.0:** з цієї версії обов'язкова змінна `ALLOWED_CHAT_IDS`. Додай її в конфіг сервісу **до** оновлення, інакше бот завершиться з `CRITICAL missing required environment variable ALLOWED_CHAT_IDS` і кодом виходу 2. Див. [`CHANGELOG.md`](CHANGELOG.md).

## Запуск

```bash
cp .env.example .env      # заповни BOT_TOKEN і ALLOWED_CHAT_IDS
set -a; . ./.env; set +a
python3 bot.py
```

Процес працює на передньому плані, пише JSON-рядки у stdout і зупиняється за `Ctrl+C` або SIGTERM.

## Змінні середовища

| Змінна | За замовчуванням | Опис |
|---|---|---|
| `BOT_TOKEN` | — (обов'язкова) | Токен від BotFather. Без неї: CRITICAL і код виходу 2 |
| `ALLOWED_CHAT_IDS` | — (обов'язкова з 1.2.0) | chat_id через кому, напр. `123456789,-1001234567890`. Бот відповідає лише цим чатам, решту ігнорує з `WARNING`. Без неї: CRITICAL і код виходу 2 |
| `HOST` | `127.0.0.1` | Адреса службового HTTP-порту |
| `PORT` | `8000` | Службовий HTTP-порт |
| `DB_PATH` | `./data/reminders.db` | Файл SQLite; каталог створюється автоматично |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `REMINDER_POLL_SECONDS` | `5` | Як часто шукати нагадування, яким настав час |
| `TELEGRAM_API_BASE` | `https://api.telegram.org` | Адреса Bot API (тести підставляють фейковий сервер) |
| `APP_FAULT` | порожньо | Керовані збої: `slow`, `errors`, `crash`, `leak` через кому |

Версія береться з файлу `VERSION`.

## Службові адреси

```bash
curl -i http://127.0.0.1:8000/health    # 200 {"status":"ok"} — процес живий
curl -s http://127.0.0.1:8000/version   # {"version":"1.1.0"} — яка версія запущена (з 1.1.0)
curl -i http://127.0.0.1:8000/ready     # 200, якщо база працює і Telegram відповідав < 120 с тому; інакше 503 з причиною
curl -s http://127.0.0.1:8000/metrics   # метрики Prometheus з префіксом reminderbot_
```

Метрики: `reminderbot_messages_received_total`, `reminderbot_commands_total{command}`, `reminderbot_reminders_sent_total`, `reminderbot_reminders_pending`, `reminderbot_telegram_api_errors_total{kind}` (`network`, `rate_limit`, `unauthorized`, `other`), `reminderbot_uptime_seconds`, `reminderbot_memory_rss_bytes` (з `/proc/self/status`, на macOS 0), `reminderbot_build_info{version}`.

Запити до `/health`, `/ready`, `/metrics` пишуться в лог лише на рівні `DEBUG`.

## Логи

Кожен рядок stdout — JSON з полями `ts`, `level`, `msg` і додатковими. Під systemd їх збирає journald:

```bash
journalctl -u reminder-bot -o cat | jq -r '"\(.ts) \(.level) \(.msg)"'   # jq: sudo apt install jq
```

Токен у логи не потрапляє: якщо він випадково опиниться в тексті, його замінить `***`.

## Коди виходу

| Код | Причина |
|---|---|
| 0 | Нормальна зупинка (SIGTERM, SIGINT) |
| 1 | Службовий порт зайнятий або аварія (у т.ч. `APP_FAULT=crash`) |
| 2 | Помилка конфігурації (немає `BOT_TOKEN` чи `ALLOWED_CHAT_IDS`, невірне число тощо) |
| 3 | Telegram відхилив токен (HTTP 401) |

Порада для unit-файлу: коди 2 і 3 не виправляться перезапуском, тож їх варто виключити з автоматичного рестарту (`RestartPreventExitStatus=`).

## Тести

Тести не ходять у мережу: вони піднімають локальний фейковий Telegram API і запускають `bot.py` як окремий процес.

```bash
python3 -m unittest discover -s tests -v
```

## Версії

| Версія | Що змінилось | Що потрібно при оновленні |
|---|---|---|
| 1.0.0 | Перший реліз | — |
| 1.1.0 | `GET /version` і команда `/version` | Нічого, сумісне оновлення |
| 1.2.0 | **BREAKING:** бот відповідає лише чатам з `ALLOWED_CHAT_IDS` | **Спершу додай `ALLOWED_CHAT_IDS`**, інакше сервіс не стартує (код 2) |

Детальніше: [`CHANGELOG.md`](CHANGELOG.md).

## Ліцензія

MIT, див. [`LICENSE`](LICENSE).
