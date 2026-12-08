#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scanner._parse 解析器测试。

构造合成 UTF-16LE 内存镜像（不依赖微信进程）：
  * 在字节流里定位 UTF-16LE 的 b"decodeKey" 偏移 pos；
  * 调 scanner._parse(data, pos)；
  * 断言 media_id / decode_key / title / author / duration / url 被正确配对。
"""
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import scanner

MEDIA_ID = "0123456789abcdef0123456789abcdef"  # 32 位小写 hex（url 的 m 参数）
DECODE_KEY = "1833018893"
TITLE = "测试标题"
AUTHOR = "测试作者"
DURATION = 339
TOKEN = "&token=XYZ"
URL = ("https://wxapp.tc.qq.com/251/20302/stodownload"
       "?encfilekey=ABC&idx=1&m=" + MEDIA_ID)


def _utf16_feed(fields: dict) -> bytes:
    """把 dict 序列化成紧凑 JSON，再编码成 UTF-16LE，模拟进程内存里的字符串。"""
    return json.dumps(fields, ensure_ascii=False).encode("utf-16-le")


def _needle_pos(data: bytes) -> int:
    # scanner 在原始字节上找的是 UTF-16LE 编码的 "decodeKey"
    pos = data.find("decodeKey".encode("utf-16-le"))
    assert pos >= 0, "合成数据里没有 decodeKey"
    return pos


class ScannerParseTest(unittest.TestCase):
    def test_parse_url_before_decode_key(self):
        """真实内存里的常见字段顺序：url / urlToken 在前，decodeKey 在后。"""
        data = _utf16_feed({
            "url": URL,
            "urlToken": TOKEN,
            "decodeKey": DECODE_KEY,
            "description": TITLE,
            "nickname": AUTHOR,
            "videoPlayLen": DURATION,
        })
        pos = _needle_pos(data)

        item = scanner._parse(data, pos)

        self.assertIsNotNone(item, "_parse 应该解析出 MediaItem")
        self.assertEqual(item.media_id, MEDIA_ID)
        self.assertEqual(item.decode_key, DECODE_KEY)
        self.assertEqual(item.title, TITLE)
        self.assertEqual(item.author, AUTHOR)
        self.assertEqual(item.duration, DURATION)

        parsed = urlparse(item.url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.hostname, "finder.video.qq.com")
        self.assertEqual(parsed.path, "/251/20302/stodownload")
        self.assertIn("&token=XYZ", item.url)
        self.assertEqual(parse_qs(parsed.query)["m"], [MEDIA_ID])

    def test_parse_url_after_decode_key(self):
        """字段顺序变化（url 在 decodeKey 之后）也应能按"最近命中"正确配对。"""
        data = _utf16_feed({
            "decodeKey": DECODE_KEY,
            "urlToken": TOKEN,
            "url": URL,
            "description": TITLE,
            "nickname": AUTHOR,
            "videoPlayLen": DURATION,
        })
        pos = _needle_pos(data)

        item = scanner._parse(data, pos)

        self.assertIsNotNone(item, "_parse 应该解析出 MediaItem")
        self.assertEqual(item.media_id, MEDIA_ID)
        self.assertEqual(item.decode_key, DECODE_KEY)
        self.assertEqual(item.title, TITLE)
        self.assertEqual(item.author, AUTHOR)
        self.assertEqual(item.duration, DURATION)
        self.assertEqual(urlparse(item.url).hostname, "finder.video.qq.com")
        self.assertIn("&token=XYZ", item.url)


if __name__ == "__main__":
    unittest.main(verbosity=2)
