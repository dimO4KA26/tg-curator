#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Telegram Bot API без библиотек: отправка, длинный опрос getUpdates, кнопки.
Токен — секрет: в текстах ошибок его не бывает никогда."""
import json
import urllib.error
import urllib.request

BASE = "https://api.telegram.org"


class BotError(Exception):
    """Bot API не ответил или ответил ошибкой. Токен в сообщении никогда не встречается."""


class Bot:
    def __init__(self, token):
        self.token = token
        self.offset = None

    def call(self, method, payload=None, timeout=60):
        """POST /bot<token>/<method> → result."""
        req = urllib.request.Request(
            f"{BASE}/bot{self.token}/{method}", data=json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                answer = json.loads(r.read())
        except urllib.error.HTTPError as e:
            text = e.read()[:300].decode("utf-8", "replace").replace(self.token, "<токен>")
            raise BotError(f"{method}: HTTP {e.code} {text}".strip()) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise BotError(f"{method}: сеть ({type(e).__name__})") from None
        except ValueError:
            raise BotError(f"{method}: ответ не JSON") from None
        if not answer.get("ok"):
            raise BotError(f"{method}: {(answer.get('description') or '?')[:200]}".replace(self.token, "<токен>"))
        return answer.get("result")

    def me(self):
        return self.call("getMe")

    def poll(self, on_update, timeout=50):
        """Длинный опрос: ждёт обновления до timeout секунд. Обработчик должен терпеть повторы —
        если процесс упадёт до следующего опроса, Telegram пришлёт обновление ещё раз."""
        updates = self.call("getUpdates", {"timeout": timeout, "offset": self.offset,
                                           "allowed_updates": ["message", "callback_query"]}, timeout=timeout + 15) or []
        for update in updates:
            on_update(update)
            self.offset = update["update_id"] + 1
