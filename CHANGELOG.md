# Changelog

Формат за [Keep a Changelog](https://keepachangelog.com/uk/1.1.0/), версії за [SemVer](https://semver.org/lang/uk/).

## [1.2.0] — 2026-12-17

### ⚠️ BREAKING
- Нова **обов'язкова** змінна середовища `ALLOWED_CHAT_IDS` (chat_id через кому). Бот відповідає лише цим чатам; оновлення з інших ігнорує й пише `WARNING` з `chat_id`.
- Без `ALLOWED_CHAT_IDS` бот не стартує: `CRITICAL missing required environment variable ALLOWED_CHAT_IDS`, код виходу 2.
- **Перед оновленням до 1.2.0 додай `ALLOWED_CHAT_IDS` у конфіг сервісу** (напр. `EnvironmentFile`). Як дізнатися `chat_id`, описано в `README.md`.

### Змінено
- Стартовий запис у лозі містить `allowed_chat_ids`.

## [1.1.0] — 2026-12-17

### Додано
- `GET /version` на службовому порту: `{"version": "..."}`. Зручно перевіряти, яка версія реально запущена після розгортання.
- Команда `/version` у чаті.

## [1.0.0] — 2026-12-17

### Додано
- Telegram-бот із командами `/start`, `/help`, `/ping`, `/remind`, `/list`, `/cancel`.
- Нагадування в SQLite (`DB_PATH`), фонова розсилка раз на `REMINDER_POLL_SECONDS`, повтор після невдалого надсилання.
- Службовий HTTP-порт: `/health`, `/ready`, `/metrics` (Prometheus).
- JSON-логи у stdout, коректна зупинка за SIGTERM/SIGINT, коди виходу 0/1/2/3.
- Керовані збої через `APP_FAULT`: `slow`, `errors`, `crash`, `leak` (див. `docs/FAULTS.md`).
