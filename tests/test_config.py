# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from curator import config

GOOD = """
[telegram]
channels = [
  { id = "@news", mode = "core" },
  { id = -100123, mode = "peripheral" },
]
[llm]
providers = [ { name = "x", base_url = "https://x.example/v1/", model = "m", api_key_env = "X_KEY" } ]
[digest]
times = ["09:30"]
[profile]
interest = \"\"\"Меня интересуют мосты\"\"\"
threshold = 7
"""


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, text=GOOD, env=""):
        (self.dir / "config.toml").write_text(text, encoding="utf-8")
        if env:
            (self.dir / ".env").write_text(env, encoding="utf-8")

    def test_reads_settings_and_defaults(self):
        self.write()
        st = config.load(self.dir / "config.toml")
        self.assertEqual([c.id for c in st.channels], ["@news", "-100123"])
        self.assertEqual([c.mode for c in st.channels], ["core", "peripheral"])
        self.assertEqual(st.digest_times, ("09:30",))
        self.assertEqual(st.collect_interval_min, 15)                         # значение по умолчанию
        self.assertEqual(st.max_items_per_source, 5)                          # лимит одного источника
        self.assertEqual(st.keep_days, 60)                                    # автоочистка по умолчанию
        self.assertEqual((st.profile["threshold"], st.profile["interest"]), (7, "Меня интересуют мосты"))
        self.assertEqual(st.providers[0].base_url, "https://x.example/v1")    # хвостовой слэш убран
        self.assertEqual(st.db_path, self.dir / "data" / "curator.db")

    def test_env_loads_and_only_names_are_reported(self):
        self.write(env="# комментарий\nTELEGRAM_API_ID=12345\nTELEGRAM_API_HASH='abc def'\nX_KEY=\"k-1\"\n")
        st = config.load(self.dir / "config.toml")
        self.assertEqual(os.environ["TELEGRAM_API_HASH"], "abc def")
        self.assertEqual(config.missing_secrets(st), ["TELEGRAM_BOT_TOKEN"])  # только имя, не значение
        (self.dir / ".env").unlink()
        os.environ["TELEGRAM_BOT_TOKEN"] = "t"
        self.assertEqual(config.missing_secrets(config.load(self.dir / "config.toml", env=False)), [])

    def test_env_does_not_override_environment(self):
        self.write(env="TELEGRAM_API_ID=111\n")
        os.environ["TELEGRAM_API_ID"] = "222"
        config.load(self.dir / "config.toml")
        self.assertEqual(os.environ["TELEGRAM_API_ID"], "222")

    def test_bad_env_line_is_reported_with_number(self):
        self.write(env="TELEGRAM_API_ID\n")
        with self.assertRaisesRegex(config.ConfigError, "строка 1"):
            config.load(self.dir / "config.toml")

    def test_bad_mode_and_bad_time_are_rejected(self):
        self.write(GOOD.replace('mode = "core"', 'mode = "loud"'))
        with self.assertRaisesRegex(config.ConfigError, "loud"):
            config.load(self.dir / "config.toml")
        self.write(GOOD.replace('times = ["09:30"]', 'times = ["9 morning"]'))
        with self.assertRaisesRegex(config.ConfigError, "9 morning"):
            config.load(self.dir / "config.toml")

    def test_missing_file(self):
        with self.assertRaises(config.ConfigError):
            config.load(self.dir / "nope.toml")

    def test_sources_validated(self):
        with_sources = GOOD + '''
[sources]
list = [
  { kind = "rss", url = "https://habr.com/feed/", title = "Habr", category = "IT", mode = "core" },
]
'''
        self.write(with_sources)
        st = config.load(self.dir / "config.toml")
        self.assertEqual(len(st.sources), 1)
        self.assertEqual((st.sources[0].kind, st.sources[0].url, st.sources[0].mode), ("rss", "https://habr.com/feed/", "core"))

        self.write(with_sources.replace('kind = "rss"', 'kind = "unknown"'))
        with self.assertRaisesRegex(config.ConfigError, "kind"):
            config.load(self.dir / "config.toml")
        self.write(with_sources.replace('mode = "core"', 'mode = "loud"'))
        with self.assertRaisesRegex(config.ConfigError, "mode"):
            config.load(self.dir / "config.toml")
        self.write(with_sources.replace('url = "https://habr.com/feed/"', 'url = ""'))
        with self.assertRaisesRegex(config.ConfigError, "url"):
            config.load(self.dir / "config.toml")

    def test_non_rss_source_without_url_needs_config(self):
        # hn/devto/github живут на config_json: url может быть пуст, но без config — ошибка.
        base = GOOD + '''
[sources]
list = [
  { kind = "hn", title = "HN top", category = "IT", mode = "peripheral", config = { mode_hn = "top", min_score = 50 } },
]
'''
        self.write(base)
        st = config.load(self.dir / "config.toml")
        self.assertEqual((st.sources[0].kind, st.sources[0].url, st.sources[0].title, st.sources[0].mode),
                         ("hn", "", "HN top", "peripheral"))
        self.assertEqual(json.loads(st.sources[0].config_json)["min_score"], 50)

        self.write(base.replace('config = { mode_hn = "top", min_score = 50 }', ''))
        with self.assertRaisesRegex(config.ConfigError, "config"):
            config.load(self.dir / "config.toml")

        # config принимается и как JSON-строка.
        self.write(base.replace('config = { mode_hn = "top", min_score = 50 }',
                                'config_json = \'{\"query\": \"rust\"}\''))
        st = config.load(self.dir / "config.toml")
        self.assertEqual(json.loads(st.sources[0].config_json)["query"], "rust")

        # Битая JSON-строка — ошибка настройки.
        self.write(base.replace('config = { mode_hn = "top", min_score = 50 }',
                                'config_json = "{broken"'))
        with self.assertRaisesRegex(config.ConfigError, "config"):
            config.load(self.dir / "config.toml")


if __name__ == "__main__":
    unittest.main()
