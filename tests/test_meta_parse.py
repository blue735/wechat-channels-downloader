#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.8 W2：元数据解析器测试（转义 JSON / 多锚点对象窗口 / 反向登记 / T2.5 扫描面）。

全部纯离线：只构造 JSON 字符串喂给 scanner 的元数据函数，不读微信内存、不联网。
每个用例开始前清空全局元数据索引（metaindex.GLOBAL），断言 by_feed / by_media
内容与 lookup 结果，覆盖计划 W2 的验收点。
"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import scanner
from wechat_dl.metaindex import GLOBAL as IDX

MID1 = "0123456789abcdef0123456789abcdef"   # 32 位小写 hex
MID2 = "fedcba9876543210fedcba9876543210"
MID3 = "11112222333344445555666677778888"
FID1 = "1500000000000000001"
FID2 = "1500000000000000002"
FID3 = "1500000000000000003"


def _url(mid: str) -> str:
    """一个带 m= 的视频地址（真实数据里 url / thumb_url / coverUrl 都长这样）"""
    return ("https://finder.video.qq.com/251/20302/stodownload"
            "?encfilekey=ENC&hy=SH&idx=1&m=" + mid)


def _feed_obj(feed_id: str, nick: str, title=None, media_ids=(),
              id_after: bool = False, media_field: str = "url") -> str:
    """拼一个贴近真实结构的 feed 对象：id / nickname / description / media[url]"""
    parts = []
    if not id_after:
        parts.append('"id":"%s"' % feed_id)
    parts.append('"nickname":"%s"' % nick)
    if title is not None:
        parts.append('"object_desc":{"description":"%s"}' % title)
    if media_ids:
        parts.append('"media":[%s]' % ",".join(
            '{"%s":"%s"}' % (media_field, _url(mid)) for mid in media_ids))
    if id_after:
        parts.append('"id":"%s"' % feed_id)
    return "{" + ",".join(parts) + "}"


def _js_escape(txt: str) -> str:
    """模拟"JSON 作为字符串再嵌套一层"的内存形态：反斜杠与引号各转义一次。"""
    return txt.replace("\\", "\\\\").replace('"', '\\"')


class NormalizeJsonTextTest(unittest.TestCase):
    """T2.1 _normalize_json_text：\\" -> "、\\\\ -> \\，且不碰正常 JSON。"""

    def test_escaped_quotes_normalized(self):
        raw = '{\\"id\\":\\"123\\",\\"nickname\\":\\"作者\\"}'
        self.assertEqual(scanner._normalize_json_text(raw),
                         '{"id":"123","nickname":"作者"}')

    def test_escaped_backslash_pair_then_quote(self):
        # 真实字符：a \ \ \ " c → 前两个 \ 是转义反斜杠，\" 才是转义引号 → a \" c
        raw = 'a\\\\\\"c'
        self.assertEqual(scanner._normalize_json_text(raw), 'a\\"c')

    def test_plain_text_untouched(self):
        plain = '{"id":"123","nickname":"作者","description":"标题"}'
        self.assertEqual(scanner._normalize_json_text(plain), plain)
        self.assertEqual(scanner._normalize_json_text("没有引号也没有反斜杠"), "没有引号也没有反斜杠")

    def test_bad_input_returns_as_is(self):
        for value in (None, "", 123, b"bytes"):
            self.assertEqual(scanner._normalize_json_text(value), value)


class IterMetaObjectsTest(unittest.TestCase):
    """T2.2 _iter_meta_objects：对象窗口、前后 id、m= 归属、转义/截断。"""

    def test_plain_object_yields_all_fields(self):
        txt = _feed_obj(FID1, "作者甲", "标题甲", [MID1])
        objs = list(scanner._iter_meta_objects(txt))
        self.assertEqual(len(objs), 1)
        fid, nick, desc, mids, source = objs[0]
        self.assertEqual((fid, nick, desc), (FID1, "作者甲", "标题甲"))
        self.assertEqual(mids, (MID1,))
        self.assertEqual(source, "json")

    def test_escaped_object_yields_all_fields(self):
        txt = _js_escape(_feed_obj(FID1, "作者甲", "标题甲", [MID1]))
        objs = list(scanner._iter_meta_objects(txt))
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0][:3], (FID1, "作者甲", "标题甲"))
        self.assertEqual(objs[0][3], (MID1,))

    def test_id_after_nickname_is_found(self):
        txt = _feed_obj(FID1, "后置ID作者", "标题", [], id_after=True)
        objs = list(scanner._iter_meta_objects(txt))
        self.assertEqual(objs[0][0], FID1)

    def test_description_missing_is_empty(self):
        txt = _feed_obj(FID1, "无标题作者", None, [MID1])
        objs = list(scanner._iter_meta_objects(txt))
        self.assertEqual(objs[0][2], "")

    def test_media_ids_stay_in_own_object_window(self):
        txt = (_feed_obj(FID1, "作者甲", "标题甲", [MID1], media_field="url")
               + _feed_obj(FID2, "作者乙", "标题乙", [MID2], media_field="thumb_url"))
        objs = list(scanner._iter_meta_objects(txt))
        self.assertEqual(len(objs), 2)
        by_fid = {o[0]: o for o in objs}
        self.assertEqual(by_fid[FID1][3], (MID1,))
        self.assertEqual(by_fid[FID2][3], (MID2,))

    def test_truncated_object_still_parses(self):
        txt = ('{"id":"%s","nickname":"截断作者","description":"截断标题"'
               ',"media":[{"url":"%s"}' % (FID1, _url(MID1)))
        objs = list(scanner._iter_meta_objects(txt))
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0][:3], (FID1, "截断作者", "截断标题"))
        self.assertEqual(objs[0][3], (MID1,))

    def test_no_nickname_yields_nothing(self):
        self.assertEqual(list(scanner._iter_meta_objects('{"id":"%s"}' % FID1)), [])
        self.assertEqual(list(scanner._iter_meta_objects("")), [])


class CollectMetaTest(unittest.TestCase):
    """T2.3/T2.4 _collect_meta：双索引登记、去重、旧 dict 兼容、source 标记。"""

    def setUp(self):
        IDX.clear()

    def tearDown(self):
        IDX.clear()

    def test_plain_json_registers_feed_and_media(self):
        txt = _feed_obj(FID1, "作者甲", "标题甲", [MID1, MID1])
        self.assertTrue(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(IDX.by_feed[FID1], ("作者甲", "标题甲"))
        self.assertEqual(IDX.by_media[MID1], ("作者甲", "标题甲"))
        self.assertEqual(IDX.lookup(FID1), ("作者甲", "标题甲", "json"))
        self.assertEqual(IDX.lookup("", MID1), ("作者甲", "标题甲", "json"))

    def test_escaped_json_registers(self):
        txt = _js_escape(_feed_obj(FID2, "转义作者", "转义标题", [MID2]))
        self.assertTrue(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(IDX.lookup(FID2), ("转义作者", "转义标题", "json"))
        self.assertEqual(IDX.lookup("", MID2), ("转义作者", "转义标题", "json"))

    def test_mixed_plain_and_escaped_text(self):
        """同一段内存里转义/未转义对象混合：两个都要，且 media 不能串作者。"""
        txt = (_feed_obj(FID1, "作者甲", "标题甲", [MID1])
               + "\n" + _js_escape(_feed_obj(FID2, "作者乙", "标题乙", [MID2])))
        self.assertTrue(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(IDX.lookup("", MID1), ("作者甲", "标题甲", "json"))
        self.assertEqual(IDX.lookup("", MID2), ("作者乙", "标题乙", "json"))

    def test_media_id_only_in_thumb_url(self):
        txt = _feed_obj(FID1, "缩略图作者", "缩略图标题", [MID1], media_field="thumb_url")
        self.assertTrue(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(IDX.by_media[MID1], ("缩略图作者", "缩略图标题"))

    def test_duplicate_object_registered_once(self):
        txt = _feed_obj(FID1, "作者甲", "标题甲", [MID1])
        self.assertTrue(scanner._collect_meta(txt, scanner._ID_META))
        self.assertFalse(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(len(IDX.by_feed), 1)
        self.assertEqual(len(IDX.by_media), 1)

    def test_legacy_id_meta_dict_is_synced(self):
        txt = _feed_obj(FID1, "作者甲", "标题甲", [MID1])
        legacy: dict = {}
        self.assertTrue(scanner._collect_meta(txt, legacy))
        self.assertEqual(legacy[FID1], ("作者甲", "标题甲"))
        self.assertFalse(scanner._collect_meta(txt, legacy))

    def test_id_anywhere_in_same_object_linked_to_feed(self):
        """v2.8 对抗审查 A1 后：id 与 nickname 在同一对象内就登记（不再靠 20000 距离猜）。"""
        txt = ('{"nickname":"远ID作者","media":[{"url":"%s"}],'
               '"pad":"%s","id":"%s"}' % (_url(MID1), "x" * 20050, FID1))
        scanner._collect_meta(txt, scanner._ID_META)
        self.assertIn(FID1, IDX.by_feed)
        self.assertEqual(IDX.by_media.get(MID1, ("", ""))[0], "远ID作者")

    def test_description_anywhere_in_same_object_accepted(self):
        """v2.8 对抗审查 A1 后：同一 `{...}` 对象内的 description 都算本作品（不再靠 4000 距离猜）。"""
        txt = ('{"id":"%s","nickname":"远描述作者","pad":"%s",'
               '"description":"不该收的标题"}' % (FID1, "x" * 4050))
        scanner._collect_meta(txt, scanner._ID_META)
        self.assertEqual(IDX.by_feed[FID1], ("远描述作者", "不该收的标题"))

    def test_media_before_nickname_still_attached(self):
        """个别对象字段顺序反过来（media 在 nickname 前）时也要能关联上。"""
        txt = ('{"url":"%s","nickname":"前置媒体作者",'
               '"description":"前置媒体标题","id":"%s"}' % (_url(MID1), FID1))
        scanner._collect_meta(txt, scanner._ID_META)
        self.assertEqual(IDX.by_media.get(MID1), ("前置媒体作者", "前置媒体标题"))

    def test_empty_and_noise_return_false(self):
        for txt in ("", "   ", "no metadata here", None, '{"id":"%s"}' % FID1):
            self.assertFalse(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(len(IDX.by_feed), 0)
        self.assertEqual(len(IDX.by_media), 0)

    def test_nested_escaped_quotes_in_description(self):
        """转义引号嵌套：归一化后 description 正确解码，不破坏对象结构。"""
        txt = _js_escape(
            '{"id":"%s","nickname":"引号作者","description":"他说\\"你好\\""}' % FID1)
        self.assertTrue(scanner._collect_meta(txt, scanner._ID_META))
        self.assertEqual(IDX.by_feed[FID1], ("引号作者", '他说"你好"'))

    def test_source_marked_json(self):
        txt = _feed_obj(FID1, "作者甲", "标题甲", [MID1])
        scanner._collect_meta(txt, scanner._ID_META)
        self.assertEqual(IDX.lookup(FID1)[2], "json")
        self.assertEqual(IDX.lookup("", MID1)[2], "json")
        self.assertEqual(IDX.coverage()["sources"], {"json": 2})

    def test_lookup_prefers_media_over_feed(self):
        IDX.add(feed_id=FID1, author="旧作者", title="旧标题", source="feed")
        IDX.add(media_ids=(MID1,), author="新作者", title="新标题", source="json")
        self.assertEqual(IDX.lookup(FID1, MID1), ("新作者", "新标题", "json"))
        self.assertEqual(IDX.lookup(FID1), ("旧作者", "旧标题", "feed"))


class ParseReverseRegistrationTest(unittest.TestCase):
    """T2.4 反向登记：JSON 直读路径产出的条目按 media_id 入库，供原生链路复用。"""

    def setUp(self):
        IDX.clear()

    def tearDown(self):
        IDX.clear()

    def _utf16(self, fields: dict) -> bytes:
        import json
        return json.dumps(fields, ensure_ascii=False).encode("utf-16-le")

    def test_parse_registers_reverse_meta(self):
        data = self._utf16({
            "url": _url(MID1),
            "decodeKey": "1833018893",
            "description": "直读标题",
            "nickname": "直读作者",
        })
        pos = data.find("decodeKey".encode("utf-16-le"))
        item = scanner._parse(data, pos)
        self.assertIsNotNone(item)
        self.assertEqual(item.title, "直读标题")
        self.assertEqual(item.title_source, "json")
        self.assertEqual(IDX.lookup("", MID1), ("直读作者", "直读标题", "json"))

    def test_parse_ascii_registers_reverse_meta(self):
        import json
        data = json.dumps({
            "url": _url(MID2),
            "decodeKey": "42",
            "description": "ASCII标题",
            "nickname": "ASCII作者",
        }, ensure_ascii=False).encode("utf-8")
        pos = data.find(b'"decodeKey"')
        item = scanner._parse_ascii(data, pos)
        self.assertIsNotNone(item)
        self.assertEqual(item.title_source, "json")
        self.assertEqual(IDX.lookup("", MID2), ("ASCII作者", "ASCII标题", "json"))

    def test_parse_without_title_does_not_mark_source(self):
        data = self._utf16({"url": _url(MID3), "decodeKey": "42"})
        pos = data.find("decodeKey".encode("utf-16-le"))
        item = scanner._parse(data, pos)
        self.assertIsNotNone(item)
        self.assertEqual(item.title, "")
        self.assertEqual(item.title_source, "")


class RefreshMetaScanTest(unittest.TestCase):
    """T2.5 refresh_meta：60 秒小区域全量扫描 + 3 秒预算 + 热区快速路径不回归。"""

    def setUp(self):
        IDX.clear()
        self._saved = (scanner._ID_META_TS, scanner._META_FULL_TS,
                       scanner._META_PID_ROTATE, dict(scanner._META_HOT))
        scanner._ID_META_TS = 0.0
        scanner._META_FULL_TS = 0.0
        scanner._META_PID_ROTATE = 0
        scanner._META_HOT.clear()
        scanner._ID_META["__refresh_test__"] = ("作者", "标题")

    def tearDown(self):
        IDX.clear()
        scanner._ID_META_TS, scanner._META_FULL_TS = self._saved[0], self._saved[1]
        scanner._META_PID_ROTATE = self._saved[2]
        scanner._META_HOT.clear()
        scanner._META_HOT.update(self._saved[3])

    def _patches(self, calls):
        def fake_scan(handle, regions, deadline=None):
            calls.append(deadline)
            return [(0x1000, 0x1000)]

        return [
            mock.patch.object(scanner, "list_wechat_pids",
                              lambda: [(4242, "Weixin.exe")]),
            mock.patch.object(scanner, "k32", mock.MagicMock()),
            mock.patch.object(scanner, "_meta_regions_for",
                              lambda handle, pid, full=False: [(0x1000, 0x1000)]),
            mock.patch.object(scanner, "_scan_meta_regions", fake_scan),
        ]

    def test_full_scan_every_interval_and_deadline_budget(self):
        calls: list = []
        patches = self._patches(calls)
        for patch in patches:
            patch.start()
        try:
            # 首次（_META_FULL_TS=0）：做一次带 3 秒预算的全量小区域扫描
            scanner.refresh_meta(force=False)
            self.assertEqual(len(calls), 1)
            self.assertIsNotNone(calls[0])
            self.assertGreater(scanner._META_FULL_TS, 0.0)

            # min_interval 内再次调用：直接返回缓存，不再扫内存
            scanner.refresh_meta(force=False)
            self.assertEqual(len(calls), 1)

            # 绕过 min_interval，但 60 秒全量窗口未到：只走热区快速路径
            # （v2.8 对抗审查 C7 后：热区路径也带预算 deadline，避免 _ID_META 为空时无上限扫）
            scanner._ID_META_TS = 0.0
            scanner.refresh_meta(force=False)
            self.assertEqual(len(calls), 2)
            self.assertIsNotNone(calls[-1])

            # 全量窗口到期：重新带预算扫描
            scanner._ID_META_TS = 0.0
            scanner._META_FULL_TS = 0.0
            scanner.refresh_meta(force=False)
            self.assertEqual(len(calls), 3)
            self.assertIsNotNone(calls[-1])

            # force=True 任何时候都做全量扫描
            scanner.refresh_meta(force=True)
            self.assertEqual(len(calls), 4)
            self.assertIsNotNone(calls[-1])
        finally:
            for patch in patches:
                patch.stop()

    def test_full_scan_covers_all_processes_and_rotates(self):
        """全量扫描要遍历所有微信进程；预算不够时轮转起点，避免尾部进程饿死。"""
        pids_seen: list[int] = []

        def fake_regions(handle, pid, full=False):
            pids_seen.append(pid)
            return [(0x1000, 0x1000)]

        patches = [
            mock.patch.object(scanner, "list_wechat_pids",
                              lambda: [(11, "Weixin.exe"),
                                       (22, "WeChatAppEx.exe")]),
            mock.patch.object(scanner, "k32", mock.MagicMock()),
            mock.patch.object(scanner, "_meta_regions_for", fake_regions),
            mock.patch.object(scanner, "_scan_meta_regions",
                              lambda handle, regions, deadline=None: []),
        ]
        for patch in patches:
            patch.start()
        try:
            scanner.refresh_meta(force=True)
            self.assertEqual(set(pids_seen), {11, 22})
            self.assertEqual(scanner._META_PID_ROTATE, 1)
        finally:
            for patch in patches:
                patch.stop()

    def test_full_regions_include_small_regions_and_keep_hot(self):
        scanner._META_HOT[7] = [(0x1000, 0x1000), (0x20000, 4 << 20)]
        small = [(0x1000, 0x1000), (0x9000, 0x2000)]
        with mock.patch.object(scanner, "_all_regions",
                               lambda handle, max_bytes=None: iter(small)):
            fast = scanner._meta_regions_for(None, 7, full=False)
            full = scanner._meta_regions_for(None, 7, full=True)
        self.assertEqual(set(fast), {(0x1000, 0x1000), (0x20000, 4 << 20)})
        self.assertIn((0x9000, 0x2000), full)        # 新出现的小区域被补扫到
        self.assertIn((0x1000, 0x1000), full)        # 热区保留且不重复
        self.assertIn((0x20000, 4 << 20), full)      # 大热区保留
        self.assertEqual(full.count((0x1000, 0x1000)), 1)

    def test_scan_meta_regions_callable_without_deadline(self):
        self.assertEqual(
            scanner._scan_meta_regions(None, []), [])
        expired = scanner._scan_meta_regions(
            None, [(0x1000, 0x1000)], deadline=time.monotonic() - 1.0)
        self.assertEqual(expired, [])

    def test_scan_meta_regions_returns_hit_regions(self):
        with mock.patch.object(scanner, "_iter_chunks",
                               lambda handle, addr, size: iter(
                                   [(addr, b'"nickname":"x"')])), \
             mock.patch.object(scanner, "_collect_meta",
                               lambda txt, id_meta: True):
            hot = scanner._scan_meta_regions(
                None, [(0x1000, 0x1000)], deadline=time.monotonic() + 10.0)
        self.assertEqual(hot, [(0x1000, 0x1000)])

    def test_scan_meta_regions_detects_escaped_utf8_json(self):
        """UTF-8 编码、整体转义一层的 JSON 也要能被发现并解码出元数据。"""
        payload = _js_escape(
            _feed_obj(FID1, "转义UTF8作者", "转义UTF8标题", [MID1])).encode("utf-8")
        self.assertIn(b'\\"nickname\\"', payload)
        with mock.patch.object(scanner, "_iter_chunks",
                               lambda handle, addr, size: iter(
                                   [(addr, payload)])):
            hot = scanner._scan_meta_regions(None, [(0x1000, len(payload))])
        self.assertEqual(hot, [(0x1000, len(payload))])
        self.assertEqual(IDX.lookup(FID1), ("转义UTF8作者", "转义UTF8标题", "json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
