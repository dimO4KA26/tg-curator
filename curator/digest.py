#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Дайджест: отбор постов по баллам, склейка дублей, оформление и отправка.

У каждого поста — своё сообщение с кнопками 👍/👎: фидбек привязан к конкретному
посту. «Не уверен» — посты чуть ниже порога: их показываем специально, чтобы
учиться на сомнительных случаях."""
import hashlib
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from . import db
from .urlnorm import normalize_url

PAUSE_S = 1.0          # Bot API: не больше одного сообщения в секунду в один чат
SPAN = 2               # «не уверен» — это балл в пределах SPAN ниже порога
SIMILARITY = 0.65      # порог Jaccard для нормализованных слов заголовка/сводки
CATEGORY_BUTTONS = 12  # Telegram-кнопок категорий, не считая «Всё»


def _as_dict(row):
    """sqlite3.Row и dict приводим к обычному словарю без изменения исходной строки."""
    if isinstance(row, dict):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    try:
        return dict(row)
    except (TypeError, ValueError):
        return dict(vars(row))


def _get(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    keys = getattr(row, "keys", None)
    if callable(keys) and name in keys():
        return row[name]
    return getattr(row, name, default)


def _score(row):
    try:
        return float(_get(row, "score", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _source_key(row):
    """Стабильный признак канала/фида для лимита постов на источник."""
    for name in ("source_id", "channel_id"):
        value = _get(row, name)
        if value not in (None, ""):
            return name, str(value)
    title = _get(row, "channel_title") or _get(row, "source_title")
    if title:
        return "title", str(title).casefold()
    for name in ("source", "source_kind", "kind"):
        value = _get(row, name)
        if value not in (None, ""):
            return name, str(value).casefold()
    # У синтетических строк без источника не блокируем все посты одним лимитом.
    post_id = _get(row, "id")
    return "post", str(post_id if post_id is not None else id(row))


def _word_set(value):
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return set(re.findall(r"[^\W_]+", text, flags=re.UNICODE))


def _words(row):
    """Нормализованное множество слов из заголовка или сводки."""
    # Заголовок имеет приоритет; summary используется, если отдельного
    # заголовка нет (именно так устроены строки из posts/scores).
    return _word_set(_get(row, "title", "") or _get(row, "summary", "") or _get(row, "text", ""))


def _canonical(row):
    value = str(_get(row, "canonical_url", "") or _get(row, "canonical", "") or "").strip()
    if not value:
        return ""
    try:
        return normalize_url(value) or value
    except (TypeError, ValueError):
        return value


def _similar(a, b, threshold=SIMILARITY):
    """Сходство по каноническому URL или Jaccard слов (>= 0.65 по умолчанию)."""
    ca, cb = _canonical(a), _canonical(b)
    if ca and cb and ca == cb:
        return True
    wa, wb = _words(a), _words(b)
    if wa and wb and len(wa & wb) / len(wa | wb) >= threshold:
        return True
    # Если заголовки различаются, но сводки описывают одну новость, не
    # теряем совпадение только из-за различий в заголовках.
    sa, sb = _word_set(_get(a, "summary", "")), _word_set(_get(b, "summary", ""))
    return bool(sa and sb) and len(sa & sb) / len(sa | sb) >= threshold


def cluster_similar(rows, threshold=SIMILARITY):
    """Склеивает похожие посты, оставляя лучший по баллу.

    В копию оставшегося поста попадает ``also`` — список словарей остальных
    постов кластера. ``format_item`` превращает их в экранированные ссылки
    «Также в: …». Сходство рассматривается и по каноническому URL, и по
    Jaccard нормализованных слов; пустые URL не склеивают посты между собой.
    Исходные строки и их порядковые id не изменяются.
    """
    items = [_as_dict(row) for row in rows]
    # Стабильная сортировка: при равных баллах сохраняем порядок candidates.
    ordered = sorted(items, key=lambda row: -_score(row))
    clusters = []
    for row in ordered:
        matching = [cluster for cluster in clusters
                    if any(_similar(row, member, threshold) for member in cluster)]
        if not matching:
            clusters.append([row])
            continue
        target = matching[0]
        for other in matching[1:]:
            target.extend(other)
            clusters.remove(other)
        target.append(row)

    result = []
    for members in clusters:
        members = sorted(members, key=lambda row: -_score(row))
        best = dict(members[0])
        others = [dict(member) for member in members[1:]]
        if others:
            best["also"] = others
        result.append(best)
    return sorted(result, key=lambda row: -_score(row))


def _source_limit(value):
    if value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 5


def choose(rows, threshold, max_items, per_topic, borderline_n, span=SPAN,
           max_items_per_source=5, max_per_source=None):
    """(основные, спорные). Основные — не ниже порога, не больше per_topic на одну тему.

    Спорные — из диапазона [порог − span, порог). rows уже идут по убыванию балла.
    Если задан ``max_items_per_source``, общий лимит относится к основным и спорным
    постам вместе: один канал не занимает весь выпуск. ``max_per_source`` — короткий
    алиас для вызовов из старых скриптов.
    """
    if max_per_source is not None:
        max_items_per_source = max_per_source
    limit = _source_limit(max_items_per_source)
    main, per, unsure = [], Counter(), []
    per_source = Counter()

    def source_allowed(row):
        if limit is None:
            return True
        key = _source_key(row)
        return per_source[key] < limit

    def take(row, target):
        target.append(row)
        per_source[_source_key(row)] += 1

    for r in rows:
        if r["score"] >= threshold:
            # Лимиты считаем только для постов, которые действительно попадут
            # в результат; иначе отброшенные из-за max_items посты съедали бы
            # место у «не уверен» постов того же источника.
            if len(main) < max_items and per[r["topic"]] < per_topic and source_allowed(r):
                main.append(r)
                per[r["topic"]] += 1
                per_source[_source_key(r)] += 1
        elif len(unsure) < borderline_n and r["score"] >= threshold - span and source_allowed(r):
            take(r, unsure)
    return main, unsure


def _category_names(source):
    if source is None:
        return []
    if hasattr(source, "execute"):          # Connection: активные категории из БД
        source = db.active_categories(source)
    if isinstance(source, dict):
        source = source.get("categories", [])
    names, seen = [], set()
    for raw in source:
        name = str(raw or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        names.append(name)
    return sorted(names, key=lambda value: (value.casefold(), value))


def category_callback(category):
    """Компактный callback_data для категории; всегда короче 64 байт."""
    token = hashlib.sha1(str(category).encode("utf-8")).hexdigest()[:8]
    return "t:" + token


# Явный алиас делает назначение функции понятным и не ломает вызовы с другим именем.
category_callback_data = category_callback


def categories_keyboard(source=None, limit=CATEGORY_BUTTONS, categories=None):
    """Inline-клавиатура «Всё» + до 12 активных категорий.

    ``source`` может быть Connection (тогда категории читаются из БД) или просто
    iterable названий — так же просто проверять клавиатуру в тестах. Ключевое
    ``categories`` позволяет явно передать названия вместо Connection.
    """
    if isinstance(limit, (list, tuple, set, dict)):
        # Допустим и categories_keyboard(conn, ["AI", "News"]).
        categories, limit = limit, CATEGORY_BUTTONS
    if categories is not None:
        source = categories
    category_names = _category_names(source)[:max(0, int(limit))]
    buttons = [{"text": "Всё", "callback_data": "t:all"}]
    used = set()
    for index, category in enumerate(category_names):
        data = category_callback(category)
        # Коллизия восьмисимвольного sha1 крайне мала, но не даём двумя
        # кнопкам получить один callback: добавляем индекс только при ней.
        if data in used:
            data = f"{data}:{index}"
        used.add(data)
        buttons.append({"text": category, "callback_data": data})
    # По две кнопки в ряду: компактно, но первая кнопка всегда «Всё».
    return {"inline_keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)]}


def categories_text():
    return "📋 Подборка по категориям\nВыбирай вкладку — покажем свежие оценённые посты."


# Быстрые причины дизлайка: короткий код для callback_data → текст в labels.reason.
QUICK_REASONS = (("ad", "Реклама"), ("off", "Не тема"), ("dup", "Повтор"), ("low", "Вода"))
REASON_TEXT_BY_CODE = dict(QUICK_REASONS)
REASONS_BY_CODE = REASON_TEXT_BY_CODE
REASON_CODE_BY_TEXT = {text: code for code, text in QUICK_REASONS}
TEXT_REASON_CODE = "txt"
TEXT_REASON_LABEL = "✍️ Своя причина"


def keyboard(post_id, label=0, reason=""):
    """Кнопки под постом. label — уже выбранное (1, -1 или 0): отмечается галочкой.

    После 👎 ниже появляются быстрые причины (и «своя причина» текстом):
    выбранная отмечается ✅. callback_data вида ``r:<post_id>:<code>``
    всегда укладывается в лимит Telegram в 64 байта.
    """
    rows = [[
        {"text": "👍 ✅" if label == 1 else "👍", "callback_data": f"u{post_id}"},
        {"text": "👎 ✅" if label == -1 else "👎", "callback_data": f"d{post_id}"}]]
    if label == -1:
        raw = str(reason or "").strip()
        selected = REASON_TEXT_BY_CODE.get(raw, REASON_TEXT_BY_CODE.get(raw.lower(), raw))
        quick = []
        for code, text in QUICK_REASONS:
            quick.append({"text": f"{text} ✅" if selected == text else text,
                          "callback_data": f"r:{post_id}:{code}"})
        rows.append(quick[:2])
        rows.append(quick[2:])
        is_custom = bool(selected) and selected not in REASON_CODE_BY_TEXT
        rows.append([{"text": f"{TEXT_REASON_LABEL} ✅" if is_custom else TEXT_REASON_LABEL,
                      "callback_data": f"r:{post_id}:{TEXT_REASON_CODE}"}])
    return {"inline_keyboard": rows}


MORE_BATCH_SIZE = 10
MORE_CALLBACK_DATA = "more:10"
MORE_BUTTON_TEXT = "Показать ещё 10"
MORE_TEXT = "Ещё остались посты, не вошедшие в подборку."


def more_keyboard():
    """Отдельная короткая кнопка в конце выпуска: следующая десятка непоказанных."""
    return {"inline_keyboard": [[{"text": MORE_BUTTON_TEXT, "callback_data": MORE_CALLBACK_DATA}]]}


show_more_keyboard = more_keyboard


def _also_entries(row):
    raw = _get(row, "also", None)
    if raw is None:
        raw = _get(row, "also_rows", None)
    if raw is None:
        raw = _get(row, "also_links", [])
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or isinstance(raw, dict):
        raw = [raw]
    entries = []
    for item in raw:
        if isinstance(item, (tuple, list)):
            if len(item) >= 2:
                first, second = str(item[0]), str(item[1])
                if first.startswith(("http://", "https://")):
                    link, title = first, second
                else:
                    title, link = first, second
            elif item:
                link = title = str(item[0])
            else:
                continue
        elif isinstance(item, dict) or hasattr(item, "keys"):
            link = (_get(item, "link", "") or _get(item, "url", "") or
                    _get(item, "canonical_url", "") or _get(item, "canonical", "") or "#")
            title = (_get(item, "channel_title", "") or _get(item, "source_title", "") or
                     _get(item, "title", "") or _get(item, "source_kind", "") or
                     _get(item, "source", "") or link)
        else:
            link = title = str(item)
        entries.append((str(link or "#"), str(title or link or "другой источник")))
    return entries


def format_item(row, kind):
    mark = "❓ Не уверен: " if kind == "borderline" else ""
    topic = escape(str(_get(row, "topic", "") or ""))
    score = escape(str(_get(row, "score", 0)))
    summary = escape(str(_get(row, "summary", "") or ""))
    link = str(_get(row, "link", "") or _get(row, "url", "") or
               _get(row, "canonical_url", "") or _get(row, "canonical", "") or "#")
    channel = str(_get(row, "channel_title", "") or _get(row, "source_title", "") or
                  _get(row, "platform", "") or "")
    lines = [f'<b>{topic} · {score}/10</b>', f'{mark}{summary}']

    # source_kind · category · площадка. Для старых синтетических строк без
    # метаданных эта строка не появляется, а формат прежних карточек не меняется.
    source = str(_get(row, "source_kind", "") or _get(row, "source", "") or
                 _get(row, "kind", "") or _get(row, "platform", "") or "")
    category = str(_get(row, "category", "") or _get(row, "source_category", "") or "")
    meta = [value for value in (source, category, channel) if value]
    link_html = f'<a href="{escape(link, quote=True)}">Открыть пост</a>'
    if source or category:
        # Не дублируем площадку, если она уже названа как источник.
        if channel and channel.casefold() in {value.casefold() for value in meta[:2]}:
            meta = meta[:2]
        lines.append("<i>" + " · ".join(escape(value) for value in meta) + "</i>")
    # Прежняя строка ссылки сохраняется и для старых, и для новых карточек.
    lines.append(link_html + f' · <i>{escape(channel)}</i>')

    also = _also_entries(row)
    if also:
        links = [f'<a href="{escape(url, quote=True)}">{escape(title)}</a>' for url, title in also]
        lines.append("Также в: " + ", ".join(links))
    return "\n".join(lines)


def header_text(main, borderline, now):
    when = now.strftime("%d.%m %H:%M")
    if not main and not borderline:
        return f"📋 Подборка · {when}\nПо твоим темам за последние сутки ничего не набралось."
    parts = [f"📋 Подборка · {when}"]
    if main:
        topics = sorted({r["topic"] for r in main}, key=str.casefold)
        parts.append(f"{len(main)} постов · темы: {', '.join(escape(t) for t in topics)}")
    if borderline:
        parts.append(f"❓ {len(borderline)} спорных — оцени их кнопками, это учитывается в отборе")
    parts.append("Ниже каждый пост отдельно: 👍 — пригодилось, 👎 — не нужно.")
    return "\n".join(parts)


def _tag_kind(row, kind):
    item = _as_dict(row)
    item["_digest_kind"] = kind
    return item


def _clean_cluster(row):
    row.pop("_digest_kind", None)
    for other in row.get("also", []):
        if isinstance(other, dict):
            other.pop("_digest_kind", None)
    return row


def build(st, conn, test=False):
    """Что показать сейчас: заголовок и списки постов. Ничего не отправляет и не помечает."""
    profile = db.current_profile(conn)
    rows = db.candidates(conn, profile, db.now() - st.lookback_hours * 3600)
    main, borderline = choose(rows, profile["threshold"], st.max_items, st.max_items_per_topic,
                              st.borderline_items,
                              max_items_per_source=getattr(st, "max_items_per_source", 5))
    if test:
        main, borderline = main[:2], borderline[:1]
    # Склеиваем основной и спорный списки вместе, иначе одна новость могла бы
    # появиться дважды с разными метками. Лучший пост наследует метку main.
    clustered = cluster_similar([_tag_kind(row, "main") for row in main] +
                                [_tag_kind(row, "borderline") for row in borderline])
    main, borderline = [], []
    for row in clustered:
        kinds = [row.get("_digest_kind")] + [other.get("_digest_kind", "")
                                             for other in row.get("also", []) if isinstance(other, dict)]
        _clean_cluster(row)
        (main if "main" in kinds else borderline).append(row)
    return profile, main, borderline


def _digest_ids(row):
    """id карточки и всех постов, ссылки на которые показаны в ней."""
    first = _get(row, "id")
    if first is not None:
        yield first
    for other in _get(row, "also", []) or []:
        if isinstance(other, dict) or hasattr(other, "keys"):
            post_id = _get(other, "id")
            if post_id is not None:
                yield post_id


def _lookback_hours(st):
    try:
        return max(0, int(getattr(st, "lookback_hours", 24)))
    except (TypeError, ValueError):
        return 24


def _profile_threshold(profile):
    try:
        return float(_get(profile, "threshold", 6))
    except (TypeError, ValueError):
        return 6.0


def has_more_candidates(conn, st, profile=None):
    """Есть ли ещё непоказанные оценённые посты за lookback (порог — как у кандидатов)."""
    if profile is None:
        profile = db.current_profile(conn)
    if not profile:
        return False
    rows = db.candidates(conn, profile, db.now() - _lookback_hours(st) * 3600, limit=1)
    return bool(rows)


has_more = has_more_candidates


def more_candidates(conn, st, limit=MORE_BATCH_SIZE, profile=None):
    """Следующие непоказанные посты для «Показать ещё»: [(row, kind), …].

    Берём лучшие по баллу через db.candidates (он сам исключает уже показанные
    и размеченные) — ровно до ``limit`` карточек без склейки внутри десятки:
    пользователь явно попросил следующую десятку. kind — по порогу профиля.
    """
    if profile is None:
        profile = db.current_profile(conn)
    if not profile:
        return []
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = MORE_BATCH_SIZE
    limit = max(1, min(limit, MORE_BATCH_SIZE))
    rows = db.candidates(conn, profile, db.now() - _lookback_hours(st) * 3600, limit=limit)
    threshold = _profile_threshold(profile)
    return [(row, "main" if _score(row) >= threshold else "borderline") for row in rows]


def _latest_digest_id(conn, profile=None):
    row = conn.execute("SELECT MAX(id) FROM digests").fetchone()
    if row and row[0] is not None:
        return int(row[0])
    try:
        version = int(_get(profile, "version", 0) or 0)
    except (TypeError, ValueError):
        version = 0
    return db.create_digest(conn, version)


def _send_post_cards(conn, bot, base, digest_id, cards, pause_before_first=True):
    """Карточки по одной, с паузой Bot API; каждую отмечаем в digest_items."""
    sent = 0
    for index, (row, kind) in enumerate(cards):
        if index or pause_before_first:
            time.sleep(PAUSE_S)
        message = bot.call("sendMessage", {**base, "text": format_item(row, kind),
                                           "reply_markup": keyboard(row["id"])})
        # Ссылки на другие источники тоже считаются показанными, иначе та же
        # новость вернётся отдельной карточкой в следующем показе.
        for post_id in _digest_ids(row):
            db.add_digest_item(conn, digest_id, post_id, kind, message["message_id"])
        sent += 1
    return sent


def send_next(st, conn, bot, chat_id, limit=MORE_BATCH_SIZE, digest_id=None, cards=None, profile=None):
    """Отправляет следующую десятку в чат; помечает её в последнем выпуске.

    Возвращает (отправлено, digest_id). cards можно передать готовые
    (feedback уже посмотрел их, чтобы ответить «больше нет» на пустой остаток).
    """
    if cards is None:
        cards = more_candidates(conn, st, limit=limit, profile=profile)
    if not cards:
        return 0, digest_id
    if digest_id is None:
        digest_id = _latest_digest_id(conn, profile)
    base = {"chat_id": chat_id, "parse_mode": "HTML", "disable_web_page_preview": True,
            "disable_notification": False}
    sent = _send_post_cards(conn, bot, base, digest_id, cards, pause_before_first=False)
    return sent, digest_id


send_more = send_next


def send(st, conn, bot, timezone_name, now=None, test=False, log=print):
    """Собирает выпуск и рассылает: заголовок, затем по сообщению на пост с кнопками.

    test — тихая отправка (без звука) и не больше двух постов. Возвращает
    (id выпуска, основных, спорных). Под заголовком всегда есть вкладки категорий.
    """
    now = now or datetime.now(ZoneInfo(timezone_name))
    chat_id = db.get_meta(conn, "chat_id")
    if not chat_id:
        raise RuntimeError("не знаю, кому слать подборку — напиши боту любое сообщение, например /start")
    profile, main, borderline = build(st, conn, test)
    base = {"chat_id": chat_id, "parse_mode": "HTML", "disable_web_page_preview": True, "disable_notification": test}
    bot.call("sendMessage", {**base, "text": header_text(main, borderline, now),
                             "reply_markup": categories_keyboard(conn)})
    digest_id = db.create_digest(conn, profile["version"])
    cards = [(row, "main") for row in main] + [(row, "borderline") for row in borderline]
    _send_post_cards(conn, bot, base, digest_id, cards)
    if has_more_candidates(conn, st, profile):
        bot.call("sendMessage", {**base, "text": MORE_TEXT, "reply_markup": more_keyboard()})
    log(f"выпуск №{digest_id}: постов {len(main)}, спорных {len(borderline)}")
    return digest_id, len(main), len(borderline)
