#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Страница выбора каналов и источников на этом ПК: список приходит с VM по ssh,
выбор уходит туда же. Запуск: python -m curator pick [--selftest] [--no-browser] [--port 8767]"""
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
CHANNEL_MODES = MODES + (("muted", "не читаем"),)
SOURCE_MODES = CHANNEL_MODES
DEFAULT_CATEGORY = "Общее"
STYLE = """<style>
.row{display:flex;gap:10px;align-items:flex-start;border-bottom:1px solid #222;padding:6px 0;flex-wrap:wrap}
.row input[type=checkbox]{width:auto;margin:16px 0 0;transform:scale(1.5);accent-color:#4a9df0}
.row label{flex:1;cursor:pointer;margin:0;min-width:180px}.row label span{display:block}
.row select{font:15px system-ui;background:#0d0d0d;color:#eee;border:1px solid #333;border-radius:6px;padding:6px;margin-top:10px}
.row input.category-input{font:14px system-ui;background:#0d0d0d;color:#eee;border:1px solid #333;border-radius:6px;padding:6px;margin-top:10px;width:130px;box-sizing:border-box}
textarea{width:100%;box-sizing:border-box;font:16px/1.45 system-ui;padding:10px;border-radius:8px;border:1px solid #333;background:#0d0d0d;color:#eee;margin:4px 0}
input[type=time]{width:auto;margin:4px 10px 12px 0}
.tools{margin:10px 0}.tools .muted{margin-left:8px}
.tabs{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}.tabs button{margin:0;padding:7px 11px;font-size:14px}
.tabs button.active{background:#4a9df0}.section-title{margin:16px 0 4px;color:#aaa}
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


def _first(params, name, default=""):
    value = params.get(name, default)
    if isinstance(value, (list, tuple)):
        return value[0] if value else default
    return value


def _category(value):
    return str(value or DEFAULT_CATEGORY).strip() or DEFAULT_CATEGORY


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

    def _channel_category(self, params, channel_id):
        for name in (f"cat{channel_id}", f"cat_{channel_id}", f"category{channel_id}",
                     f"category_{channel_id}", f"channel_category{channel_id}", f"channel_category_{channel_id}"):
            value = _first(params, name, None)
            if value is not None:
                return _category(value)
        return None

    def _source_updates(self, params):
        """Собирает изменения источников как из полей формы, так и из JSON в тестах."""
        data = self.ensure_loaded()
        updates = {}
        for source in data.get("sources", []):
            try:
                source_id = int(source["id"])
            except (KeyError, TypeError, ValueError):
                continue
            mode = None
            for name in (f"sm{source_id}", f"sm_{source_id}", f"source_m{source_id}",
                         f"source_mode{source_id}", f"source_mode_{source_id}"):
                value = _first(params, name, None)
                if value is not None:
                    mode = str(value)
                    break
            category = None
            for name in (f"scat{source_id}", f"scat_{source_id}", f"source_cat{source_id}",
                         f"source_category{source_id}", f"source_category_{source_id}"):
                value = _first(params, name, None)
                if value is not None:
                    category = _category(value)
                    break
            if mode is not None or category is not None:
                update = updates.setdefault(source_id, {"id": source_id})
                if mode is not None:
                    update["mode"] = mode
                if category is not None:
                    update["category"] = category

        # Дополнительный формат для прямых вызовов do_save/render_post: sources=[{id, mode, category}].
        raw = params.get("sources")
        if isinstance(raw, dict):
            raw = [{"id": key, **(value if isinstance(value, dict) else {"category": value})}
                   for key, value in raw.items()]
        if isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                try:
                    source_id = int(entry["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                update = updates.setdefault(source_id, {"id": source_id})
                if entry.get("mode") not in (None, ""):
                    update["mode"] = str(entry["mode"])
                if "category" in entry:
                    update["category"] = _category(entry.get("category"))
        return list(updates.values())

    def do_save(self, p):
        """p — словарь списков: c — отмеченные id, m<id> — режим Telegram-канала.

        cat<id> — категория канала, scat<id>/sm<id> — категория и режим
        не-Telegram источника. Если новых полей нет, запрос полностью совпадает
        со старым форматом и сохранение работает как раньше.
        """
        data = self.ensure_loaded()
        by_id = {int(it["id"]): it for it in data["items"]}
        modes = {}
        for key, value in p.items():
            if key.startswith("m") and key[1:].lstrip("-").isdigit():
                modes[key[1:]] = _first(p, key, "core")
        channel_categories = []
        categories_by_id = {}
        for channel_id in by_id:
            category = self._channel_category(p, channel_id)
            if category is not None:
                channel_categories.append({"id": channel_id, "category": category})
                categories_by_id[channel_id] = category
        items = []
        for raw_id in p.get("c", []):
            if not str(raw_id).lstrip("-").isdigit():
                continue
            channel_id = int(raw_id)
            item = {"id": channel_id, "mode": modes.get(str(channel_id), "core"),
                    "title": by_id.get(channel_id, {}).get("title", ""),
                    "username": by_id.get(channel_id, {}).get("username", "")}
            if channel_id in categories_by_id:
                item["category"] = categories_by_id[channel_id]
            items.append(item)
        source_updates = self._source_updates(p)
        if not items and not source_updates and not channel_categories:
            raise RuntimeError("Не отмечен ни один канал. Поставь галочки слева от нужных названий и сохрани снова.")
        request = {"action": "save", "items": items, "interest": _first(p, "interest", ""),
                   "digest": {"times": [t for t in p.get("time", []) if t],
                              "timezone": _first(p, "timezone", "").strip()}}
        if not items:
            # Не мутим все каналы при сохранении только категорий/источников.
            request["apply_channels"] = False
        if channel_categories:
            request["channel_categories"] = channel_categories
        if source_updates:
            request["sources"] = source_updates
        ev = self.ask(request, timeout=120)
        if ev["event"] != "saved":
            raise RuntimeError(ev.get("message", "VM вернула неожиданный ответ"))
        self.done = ev

    def categories(self):
        """Категории для вкладок и datalist, без дублей и с безопасным порядком."""
        data = self.data or {}
        names, seen = [], set()
        values = list(data.get("categories") or [])
        values += [it.get("category") for it in data.get("items", [])]
        values += [it.get("category") for it in data.get("sources", [])]
        for raw in values:
            name = str(raw or "").strip()
            if not name or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            names.append(name)
        return sorted(names, key=lambda value: (value.casefold(), value))

    def channel_rows(self):
        out = []
        for it in sorted(self.data["items"], key=lambda x: x["title"].casefold()):
            cid, mode = int(it["id"]), it.get("mode") or "core"
            category = _category(it.get("category"))
            user = f"@{it['username']}" if it.get("username") else ""
            opts = "".join(f'<option value="{v}"{" selected" if mode == v else ""}>{label}</option>'
                           for v, label in CHANNEL_MODES)
            checked = it.get("mode") in ("core", "peripheral")
            out.append(f'<div class="row channel" data-kind="channel" data-s="{esc((it["title"] + " " + user).casefold())}" '
                       f'data-category="{esc(category)}">'
                       f'<input type="checkbox" name="c" value="{cid}" id="c{cid}"{" checked" if checked else ""}>'
                       f'<label for="c{cid}"><b>{esc(it["title"])}</b><span class="muted">{esc(user)} · {days_ago(it.get("last"))}</span>'
                       f'</label><input class="category-input" type="text" name="cat{cid}" value="{esc(category)}" '
                       f'list="category-list" title="Категория канала">'
                       f'<select name="m{cid}">{opts}</select></div>')
        return "\n".join(out)

    def source_rows(self):
        out = []
        for it in sorted(self.data.get("sources", []), key=lambda x: x["title"].casefold()):
            source_id = int(it["id"])
            category = _category(it.get("category"))
            mode = it.get("mode") or "core"
            opts = "".join(f'<option value="{v}"{" selected" if mode == v else ""}>{label}</option>'
                           for v, label in SOURCE_MODES)
            meta = str(it.get("kind") or "")
            if it.get("url"):
                meta += " · " + str(it["url"])
            out.append(f'<div class="row source" data-kind="source" '
                       f'data-s="{esc((str(it.get("title", "")) + " " + meta).casefold())}" '
                       f'data-category="{esc(category)}">'
                       f'<label><b>{esc(it.get("title", ""))}</b><span class="muted">{esc(meta)}</span></label>'
                       f'<input class="category-input" type="text" name="scat{source_id}" value="{esc(category)}" '
                       f'list="category-list" title="Категория источника">'
                       f'<select name="sm{source_id}">{opts}</select></div>')
        return "\n".join(out)

    def rows(self):
        channels, sources = self.channel_rows(), self.source_rows()
        return channels + ("\n" + sources if sources else "")

    def page_form(self):
        prof = self.data.get("profile") or {}
        dig = self.data.get("digest") or {}
        times = dig.get("times") or ["09:00", "20:00"]
        time_inputs = "".join(f'<input type="time" name="time" value="{esc(t)}" required>' for t in times)
        categories = self.categories()
        tabs = ['<button type="button" class="sec tab active" data-category="">Всё</button>']
        tabs += [f'<button type="button" class="sec tab" data-category="{esc(name)}">{esc(name)}</button>'
                 for name in categories]
        category_options = "".join(f'<option value="{esc(name)}"></option>' for name in categories)
        if not category_options:
            category_options = f'<option value="{DEFAULT_CATEGORY}"></option>'
        chosen_count = sum(1 for it in self.data["items"] if it.get("mode") in ("core", "peripheral"))
        return PAGE.format(title="Что читать", body=f"""{STYLE}
<div class="card ok"><b>Шаг 1.</b> Поставь галочки <b>слева от названий</b> каналов, из которых хочешь видеть темы.
Для каждого канала и источника укажи категорию; у источников можно выбрать режим <code>muted</code>.
Список можно сузить поиском или вкладкой категории.</div>
<div class="tabs" aria-label="Категории">{''.join(tabs)}</div>
<input id="q" placeholder="Поиск по названию…" oninput="f()" autocomplete="off">
<datalist id="category-list">{category_options}</datalist>
<div class="tools"><button type="button" class="sec" onclick="tick(true)">Отметить все видимые</button>
<button type="button" class="sec" onclick="tick(false)">Снять все отметки</button>
<span class="muted">Отмечено: <b id="n">{chosen_count}</b> из {len(self.data['items'])}</span></div>
<form method="post" action="/save" onsubmit="return ok()"><input type="hidden" name="csrf" value="{self.csrf}">
<div class="list">{self.rows()}</div>
<div class="card"><label for="interest"><b>Шаг 2.</b> Что тебе нужно и что шум — своими словами. Это главный фильтр: нейросеть будет сверяться с этим текстом.</label>
<textarea id="interest" name="interest" rows="8">{esc(prof.get("interest", ""))}</textarea></div>
<div class="card"><label><b>Шаг 3.</b> Во сколько присылать подборку (по твоему времени)</label>{time_inputs}
<input name="timezone" value="{esc(dig.get("timezone", "UTC"))}" required title="Часовой пояс, например Europe/Chisinau"></div>
<p id="warn" class="err" hidden>Сначала отметь хотя бы один канал — сейчас не выбран ни один.</p>
<button type="submit">Сохранить выбор</button> <span class="muted">отмечено каналов: <b id="n2">{chosen_count}</b></span></form>
<script>
var activeCategory = '';
function n(){{var k=document.querySelectorAll('input[name=c]:checked').length;document.getElementById('n').textContent=k;document.getElementById('n2').textContent=k;return k}}
function f(){{var q=document.getElementById('q').value.toLowerCase();var wanted=activeCategory.toLowerCase();document.querySelectorAll('.row').forEach(function(r){{var cat=(r.dataset.category||'').toLowerCase();var visible=(!wanted||cat===wanted)&&r.dataset.s.indexOf(q)>=0;r.style.display=visible?'':'none'}})}}
function tab(button){{activeCategory=button.dataset.category||'';document.querySelectorAll('.tab').forEach(function(b){{b.classList.toggle('active',b===button)}});f()}}
function tick(on){{document.querySelectorAll('.row').forEach(function(r){{var box=r.querySelector('input[type=checkbox]');if(box&&r.style.display!=='none')box.checked=on}});n()}}
function ok(){{var k=n();var sources=document.querySelectorAll('select[name^="sm"]').length;document.getElementById('warn').hidden=k>0||sources>0;return k>0||sources>0}}
document.querySelectorAll('.tab').forEach(function(b){{b.onclick=function(){{tab(b)}}}});
document.querySelectorAll('input[name=c]').forEach(function(c){{c.onchange=n}});
document.querySelectorAll('.category-input').forEach(function(input){{input.oninput=function(){{input.closest('.row').dataset.category=input.value.trim();f()}}}});
</script>""")

    def page_done(self):
        d = self.done
        dig = d.get("digest") or (self.data.get("digest") or {})
        ver = d.get("profile_version")
        ver = f" Профиль интересов записан (версия №{ver})." if d.get("profile_version") and not d.get("selftest") else ""
        source_note = f" Источников обновлено: {d['sources']}." if d.get("sources") is not None else ""
        times = ", ".join(dig.get("times") or []) + (f" ({dig.get('timezone')})" if dig.get("timezone") else "")
        return PAGE.format(title="Выбор сохранён", body=f"""
<div class="card ok"><b>Сохранено.</b> Выбрано каналов: {d.get("channels", 0)}.{source_note}{ver}</div>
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
