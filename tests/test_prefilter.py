# -*- coding: utf-8 -*-
import unittest

from curator import prefilter
from curator.model import Post


def post(text, **kw):
    return Post(channel_id=-1001, msg_id=1, date=0, text=text, **kw)


LONG = "Достаточно длинный текст, чтобы пройти порог в восемьдесят символов, и даже с запасом."


class PrefilterTests(unittest.TestCase):
    def test_normalize_collapses_whitespace(self):
        self.assertEqual(prefilter.normalize("  а  б \n  в\t  "), "а б в")
        self.assertEqual(prefilter.normalize(None), "")

    def test_same_text_gives_same_hash(self):
        base = "Вышел Python 3.14! Что нового — разбираем."
        same = "вышел   python 3 14\nчто нового разбираем"     # без регистра, знаков и с другими пробелами
        self.assertEqual(prefilter.text_hash(base), prefilter.text_hash(same))
        self.assertNotEqual(prefilter.text_hash(base), prefilter.text_hash("Вышел Python 3.13"))
        self.assertEqual(len(prefilter.text_hash(base)), 40)
        self.assertEqual((prefilter.text_hash(""), prefilter.text_hash(None)), ("", ""))   # без текста хеш пустой

    def test_decide_rules(self):
        ex = prefilter.compile_exclude([r"(?i)#реклама\b", r"промокод"])
        self.assertEqual(prefilter.decide(post(LONG), "core", ex), (True, "ok"))
        self.assertEqual(prefilter.decide(post("Коротко"), "peripheral", ex), (False, "short"))
        self.assertEqual(prefilter.decide(post("Коротко"), "core", ex), (True, "ok"))          # core по длине не режем
        self.assertEqual(prefilter.decide(post(LONG + " #реклама"), "core", ex), (False, "excluded"))
        self.assertEqual(prefilter.decide(post(LONG, is_service=True), "core", ex), (False, "service"))
        self.assertEqual(prefilter.decide(post("", has_media=True), "peripheral", ex), (False, "no_text"))   # фото без подписи
        self.assertEqual(prefilter.decide(post("", has_media=True), "core", ex), (False, "no_text"))
        self.assertEqual(prefilter.decide(post(""), "core", ex), (False, "empty"))
        self.assertEqual(prefilter.decide(post("Коротко"), "core", None), (True, "ok"))        # регулярок нет

    def test_bad_regex_is_reported(self):
        with self.assertRaisesRegex(ValueError, "exclude_regex"):
            prefilter.compile_exclude(["("])
        self.assertIsNone(prefilter.compile_exclude([]))


if __name__ == "__main__":
    unittest.main()
