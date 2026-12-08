#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MediaItem.safe_name() 归档文件名生成测试。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl.scanner import MediaItem


def _item(author: str = "", title: str = "", duration: int = 0) -> MediaItem:
    return MediaItem(
        media_id="0" * 32,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + "0" * 32,
        decode_key="42",
        title=title,
        author=author,
        duration=duration,
    )


class SafeNameTest(unittest.TestCase):
    def test_invalid_chars_replaced(self):
        """Windows 非法字符 \\ / : * ? \" < > | 以及 CR/LF/TAB 应被替换成下划线。"""
        item = _item(author='作\\/:*?"<>|者', title='标\\/:*?"<>|题', duration=0)
        name = item.safe_name()

        self.assertEqual(name, "作_________者_标_________题")
        for ch in '\\/:*?"<>|\r\n\t':
            self.assertNotIn(ch, name)

        name2 = _item(author="a\tb\nc", title="d\re").safe_name()
        for ch in "\r\n\t":
            self.assertNotIn(ch, name2)

    def test_overlong_name_truncated(self):
        """作者截断到 24 字、标题截断到 40 字，时长格式为 秒+s。"""
        item = _item(author="作" * 100, title="标" * 100, duration=339)
        parts = item.safe_name().split("_")

        self.assertEqual(parts[0], "作" * 24)
        self.assertEqual(parts[1], "标" * 40)
        self.assertEqual(parts[2], "339s")
        self.assertEqual(len(item.safe_name()), 24 + 1 + 40 + 1 + 4)

    def test_empty_author_and_title_fallbacks(self):
        """空作者/空标题使用中文兜底；时长为 0 时不拼接时长段。"""
        self.assertEqual(_item().safe_name(), "未知作者_无标题")
        self.assertEqual(_item(author="作者").safe_name(), "作者_无标题")
        self.assertEqual(_item(title="标题").safe_name(), "未知作者_标题")
        self.assertNotIn("0s", _item(title="标题").safe_name())


if __name__ == "__main__":
    unittest.main(verbosity=2)
