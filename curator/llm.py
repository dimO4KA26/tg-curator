#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Единый клиент LLM: любой OpenAI-совместимый endpoint (Google, Groq, OpenRouter…). Только stdlib."""
import json
import urllib.error
import urllib.request

RETRYABLE = (408, 409, 429, 500, 502, 503, 504, 529)   # с этими кодами стоит попробовать другого провайдера


class LlmError(Exception):
    """Ответа нет: сеть, лимит, отказ сервера. В тексте ошибки никогда не бывает ключа."""

    def __init__(self, message, status=0, retryable=False):
        super().__init__(message)
        self.status, self.retryable = status, retryable


def chat(provider, messages, api_key, timeout=120, extra=None):
    """Один запрос chat/completions. Возвращает (текст ответа, usage, название модели)."""
    body = {"model": provider.model, "messages": messages, "temperature": 0}
    body.update(extra or {})
    req = urllib.request.Request(
        provider.base_url + "/chat/completions", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        text = e.read()[:300].decode("utf-8", "replace").replace(api_key, "<ключ>")
        raise LlmError(f"{provider.name}: HTTP {e.code} {text}".strip(), status=e.code, retryable=e.code in RETRYABLE) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LlmError(f"{provider.name}: сеть недоступна ({type(e).__name__})", retryable=True) from None
    except ValueError:
        raise LlmError(f"{provider.name}: ответ не JSON", retryable=True) from None
    try:
        choice = data["choices"][0]["message"]
        content = (choice.get("content") or "").strip()
        if not content:
            raise KeyError("empty")
    except (KeyError, IndexError, TypeError):
        raise LlmError(f"{provider.name}: пустой ответ модели", retryable=True) from None
    return content, data.get("usage") or {}, data.get("model") or provider.model
