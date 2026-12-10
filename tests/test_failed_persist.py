#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.10.0 W4：失败项跨重启保留。

覆盖两层：
1. ``store.purge_unfinished(keep_failed=True, max_failed=200, max_age_days=14)``：
   只删瞬态状态；失败项按「最近 200 条 / 14 天」保留，返回 ``(瞬态数, 失败数)``；
   失败原因/分类原样保留；``keep_failed=False`` 时失败项也清掉；兼容旧调用。
2. ``gui._load_history()``：用新返回值分别记日志；失败项保持「失败 + 原因」，
   重建列表后可见，并能被「重试失败项」重新入队。

全部使用 tempfile 临时目录，不写项目 data/；Tk 不可用时 GUI 用例自动 skip。
"""
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import gui  # noqa: E402
from wechat_dl.scanner import MediaItem  # noqa: E402
from wechat_dl.store import Store  # noqa: E402

DAY = 86400.0


def _item(media_id: str, status: str = "待下载",
          discovered: float | None = None, error: str = "",
          error_kind: str = "") -> MediaItem:
    return MediaItem(
        media_id=media_id,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + media_id,
        decode_key="42",
        title="标题-" + media_id[:4],
        author="作者",
        duration=10,
        status=status,
        discovered=time.time() if discovered is None else discovered,
        error=error,
        error_kind=error_kind,
    )


def _mid(char: str) -> str:
    return char * 32


# ---------------------------------------------------------------------------
# 1. Store.purge_unfinished
# ---------------------------------------------------------------------------

class PurgeUnfinishedTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="failed_persist_")
        self.store = Store(Path(self.tmpdir) / "data" / "index.db")
        self.now = time.time()

    def tearDown(self):
        self.store.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add(self, media_id: str, status: str = "待下载",
             discovered: float | None = None, error: str = "",
             error_kind: str = "") -> None:
        self.store.add(_item(media_id, status=status,
                             discovered=discovered, error=error,
                             error_kind=error_kind))

    def test_transient_removed_failed_and_done_kept(self):
        self._add(_mid("1"), status="待下载", discovered=self.now - 10)
        self._add(_mid("2"), status="排队中", discovered=self.now - 10)
        self._add(_mid("3"), status="探测中", discovered=self.now - 10)
        self._add(_mid("4"), status="下载中", discovered=self.now - 10)
        self._add(_mid("5"), status="解密中", discovered=self.now - 10)
        self._add(_mid("f"), status="失败", discovered=self.now - 60,
                  error="HTTP 403", error_kind="expired")
        self._add(_mid("d"), status="已完成", discovered=self.now - 120)

        deleted_transient, deleted_failed = self.store.purge_unfinished()
        self.assertEqual((deleted_transient, deleted_failed), (5, 0),
                         "只应删除 5 条瞬态记录，失败项默认保留")
        remaining = {item.media_id: item for item in self.store.all()}
        self.assertEqual(set(remaining), {_mid("f"), _mid("d")})
        self.assertEqual(remaining[_mid("f")].status, "失败")
        self.assertEqual(remaining[_mid("f")].error, "HTTP 403",
                         "失败原因应跨重启保留")
        self.assertEqual(remaining[_mid("f")].error_kind, "expired")
        self.assertEqual(remaining[_mid("d")].status, "已完成")

    def test_failed_older_than_max_age_removed(self):
        self._add(_mid("a"), status="失败", discovered=self.now - 15 * DAY,
                  error="旧失败")
        self._add(_mid("b"), status="失败", discovered=self.now - 3 * DAY,
                  error="最近失败")
        deleted_transient, deleted_failed = self.store.purge_unfinished(
            max_age_days=14)
        self.assertEqual((deleted_transient, deleted_failed), (0, 1),
                         "超过 14 天的失败记录应清掉")
        self.assertEqual([item.media_id for item in self.store.all()],
                         [_mid("b")])

    def test_failed_over_limit_keeps_newest(self):
        media_ids = [_mid(str(i)) for i in range(5)]
        for index, media_id in enumerate(media_ids):
            self._add(media_id, status="失败",
                      discovered=self.now - (50 - index * 10))
        deleted_transient, deleted_failed = self.store.purge_unfinished(
            max_failed=3)
        self.assertEqual((deleted_transient, deleted_failed), (0, 2),
                         "超过 200 条上限时应删最旧的")
        remaining = {item.media_id for item in self.store.all()}
        self.assertEqual(remaining, set(media_ids[-3:]),
                         "应保留 discovered 最新的 3 条失败记录")

    def test_keep_failed_false_removes_all_failed(self):
        self._add(_mid("f"), status="失败", discovered=self.now - 60)
        self._add(_mid("1"), status="待下载", discovered=self.now - 60)
        deleted_transient, deleted_failed = self.store.purge_unfinished(
            keep_failed=False)
        self.assertEqual((deleted_transient, deleted_failed), (1, 1))
        self.assertEqual(self.store.all(), [])

    def test_other_statuses_untouched(self):
        self._add(_mid("x"), status="已过期", discovered=self.now - 60)
        deleted_transient, deleted_failed = self.store.purge_unfinished()
        self.assertEqual((deleted_transient, deleted_failed), (0, 0))
        self.assertEqual([item.media_id for item in self.store.all()],
                         [_mid("x")],
                         "瞬态/失败之外的状态不归 purge 管")

    def test_failed_with_null_discovered_treated_as_old(self):
        self._add(_mid("f"), status="失败", discovered=self.now - 60)
        self.store.conn.execute(
            "UPDATE items SET discovered=NULL WHERE media_id=?", (_mid("f"),))
        self.store.conn.commit()
        _transient, deleted_failed = self.store.purge_unfinished(max_age_days=1)
        self.assertEqual(deleted_failed, 1)

    def test_empty_store_returns_zero_tuple(self):
        self.assertEqual(self.store.purge_unfinished(), (0, 0))

    def test_old_call_without_args_is_compatible(self):
        self._add(_mid("1"), status="待下载")
        result = Store.purge_unfinished(self.store)   # 旧式无参调用
        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], 1)
        self.assertEqual(result[1], 0)

    def test_bad_limits_fall_back_safely(self):
        self._add(_mid("f"), status="失败", discovered=self.now - 60)
        deleted_transient, deleted_failed = self.store.purge_unfinished(
            max_failed="坏值", max_age_days="坏值")
        self.assertEqual((deleted_transient, deleted_failed), (0, 0))


# ---------------------------------------------------------------------------
# 2. GUI._load_history：失败项重建列表 + 分别记日志
# ---------------------------------------------------------------------------

def _make_root():
    try:
        import tkinter as tk
    except Exception as exc:  # noqa: BLE001
        return None, "Tk 不可用：%s: %s" % (type(exc).__name__, exc)
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        return None, "无法创建 Tk root：%s: %s" % (type(exc).__name__, exc)
    root.withdraw()
    return root, None


def _no_file_logger(self) -> None:
    self._file_logger = None
    self._redact = None


class LoadHistoryFailedItemsTest(unittest.TestCase):
    _GLOBAL_NAMES = ("DATA_DIR", "CONFIG_PATH", "DB_PATH", "DEFAULT_OUT_DIR",
                     "DEFAULT_CONFIG")

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="failed_gui_")
        self.data_dir = Path(self.tmpdir) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._saved_globals = {name: getattr(gui, name)
                               for name in self._GLOBAL_NAMES}
        gui.DATA_DIR = self.data_dir
        gui.CONFIG_PATH = self.data_dir / "config.json"
        gui.DB_PATH = self.data_dir / "index.db"
        gui.DEFAULT_OUT_DIR = Path(self.tmpdir) / "downloads"
        gui.DEFAULT_CONFIG = dict(self._saved_globals["DEFAULT_CONFIG"],
                                  out_dir=str(gui.DEFAULT_OUT_DIR))
        self._logger_patch = mock.patch.object(
            gui.VideoApp, "_init_file_logger", _no_file_logger)
        self._logger_patch.start()
        self.root, reason = _make_root()
        if reason is not None:
            self._cleanup()
            self.skipTest(reason)
        self.app = None

    def tearDown(self):
        try:
            if getattr(self, "app", None) is not None:
                try:
                    self.app._on_close()
                except Exception:  # noqa: BLE001
                    pass
            if getattr(self, "root", None) is not None:
                try:
                    self.root.destroy()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        try:
            self._logger_patch.stop()
        except Exception:  # noqa: BLE001
            pass
        for name, value in getattr(self, "_saved_globals", {}).items():
            setattr(gui, name, value)
        shutil.rmtree(getattr(self, "tmpdir", ""), ignore_errors=True)

    def _seed(self, specs: list[dict]) -> None:
        store = Store(gui.DB_PATH)
        try:
            for spec in specs:
                store.add(_item(**spec))
        finally:
            store.conn.close()

    def _new_app(self):
        self.app = gui.VideoApp(self.root)
        timer = getattr(self.app, "_update_auto_after_id", None)
        if timer:
            try:
                self.root.after_cancel(timer)
            except Exception:  # noqa: BLE001
                pass
            self.app._update_auto_after_id = None
        for _ in range(3):
            try:
                self.root.update()
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.01)
        return self.app

    def _log_text(self) -> str:
        return self.app.txt_log.get("1.0", "end")

    def test_failed_items_survive_restart_and_stay_retryable(self):
        now = time.time()
        failed_id, transient_id, done_id = _mid("f"), _mid("t"), _mid("d")
        self._seed([
            dict(media_id=failed_id, status="失败", discovered=now - 3600,
                 error="HTTP 403（地址可能已过期）", error_kind="expired"),
            dict(media_id=transient_id, status="下载中", discovered=now - 60),
            dict(media_id=done_id, status="已完成", discovered=now - 120),
        ])
        app = self._new_app()

        self.assertIn(failed_id, app.items)
        self.assertNotIn(transient_id, app.items, "瞬态记录应被清理")
        self.assertIn(done_id, app.items)
        failed = app.items[failed_id]
        self.assertEqual(failed.status, "失败", "失败项状态必须保持失败")
        self.assertEqual(failed.error, "HTTP 403（地址可能已过期）")
        self.assertEqual(failed.error_kind, "expired")
        self.assertTrue(app.tree.exists(failed_id), "失败项应显示在列表里")

        log = self._log_text()
        self.assertIn("已清理上次遗留的 1 条未完成记录", log)
        self.assertIn("其中失败记录 1 条已保留", log)
        # 数据库里的失败原因也要保留（下次启动仍能看到）
        stored = app.store.get(failed_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.status, "失败")
        self.assertEqual(stored.error, "HTTP 403（地址可能已过期）")
        # 详情卡片能展示上次失败原因
        detail = app._detail_error_text(failed)
        self.assertIn("上次失败", detail)
        self.assertIn("HTTP 403", detail)
        # 「重试失败项」把保留下来的失败项重新入队
        with mock.patch.object(app, "_submit_many") as submit_many:
            app._retry_failed()
        submit_many.assert_called_once()
        submitted = submit_many.call_args[0][0]
        self.assertIn(failed_id, submitted)

    def test_purge_tuple_logs_transient_and_failed_separately(self):
        self._seed([])
        with mock.patch.object(Store, "purge_unfinished",
                               return_value=(3, 2)):
            app = self._new_app()
        log = self._log_text()
        self.assertIn("已清理上次遗留的 3 条未完成记录", log)
        self.assertIn("已清理 2 条超过保留期限/数量上限的失败记录", log)
        self.assertIsNotNone(app)

    def test_old_int_purge_return_still_logs(self):
        self._seed([])
        with mock.patch.object(Store, "purge_unfinished", return_value=4):
            self._new_app()
        log = self._log_text()
        self.assertIn("已清理上次遗留的 4 条未完成记录", log)
        self.assertNotIn("超过保留期限", log)

    def test_old_failed_items_purged_on_start(self):
        now = time.time()
        old_id = _mid("o")
        self._seed([dict(media_id=old_id, status="失败",
                         discovered=now - 20 * DAY, error="很久以前失败")])
        app = self._new_app()
        self.assertNotIn(old_id, app.items)
        self.assertIn("已清理 1 条超过保留期限/数量上限的失败记录",
                      self._log_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
