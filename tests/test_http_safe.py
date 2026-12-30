# -*- coding: utf-8 -*-
"""http_safe без внешней сети: локальный сервер + resolver, который валидатору
говорит «публично», а настоящий коннект (через подменённый getaddrinfo) идёт на 127.0.0.1."""
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

from curator.http_safe import (FetchError, fetch_bytes, fetch_text, post_bytes, post_json,
                               validate_public_url)

PUBLIC_IP = "93.184.216.34"


def gai_result(*ips, port=443):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]


def public_resolver(host, port, *args, **kwargs):
    return gai_result(PUBLIC_IP, port=port)


def mapping_resolver(mapping):
    def resolve(host, port, *args, **kwargs):
        return gai_result(mapping[host], port=port)
    return resolve


class ValidateTests(unittest.TestCase):
    def test_public_url_passes(self):
        url = "https://example.com/path"
        self.assertEqual(validate_public_url(url, resolver=public_resolver), url)
        # простой фейк в стиле (host, port) -> [(ip, port)]
        self.assertEqual(validate_public_url(url, resolver=lambda h, p: [("8.8.8.8", p)]), url)
        self.assertEqual(validate_public_url(url, resolver=lambda h: ["1.1.1.1"]), url)
        # и Mock с двухаргументным side_effect
        mock_resolver = mock.Mock(
            side_effect=lambda h, p: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", p))])
        self.assertEqual(validate_public_url(url, resolver=mock_resolver), url)

    def test_blocked_without_resolver(self):
        for url in ("file:///etc/passwd", "ftp://example.com/", "http://user:pass@example.com/",
                    "https://user@example.com/", "http:///path", "http://127.0.0.1/",
                    "http://169.254.169.254/latest/meta-data", "http://10.0.0.1/",
                    "http://192.168.1.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/",
                    "http://localhost/", "http://foo.localhost/", "http://example.local/",
                    "http://svc.internal/", "http://0.0.0.0/", "http://224.0.0.1/"):
            with self.subTest(url=url):
                with self.assertRaises(FetchError):
                    validate_public_url(url)

    def test_all_resolved_ips_must_be_public(self):
        one_private = mapping_resolver({"example.com": PUBLIC_IP})
        self.assertEqual(validate_public_url("http://example.com/", resolver=one_private),
                         "http://example.com/")

        def mixed(host, port, *args, **kwargs):
            return gai_result(PUBLIC_IP, "10.0.0.5", port=port)
        with self.assertRaises(FetchError):
            validate_public_url("http://example.com/", resolver=mixed)

        v6_private = mapping_resolver({"example.com": "fe80::1"})
        with self.assertRaises(FetchError):
            validate_public_url("http://example.com/", resolver=v6_private)

    def test_dns_errors_are_fetch_errors(self):
        def boom(host, port, *args, **kwargs):
            raise socket.gaierror("nope")
        with self.assertRaises(FetchError) as ctx:
            validate_public_url("http://example.com/", resolver=boom)
        self.assertTrue(ctx.exception.retryable)
        with self.assertRaises(FetchError):
            validate_public_url("http://example.com/", resolver=lambda h, p: [])


class FetchErrorTests(unittest.TestCase):
    def test_attributes_and_masking(self):
        err = FetchError("Authorization: Bearer SECRET-TOKEN-123", status=429, retryable=True)
        self.assertEqual((err.status, err.retryable), (429, True))
        self.assertNotIn("SECRET-TOKEN-123", str(err))
        self.assertIn("***", str(err))

        err = FetchError("GET https://user:hunter2@example.com/?api_key=TOPSECRET&x=1 failed")
        self.assertNotIn("hunter2", str(err))
        self.assertNotIn("TOPSECRET", str(err))

        err = FetchError(f"headers={{'Authorization': 'Bearer {'S' * 5}ECRET', 'X-Api-Key': 'KEYSECRET'}}")
        self.assertNotIn("ECRET", str(err))
        self.assertNotIn("KEYSECRET", str(err))

        err = FetchError("plain")
        self.assertEqual((err.status, err.retryable), (0, False))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        port = self.server.server_address[1]
        if path == "/ok":
            self._send(200, b"hello")
        elif path == "/big":
            self._send(200, b"x" * 10_000)
        elif path == "/echo-ua":
            self._send(200, (self.headers.get("User-Agent") or "").encode())
        elif path == "/redirect-ok":
            self._send(302, headers={"Location": "/ok"})
        elif path == "/chain1":
            self._send(302, headers={"Location": "/chain2"})
        elif path == "/chain2":
            self._send(302, headers={"Location": "/ok"})
        elif path == "/redirect-loop":
            self._send(302, headers={"Location": "/redirect-loop"})
        elif path.startswith("/hop/"):
            n = int(path.rsplit("/", 1)[1])
            target = "/ok" if n == 0 else f"/hop/{n - 1}"
            self._send(302, headers={"Location": target})
        elif path == "/redirect-private":
            self._send(302, headers={"Location": f"http://127.0.0.1:{port}/secret"})
        elif path == "/redirect-other":
            self._send(302, headers={"Location": f"http://other.test:{port}/ok"})
        elif path == "/redirect-elsewhere":
            self._send(302, headers={"Location": f"http://other.test:{port}/ok"})
        elif path in ("/404", "/403", "/408", "/429", "/500"):
            self._send(int(path[1:]), b"status page")
        else:
            self._send(404, b"?")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = urlsplit(self.path).path
        if path == "/echo":
            self._send(200, body, {"Content-Type": self.headers.get("Content-Type") or ""})
        elif path == "/json":
            self._send(200, b'{"ok": true, "n": 1}', {"Content-Type": "application/json"})
        elif path == "/big":
            self._send(200, b"x" * 10_000)
        elif path in ("/404", "/403", "/429", "/500"):
            self._send(int(path[1:]), b"status page")
        else:
            self._send(404, b"?")


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://example.test:{self.port}"
        server_port = self.port

        def fake_getaddrinfo(host, port=0, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or server_port)))]

        self.gai_patch = mock.patch.object(socket, "getaddrinfo", fake_getaddrinfo)
        self.gai_patch.start()
        self.addCleanup(self.gai_patch.stop)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def fetch(self, path, **kwargs):
        kwargs.setdefault("resolver", public_resolver)
        return fetch_bytes(self.base + path, **kwargs)

    def test_fetch_bytes_and_text(self):
        self.assertEqual(self.fetch("/ok"), b"hello")
        self.assertEqual(self.fetch("/ok", headers={"User-Agent": "x"}), b"hello")
        self.assertEqual(fetch_text(self.base + "/ok", resolver=public_resolver), "hello")

    def test_max_bytes(self):
        self.assertEqual(self.fetch("/ok", max_bytes=5), b"hello")
        with self.assertRaises(FetchError):
            self.fetch("/ok", max_bytes=4)
        with self.assertRaises(FetchError) as ctx:
            self.fetch("/big", max_bytes=100)
        self.assertFalse(ctx.exception.retryable)

    def test_default_and_custom_user_agent(self):
        ua = fetch_text(self.base + "/echo-ua", resolver=public_resolver)
        self.assertIn("tg-curator", ua)
        self.assertTrue(ua.startswith("Mozilla/5.0"))
        self.assertNotIn("Python-urllib", ua)
        self.assertNotIn("Python", ua)
        ua = fetch_text(self.base + "/echo-ua", resolver=public_resolver,
                        headers={"User-Agent": "custom-agent/2"})
        self.assertEqual(ua, "custom-agent/2")
        # Свой UA вызывающего (как обязательный Reddit) дефолт не перезаписывает —
        # в том числе в нижнем регистре ключа.
        ua = fetch_text(self.base + "/echo-ua", resolver=public_resolver,
                        headers={"user-agent": "reddit-oauth-agent/3"})
        self.assertEqual(ua, "reddit-oauth-agent/3")

    def test_status_mapping(self):
        for path, retryable in (("/404", False), ("/403", False), ("/408", True),
                                ("/429", True), ("/500", True)):
            with self.subTest(path=path):
                with self.assertRaises(FetchError) as ctx:
                    self.fetch(path)
                self.assertEqual(ctx.exception.status, int(path[1:]))
                self.assertEqual(ctx.exception.retryable, retryable)

    def test_redirects_ok(self):
        self.assertEqual(self.fetch("/redirect-ok"), b"hello")   # относительный
        self.assertEqual(self.fetch("/chain1"), b"hello")        # два подряд

    def test_too_many_redirects(self):
        with self.assertRaises(FetchError) as ctx:
            self.fetch("/redirect-loop")
        self.assertIn("redirect", str(ctx.exception).lower())
        self.assertFalse(ctx.exception.retryable)
        # ровно 5 редиректов — ок (/hop/4 -> … -> /hop/0 -> /ok), шестой — ошибка
        self.assertEqual(self.fetch("/hop/4"), b"hello")
        with self.assertRaises(FetchError):
            self.fetch("/hop/5")

    def test_redirect_to_private_ip_blocked(self):
        for path in ("/redirect-private",):
            with self.subTest(path=path):
                with self.assertRaises(FetchError):
                    self.fetch(path)
        # та же история, но приватность — только через DNS редиректного хоста
        resolver = mapping_resolver({"example.test": PUBLIC_IP, "other.test": "10.0.0.5"})
        with self.assertRaises(FetchError):
            self.fetch("/redirect-other", resolver=resolver)
        # а на публичный other.test редирект проходит (коннект всё равно на наш сервер)
        self.assertEqual(self.fetch("/redirect-other", resolver=public_resolver), b"hello")

    def test_allow_hosts(self):
        with self.assertRaises(FetchError):
            self.fetch("/ok", allow_hosts=["other.test"])
        self.assertEqual(self.fetch("/ok", allow_hosts=["example.test"]), b"hello")
        with self.assertRaises(FetchError):
            self.fetch("/redirect-elsewhere", allow_hosts=["example.test"], resolver=public_resolver)

    def test_network_error_retryable_and_no_secret_leak(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        with self.assertRaises(FetchError) as ctx:
            fetch_bytes(f"http://example.test:{closed_port}/ok", resolver=public_resolver,
                        headers={"Authorization": "Bearer VERYSECRET"}, timeout=5)
        self.assertEqual(ctx.exception.status, 0)
        self.assertTrue(ctx.exception.retryable)
        self.assertNotIn("VERYSECRET", str(ctx.exception))

        with self.assertRaises(FetchError) as ctx:
            self.fetch("/500", headers={"Authorization": "Bearer VERYSECRET"})
        self.assertNotIn("VERYSECRET", str(ctx.exception))


class PostTests(FetchTests):
    def post(self, path, **kwargs):
        kwargs.setdefault("resolver", public_resolver)
        return post_bytes(self.base + path, **kwargs)

    def test_post_bytes_form_and_raw(self):
        self.assertEqual(self.post("/echo", data={"a": "1", "b": "2"}), b"a=1&b=2")
        self.assertEqual(self.post("/echo", data=b"raw-body"), b"raw-body")
        self.assertEqual(self.post("/echo", data="text"), b"text")

    def test_post_json_parses_response(self):
        parsed = post_json(self.base + "/json", {"q": "x"}, resolver=public_resolver)
        self.assertEqual(parsed, {"ok": True, "n": 1})

    def test_post_private_ip_blocked(self):
        with self.assertRaises(FetchError):
            post_bytes("http://127.0.0.1/ok", data=b"x")
        with self.assertRaises(FetchError):
            post_json("http://10.0.0.1/ok", {"q": 1})

    def test_post_max_bytes(self):
        with self.assertRaises(FetchError):
            self.post("/big", data=b"x", max_bytes=100)
        self.assertEqual(self.post("/echo", data=b"hi", max_bytes=2), b"hi")

    def test_post_redact_masks_secrets(self):
        err = FetchError("failed with my-custom-secret-123", redact=["my-custom-secret-123"])
        self.assertNotIn("my-custom-secret-123", str(err))
        self.assertIn("<ключ>", str(err))
        err = FetchError("failed with my-custom-secret-123", secrets=["my-custom-secret-123"])
        self.assertNotIn("my-custom-secret-123", str(err))
        # redact доходит до сетевой ошибки: секрет из URL не светится в FetchError
        with self.assertRaises(FetchError) as ctx:
            post_bytes("http://user:my-custom-secret-123@example.test/ok", data=b"x",
                       resolver=public_resolver, redact=["my-custom-secret-123"])
        self.assertNotIn("my-custom-secret-123", str(ctx.exception))

    def test_post_status_mapping(self):
        with self.assertRaises(FetchError) as ctx:
            self.post("/429", data=b"x")
        self.assertEqual(ctx.exception.status, 429)
        self.assertTrue(ctx.exception.retryable)


if __name__ == "__main__":
    unittest.main()
