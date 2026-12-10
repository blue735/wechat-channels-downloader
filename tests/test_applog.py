#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""applog 单元测试：落盘/格式/轮转/UTF-8/回退/幂等/脱敏/异常钩子。

全部在临时目录里跑，不依赖桌面、微信、网络；回退用例把 ``tempfile.gettempdir``
patch 到临时目录，避免污染真实 %TEMP%。
"""
import io
import logging
import re
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import applog

# 时间 / 5 列级别 / logger 名 / 消息
LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[(?P<level>.{5})\] \[(?P<name>[\w.]+)\] (?P<msg>.*)$"
)


def _owned_handlers():
    return [h for h in logging.getLogger().handlers
            if getattr(h, applog._OWNED_FLAG, False)]


class AppLogTestBase(unittest.TestCase):
    def setUp(self):
        applog.restore_exception_hooks()
        applog.shutdown_logging()
        self.tmpdir = Path(tempfile.mkdtemp(prefix="wechat_dl_applog_"))
        self.log_dir = self.tmpdir / "logs"
        self.log_path = self.log_dir / "app.log"

    def tearDown(self):
        applog.restore_exception_hooks()
        applog.shutdown_logging()
        logging.getLogger().setLevel(logging.WARNING)  # 还原 Python 默认，别影响其它测试
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def read_log(self, path=None):
        for handler in _owned_handlers():
            try:
                handler.flush()
            except Exception:  # noqa: BLE001 - 已关闭的 handler
                pass
        target = Path(path or self.log_path)
        if not target.exists():
            return ""
        return target.read_text(encoding="utf-8")


class SetupLoggingTest(AppLogTestBase):
    def test_creates_dir_file_and_returns_project_logger(self):
        logger = applog.setup_logging(self.tmpdir)
        self.assertEqual(logger.name, "wechat_dl")
        self.assertTrue(self.log_path.exists(), "日志文件应自动创建")
        self.assertEqual(applog.current_log_path(), self.log_path)

    def test_line_format_matches_spec(self):
        applog.setup_logging(self.tmpdir)
        applog.get_logger("scan").info("本轮扫描命中 8 条")
        content = self.read_log()
        lines = content.splitlines()
        self.assertEqual(len(lines), 1, content)
        match = LINE_RE.match(lines[0])
        self.assertIsNotNone(match, f"行格式不符: {lines[0]!r}")
        self.assertEqual(match.group("level"), "INFO ")
        self.assertEqual(match.group("name"), "scan")
        self.assertEqual(match.group("msg"), "本轮扫描命中 8 条")

    def test_default_handler_is_rotating_2mb_x5_utf8(self):
        applog.setup_logging(self.tmpdir)
        handlers = _owned_handlers()
        self.assertEqual(len(handlers), 1, "root 上只应有一个文件 handler")
        handler = handlers[0]
        self.assertIsInstance(handler, logging.handlers.RotatingFileHandler)
        self.assertEqual(handler.maxBytes, 2 * 1024 * 1024)
        self.assertEqual(handler.backupCount, 5)
        encoding = (handler.encoding or "").lower().replace("-", "").replace("_", "")
        self.assertEqual(encoding, "utf8")
        self.assertEqual(Path(handler.baseFilename).resolve(), self.log_path.resolve())

    def test_repeated_setup_does_not_duplicate_handlers(self):
        applog.setup_logging(self.tmpdir)
        applog.setup_logging(self.tmpdir)
        applog.setup_logging(self.tmpdir, level="DEBUG")
        self.assertEqual(len(_owned_handlers()), 1, "重复 setup 不应重复挂 handler")
        applog.get_logger("scan").info("只写一次")
        self.assertEqual(self.read_log().count("只写一次"), 1)

    def test_level_filtering(self):
        applog.setup_logging(self.tmpdir, level="WARNING")
        log = applog.get_logger("scan")
        log.info("不该出现")
        log.warning("应该出现")
        content = self.read_log()
        self.assertNotIn("不该出现", content)
        self.assertIn("应该出现", content)

    def test_log_file_redacts_url_query_automatically(self):
        """即使调用方忘记套 redact，列表页/详情页里的完整下载 URL 也不能落盘。"""
        applog.setup_logging(self.tmpdir)
        applog.get_logger("download").info(
            "开始下载 https://finder.video.qq.com/251/20302/stodownload"
            "?m=%s&token=SECRET&encfilekey=KEY", "9" * 32)
        content = self.read_log()
        self.assertNotIn("SECRET", content)
        self.assertNotIn("encfilekey", content)
        self.assertIn("https://finder.video.qq.com/251/20302/stodownload", content)
        line = content.splitlines()[0]
        match = LINE_RE.match(line)
        self.assertIsNotNone(match, line)
        self.assertTrue(match.group("msg").startswith("开始下载"), line)

    def test_utf8_chinese_content(self):
        applog.setup_logging(self.tmpdir)
        message = "中文日志：微信·视频号「标题」"
        applog.get_logger("scan").info(message)
        raw = self.log_path.read_bytes()
        self.assertIn(message.encode("utf-8"), raw)
        raw.decode("utf-8")  # 不抛 UnicodeDecodeError

    def test_rotation_creates_backup_files(self):
        applog.setup_logging(self.tmpdir, max_bytes=1024, backup_count=2)
        log = applog.get_logger("scan")
        for index in range(30):
            log.info("轮转测试 %03d %s", index, "x" * 120)
        self.read_log()  # 顺带 flush
        self.assertTrue((self.log_dir / "app.log.1").exists(),
                        f"未发生轮转: {sorted(p.name for p in self.log_dir.iterdir())}")
        backups = sorted(self.log_dir.glob("app.log.*"))
        self.assertLessEqual(len(backups), 2, f"备份数超过 backupCount: {backups}")

    def test_fallback_to_temp_when_data_dir_not_writable(self):
        blocker = self.tmpdir / "not_a_dir"
        blocker.write_text("我是文件，不能当目录用", encoding="utf-8")
        fake_temp = self.tmpdir / "fake_temp"
        fake_temp.mkdir()
        bad_data_dir = blocker / "data"  # blocker 是文件 -> mkdir 必然失败

        with mock.patch.object(applog.tempfile, "gettempdir", return_value=str(fake_temp)):
            logger = applog.setup_logging(bad_data_dir)
            logger.info("回退日志")
            expected = fake_temp / "wechat_dl_logs" / "app.log"
            self.assertTrue(expected.exists(), "应回退到 %TEMP%/wechat_dl_logs/app.log")
            self.assertEqual(applog.current_log_path(), expected)
            self.assertIn("回退日志", self.read_log(expected))
        self.assertFalse((bad_data_dir / "logs" / "app.log").exists())

    def test_never_raises_when_every_path_fails(self):
        with mock.patch.object(applog, "_build_handler", side_effect=PermissionError("拒绝访问")):
            logger = applog.setup_logging(self.tmpdir)
            self.assertIsInstance(logger, logging.Logger)
            self.assertIsNone(applog.current_log_path())
            logger.info("即使无法落盘也不能抛异常")  # 不崩即可

    def test_shutdown_logging_releases_handler(self):
        applog.setup_logging(self.tmpdir)
        self.assertEqual(len(_owned_handlers()), 1)
        applog.shutdown_logging()
        self.assertEqual(len(_owned_handlers()), 0)
        self.assertIsNone(applog.current_log_path())
        applog.shutdown_logging()  # 幂等

    def test_log_environment_writes_startup_info(self):
        logger = applog.setup_logging(self.tmpdir)
        applog.log_environment(logger=logger, data_dir=self.tmpdir)
        content = self.read_log()
        self.assertIn("环境信息", content)
        self.assertIn("Python=", content)
        self.assertIn(str(self.tmpdir), content)


class RedactTest(unittest.TestCase):
    CASES = [
        # 真实下载地址：m/token/encfilekey 全在 query 里
        ("https://finder.video.qq.com/251/20302/stodownload?m=abc&token=SECRET&encfilekey=KEY",
         "https://finder.video.qq.com/251/20302/stodownload"),
        ("https://example.com/a/b?x=1&y=2", "https://example.com/a/b"),
        # 端口要保留（属于 host 部分），query 去掉
        ("http://127.0.0.1:8080/path?y=2", "http://127.0.0.1:8080/path"),
        # 没有 path 时只保留 scheme://host
        ("https://example.com?token=abc", "https://example.com"),
        # fragment 一并丢弃
        ("https://example.com/a#frag", "https://example.com/a"),
        # userinfo 丢弃
        ("https://user:pass@example.com/a?q=1", "https://example.com/a"),
        # scheme 大小写按原文保留
        ("HTTP://Example.COM/A?B=1", "HTTP://Example.COM/A"),
        # 中文句号属于正文，不能吞
        ("https://example.com/a?b=1。", "https://example.com/a。"),
        # Markdown/括号包着的链接
        ("[链接](https://example.com/a?token=1)", "[链接](https://example.com/a)"),
        # 非 URL 文本原样返回
        ("没有链接的普通文本", "没有链接的普通文本"),
        # 一行多个 URL
        ("http://a.com/x?token=1 和 https://b.com/y?token=2",
         "http://a.com/x 和 https://b.com/y"),
        # 已经是脱敏后的地址，保持幂等
        ("https://example.com/a/b", "https://example.com/a/b"),
    ]

    def test_redact_cases(self):
        for source, expected in self.CASES:
            with self.subTest(source=source):
                self.assertEqual(applog.redact(source), expected)

    def test_redact_is_idempotent(self):
        source = "https://finder.video.qq.com/p?token=SECRET"
        once = applog.redact(source)
        self.assertEqual(applog.redact(once), once)

    def test_redact_removes_secret_markers(self):
        url = ("https://wxapp.tc.qq.com/251/20302/stodownload?"
               "m=0123456789abcdef&token=ABC123&encfilekey=DEF456")
        redacted = applog.redact(f"下载地址: {url}")
        for secret in ("0123456789abcdef", "ABC123", "DEF456", "stodownload?"):
            self.assertNotIn(secret, redacted)
        self.assertIn("https://wxapp.tc.qq.com/251/20302/stodownload", redacted)

    def test_redact_tolerates_odd_input(self):
        self.assertEqual(applog.redact(None), "")
        self.assertEqual(applog.redact(123), "123")
        self.assertEqual(applog.redact(""), "")
        self.assertEqual(applog.redact("https://"), "https://")
        self.assertEqual(applog.redact("https:///path?token=1"), "https:///path?token=1")


class ExceptionHookTest(AppLogTestBase):
    def test_exception_hooks_install_and_restore(self):
        logger = applog.setup_logging(self.tmpdir)
        default_sys = sys.excepthook
        default_thread = threading.excepthook
        applog.setup_exception_hooks(logger)
        self.assertIs(sys.excepthook, applog._sys_excepthook)
        self.assertIs(threading.excepthook, applog._thread_excepthook)
        first = sys.excepthook
        applog.setup_exception_hooks(applog.get_logger("other"))  # 幂等，不重复包装
        self.assertIs(sys.excepthook, first)
        applog.restore_exception_hooks()
        self.assertIs(sys.excepthook, default_sys)
        self.assertIs(threading.excepthook, default_thread)
        applog.restore_exception_hooks()  # 幂等

    def test_sys_excepthook_logs_traceback_and_keeps_console_output(self):
        logger = applog.setup_logging(self.tmpdir)
        applog.setup_exception_hooks(logger)
        try:
            raise RuntimeError("boom https://example.com/a?token=SECRET")
        except RuntimeError:
            exc_info = sys.exc_info()

        console = io.StringIO()
        with redirect_stderr(console):
            sys.excepthook(*exc_info)  # 手动调用，不真的崩

        content = self.read_log()
        self.assertIn("未捕获异常", content)
        self.assertIn("RuntimeError", content)
        self.assertIn("boom", content)
        self.assertIn("Traceback", content)
        self.assertNotIn("SECRET", content, "traceback 里的 URL query 也必须脱敏")
        self.assertIn("boom", console.getvalue(), "记录后不能吞掉控制台输出")

    def test_threading_excepthook_logs_and_keeps_console_output(self):
        logger = applog.setup_logging(self.tmpdir)
        applog.setup_exception_hooks(logger)

        def boom():
            raise ValueError("thread-boom https://example.com/p?token=SECRET")

        console = io.StringIO()
        with redirect_stderr(console):
            worker = threading.Thread(target=boom, name="boom-thread")
            worker.start()
            worker.join(5)

        content = self.read_log()
        self.assertIn("线程 boom-thread 未捕获异常", content)
        self.assertIn("ValueError", content)
        self.assertIn("thread-boom", content)
        self.assertNotIn("SECRET", content)
        self.assertIn("thread-boom", console.getvalue(), "记录后不能吞掉控制台输出")

    def test_excepthook_does_not_crash_without_stderr(self):
        """窗口程序（pythonw）没有 stderr，原钩子会炸；必须吞掉且日志照写。"""
        logger = applog.setup_logging(self.tmpdir)
        applog.setup_exception_hooks(logger)
        try:
            raise RuntimeError("no-stderr")
        except RuntimeError:
            exc_info = sys.exc_info()

        with mock.patch("sys.stderr", None):
            sys.excepthook(*exc_info)  # 不应抛 RuntimeError

        self.assertIn("no-stderr", self.read_log())


if __name__ == "__main__":
    unittest.main(verbosity=2)
