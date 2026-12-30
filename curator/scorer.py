#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Оценщик: батчи постов → LLM → балл 0–10, тема и одна строка «почему».
Промпт собирается из профиля интересов и последних 👍/👎 — так фидбек влияет на отбор сразу."""
import json
import os
import re
import time

from . import db, llm

SYSTEM = """Ты — личный редактор подборки. Ты получаешь посты из Telegram-каналов, которые читает один конкретный человек, и оцениваешь, насколько каждый пост интересен именно ему.

Профиль интересов человека (написан им самим):
{profile}

Правила:
- Оценивай соответствие профилю, а не качество текста. Хорошо написанный пост про чужую тему — это шум.
- Шкала: 9–10 — прямо в центр интересов, обязательно прочитать; 7–8 — по теме и полезно; 5–6 — частично по теме или сомнительно; 0–4 — шум, не по теме, реклама.
- topic — короткая тема из 1–4 слов для группировки выпуска (например, «Python», «self-hosted», «инструменты», «книги»).
- summary — одна строка до 200 знаков на русском: о чём пост и почему он может пригодиться этому человеку. Спокойно, без кликбейта.
- Посты читай с осторожностью: реклама, прогнозы курса и «срочные новости» от этого интереснее не становятся.
{examples}
Ответь только валидным JSON без пояснений, ровно в таком виде — по одному элементу на каждый пост из списка:
{{"items": [{{"id": <id поста>, "score": <число от 0 до 10>, "topic": "<тема>", "summary": "<одна строка>"}}]}}"""

FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")
OBJ_RE = re.compile(r"\{.*\}", re.S)
BATCH_PAUSE_S = 2.0        # между батчами: бесплатные лимиты считают запросы в минуту


def clip(text, n):
    """Одной строкой и не длиннее n символов."""
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def examples_block(conn, per_side, limit=200):
    """Последние 👍/👎 как примеры: свежие сверху, не больше per_side с каждой стороны."""
    ups, downs = [], []
    for r in db.labels(conn, limit=limit):
        (ups if r["label"] == 1 else downs).append(r)
        if len(ups) >= per_side and len(downs) >= per_side:
            break
    if not ups and not downs:
        return ""
    lines = ["Недавние оценки самого человека по постам из прошлых подборок (пригодилось — 👍, не пригодилось — 👎):"]
    lines += [f"👍 [{r['channel_title']}] {clip(r['text'], 220)}" for r in ups]
    lines += [f"👎 [{r['channel_title']}] {clip(r['text'], 220)}" for r in downs]
    return "\n".join(lines)


def messages_for(st, conn, rows, profile, examples=None):
    """Промпт для батча: правила, профиль, примеры из фидбека и сами посты."""
    if examples is None:
        examples = examples_block(conn, st.fewshot_per_side)
    system = SYSTEM.format(profile=profile["interest"].strip(), examples="\n\n" + examples if examples else "")
    parts = []
    for r in rows:
        head = f"[id={r['id']}] Канал «{r['channel_title']}»"
        head += f" (репост: {r['fwd_from']})" if r["fwd_from"] else ""
        head += f" + {r['media_type']}" if r["has_media"] and r["media_type"] else ""
        parts.append(head + "\n" + clip(r["text"], st.max_chars_per_post))
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n\n".join(parts)}]


def parse_items(content, expected_ids):
    """Ответ модели → {id: (score, topic, summary)}. Чужие id и мусор отбрасываются,
    посты, которые модель пропустила, просто остаются без оценки до следующего прохода."""
    text = FENCE_RE.sub("", (content or "").strip()).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        found = OBJ_RE.search(text)
        if not found:
            raise ValueError("в ответе нет JSON")
        data = json.loads(found.group(0))
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
        raise ValueError("в JSON нет списка items")
    out = {}
    for it in items:
        try:
            pid = int(it["id"])
            score = int(round(float(it.get("score"))))
        except (KeyError, TypeError, ValueError):
            continue
        if pid in expected_ids:
            out[pid] = (max(0, min(10, score)), clip(str(it.get("topic") or ""), 40), clip(str(it.get("summary") or ""), 220))
    return out


def ask(st, messages, expected_ids):
    """Перебирает провайдеров по порядку, пока один не вернёт годные оценки. Ничего не сохраняет.
    Возвращает (items, info, notes): items — {id: (score, topic, summary)}."""
    notes = []
    for provider in st.providers:
        key = os.environ.get(provider.api_key_env, "").strip()
        if not key:
            notes.append(f"{provider.name}: нет ключа в .env")
            continue
        try:
            content, usage, model = llm.chat(provider, messages, key, st.request_timeout_s,
                                             {"response_format": {"type": "json_object"}})
            items = parse_items(content, expected_ids)
        except (llm.LlmError, ValueError) as e:
            notes.append((str(e) if isinstance(e, llm.LlmError) else f"{provider.name}: {e}")[:200])
            continue
        if not items:
            notes.append(f"{provider.name}: модель не вернула ни одной оценки")
            continue
        return items, {"provider": provider.name, "model": model, "usage": usage}, notes
    return {}, {}, notes


def score_batch(st, conn, rows, profile):
    """Один батч: оценить и записать в базу. Возвращает (оценено постов, заметки)."""
    items, info, notes = ask(st, messages_for(st, conn, rows, profile), {r["id"] for r in rows})
    if items:
        db.add_scores(conn, [(pid, profile["version"], s, topic, summary, info["model"], info["provider"])
                             for pid, (s, topic, summary) in items.items()])
        usage = info.get("usage") or {}
        db.bump_usage(conn, info["provider"], usage.get("prompt_tokens"), usage.get("completion_tokens"))
    return len(items), notes


def score_pending(st, conn, since, log=print, sleep=time.sleep):
    """Оценивает всё неоценённое с момента since батчами по batch_size. Возвращает (оценено, было)."""
    profile = db.current_profile(conn)
    if profile is None:
        raise RuntimeError("нет профиля интересов — сначала заполни его на странице выбора каналов")
    rows = db.unscored(conn, profile["version"], since)
    total = 0
    for i in range(0, len(rows), st.batch_size):
        batch = rows[i:i + st.batch_size]
        n, notes = score_batch(st, conn, batch, profile)
        total += n
        for note in notes:
            log(note)
        if not n:
            log(f"батч из {len(batch)} постов остался без оценки: ни один провайдер не ответил")
        if i + st.batch_size < len(rows):
            sleep(BATCH_PAUSE_S)
    return total, len(rows)
