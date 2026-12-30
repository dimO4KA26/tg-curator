#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Вход в Telegram от имени пользователя и создание бота. Работает там, где будет жить сессия — на VM.

Диалог идёт строками JSON: запрос в stdin, событие в stdout. Так мастер на ПК пользователя ведёт
человека по шагам, сам ничего не сохраняя. Флаг --selftest гоняет тот же протокол без Telegram,
без записи в .env и без сессии — им проверяем мастер и транспорт."""
import asyncio
import json
import re
import sys
import traceback
from pathlib import Path

from . import config

TOKEN_RE = re.compile(r"\b(\d{8,10}:[A-Za-z0-9_-]{30,})\b")


class LoginError(Exception):
    """Понятная человеку причина отказа — её показываем в мастере."""


def emit(event, **data):
    """Событие для мастера. Секреты сюда не попадают никогда: только имена и результаты."""
    print(json.dumps({"event": event, **data}, ensure_ascii=False), flush=True)


def describe_error(st, e):
    """Текст для мастера. Непонятные ошибки не пересылаем: в них может оказаться секрет."""
    if isinstance(e, LoginError):
        return str(e)
    seconds = getattr(e, "seconds", None)
    if seconds:
        return f"Слишком много попыток. Telegram просит подождать {int(seconds) // 60 + 1} мин"
    (st.root / "data").mkdir(parents=True, exist_ok=True)
    with open(st.root / "data" / "login_error.log", "a", encoding="utf-8") as f:
        traceback.print_exc(file=f)
    return f"Внутренняя ошибка ({type(e).__name__}). Подробности — в data/login_error.log на VM"


def prepare_session(st):
    """Папка для сессии должна существовать до создания клиента: Telethon сам её не создаёт,
    а файл сессии — закрытым от всех, кроме владельца."""
    try:
        st.session_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if st.session_path.exists():
            st.session_path.chmod(0o600)
    except OSError as e:
        raise LoginError(f"Не удалось подготовить папку для сессии на VM ({type(e).__name__})") from None


async def start(req, state, st, selftest):
    """Проверяет api_id/api_hash и номер, просит у Telegram код."""
    api_id, api_hash, phone = req.get("api_id"), str(req.get("api_hash", "")).strip(), str(req.get("phone", "")).strip()
    try:
        api_id = int(str(api_id).strip())
    except ValueError:
        raise LoginError("api_id должен быть числом — сверь его на my.telegram.org") from None
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise LoginError("api_hash — это 32 символа (цифры и буквы a–f). Скопируй его целиком с my.telegram.org")
    if not re.fullmatch(r"\+\d{7,15}", phone):
        raise LoginError("Номер нужен в международном формате: +79991234567")
    if state.get("client"):
        await state["client"].disconnect()
    state.clear()
    if selftest:
        return emit("code_sent", selftest=True)

    from telethon import TelegramClient
    from telethon.errors import ApiIdInvalidError, PhoneNumberInvalidError
    prepare_session(st)
    client = TelegramClient(str(st.session_path), api_id, api_hash)
    try:
        await client.connect()
    except Exception as e:
        raise LoginError(f"Не удалось соединиться с Telegram ({type(e).__name__}). Попробуй ещё раз") from None
    try:
        authorized = await client.is_user_authorized()
        if not authorized:
            state["phone_code_hash"] = (await client.send_code_request(phone)).phone_code_hash
    except ApiIdInvalidError:
        await client.disconnect()
        raise LoginError("Telegram не принял api_id/api_hash — сверь их на my.telegram.org") from None
    except PhoneNumberInvalidError:
        await client.disconnect()
        raise LoginError("Telegram не признал этот номер. Проверь формат: +79991234567") from None
    state.update(client=client, phone=phone, api_id=api_id, api_hash=api_hash)
    if authorized:                       # сессия в этом файле уже была живой
        return await finish(state, st, False)
    emit("code_sent")


async def finish(state, st, selftest):
    """Сессия готова: запоминаем api_id/api_hash в .env и закрываем файл сессии от чужих глаз."""
    if selftest:
        state["me"], name = {"first_name": "Тест"}, "Тест"
    else:
        state["me"] = await state["client"].get_me()
        name = state["me"].first_name or state["me"].username or ""
        prepare_session(st)
        config.write_env(st.root / ".env", {"TELEGRAM_API_ID": str(state["api_id"]), "TELEGRAM_API_HASH": state["api_hash"]})
    emit("logged_in", name=name)


async def code(req, state, st, selftest):
    code = str(req.get("code", "")).strip()
    if not re.fullmatch(r"\d{4,8}", code):
        raise LoginError("Код — это 4–8 цифр. Пришли цифры без пробелов")
    if selftest:
        if code == "22222":
            raise LoginError("Тестовый отказ: неверный код")
        if code == "00000":
            return emit("password_needed", selftest=True)
        return await finish(state, st, selftest=True)
    if "client" not in state:
        raise LoginError("Сессия устарела — начни заново с номера телефона")
    from telethon.errors import FloodWaitError, PhoneCodeEmptyError, PhoneCodeExpiredError, PhoneCodeInvalidError, SessionPasswordNeededError
    try:
        await state["client"].sign_in(phone=state["phone"], code=code, phone_code_hash=state["phone_code_hash"])
    except SessionPasswordNeededError:
        return emit("password_needed")
    except FloodWaitError as e:
        raise LoginError(f"Слишком много попыток. Подожди {int(e.seconds) // 60 + 1} мин и попробуй снова") from None
    except (PhoneCodeInvalidError, PhoneCodeExpiredError, PhoneCodeEmptyError):
        raise LoginError("Код не подошёл или устарел. Запроси в Telegram новый и попробуй снова") from None
    return await finish(state, st, False)


async def password(req, state, st, selftest):
    pw = str(req.get("password", ""))
    if not pw:
        raise LoginError("Пароль не может быть пустым")
    if selftest:
        if pw == "wrong":
            raise LoginError("Тестовый отказ: неверный пароль")
        return await finish(state, st, selftest=True)
    if "client" not in state:
        raise LoginError("Сессия устарела — начни заново с номера телефона")
    from telethon.errors import FloodWaitError, PasswordHashInvalidError
    try:
        await state["client"].sign_in(password=pw)
    except PasswordHashInvalidError:
        raise LoginError("Неверный облачный пароль (2FA). Проверь его и попробуй снова") from None
    except FloodWaitError as e:
        raise LoginError(f"Слишком много попыток. Подожди {int(e.seconds) // 60 + 1} мин и попробуй снова") from None
    return await finish(state, st, False)


def save_bot_token(st, token):
    config.write_env(st.root / ".env", {"TELEGRAM_BOT_TOKEN": token})


async def create_bot(req, state, st, selftest):
    """Создаёт бота через @BotFather и сразу прячет токен в .env — наружу он не выходит."""
    name, username = str(req.get("name", "")).strip(), str(req.get("username", "")).strip().lstrip("@")
    if not name or len(name) > 60:
        raise LoginError("Придумай боту имя до 60 символов")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) or not username.lower().endswith("bot"):
        raise LoginError("Username бота: 5–32 латинских буквы, цифры или подчёркивания, в конце — bot")
    if not state.get("me"):
        raise LoginError("Сначала войди в Telegram")
    if selftest:
        return emit("username_taken" if username == "taken_bot" else "bot_created", username=username, selftest=True)

    client = state["client"]
    async with client.conversation("BotFather", timeout=90) as conv:
        await conv.send_message("/newbot")
        await conv.get_response()
        await conv.send_message(name)
        r = await conv.get_response()
        if "username" not in (r.raw_text or "").lower():
            return emit("bot_manual", reason=redact(r.raw_text or ""))
        await conv.send_message(username)
        r = await conv.get_response()
    text = r.raw_text or ""
    if "already taken" in text.lower():
        return emit("username_taken")
    m = TOKEN_RE.search(text)
    if not m:
        return emit("bot_manual", reason=redact(text))
    save_bot_token(st, m.group(1))
    await client.send_message(username, "/start")     # иначе бот не сможет написать первым
    emit("bot_created", username=username)


def redact(text):
    """Текст от BotFather для показа человеку — токен, если он там вдруг есть, замазываем."""
    return TOKEN_RE.sub("<токен>", text)[:300]


async def save_token(req, state, st, selftest):
    """Запасной путь: человек создал бота сам и вставил токен."""
    token = str(req.get("token", "")).strip()
    if not TOKEN_RE.fullmatch(token):
        raise LoginError("Это не похоже на токен бота. Он выглядит так: 123456789:AAbc… (двоеточие внутри)")
    if not selftest:
        save_bot_token(st, token)
    emit("bot_created", username="вручную", selftest=selftest)


async def check(req, state, st, selftest):
    """Каких переменных в .env ещё нет (только имена)."""
    if selftest:
        return emit("check", missing=["в тестовом режиме .env не проверяется"], logged_in=bool(state.get("me")))
    config.load_env(st.root / ".env")
    emit("check", missing=config.missing_secrets(st), logged_in=bool(state.get("me")))


HANDLERS = {"start": start, "code": code, "password": password, "create_bot": create_bot,
            "save_token": save_token, "check": check}


async def pipe_loop(st, selftest):
    state, loop = {}, asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        try:
            req = json.loads(line)
            await HANDLERS[req.get("action")](req, state, st, selftest)
        except LoginError as e:
            emit("error", message=str(e))
        except KeyError:
            emit("error", message="Неизвестное действие — мастер и код на VM разошлись по версиям")
        except Exception as e:
            emit("error", message=describe_error(st, e))
    client = state.get("client")
    if client is not None and client.is_connected():
        await client.disconnect()


def run_pipe(st, selftest=False):
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(pipe_loop(st, selftest))


def check_environment(st):
    """Проверяет всё, что нужно для входа, не соединяясь с Telegram: папку сессии, Telethon, cryptg.
    Файл сессии после проверки убирает — остаётся то же состояние, что до неё."""
    from importlib.metadata import version
    from telethon import TelegramClient
    fresh = not st.session_path.exists()
    prepare_session(st)
    client = TelegramClient(str(st.session_path), 12345, "0" * 32)
    if client.is_connected():
        asyncio.run(client.disconnect())
    else:
        client.session.close()
    if fresh:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(st.session_path) + suffix).unlink(missing_ok=True)
    return f"OK: папка сессии доступна, Telethon {version('telethon')}, cryptg {version('cryptg')}"
