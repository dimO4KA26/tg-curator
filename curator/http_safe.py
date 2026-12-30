#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Безопасный HTTP-клиент на стандартной библиотеке — для медленной VM и чужих URL.

Правила простые: только http/https, без userinfo и локальных имён; каждый адрес
(и каждый адрес после редиректа) обязан быть глобально маршрутизируемым; тело
читается потоково с жёстким потолком размера. Тексты ошибок проходят маскировку,
чтобы ключи и заголовок Authorization никогда не попали в логи/ответы.
"""
import http.client
import inspect
import ipaddress
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

__all__ = ["FetchError", "validate_public_url", "fetch_bytes", "fetch_text",
           "post_bytes", "post_json"]

# Браузерно-совместимый UA с именованием приложения: часть сервисов (dev.to)
# отдаёт 403 на дефолтный Python-urllib. Свой User-Agent вызывающего (например,
# обязательный для Reddit OAuth) этот дефолт не перезаписывает — см. _fetch.
DEFAULT_USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 tg-curator/1.0")
BROWSER_USER_AGENT = DEFAULT_USER_AGENT
DEFAULT_TIMEOUT = 20
DEFAULT_MAX_BYTES = 2_097_152
MAX_REDIRECTS = 5
_CHUNK_SIZE = 65_536

_LOCAL_SUFFIXES = (".localhost", ".local", ".internal")

_SECRET_PATTERNS = (
    # Authorization: Bearer xxx / 'Authorization': 'Bearer xxx'
    (re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?(?:bearer\s+|basic\s+|token\s+)?)[^\s,'\"]+"), r"\1***"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-+/=~]+"), r"\1***"),
    # api_key=xxx, access_token: xxx, x-api-key='xxx' и т.п.
    (re.compile(r"(?i)\b((?:x-api-key|api[-_]?key|access[-_]?token|auth[-_]?token|refresh[-_]?token|"
                r"token|password|passwd|secret|signature)\s*['\"]?\s*[:=]\s*['\"]?)[^\s&;,,'\"]+"), r"\1***"),
    # userinfo в URL: https://user:pass@host/…
    (re.compile(r"(://)[^/\s@]+@"), r"\1***@"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "***"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{20,}\b"), "***"),  # токены вида Telegram-бота
)


def _redact_values(redact, secrets):
    """Собирает явные значения для замены: ``redact`` и его алиас ``secrets``."""
    values = []
    for group in (redact, secrets):
        if group is None:
            continue
        if isinstance(group, str):
            group = (group,)
        try:
            items = list(group)
        except TypeError:
            continue
        for value in items:
            if isinstance(value, str) and value:
                values.append(value)
            elif value is not None and str(value):
                values.append(str(value))
    return values


def _scrub(text, redact=None, secrets=None):
    """Вырезает секреты из текста ошибки: явные значения, ключи, токены, Authorization, userinfo."""
    out = str(text)
    for value in _redact_values(redact, secrets):
        out = out.replace(value, "<ключ>")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class FetchError(Exception):
    """Ошибка HTTP-слоя. ``status`` — HTTP-код или 0 для сетевых/локальных ошибок.

    ``redact`` (алиас ``secrets``) — список строк, которые заменяются на ``<ключ>``
    в тексте ошибки: туда передают ключи, чтобы они не попали в логи/health.
    """

    def __init__(self, message, status=0, retryable=False, redact=None, secrets=None):
        try:
            status = int(status or 0)
        except (TypeError, ValueError):
            status = 0
        self.message = _scrub(message, redact=redact, secrets=secrets)
        self.status = status
        self.retryable = bool(retryable)
        super().__init__(self.message)


def _is_retryable_status(status):
    return status in (408, 429) or 500 <= status <= 599


def _is_global_ip(ip):
    """Глобально ли маршрутизируется адрес; IPv4-mapped IPv6 проверяем по вложенному IPv4."""
    if ip.version == 6:
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
    return bool(ip.is_global and not ip.is_private and not ip.is_loopback
                and not ip.is_link_local and not ip.is_multicast
                and not ip.is_reserved and not ip.is_unspecified)


def _call_resolver(resolver, host, port):
    """Вызывает resolver в стиле socket.getaddrinfo; терпит и простые фейки (host)/(host, port).

    По сигнатуре выбираем арность заранее. Для непрозрачных callable (Mock и т.п.)
    пробуем от короткой формы к полной: (host, port) умеет и настоящий getaddrinfo.
    """
    attempts = None
    try:
        sig = inspect.signature(resolver)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        params = list(sig.parameters.values())
        positional = [p for p in params if p.kind in
                      (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        has_var = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_var and not positional:
            attempts = [(host, port), (host, port, socket.AF_UNSPEC, socket.SOCK_STREAM),
                        (host, port, socket.AF_UNSPEC), (host,), ()]
        elif has_var or len(positional) >= 4:
            attempts = [(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)]
        elif len(positional) == 3:
            attempts = [(host, port, socket.AF_UNSPEC)]
        elif len(positional) == 2:
            attempts = [(host, port)]
        elif len(positional) == 1:
            attempts = [(host,)]
        elif len(positional) == 0:
            attempts = [()]
    if attempts is None:
        attempts = [(host, port), (host, port, socket.AF_UNSPEC, socket.SOCK_STREAM),
                    (host, port, socket.AF_UNSPEC), (host,), ()]
    last_error = None
    for args in attempts:
        try:
            return resolver(*args)
        except TypeError as exc:       # не та арность у фейка — пробуем следующую форму
            last_error = exc
    raise last_error


def _extract_ips(result):
    """Достаёт IP из результата getaddrinfo или простых фейковых resolver'ов."""
    ips = []
    if result is None:
        return ips
    items = [result] if isinstance(result, (str, bytes, ipaddress.IPv4Address, ipaddress.IPv6Address)) else []
    if not items:
        try:
            items = list(result)
        except TypeError:
            return ips
    for item in items:
        candidates = []
        if isinstance(item, (str, bytes, ipaddress.IPv4Address, ipaddress.IPv6Address)):
            candidates = [item]
        elif isinstance(item, (tuple, list)) and item:
            if isinstance(item[-1], (tuple, list)) and item[-1]:
                candidates = [item[-1][0]]          # sockaddr из getaddrinfo
            elif isinstance(item[0], (str, bytes)):
                candidates = [item[0]]              # (ip, port) и подобное
        if not candidates:
            sockaddr = getattr(item, "sockaddr", None)
            if isinstance(sockaddr, (tuple, list)) and sockaddr:
                candidates = [sockaddr[0]]
        for cand in candidates:
            if isinstance(cand, bytes):
                cand = cand.decode("utf-8", "ignore")
            try:
                ips.append(ipaddress.ip_address(cand))
            except (TypeError, ValueError):
                continue
    return ips


def validate_public_url(url, resolver=None):
    """Проверяет URL и возвращает его как есть; иначе — FetchError(retryable=False/True на DNS).

    Разрешены только http/https без userinfo; host не пустой и не локальный; ВСЕ
    адреса, отданные resolver'ом (по умолчанию socket.getaddrinfo), глобальные.
    IP-литерал проверяем напрямую: там DNS не нужен, а доверять ему нельзя.
    """
    if not isinstance(url, str) or not url.strip():
        raise FetchError("empty or non-string URL")
    url = url.strip()
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise FetchError("invalid URL") from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise FetchError("only http/https URLs are allowed")
    try:
        if parsed.username is not None or parsed.password is not None:
            raise FetchError("URLs with userinfo are not allowed")
        host = parsed.hostname
        port = parsed.port
    except FetchError:
        raise
    except ValueError:
        raise FetchError("invalid URL host or port") from None
    if not host:
        raise FetchError("URL host is required")
    host_l = host.lower().rstrip(".")
    if host_l == "localhost" or host_l.endswith(_LOCAL_SUFFIXES):
        raise FetchError("local hostnames are not allowed")

    try:
        literal_ip = ipaddress.ip_address(host_l)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if not _is_global_ip(literal_ip):
            raise FetchError("URL host is not a public IP address")
        return url

    effective_port = port or (443 if scheme == "https" else 80)
    try:
        result = _call_resolver(resolver or socket.getaddrinfo, host, effective_port)
    except FetchError:
        raise
    except Exception as exc:                       # gaierror, UnicodeError и др.
        raise FetchError(f"DNS resolution failed: {exc}", retryable=True) from None
    ips = _extract_ips(result)
    if not ips:
        raise FetchError("DNS resolution returned no addresses", retryable=True)
    for ip in ips:
        if not _is_global_ip(ip):
            raise FetchError("URL resolves to a non-public IP address")
    return url


def _normalize_allow_entry(entry):
    text = str(entry or "").strip().lower()
    if "://" in text:
        try:
            return (urllib.parse.urlsplit(text).hostname or "").rstrip(".")
        except ValueError:
            return ""
    text = text.split("/", 1)[0]
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end > 0 else text.strip("[]")
    if text.count(":") == 1:
        text = text.split(":", 1)[0]
    return text.rstrip(".")


def _check_allow_hosts(url, allow_hosts):
    if allow_hosts is None:
        return
    if isinstance(allow_hosts, str):
        allow_hosts = (allow_hosts,)
    allowed = {_normalize_allow_entry(entry) for entry in allow_hosts}
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        raise FetchError("invalid URL") from None
    if host not in allowed:
        raise FetchError(f"host is not in allow_hosts: {host or '(empty)'}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """5 редиректов максимум; каждый новый URL — заново validate + allow_hosts."""

    max_redirections = 100   # базовую лимит-логику отключаем: нашим счётчиком рулим сами
    max_repeats = 100

    def __init__(self, resolver=None, allow_hosts=None, redact=None, secrets=None):
        super().__init__()
        self._resolver = resolver
        self._allow_hosts = allow_hosts
        self._redact = redact
        self._secrets = secrets
        self._redirects = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirects += 1
        if self._redirects > MAX_REDIRECTS:
            raise FetchError(f"too many redirects (>{MAX_REDIRECTS})", status=code, retryable=False,
                             redact=self._redact, secrets=self._secrets)
        try:
            validate_public_url(newurl, resolver=self._resolver)
            _check_allow_hosts(newurl, self._allow_hosts)
        except FetchError as exc:
            raise FetchError(f"blocked redirect: {exc}", status=exc.status, retryable=False,
                             redact=self._redact, secrets=self._secrets) from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _charset_from_headers(headers):
    if headers is None:
        return None
    try:
        content_type = headers.get("Content-Type", "") or ""
    except Exception:
        return None
    match = re.search(r"charset=([^;\s]+)", content_type, re.I)
    if match:
        return match.group(1).strip("\"'")
    getter = getattr(headers, "get_content_charset", None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return None
    return None


def _fetch(url, timeout, max_bytes, headers, allow_hosts, resolver,
           method="GET", data=None, redact=None, secrets=None):
    """Ядро fetch_bytes/post_bytes: возвращает (bytes, charset, headers). Все внешние ошибки — FetchError."""
    if max_bytes is None:
        max_bytes = DEFAULT_MAX_BYTES
    try:
        max_bytes = int(max_bytes)
    except (TypeError, ValueError):
        raise FetchError("max_bytes must be an integer", redact=redact, secrets=secrets) from None
    if max_bytes < 0:
        raise FetchError("max_bytes must be non-negative", redact=redact, secrets=secrets)

    try:
        validated = validate_public_url(url, resolver=resolver)
    except FetchError as exc:
        raise FetchError(exc.message, status=exc.status, retryable=exc.retryable,
                         redact=redact, secrets=secrets) from None
    try:
        _check_allow_hosts(validated, allow_hosts)
    except FetchError as exc:
        raise FetchError(exc.message, status=exc.status, retryable=exc.retryable,
                         redact=redact, secrets=secrets) from None

    req_headers = {}
    if headers:
        try:
            req_headers = dict(headers)
        except (TypeError, ValueError):
            raise FetchError("headers must be a mapping", redact=redact, secrets=secrets) from None
    if not any(str(k).lower() == "user-agent" for k in req_headers):
        req_headers["User-Agent"] = DEFAULT_USER_AGENT

    request = urllib.request.Request(validated, data=data,
                                     headers={str(k): str(v) for k, v in req_headers.items()},
                                     method=method)
    # Явный SSL-контекст с проверкой серта — дефолт build_opener, но фиксируем намеренно.
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(resolver=resolver, allow_hosts=allow_hosts,
                             redact=redact, secrets=secrets),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or (resp.getcode() if hasattr(resp, "getcode") else 0) or 0
            charset = _charset_from_headers(getattr(resp, "headers", None))
            declared = getattr(resp, "headers", None)
            if declared is not None:
                try:
                    length = declared.get("Content-Length")
                except Exception:
                    length = None
                if length is not None:
                    try:
                        if int(length) > max_bytes:
                            raise FetchError(f"response exceeds max_bytes ({max_bytes})",
                                             status=int(status or 0), retryable=False,
                                             redact=redact, secrets=secrets)
                    except (TypeError, ValueError):
                        pass
            body = bytearray()
            while True:
                chunk = resp.read(_CHUNK_SIZE)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise FetchError(f"response exceeds max_bytes ({max_bytes})",
                                     status=int(status or 0), retryable=False,
                                     redact=redact, secrets=secrets)
            return bytes(body), charset, dict(resp.headers.items())
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:          # до HTTPErrorProcessor тело не доходит
        try:
            exc.close()
        except Exception:
            pass
        raise FetchError(f"HTTP {exc.code}", status=int(exc.code or 0),
                         retryable=_is_retryable_status(int(exc.code or 0)),
                         redact=redact, secrets=secrets) from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise FetchError(f"network error: {reason}", status=0, retryable=True,
                         redact=redact, secrets=secrets) from None
    except (TimeoutError, socket.timeout, http.client.HTTPException, ssl.SSLError, OSError) as exc:
        raise FetchError(f"network error: {exc}", status=0, retryable=True,
                         redact=redact, secrets=secrets) from None
    except ValueError as exc:
        raise FetchError(f"invalid URL: {exc}", status=0, retryable=False,
                         redact=redact, secrets=secrets) from None


def fetch_bytes(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None, resolver=None,
                with_headers=False):
    """GET url → bytes. Редиректы только на публичные адреса; тело не длиннее max_bytes.

    При ``with_headers=True`` возвращает (bytes, dict заголовков ответа) — для ETag/Last-Modified.
    """
    body, _charset, resp_headers = _fetch(url, timeout, max_bytes, headers, allow_hosts, resolver)
    return (body, resp_headers) if with_headers else body


def fetch_text(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None, resolver=None,
               encoding=None, errors="replace", with_headers=False):
    """GET url → str; charset берётся из Content-Type, иначе encoding/utf-8."""
    body, charset, resp_headers = _fetch(url, timeout, max_bytes, headers, allow_hosts, resolver)
    text = None
    for candidate in (encoding, charset, "utf-8"):
        if not candidate:
            continue
        try:
            text = body.decode(candidate, errors=errors)
            break
        except (LookupError, UnicodeDecodeError):
            continue
    if text is None:
        text = body.decode("utf-8", "replace")
    return (text, resp_headers) if with_headers else text


def _encode_post_data(data, content_type, headers, redact, secrets):
    """Тело POST → (bytes|None, доп. заголовки). dict/список — form-urlencoded."""
    if data is None:
        return None, {}
    extra = {}
    if isinstance(data, bytes):
        body = data
    elif isinstance(data, str):
        body = data.encode("utf-8")
    elif isinstance(data, dict):
        body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
        extra["Content-Type"] = "application/x-www-form-urlencoded"
    elif isinstance(data, (list, tuple)):
        body = urllib.parse.urlencode(list(data), doseq=True).encode("utf-8")
        extra["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        raise FetchError("post data must be bytes, str or mapping", redact=redact, secrets=secrets)
    if content_type and not any(str(k).lower() == "content-type" for k in (headers or {})):
        extra["Content-Type"] = str(content_type)
    return body, extra


def post_bytes(url, data=None, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
               resolver=None, with_headers=False, redact=None, secrets=None, content_type=None):
    """POST url → bytes. Те же проверки адреса/редиректов/allow_hosts, что и у GET.

    ``data``: bytes/str — как есть; dict/список пар — form-urlencoded.
    ``redact`` (алиас ``secrets``) — строки, заменяемые на ``<ключ>`` в тексте FetchError.
    При ``with_headers=True`` возвращает (bytes, dict заголовков ответа).
    """
    body, extra = _encode_post_data(data, content_type, headers, redact, secrets)
    req_headers = dict(headers) if headers else {}
    for key, value in extra.items():
        if not any(str(k).lower() == key.lower() for k in req_headers):
            req_headers[key] = value
    resp, _charset, resp_headers = _fetch(url, timeout, max_bytes, req_headers or None,
                                          allow_hosts, resolver, method="POST", data=body,
                                          redact=redact, secrets=secrets)
    return (resp, resp_headers) if with_headers else resp


def post_json(url, payload=None, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
              resolver=None, with_headers=False, redact=None, secrets=None):
    """POST url с JSON-телом → разобранный JSON ответа.

    ``payload``: dict/список — json.dumps; None — ``{}``; bytes/str — как есть.
    ``redact`` (алиас ``secrets``) — строки, заменяемые на ``<ключ>`` в тексте FetchError.
    При ``with_headers=True`` возвращает (parsed, dict заголовков ответа).
    """
    if payload is None:
        body = b"{}"
    elif isinstance(payload, bytes):
        body = payload
    elif isinstance(payload, str):
        body = payload.encode("utf-8")
    elif isinstance(payload, (dict, list)):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    else:
        raise FetchError("post payload must be a mapping, list, str or bytes",
                         redact=redact, secrets=secrets)
    req_headers = dict(headers) if headers else {}
    if not any(str(k).lower() == "content-type" for k in req_headers):
        req_headers["Content-Type"] = "application/json"
    resp, _charset, resp_headers = _fetch(url, timeout, max_bytes, req_headers,
                                          allow_hosts, resolver, method="POST", data=body,
                                          redact=redact, secrets=secrets)
    try:
        parsed = json.loads(resp.decode("utf-8", "replace"))
    except ValueError as exc:
        parsed_url = urllib.parse.urlsplit(url)
        raise ValueError(f"ответ не JSON ({parsed_url.netloc}{parsed_url.path}): {exc}") from None
    return (parsed, resp_headers) if with_headers else parsed
