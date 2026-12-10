#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.7 T5：MediaItem.safe_name(template) 文件名模板测试。

覆盖：默认行为兼容、7 个占位符、空值省略、非法字符替换、作者/标题截断、
未知占位符保留、渲染为空回退旧命名、DEFAULT_CONFIG 新配置项。
"""
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import gui
from wechat_dl.scanner import BAD_CHARS, MediaItem

MEDIA_ID = "0123456789abcdef0123456789abcdef"   # 32 位，前 8 位 = 01234567
DISCOVERED = 1700000000.0                       # 固定时间戳，日期/时间按本地时区渲染


def _item(author: str = "", title: str = "", duration: int = 0, *,
          media_id: str = MEDIA_ID, feed_id: str = "",
          discovered=DISCOVERED) -> MediaItem:
    return MediaItem(
        media_id=media_id,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + media_id,
        decode_key="42",
        title=title,
        author=author,
        duration=duration,
        feed_id=feed_id,
        discovered=discovered,
    )


def _local(stamp, fmt: str) -> str:
    return time.strftime(fmt, time.localtime(float(stamp)))


class LegacyNameTest(unittest.TestCase):
    """模板为空时保持 v2.6 行为（作者_标题_时长，空值兜底）。"""

    def test_empty_and_whitespace_template_use_legacy_name(self):
        item = _item(author="作者", title="标题", duration=5)
        legacy = "作者_标题_5s"
        self.assertEqual(item.safe_name(), legacy)
        self.assertEqual(item.safe_name(""), legacy)
        self.assertEqual(item.safe_name("   "), legacy)
        self.assertEqual(item._legacy_safe_name(), legacy)

    def test_legacy_fallbacks_unchanged(self):
        self.assertEqual(_item().safe_name(), "未知作者_无标题")
        self.assertEqual(_item(title="标题").safe_name(), "未知作者_标题")
        self.assertEqual(_item(author="作者").safe_name(), "作者_无标题")

    def test_default_config_template_matches_legacy_for_normal_values(self):
        template = gui.DEFAULT_CONFIG["filename_template"]
        self.assertEqual(template, "{author}_{title}_{dur}")
        item = _item(author="作者", title="标题", duration=339)
        self.assertEqual(item.safe_name(template), item.safe_name())


class TemplatePlaceholderTest(unittest.TestCase):
    def test_author_title_dur(self):
        item = _item(author="作者", title="标题", duration=339)
        self.assertEqual(item.safe_name("{author}-{title}-{dur}"), "作者-标题-339s")

    def test_duration_placeholder_empty_when_zero(self):
        item = _item(author="作者", title="标题", duration=0)
        self.assertEqual(item.safe_name("{author}_{dur}"), "作者")

    def test_date_and_time_use_discovered_local_time(self):
        item = _item(author="作者", discovered=DISCOVERED)
        expected = f"{_local(DISCOVERED, '%Y%m%d')}_{_local(DISCOVERED, '%H%M%S')}"
        self.assertEqual(item.safe_name("{date}_{time}"), expected)
        self.assertRegex(item.safe_name("{date}"), r"^\d{8}$")
        self.assertRegex(item.safe_name("{time}"), r"^\d{6}$")

    def test_feed_id_and_media_id8(self):
        item = _item(author="作者", feed_id="1234567890123456789")
        self.assertEqual(item.safe_name("{feed_id}"), "1234567890123456789")
        self.assertEqual(item.safe_name("{media_id8}"), MEDIA_ID[:8])
        self.assertEqual(item.safe_name("{author}_{media_id8}"), "作者_01234567")

    def test_unknown_placeholder_kept_verbatim(self):
        item = _item(author="作者")
        self.assertEqual(item.safe_name("{author}_{unknown}"), "作者_{unknown}")
        self.assertEqual(item.safe_name("{foo}"), "{foo}")

    def test_all_placeholders_together(self):
        item = _item(author="作者", title="标题", duration=5,
                     feed_id="999", discovered=DISCOVERED)
        name = item.safe_name("{author}_{title}_{dur}_{date}_{time}_"
                              "{feed_id}_{media_id8}")
        self.assertIn("作者_标题_5s_", name)
        self.assertIn(_local(DISCOVERED, "%Y%m%d"), name)
        self.assertIn("_999_01234567", name)


class TemplateRulesTest(unittest.TestCase):
    def test_invalid_chars_replaced(self):
        item = _item(author='作\\/:*?"<>|者', title='标\\/:*?"<>|题')
        name = item.safe_name("{author}_{title}")
        for ch in '\\/:*?"<>|':
            self.assertNotIn(ch, name)
        self.assertIn("_", name)

    def test_invalid_chars_in_template_itself_replaced(self):
        item = _item(author="作者", title="标题")
        name = item.safe_name("{author}/{title}")
        self.assertEqual(name, "作者_标题")

    def test_author_truncated_to_24_and_title_to_40(self):
        item = _item(author="作" * 100, title="标" * 100)
        name = item.safe_name("{author}_{title}")
        author, title = name.split("_")
        self.assertEqual(author, "作" * 24)
        self.assertEqual(title, "标" * 40)

    def test_empty_values_omitted_and_underscores_cleaned(self):
        # 标题为空：连续下划线合并、首尾下划线去掉
        item = _item(author="作者", title="", duration=339)
        self.assertEqual(item.safe_name("{author}_{title}_{dur}"), "作者_339s")
        # 作者为空：开头的下划线去掉
        item2 = _item(author="", title="标题", duration=0)
        self.assertEqual(item2.safe_name("{author}_{title}"), "标题")

    def test_rendered_empty_falls_back_to_legacy(self):
        item = _item(author="作者", title="标题", duration=5)
        self.assertEqual(item.safe_name("{feed_id}"), "作者_标题_5s")

    def test_invalid_discovered_does_not_raise(self):
        item = _item(author="作者", discovered="坏时间")
        self.assertRegex(item.safe_name("{date}"), r"^\d{8}$")


class DefaultConfigTest(unittest.TestCase):
    def test_new_config_keys_present(self):
        self.assertEqual(gui.DEFAULT_CONFIG["filename_template"],
                         "{author}_{title}_{dur}")
        self.assertEqual(gui.DEFAULT_CONFIG["log_level"], "INFO")
        self.assertIs(gui.DEFAULT_CONFIG["hotkey_enabled"], False)
        self.assertGreaterEqual(gui.DEFAULT_CONFIG["config_version"], 3)

    def test_bad_chars_pattern_still_used(self):
        self.assertTrue(BAD_CHARS.search('a\\b/c:d*e?f"g<h>i|j'))
        self.assertIsNone(BAD_CHARS.search("正常标题_123"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
