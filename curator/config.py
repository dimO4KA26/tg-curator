#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Настройки: config.toml (обычные) + .env (секреты). Секреты в код и в git не попадают."""
import json
import os
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .db import SOURCE_KINDS

ROOT = Path(__file__).resolve().parent.parent
MODES = ("core", "peripheral", "muted")
BASE_SECRETS = ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_TOKEN")


class ConfigError(Exception):
    """В настройках чего-то не хватает — текст объясняет, чего именно."""


@dataclass(frozen=True)
class Channel:
    id: str                 # "@username" или числовой id (-100…)
    mode: str = "core"      # core | peripheral | muted


@dataclass(frozen=True)
class Source:
    kind: str               # rss, hn, github, … (см. db.SOURCE_KINDS)
    url: str
    title: str = ""
    category: str = "Общее"
    mode: str = "core"      # core | peripheral | muted
    config_json: str = "{}"  # настройки адаптера (mode/query/min_score/…) как JSON: у hn/devto/github url может быть пуст


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    model: str
    api_key_env: str        # имя переменной в .env, не сам ключ


@dataclass(frozen=True)
class Settings:
    root: Path
    db_path: Path
    session_path: Path
    channels: tuple
    sources: tuple
    collect_interval_min: int
    initial_history_hours: int
    max_posts_per_run: int
    min_chars: int
    exclude_regex: tuple
    batch_size: int
    score_hours: int
    max_chars_per_post: int
    request_timeout_s: int
    providers: tuple
    digest_times: tuple
    timezone: str
    lookback_hours: int
    max_items: int
    max_items_per_topic: int
    borderline_items: int
    fewshot_per_side: int
    profile: dict
    vm_host: str
    vm_user: str
    vm_key: str
    vm_dir: str
    owner_chat_id: int | None = None
    keep_days: int = 60
    max_items_per_source: int = 5


def parse_owner_chat_id(raw):
    """OWNER_CHAT_ID: пусто = не задан, иначе только целое число."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ConfigError("OWNER_CHAT_ID: ожидается целое число (chat_id владельца в Telegram)") from None


def load_env(path=None):
    """KEY=VALUE из .env → окружение. Уже заданные переменные не перезаписывает. Возвращает имена переменных."""
    path = Path(path) if path else ROOT / ".env"
    if not path.exists():
        return []
    names = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isidentifier():
            raise ConfigError(f"{path.name}, строка {n}: ожидалось ИМЯ=ЗНАЧЕНИЕ")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key == "OWNER_CHAT_ID":
            parse_owner_chat_id(value)
        names.append(key)
        os.environ.setdefault(key, value)
    return names


def _source_config(entry, kind):
    """[sources].config (или config_json) → dict: TOML-таблица либо JSON-строка.

    У RSS источника этот ключ не нужен; у hn/devto/github он главный — там описаны
    режим, запрос и пороги. Битая строка или не-объект — ошибка настройки, а не молчаливый {}.
    """
    raw = entry.get("config", entry.get("config_json"))
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raise ConfigError(f"[sources]: у источника {kind!r} config не является JSON-объектом") from None
        if not isinstance(parsed, dict):
            raise ConfigError(f"[sources]: у источника {kind!r} config должен быть таблицей (объектом)")
        return parsed
    raise ConfigError(f"[sources]: у источника {kind!r} config должен быть таблицей TOML или JSON-строкой")


def load(path=None, env=True):
    """Читает config.toml и подгружает .env из той же папки."""
    path = Path(path) if path else ROOT / "config.toml"
    if not path.exists():
        raise ConfigError(f"нет файла настроек {path}")
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"ошибка в {path.name}: {e}") from None
    if env:
        load_env(path.parent / ".env")

    tg, col, pre = raw.get("telegram", {}), raw.get("collect", {}), raw.get("prefilter", {})
    llm, dig, fb, prof = raw.get("llm", {}), raw.get("digest", {}), raw.get("feedback", {}), raw.get("profile", {})
    src_raw = raw.get("sources", [])
    if isinstance(src_raw, dict):                   # [sources] list = [ … ] или [sources] sources = [ … ]
        src_raw = src_raw.get("list", src_raw.get("sources", []))

    channels = []
    for c in tg.get("channels", []):
        if "id" not in c:
            raise ConfigError("[telegram].channels: у канала нет id")
        mode = c.get("mode", "core")
        if mode not in MODES:
            raise ConfigError(f"канал {c['id']}: mode {mode!r} не из {MODES}")
        channels.append(Channel(str(c["id"]), mode))

    sources = []
    for s in src_raw:
        kind = str(s.get("kind", "")).strip().lower()
        if kind not in SOURCE_KINDS:
            raise ConfigError(f"[sources]: kind {kind!r} не из {SOURCE_KINDS}")
        url = str(s.get("url", "")).strip()
        cfg = _source_config(s, kind)
        if kind in ("rss", "x"):
            if not url:
                raise ConfigError(f"[sources]: у источника {kind!r} нет url")
        elif not url and not cfg:
            # hn/devto/github и подобные живут на config_json: url пустой — это норма, config обязателен.
            raise ConfigError(f"[sources]: у источника {kind!r} нет ни url, ни config — {kind!r} без url требует config")
        title = str(s.get("title", "") or url)
        if not url and not title:
            raise ConfigError(f"[sources]: у источника {kind!r} без url нужен title — он станет внешним id")
        mode = s.get("mode", "core")
        if mode not in MODES:
            raise ConfigError(f"[sources]: у источника {url or title} mode {mode!r} не из {MODES}")
        sources.append(Source(kind, url, title, str(s.get("category", "") or "Общее"), mode,
                              json.dumps(cfg, ensure_ascii=False)))

    providers = []
    for p in llm.get("providers", []):
        missing = [k for k in ("name", "base_url", "model", "api_key_env") if not p.get(k)]
        if missing:
            raise ConfigError(f"[llm].providers: у провайдера не хватает {', '.join(missing)}")
        providers.append(Provider(p["name"], p["base_url"].rstrip("/"), p["model"], p["api_key_env"]))

    times = [str(t) for t in dig.get("times", ["09:00", "20:00"])]
    for t in times:
        try:
            time.strptime(t, "%H:%M")
        except ValueError:
            raise ConfigError(f"[digest].times: {t!r} — ожидалось ЧЧ:ММ") from None

    home = path.parent
    owner_chat_id = parse_owner_chat_id(os.environ.get("OWNER_CHAT_ID"))
    return Settings(
        root=home,
        db_path=home / "data" / "curator.db",
        session_path=home / "sessions" / "curator.session",
        channels=tuple(channels),
        sources=tuple(sources),
        collect_interval_min=col.get("interval_min", 15),
        initial_history_hours=col.get("initial_history_hours", 24),
        max_posts_per_run=col.get("max_posts_per_run", 200),
        keep_days=col.get("keep_days", 60),
        min_chars=pre.get("min_chars", 80),
        exclude_regex=tuple(pre.get("exclude_regex", [])),
        batch_size=llm.get("batch_size", 25),
        score_hours=llm.get("score_hours", 24),
        max_chars_per_post=llm.get("max_chars_per_post", 900),
        request_timeout_s=llm.get("request_timeout_s", 120),
        providers=tuple(providers),
        digest_times=tuple(times),
        timezone=dig.get("timezone", "UTC"),
        lookback_hours=dig.get("lookback_hours", 24),
        max_items=dig.get("max_items", 20),
        max_items_per_topic=dig.get("max_items_per_topic", 6),
        max_items_per_source=dig.get("max_items_per_source", 5),
        borderline_items=dig.get("borderline_items", 3),
        fewshot_per_side=fb.get("fewshot_per_side", 5),
        profile={"interest": prof.get("interest", "").strip(),
                 "include_kw": list(prof.get("include_kw", [])),
                 "exclude_kw": list(prof.get("exclude_kw", [])),
                 "threshold": prof.get("threshold", 6)},
        vm_host=raw.get("vm", {}).get("host", ""),
        vm_user=raw.get("vm", {}).get("user", "ubuntu"),
        vm_key=raw.get("vm", {}).get("key", ""),
        vm_dir=raw.get("vm", {}).get("dir", ""),
        owner_chat_id=owner_chat_id,
    )


def missing_secrets(st):
    """Имена переменных, которых нет в окружении. Сами значения не показывает никогда."""
    names = list(BASE_SECRETS) + [p.api_key_env for p in st.providers]
    return sorted({n for n in names if not os.environ.get(n, "").strip()})


def write_env(path, values):
    """Записывает в .env только переданные переменные, остальное сохраняя. Пустое значение = убрать.
    Атомарно: временный файл в той же папке с правами 600 → flush + fsync → os.replace.
    Файл всегда получается с правами 600 и с LF-переносами (CRLF ломает ключи при чтении из shell)."""
    for key, value in values.items():
        if not key.isidentifier() or "\n" in value or "\r" in value:
            raise ConfigError(f".env: недопустимая переменная {key!r}")
    path = Path(path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], set()
    for raw in lines:
        key = raw.partition("=")[0].strip()
        if key in values:
            if key in done or values[key] == "":
                continue
            out.append(f"{key}={values[key]}")
            done.add(key)
        else:
            out.append(raw)
    out += [f"{k}={v}" for k, v in values.items() if k not in done and v != ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def append_error_log(path, text, max_bytes=1_048_576):
    """Дописывает текст в лог ошибок. При размере больше max_bytes сдвигает старый лог в *.1.
    Папка создаётся сама, права файла — 600 (в логах бывают подробности с сервера)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > max_bytes:
        os.replace(path, path.with_name(path.name + ".1"))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    path.chmod(0o600)
    return path
