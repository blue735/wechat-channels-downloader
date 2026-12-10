#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9.0 M0 测试：版本读取（wechat_dl/winver.py）。

约束：不依赖微信、不联网。真实 PE 版本读取只用系统自带
C:\\Windows\\System32\\notepad.exe；其余分支全部 mock，保证稳定。
覆盖点：
  * file_version 能读出 notepad 的版本（\\d+\\.\\d+），不存在路径/非法入参 → ""；
  * 异常一律不抛（缺失 DLL、坏路径、内部异常）；
  * cached_file_version 按 (path, mtime) 缓存，mtime 变了才重读；
  * weixin_exe_path 优先选 Weixin 进程；cached_wx_version 走缓存且异常降级 ""。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import winver

#: 系统自带 PE 文件（无版本资源会返回 ""，这里只要求拿到版本号）
NOTEPAD = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "notepad.exe"


class FileVersionTests(unittest.TestCase):
    def test_notepad_version_is_readable(self):
        version = winver.file_version(str(NOTEPAD))
        self.assertIsInstance(version, str)
        self.assertRegex(version, r"\d+\.\d+")

    def test_missing_or_invalid_path_returns_empty(self):
        self.assertEqual(
            winver.file_version(r"C:\definitely\not\here\none.exe"), "")
        self.assertEqual(winver.file_version(""), "")
        self.assertEqual(winver.file_version(None), "")
        self.assertEqual(winver.file_version(12345), "")
        self.assertEqual(winver.file_version(Path("no-such-file.exe")), "")

    def test_file_version_never_raises(self):
        # 任意非法入参都不抛异常；拿不到就返回 str（内容不强制为 ""）
        bad_inputs = [object(), b"", "\x00bad-path", str(NOTEPAD) + "\x00tail"]
        for bad in bad_inputs:
            try:
                result = winver.file_version(bad)
            except Exception as exc:  # noqa: BLE001
                self.fail("file_version(%r) 不应抛异常：%r" % (bad, exc))
            self.assertIsInstance(result, str)
        # DLL 缺失/加载失败时也必须返回 ""
        with mock.patch.object(winver, "_VERSION", None):
            self.assertEqual(winver.file_version(str(NOTEPAD)), "")


class CacheTests(unittest.TestCase):
    def setUp(self):
        winver.clear_cache()
        self.addCleanup(winver.clear_cache)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.exe = Path(self._tmp.name) / "Weixin.exe"
        self.exe.write_bytes(b"MZ-not-a-real-pe")

    def test_cached_file_version_hits_and_invalidates_on_mtime(self):
        calls: list[str] = []

        def fake_file_version(path):
            calls.append(path)
            return "1.2.3.4"

        with mock.patch.object(winver, "file_version",
                               side_effect=fake_file_version):
            first = winver.cached_file_version(str(self.exe))
            second = winver.cached_file_version(str(self.exe))
        self.assertEqual(first, "1.2.3.4")
        self.assertEqual(second, "1.2.3.4")
        self.assertEqual(len(calls), 1)   # 第二次命中缓存，没有重读

        # mtime 变化（微信升级）→ 缓存失效重读一次
        future = time.time() + 60.0
        os.utime(str(self.exe), (future, future))
        with mock.patch.object(winver, "file_version",
                               return_value="1.2.3.5") as mocked:
            changed = winver.cached_file_version(str(self.exe))
        self.assertEqual(changed, "1.2.3.5")
        self.assertEqual(mocked.call_count, 1)

    def test_cached_wx_version_uses_weixin_path(self):
        with mock.patch.object(winver, "weixin_exe_path",
                               return_value=r"C:\x\Weixin.exe"), \
                mock.patch.object(winver, "cached_file_version",
                                  return_value="4.2.1.11") as cached:
            self.assertEqual(winver.cached_wx_version(), "4.2.1.11")
            cached.assert_called_once_with(r"C:\x\Weixin.exe")
        with mock.patch.object(winver, "weixin_exe_path", return_value=""):
            self.assertEqual(winver.cached_wx_version(), "")

    def test_cached_wx_version_never_raises(self):
        with mock.patch.object(winver, "weixin_exe_path",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(winver.cached_wx_version(), "")
        winver.clear_cache()
        with mock.patch.object(winver, "file_version",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(winver.cached_file_version(str(self.exe)), "")


class WeixinPathTests(unittest.TestCase):
    def test_prefers_weixin_process(self):
        pairs = [(111, "WeChatAppEx.exe"), (222, "Weixin.exe"),
                 (333, "WeixinHelper.exe")]

        def fake_image_path(pid):
            return r"C:\weixin\%d.exe" % pid

        with mock.patch("wechat_dl.memory.list_wechat_pids",
                        return_value=pairs), \
                mock.patch.object(winver, "_pid_image_path",
                                  side_effect=fake_image_path) as mocked:
            self.assertEqual(winver.weixin_exe_path(), r"C:\weixin\222.exe")
            mocked.assert_called_once_with(222)   # 优先 "Weixin" 前缀的主进程

    def test_no_process_or_enumeration_error_returns_empty(self):
        with mock.patch("wechat_dl.memory.list_wechat_pids", return_value=[]):
            self.assertEqual(winver.weixin_exe_path(), "")
        with mock.patch("wechat_dl.memory.list_wechat_pids",
                        side_effect=OSError("enum failed")):
            self.assertEqual(winver.weixin_exe_path(), "")
        with mock.patch("wechat_dl.memory.list_wechat_pids",
                        return_value=[(1, "Weixin.exe")]), \
                mock.patch.object(winver, "_pid_image_path", return_value=""):
            self.assertEqual(winver.weixin_exe_path(), "")


if __name__ == "__main__":
    unittest.main()
