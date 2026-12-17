# Збої для практики

> **Відкривай після того, як сам знайдеш причину.**

Керовані збої вмикаються змінною `APP_FAULT` (кілька через кому, напр. `APP_FAULT=slow,leak`). Після зміни перезапусти сервіс. Виправлення завжди однакове: прибрати значення з `APP_FAULT` і перезапустити. Але мета вправи — дійти до цього з симптомів, а не з конфіга.

## `slow` — повільні відповіді

- **Симптом:** бот відповідає із затримкою 2–5 с на кожне повідомлення; кілька повідомлень поспіль накопичуються в черзі.
- **Як помітити:**
  - лог: у записах `update processed` поле `duration_ms` 2000–5000 замість кількох мілісекунд;
  - метрики: швидкість росту `reminderbot_messages_received_total` не змінюється, але користувачі скаржаться; `/ready` і `/health` у нормі, бо процес живий;
  - стартовий запис `starting` містить `"app_fault": ["slow"]`.
- **Як виправити:** прибрати `slow` з `APP_FAULT`, перезапустити.

## `errors` — випадкові внутрішні помилки

- **Симптом:** приблизно кожна п'ята команда отримує відповідь «Внутрішня помилка. Спробуйте пізніше.»
- **Як помітити:**
  - лог: записи `level=ERROR`, `msg=command failed` з полями `command` і `traceback` (`RuntimeError: injected fault: errors`);
  - метрики: `reminderbot_commands_total` росте, а успішних дій (напр. `reminders_pending`) менше, ніж команд `/remind`;
  - `/ready` у нормі.
- **Як виправити:** прибрати `errors` з `APP_FAULT`, перезапустити. У реальному житті — читати traceback і виправляти код.

## `crash` — падіння після 30 оновлень

- **Симптом:** бот працює, а потім зникає; під systemd з `Restart=` перезапускається, і так по колу.
- **Як помітити:**
  - лог: останній запис перед зупинкою `level=CRITICAL`, `msg=injected fault: crash`, `processed_updates: 30`, `exit_code: 1`; `systemctl status` показує `status=1/FAILURE`;
  - метрики: `reminderbot_uptime_seconds` періодично обнуляється, лічильники теж;
  - `/health` і `/ready` на мить недоступні (connection refused), поки процес перезапускається.
- **Як виправити:** прибрати `crash` з `APP_FAULT`, перезапустити.

## `leak` — витік пам'яті

- **Симптом:** пам'ять процесу росте приблизно на 1 МБ на кожне повідомлення й ніколи не звільняється; згодом спрацює OOM killer або `MemoryMax=` у systemd.
- **Як помітити:**
  - метрики: `reminderbot_memory_rss_bytes` росте разом із `reminderbot_messages_received_total`;
  - система: `systemctl status` (рядок `Memory:`), `ps -o rss -p <PID>`, `top`;
  - після OOM: `journalctl -k | grep -i oom` або `oom-kill` у `systemctl status`.
- **Як виправити:** прибрати `leak` з `APP_FAULT`, перезапустити. Тимчасовий захист — `MemoryMax=` в unit-файлі, щоб витік не зачепив інші сервіси.

## Ручні вправи без прапорців

### 1. Немає виходу в інтернет (порт 443)

```bash
sudo ufw deny out 443/tcp
```

- Що побачиш: у лозі `WARNING` `Telegram request failed, retrying` з `kind=network` і `retry_in_s`, що росте (1, 2, 4 … до 60 с). Через те, що `ufw deny` мовчки відкидає пакети, кожна спроба чекає таймауту (~35 с).
- `reminderbot_telegram_api_errors_total{kind="network"}` росте.
- `/health` усе ще 200, а `/ready` стає 503 (`last successful Telegram response was …s ago`) через 120 с після останньої успішної відповіді. Це і є різниця між liveness і readiness.
- Поверни доступ:

  ```bash
  sudo ufw delete deny out 443/tcp
  ```

  Бот сам відновиться після наступної спроби (до 60 с), `/ready` знову 200. Перезапуск не потрібен.

### 2. Хибний токен

Підстав у конфіг сервісу неправильний `BOT_TOKEN` (напр. зміни останню літеру) і перезапусти.

- `journalctl -u reminder-bot -n 20` покаже `CRITICAL` `Telegram rejected the bot token (HTTP 401)` з `exit_code: 3`.
- `systemctl status reminder-bot` покаже `status=3`. Самого токена в лозі не буде.
- Якщо unit має `Restart=always` без `RestartPreventExitStatus=3`, systemd перезапускатиме його марно, доки не впреться в `StartLimitBurst`. Подумай, як це налаштувати.
- Поверни правильний токен і перезапусти.

### 3. Файл із токеном недоступний для користувача сервісу

Зроби файл, звідки береться токен, нечитним для користувача, під яким працює сервіс (напр. `sudo chown root:root /etc/reminder-bot/env && sudo chmod 600 /etc/reminder-bot/env`), і перезапусти.

- Результат залежить від того, **хто читає файл**:
  - `EnvironmentFile=` читає сам systemd від root, тож бот, ймовірно, стартує нормально. Корисний висновок: права на файл захищають його від інших користувачів, але не заважають systemd;
  - якщо файл відсутній, а `EnvironmentFile=` без префікса `-`, unit не стартує взагалі (`Failed to load environment files`);
  - якщо токен читає сам процес (обгортка `BOT_TOKEN=$(cat …)`), змінна буде порожньою: `CRITICAL missing required environment variable BOT_TOKEN`, код виходу 2, а в лозі ще й `Permission denied` від `cat`.
- Перевір права: `namei -l /шлях/до/файлу`, `sudo -u <user> cat /шлях/до/файлу`.
- Поверни права так, щоб файл читали лише root і (за потреби) користувач сервісу, напр. `chmod 640` і група сервісу.
