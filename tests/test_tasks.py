#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Downloader._unique_path 同名文件去重测试：依次产出 _2、_3 后缀。"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl.scanner import MediaItem
from wechat_dl.tasks import Downloader


class UniquePathTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wechat_dl_tasks_")
        self.out_dir = Path(self.tmpdir)
        self.downloader = Downloader(self.out_dir, workers=1,
                                     on_event=lambda *a: None)
        self.item = MediaItem(
            media_id="9" * 32,
            url="https://finder.video.qq.com/251/20302/stodownload?m=" + "9" * 32,
            decode_key="42",
            title="标题",
            author="作者",
            duration=5,
        )
        self.base = self.item.safe_name()  # 作者_标题_5s

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_first_path_uses_base_name_and_does_not_create_file(self):
        p = self.downloader._unique_path(self.item)
        self.assertEqual(p, self.out_dir / f"{self.base}.mp4")
        self.assertFalse(p.exists(), "_unique_path 只计算路径，不应创建文件")

    def test_existing_files_get_incrementing_suffix(self):
        p1 = self.out_dir / f"{self.base}.mp4"
        p1.write_bytes(b"first")

        p2 = self.downloader._unique_path(self.item)
        self.assertEqual(p2, self.out_dir / f"{self.base}_2.mp4")
        p2.write_bytes(b"second")

        p3 = self.downloader._unique_path(self.item)
        self.assertEqual(p3, self.out_dir / f"{self.base}_3.mp4")


if __name__ == "__main__":
    unittest.main(verbosity=2)
