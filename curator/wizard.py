#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Мастер первого входа: веб-страница на этом ПК, которая по ssh общается с `login --pipe` на VM.

Сам мастер ничего не хранит: коды, пароль и токены проходят через него на VM и нигде не печатаются.
Запуск: python -m curator wizard [--selftest] [--port 8766] [--no-browser]"""
import html
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

STEP_TIMEOUT_S = 240          # сколько ждать ответа VM: Telegram может думать
DONE_LIFETIME_S = 15 * 60     # после «Готово» мастер живёт ещё столько, чтобы перечитать страницу
MAX_POST_BYTES = 65_536       # предел размера POST-формы мастера (64 КБ)
BAD_LENGTH = (400, "<html><body>Некорректный Content-Length.</body></html>")
TOO_LARGE = (413, "<html><body>Слишком большой запрос.</body></html>")


def check_content_length(headers, max_bytes=MAX_POST_BYTES):
    """Проверяет Content-Length: None, если в пределах лимита, иначе (статус, текст ответа)."""
    raw = headers.get("Content-Length")
    if raw is None or not re.fullmatch(r"[0-9]+", raw.strip()):
        return BAD_LENGTH
    if int(raw.strip()) > max_bytes:
        return TOO_LARGE
    return None

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} — tg-curator</title>
<style>
body{{font:17px/1.5 system-ui,"Segoe UI",sans-serif;margin:0;background:#111;color:#ddd}}
.wrap{{max-width:640px;margin:0 auto;padding:28px 18px}}h1{{font-size:24px;margin:0 0 6px}}
.muted{{color:#999;font-size:14px}}.card{{background:#1b1b1b;border-radius:10px;padding:14px 16px;margin:14px 0}}
.err{{border-left:3px solid #e5635a}}.ok{{border-left:3px solid #5ad17a}}
label{{display:block;margin-top:10px}}input{{font:17px system-ui;width:100%;box-sizing:border-box;padding:10px 12px;margin:4px 0 12px;
border-radius:8px;border:1px solid #333;background:#0d0d0d;color:#eee}}
button{{font:17px system-ui;background:#4a9df0;color:#fff;border:0;border-radius:8px;padding:11px 18px;cursor:pointer;margin:4px 8px 4px 0}}
button.sec{{background:#333}}a{{color:#8ab4f8}}ol{{padding-left:22px;margin:0}}li{{margin:8px 0}}
code{{background:#262626;padding:1px 5px;border-radius:4px}}.again{{margin-top:22px;font-size:14px}}
</style></head><body><div class="wrap"><h1>{title}</h1>{body}</div></body></html>"""

TRANSLIT = str.maketrans({"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
                          "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
                          "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh",
                          "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"})


def esc(s):
    return html.escape(str(s or ""), quote=True)


def form(action, token, fields, button):
    inputs = "".join(f'<label>{label}</label><input name="{name}" type="{kind}" {attrs} autocomplete="off">'
                     for name, label, kind, attrs in fields)
    return (f'<form method="post" action="{action}"><input type="hidden" name="csrf" value="{token}">'
            f'{inputs}<button type="submit">{button}</button></form>')


def bot_defaults(first_name):
    """Имя и username для нового бота: читаемо, свободно с высокой вероятностью, в limits BotFather."""
    base = re.sub(r"[^a-z0-9_]", "", (first_name or "").lower().translate(TRANSLIT))[:14] or "my"
    suffix = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(4))
    return {"name": f"Подборка {first_name}".strip(), "username": f"{base}_digest_{suffix}bot"}


class Remote:
    """Живой ssh-процесс с командой `curator <command>` на той стороне: запрос → событие."""

    def __init__(self, st, command="login --pipe"):
        ssh = shutil.which("ssh")
        native = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
        if os.path.exists(native):         # родной OpenSSH надёжнее под обычным python на Windows
            ssh = native
        if not ssh:
            raise RuntimeError("Не найдена программа ssh (OpenSSH)")
        cmd = [ssh, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=20", "-o", "ConnectTimeout=15",
               "-i", os.path.expanduser(st.vm_key), f"{st.vm_user}@{st.vm_host}",
               f"cd {shlex.quote(st.vm_dir)} && PYTHONIOENCODING=utf-8 .venv/bin/python -m curator {command}"]
        self.events, self.errors = queue.Queue(), []
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding="utf-8", bufsize=1)
        threading.Thread(target=self._pump, args=(self.proc.stdout, True), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.proc.stderr, False), daemon=True).start()

    def _pump(self, stream, is_stdout):
        for line in stream:
            if is_stdout:
                try:
                    self.events.put(json.loads(line))
                except json.JSONDecodeError:
                    pass
            else:
                self.errors.append(line.rstrip()[:200])
        if is_stdout:
            self.events.put({"event": "gone", "message": "Соединение с VM закрылось"})

    def _tail(self):
        return " | ".join(self.errors[-3:])

    def ask(self, req, timeout=STEP_TIMEOUT_S):
        if self.proc.poll() is not None:
            raise RuntimeError(f"ssh уже завершился: {self._tail()}"[:300])
        try:
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
        except OSError as e:
            raise RuntimeError(f"Не удалось отправить запрос на VM ({type(e).__name__})") from None
        try:
            ev = self.events.get(timeout=timeout)
        except queue.Empty:
            raise RuntimeError(f"VM не ответила за {timeout} с — скорее всего, Telegram молчит. Попробуй ещё раз") from None
        if ev["event"] == "gone":
            raise RuntimeError(f"{ev['message']} {self._tail()}"[:300])
        return ev

    def close(self):
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()        # login --pipe заканчивает работу по концу stdin
            except OSError:
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Wizard:
    def __init__(self, st, selftest=False, remote_factory=None):
        self.st, self.selftest = st, selftest
        self.csrf = secrets.token_urlsafe(16)
        self.lock = threading.Lock()
        self.http = None
        self.remote = None
        self.remote_factory = remote_factory or (lambda: Remote(st, "login --pipe" + (" --selftest" if selftest else "")))
        self.step, self.error, self.name, self.bot, self.status, self.reason = "phone", "", "", {}, {}, ""

    def restart(self):
        if self.remote:
            self.remote.close()
        self.remote = None
        self.step, self.error, self.name, self.bot, self.status, self.reason = "phone", "", "", {}, {}, ""

    def ask(self, req):
        """Один вопрос VM за раз. Если канал с VM умер — уходим на страницу «начать заново»."""
        with self.lock:
            if self.remote is None:
                try:
                    self.remote = self.remote_factory()
                except (RuntimeError, OSError) as e:
                    self.step, self.error = "failed", str(e)
                    return {"event": "gone", "message": self.error}
            try:
                return self.remote.ask(req)
            except RuntimeError as e:
                self.remote = None
                self.step, self.error = "failed", str(e)
            return {"event": "gone", "message": self.error}

    def do_start(self, p):
        ev = self.ask({"action": "start", "api_id": p.get("api_id"), "api_hash": p.get("api_hash"), "phone": p.get("phone")})
        if ev["event"] == "code_sent":
            self.step, self.error = "code", ""
        elif ev["event"] == "logged_in":
            self.entered(ev)
        else:
            self.error = ev.get("message", "Неожиданный ответ VM")

    def entered(self, ev):
        self.name, self.step, self.error = ev.get("name", ""), "bot", ""
        self.bot = bot_defaults(self.name)

    def do_code(self, p):
        ev = self.ask({"action": "code", "code": p.get("code")})
        if ev["event"] == "password_needed":
            self.step, self.error = "password", ""
        elif ev["event"] == "logged_in":
            self.entered(ev)
        else:
            self.error = ev.get("message", "Неожиданный ответ VM")

    def do_password(self, p):
        ev = self.ask({"action": "password", "password": p.get("password")})
        if ev["event"] == "logged_in":
            self.entered(ev)
        else:
            self.error = ev.get("message", "Неожиданный ответ VM")

    def do_create_bot(self, p):
        ev = {}
        for _ in range(3):
            ev = self.ask({"action": "create_bot", "name": p.get("name") or self.bot["name"],
                           "username": p.get("username") or self.bot["username"]})
            if ev["event"] != "username_taken":
                break
            p = {}                                   # username занят — в следующий раз берём новый суффикс
            self.bot = bot_defaults(self.name)
            self.error = "Этот username занят, пробую другой…"
        if ev["event"] == "bot_created":
            return self.finish(ev.get("username", ""))
        if ev["event"] == "bot_manual":
            self.step, self.reason = "manual", ev.get("reason", "")
        elif ev["event"] == "username_taken":
            self.error = "Не удалось найти свободный username — придумай свой или создай бота вручную"

    def do_save_token(self, p):
        ev = self.ask({"action": "save_token", "token": p.get("token")})
        if ev["event"] == "bot_created":
            return self.finish(ev.get("username", ""))
        self.error = ev.get("message", "Неожиданный ответ VM")

    def finish(self, username):
        ev = self.ask({"action": "check"})
        self.status = {"username": username, "missing": ev.get("missing", []), "logged_in": ev.get("logged_in", False)}
        self.step, self.error = "done", ""
        if self.http:
            threading.Timer(DONE_LIFETIME_S, self.http.shutdown).start()

    # --- страницы ---
    def error_box(self):
        return f'<div class="card err">{esc(self.error)}</div>' if self.error else ""

    def again(self):
        return '<p class="again"><a href="/restart">← начать заново</a></p>'

    def page_phone(self):
        return f"""
<div class="muted">Шаг 1 из 3 · подготовка</div>
<div class="card"><ol>
<li>Открой <a href="https://my.telegram.org/apps" target="_blank" rel="noopener">my.telegram.org</a> — там страница <b>Telegram Core</b>.</li>
<li>Введи свой номер в формате <code>+79991234567</code>. Код входа придёт <b>в приложение Telegram</b> (сообщение от службы Telegram, не SMS) — впиши его на сайте.</li>
<li>На странице <b>Create new application</b> впиши любое <b>App title</b> и <b>Short name</b> (5–32 латинских буквы или цифры, без пробелов) и нажми <b>Create application</b>.</li>
<li>Скопируй со страницы <b>App api_id</b> и <b>App api_hash</b> сюда. Ниже — тот же номер телефона.</li>
</ol></div>
{self.error_box()}
{form("/start", self.csrf, [("api_id", "App api_id", "text", ""), ("api_hash", "App api_hash", "password", "spellcheck=false"),
                            ("phone", "Телефон", "tel", 'placeholder="+79991234567"')], "Продолжить")}
{self.again()}"""

    def page_code(self):
        return f"""
<div class="muted">Шаг 2 из 3 · код из Telegram</div>
<div class="card">Telegram прислал код входа в приложение — сообщение от службы Telegram. Введи сюда только цифры.</div>
{self.error_box()}
{form("/code", self.csrf, [("code", "Код из Telegram", "text", 'inputmode="numeric" pattern="[0-9]*"')], "Продолжить")}
{self.again()}"""

    def page_password(self):
        return f"""
<div class="muted">Шаг 3 из 3 · облачный пароль</div>
<div class="card">На аккаунте включена двухэтапная защита. Введи облачный пароль Telegram — тот, что ты задавал при включении 2FA. Он уходит прямо на VM и нигде не запоминается.</div>
{self.error_box()}
{form("/password", self.csrf, [("password", "Облачный пароль (2FA)", "password", "")], "Продолжить")}
{self.again()}"""

    def page_bot(self):
        return f"""
<div class="muted">Шаг 3 из 3 · бот для дайджеста</div>
<div class="card ok">Ты вошёл как <b>{esc(self.name)}</b>. Осталось создать бота, который будет присылать подборку: я сделаю это через @BotFather сам.</div>
{self.error_box()}
{form("/create_bot", self.csrf, [("name", "Имя бота (как отображается)", "text", f'value="{esc(self.bot["name"])}"'),
                                 ("username", "Username бота", "text", f'value="{esc(self.bot["username"])}"')], "Создать бота")}
<form method="post" action="/manual"><input type="hidden" name="csrf" value="{self.csrf}"><button class="sec" type="submit">У меня уже есть бот — вставить токен</button></form>
{self.again()}"""

    def page_manual(self):
        why = f'<div class="card">BotFather ответил необычно, доверь создание ему самому: «{esc(self.reason)}»</div>' if self.reason else ""
        return f"""
<div class="muted">Шаг 3 из 3 · бот вручную</div>
<div class="card"><ol><li>В Telegram открой <b>@BotFather</b> и отправь <code>/newbot</code>.</li>
<li>Ответь на два вопроса: имя бота и username (должен заканчиваться на <code>bot</code>).</li>
<li>BotFather пришлёт токен вида <code>123456789:AAbc…</code> — вставь его сюда.</li></ol></div>
{why}{self.error_box()}
{form("/save_token", self.csrf, [("token", "Токен бота", "password", "")], "Сохранить")}
{self.again()}"""

    def page_done(self):
        s = self.status
        missing = ", ".join(s["missing"]) if s["missing"] else "всё на месте"
        who = f"Бот <b>@{esc(s['username'])}</b> создан и запомнен на VM." if s["username"] not in ("", "вручную") else "Токен бота запомнен на VM."
        return f"""
<div class="card ok"><b>Готово.</b> {who} Тебе ничего больше не нужно делать руками.</div>
<div class="card"><ul style="margin:0;padding-left:20px">
<li>Вход в Telegram: {'выполнен' if s['logged_in'] else 'нет'}</li>
<li>Не хватает в <code>.env</code> на VM: {esc(missing)}</li></ul></div>
<div class="card">Вернись в чат с агентом и напиши <b>«готово»</b>. Эта страница закроется сама через 15 минут.</div>"""

    def page_failed(self):
        return f"""
<div class="card err"><b>Связь с VM прервалась.</b><br>{esc(self.error)}</div>
<form method="get" action="/restart"><button type="submit">Начать заново</button></form>"""

    PAGES = {"phone": ("Вход в Telegram", page_phone), "code": ("Код из Telegram", page_code),
             "password": ("Пароль 2FA", page_password), "bot": ("Создание бота", page_bot),
             "manual": ("Бот вручную", page_manual), "done": ("Всё готово", page_done),
             "failed": ("Связь с VM", page_failed)}

    def render(self):
        title, body_fn = self.PAGES[self.step]
        return PAGE.format(title=title, body=body_fn(self))

    def render_post(self, path, p):
        routes = {"/start": self.do_start, "/code": self.do_code, "/password": self.do_password,
                  "/create_bot": self.do_create_bot, "/save_token": self.do_save_token}
        if path in routes:
            routes[path](p)
        elif path == "/manual":
            self.step, self.error, self.reason = "manual", "", ""
        return self.render()


class Handler(BaseHTTPRequestHandler):
    app = None

    def reply(self, status, text):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/restart":
            self.app.restart()
        self.reply(200, self.app.render())

    def do_POST(self):
        bad = check_content_length(self.headers)
        if bad:
            return self.reply(*bad)
        n = int(self.headers.get("Content-Length").strip())
        try:
            body = self.rfile.read(n).decode("utf-8")
        except UnicodeDecodeError:
            return self.reply(400, "<html><body>Некорректное тело запроса.</body></html>")
        params = {k: v[0] for k, v in parse_qs(body).items()}
        if params.pop("csrf", None) != self.app.csrf:
            return self.reply(403, "<html><body>Форма устарела — обнови страницу.</body></html>")
        self.reply(200, self.app.render_post(self.path, params))

    def log_message(self, *args):
        pass        # в теле запросов бывают секреты; адреса тоже не пишем — журнал не нужен


def make_server(wizard, port=8766):
    """Сервер только на 127.0.0.1. Если порт занят — берём любой свободный."""
    Handler.app = wizard
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    wizard.http = httpd
    return httpd


def serve(wizard, port=8766, open_browser=True):
    httpd = make_server(wizard, port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"Мастер входа открыт: {url} (адрес виден только на этом компьютере)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        wizard.restart()
