# -*- coding: utf-8 -*-
import unittest

from curator.urlnorm import normalize_url


class NormalizeUrlTests(unittest.TestCase):
    def test_scheme_and_host_lowercased_path_preserved(self):
        self.assertEqual(normalize_url("HTTPS://WWW.Example.COM/Path/"), "https://example.com/Path")

    def test_host_prefixes_stripped(self):
        for host in ("www.example.com", "m.example.com", "mobile.example.com", "old.example.com"):
            with self.subTest(host=host):
                self.assertEqual(normalize_url(f"https://{host}/a"), "https://example.com/a")

    def test_fragment_and_tracking_params_removed(self):
        url = ("https://example.com/news?utm_source=tg&utm_medium=x&id=42&fbclid=zzz&gclid=g"
               "&yclid=y&mc_cid=1&mc_eid=2&ref=home&ref_src=s&igshid=i#comments")
        self.assertEqual(normalize_url(url), "https://example.com/news?id=42")

    def test_query_sorted(self):
        self.assertEqual(normalize_url("https://example.com/?b=2&a=1&b=1"),
                         "https://example.com/?a=1&b=1&b=2")

    def test_trailing_slash_removed_except_root(self):
        self.assertEqual(normalize_url("https://example.com/a/b/"), "https://example.com/a/b")
        self.assertEqual(normalize_url("https://example.com/"), "https://example.com/")
        self.assertEqual(normalize_url("https://example.com"), "https://example.com")

    def test_default_port_dropped_nondefault_kept(self):
        self.assertEqual(normalize_url("http://example.com:80/a"), "http://example.com/a")
        self.assertEqual(normalize_url("https://example.com:443/a"), "https://example.com/a")
        self.assertEqual(normalize_url("https://example.com:8080/a"), "https://example.com:8080/a")

    def test_blank_query_values_kept(self):
        self.assertEqual(normalize_url("https://example.com/?b=2&a="), "https://example.com/?a=&b=2")

    def test_idempotent(self):
        url = "https://www.example.com/A/?utm_source=x&b=2&a=1#frag"
        once = normalize_url(url)
        self.assertEqual(normalize_url(once), once)

    def test_invalid_urls(self):
        for url in ("", "   ", None, 123, "ftp://example.com/x", "file:///etc/passwd",
                    "example.com/no-scheme", "//example.com/x", "https://",
                    "https://user:pass@example.com/", "mailto:a@example.com"):
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url), "")


if __name__ == "__main__":
    unittest.main()
