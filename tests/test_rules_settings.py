#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9.1 规则热更新 GUI/诊断侧单元测试。

覆盖：
1. `gui.DEFAULT_CONFIG` 新键 + `_load_config` 读取（缺失默认 / 显式值 / 坏值回落）；
2. `_save_config` 写回 `rules_url` / `rules_auto_check`（临时目录往返）；
3. 设置对话框「规则更新」组（隐藏窗口：地址 Entry / 复选框 / 立即检查按钮）；
4. 「立即检查规则更新」后台线程 -> `self.events` -> `_handle_message` -> 只写日志（不弹窗）；
5. 诊断段 `_rules_diag_text` / `_runtime_diag_text` 规则来源行 / `_diag_worker` 追加；
6. 保存设置时地址从空变非空自动后台检查一次（不阻塞、不联网）。

不联网：全部 mock `rules_update.check_and_update` / `rules_update.status`；
数据目录/配置/数据库/输出目录全部用临时目录，不写项目 data/。
Tk 不可用时界面类用例自动 skipTest。
"""
import json
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as entrypoint  # noqa: E402
from wechat_dl import gui, paths  # noqa: E402
from wechat_dl import rules_update  # noqa: E402
from wechat_dl.metaindex import GLOBAL as META_INDEX  # noqa: E402

RULES_URL = "https://example.com/rules/compat.json"
CHECKED_TS = 1700000000.0       # 固定时间戳，便于断言格式化输出


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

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
    """测试里不初始化文件日志，避免污染全局 logging / 写真实 data/logs。"""
    self._file_logger = None
    self._redact = None


def _iter_widgets(widget):
    """深度遍历 Tk 控件树（含自身）。"""
    stack = [widget]
    while stack:
        current = stack.pop()
        yield current
        try:
            stack.extend(current.winfo_children())
        except Exception:  # noqa: BLE001 - 控件已销毁时忽略
            continue


class _FakeVar:
    """tk.Variable 的最小替身（纯函数测试用，不创建 Tk）。"""

    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


def _updated_result(version: int = 3, url: str = RULES_URL) -> dict:
    return {"ok": True, "status": "ok_updated", "message": "规则已更新",
            "rules_version": version, "sha256": "a" * 64,
            "url": url, "checked_ts": CHECKED_TS}


def _unchanged_result(version: int = 3, url: str = RULES_URL) -> dict:
    return {"ok": True, "status": "ok_unchanged", "message": "规则已是最新",
            "rules_version": version, "sha256": "a" * 64,
            "url": url, "checked_ts": CHECKED_TS}


def _error_result(message: str = "下载失败：URLError: timed out") -> dict:
    return {"ok": False, "status": "error", "message": message,
            "rules_version": 0, "sha256": "", "url": RULES_URL,
            "checked_ts": CHECKED_TS}


def _status_info(tmpdir=None, **overrides) -> dict:
    """rules_update.status() 的典型返回（含 meta.json 里的检查状态）。"""
    active_path = str(Path(tmpdir or tempfile.gettempdir())
                      / "data" / "rules" / "compat_remote.json")
    info = {
        "active_source": "remote",
        "active_path": active_path,
        "local_exists": False,
        "remote_exists": True,
        "remote_sha256": "b" * 64,
        "checked_ts": CHECKED_TS,
        "url": RULES_URL,
        "rules_version": 3,
        "sha256": "a" * 64,
        "result": "ok",
        "error": "",
    }
    info.update(overrides)
    return info


# ---------------------------------------------------------------------------
# 1. 配置：DEFAULT_CONFIG / _load_config / _save_config
# ---------------------------------------------------------------------------

class RulesStartupTest(unittest.TestCase):
    def test_startup_checks_rules_with_saved_or_default_proxy(self):
        for url, proxy in ((None, None), (RULES_URL, "http://127.0.0.1:1")):
            with self.subTest(proxy=proxy), tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp)
                config = {"cache_titles": False}
                if url is not None:
                    config["rules_url"] = url
                if proxy is not None:
                    config["network_proxy"] = f" {proxy} "
                (data_dir / "config.json").write_text(
                    json.dumps(config), encoding="utf-8")

                with (
                    mock.patch.object(paths, "data_dir", return_value=data_dir),
                    mock.patch.object(gui, "main", return_value=0),
                    mock.patch("wechat_dl.health.RECORDER"),
                    mock.patch.object(rules_update, "check_and_update") as check,
                    mock.patch.object(threading, "Thread") as thread,
                ):
                    self.assertEqual(entrypoint.main([]), 0)
                    thread.assert_called_once()
                    thread.return_value.start.assert_called_once_with()
                    thread.call_args.kwargs["target"]()

                check.assert_called_once_with(
                    data_dir, url or rules_update.GITHUB_RULES_URL, force=False, proxy=proxy)


class RulesConfigLoadTest(unittest.TestCase):
    """data/config.json 里的 rules_url / rules_auto_check 读取规则。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rules_cfg_")
        self.config_path = Path(self.tmpdir) / "config.json"
        self._saved_path = gui.CONFIG_PATH
        gui.CONFIG_PATH = self.config_path

    def tearDown(self):
        gui.CONFIG_PATH = self._saved_path
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _load_config(self, payload=None) -> dict:
        if payload is not None:
            self.config_path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        app = object.__new__(gui.VideoApp)
        app._startup_notes = []
        return gui.VideoApp._load_config(app)

    def test_default_config_keys(self):
        self.assertEqual(gui.DEFAULT_CONFIG.get("rules_url"), rules_update.GITHUB_RULES_URL)
        self.assertIs(gui.DEFAULT_CONFIG.get("rules_auto_check"), True)

    def test_missing_keys_use_defaults(self):
        for payload in (None, {}, {"theme": "light"}):
            cfg = self._load_config(payload)
            self.assertEqual(cfg["rules_url"], rules_update.GITHUB_RULES_URL, repr(payload))
            self.assertIs(cfg["rules_auto_check"], True, repr(payload))

    def test_explicit_values_kept_and_url_stripped(self):
        cfg = self._load_config({"rules_url": "  " + RULES_URL + "  ",
                                 "rules_auto_check": False})
        self.assertEqual(cfg["rules_url"], RULES_URL)
        self.assertIs(cfg["rules_auto_check"], False)
        self.assertEqual(self._load_config({"rules_url": " "})["rules_url"], "")

    def test_invalid_values_fall_back_to_defaults(self):
        for value in (123, None, [], {}, True):
            cfg = self._load_config({"rules_url": value})
            self.assertEqual(cfg["rules_url"], rules_update.GITHUB_RULES_URL, repr(value))
        for value in ("no", 0, 1, None, [], {}):
            cfg = self._load_config({"rules_auto_check": value})
            self.assertIs(cfg["rules_auto_check"], True, repr(value))


class RulesConfigSaveTest(unittest.TestCase):
    """_save_config 把规则更新配置写进 config.json（且能被 _load_config 读回）。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rules_cfg_save_")
        self.config_path = Path(self.tmpdir) / "config.json"
        self._saved_path = gui.CONFIG_PATH
        gui.CONFIG_PATH = self.config_path

    def tearDown(self):
        gui.CONFIG_PATH = self._saved_path
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _save_config(self, url: str, auto: bool) -> None:
        app = object.__new__(gui.VideoApp)
        app._log = lambda _message: None
        app._theme_mode = "system"
        app._cfg_geometry = ""
        app._cfg_sash = 0
        app.var_rules_url = _FakeVar(url)
        app.var_rules_auto = _FakeVar(auto)
        # _save_config 还会读这些配置项：用固定值替身，避免依赖 Tk 控件
        app._out_dir_path = lambda: Path(self.tmpdir) / "downloads"
        app._read_workers = lambda: 6
        app._read_interval = lambda: 3
        app._auto_download_enabled = lambda: False
        app._autostart_enabled = lambda: False
        app._current_geometry = lambda: ""
        app._current_sash = lambda: 0
        app._read_filename_template = lambda: ""
        app._read_log_level = lambda: "INFO"
        app._read_hotkey_enabled = lambda: False
        app._read_cache_titles = lambda: True
        gui.VideoApp._save_config(app, quiet=True)

    def test_roundtrip(self):
        self._save_config(RULES_URL, False)
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["rules_url"], RULES_URL)
        self.assertIs(saved["rules_auto_check"], False)

        app = object.__new__(gui.VideoApp)
        app._startup_notes = []
        loaded = gui.VideoApp._load_config(app)
        self.assertEqual(loaded["rules_url"], RULES_URL)
        self.assertIs(loaded["rules_auto_check"], False)

    def test_empty_url_and_auto_on(self):
        self._save_config("", True)
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["rules_url"], "")
        self.assertIs(saved["rules_auto_check"], True)


# ---------------------------------------------------------------------------
# 2. 事件处理：("rules_update", result, "") 只写日志、不弹窗
# ---------------------------------------------------------------------------

class RulesMessageTest(unittest.TestCase):
    """_handle_message 的 rules_update 分支（纯函数级，不需要 Tk）。"""

    def _app(self):
        app = object.__new__(gui.VideoApp)
        app._rules_check_pending = True
        self.logs: list[str] = []
        app._log = self.logs.append
        return app

    def _dispatch(self, result) -> list[str]:
        app = self._app()
        gui.VideoApp._handle_message(app, ("rules_update", result, ""))
        self.assertFalse(app._rules_check_pending, "事件处理后应清掉进行中标记")
        return self.logs

    def test_updated_logs_version_and_source(self):
        logs = self._dispatch(_updated_result(version=3))
        self.assertEqual(len(logs), 1)
        self.assertIn("规则已更新到 v3", logs[0])
        self.assertIn(RULES_URL, logs[0])

    def test_unchanged_logs_latest(self):
        logs = self._dispatch(_unchanged_result(version=3))
        self.assertEqual(len(logs), 1)
        self.assertIn("规则已是最新", logs[0])

    def test_error_logs_reason_without_dialog(self):
        app = self._app()
        with mock.patch.object(gui.messagebox, "showerror") as showerror, \
                mock.patch.object(gui.messagebox, "showinfo") as showinfo:
            gui.VideoApp._handle_message(
                app, ("rules_update", _error_result("下载失败：timeout"), ""))
        self.assertTrue(self.logs)
        self.assertIn("规则更新失败：", self.logs[0])
        self.assertIn("下载失败：timeout", self.logs[0])
        showerror.assert_not_called()
        showinfo.assert_not_called()

    def test_skipped_interval(self):
        logs = self._dispatch({"ok": True, "status": "skipped_interval",
                               "message": "距上次检查不足 24 小时，跳过",
                               "rules_version": 3, "url": RULES_URL,
                               "checked_ts": CHECKED_TS})
        self.assertIn("规则检查跳过", logs[0])
        self.assertIn("24 小时", logs[0])

    def test_not_configured(self):
        logs = self._dispatch({"ok": False, "status": "not_configured",
                               "message": "未配置规则更新地址",
                               "rules_version": 0, "url": ""})
        self.assertIn("规则更新失败：", logs[0])

    def test_non_dict_result_is_safe(self):
        logs = self._dispatch(None)
        self.assertIn("规则更新失败：", logs[0])

    def test_updated_without_version_or_url(self):
        logs = self._dispatch({"ok": True, "status": "ok_updated",
                               "rules_version": 0, "url": ""})
        self.assertIn("规则已更新", logs[0])
        self.assertNotIn("v0", logs[0])


# ---------------------------------------------------------------------------
# 3. 诊断段：_rules_diag_text / _runtime_diag_text / _diag_worker
# ---------------------------------------------------------------------------

class RulesDiagTextTest(unittest.TestCase):
    """诊断报告的「规则热更新」段格式化（mock rules_update.status，不读真实数据）。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rules_diag_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _text(self, info) -> str:
        with mock.patch.object(rules_update, "status", return_value=info):
            return gui._rules_diag_text(Path(self.tmpdir) / "data")

    def test_full_status(self):
        info = _status_info(self.tmpdir)
        text = self._text(info)
        self.assertIn("===== 规则热更新 =====", text)
        self.assertIn("生效来源: remote（远程下载）", text)
        self.assertIn("生效文件: " + info["active_path"], text)
        self.assertIn("远程规则版本: v3", text)
        self.assertIn("规则文件: 本地覆盖 无 / 远程下载 有", text)
        self.assertIn("最近检查: " + gui._fmt_time(CHECKED_TS), text)
        self.assertIn("检查地址: " + RULES_URL, text)
        self.assertIn("上次结果: ok", text)
        self.assertIn("上次错误: 无", text)

    def test_sources_are_labelled(self):
        cases = {"local": "本地覆盖", "remote": "远程下载",
                 "json": "内置 compat.json", "default": "内置默认值"}
        for source, label in cases.items():
            text = self._text({"active_source": source})
            self.assertIn(f"生效来源: {source}（{label}）", text, source)
            self.assertIn("尚未下载远程规则", text)
            self.assertIn("生效文件: （无，使用内置规则）", text)

    def test_error_status_shows_reason(self):
        info = _status_info(self.tmpdir, result="error",
                            error="下载失败：URLError: timed out")
        text = self._text(info)
        self.assertIn("上次结果: error", text)
        self.assertIn("上次错误: 下载失败：URLError: timed out", text)

    def test_no_meta_means_never_checked(self):
        text = self._text({"active_source": "json", "active_path": "",
                           "local_exists": False, "remote_exists": False})
        self.assertIn("最近检查: 尚未检查", text)
        self.assertIn("上次结果: 无", text)

    def test_status_raises_is_graceful(self):
        with mock.patch.object(rules_update, "status",
                               side_effect=RuntimeError("boom")):
            text = gui._rules_diag_text(Path(self.tmpdir) / "data")
        self.assertIn("规则状态读取失败: RuntimeError: boom", text)

    def test_status_non_dict_is_graceful(self):
        text = self._text("not-a-dict")
        self.assertIn("规则状态不可用", text)


class RulesRuntimeDiagTest(unittest.TestCase):
    """_runtime_diag_text 增加 `规则来源: remote（v3）` 一行（缺失时跳过）。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rules_runtime_")
        self._saved_default_out = gui.DEFAULT_OUT_DIR
        self._saved_data_dir = gui.DATA_DIR
        gui.DEFAULT_OUT_DIR = Path(self.tmpdir) / "downloads"
        gui.DATA_DIR = Path(self.tmpdir) / "data"

    def tearDown(self):
        gui.DEFAULT_OUT_DIR = self._saved_default_out
        gui.DATA_DIR = self._saved_data_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _snapshot(self, **extra) -> dict:
        snapshot = {"out_dir": str(Path(self.tmpdir) / "downloads"),
                    "theme": "system", "last_scan": {}, "listening": False,
                    "items": 0, "view": 0, "pending": 0, "workers": 6,
                    "interval": 3}
        snapshot.update(extra)
        return snapshot

    def test_remote_source_with_version(self):
        text = gui._runtime_diag_text(
            self._snapshot(rules={"active_source": "remote", "rules_version": 3}))
        self.assertIn("规则来源: remote（v3）", text)

    def test_local_source_without_version(self):
        text = gui._runtime_diag_text(
            self._snapshot(rules={"active_source": "local"}))
        self.assertIn("规则来源: local", text)
        for line in text.splitlines():
            if line.startswith("规则来源"):
                self.assertNotIn("（v", line)
                break
        else:
            self.fail("没有输出规则来源行")

    def test_missing_rules_info_skips_line(self):
        for extra in ({}, {"rules": None}, {"rules": "bad"}, {"rules": {}},
                      {"rules": {"active_source": ""}}):
            text = gui._runtime_diag_text(self._snapshot(**extra))
            self.assertNotIn("规则来源:", text, repr(extra))

    def test_bad_version_does_not_crash(self):
        text = gui._runtime_diag_text(
            self._snapshot(rules={"active_source": "remote",
                                  "rules_version": "坏值"}))
        self.assertIn("规则来源: remote", text)


class RulesDiagWorkerTest(unittest.TestCase):
    """_diag_worker 结尾追加「规则」段；规则段异常也不影响整份报告。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rules_worker_")
        self.snapshot = {"out_dir": str(Path(self.tmpdir) / "downloads"),
                         "stats": {}, "items": 0, "view": 0,
                         "theme": "system", "last_scan": {}}
        self._saved_data_dir = gui.DATA_DIR
        gui.DATA_DIR = Path(self.tmpdir) / "data"

    def tearDown(self):
        gui.DATA_DIR = self._saved_data_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_worker(self, status_return=None, status_side_effect=None) -> str:
        from wechat_dl import diagnostics as diag_mod
        app = object.__new__(gui.VideoApp)
        app.events = queue.Queue()
        status_mock = mock.Mock(return_value=status_return,
                                side_effect=status_side_effect)
        with mock.patch.object(rules_update, "status", status_mock), \
                mock.patch.object(diag_mod, "collect",
                                  return_value={"now": "x"}), \
                mock.patch.object(diag_mod, "scan_probe",
                                  return_value={"ok": True, "elapsed": 0.1,
                                                "count": 1, "error": ""}), \
                mock.patch.object(diag_mod, "format_report",
                                  return_value="【最近扫描】旧版报告"):
            gui.VideoApp._diag_worker(app, self.snapshot)
        kind, text = app.events.get_nowait()
        self.assertEqual(kind, "diag")
        return text

    def test_appends_rules_section(self):
        text = self._run_worker(_status_info(self.tmpdir))
        self.assertIn("===== 界面运行状态 =====", text)
        self.assertIn("===== 规则热更新 =====", text)
        self.assertIn("生效来源: remote（远程下载）", text)
        self.assertIn("远程规则版本: v3", text)
        self.assertIn("最近检查: " + gui._fmt_time(CHECKED_TS), text)
        self.assertIn("上次结果: ok", text)
        # 规则段应排在界面运行状态之后（结尾追加）
        self.assertGreater(text.index("===== 规则热更新 ====="),
                           text.index("===== 界面运行状态 ====="))

    def test_rules_failure_keeps_report(self):
        text = self._run_worker(status_side_effect=RuntimeError("status boom"))
        self.assertIn("【最近扫描】旧版报告", text)
        self.assertIn("===== 规则热更新 =====", text)
        self.assertIn("规则状态读取失败: RuntimeError: status boom", text)


class RulesSnapshotTest(unittest.TestCase):
    """_rules_snapshot：主线程只读快照，任何失败返回空 dict。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rules_snapshot_")
        self._saved_data_dir = gui.DATA_DIR
        gui.DATA_DIR = Path(self.tmpdir) / "data"

    def tearDown(self):
        gui.DATA_DIR = self._saved_data_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_returns_status_dict(self):
        app = object.__new__(gui.VideoApp)
        info = _status_info(self.tmpdir)
        with mock.patch.object(rules_update, "status", return_value=info) as status:
            self.assertEqual(gui.VideoApp._rules_snapshot(app), info)
        status.assert_called_once_with(gui.DATA_DIR)

    def test_failures_return_empty_dict(self):
        app = object.__new__(gui.VideoApp)
        for side_effect in (RuntimeError("boom"), OSError("io")):
            with mock.patch.object(rules_update, "status",
                                   side_effect=side_effect):
                self.assertEqual(gui.VideoApp._rules_snapshot(app), {})
        with mock.patch.object(rules_update, "status", return_value="bad"):
            self.assertEqual(gui.VideoApp._rules_snapshot(app), {})


# ---------------------------------------------------------------------------
# 4. 保存设置时自动触发检查（纯函数级，不起 Tk）
# ---------------------------------------------------------------------------

class RulesApplySettingsTest(unittest.TestCase):
    """_apply_rules_settings：地址从空变非空时自动后台检查；否则只保存。"""

    def _app(self, var_url: str, var_auto: bool, last_url: str = ""):
        app = object.__new__(gui.VideoApp)
        app.var_rules_url = _FakeVar(var_url)
        app.var_rules_auto = _FakeVar(var_auto)
        app._rules_url = last_url
        app._rules_auto = not var_auto
        app._start_rules_check = mock.Mock(return_value=True)
        return app

    def test_first_url_triggers_background_check(self):
        app = self._app(RULES_URL, True)
        gui.VideoApp._apply_rules_settings(app)
        app._start_rules_check.assert_called_once_with(RULES_URL, force=False)
        self.assertEqual(app._rules_url, RULES_URL)
        self.assertIs(app._rules_auto, True)

    def test_existing_url_does_not_retrigger(self):
        app = self._app(RULES_URL, True, last_url=RULES_URL)
        gui.VideoApp._apply_rules_settings(app)
        app._start_rules_check.assert_not_called()
        self.assertEqual(app._rules_url, RULES_URL)

    def test_empty_url_never_triggers(self):
        app = self._app("", False, last_url=RULES_URL)
        gui.VideoApp._apply_rules_settings(app)
        app._start_rules_check.assert_not_called()
        self.assertEqual(app._rules_url, "")
        self.assertIs(app._rules_auto, False)


class _BrokenVar:
    """模拟控件已销毁：get() 抛 TclError，用于验证读取兜底。"""

    def get(self):
        raise gui.tk.TclError("application has been destroyed")


class RulesReadFallbackTest(unittest.TestCase):
    """控件不可用时 _read_rules_url / _read_rules_auto 回落到上次值。"""

    def test_tcl_error_falls_back(self):
        app = object.__new__(gui.VideoApp)
        app.var_rules_url = _BrokenVar()
        app.var_rules_auto = _BrokenVar()
        app._rules_url = RULES_URL
        app._rules_auto = False
        self.assertEqual(gui.VideoApp._read_rules_url(app), RULES_URL)
        self.assertIs(gui.VideoApp._read_rules_auto(app), False)

    def test_defaults_without_saved_values(self):
        app = object.__new__(gui.VideoApp)
        app.var_rules_url = _BrokenVar()
        app.var_rules_auto = _BrokenVar()
        self.assertEqual(gui.VideoApp._read_rules_url(app), "")
        self.assertIs(gui.VideoApp._read_rules_auto(app), True)


class RulesStartCheckTest(unittest.TestCase):
    """_start_rules_check 的线程/队列行为（mock check_and_update，不联网）。"""

    def _app(self, url: str = RULES_URL):
        app = object.__new__(gui.VideoApp)
        app.var_rules_url = _FakeVar(url)
        app.var_rules_auto = _FakeVar(True)
        app.events = queue.Queue()
        app._rules_check_pending = False
        self.logs: list[str] = []
        app._log = self.logs.append
        return app

    def _wait_event(self, app, timeout: float = 3.0):
        kind, result, extra = app.events.get(timeout=timeout)
        self.assertEqual(kind, "rules_update")
        self.assertEqual(extra, "")
        return result

    def test_success_result_goes_through_queue(self):
        app = self._app()
        with mock.patch.object(rules_update, "check_and_update",
                               return_value=_updated_result()) as check:
            self.assertTrue(gui.VideoApp._start_rules_check(
                app, force=True, manual=True))
            result = self._wait_event(app)
        check.assert_called_once_with(gui.DATA_DIR, RULES_URL, force=True)
        self.assertEqual(result["status"], "ok_updated")
        self.assertTrue(app._rules_check_pending, "标记由主线程事件处理时清除")
        self.assertTrue(any("正在检查规则更新" in text for text in self.logs))

    def test_unexpected_exception_becomes_error_event(self):
        app = self._app()
        with mock.patch.object(rules_update, "check_and_update",
                               side_effect=RuntimeError("kaboom")):
            self.assertTrue(gui.VideoApp._start_rules_check(app))
            result = self._wait_event(app)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertIn("kaboom", result["message"])

    def test_pending_guard_blocks_duplicate(self):
        app = self._app()
        app._rules_check_pending = True
        with mock.patch.object(rules_update, "check_and_update") as check:
            self.assertFalse(gui.VideoApp._start_rules_check(app, manual=True))
        check.assert_not_called()
        self.assertTrue(any("正在进行中" in text for text in self.logs))

    def test_empty_url_starts_no_thread(self):
        app = self._app(url="   ")
        with mock.patch.object(rules_update, "check_and_update") as check:
            self.assertFalse(gui.VideoApp._start_rules_check(app, manual=True))
        check.assert_not_called()
        self.assertTrue(any("未配置规则更新地址" in text for text in self.logs))

    def test_check_rules_now_uses_force(self):
        app = self._app()
        app._start_rules_check = mock.Mock(return_value=True)
        gui.VideoApp._check_rules_now(app)
        app._start_rules_check.assert_called_once_with(force=True, manual=True)


# ---------------------------------------------------------------------------
# 5. 界面行为（隐藏窗口）：设置项布局 / 立即检查 / 保存触发 / 退出保存
# ---------------------------------------------------------------------------

class GuiRulesSettingsTest(unittest.TestCase):
    """隐藏窗口冒烟：规则更新设置项、后台检查事件、保存配置。"""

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
        self.tmpdir = tempfile.mkdtemp(prefix="rules_gui_")
        self.data_dir = Path(self.tmpdir) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        gui.DATA_DIR = self.data_dir
        gui.CONFIG_PATH = self.data_dir / "config.json"
        gui.DB_PATH = self.data_dir / "index.db"
        gui.DEFAULT_OUT_DIR = Path(self.tmpdir) / "downloads"
        gui.DEFAULT_CONFIG = dict(self._saved_globals["DEFAULT_CONFIG"],
                                  out_dir=str(gui.DEFAULT_OUT_DIR))
        self._restore_actions = []

        # 元数据缓存绑到临时目录，避免写真实 data/meta_cache.json
        self._orig_cache_path = META_INDEX.cache_path
        self._restore_actions.append(
            ("meta_cache", lambda: META_INDEX.bind_cache(self._orig_cache_path)))
        self._logger_patch = mock.patch.object(gui.VideoApp, "_init_file_logger",
                                               _no_file_logger)
        self._logger_patch.start()
        self._restore_actions.append(("logger", self._logger_patch.stop))

        # 联网全部 mock：立即检查返回固定结果
        self.check_mock = mock.Mock(return_value=_updated_result())
        self._check_patch = mock.patch.object(
            rules_update, "check_and_update", self.check_mock)
        self._check_patch.start()
        self._restore_actions.append(("check", self._check_patch.stop))
        update_check_patch = mock.patch.object(gui.VideoApp, "_schedule_auto_update_check")
        update_check_patch.start()
        self._restore_actions.append(("update_timer", update_check_patch.stop))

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
            if getattr(self, "root", None) is not None:
                try:
                    self.root.destroy()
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

    def _pump_until(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.root.update()
            except Exception:  # noqa: BLE001
                return False
            time.sleep(0.02)
            try:
                if predicate():
                    return True
            except Exception:  # noqa: BLE001
                return False
        return False

    def _log_text(self) -> str:
        return self.app.txt_log.get("1.0", "end")

    def _settings_widgets(self):
        self.app._open_settings()
        self._pump()
        win = self.app._settings_win
        self.assertIsNotNone(win, "设置窗口应已创建")
        return list(_iter_widgets(win))

    # ---- 用例 ----

    def test_default_vars(self):
        self.assertEqual(self.app.var_rules_url.get(), rules_update.GITHUB_RULES_URL)
        self.assertIs(self.app.var_rules_auto.get(), True)

    def test_settings_dialog_has_rules_group(self):
        widgets = self._settings_widgets()

        entries = [w for w in widgets
                   if w.winfo_class() == "TEntry"
                   and str(w.cget("textvariable")) == str(self.app.var_rules_url)]
        self.assertEqual(len(entries), 1, "应有绑定 var_rules_url 的地址输入框")
        self.assertGreaterEqual(int(entries[0].cget("width")), 40,
                                "地址输入框宽度要足够")

        checkboxes = [w for w in widgets
                      if w.winfo_class() == "TCheckbutton"
                      and str(w.cget("variable")) == str(self.app.var_rules_auto)]
        self.assertEqual(len(checkboxes), 1, "应有绑定 var_rules_auto 的复选框")
        self.assertIn("每天一次", str(checkboxes[0].cget("text")))

        buttons = [w for w in widgets
                   if w.winfo_class() == "TButton"
                   and str(w.cget("text")) == "立即检查规则更新"]
        self.assertEqual(len(buttons), 1, "应有「立即检查规则更新」按钮")

        labels = [str(w.cget("text")) for w in widgets
                  if w.winfo_class() == "TLabel"]
        self.assertTrue(any("默认从 GitHub 获取兼容规则" in text for text in labels))

    def test_check_button_starts_background_check_via_events(self):
        widgets = self._settings_widgets()
        entries = [w for w in widgets
                   if w.winfo_class() == "TEntry"
                   and str(w.cget("textvariable")) == str(self.app.var_rules_url)]
        entries[0].delete(0, "end")
        entries[0].insert(0, RULES_URL)
        buttons = [w for w in widgets
                   if w.winfo_class() == "TButton"
                   and str(w.cget("text")) == "立即检查规则更新"]
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            buttons[0].invoke()
            ok = self._pump_until(
                lambda: "规则已更新到 v3" in self._log_text())
        self.assertTrue(ok, "检查结果应通过事件队列回到主线程并写日志")
        self.assertIn(RULES_URL, self._log_text())
        self.assertFalse(self.app._rules_check_pending,
                         "结果处理后应清掉进行中标记")
        self.check_mock.assert_called_once()
        args, kwargs = self.check_mock.call_args
        self.assertEqual(str(args[0]), str(self.data_dir))
        self.assertEqual(args[1], RULES_URL)
        self.assertIs(kwargs.get("force"), True)
        showerror.assert_not_called()

    def test_check_failure_logs_without_dialog(self):
        self.app.var_rules_url.set(RULES_URL)
        self.check_mock.return_value = _error_result("下载失败：timeout")
        with mock.patch.object(gui.messagebox, "showerror") as showerror:
            self.app._check_rules_now()
            ok = self._pump_until(
                lambda: "规则更新失败：" in self._log_text())
        self.assertTrue(ok)
        self.assertIn("下载失败：timeout", self._log_text())
        showerror.assert_not_called()

    def test_empty_url_check_logs_hint_and_makes_no_call(self):
        self.app.var_rules_url.set("")
        self.app._check_rules_now()
        self._pump()
        self.assertIn("未配置规则更新地址", self._log_text())
        self.check_mock.assert_not_called()

    def test_save_settings_persists_and_auto_checks_first_url(self):
        self.app._rules_url = ""
        self.app.var_rules_url.set(RULES_URL)
        self.app.var_rules_auto.set(False)
        self.app._save_settings()
        ok = self._pump_until(lambda: self.check_mock.called)
        self.assertTrue(ok, "URL 从空变非空时保存应自动后台检查一次")
        _args, kwargs = self.check_mock.call_args
        self.assertIs(kwargs.get("force"), False)

        saved = json.loads(gui.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["rules_url"], RULES_URL)
        self.assertIs(saved["rules_auto_check"], False)
        self.assertIn("设置已保存", self._log_text())
        self.assertIn("规则更新", self._log_text())

    def test_save_settings_same_url_does_not_recheck(self):
        self.app._rules_url = RULES_URL
        self.app.var_rules_url.set(RULES_URL)
        self.app._save_settings()
        self._pump(5)
        self.check_mock.assert_not_called()

    def test_exit_saves_rules_config(self):
        self.app.var_rules_url.set(RULES_URL)
        self.app.var_rules_auto.set(False)
        self.app._on_close()
        self.app = None
        saved = json.loads(gui.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["rules_url"], RULES_URL)
        self.assertIs(saved["rules_auto_check"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
