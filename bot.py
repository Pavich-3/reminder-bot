#!/usr/bin/env python3
"""Reminder bot: a training Telegram service used as a deployment target."""

import datetime
import functools
import http.client
import json
import os
import random
import re
import signal
import sqlite3
import sys
import threading
import time
import traceback
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
FAULTS = {"slow", "errors", "crash", "leak"}
LONG_POLL_SECONDS = 25
READY_MAX_AGE_SECONDS = 120
MAX_BACKOFF_SECONDS = 60
CRASH_AFTER_UPDATES = 30
MAX_DELAY_SECONDS = 7 * 86400
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
COMMANDS = ("start", "help", "ping", "version", "remind", "list", "cancel")
QUIET_PATHS = ("/health", "/ready", "/metrics")

HELP_TEXT = (
    "Я нагадую про справи.\n"
    "/remind <час> <текст> — нагадати, напр. /remind 10m купити хліб "
    "(одиниці s, m, h, d; максимум 7d)\n"
    "/list — активні нагадування\n"
    "/cancel <номер> — скасувати нагадування\n"
    "/ping — перевірити, що бот живий\n"
    "/version — версія бота"
)
REMIND_HINT = "Формат: /remind <час> <текст>, напр. /remind 10m купити хліб. Одиниці: s, m, h, d; максимум 7d."
CANCEL_HINT = "Формат: /cancel <номер>. Номери показує /list."
STORE_DOWN = "Тимчасово не можу зберегти чи прочитати нагадування. Спробуйте пізніше."
INTERNAL_ERROR = "Внутрішня помилка. Спробуйте пізніше."


def read_version():
    try:
        with open(os.path.join(BASE_DIR, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


VERSION = read_version()


class Logger:
    """Writes one JSON object per line to stdout and masks registered secrets."""

    def __init__(self):
        self.level = LEVELS["INFO"]
        self.secrets = []
        self.lock = threading.RLock()

    def log(self, level, msg, **fields):
        if LEVELS[level] < self.level:
            return
        ts = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
        record = {"ts": ts.replace("+00:00", "Z"), "level": level, "msg": msg, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        for secret in self.secrets:
            line = line.replace(secret, "***")
        with self.lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    debug = functools.partialmethod(log, "DEBUG")
    info = functools.partialmethod(log, "INFO")
    warning = functools.partialmethod(log, "WARNING")
    error = functools.partialmethod(log, "ERROR")
    critical = functools.partialmethod(log, "CRITICAL")


log = Logger()


class ConfigError(Exception):
    pass


def load_config(env):
    """Build the settings object from environment variables."""
    token = env.get("BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("missing required environment variable BOT_TOKEN")
    try:
        port = int(env.get("PORT", "8000"))
        poll_seconds = float(env.get("REMINDER_POLL_SECONDS", "5"))
    except ValueError as e:
        raise ConfigError(f"invalid numeric setting: {e}") from None
    if not 0 < port < 65536:
        raise ConfigError(f"PORT out of range: {port}")
    if poll_seconds <= 0:
        raise ConfigError("REMINDER_POLL_SECONDS must be positive")
    log_level = env.get("LOG_LEVEL", "INFO").strip().upper()
    if log_level not in LEVELS:
        raise ConfigError(f"unknown LOG_LEVEL {log_level!r}, expected one of {', '.join(LEVELS)}")
    allowed = env.get("ALLOWED_CHAT_IDS", "").strip()
    if not allowed:
        raise ConfigError("missing required environment variable ALLOWED_CHAT_IDS")
    try:
        allowed_chat_ids = frozenset(int(x) for x in allowed.split(",") if x.strip())
    except ValueError:
        raise ConfigError("invalid ALLOWED_CHAT_IDS: expected comma-separated integers") from None
    faults = {f.strip() for f in env.get("APP_FAULT", "").split(",") if f.strip()}
    if faults - FAULTS:
        raise ConfigError(f"unknown APP_FAULT values: {', '.join(sorted(faults - FAULTS))}")
    return types.SimpleNamespace(
        token=token, host=env.get("HOST", "127.0.0.1"), port=port,
        db_path=env.get("DB_PATH", "./data/reminders.db"), log_level=log_level,
        poll_seconds=poll_seconds, faults=faults, allowed_chat_ids=allowed_chat_ids,
        api_base=env.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/"),
    )


class Metrics:
    """Thread-safe counters rendered in the Prometheus text format."""

    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time()
        self.pending = 0
        self.counters = {"messages": 0, "sent": 0}
        self.commands = {}
        self.api_errors = dict.fromkeys(("network", "rate_limit", "unauthorized", "other"), 0)

    def inc(self, table, key):
        with self.lock:
            table[key] = table.get(key, 0) + 1

    def render(self):
        with self.lock:
            series = [
                ("messages_received_total", "counter", "Messages received from Telegram.",
                 [("", self.counters["messages"])]),
                ("commands_total", "counter", "Commands handled, by command.",
                 [(f'{{command="{c}"}}', n) for c, n in sorted(self.commands.items())]),
                ("reminders_sent_total", "counter", "Reminders delivered to Telegram.",
                 [("", self.counters["sent"])]),
                ("reminders_pending", "gauge", "Reminders waiting to be sent.", [("", self.pending)]),
                ("telegram_api_errors_total", "counter", "Failed Telegram API calls, by kind.",
                 [(f'{{kind="{k}"}}', n) for k, n in self.api_errors.items()]),
                ("uptime_seconds", "gauge", "Seconds since the process started.",
                 [("", round(time.time() - self.started, 3))]),
                ("memory_rss_bytes", "gauge", "Resident memory of the process, 0 if unknown.",
                 [("", memory_rss_bytes())]),
                ("build_info", "gauge", "Build information.", [(f'{{version="{VERSION}"}}', 1)]),
            ]
        lines = []
        for name, kind, help_text, samples in series:
            lines += [f"# HELP reminderbot_{name} {help_text}", f"# TYPE reminderbot_{name} {kind}"]
            lines += [f"reminderbot_{name}{labels} {value}" for labels, value in samples]
        return "\n".join(lines) + "\n"


def memory_rss_bytes():
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


class StoreError(Exception):
    pass


class Store:
    """SQLite storage; every operation opens its own connection."""

    SCHEMA = (
        "CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " chat_id INTEGER NOT NULL, text TEXT NOT NULL, due_at REAL NOT NULL,"
        " created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending')"
    )

    def __init__(self, path):
        self.path = path

    def _run(self, sql, params=(), fetch=False):
        """Run one statement in its own connection; return rows if fetch, else the cursor."""
        try:
            if os.path.dirname(self.path):
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=5)
            try:
                conn.execute(self.SCHEMA)
                with conn:
                    cursor = conn.execute(sql, params)
                    return cursor.fetchall() if fetch else cursor
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as e:
            raise StoreError(str(e)) from e

    def ping(self):
        self._run("SELECT count(*) FROM reminders", fetch=True)

    def add(self, chat_id, text, due_at):
        return self._run("INSERT INTO reminders (chat_id, text, due_at, created_at) VALUES (?, ?, ?, ?)",
                         (chat_id, text, due_at, time.time())).lastrowid

    def list_active(self, chat_id):
        return self._run("SELECT id, text, due_at FROM reminders"
                         " WHERE chat_id = ? AND status = 'pending' ORDER BY due_at", (chat_id,), fetch=True)

    def cancel(self, chat_id, reminder_id):
        return self._run("UPDATE reminders SET status = 'cancelled'"
                         " WHERE id = ? AND chat_id = ? AND status = 'pending'",
                         (reminder_id, chat_id)).rowcount == 1

    def due(self, now):
        return self._run("SELECT id, chat_id, text FROM reminders"
                         " WHERE status = 'pending' AND due_at <= ? ORDER BY due_at LIMIT 100", (now,), fetch=True)

    def mark_sent(self, reminder_id):
        self._run("UPDATE reminders SET status = 'sent' WHERE id = ? AND status = 'pending'", (reminder_id,))

    def count_pending(self):
        return self._run("SELECT count(*) FROM reminders WHERE status = 'pending'", fetch=True)[0][0]


class TelegramError(Exception):
    """A failed Bot API call; kind is network, rate_limit, unauthorized or other."""

    def __init__(self, kind, message, retry_after=0):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


class Telegram:
    """Minimal Bot API client; error messages never contain the request URL."""

    def __init__(self, base, token, metrics):
        self.base = base
        self.token = token
        self.metrics = metrics
        self.last_ok = None

    def call(self, method, params, timeout=15):
        try:
            body = self._request(method, params, timeout)
            if not body.get("ok"):
                raise TelegramError("other", f"{method}: {body.get('description', 'response not ok')}")
        except TelegramError as e:
            self.metrics.inc(self.metrics.api_errors, e.kind)
            raise
        self.last_ok = time.time()
        return body.get("result")

    def _request(self, method, params, timeout):
        req = urllib.request.Request(f"{self.base}/bot{self.token}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8"))
            except (OSError, ValueError, http.client.HTTPException):
                body = {}
            if e.code == 401:
                raise TelegramError("unauthorized", "Telegram rejected the bot token (HTTP 401)") from None
            if e.code == 429:
                retry_after = int((body.get("parameters") or {}).get("retry_after", 5))
                raise TelegramError("rate_limit", f"{method}: HTTP 429", retry_after) from None
            raise TelegramError("other", f"{method}: HTTP {e.code} {body.get('description', '')}".strip()) from None
        except urllib.error.URLError as e:
            raise TelegramError("network", f"{method}: {e.reason}") from None
        except (OSError, http.client.HTTPException) as e:
            raise TelegramError("network", f"{method}: {type(e).__name__}: {e}") from None
        except ValueError as e:
            raise TelegramError("other", f"{method}: invalid JSON in response: {e}") from None


def parse_command(text):
    """Return (command, args); command is None for plain text and 'unknown' for unlisted ones."""
    if not text.startswith("/"):
        return None, ""
    parts = text.split(maxsplit=1)
    name = parts[0][1:].split("@", 1)[0].lower()
    return (name if name in COMMANDS else "unknown"), (parts[1].strip() if len(parts) > 1 else "")


def parse_delay(value):
    """Turn '10m' into seconds; None if the format or the 7-day limit is wrong."""
    match = re.fullmatch(r"(\d{1,7})([smhd])", value.lower())
    if not match:
        return None
    seconds = int(match[1]) * UNITS[match[2]]
    return seconds if 0 < seconds <= MAX_DELAY_SECONDS else None


def format_delay(seconds):
    seconds, parts = max(0, int(round(seconds))), []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size or (unit == "s" and not parts):
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    return " ".join(parts)


class Bot:
    def __init__(self, cfg, store, api, metrics):
        self.cfg = cfg
        self.store = store
        self.api = api
        self.metrics = metrics
        self.stop = threading.Event()
        self.exit_code = 0
        self.processing = threading.Lock()
        self.offset = None
        self.processed = 0
        self.leaked = []

    def fatal(self, code, msg, **fields):
        log.critical(msg, exit_code=code, **fields)
        self.exit_code = code
        self.stop.set()

    def poll_loop(self):
        failures = 0
        while not self.stop.is_set():
            params = {"timeout": LONG_POLL_SECONDS, "allowed_updates": ["message"]}
            if self.offset is not None:
                params["offset"] = self.offset
            try:
                updates = self.api.call("getUpdates", params, timeout=LONG_POLL_SECONDS + 10)
                failures = 0
            except TelegramError as e:
                if e.kind == "unauthorized":
                    return self.fatal(3, str(e))
                if e.kind == "rate_limit":
                    log.warning("Telegram rate limit", method="getUpdates", retry_after=e.retry_after)
                    self.stop.wait(e.retry_after)
                    continue
                failures += 1
                delay = min(MAX_BACKOFF_SECONDS, 2 ** (failures - 1))
                log.warning("Telegram request failed, retrying", method="getUpdates",
                            kind=e.kind, error=str(e), retry_in_s=delay)
                self.stop.wait(delay)
                continue
            for update in updates or []:
                if self.stop.is_set():
                    return
                with self.processing:
                    try:
                        self.handle_update(update)
                    except TelegramError as e:
                        return self.fatal(3, str(e))
                    self.offset = update["update_id"] + 1

    def handle_update(self, update):
        started = time.monotonic()
        message = update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        command = None
        if chat_id is not None and chat_id not in self.cfg.allowed_chat_ids:
            log.warning("ignoring update from chat not in ALLOWED_CHAT_IDS",
                        update_id=update.get("update_id"), chat_id=chat_id)
        elif chat_id is not None:
            command = self.handle_message(update, chat_id, (message.get("text") or "").strip())
        log.info("update processed", update_id=update.get("update_id"), chat_id=chat_id,
                 command=command, duration_ms=round((time.monotonic() - started) * 1000, 1))
        self.processed += 1
        if "crash" in self.cfg.faults and self.processed >= CRASH_AFTER_UPDATES:
            log.critical("injected fault: crash", processed_updates=self.processed, exit_code=1)
            os._exit(1)

    def handle_message(self, update, chat_id, text):
        self.metrics.inc(self.metrics.counters, "messages")
        if "slow" in self.cfg.faults:
            time.sleep(random.uniform(2, 5))
        if "leak" in self.cfg.faults:
            self.leaked.append(b"x" * 1_000_000)
        command, args = parse_command(text)
        if command is not None:
            self.metrics.inc(self.metrics.commands, command)
        try:
            if command is not None and "errors" in self.cfg.faults and random.random() < 0.2:
                raise RuntimeError("injected fault: errors")
            answer = self.dispatch(chat_id, command, args)
        except Exception as e:
            log.error("command failed", update_id=update.get("update_id"), chat_id=chat_id,
                      command=command, error=str(e), traceback=traceback.format_exc())
            answer = INTERNAL_ERROR
        self.reply(chat_id, answer)
        return command

    def reply(self, chat_id, text):
        """Send an answer; only an unauthorized error is raised, others are logged."""
        try:
            self.api.call("sendMessage", {"chat_id": chat_id, "text": text})
        except TelegramError as e:
            if e.kind == "unauthorized":
                raise
            log.warning("failed to send reply", chat_id=chat_id, kind=e.kind, error=str(e))

    def dispatch(self, chat_id, command, args):
        if command is None:
            return "Я розумію лише команди. Надішліть /help."
        if command in ("start", "help"):
            return HELP_TEXT
        if command == "ping":
            return f"pong (v{VERSION})"
        if command == "version":
            return f"Версія {VERSION}"
        if command == "remind":
            return self.cmd_remind(chat_id, args)
        if command == "list":
            return self.cmd_list(chat_id)
        if command == "cancel":
            return self.cmd_cancel(chat_id, args)
        return "Невідома команда. Надішліть /help."

    def storage_down(self, op, error, **fields):
        log.error("storage unavailable", op=op, error=str(error), **fields)
        return STORE_DOWN

    def cmd_remind(self, chat_id, args):
        parts = args.split(maxsplit=1)
        delay = parse_delay(parts[0]) if parts else None
        if delay is None or len(parts) < 2:
            return REMIND_HINT
        try:
            reminder_id = self.store.add(chat_id, parts[1].strip()[:1000], time.time() + delay)
        except StoreError as e:
            return self.storage_down("add", e, chat_id=chat_id)
        return f"Нагадування #{reminder_id} збережено, нагадаю через {format_delay(delay)}."

    def cmd_list(self, chat_id):
        try:
            rows = self.store.list_active(chat_id)
        except StoreError as e:
            return self.storage_down("list", e, chat_id=chat_id)
        if not rows:
            return "Активних нагадувань немає."
        now = time.time()
        return "Активні нагадування:\n" + "\n".join(
            f"#{rid} — через {format_delay(due - now)}: {text}" for rid, text, due in rows)

    def cmd_cancel(self, chat_id, args):
        if not args.lstrip("#").isdigit():
            return CANCEL_HINT
        reminder_id = int(args.lstrip("#"))
        try:
            cancelled = self.store.cancel(chat_id, reminder_id)
        except StoreError as e:
            return self.storage_down("cancel", e, chat_id=chat_id)
        if cancelled:
            return f"Нагадування #{reminder_id} скасовано."
        return f"Нагадування #{reminder_id} не знайдено серед ваших активних."

    def reminder_loop(self):
        failures = 0
        while not self.stop.wait(min(MAX_BACKOFF_SECONDS, self.cfg.poll_seconds * 2 ** failures)):
            try:
                due = self.store.due(time.time())
            except StoreError as e:
                log.error("storage unavailable", op="due", error=str(e))
                continue
            for reminder_id, chat_id, text in due:
                if self.stop.is_set():
                    return
                try:
                    self.api.call("sendMessage", {"chat_id": chat_id, "text": f"⏰ Нагадування: {text}"})
                except TelegramError as e:
                    if e.kind == "unauthorized":
                        return self.fatal(3, str(e))
                    failures = min(failures + 1, 10)
                    log.warning("failed to send reminder, will retry", reminder_id=reminder_id,
                                chat_id=chat_id, kind=e.kind, error=str(e), retry_after=e.retry_after)
                    if e.kind == "rate_limit":
                        self.stop.wait(e.retry_after)
                    if e.kind != "other":
                        break
                    continue
                failures = 0
                self.metrics.inc(self.metrics.counters, "sent")
                log.info("reminder sent", reminder_id=reminder_id, chat_id=chat_id)
                try:
                    self.store.mark_sent(reminder_id)
                except StoreError as e:
                    log.error("storage unavailable", op="mark_sent", reminder_id=reminder_id, error=str(e))
            self.refresh_pending()

    def refresh_pending(self):
        try:
            self.metrics.pending = self.store.count_pending()
        except StoreError:
            pass

    def readiness(self):
        try:
            self.store.ping()
        except StoreError as e:
            return False, f"database unavailable: {e}"
        if self.api.last_ok is None:
            return False, "no successful Telegram response yet"
        age = time.time() - self.api.last_ok
        if age > READY_MAX_AGE_SECONDS:
            return False, f"last successful Telegram response was {int(age)}s ago"
        return True, None

    def confirm_offset(self):
        """Tell Telegram which updates were handled so a restart does not repeat them."""
        if self.offset is None or self.exit_code == 3:
            return
        try:
            self.api.call("getUpdates", {"offset": self.offset, "limit": 1, "timeout": 0}, timeout=5)
        except TelegramError as e:
            log.warning("could not confirm last update", kind=e.kind, error=str(e))


def make_handler(bot):
    class Handler(BaseHTTPRequestHandler):
        server_version = "reminderbot"

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self.send_json(200, {"status": "ok"})
            elif path == "/version":
                self.send_json(200, {"version": VERSION})
            elif path == "/ready":
                ok, reason = bot.readiness()
                if ok:
                    self.send_json(200, {"status": "ready"})
                else:
                    self.send_json(503, {"status": "not ready", "reason": reason})
            elif path == "/metrics":
                bot.refresh_pending()
                self.send_body(200, bot.metrics.render().encode(), "text/plain; version=0.0.4; charset=utf-8")
            else:
                self.send_json(404, {"error": "not found", "path": path})

        def send_json(self, code, obj):
            self.send_body(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

        def send_body(self, code, body, content_type):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_request(self, code="-", size="-"):
            path = self.path.split("?", 1)[0]
            log.log("DEBUG" if path in QUIET_PATHS else "INFO", "http request", method=self.command,
                    path=path, status=getattr(code, "value", code), client=self.client_address[0])

        def log_message(self, fmt, *args):
            log.debug("http server", detail=fmt % args)

    return Handler


def start_thread(bot, name, target):
    def guarded():
        try:
            target()
        except Exception as e:
            bot.fatal(1, "unexpected crash", thread=name, error=str(e), traceback=traceback.format_exc())

    threading.Thread(target=guarded, name=name, daemon=True).start()


def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if token:
        log.secrets.append(token)
    try:
        cfg = load_config(os.environ)
    except ConfigError as e:
        log.critical(str(e), exit_code=2)
        return 2
    log.level = LEVELS[cfg.log_level]

    metrics = Metrics()
    store = Store(cfg.db_path)
    bot = Bot(cfg, store, Telegram(cfg.api_base, cfg.token, metrics), metrics)
    try:
        httpd = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(bot))
    except OSError as e:
        log.critical("cannot bind service port", host=cfg.host, port=cfg.port, error=str(e), exit_code=1)
        return 1
    httpd.daemon_threads = True

    log.info("starting", version=VERSION, config={
        "host": cfg.host, "port": cfg.port, "db_path": cfg.db_path, "log_level": cfg.log_level,
        "reminder_poll_seconds": cfg.poll_seconds, "telegram_api_base": cfg.api_base,
        "app_fault": sorted(cfg.faults), "allowed_chat_ids": sorted(cfg.allowed_chat_ids),
    })
    try:
        store.ping()
        bot.refresh_pending()
    except StoreError as e:
        log.error("storage unavailable at startup", db_path=cfg.db_path, error=str(e))

    def on_signal(signum, _frame):
        log.info("signal received, shutting down", signal=signal.Signals(signum).name)
        bot.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    start_thread(bot, "http", httpd.serve_forever)
    start_thread(bot, "poller", bot.poll_loop)
    start_thread(bot, "reminders", bot.reminder_loop)

    while not bot.stop.wait(0.5):
        pass
    httpd.shutdown()
    httpd.server_close()
    if bot.processing.acquire(timeout=15):
        bot.confirm_offset()
    log.info("stopped", exit_code=bot.exit_code)
    return bot.exit_code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except Exception as exc:
        log.critical("unexpected crash", error=str(exc), traceback=traceback.format_exc(), exit_code=1)
        sys.exit(1)
