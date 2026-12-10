#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.10.0 W2：自动更新界面 + 网络代理配置的单元测试。

覆盖：
1. 配置键（update_url / update_auto_check / update_last_check_ts /
   network_proxy / close_to_tray）默认值、坏值回落、保存往返；
2. 四种检查/下载分支：已是最新 / 发现新版本但用户取消 / 确认下载+安装成功 /
   下载失败；绿色版（is_installed False）提示位置并打开文件夹；
3. 启动后自动检查（after 3000ms 定时器 + 每日一次节流，检查失败静默只写日志）；
4. 事件名 ("update"/"update_progress"/"update_error"/"update_downloaded") 主线程处理；
5. 网络代理透传到 updater.check_for_update / download_update；
6. 设置对话框「关于 / 更新」「网络代理」控件。

全部 mock updater 网络函数：不联网、不写项目 data/；Tk 不可用时 GUI 用例 skip。
"""
import json
import os
import queue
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

from wechat_dl import gui, updater  # noqa: E402
from wechat_dl.updater import UpdateInfo  # noqa: E402

URL = "https://example.com/updates/update.json"
PROXY = "http://127.0.0.1:1"
NEW_INFO = UpdateInfo(version="2.11.0",
                      setup_url="https://example.com/updates/setup_v2.11.0.exe",
                      sha256="a" * 64, size=3 * 1024 * 1024,
                      notes="修复若干问题")
DOWNLOADED = Path(tempfile.gettempdir()) / "视频号采集器_Setup_v2.11.0.exe"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

class _FakeVar:
    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


def _new_app(**overrides):
    """构造只含自动更新状态的最小 VideoApp 替身（不创建 Tk）。"""
    app = object.__new__(gui.VideoApp)
    app._closing = False
    app._force_quit = False
    app._update_check_pending = False
    app._update_download_pending = False
    app._update_progress_pct = None
    app._update_info = None
    app._update_last_result = ""
    app._update_last_check_ts = 0.0
    app._update_url = ""
    app._update_auto = True
    app._network_proxy = ""
    app.var_update_url = _FakeVar("")
    app.var_update_auto = _FakeVar(True)
    app.var_update_status = _FakeVar("")
    app.var_network_proxy = _FakeVar("")
    app.var_current = _FakeVar("")
    app.events = queue.Queue()
    app.logs: list[str] = []
    app.root = None
    app._tray = None
    app._log = app.logs.append
    app._save_config = lambda quiet=True: None
    app.progress_values: list[int] = []
    app._set_progress_value = lambda value: app.progress_values.append(value)
    app._set_update_button_state = lambda state: None
    app._open_update_folder = lambda path: app.logs.append(
        "OPEN_FOLDER:" + str(path))
    app._on_close_calls = 0

    def _fake_on_close() -> None:
        app._on_close_calls += 1

    app._on_close = _fake_on_close
    for name, value in overrides.items():
        setattr(app, name, value)
    return app


def _app_with_url(url: str = URL, **overrides):
    app = _new_app(**overrides)
    app.var_update_url.set(url)
    return app


def _wait_event(app, timeout: float = 3.0, skip: tuple = ()):
    """从事件队列等一条不是 skip 类型的事件。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            message = app.events.get(timeout=0.05)
        except queue.Empty:
            continue
        if skip and message[0] in skip:
            continue
        return message
    raise AssertionError("等待后台线程事件超时")


def _wait_updates(app, timeout: float = 3.0):
    """等后台线程结束（检查结果 / 下载结果），顺手收集进度事件。"""
    deadline = time.time() + timeout
    collected = []
    while time.time() < deadline:
        try:
            message = app.events.get(timeout=0.05)
        except queue.Empty:
            continue
        collected.append(message)
        if message[0] in ("update", "update_downloaded", "update_error"):
            return message, collected
    raise AssertionError("等待后台线程事件超时")


# ---------------------------------------------------------------------------
# 1. 配置键
# ---------------------------------------------------------------------------

class UpdateConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="update_cfg_")
        self.config_path = Path(self.tmpdir) / "config.json"
        self._saved_path = gui.CONFIG_PATH
        gui.CONFIG_PATH = self.config_path

    def tearDown(self):
        gui.CONFIG_PATH = self._saved_path
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _load(self, payload=None) -> dict:
        if payload is not None:
            self.config_path.write_text(json.dumps(payload, ensure_ascii=False),
                                        encoding="utf-8")
        app = object.__new__(gui.VideoApp)
        app._startup_notes = []
        return gui.VideoApp._load_config(app)

    def test_default_config_keys(self):
        self.assertEqual(gui.DEFAULT_CONFIG.get("update_url"), updater.GITHUB_UPDATE_URL)
        self.assertIs(gui.DEFAULT_CONFIG.get("update_auto_check"), True)
        self.assertEqual(gui.DEFAULT_CONFIG.get("update_last_check_ts"), 0.0)
        self.assertEqual(gui.DEFAULT_CONFIG.get("network_proxy"), "")
        self.assertIs(gui.DEFAULT_CONFIG.get("close_to_tray"), True)

    def test_missing_keys_use_defaults(self):
        for payload in (None, {}, {"theme": "light"}):
            cfg = self._load(payload)
            self.assertEqual(cfg["update_url"], updater.GITHUB_UPDATE_URL, repr(payload))
            self.assertIs(cfg["update_auto_check"], True, repr(payload))
            self.assertEqual(cfg["update_last_check_ts"], 0.0, repr(payload))
            self.assertEqual(cfg["network_proxy"], "", repr(payload))
            self.assertIs(cfg["close_to_tray"], True, repr(payload))

    def test_explicit_values_kept(self):
        cfg = self._load({"update_url": "  " + URL + "  ",
                          "update_auto_check": False,
                          "update_last_check_ts": 1700000000,
                          "network_proxy": "  " + PROXY + " ",
                          "close_to_tray": False})
        self.assertEqual(cfg["update_url"], URL)
        self.assertIs(cfg["update_auto_check"], False)
        self.assertEqual(cfg["update_last_check_ts"], 1700000000.0)
        self.assertEqual(cfg["network_proxy"], PROXY)
        self.assertIs(cfg["close_to_tray"], False)
        self.assertEqual(self._load({"update_url": " "})["update_url"], "")

    def test_bad_values_fall_back(self):
        for value in (123, None, [], {}, True):
            cfg = self._load({"update_url": value})
            self.assertEqual(cfg["update_url"], updater.GITHUB_UPDATE_URL, repr(value))
        for value in ("no", 0, 1, None, [], {}):
            cfg = self._load({"update_auto_check": value})
            self.assertIs(cfg["update_auto_check"], True, repr(value))
        for value in ("坏值", -5, None, [], {}):
            cfg = self._load({"update_last_check_ts": value})
            self.assertEqual(cfg["update_last_check_ts"], 0.0, repr(value))
        for value in (123, None, [], {}):
            cfg = self._load({"network_proxy": value})
            self.assertEqual(cfg["network_proxy"], "", repr(value))

    def test_save_then_load_roundtrip(self):
        app = object.__new__(gui.VideoApp)
        app._log = lambda _message: None
        app._theme_mode = "system"
        app._cfg_geometry = ""
        app._cfg_sash = 0
        app.var_update_url = _FakeVar(URL)
        app.var_update_auto = _FakeVar(False)
        app.var_network_proxy = _FakeVar(PROXY)
        app.var_close_to_tray = _FakeVar(False)
        app._update_last_check_ts = 1700000000.0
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
        app._read_rules_url = lambda: ""
        app._read_rules_auto = lambda: True
        gui.VideoApp._save_config(app, quiet=True)

        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["update_url"], URL)
        self.assertIs(saved["update_auto_check"], False)
        self.assertEqual(saved["update_last_check_ts"], 1700000000.0)
        self.assertEqual(saved["network_proxy"], PROXY)
        self.assertIs(saved["close_to_tray"], False)

        loaded = self._load()
        self.assertEqual(loaded["update_url"], URL)
        self.assertIs(loaded["update_auto_check"], False)
        self.assertEqual(loaded["network_proxy"], PROXY)


# ---------------------------------------------------------------------------
# 2. 检查 / 下载 / 安装分支（mock 网络，不碰 Tk）
# ---------------------------------------------------------------------------

class UpdateFlowTest(unittest.TestCase):
    def _run_check(self, app, result, manual=True, skip=()):
        with mock.patch.object(updater, "check_for_update",
                               return_value=result) as check:
            started = gui.VideoApp._start_update_check(app, manual=manual)
            self.assertTrue(started, "应真的启动后台检查线程")
            event, progress = _wait_updates(app)
            gui.VideoApp._handle_message(app, event)
        return check, event, progress

    def test_check_latest_logs_and_updates_status(self):
        app = _app_with_url()
        check, _event, _p = self._run_check(app, (None, ""))
        self.assertFalse(app._update_check_pending)
        self.assertTrue(any("已是最新版本" in line for line in app.logs))
        self.assertIn("已是最新", app.var_update_status.get())
        self.assertGreater(app._update_last_check_ts, 0.0)
        args, kwargs = check.call_args
        self.assertEqual(args[0], gui._app_version())
        self.assertEqual(args[1], URL)
        self.assertIsNone(kwargs.get("proxy"))

    def test_check_failure_is_silent_and_does_not_crash(self):
        app = _app_with_url()
        with mock.patch.object(gui.messagebox, "showerror") as showerror, \
                mock.patch.object(gui.messagebox, "showinfo") as showinfo, \
                mock.patch.object(gui.messagebox, "askyesno") as askyesno:
            self._run_check(app, (None, "网络请求失败：timed out"))
        self.assertFalse(app._update_check_pending)
        self.assertTrue(any("检查更新失败" in line and "timed out" in line
                            for line in app.logs))
        self.assertIn("检查失败", app.var_update_status.get())
        showerror.assert_not_called()
        showinfo.assert_not_called()
        askyesno.assert_not_called()

    def test_new_version_cancel_does_not_download(self):
        app = _app_with_url()
        with mock.patch.object(gui.messagebox, "askyesno",
                               return_value=False) as askyesno, \
                mock.patch.object(updater, "download_update") as download:
            self._run_check(app, (NEW_INFO, ""))
        askyesno.assert_called_once()
        self.assertEqual(askyesno.call_args.kwargs.get("default"),
                         gui.messagebox.NO, "确认框默认应为「否」")
        self.assertIn("2.11.0", askyesno.call_args[0][1])
        download.assert_not_called()
        self.assertTrue(any("暂不更新" in line for line in app.logs))
        self.assertIn("未下载", app.var_update_status.get())
        self.assertGreater(app._update_last_check_ts, 0.0)

    def test_confirm_download_install_success(self):
        app = _app_with_url()
        app.var_network_proxy.set(PROXY)
        with mock.patch.object(gui.messagebox, "askyesno",
                               side_effect=[True, True]) as askyesno, \
                mock.patch.object(gui.messagebox, "showinfo") as showinfo, \
                mock.patch.object(updater, "download_update",
                                  return_value=DOWNLOADED) as download, \
                mock.patch.object(updater, "is_installed",
                                  return_value=True), \
                mock.patch.object(updater, "launch_installer",
                                  return_value="") as launch:
            check, _event, _p = self._run_check(app, (NEW_INFO, ""))
            downloaded, _collected = _wait_updates(app)
            self.assertEqual(downloaded[0], "update_downloaded")
            gui.VideoApp._handle_message(app, downloaded)
            self.assertEqual(askyesno.call_count, 2, "下载确认 + 安装确认")
        # 下载参数：目录在 data/updates，进度回调 + 代理都传了
        args, kwargs = download.call_args
        self.assertEqual(args[0], NEW_INFO)
        self.assertEqual(Path(args[1]), Path(gui.DATA_DIR) / "updates")
        self.assertTrue(callable(kwargs.get("progress_cb")))
        self.assertEqual(kwargs.get("proxy"), PROXY)
        self.assertEqual(check.call_args.kwargs.get("proxy"), PROXY)
        launch.assert_called_once_with(str(DOWNLOADED))
        self.assertIs(app._force_quit, True)
        self.assertEqual(app._on_close_calls, 1)
        self.assertTrue(any("已启动安装程序" in line for line in app.logs))
        showinfo.assert_not_called()

    def test_check_passes_configured_proxy(self):
        app = _app_with_url()
        app.var_network_proxy.set(PROXY)
        check, _e, _p = self._run_check(app, (None, ""))
        self.assertEqual(check.call_args.kwargs.get("proxy"), PROXY)

    def test_verified_download_cleans_old_packages_and_keeps_current(self):
        app = _app_with_url()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            updates_dir = data_dir / "updates"
            updates_dir.mkdir()
            current = updates_dir / "视频号采集器_Setup_v2.11.0.exe"
            older = updates_dir / "视频号采集器_Setup_v2.10.0.exe"
            newer = updates_dir / "视频号采集器_Setup_v2.12.0.exe"
            for stamp, package in enumerate((current, older, newer), 1000):
                package.write_bytes(b"fixture")
                os.utime(package, (stamp, stamp))
            other_file = updates_dir / "notes.txt"
            other_file.touch()

            with (
                mock.patch.object(gui, "DATA_DIR", data_dir),
                mock.patch.object(updater, "download_update", return_value=current),
            ):
                self.assertTrue(app._start_update_download(NEW_INFO))
                self.assertEqual(_wait_event(app),
                                 ("update_downloaded", str(current), NEW_INFO))

            self.assertEqual(set(updates_dir.iterdir()),
                             {current, newer, other_file})

    def test_download_failure_only_logs(self):
        app = _app_with_url()
        with mock.patch.object(gui.messagebox, "askyesno",
                               return_value=True), \
                mock.patch.object(gui.messagebox, "showerror") as showerror, \
                mock.patch.object(updater, "download_update",
                                  side_effect=RuntimeError("sha256 校验失败")):
            _check, event, _p = self._run_check(app, (NEW_INFO, ""))
            # _start_update_download 已起线程；等下载失败事件
            error_event, _collected = _wait_updates(app)
            self.assertEqual(error_event[0], "update_error")
            gui.VideoApp._handle_message(app, error_event)
        self.assertFalse(app._update_download_pending)
        self.assertIsNone(app._update_progress_pct)
        self.assertTrue(any("更新包下载失败" in line and "sha256" in line
                            for line in app.logs))
        self.assertIn("下载失败", app.var_update_status.get())
        showerror.assert_not_called()

    def test_green_version_prompts_path_and_opens_folder(self):
        app = _app_with_url()
        shown = []
        app._open_update_folder = lambda path: shown.append(str(path))
        with mock.patch.object(gui.messagebox, "askyesno",
                               return_value=True), \
                mock.patch.object(gui.messagebox, "showinfo") as showinfo, \
                mock.patch.object(updater, "download_update",
                                  return_value=DOWNLOADED), \
                mock.patch.object(updater, "is_installed",
                                  return_value=False), \
                mock.patch.object(updater, "launch_installer") as launch:
            _check, _event, _p = self._run_check(app, (NEW_INFO, ""))
            downloaded, _collected = _wait_updates(app)
            gui.VideoApp._handle_message(app, downloaded)
        showinfo.assert_called_once()
        self.assertIn(str(DOWNLOADED), showinfo.call_args[0][1])
        self.assertEqual(shown, [str(DOWNLOADED)], "绿色版应打开安装包所在文件夹")
        launch.assert_not_called()
        self.assertIs(app._force_quit, False)
        self.assertTrue(any("绿色版" in line for line in app.logs))

    def test_portable_zip_prompts_to_extract_even_on_installed_copy(self):
        app = _app_with_url()
        app._open_update_folder = mock.Mock()
        path = DOWNLOADED.with_suffix(".zip")
        info = updater.UpdateInfo("2.11.0", URL, "a" * 64, portable=True)
        with (
            mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask,
            mock.patch.object(gui.messagebox, "showinfo") as show,
            mock.patch.object(updater, "download_update", return_value=path),
            mock.patch.object(updater, "is_installed", return_value=True) as installed,
            mock.patch.object(updater, "launch_installer") as launch,
        ):
            self._run_check(app, (info, ""))
            downloaded, _ = _wait_updates(app)
            gui.VideoApp._handle_message(app, downloaded)

        ask.assert_called_once()
        self.assertIn("下载 Windows x64 绿色版", ask.call_args.args[1])
        self.assertIn("解压", show.call_args.args[1])
        app._open_update_folder.assert_called_once_with(str(path))
        installed.assert_not_called()
        launch.assert_not_called()
        self.assertFalse(app._force_quit)

    def test_progress_event_updates_bottom_bar(self):
        app = _app_with_url()
        app._handle_message(("update_progress", 42, ""))
        self.assertEqual(app._update_progress_pct, 42)
        self.assertIn("42", app.var_current.get())
        self.assertEqual(app.progress_values[-1], 42)
        self.assertIn("42", app.var_update_status.get())

    def test_bad_progress_value_is_clamped(self):
        app = _app_with_url()
        app._handle_message(("update_progress", "坏值", ""))
        self.assertEqual(app._update_progress_pct, 0)
        app._handle_message(("update_progress", 999, ""))
        self.assertEqual(app._update_progress_pct, 100)

    def test_install_failure_restores_state(self):
        app = _app_with_url()
        with mock.patch.object(updater, "launch_installer",
                               return_value="权限不足") as launch, \
                mock.patch.object(gui.messagebox, "showerror") as showerror:
            ok = gui.VideoApp._install_update(app, str(DOWNLOADED))
        self.assertFalse(ok)
        launch.assert_called_once()
        showerror.assert_called_once()
        self.assertIs(app._force_quit, False)
        self.assertEqual(app._on_close_calls, 0)
        self.assertTrue(any("启动安装程序失败" in line for line in app.logs))

    def test_install_success_exits_program(self):
        app = _app_with_url()
        with mock.patch.object(updater, "launch_installer", return_value=""), \
                mock.patch.object(gui.messagebox, "showerror") as showerror:
            ok = gui.VideoApp._install_update(app, str(DOWNLOADED))
        self.assertTrue(ok)
        self.assertIs(app._force_quit, True)
        self.assertEqual(app._on_close_calls, 1)
        showerror.assert_not_called()

    def test_confirm_dialog_default_no(self):
        app = _app_with_url()
        with mock.patch.object(gui.messagebox, "askyesno",
                               return_value=False) as askyesno:
            self.assertFalse(gui.VideoApp._confirm_update_download(app,
                                                                   NEW_INFO))
        self.assertEqual(askyesno.call_args.kwargs.get("default"),
                         gui.messagebox.NO)


class UpdateTriggerTest(unittest.TestCase):
    def test_manual_check_without_url(self):
        app = _new_app()
        with mock.patch.object(updater, "check_for_update") as check:
            self.assertFalse(gui.VideoApp._start_update_check(app, manual=True))
        check.assert_not_called()
        self.assertTrue(any("未配置更新清单地址" in line for line in app.logs))
        self.assertIn("未配置", app.var_update_status.get())

    def test_auto_check_respects_daily_throttle(self):
        app = _app_with_url()
        app._update_last_check_ts = time.time() - 60
        with mock.patch.object(updater, "check_for_update") as check:
            self.assertFalse(gui.VideoApp._start_update_check(app, manual=False))
        check.assert_not_called()
        self.assertTrue(any("24 小时" in line for line in app.logs))

    def test_manual_check_bypasses_throttle(self):
        app = _app_with_url()
        app._update_last_check_ts = time.time() - 60
        with mock.patch.object(updater, "check_for_update",
                               return_value=(None, "")):
            self.assertTrue(gui.VideoApp._start_update_check(app, manual=True))
            _wait_updates(app)

    def test_auto_check_runs_when_last_check_is_old(self):
        app = _app_with_url()
        app._update_last_check_ts = time.time() - 2 * 86400
        with mock.patch.object(updater, "check_for_update",
                               return_value=(None, "")):
            self.assertTrue(gui.VideoApp._start_update_check(app, manual=False))
            _wait_updates(app)

    def test_pending_guard_blocks_duplicate_check(self):
        app = _app_with_url()
        app._update_check_pending = True
        with mock.patch.object(updater, "check_for_update") as check:
            self.assertFalse(gui.VideoApp._start_update_check(app, manual=True))
        check.assert_not_called()
        self.assertTrue(any("正在进行中" in line for line in app.logs))

    def test_auto_update_check_respects_disabled_setting(self):
        app = _app_with_url()
        app.var_update_auto.set(False)
        with mock.patch.object(gui.VideoApp, "_start_update_check") as start:
            gui.VideoApp._auto_update_check(app)
        start.assert_not_called()

    def test_auto_update_check_without_url_logs_and_skips(self):
        app = _new_app()
        with mock.patch.object(gui.VideoApp, "_start_update_check") as start:
            gui.VideoApp._auto_update_check(app)
        start.assert_not_called()
        self.assertTrue(any("自动更新：未配置更新清单地址" in line
                            for line in app.logs))

    def test_auto_update_check_starts_background_check(self):
        app = _app_with_url()
        with mock.patch.object(gui.VideoApp, "_start_update_check") as start:
            gui.VideoApp._auto_update_check(app)
        start.assert_called_once_with(manual=False)

    def test_handle_message_routes_update_events(self):
        app = _new_app()
        with mock.patch.object(gui.VideoApp, "_on_update_result") as handler:
            app._handle_message(("update", NEW_INFO, "错误"))
        handler.assert_called_once_with(NEW_INFO, "错误")

    def test_update_status_label_reflects_last_check(self):
        app = _new_app()
        app._update_last_check_ts = 1700000000.0
        app._set_update_status("已是最新版本")
        text = app.var_update_status.get()
        self.assertIn("上次检查", text)
        self.assertIn("已是最新版本", text)


# ---------------------------------------------------------------------------
# 3. 设置对话框 / 启动定时器（隐藏 Tk，不落真实数据）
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


def _iter_widgets(widget):
    stack = [widget]
    while stack:
        current = stack.pop()
        yield current
        try:
            stack.extend(current.winfo_children())
        except Exception:  # noqa: BLE001
            continue


class UpdateSettingsGuiTest(unittest.TestCase):
    _GLOBAL_NAMES = ("DATA_DIR", "CONFIG_PATH", "DB_PATH", "DEFAULT_OUT_DIR",
                     "DEFAULT_CONFIG")

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="update_gui_")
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
        self.app = gui.VideoApp(self.root)
        self._cancel_timer()
        for _ in range(3):
            try:
                self.root.update()
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.01)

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

    def _cancel_timer(self) -> None:
        timer = getattr(self.app, "_update_auto_after_id", None)
        if timer:
            try:
                self.root.after_cancel(timer)
            except Exception:  # noqa: BLE001
                pass
            self.app._update_auto_after_id = None

    def _widgets(self):
        self.app._open_settings()
        for _ in range(3):
            try:
                self.root.update()
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.01)
        win = self.app._settings_win
        self.assertIsNotNone(win)
        return list(_iter_widgets(win))

    def test_default_update_vars(self):
        self.assertEqual(self.app.var_update_url.get(), updater.GITHUB_UPDATE_URL)
        self.assertIs(self.app.var_update_auto.get(), True)
        self.assertEqual(self.app._update_last_check_ts, 0.0)
        self.assertEqual(self.app.var_network_proxy.get(), "")
        self.assertIn("尚未检查", self.app.var_update_status.get())

    def test_startup_schedules_auto_update_check(self):
        self.assertIsNone(self.app._update_auto_after_id,
                          "setUp 已取消定时器")
        self.app._schedule_auto_update_check()
        self.assertIsNotNone(self.app._update_auto_after_id,
                             "启动后应安排约 3 秒的自动检查")
        self.assertTrue(hasattr(self.root, "after"))
        self._cancel_timer()

    def test_auto_check_not_scheduled_when_disabled(self):
        self.app._update_auto = False
        self.app._schedule_auto_update_check()
        self.assertIsNone(self.app._update_auto_after_id)

    def test_settings_has_update_and_proxy_group(self):
        widgets = self._widgets()
        entries = [w for w in widgets
                   if w.winfo_class() == "TEntry"
                   and str(w.cget("textvariable")) == str(self.app.var_update_url)]
        self.assertEqual(len(entries), 1, "应有更新清单地址输入框")
        proxies = [w for w in widgets
                   if w.winfo_class() == "TEntry"
                   and str(w.cget("textvariable")) == str(
                       self.app.var_network_proxy)]
        self.assertEqual(len(proxies), 1, "应有网络代理输入框")
        checkboxes = [w for w in widgets
                      if w.winfo_class() == "TCheckbutton"
                      and str(w.cget("variable")) == str(self.app.var_update_auto)]
        self.assertEqual(len(checkboxes), 1)
        self.assertIn("每天一次", str(checkboxes[0].cget("text")))
        buttons = [w for w in widgets
                   if w.winfo_class() == "TButton"
                   and str(w.cget("text")) == "立即检查更新"]
        self.assertEqual(len(buttons), 1, "应有「立即检查更新」按钮")
        labels = [str(w.cget("text")) for w in widgets
                  if w.winfo_class() == "TLabel"]
        self.assertTrue(any("关于 / 更新" in text for text in labels))
        self.assertTrue(any("当前版本" in text and gui._app_version() in text
                            for text in labels))
        self.assertTrue(any("网络代理" in text for text in labels),
                        "应有网络代理标签")
        self.assertTrue(any("http://127.0.0.1" in text for text in labels),
                        "应注明代理示例 http://127.0.0.1")

    def test_check_button_starts_background_check(self):
        widgets = self._widgets()
        buttons = [w for w in widgets
                   if w.winfo_class() == "TButton"
                   and str(w.cget("text")) == "立即检查更新"]
        with mock.patch.object(gui.VideoApp, "_start_update_check") as start:
            buttons[0].invoke()
        start.assert_called_once_with(manual=True)

    def test_save_settings_persists_new_keys(self):
        self.app.var_update_url.set(URL)
        self.app.var_update_auto.set(False)
        self.app.var_network_proxy.set(PROXY)
        self.app.var_close_to_tray.set(False)
        self.app._apply_update_settings()
        self.app._apply_network_proxy()
        self.app._apply_close_to_tray()
        self.app._save_config(quiet=True)
        saved = json.loads(gui.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["update_url"], URL)
        self.assertIs(saved["update_auto_check"], False)
        self.assertEqual(saved["network_proxy"], PROXY)
        self.assertIs(saved["close_to_tray"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
