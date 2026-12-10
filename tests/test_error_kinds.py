#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.7 T3：失败分类（errors）+ GUI/Store 侧展示与持久化测试。

覆盖：
  * errors.classify 对各种底层异常的分类与中文提示
  * payload_of 字段完整性
  * GUI 对旧字符串 / 新 dict 两种 error payload 的兼容解析
  * 状态列「失败·地址过期」与「失败」筛选
  * Store 的 error / error_kind 读写与旧库自动迁移
  * MediaItem 的 error_kind 字段只能追加在末尾
"""
import dataclasses
import shutil
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import errors as E
from wechat_dl import gui
from wechat_dl.scanner import MediaItem
from wechat_dl.store import Store

MEDIA_ID = "a" * 32


def _item(status: str = "待下载", error: str = "",
          error_kind: str = "") -> MediaItem:
    return MediaItem(
        media_id=MEDIA_ID,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + MEDIA_ID,
        decode_key="42",
        title="标题",
        author="作者",
        duration=10,
        status=status,
        error=error,
        error_kind=error_kind,
    )


class ClassifyTest(unittest.TestCase):
    """底层异常 -> DownloadError(kind) 映射（与 T3 计划表一致）。"""

    def test_http_4xx_is_expired(self):
        exc = urllib.error.HTTPError("https://finder.video.qq.com/x", 403,
                                     "Forbidden", None, None)
        err = E.classify(exc)
        self.assertEqual(err.kind, E.KIND_EXPIRED)
        self.assertIn("403", err.message)
        self.assertEqual(E.label_of(err.kind), "地址过期")
        self.assertTrue(E.hint_of(err.kind))

    def test_http_5xx_is_network(self):
        exc = urllib.error.HTTPError("https://finder.video.qq.com/x", 503,
                                     "Service Unavailable", None, None)
        err = E.classify(exc)
        self.assertEqual(err.kind, E.KIND_NETWORK)
        self.assertIn("503", err.message)

    def test_http_408_and_429_are_network_not_expired(self):
        for code in (408, 429):
            with self.subTest(code=code):
                exc = urllib.error.HTTPError("https://x/y", code, "slow", None, None)
                self.assertEqual(E.classify(exc).kind, E.KIND_NETWORK)

    def test_urlerror_is_network(self):
        exc = urllib.error.URLError("connection reset")
        self.assertEqual(E.classify(exc).kind, E.KIND_NETWORK)

    def test_permission_error(self):
        exc = PermissionError(13, "拒绝访问", "C:/out/a.mp4")
        err = E.classify(exc)
        self.assertEqual(err.kind, E.KIND_PERMISSION)
        self.assertEqual(E.label_of(err.kind), "权限不足")
        self.assertIn("a.mp4", err.message)

    def test_disk_full(self):
        err = E.classify(OSError(28, "No space left on device"))
        self.assertEqual(err.kind, E.KIND_DISK)
        self.assertEqual(E.label_of(err.kind), "磁盘空间不足")

    def test_expired_url_error_compat(self):
        err = E.classify(E.ExpiredUrlError("HTTP 404"))
        self.assertEqual(err.kind, E.KIND_EXPIRED)

    def test_download_error_passthrough_and_unknown_kind(self):
        original = E.DownloadError(E.KIND_VERIFY, "解密校验失败")
        self.assertIs(E.classify(original), original)

        bogus = E.DownloadError("not-a-kind", "坏消息")
        self.assertEqual(bogus.kind, E.KIND_UNKNOWN)
        self.assertEqual(bogus.message, "坏消息")
        self.assertEqual(bogus.hint, E.HINTS[E.KIND_UNKNOWN])

    def test_unknown_exception_falls_back(self):
        err = E.classify(ValueError("boom"))
        self.assertEqual(err.kind, E.KIND_UNKNOWN)
        self.assertIn("ValueError", err.message)

    def test_payload_of_shape(self):
        err = E.DownloadError(E.KIND_EXPIRED, "HTTP 403")
        payload = E.payload_of(err)
        self.assertEqual(set(payload), {"kind", "message", "hint", "label"})
        self.assertEqual(payload["kind"], E.KIND_EXPIRED)
        self.assertEqual(payload["label"], "地址过期")
        self.assertTrue(payload["hint"])


class GuiErrorPayloadTest(unittest.TestCase):
    """GUI 下载 error 事件 payload 兼容与状态列/筛选文案。"""

    def test_dict_payload_new_format(self):
        parts = gui._error_payload_parts(
            {"kind": "expired", "message": "HTTP 403",
             "hint": "重新播放", "label": "地址过期"})
        self.assertEqual(parts, ("expired", "HTTP 403", "重新播放", "地址过期"))

    def test_dict_payload_missing_label_uses_errors_table(self):
        parts = gui._error_payload_parts({"kind": "network", "message": "超时"})
        self.assertEqual(parts[0], "network")
        self.assertEqual(parts[2], E.HINTS["network"])
        self.assertEqual(parts[3], "网络异常")

    def test_legacy_str_payload(self):
        parts = gui._error_payload_parts("下载失败 [0-1]: timeout")
        self.assertEqual(parts[0], "")
        self.assertEqual(parts[1], "下载失败 [0-1]: timeout")
        self.assertEqual(parts[2], "")
        self.assertEqual(parts[3], "")

    def test_none_payload(self):
        self.assertEqual(gui._error_payload_parts(None), ("", "", "", ""))

    def test_failure_status_text(self):
        self.assertEqual(gui._failure_status_text("expired"), "失败·地址过期")
        self.assertEqual(gui._failure_status_text("disk"), "失败·磁盘空间不足")
        self.assertEqual(gui._failure_status_text(""), "失败")
        self.assertEqual(gui._failure_status_text("unknown"), "失败·未知错误")

    def test_failed_filter_matches_all_failures(self):
        self.assertTrue(gui._match_filter("失败", "失败"))
        self.assertTrue(gui._match_filter("失败·地址过期", "失败"))
        self.assertFalse(gui._match_filter("已完成", "失败"))
        self.assertFalse(gui._match_filter("待下载", "失败"))

    def test_status_column_shows_kind_label(self):
        app = object.__new__(gui.VideoApp)
        app._progress = {}
        item = _item(status="失败", error="HTTP 403", error_kind="expired")
        self.assertEqual(gui.VideoApp._status_column(app, item), "失败·地址过期")

        plain = _item(status="失败", error="旧版字符串错误", error_kind="")
        self.assertEqual(gui.VideoApp._status_column(app, plain), "失败")

    def test_detail_error_text_contains_message_and_hint(self):
        app = object.__new__(gui.VideoApp)
        item = _item(status="失败", error="HTTP 403（地址可能已过期）",
                     error_kind="expired")
        text = gui.VideoApp._detail_error_text(app, item)
        self.assertIn("HTTP 403", text)
        self.assertIn("地址过期", text)
        self.assertIn("\n", text)                # message 与 hint 分两行
        self.assertIn("微信里重新播放", text)     # errors.HINTS[expired]


class StoreErrorKindTest(unittest.TestCase):
    """items 表 error / error_kind 读写与旧库自动补列。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wechat_dl_errdb_")
        self.db_path = Path(self.tmpdir) / "data" / "index.db"

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_new_db_has_error_kind_column(self):
        store = Store(self.db_path)
        try:
            cols = [r[1] for r in store.conn.execute("PRAGMA table_info(items)")]
            self.assertIn("error", cols)
            self.assertIn("error_kind", cols)
        finally:
            store.close()

    def test_error_and_error_kind_roundtrip(self):
        store = Store(self.db_path)
        try:
            item = _item(status="失败", error="HTTP 403", error_kind="expired")
            self.assertTrue(store.add(item))
            got = store.get(MEDIA_ID)
            self.assertIsNotNone(got)
            self.assertEqual(got.status, "失败")
            self.assertEqual(got.error, "HTTP 403")
            self.assertEqual(got.error_kind, "expired")

            store.update(MEDIA_ID, status="已完成", error="", error_kind="")
            again = store.get(MEDIA_ID)
            self.assertEqual(again.error, "")
            self.assertEqual(again.error_kind, "")
        finally:
            store.close()

    def test_old_database_is_migrated(self):
        """模拟 v2.6 旧库（没有 error_kind 列）：打开后自动补列且旧数据可读。"""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript("""
        CREATE TABLE items(
            media_id   TEXT PRIMARY KEY,
            url        TEXT NOT NULL,
            decode_key TEXT NOT NULL,
            title      TEXT,
            author     TEXT,
            duration   INTEGER DEFAULT 0,
            size       INTEGER DEFAULT 0,
            status     TEXT,
            path       TEXT,
            discovered REAL,
            cover_url  TEXT,
            feed_id    TEXT,
            error      TEXT
        );
        """)
        conn.execute(
            "INSERT INTO items(media_id,url,decode_key,title,author,status,error) "
            "VALUES(?,?,?,?,?,?,?)",
            (MEDIA_ID, "https://x/y", "42", "旧标题", "旧作者", "失败", "旧错误"))
        conn.commit()
        conn.close()

        store = Store(self.db_path)
        try:
            got = store.get(MEDIA_ID)
            self.assertIsNotNone(got)
            self.assertEqual(got.error, "旧错误")
            self.assertEqual(got.error_kind, "", "旧记录 error_kind 应为空串而非 None")
            # 迁移后可正常写入新字段与新增记录
            store.update(MEDIA_ID, error_kind="network")
            self.assertEqual(store.get(MEDIA_ID).error_kind, "network")
            other = _item(status="失败", error_kind="disk")
            other.media_id = "b" * 32
            other.url = "https://finder.video.qq.com/251/20302/stodownload?m=" + "b" * 32
            self.assertTrue(store.add(other))
        finally:
            store.close()


class MediaItemFieldTest(unittest.TestCase):
    def test_error_kind_appended_at_end(self):
        item = _item()
        self.assertEqual(item.error, "")
        self.assertEqual(item.error_kind, "")
        self.assertEqual(item.title_source, "")
        names = [f.name for f in dataclasses.fields(MediaItem)]
        # v2.8：末尾新增 title_source，只追加不插入（前 11 个字段顺序不可变）
        self.assertEqual(names[-3:], ["error", "error_kind", "title_source"])
        self.assertEqual(names[:11], [
            "media_id", "url", "decode_key", "title", "author", "duration",
            "size", "status", "path", "discovered", "cover_url",
        ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
