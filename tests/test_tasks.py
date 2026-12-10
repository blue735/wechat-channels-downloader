#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载归档和同名文件处理测试。"""
import errno
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl.scanner import MediaItem
from wechat_dl import errors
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


class _CrossVolumeSource:
    drive = "other-volume"

    def __init__(self, path):
        self.path = path

    def __fspath__(self):
        return str(self.path)

    def replace(self, target):
        raise OSError(errno.EXDEV, "simulated cross-volume rename")

    def unlink(self, *, missing_ok=False):
        self.path.unlink(missing_ok=missing_ok)


class PlaceFileTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "download.part"
        self.source.write_bytes(b"complete download")
        self.dest = self.root / "output" / "video.mp4"
        self.downloader = Downloader(self.dest.parent)

    def test_interrupted_copy_preserves_existing_destination(self):
        self.dest.write_bytes(b"existing video")

        def interrupted_copy(source, target):
            target.write_bytes(b"incomplete")
            raise OSError(errno.EIO, "simulated write interruption")

        with (
            mock.patch.object(shutil, "copy2", side_effect=interrupted_copy),
            mock.patch("wechat_dl.tasks.time.sleep"),
            self.assertRaises(errors.DownloadError),
        ):
            self.downloader._place_file(_CrossVolumeSource(self.source), self.dest)

        self.assertEqual(self.dest.read_bytes(), b"existing video")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])
        self.assertEqual(self.source.read_bytes(), b"complete download")

    def test_cross_volume_copy_publishes_only_after_copy_finishes(self):
        copy_file = shutil.copy2

        def observe_copy(source, target):
            copy_file(source, target)
            self.assertFalse(self.dest.exists())

        with mock.patch.object(shutil, "copy2", side_effect=observe_copy):
            self.downloader._place_file(_CrossVolumeSource(self.source), self.dest)

        self.assertEqual(self.dest.read_bytes(), b"complete download")
        self.assertFalse(self.source.exists())
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])


if __name__ == "__main__":
    unittest.main(verbosity=2)
