#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Страница выбора каналов на этом ПК: список приходит с VM по ssh, выбор уходит туда же.
Запуск: python -m curator pick [--selftest] [--no-browser] [--port 8767]"""
import secrets
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from . import wizard
from .wizard import PAGE, Remote, esc

LIFETIME_S = 3 * 3600       # страница живёт столько, потом закрывается сама
MAX_POST_BYTES = 1_048_576  # предел размера POST-формы выбора каналов (1 МБ)
MODES = (("core", "всё"), ("peripheral", "через фильтр"))
STYLE = """<style>
.row{display:flex;gap:10px;align-items:flex-start;border-bottom:1px solid #222;padding:6px 0}
.row input[type=checkbox]{width:auto;margin:16px 0 0;transform:scale(1.5);accent-color:#4a9df0}
.row label{flex:1;cursor:pointer;margin:0}.row label span{display:block}
.row select{font:15px system-ui;background:#0d0d0d;color:#eee;border:1px solid #333;border-radius:6px;padding:6px;margin-top:10px}
textarea{width:100%;box-sizing:border-box;font:16px/1.45 system-ui;padding:10px;border-radius:8px;border:1px solid #333;background:#0d0d0d;color:#eee;margin:4px 0}
input[type=time]{width:auto;margin:4px 10px 12px 0}
.tools{margin:10px 0}.tools .muted{margin-left:8px}
p.err{color:#ff8a80;font-weight:600;margin:6px 0}
</style>"""


def days_ago(iso):
    """«сегодня» / «3 дн. назад» по дате последнего поста."""
    if not iso:
        return "без постов"
    try:
        days = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).days
    except ValueError:
        return ""
    return "сегодня" if days <= 0 else f"{days} дн. назад"


class Picker:
    def __init__(self, st, selftest=False, remote_factory=None):
        self.st, self.selftest = st, selftest
        command = "dialogs --pipe" + (" --selftest" if selftest else "")
        self.remote_factory = remote_factory or (lambda: Remote(st, command))
        self.csrf = secrets.token_urlsafe(16)
        self.data, self.done, self.error = None, None, ""

    def ask(self, req, timeout):
        """Один вопрос VM; соединение после ответа закрываем — держать его не нужно."""
        remote = self.remote_factory()
        try:
            return remote.ask(req, timeout=timeout)
        finally:
            remote.close()

    def ensure_loaded(self):
        if self.data is None:
            ev = self.ask({"action": "list"}, timeout=900)       # диалогов может быть много, Telegram отвечает небыстро
            if ev["event"] != "channels":
                raise RuntimeError(ev.get("message", "VM вернула неожиданный ответ"))
            self.data = ev
        return self.data

    def do_save(self, p):
        """p — словарь списков: c — отмеченные id, m<id> — режим, time — времена, interest — текст профиля."""
        data = self.ensure_loaded()
        by_id = {int(it["id"]): it for it in data["items"]}
        modes = {k[1:]: v[0] for k, v in p.items() if k.startswith("m") and k[1:].lstrip("-").isdigit()}
        items = [{"id": int(i), "mode": modes.get(i, "core"), "title": by_id.get(int(i), {}).get("title", ""),
                  "username": by_id.get(int(i), {}).get("username", "")}
                 for i in p.get("c", []) if i.lstrip("-").isdigit()]
        if not items:
            raise RuntimeError("Не отмечен ни один канал. Поставь галочки слева от нужных названий и сохрани снова.")
        ev = self.ask({"action": "save", "items": items, "interest": p.get("interest", [""])[0],
                       "digest": {"times": [t for t in p.get("time", []) if t], "timezone": p.get("timezone", [""])[0].strip()}},
                      timeout=120)
        if ev["event"] != "saved":
            raise RuntimeError(ev.get("message", "VM вернула неожиданный ответ"))
        self.done = ev

    def rows(self):
        out = []
        for it in sorted(self.data["items"], key=lambda x: x["title"].casefold()):
            cid, mode = int(it["id"]), it.get("mode") or "core"
            user = f"@{it['username']}" if it.get("username") else ""
            opts = "".join(f'<option value="{v}"{" selected" if mode == v else ""}>{label}</option>' for v, label in MODES)
            out.append(f'<div class="row" data-s="{esc((it["title"] + " " + user).casefold())}">'
                       f'<input type="checkbox" name="c" value="{cid}" id="c{cid}"{" checked" if it.get("mode") else ""}>'
                       f'<label for="c{cid}"><b>{esc(it["title"])}</b><span class="muted">{esc(user)} · {days_ago(it.get("last"))}</span>'
                       f'</label><select name="m{cid}">{opts}</select></div>')
        return "\n".join(out)

    def page_form(self):
        prof = self.data.get("profile") or {}
        dig = self.data.get("digest") or {}
        times = dig.get("times") or ["09:00", "20:00"]
        time_inputs = "".join(f'<input type="time" name="time" value="{esc(t)}" required>' for t in times)
        return PAGE.format(title="Что читать", body=f"""{STYLE}
<div class="card ok"><b>Шаг 1.</b> Поставь галочки <b>слева от названий</b> каналов, из которых хочешь видеть темы.
Список можно сузить поиском: набери слово (например, <code>python</code>) и нажми <b>«Отметить все видимые»</b>.</div>
<input id="q" placeholder="Поиск по названию…" oninput="f()" autocomplete="off">
<div class="tools"><button type="button" class="sec" onclick="tick(true)">Отметить все видимые</button>
<button type="button" class="sec" onclick="tick(false)">Снять все отметки</button>
<span class="muted">Отмечено: <b id="n">{sum(1 for it in self.data['items'] if it.get('mode'))}</b> из {len(self.data['items'])}</span></div>
<form method="post" action="/save" onsubmit="return ok()"><input type="hidden" name="csrf" value="{self.csrf}">
<div class="list">{self.rows()}</div>
<div class="card"><label for="interest"><b>Шаг 2.</b> Что тебе нужно и что шум — своими словами. Это главный фильтр: нейросеть будет сверяться с этим текстом.</label>
<textarea id="interest" name="interest" rows="8">{esc(prof.get("interest", ""))}</textarea></div>
<div class="card"><label><b>Шаг 3.</b> Во сколько присылать подборку (по твоему времени)</label>{time_inputs}
<input name="timezone" value="{esc(dig.get("timezone", "UTC"))}" required title="Часовой пояс, например Europe/Chisinau"></div>
<p id="warn" class="err" hidden>Сначала отметь хотя бы один канал — сейчас не выбран ни один.</p>
<button type="submit">Сохранить выбор</button> <span class="muted">отмечено каналов: <b id="n2">{sum(1 for it in self.data['items'] if it.get('mode'))}</b></span></form>
<script>
function n(){{var k=document.querySelectorAll('input[name=c]:checked').length;document.getElementById('n').textContent=k;document.getElementById('n2').textContent=k;return k}}
function f(){{var q=document.getElementById('q').value.toLowerCase();document.querySelectorAll('.row').forEach(function(r){{r.style.display=r.dataset.s.indexOf(q)<0?'none':''}})}}
function tick(on){{document.querySelectorAll('.row').forEach(function(r){{if(r.style.display!=='none')r.querySelector('input').checked=on}});n()}}
function ok(){{var k=n();document.getElementById('warn').hidden=k>0;return k>0}}
document.querySelectorAll('input[name=c]').forEach(function(c){{c.onchange=n}});
</script>""")

    def page_done(self):
        d = self.done
        dig = d.get("digest") or (self.data.get("digest") or {})
        ver = d.get("profile_version")
        ver = f" Профиль интересов записан (версия №{ver})." if d.get("profile_version") and not d.get("selftest") else ""
        times = ", ".join(dig.get("times") or []) + (f" ({dig.get('timezone')})" if dig.get("timezone") else "")
        return PAGE.format(title="Выбор сохранён", body=f"""
<div class="card ok"><b>Сохранено.</b> Выбрано каналов: {d.get("channels", 0)}.{ver}</div>
<div class="card">Подборка будет приходить в {esc(times)}.</div>
<div class="card">Вернись в чат с агентом и напиши <b>«выбрал»</b> — он проверит, что каналы читаются, и посчитает нагрузку.</div>""")

    def page_error(self):
        return PAGE.format(title="Не получилось", body=f"""
<div class="card err">{esc(self.error)}</div>
<form method="get" action="/"><button type="submit">Попробовать снова</button></form>""")

    def render_get(self):
        try:
            self.ensure_loaded()
            return self.page_done() if self.done else self.page_form()
        except (RuntimeError, OSError) as e:
            self.error = str(e)
            return self.page_error()

    def render_post(self, path, p):
        try:
            if path == "/save":
                self.do_save(p)
            return self.page_done()
        except (RuntimeError, OSError) as e:
            self.error = str(e)
            return self.page_error()


class Handler(BaseHTTPRequestHandler):
    app = None

    def reply(self, text, status=200):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(self.app.render_get())

    def do_POST(self):
        bad = wizard.check_content_length(self.headers, MAX_POST_BYTES)
        if bad:
            return self.reply(bad[1], bad[0])
        n = int(self.headers.get("Content-Length").strip())
        try:
            body = self.rfile.read(n).decode("utf-8")
        except UnicodeDecodeError:
            return self.reply("<html><body>Некорректное тело запроса.</body></html>", 400)
        params = parse_qs(body)
        if params.pop("csrf", [None])[0] != self.app.csrf:
            return self.reply("<html><body>Форма устарела — обнови страницу.</body></html>", 403)
        self.reply(self.app.render_post(self.path, params))

    def log_message(self, *args):
        pass


def make_server(picker, port=8767):
    Handler.app = picker
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    picker.http = httpd
    return httpd


def serve(picker, port=8767, open_browser=True):
    httpd = make_server(picker, port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"Страница выбора каналов открыта: {url} (адрес виден только на этом компьютере)", flush=True)
    threading.Timer(LIFETIME_S, httpd.shutdown).start()
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
