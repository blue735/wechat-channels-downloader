#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Store（SQLite 索引）测试：add / update / all / get / delete / stats。

全部使用 tempfile 临时目录，每个用例独立建库、用完清理。
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl.scanner import MediaItem
from wechat_dl.store import Store


def _item(media_id: str, status: str = "待下载") -> MediaItem:
    return MediaItem(
        media_id=media_id,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + media_id,
        decode_key="42",
        title="标题-" + media_id[:4],
        author="作者",
        duration=10,
        status=status,
    )


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wechat_dl_store_")
        self.db_path = Path(self.tmpdir) / "data" / "index.db"
        self.store = Store(self.db_path)

    def tearDown(self):
        self.store.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_add_new_returns_true_and_duplicate_returns_false(self):
        item = _item("a" * 32)
        self.assertTrue(self.store.add(item), "首次 add 应返回 True")
        self.assertFalse(self.store.add(item), "重复 add 应返回 False")
        self.assertEqual(len(self.store.all()), 1, "重复记录不应产生多行")

    def test_update_then_get_reflects_changes(self):
        item = _item("b" * 32)
        self.store.add(item)
        self.store.update(item.media_id, status="已完成",
                          path="downloads/b.mp4", size=12345)

        got = self.store.get(item.media_id)
        self.assertIsNotNone(got)
        self.assertEqual(got.status, "已完成")
        self.assertEqual(got.path, "downloads/b.mp4")
        self.assertEqual(got.size, 12345)
        self.assertEqual(got.decode_key, "42")

    def test_all_get_delete(self):
        ids = ["c" * 32, "d" * 32, "e" * 32]
        for media_id in ids:
            self.store.add(_item(media_id))

        self.assertEqual(len(self.store.all()), 3)
        self.assertIsNone(self.store.get("f" * 32), "不存在的记录 get 应返回 None")

        self.store.delete(ids[0])
        self.assertIsNone(self.store.get(ids[0]), "delete 后 get 应返回 None")
        self.assertEqual(len(self.store.all()), 2)

    def test_stats_counts_by_status(self):
        self.store.add(_item("1" * 32, status="待下载"))
        self.store.add(_item("2" * 32, status="待下载"))
        self.store.add(_item("3" * 32, status="已完成"))
        self.store.add(_item("4" * 32, status="失败"))

        self.assertEqual(
            self.store.stats(),
            {"待下载": 2, "已完成": 1, "失败": 1},
        )

    def test_stats_empty_store(self):
        self.assertEqual(self.store.stats(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
