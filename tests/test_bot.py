"""End-to-end tests: run bot.py as a subprocess against a fake Telegram API."""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOT = os.path.join(ROOT, "bot.py")
TOKEN = "123456:TEST-secret-token_abcdef"
CHAT_ID = 1001
SECOND_CHAT_ID = 1002
STRANGER_CHAT_ID = 9009
with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as _f:
    VERSION = _f.read().strip()


class FakeTelegram:
    """A local Bot API stand-in that serves queued updates and records sent messages."""

    def __init__(self, token=TOKEN):
        self.token = token
        self.cond = threading.Condition()
        self.updates = []
        self.sent = []
        self.next_update_id = 1
        self.unauthorized = False
        self.fail_sends = 0
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.httpd.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def push(self, text, chat_id=CHAT_ID):
        with self.cond:
            self.updates.append({
                "update_id": self.next_update_id,
                "message": {"message_id": self.next_update_id, "chat": {"id": chat_id}, "text": text},
            })
            self.next_update_id += 1
            self.cond.notify_all()

    def wait_sent(self, pattern, start=0, timeout=5.0):
        """Return the first message sent after index `start` whose text matches `pattern`."""
        deadline = time.time() + timeout
        with self.cond:
            while True:
                for msg in self.sent[start:]:
                    if re.search(pattern, msg["text"]):
                        return msg
                left = deadline - time.time()
                if left <= 0:
                    texts = [m["text"] for m in self.sent]
                    raise AssertionError(f"no message matching {pattern!r}; sent: {texts}")
                self.cond.wait(left)

    def ask(self, text, pattern, chat_id=CHAT_ID, timeout=5.0):
        start = len(self.sent)
        self.push(text, chat_id)
        return self.wait_sent(pattern, start, timeout)

    def _handle(self, path, body):
        match = re.fullmatch(r"/bot([^/]+)/(\w+)", path)
        if not match or match[1] != self.token or self.unauthorized:
            return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
        method = match[2]
        if method == "getUpdates":
            offset = body.get("offset", 0)
            deadline = time.time() + min(0.3, body.get("timeout", 0))
            with self.cond:
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
                while not self.updates and time.time() < deadline:
                    self.cond.wait(deadline - time.time())
                return 200, {"ok": True, "result": list(self.updates)}
        if method == "sendMessage":
            with self.cond:
                if self.fail_sends > 0:
                    self.fail_sends -= 1
                    return 500, {"ok": False, "error_code": 500, "description": "Internal Server Error"}
                self.sent.append({"chat_id": body["chat_id"], "text": body["text"]})
                self.cond.notify_all()
            return 200, {"ok": True, "result": {"message_id": len(self.sent)}}
        return 404, {"ok": False, "error_code": 404, "description": "Not Found"}

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                code, obj = fake._handle(self.path, body)
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        return Handler


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def base_env(api_base, db_dir, **overrides):
    env = {k: v for k, v in os.environ.items()
           if k not in ("BOT_TOKEN", "APP_FAULT", "HOST", "PORT", "DB_PATH", "LOG_LEVEL",
                        "REMINDER_POLL_SECONDS", "TELEGRAM_API_BASE", "ALLOWED_CHAT_IDS")}
    env.update({
        "BOT_TOKEN": TOKEN,
        "HOST": "127.0.0.1",
        "PORT": str(free_port()),
        "DB_PATH": os.path.join(db_dir, "reminders.db"),
        "TELEGRAM_API_BASE": api_base,
        "REMINDER_POLL_SECONDS": "0.2",
        "ALLOWED_CHAT_IDS": f"{CHAT_ID},{SECOND_CHAT_ID}",
        "PYTHONIOENCODING": "utf-8",
    })
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


class BotProcess:
    def __init__(self, env):
        self.env = env
        self.lines = []
        self.proc = subprocess.Popen([sys.executable, BOT], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))

    @property
    def url(self):
        return f"http://127.0.0.1:{self.env['PORT']}"

    def get(self, path):
        try:
            with urllib.request.urlopen(self.url + path, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def wait_http(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                return self.get("/health")
            except (urllib.error.URLError, ConnectionError):
                if self.proc.poll() is not None:
                    raise AssertionError(f"bot exited early: {self.output()}")
                time.sleep(0.05)
        raise AssertionError("service port did not open")

    def wait_exit(self, timeout=15.0):
        code = self.proc.wait(timeout)
        self.reader.join(2)
        self.proc.stdout.close()
        return code

    def stop(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
        return self.wait_exit()

    def output(self):
        return "\n".join(self.lines)

    def records(self):
        out = []
        for line in self.lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out


class BotTestCase(unittest.TestCase):
    """Starts a fake Telegram API and the bot; stops the bot and checks exit code 0."""

    env_overrides = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeTelegram()
        self.bot = BotProcess(base_env(self.fake.base, self.tmp.name, **self.env_overrides))
        self.bot.wait_http()

    def tearDown(self):
        code = self.bot.stop()
        self.fake.close()
        self.tmp.cleanup()
        self.assertNotIn(TOKEN, self.bot.output())
        self.assertEqual(code, 0, self.bot.output())

    def wait_ready(self, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, body = self.bot.get("/ready")
            if status == 200:
                return body
            time.sleep(0.05)
        self.fail(f"/ready never returned 200: {body}")

    def metric(self, name):
        _, text = self.bot.get("/metrics")
        match = re.search(rf"^{re.escape(name)} (\S+)$", text, re.M)
        return float(match[1]) if match else None


class CommandTests(BotTestCase):
    def test_ping_replies_with_version(self):
        msg = self.fake.ask("/ping", r"pong")
        self.assertIn(VERSION, msg["text"])
        self.assertEqual(msg["chat_id"], CHAT_ID)

    def test_version_command(self):
        msg = self.fake.ask("/version", r"Версія")
        self.assertIn(VERSION, msg["text"])

    def test_help(self):
        self.fake.ask("/help", r"/remind")

    def test_remind_is_saved_and_fires(self):
        self.fake.ask("/remind 1s купити хліб", r"#\d+ збережено")
        msg = self.fake.wait_sent(r"Нагадування: купити хліб", timeout=5)
        self.assertEqual(msg["chat_id"], CHAT_ID)
        time.sleep(0.5)
        delivered = [m for m in self.fake.sent if "купити хліб" in m["text"] and "⏰" in m["text"]]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(self.metric("reminderbot_reminders_sent_total"), 1)

    def test_remind_bad_format_gives_hint(self):
        for bad in ("/remind", "/remind abc купити", "/remind 10m", "/remind 8d далеко", "/remind 0s нуль"):
            self.fake.ask(bad, r"Формат: /remind")
        self.fake.ask("/ping", r"pong")

    def test_list_and_cancel(self):
        self.fake.ask("/list", r"немає")
        saved = self.fake.ask("/remind 1h полити квіти", r"збережено")
        rid = re.search(r"#(\d+)", saved["text"])[1]
        listed = self.fake.ask("/list", r"полити квіти")
        self.assertIn(f"#{rid}", listed["text"])
        self.assertEqual(self.metric("reminderbot_reminders_pending"), 1)
        self.fake.ask(f"/cancel {rid}", rf"#{rid} скасовано")
        self.fake.ask("/list", r"немає")
        self.fake.ask(f"/cancel {rid}", r"не знайдено")
        self.fake.ask("/cancel abc", r"Формат: /cancel")

    def test_cannot_cancel_other_chat_reminder(self):
        saved = self.fake.ask("/remind 1h чуже", r"збережено")
        rid = re.search(r"#(\d+)", saved["text"])[1]
        self.fake.ask(f"/cancel {rid}", r"не знайдено", chat_id=SECOND_CHAT_ID)

    def test_reminder_retried_after_send_failure(self):
        self.fake.ask("/remind 1s повтор", r"збережено")
        with self.fake.cond:
            self.fake.fail_sends = 2
        self.fake.wait_sent(r"Нагадування: повтор", timeout=8)
        self.assertGreaterEqual(self.metric('reminderbot_telegram_api_errors_total{kind="other"}'), 2)
        warnings = [r for r in self.bot.records() if r["msg"] == "failed to send reminder, will retry"]
        self.assertGreaterEqual(len(warnings), 2)

    def test_chat_not_in_allowed_list_is_ignored(self):
        self.fake.push("/ping", chat_id=STRANGER_CHAT_ID)
        self.fake.ask("/ping", r"pong")
        self.assertFalse([m for m in self.fake.sent if m["chat_id"] == STRANGER_CHAT_ID])
        warnings = [r for r in self.bot.records()
                    if r["level"] == "WARNING" and r.get("chat_id") == STRANGER_CHAT_ID]
        self.assertTrue(warnings)

    def test_update_log_fields(self):
        self.fake.ask("/ping", r"pong")
        time.sleep(0.2)
        record = next(r for r in self.bot.records() if r["msg"] == "update processed")
        for field in ("ts", "level", "update_id", "chat_id", "command", "duration_ms"):
            self.assertIn(field, record)
        self.assertEqual(record["command"], "ping")


class ServiceEndpointTests(BotTestCase):
    def test_health(self):
        status, body = self.bot.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})

    def test_version_endpoint(self):
        status, body = self.bot.get("/version")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"version": VERSION})

    def test_ready_after_telegram_answers(self):
        self.assertEqual(json.loads(self.wait_ready())["status"], "ready")

    def test_unknown_path_is_404_json(self):
        status, body = self.bot.get("/nope")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"], "not found")

    def test_metrics(self):
        self.fake.ask("/ping", r"pong")
        self.fake.ask("/oops", r"Невідома")
        status, text = self.bot.get("/metrics")
        self.assertEqual(status, 200)
        for name in ("messages_received_total", "reminders_sent_total", "reminders_pending",
                     "uptime_seconds", "memory_rss_bytes"):
            self.assertRegex(text, rf"(?m)^reminderbot_{name} [\d.]+$")
        self.assertIn('reminderbot_commands_total{command="ping"} 1', text)
        self.assertIn('reminderbot_commands_total{command="unknown"} 1', text)
        for kind in ("network", "rate_limit", "unauthorized", "other"):
            self.assertIn(f'reminderbot_telegram_api_errors_total{{kind="{kind}"}}', text)
        self.assertIn(f'reminderbot_build_info{{version="{VERSION}"}} 1', text)

    def test_service_paths_not_logged_at_info(self):
        for path in ("/health", "/ready", "/metrics"):
            self.bot.get(path)
        time.sleep(0.2)
        self.assertFalse([r for r in self.bot.records() if r["msg"] == "http request"])

    def test_startup_record_has_no_secret(self):
        start = next(r for r in self.bot.records() if r["msg"] == "starting")
        self.assertEqual(start["version"], VERSION)
        self.assertNotIn("token", json.dumps(start["config"]).lower())


class FailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_until_exit(self, env, timeout=15.0):
        bot = BotProcess(env)
        code = bot.wait_exit(timeout)
        self.assertNotIn(TOKEN, bot.output())
        return code, bot

    def test_missing_token_exits_2(self):
        code, bot = self.run_until_exit(base_env("http://127.0.0.1:9", self.tmp.name, BOT_TOKEN=None))
        self.assertEqual(code, 2)
        self.assertTrue(any(r["level"] == "CRITICAL" and "BOT_TOKEN" in r["msg"] for r in bot.records()))

    def test_missing_allowed_chat_ids_exits_2(self):
        code, bot = self.run_until_exit(base_env("http://127.0.0.1:9", self.tmp.name, ALLOWED_CHAT_IDS=None))
        self.assertEqual(code, 2)
        self.assertTrue(any(r["level"] == "CRITICAL"
                            and r["msg"] == "missing required environment variable ALLOWED_CHAT_IDS"
                            for r in bot.records()))

    def test_invalid_allowed_chat_ids_exits_2(self):
        code, _ = self.run_until_exit(base_env("http://127.0.0.1:9", self.tmp.name, ALLOWED_CHAT_IDS="12,abc"))
        self.assertEqual(code, 2)

    def test_unauthorized_exits_3(self):
        fake = FakeTelegram()
        self.addCleanup(fake.close)
        fake.unauthorized = True
        code, bot = self.run_until_exit(base_env(fake.base, self.tmp.name))
        self.assertEqual(code, 3)
        self.assertTrue(any(r["level"] == "CRITICAL" and "401" in r["msg"] for r in bot.records()))

    def test_busy_port_exits_1(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            code, bot = self.run_until_exit(base_env("http://127.0.0.1:9", self.tmp.name, PORT=str(port)))
        self.assertEqual(code, 1)
        self.assertTrue(any(r["level"] == "CRITICAL" for r in bot.records()))

    def test_unreachable_telegram_not_ready_and_token_hidden(self):
        dead_api = f"http://127.0.0.1:{free_port()}"
        bot = BotProcess(base_env(dead_api, self.tmp.name))
        try:
            bot.wait_http()
            time.sleep(1.5)
            status, body = bot.get("/ready")
            self.assertEqual(status, 503)
            self.assertIn("Telegram", json.loads(body)["reason"])
            _, metrics = bot.get("/metrics")
            self.assertRegex(metrics, r'telegram_api_errors_total\{kind="network"\} [1-9]')
            warnings = [r for r in bot.records() if r["level"] == "WARNING"]
            self.assertTrue(warnings)
        finally:
            code = bot.stop()
        self.assertEqual(code, 0)
        self.assertNotIn(TOKEN, bot.output())
        self.assertNotIn(TOKEN.split(":")[1], bot.output())

    def test_storage_unavailable_keeps_running(self):
        fake = FakeTelegram()
        self.addCleanup(fake.close)
        blocker = os.path.join(self.tmp.name, "not-a-dir")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        bot = BotProcess(base_env(fake.base, self.tmp.name, DB_PATH=os.path.join(blocker, "r.db")))
        try:
            bot.wait_http()
            fake.ask("/remind 1m щось", r"Тимчасово не можу")
            status, body = bot.get("/ready")
            self.assertEqual(status, 503)
            self.assertIn("database", json.loads(body)["reason"])
            self.assertTrue(any(r["level"] == "ERROR" for r in bot.records()))
        finally:
            code = bot.stop()
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
