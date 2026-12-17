# Changelog

Формат за [Keep a Changelog](https://keepachangelog.com/uk/1.1.0/), версії за [SemVer](https://semver.org/lang/uk/).

## [1.0.0] — 2026-12-17

### Додано
- Telegram-бот із командами `/start`, `/help`, `/ping`, `/remind`, `/list`, `/cancel`.
- Нагадування в SQLite (`DB_PATH`), фонова розсилка раз на `REMINDER_POLL_SECONDS`, повтор після невдалого надсилання.
- Службовий HTTP-порт: `/health`, `/ready`, `/metrics` (Prometheus).
- JSON-логи у stdout, коректна зупинка за SIGTERM/SIGINT, коди виходу 0/1/2/3.
- Керовані збої через `APP_FAULT`: `slow`, `errors`, `crash`, `leak` (див. `docs/FAULTS.md`).
