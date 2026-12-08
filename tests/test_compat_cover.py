#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""compat-cover 测试：外置规则 cover 正则、scanner 抓 coverUrl、MediaItem 兼容性。

scanner 部分沿用 tests/test_scanner.py 的合成内存做法：把 JSON 编码成 UTF-16LE
字节流模拟进程内存，不依赖微信、不联网。
"""
import dataclasses
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import compat, scanner

COVER_URL = "https://finder.video.qq.com/251/20304/cover-thumb-abc123"
MEDIA_ID = "0123456789abcdef0123456789abcdef"   # 32 位小写 hex（url 的 m 参数）
DECODE_KEY = "123"
VIDEO_URL = ("https://wxapp.tc.qq.com/251/20302/stodownload"
             "?encfilekey=ABC&idx=1&m=" + MEDIA_ID)

#: task-7 指定的合成文本（coverUrl 夹在 url 与 decodeKey 之间）
SYNTHETIC_TEXT = ('{"url":"' + VIDEO_URL + '",'
                  '"coverUrl":"' + COVER_URL + '",'
                  '"decodeKey":"' + DECODE_KEY + '"}')


def _utf16_feed(fields: dict) -> bytes:
    """把 dict 序列化成紧凑 JSON，再编码成 UTF-16LE，模拟进程内存里的字符串。"""
    return json.dumps(fields, ensure_ascii=False).encode("utf-16-le")


def _needle_pos(data: bytes) -> int:
    pos = data.find("decodeKey".encode("utf-16-le"))
    assert pos >= 0, "合成数据里没有 decodeKey"
    return pos


class CompiledRulesTest(unittest.TestCase):
    def test_compiled_contains_all_fields_including_cover(self):
        compiled = compat.get_compiled()
        self.assertEqual(set(compiled), set(compat.FIELD_NAMES))
        self.assertIn("cover", compiled)
        self.assertIsInstance(compiled["cover"], re.Pattern)
        self.assertTrue(compiled["cover"].pattern)

    def test_all_compiled_patterns_recompile(self):
        """compiled 里每个 pattern 都能被 re.compile 接受（即确实编译成功）。"""
        for name, pat in compat.get_compiled().items():
            with self.subTest(field=name):
                self.assertIsInstance(pat, re.Pattern)
                re.compile(pat.pattern)

    def test_cover_pattern_matches_synthetic_text(self):
        m = compat.get_compiled()["cover"].search(SYNTHETIC_TEXT)
        self.assertIsNotNone(m, "cover 正则应能从合成文本里抓到 URL")
        self.assertEqual(m.group(1), COVER_URL)

    def test_cover_pattern_supports_three_field_names(self):
        pat = compat.get_compiled()["cover"]
        for field in ("coverUrl", "fullCoverUrl", "thumbUrl"):
            with self.subTest(field=field):
                text = '{"%s":"%s"}' % (field, COVER_URL)
                m = pat.search(text)
                self.assertIsNotNone(m)
                self.assertEqual(m.group(1), COVER_URL)

    def test_external_compat_json_declares_cover(self):
        """外置规则文件必须带 cover，否则热加载后会丢掉封面能力。"""
        self.assertTrue(compat.RULES_PATH.is_file(), "compat.json 应存在")
        raw = json.loads(compat.RULES_PATH.read_text(encoding="utf-8-sig"))
        self.assertIn("cover", raw["fields"])
        self.assertTrue(raw["fields"]["cover"])


class ScannerCoverTest(unittest.TestCase):
    def test_default_pats_contains_cover(self):
        self.assertIn("cover", scanner._DEFAULT_PATS)
        self.assertIs(scanner._DEFAULT_PATS["cover"], scanner.RE_COVER)
        m = scanner.RE_COVER.search(SYNTHETIC_TEXT)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), COVER_URL)

    def test_parse_extracts_cover_url(self):
        data = _utf16_feed({
            "url": VIDEO_URL,
            "coverUrl": COVER_URL,
            "decodeKey": DECODE_KEY,
        })
        item = scanner._parse(data, _needle_pos(data))

        self.assertIsNotNone(item, "_parse 应该解析出 MediaItem")
        self.assertEqual(item.cover_url, COVER_URL)
        self.assertEqual(item.decode_key, DECODE_KEY)
        self.assertEqual(item.media_id, MEDIA_ID)
        self.assertIn("finder.video.qq.com", item.url)

    def test_parse_supports_alias_cover_fields(self):
        for field in ("fullCoverUrl", "thumbUrl"):
            with self.subTest(field=field):
                data = _utf16_feed({
                    "url": VIDEO_URL,
                    field: COVER_URL,
                    "decodeKey": DECODE_KEY,
                })
                item = scanner._parse(data, _needle_pos(data))
                self.assertIsNotNone(item)
                self.assertEqual(item.cover_url, COVER_URL)

    def test_parse_without_cover_keeps_default_empty(self):
        """旧数据没有封面字段时 cover_url 应为空串，不能解析失败。"""
        data = _utf16_feed({"url": VIDEO_URL, "decodeKey": DECODE_KEY})
        item = scanner._parse(data, _needle_pos(data))

        self.assertIsNotNone(item)
        self.assertEqual(item.cover_url, "")
        self.assertEqual(item.decode_key, DECODE_KEY)


class MediaItemCompatTest(unittest.TestCase):
    def test_default_cover_url_is_empty(self):
        item = scanner.MediaItem(media_id="m", url="u", decode_key="k")
        self.assertEqual(item.cover_url, "")
        self.assertEqual(item.title, "")
        self.assertEqual(item.author, "")
        self.assertEqual(item.duration, 0)

    def test_field_order_unchanged(self):
        """原有 10 个字段顺序不能变；新增字段只能追加在末尾。"""
        names = [f.name for f in dataclasses.fields(scanner.MediaItem)]
        self.assertEqual(names[:11], [
            "media_id", "url", "decode_key", "title", "author", "duration",
            "size", "status", "path", "discovered", "cover_url",
        ])

    def test_eleven_positional_args_still_accepted(self):
        """构造 11 个位置参数仍可用（cover_url 作为第 11 个）。"""
        item = scanner.MediaItem(
            "m" * 32,
            "https://finder.video.qq.com/251/20302/stodownload?m=" + "m" * 32,
            "123",
            "标题",
            "作者",
            42,
            1024,
            "待下载",
            "downloads/a.mp4",
            1700000000.0,
            COVER_URL,
        )
        self.assertEqual(item.media_id, "m" * 32)
        self.assertEqual(item.url,
                         "https://finder.video.qq.com/251/20302/stodownload?m=" + "m" * 32)
        self.assertEqual(item.decode_key, "123")
        self.assertEqual(item.title, "标题")
        self.assertEqual(item.author, "作者")
        self.assertEqual(item.duration, 42)
        self.assertEqual(item.size, 1024)
        self.assertEqual(item.status, "待下载")
        self.assertEqual(item.path, "downloads/a.mp4")
        self.assertEqual(item.discovered, 1700000000.0)
        self.assertEqual(item.cover_url, COVER_URL)


if __name__ == "__main__":
    unittest.main(verbosity=2)
