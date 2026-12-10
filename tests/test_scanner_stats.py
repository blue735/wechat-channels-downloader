#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9.0 M1：scanner 数据形状指标（health.ScanStats 字段来源）测试。

全部离线：合成 flow 日志 / feed JSON / 假内存区域驱动 scanner 的统计埋点，
不读微信进程、不联网、不下载。覆盖：

  * _collect_flow 从遥测日志提取 bundle 版本（去重、多版本），配对逻辑不回归；
  * _scan_regions 的 keys_seen / json_items 计数（UTF-16 + UTF-8 两种编码），
    stats=None 时行为与旧版一致；
  * _collect_meta 的 nick_seen 计数（普通 JSON + 转义一层 JSON，同一循环累加）；
  * _scan_once_impl + last_scan_stats 的 13 个字段、类型、全量/增量标记；
  * last_scan_stats 返回浅拷贝；winver 缺失时 wx_version 为空不抛；
  * 扫描失败时保留上一次指标并附加 error（scan_once 仍照常上抛异常）。
"""
import contextlib
import json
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

MID1 = "0123456789abcdef0123456789abcdef"
MID2 = "fedcba9876543210fedcba9876543210"
MID3 = "11112222333344445555666677778888"
FID1 = "1500000000000000001"
FID2 = "1500000000000000002"
ENC = "ENC0123456789ABCDEF"          # encfilekey 至少 16 位
FLOW_KEY = "1833018893"
URL_MASK = ("https://wxapp.tc.qq.com/251/20302/stodownload"
            "?encfilekey=" + ENC)
URL_FULL = URL_MASK + "&token=TOKEN123&basedata=BASE64&m=" + MID1


# ---------------------------------------------------------------------------
# 合成数据
# ---------------------------------------------------------------------------
def _stream_url(media_id: str) -> str:
    return URL_MASK + "&idx=1&m=" + media_id


def _utf16_json(media_id: str, key: str, title: str = "",
                author: str = "") -> bytes:
    """合成内存里的 UTF-16LE 视频 JSON（url / decodeKey / description / nickname）。"""
    fields: dict = {"url": _stream_url(media_id), "decodeKey": key}
    if title:
        fields["description"] = title
    if author:
        fields["nickname"] = author
    return json.dumps(fields, ensure_ascii=False).encode("utf-16-le")


def _ascii_json(media_id: str, key: str, title: str = "",
                author: str = "") -> bytes:
    """合成 Chromium 网络缓存里的 UTF-8 视频 JSON。"""
    fields: dict = {"url": _stream_url(media_id), "decodeKey": key}
    if title:
        fields["description"] = title
    if author:
        fields["nickname"] = author
    return json.dumps(fields, ensure_ascii=False).encode("utf-8")


def _feed_obj(fid: str, nick: str, title: str, media_id: str) -> str:
    """合成 feed 缓存对象：id / nickname / description / media[url]。"""
    return ('{"id":"%s","nickname":"%s","object_desc":{"description":"%s"},'
            '"media":[{"url":"%s"}]}' % (fid, nick, title, _stream_url(media_id)))


def _flow_line(version: bytes = b"v1.2.61", ts: int | None = None) -> bytes:
    """合成遥测日志行：<id>,<url>,<decodeKey>,<spec>,[v1.2.61][Flow][timestamp:...]"""
    ts = int(time.time()) if ts is None else ts
    return (FID1.encode("ascii") + b"," + URL_MASK.encode("ascii") + b","
            + FLOW_KEY.encode("ascii") + b",spec," + b"[" + version + b"]"
            + b"[Flow][timestamp:%d]" % ts)


def _run_collect_flow(data: bytes, stats: dict | None = None):
    """按 _scan_regions 的方式遍历所有 NEEDLE_FLOW 命中，返回各字典。"""
    flow_keys: dict = {}
    full_urls: dict = {}
    flow_feed: dict = {}
    flow_ts: dict = {}
    p = data.find(scanner.NEEDLE_FLOW)
    while p >= 0:
        scanner._collect_flow(data, p, flow_keys, full_urls, flow_feed,
                              flow_ts, stats)
        p = data.find(scanner.NEEDLE_FLOW, p + len(scanner.NEEDLE_FLOW))
    return flow_keys, full_urls, flow_feed


def _scan_blob() -> bytes:
    """一段模拟进程内存：UTF-16 直读条目 + 遥测日志 + 完整地址。"""
    utf16 = _utf16_json(MID1, "1833018893", "直读标题", "直读作者")
    flow = _flow_line(b"v1.2.61")
    full = b"  " + URL_FULL.encode("ascii") + b"  "
    return utf16 + b"\x00\x00" + flow + b"\x00\x00" + full


@contextlib.contextmanager
def _scan_patches(blob: bytes, pids=None, fake_wx: bool = True):
    """把 _scan_once_impl 的内存/进程读取全部替换成离线假数据。"""
    pids = ([(111, "Weixin.exe"), (222, "WeChatAppEx.exe"),
             (333, "notepad.exe")] if pids is None else pids)

    def _fake_all_regions(handle, max_bytes=None):
        return iter([(0x1000, len(blob))])

    def _fake_quick_regions(handle, pid):
        return [], {}

    def _fake_iter_chunks(handle, addr, size):
        return iter([(addr, blob)])

    patches = [
        mock.patch.object(scanner, "list_wechat_pids", lambda: list(pids)),
        mock.patch.object(scanner, "k32", mock.MagicMock()),
        mock.patch.object(
            scanner, "current_rules",
            lambda: (scanner._DEFAULT_PATS, scanner.WIN_BYTES,
                     scanner.DEFAULT_HOSTS)),
        mock.patch.object(scanner, "_all_regions", _fake_all_regions),
        mock.patch.object(scanner, "_quick_regions", _fake_quick_regions),
        mock.patch.object(scanner, "_iter_chunks", _fake_iter_chunks),
    ]
    wx_mock = None
    if fake_wx:
        wx_mock = mock.MagicMock(return_value="1.2.3.4")
        patches.append(mock.patch.object(scanner, "_cached_wx_version_safe",
                                         wx_mock))
    for patch in patches:
        patch.start()
    try:
        yield wx_mock
    finally:
        for patch in reversed(patches):
            patch.stop()


class _ScannerStateCase(unittest.TestCase):
    """保存/恢复 scanner 的模块级状态，避免污染其它测试。"""

    def setUp(self):
        self._saved = (
            dict(scanner._HOT),
            dict(scanner._KNOWN),
            dict(scanner._META_HOT),
            set(scanner._BIG_DONE),
            scanner._last_full_ts,
            dict(scanner._LAST_STATS),
            list(scanner._LAST_RESULT),
        )
        scanner._HOT.clear()
        scanner._KNOWN.clear()
        scanner._META_HOT.clear()
        scanner._BIG_DONE.clear()
        scanner._last_full_ts = 0.0
        scanner._store_last_stats({})
        IDX.clear()

    def tearDown(self):
        scanner._HOT.clear()
        scanner._HOT.update(self._saved[0])
        scanner._KNOWN.clear()
        scanner._KNOWN.update(self._saved[1])
        scanner._META_HOT.clear()
        scanner._META_HOT.update(self._saved[2])
        scanner._BIG_DONE.clear()
        scanner._BIG_DONE.update(self._saved[3])
        scanner._last_full_ts = self._saved[4]
        scanner._store_last_stats(self._saved[5])
        scanner._LAST_RESULT = self._saved[6]
        IDX.clear()


# ---------------------------------------------------------------------------
# 1) _collect_flow：bundle 版本标签（去重 / 多版本），配对逻辑不回归
# ---------------------------------------------------------------------------
class CollectFlowStatsTest(_ScannerStateCase):
    def test_bundle_versions_collected_and_deduped(self):
        data = (_flow_line(b"v1.2.61") + b"\x00\x00"
                + _flow_line(b"v1.2.61") + b"\x00\x00"
                + _flow_line(b"v1.2.62"))
        stats: dict = {}

        flow_keys, _full_urls, flow_feed = _run_collect_flow(data, stats)

        self.assertEqual(stats.get("bundle_versions"), {"v1.2.61", "v1.2.62"})
        self.assertEqual(flow_keys.get(ENC), FLOW_KEY)      # 原有配对不变
        self.assertEqual(flow_feed.get(ENC), FID1)          # 原有 feed 关联不变

    def test_collect_flow_without_stats_is_backward_compatible(self):
        data = _flow_line(b"v1.2.61")
        stats: dict = {}
        with_stats = _run_collect_flow(data, stats)
        plain = _run_collect_flow(data, None)               # 旧调用方式
        self.assertEqual(plain, with_stats)
        self.assertEqual(stats.get("bundle_versions"), {"v1.2.61"})

    def test_full_url_and_version_in_same_scan(self):
        data = (b" " + URL_FULL.encode("ascii") + b"  "
                + _flow_line(b"v1.9.3"))
        stats: dict = {}
        flow_keys, full_urls, _flow_feed = _run_collect_flow(data, stats)
        self.assertEqual(full_urls.get(ENC), URL_FULL)      # 完整地址逻辑不变
        self.assertEqual(flow_keys.get(ENC), FLOW_KEY)      # 掩码日志 key 不变
        self.assertEqual(stats.get("bundle_versions"), {"v1.9.3"})


# ---------------------------------------------------------------------------
# 2) _scan_regions：keys_seen / json_items 在现有命中循环里累加
# ---------------------------------------------------------------------------
class ScanRegionsStatsTest(_ScannerStateCase):
    def _scan(self, data: bytes, stats):
        found: dict = {}
        with mock.patch.object(scanner, "_iter_chunks",
                               lambda handle, addr, size: iter([(addr, data)])):
            hot = scanner._scan_regions(
                None, [(0x1000, len(data))], scanner._DEFAULT_PATS,
                scanner.WIN_BYTES, scanner.DEFAULT_HOSTS,
                found, {}, {}, {}, None, None, None, stats)
        return hot, found

    def test_counts_utf16_and_ascii_needles(self):
        data = (_utf16_json(MID1, "1833018893", "标题甲", "作者甲")
                + b"\x00\x00"
                + _utf16_json(MID2, "42", "标题乙", "作者乙")
                + b"\x00\x00"
                + _ascii_json(MID3, "999", "ASCII标题", "ASCII作者"))
        stats = {"keys_seen": 0, "json_items": 0}

        hot, found = self._scan(data, stats)

        # 2 个 UTF-16 decodeKey + 1 个 UTF-8 "decodeKey"
        self.assertEqual(stats["keys_seen"], 3)
        # 三个命中点都解析出了条目
        self.assertEqual(stats["json_items"], 3)
        self.assertEqual(len(found), 3)
        self.assertEqual(hot, [(0x1000, len(data))])

    def test_stats_none_keeps_old_behavior(self):
        data = _utf16_json(MID1, "1833018893", "标题甲", "作者甲")
        hot, found = self._scan(data, None)
        self.assertEqual(hot, [(0x1000, len(data))])
        self.assertEqual(len(found), 1)
        # 不传 stats 时绝不创建/修改任何统计对象
        self.assertEqual(scanner.last_scan_stats(), {})


# ---------------------------------------------------------------------------
# 3) _collect_meta：nick_seen 在同一 finditer 循环里累加
# ---------------------------------------------------------------------------
class CollectMetaStatsTest(_ScannerStateCase):
    def test_nick_seen_counts_plain_json(self):
        txt = (_feed_obj(FID1, "作者甲", "标题甲", MID1) + "\n"
               + _feed_obj(FID2, "作者乙", "标题乙", MID2))
        stats: dict = {}
        self.assertTrue(scanner._collect_meta(txt, None, stats))
        self.assertEqual(stats.get("nick_seen"), 2)
        self.assertEqual(IDX.by_feed[FID1], ("作者甲", "标题甲"))   # 原行为不变

    def test_nick_seen_counts_escaped_json(self):
        # 转义一层的 JSON（内存里常见的 JS 字符串常量）也要能计数
        txt = (_feed_obj(FID1, "转义作者", "转义标题", MID1)
               .replace("\\", "\\\\").replace('"', '\\"'))
        stats: dict = {}
        self.assertTrue(scanner._collect_meta(txt, None, stats))
        self.assertEqual(stats.get("nick_seen"), 1)
        self.assertEqual(IDX.by_feed[FID1], ("转义作者", "转义标题"))

    def test_collect_meta_without_stats_is_backward_compatible(self):
        txt = _feed_obj(FID1, "作者甲", "标题甲", MID1)
        self.assertTrue(scanner._collect_meta(txt, None))
        self.assertEqual(IDX.by_feed[FID1], ("作者甲", "标题甲"))


# ---------------------------------------------------------------------------
# 4) _scan_once_impl + last_scan_stats：字段齐全、类型正确、全量/增量标记
# ---------------------------------------------------------------------------
class ScanOnceStatsTest(_ScannerStateCase):
    def test_impl_populates_all_stats_fields(self):
        with _scan_patches(_scan_blob()) as wx_mock:
            items = scanner._scan_once_impl(force_full=True)

        self.assertTrue(items)
        stats = scanner.last_scan_stats()

        # 13 个字段齐全（成功路径不带 error）
        self.assertEqual(set(stats), set(scanner._STATS_FIELDS))
        # 类型
        for key in ("ts", "elapsed"):
            self.assertIsInstance(stats[key], float)
        for key in ("processes", "keys_seen", "urls_full", "paired",
                    "json_items", "native_total", "titled_native",
                    "nick_seen"):
            self.assertIsInstance(stats[key], int)
        self.assertIsInstance(stats["bundle_versions"], list)
        self.assertIsInstance(stats["wx_version"], str)
        self.assertIsInstance(stats["full"], bool)

        # 数值：3 个进程里 2 个是微信进程，各扫一遍同一块内存
        self.assertEqual(stats["processes"], 2)
        self.assertEqual(stats["keys_seen"], 2)        # 2 进程 × 1 个 UTF-16 key
        self.assertEqual(stats["json_items"], 2)       # 2 进程 × 1 个直读条目
        self.assertEqual(stats["urls_full"], 1)        # encfilekey 去重后 1 条完整地址
        self.assertEqual(stats["paired"], 1)           # key 与完整地址配对成功
        self.assertEqual(stats["native_total"], 1)
        self.assertEqual(stats["titled_native"], 1)    # 直读路径反向登记了标题
        self.assertEqual(stats["nick_seen"], 2)        # 2 进程 × 1 个 nickname
        self.assertEqual(stats["bundle_versions"], ["v1.2.61"])
        self.assertEqual(stats["wx_version"], "1.2.3.4")
        self.assertIs(stats["full"], True)
        self.assertGreater(stats["ts"], 0.0)
        self.assertGreaterEqual(stats["elapsed"], 0.0)
        self.assertLess(stats["elapsed"], 5.0)
        self.assertEqual(wx_mock.call_count, 1)

    def test_full_and_incremental_flags(self):
        with _scan_patches(_scan_blob()):
            scanner._scan_once_impl(force_full=True)
        first = scanner.last_scan_stats()
        self.assertIs(first["full"], True)

        # 紧接着再来一次：热区已建立且在 300 秒全量窗口内 → 增量扫描
        with _scan_patches(_scan_blob()):
            scanner._scan_once_impl(force_full=False)
        second = scanner.last_scan_stats()

        self.assertIs(second["full"], False)
        self.assertEqual(second["processes"], 2)
        self.assertEqual(second["keys_seen"], 0)       # 假 _quick_regions 没给区域
        self.assertGreaterEqual(second["ts"], first["ts"])

    def test_scan_without_wechat_processes(self):
        with _scan_patches(_scan_blob(), pids=[(333, "notepad.exe")]):
            items = scanner._scan_once_impl(force_full=True)
        self.assertEqual(items, [])
        stats = scanner.last_scan_stats()
        self.assertEqual(stats["processes"], 0)
        self.assertEqual(stats["keys_seen"], 0)
        self.assertEqual(stats["json_items"], 0)
        self.assertEqual(stats["urls_full"], 0)
        self.assertEqual(stats["paired"], 0)
        self.assertEqual(stats["bundle_versions"], [])
        self.assertIs(stats["full"], True)


# ---------------------------------------------------------------------------
# 5) last_scan_stats：浅拷贝 / winver 缺失降级 / 失败保留上一次 + error
# ---------------------------------------------------------------------------
class LastScanStatsContractTest(_ScannerStateCase):
    def test_returns_independent_shallow_copy(self):
        with _scan_patches(_scan_blob()):
            scanner._scan_once_impl(force_full=True)
        first = scanner.last_scan_stats()
        first["keys_seen"] = 12345
        first["processes"] = -1
        first["bundle_versions"].append("v9.9.9")

        second = scanner.last_scan_stats()
        self.assertIsNot(first, second)
        self.assertIsNot(first["bundle_versions"], second["bundle_versions"])
        self.assertEqual(second["keys_seen"], 2)
        self.assertEqual(second["processes"], 2)
        self.assertEqual(second["bundle_versions"], ["v1.2.61"])

    def test_wx_version_empty_when_winver_missing(self):
        # 模拟 .winver 模块不存在：import 必须抛 ImportError（被内部吞掉）
        with mock.patch.dict(sys.modules, {"wechat_dl.winver": None}):
            self.assertEqual(scanner._cached_wx_version_safe(), "")
            with _scan_patches(_scan_blob(), fake_wx=False):
                scanner._scan_once_impl(force_full=True)
        self.assertEqual(scanner.last_scan_stats()["wx_version"], "")

    def test_scan_once_failure_keeps_previous_and_marks_error(self):
        with _scan_patches(_scan_blob()):
            scanner._scan_once_impl(force_full=True)
        good = scanner.last_scan_stats()

        with mock.patch.object(scanner, "_scan_once_impl",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                scanner.scan_once(force_full=True)

        stats = scanner.last_scan_stats()
        self.assertIn("error", stats)
        self.assertIn("boom", stats["error"])
        for key in ("keys_seen", "urls_full", "paired", "native_total",
                    "bundle_versions", "full"):
            self.assertEqual(stats[key], good[key])

    def test_scan_once_success_updates_stats(self):
        with _scan_patches(_scan_blob()):
            items = scanner.scan_once(force_full=True)
        self.assertTrue(items)
        stats = scanner.last_scan_stats()
        self.assertEqual(stats["keys_seen"], 2)
        self.assertNotIn("error", stats)


if __name__ == "__main__":
    unittest.main(verbosity=2)
