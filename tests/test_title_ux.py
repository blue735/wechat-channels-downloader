#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.8 W5/T2.6 单元测试：缺失标题 UX / 标题来源存储 / 标题缓存开关 / 诊断覆盖率。

覆盖三块：
1. store.items 新增 title_source 列（旧库自动迁移、读写往返、_SELECT 字段顺序）；
2. gui 标题展示助手（占位标题判定、60 秒切换、占位->真实替换、来源中文映射）；
3. gui 界面行为（隐藏窗口）：列表/详情占位文案、真实标题自动替换、
   右键「重新补全标题」、cache_titles 开关、退出保存标题缓存、诊断覆盖率兜底。

不依赖微信、不依赖网络；Tk 不可用时相关用例自动 skipTest。
"""
import dataclasses
import json
import queue
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import gui
from wechat_dl.metaindex import GLOBAL as META_INDEX
from wechat_dl.scanner import MediaItem
from wechat_dl.store import Store, _SELECT

MEDIA_A = "a" * 32
MEDIA_B = "b" * 32
MEDIA_C = "c" * 32
FEED_ID = "1500000000000001234"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _item(media_id: str = MEDIA_A, *, title: str = "真实标题",
          author: str = "作者", discovered: float | None = None,
          title_source: str = "", status: str = "待下载") -> MediaItem:
    return MediaItem(
        media_id=media_id,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + media_id,
        decode_key="42",
        title=title,
        author=author,
        duration=83,
        status=status,
        discovered=time.time() if discovered is None else discovered,
        title_source=title_source,
    )


def _placeholder_item(media_id: str = MEDIA_A, *,
                      ago: float = 0.0,
                      discovered: float | None = None) -> MediaItem:
    """scanner 无标题时的典型条目：占位标题 + 只有发现时间。"""
    if discovered is None:
        discovered = time.time() - ago
    return MediaItem(
        media_id=media_id,
        url="https://finder.video.qq.com/251/20302/stodownload?m=" + media_id,
        decode_key="42",
        title="视频号作品 12:00:00",
        author="",
        duration=0,
        discovered=discovered,
    )


def _make_root():
    """创建隐藏 Tk root；返回 (root, 失败原因)。"""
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
    """测试里不初始化文件日志，避免污染全局 logging / 写入真实 data/logs。"""
    self._file_logger = None
    self._redact = None


def _drop_meta(keys) -> None:
    """清理测试写进 metaindex.GLOBAL 的键（保持其它测试干净）。"""
    for key in keys:
        META_INDEX.by_feed.pop(key, None)
        META_INDEX.by_media.pop(key, None)
        META_INDEX._ts.pop(key, None)       # noqa: SLF001 - 测试清理
        META_INDEX._source.pop(key, None)   # noqa: SLF001


# ---------------------------------------------------------------------------
# 1. store：title_source 列
# ---------------------------------------------------------------------------

class StoreTitleSourceTest(unittest.TestCase):
    """items.title_source 的建表/迁移/读写。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wechat_title_store_")
        self.db_path = Path(self.tmpdir) / "data" / "index.db"

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _old_db(self, schema: str, columns: str, values: tuple) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(schema)
            conn.execute(f"INSERT INTO items({columns}) VALUES"
                         f"({','.join('?' * len(values))})", values)
            conn.commit()
        finally:
            conn.close()

    def test_new_database_has_title_source_column(self):
        store = Store(self.db_path)
        try:
            cols = [r[1] for r in store.conn.execute("PRAGMA table_info(items)")]
            self.assertIn("title_source", cols)
        finally:
            store.close()

    def test_old_v27_database_is_migrated(self):
        """v2.7 旧库（有 error_kind，没有 title_source）：自动补列，旧行可读。"""
        self._old_db(
            """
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
                error      TEXT,
                error_kind TEXT
            );
            """,
            "media_id,url,decode_key,title,author,status,feed_id,error,error_kind",
            (MEDIA_A, "https://x/y", "42", "旧标题", "旧作者", "失败",
             FEED_ID, "旧错误", "network"),
        )
        store = Store(self.db_path)
        try:
            cols = [r[1] for r in store.conn.execute("PRAGMA table_info(items)")]
            self.assertIn("title_source", cols)
            got = store.get(MEDIA_A)
            self.assertIsNotNone(got)
            self.assertEqual(got.title, "旧标题")
            self.assertEqual(got.error_kind, "network", "迁移不应影响旧列")
            self.assertEqual(got.title_source, "", "旧记录 title_source 应为空串而非 None")
            self.assertIsInstance(got.title_source, str)

            # 迁移后可写入新字段，也能新增带来源的记录
            store.update(MEDIA_A, title_source="json")
            self.assertEqual(store.get(MEDIA_A).title_source, "json")
            other = _item(MEDIA_B, title_source="media")
            self.assertTrue(store.add(other))
            self.assertEqual(store.get(MEDIA_B).title_source, "media")
        finally:
            store.close()

    def test_old_v26_database_is_migrated(self):
        """更老的 v2.6 库（连 feed_id/error 都没有）：打开后所有列都补齐。"""
        self._old_db(
            """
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
                cover_url  TEXT
            );
            """,
            "media_id,url,decode_key,title,author,status",
            (MEDIA_C, "https://x/y", "43", "很旧的标题", "旧作者", "已完成"),
        )
        store = Store(self.db_path)
        try:
            cols = [r[1] for r in store.conn.execute("PRAGMA table_info(items)")]
            for name in ("feed_id", "error", "error_kind", "title_source"):
                self.assertIn(name, cols)
            got = store.get(MEDIA_C)
            self.assertIsNotNone(got)
            self.assertEqual(got.title, "很旧的标题")
            self.assertEqual(got.title_source, "")
            self.assertIn(got.feed_id, ("", None), "更老的库补列后 feed_id 为 NULL")
            self.assertEqual(got.error, "")
        finally:
            store.close()

    def test_title_source_roundtrip_add_all_update(self):
        store = Store(self.db_path)
        try:
            self.assertTrue(store.add(_item(MEDIA_A, title="标题A", title_source="feed")))
            self.assertTrue(store.add(_item(MEDIA_B, title="标题B", title_source="cache")))
            self.assertFalse(store.add(_item(MEDIA_A, title_source="json")),
                             "重复 add 应返回 False 且不覆盖已有来源")

            got = store.get(MEDIA_A)
            self.assertEqual(got.title_source, "feed")
            by_id = {item.media_id: item for item in store.all()}
            self.assertEqual(by_id[MEDIA_B].title_source, "cache")

            store.update(MEDIA_A, title="新标题", title_source="proto")
            again = store.get(MEDIA_A)
            self.assertEqual(again.title, "新标题")
            self.assertEqual(again.title_source, "proto")
        finally:
            store.close()

    def test_select_column_order_matches_mediaitem_fields(self):
        """_SELECT 的列顺序必须与 MediaItem 位置字段一致（title_source 在最后）。"""
        raw = _SELECT.split("SELECT", 1)[1].split("FROM", 1)[0]
        names = [part.strip() for part in raw.replace("\n", " ").split(",")]
        names = [name for name in names if name]
        field_names = [f.name for f in dataclasses.fields(MediaItem)]
        self.assertEqual(names, field_names)
        self.assertEqual(names[-3:], ["error", "error_kind", "title_source"])


# ---------------------------------------------------------------------------
# 2. gui：标题展示助手（纯函数，不需要 Tk）
# ---------------------------------------------------------------------------

class TitleDisplayHelperTest(unittest.TestCase):
    def test_is_placeholder_title(self):
        for value in ("", None, "  ", "视频号作品 12:00:00", "视频号作品 9:09:09",
                      gui.TITLE_PENDING, gui.TITLE_NONE):
            self.assertTrue(gui._is_placeholder_title(value), repr(value))
        for value in ("真实标题", "视频号作品介绍", "我的视频"):
            self.assertFalse(gui._is_placeholder_title(value), repr(value))

    def test_title_display_pending_within_60s_and_none_after(self):
        now = 1_000_000.0
        recent = _placeholder_item(discovered=now - 10)
        self.assertEqual(gui._title_display(recent, now=now), gui.TITLE_PENDING)
        # 边界：正好 60 秒仍算「获取中」
        edge = _placeholder_item(discovered=now - gui.TITLE_PENDING_SEC)
        self.assertEqual(gui._title_display(edge, now=now), gui.TITLE_PENDING)
        old = _placeholder_item(discovered=now - gui.TITLE_PENDING_SEC - 1)
        self.assertEqual(gui._title_display(old, now=now), gui.TITLE_NONE)
        real = _item(title="真实标题", discovered=now - 9999)
        self.assertEqual(gui._title_display(real, now=now), "真实标题")
        unknown = _placeholder_item(discovered=0.0)
        self.assertEqual(gui._title_display(unknown, now=now), gui.TITLE_NONE)

    def test_should_replace_title_only_placeholder_to_real(self):
        # 三种占位都可以被真实标题替换
        for old in ("", "视频号作品 12:00:00", gui.TITLE_PENDING, gui.TITLE_NONE):
            self.assertTrue(gui._should_replace_title(old, "真实标题"), repr(old))
        # v2.8 对抗审查 A3 后：真实 -> 真实 允许"不更短的纠正"（错/截断标题可自愈）
        self.assertTrue(gui._should_replace_title("已有标题", "更长的真实标题"))
        self.assertTrue(gui._should_replace_title("WRONG_TITLE", "RIGHT_TITLE"))
        # 但不允许换成更短的标题（防抖动/截断回退）
        self.assertFalse(gui._should_replace_title("更长的真实标题", "短标题"))
        # 占位绝不覆盖真实
        self.assertFalse(gui._should_replace_title("已有标题", ""))
        self.assertFalse(gui._should_replace_title("已有标题", gui.TITLE_NONE))
        self.assertFalse(gui._should_replace_title("已有标题", "视频号作品 12:00:00"))
        self.assertFalse(gui._should_replace_title("", ""))

    def test_title_source_labels(self):
        expects = {
            "json": "JSON 数据",
            "media": "媒体地址",
            "feed": "feed 缓存",
            "cache": "本地缓存",
            "proto": "proto 原生",
            "FEED": "feed 缓存",
        }
        for key, label in expects.items():
            self.assertEqual(gui._title_source_label(key), label)
            self.assertEqual(gui._title_source_text(key), f"标题来源：{label}")
        for value in ("", None, "unknown", "???", 123):
            self.assertEqual(gui._title_source_label(value), "")
            self.assertEqual(gui._title_source_text(value), "")


# ---------------------------------------------------------------------------
# 3. gui：诊断覆盖率格式化（纯函数 + 后台 worker）
# ---------------------------------------------------------------------------

class CoverageFormatTest(unittest.TestCase):
    COVERAGE = {
        "total": 35,
        "titled": 18,
        "missing": 17,
        "rate": 51.4,
        "by_source": {"json": 10, "media": 5, "feed": 3, "unknown": 0},
        "index": {"feeds": 120, "media": 80},
    }

    def test_format_coverage_lines(self):
        text = "\n".join(gui._coverage_report_lines(self.COVERAGE))
        self.assertIn("标题覆盖率：51%（18/35）", text)
        self.assertIn("标题来源分布：", text)
        self.assertIn("JSON 数据 10", text)
        self.assertIn("媒体地址 5", text)
        self.assertIn("feed 缓存 3", text)
        self.assertNotIn("unknown", text)
        self.assertIn("标题索引：feeds 120 / media 80", text)

    def test_format_falls_back_to_index_when_coverage_missing(self):
        index = {"feeds": 7, "media": 4, "titled_feeds": 5, "titled_media": 3}
        text = "\n".join(gui._coverage_report_lines(None, index))
        self.assertIn("标题覆盖率：本次诊断未获取", text)
        self.assertIn("标题索引：feeds 7 / media 4", text)
        self.assertIn("有标题 feeds 5 / media 3", text)
        self.assertEqual(gui._coverage_report_lines(None, None), [])

    def test_format_zero_coverage(self):
        text = "\n".join(gui._coverage_report_lines(
            {"total": 0, "titled": 0, "missing": 0, "rate": 0.0,
             "by_source": {}, "index": {"feeds": 0, "media": 0}}))
        self.assertIn("标题覆盖率：0%（0/0）", text)

    def test_coverage_from_scan_dict_and_object(self):
        self.assertEqual(gui._coverage_from_scan({"coverage": self.COVERAGE}),
                         self.COVERAGE)
        self.assertEqual(
            gui._coverage_from_scan(SimpleNamespace(coverage={"total": 1})),
            {"total": 1})
        self.assertIsNone(gui._coverage_from_scan(None))
        self.assertIsNone(gui._coverage_from_scan({}))
        self.assertIsNone(gui._coverage_from_scan({"coverage": "bad"}))

    def test_diag_worker_appends_coverage_when_report_missing_it(self):
        """老版 diagnostics.format_report 不含覆盖率时，worker 兜底补上。"""
        from wechat_dl import diagnostics as diag_mod

        tmpdir = tempfile.mkdtemp(prefix="wechat_title_diag_")
        self.addCleanup(shutil.rmtree, tmpdir, True)
        app = object.__new__(gui.VideoApp)
        app.events = queue.Queue()
        snapshot = {"out_dir": tmpdir, "stats": {}, "items": 0, "view": 0,
                    "theme": "system", "last_scan": {}, "cache_titles": True,
                    "meta_cache": str(Path(tmpdir) / "meta_cache.json")}
        fake_scan = {"ok": True, "elapsed": 0.1, "count": 13, "error": "",
                     "coverage": {"total": 13, "titled": 10, "missing": 3,
                                  "rate": 76.9, "by_source": {"feed": 10},
                                  "index": {"feeds": 5, "media": 4}}}
        with mock.patch.object(diag_mod, "collect", return_value={"now": "x"}), \
                mock.patch.object(diag_mod, "scan_probe", return_value=fake_scan), \
                mock.patch.object(diag_mod, "format_report",
                                  return_value="【最近扫描】旧版报告（无覆盖率）"):
            app._diag_worker(snapshot)
        text = app.events.get_nowait()[1]
        self.assertIn("标题覆盖率：77%（10/13）", text)
        self.assertIn("标题来源分布：feed 缓存 10", text)
        self.assertIn("标题索引：feeds 5 / media 4", text)

    def test_diag_worker_does_not_duplicate_existing_coverage(self):
        from wechat_dl import diagnostics as diag_mod

        tmpdir = tempfile.mkdtemp(prefix="wechat_title_diag2_")
        self.addCleanup(shutil.rmtree, tmpdir, True)
        app = object.__new__(gui.VideoApp)
        app.events = queue.Queue()
        snapshot = {"out_dir": tmpdir, "stats": {}, "items": 0, "view": 0,
                    "theme": "system", "last_scan": {}}
        with mock.patch.object(diag_mod, "collect", return_value={"now": "x"}), \
                mock.patch.object(diag_mod, "scan_probe",
                                  return_value={"ok": True, "count": 1}), \
                mock.patch.object(diag_mod, "format_report",
                                  return_value="标题覆盖率：51%（18/35）"):
            app._diag_worker(snapshot)
        text = app.events.get_nowait()[1]
        self.assertEqual(text.count("标题覆盖率"), 1, "已有覆盖率时不应重复追加")


# ---------------------------------------------------------------------------
# 4. gui：cache_titles 配置读取
# ---------------------------------------------------------------------------

class CacheTitlesConfigTest(unittest.TestCase):
    """data/config.json 里的 cache_titles：默认开、允许关、坏值回落默认。"""

    def _load_config(self, payload):
        tmpdir = tempfile.mkdtemp(prefix="wechat_title_cfg_")
        self.addCleanup(shutil.rmtree, tmpdir, True)
        config_path = Path(tmpdir) / "config.json"
        if payload is not None:
            config_path.write_text(json.dumps(payload, ensure_ascii=False),
                                   encoding="utf-8")
        saved_path = gui.CONFIG_PATH
        gui.CONFIG_PATH = config_path
        try:
            app = object.__new__(gui.VideoApp)
            app._startup_notes = []
            return gui.VideoApp._load_config(app)
        finally:
            gui.CONFIG_PATH = saved_path

    def test_default_is_true(self):
        self.assertIs(gui.DEFAULT_CONFIG.get("cache_titles"), True)
        self.assertIs(self._load_config(None)["cache_titles"], True)
        self.assertIs(self._load_config({})["cache_titles"], True)

    def test_explicit_false_is_kept(self):
        cfg = self._load_config({"cache_titles": False})
        self.assertIs(cfg["cache_titles"], False)

    def test_invalid_value_falls_back_to_default(self):
        for value in ("no", 0, 1, None, [], {}):
            cfg = self._load_config({"cache_titles": value})
            self.assertIs(cfg["cache_titles"], True, repr(value))


# ---------------------------------------------------------------------------
# 5. gui 界面行为（隐藏窗口）
# ---------------------------------------------------------------------------

class GuiTitleUxTest(unittest.TestCase):
    """隐藏窗口冒烟：占位标题展示 / 自动替换 / 重新补全 / 缓存开关 / 退出落盘。"""

    _GLOBAL_NAMES = ("DATA_DIR", "CONFIG_PATH", "DB_PATH", "DEFAULT_OUT_DIR",
                     "DEFAULT_CONFIG")

    @classmethod
    def setUpClass(cls):
        cls._saved_globals = {name: getattr(gui, name) for name in cls._GLOBAL_NAMES}

    @classmethod
    def tearDownClass(cls):
        for name, value in cls._saved_globals.items():
            setattr(gui, name, value)

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wechat_title_gui_")
        self.data_dir = Path(self.tmpdir) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        gui.DATA_DIR = self.data_dir
        gui.CONFIG_PATH = self.data_dir / "config.json"
        gui.DB_PATH = self.data_dir / "index.db"
        gui.DEFAULT_OUT_DIR = Path(self.tmpdir) / "downloads"
        gui.DEFAULT_CONFIG = dict(self._saved_globals["DEFAULT_CONFIG"],
                                  out_dir=str(gui.DEFAULT_OUT_DIR))
        self._restore_actions = []

        # 补标题不真去读微信内存；文件日志不初始化（避免全局 logging 副作用）
        self._orig_refresh_meta = gui.refresh_meta
        gui.refresh_meta = lambda *args, **kwargs: {}
        self._restore_actions.append(
            ("refresh_meta", lambda: setattr(gui, "refresh_meta",
                                             self._orig_refresh_meta)))
        self._orig_cache_path = META_INDEX.cache_path
        self._restore_actions.append(
            ("meta_cache", lambda: META_INDEX.bind_cache(self._orig_cache_path)))
        self._logger_patch = mock.patch.object(gui.VideoApp, "_init_file_logger",
                                               _no_file_logger)
        self._logger_patch.start()
        self._restore_actions.append(("logger", self._logger_patch.stop))

        self.root, reason = _make_root()
        if reason is not None:
            self._cleanup_setup()
            self._restore_globals()
            self.skipTest(reason)
        self.app = gui.VideoApp(self.root)
        self._pump()

    def tearDown(self):
        try:
            if getattr(self, "app", None) is not None:
                try:
                    self.app._on_close()
                except Exception:  # noqa: BLE001
                    pass
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.destroy()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self._cleanup_setup()

    # ---- 辅助 ----

    def _cleanup_setup(self) -> None:
        for _name, action in reversed(getattr(self, "_restore_actions", [])):
            try:
                action()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(getattr(self, "tmpdir", ""), ignore_errors=True)

    def _restore_globals(self) -> None:
        for name, value in self._saved_globals.items():
            setattr(gui, name, value)

    def _pump(self, times: int = 3) -> None:
        for _ in range(times):
            try:
                self.root.update()
            except Exception:  # noqa: BLE001 - 窗口已销毁时忽略
                return
            time.sleep(0.01)

    def _inject(self, *items: MediaItem) -> None:
        self.app._on_scan_result(list(items), 0.01, self.app._scan_gen)
        self._pump()

    def _labels(self):
        labels = []
        for index in range(self.app.menu.index("end") + 1):
            if self.app.menu.type(index) == "separator":
                continue
            labels.append(self.app.menu.entrycget(index, "label"))
        return labels

    # ---- 用例 ----

    def test_placeholder_titles_in_list(self):
        self._inject(
            _placeholder_item(MEDIA_A, ago=5),        # 60 秒内 -> 标题获取中…
            _placeholder_item(MEDIA_B, ago=180),      # 超时 -> 无标题
            _item(MEDIA_C, title="真实标题"),          # 真实标题原样
        )
        self.assertEqual(self.app.tree.set(MEDIA_A, "title"), gui.TITLE_PENDING)
        self.assertEqual(self.app.tree.set(MEDIA_B, "title"), gui.TITLE_NONE)
        self.assertEqual(self.app.tree.set(MEDIA_C, "title"), "真实标题")

    def test_real_title_auto_replaces_placeholder(self):
        self._inject(_placeholder_item(MEDIA_A, ago=5))
        self.assertEqual(self.app.items[MEDIA_A].title, "视频号作品 12:00:00")

        updated = _placeholder_item(MEDIA_A, ago=5)
        updated.title = "后来拿到的真实标题"
        updated.author = "真实作者"
        updated.title_source = "feed"
        self._inject(updated)

        item = self.app.items[MEDIA_A]
        self.assertEqual(item.title, "后来拿到的真实标题")
        self.assertEqual(item.title_source, "feed")
        self.assertEqual(item.author, "真实作者")
        self.assertEqual(self.app.tree.set(MEDIA_A, "title"), "后来拿到的真实标题")
        stored = self.app.store.get(MEDIA_A)
        self.assertEqual(stored.title_source, "feed", "标题来源应持久化到数据库")

    def test_detail_shows_title_source(self):
        self._inject(_item(MEDIA_A, title="带来源的标题", title_source="json"))
        try:
            self.app.tree.selection_set(MEDIA_A)
            self._pump()
            self.assertEqual(self.app.var_detail_title.get(), "带来源的标题")
            self.assertIn("标题来源：JSON 数据", self.app.var_detail_meta.get())
        finally:
            self.app.tree.selection_remove(MEDIA_A)

    def test_detail_placeholder_then_none_after_60s(self):
        self._inject(_placeholder_item(MEDIA_A, ago=5))
        try:
            self.app.tree.selection_set(MEDIA_A)
            self._pump()
            self.assertEqual(self.app.var_detail_title.get(), gui.TITLE_PENDING)

            # 模拟时间流逝：把发现时间往前挪，再触发一次占位刷新
            self.app.items[MEDIA_A].discovered = time.time() - 120
            self.app._title_tick_next = 0.0
            self.app._refresh_title_placeholders()
            self._pump()
            row_text = self.app.tree.set(MEDIA_A, "title")
            self.assertEqual(row_text, gui.TITLE_NONE)
            self.assertEqual(self.app.var_detail_title.get(), gui.TITLE_NONE)
        finally:
            self.app.tree.selection_remove(MEDIA_A)

    def test_menu_has_refresh_titles(self):
        labels = self._labels()
        self.assertIn("重新补全标题", labels)
        self.assertIn("重新获取地址（提示重播）", labels)

    def test_refresh_titles_background_updates_from_index(self):
        media_id = "d" * 32
        feed_id = "1500000000000009999"
        self._inject(_placeholder_item(media_id, ago=10))
        META_INDEX.add(feed_id=feed_id, media_ids=[media_id],
                       author="索引作者", title="索引补全的标题", source="media")
        try:
            self.app._refresh_titles()
            deadline = time.time() + 3.0
            while self.app._title_refresh_pending and time.time() < deadline:
                self.root.update()
                time.sleep(0.02)
            self._pump()
            self.assertFalse(self.app._title_refresh_pending, "后台补标题应在 3 秒内完成")
            item = self.app.items[media_id]
            self.assertEqual(item.title, "索引补全的标题")
            self.assertEqual(item.title_source, "media")
            self.assertEqual(item.author, "索引作者")
            self.assertEqual(self.app.tree.set(media_id, "title"), "索引补全的标题")
            self.assertEqual(self.app.store.get(media_id).title_source, "media")
            log_text = self.app.txt_log.get("1.0", "end")
            self.assertIn("标题补全完成，新增 1 条标题", log_text)
        finally:
            _drop_meta((feed_id, media_id))

    def test_refresh_titles_skips_when_all_titled(self):
        self._inject(_item(MEDIA_A, title="已有标题"))
        self.app._refresh_titles()
        self.assertFalse(self.app._title_refresh_pending)
        self.assertIn("无需补全", self.app.txt_log.get("1.0", "end"))

    def test_cache_titles_switch_binds_and_unbinds(self):
        cache_file = Path(gui.DATA_DIR) / gui.META_CACHE_FILENAME
        self.app.var_cache_titles.set(False)
        self.assertTrue(self.app._apply_cache_titles(persist=True))
        self.assertIsNone(META_INDEX.cache_path, "关闭后不应绑定缓存文件（不再写盘）")

        self.app.var_cache_titles.set(True)
        self.assertTrue(self.app._apply_cache_titles(persist=True))
        self.assertEqual(META_INDEX.cache_path, cache_file)
        self.assertTrue(cache_file.is_file(), "打开开关并保存后应立即落盘")

        # 关闭时不清已有缓存：文件仍然存在
        self.app.var_cache_titles.set(False)
        self.assertTrue(self.app._apply_cache_titles(persist=True))
        self.assertTrue(cache_file.is_file(), "关闭开关不应删除已有缓存文件")

    def test_scan_result_does_not_overwrite_real_title(self):
        self._inject(_item(MEDIA_A, title="真实标题", title_source="json"))
        self._inject(_placeholder_item(MEDIA_A, ago=1))   # 后续扫描只看到占位
        item = self.app.items[MEDIA_A]
        self.assertEqual(item.title, "真实标题", "占位标题不能覆盖真实标题")
        self.assertEqual(item.title_source, "json")

    def test_history_upgrade_uses_meta_cache(self):
        self._inject(_placeholder_item(MEDIA_A, ago=3600))
        META_INDEX.add(feed_id="", media_ids=[MEDIA_A], author="缓存作者",
                       title="缓存里的标题", source="cache")
        try:
            upgraded = self.app._upgrade_titles_from_cache()
            self.assertEqual(upgraded, 1)
            item = self.app.items[MEDIA_A]
            self.assertEqual(item.title, "缓存里的标题")
            self.assertEqual(item.title_source, "cache")
            self.assertEqual(item.author, "缓存作者")
            self.assertEqual(self.app.store.get(MEDIA_A).title_source, "cache")
            self.assertEqual(self.app.tree.set(MEDIA_A, "title"), "缓存里的标题")
        finally:
            _drop_meta((MEDIA_A,))

    def test_on_close_saves_meta_cache(self):
        calls = []
        with mock.patch("wechat_dl.scanner.save_meta_cache",
                        side_effect=lambda: calls.append(True)):
            self.app._on_close()
        self.assertEqual(calls, [True], "退出时应调用一次 scanner.save_meta_cache()")
        saved = json.loads(Path(gui.CONFIG_PATH).read_text(encoding="utf-8"))
        self.assertIn("cache_titles", saved, "config.json 应持久化 cache_titles")
        self.assertIs(saved["cache_titles"], True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
