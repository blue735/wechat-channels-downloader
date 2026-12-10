#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.10.0 W3：系统托盘（wechat_dl/tray.py）与 GUI 接线单元测试。

不真正创建托盘图标：
* ``TrayIcon`` 的失败路径全部 mock（平台判断 / Win32 加载 / 后台线程启动）；
* GUI 用例注入假 ``TrayIcon``，隐藏窗口启动时只验证「不创建」，不碰真实托盘；
* Tk 不可用时 GUI 用例自动 skipTest。

数据目录 / 配置 / 数据库 / 输出目录全部使用临时目录，不写项目 data/。
"""
import json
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

from wechat_dl import gui, tray  # noqa: E402
from wechat_dl import paths as paths_mod  # noqa: E402
from wechat_dl.tray import TrayIcon  # noqa: E402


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
    """测试里不初始化文件日志，避免写真实 data/logs。"""
    self._file_logger = None
    self._redact = None


def _iter_widgets(widget):
    stack = [widget]
    while stack:
        current = stack.pop()
        yield current
        try:
            stack.extend(current.winfo_children())
        except Exception:  # noqa: BLE001 - 控件销毁时忽略
            continue


class _FakeTray:
    """TrayIcon 的最小替身：记录 start/stop/notify 调用，不碰 Win32。"""

    def __init__(self, alive: bool = True):
        self.alive = bool(alive)
        self.start_calls = 0
        self.stop_calls = 0
        self.notified: list[tuple[str, str]] = []
        self.on_action = None

    def start(self, on_action=None) -> bool:
        self.start_calls += 1
        self.on_action = on_action
        self.alive = True
        return True

    def stop(self) -> None:
        self.stop_calls += 1
        self.alive = False

    def is_alive(self) -> bool:
        return self.alive

    def notify(self, title, message) -> bool:
        self.notified.append((str(title), str(message)))
        return True


# ---------------------------------------------------------------------------
# 1. tray.py 纯逻辑（不创建图标）
# ---------------------------------------------------------------------------

class TrayModuleTest(unittest.TestCase):
    def tearDown(self):
        # 保证失败路径没有遗留后台线程（正常全部 mock 掉了）
        self.assertFalse(TrayIcon().is_alive())

    def test_is_supported_matches_platform(self):
        self.assertEqual(tray.is_supported(), sys.platform == "win32")

    def test_action_for_mouse_event(self):
        self.assertEqual(tray.action_for_mouse_event(tray.WM_LBUTTONDBLCLK),
                         "show", "双击托盘图标 = 显示窗口")
        self.assertEqual(tray.action_for_mouse_event(tray.WM_LBUTTONUP), "")
        self.assertEqual(tray.action_for_mouse_event(None), "")
        self.assertEqual(tray.action_for_mouse_event("坏值"), "")

    def test_menu_layout_has_four_actions(self):
        labels = [label for _cmd, _action, label in tray.MENU_LAYOUT
                  if label]
        self.assertEqual(labels, ["显示窗口", "开始监听", "停止监听", "退出"])
        self.assertIn(None, [cmd for cmd, _a, _l in tray.MENU_LAYOUT],
                      "菜单里应有分隔线")
        self.assertEqual(tray.ACTION_FOR_COMMAND[tray.ID_SHOW], "show")
        self.assertEqual(tray.ACTION_FOR_COMMAND[tray.ID_START], "start")
        self.assertEqual(tray.ACTION_FOR_COMMAND[tray.ID_STOP], "stop")
        self.assertEqual(tray.ACTION_FOR_COMMAND[tray.ID_EXIT], "exit")

    def test_start_returns_false_on_non_windows(self):
        with mock.patch.object(tray.sys, "platform", "linux"):
            icon = TrayIcon()
            icon.START_TIMEOUT = 0.1
            self.assertFalse(icon.start(lambda _a: None))
            self.assertFalse(icon.is_alive())

    def test_start_returns_false_when_win32_load_fails(self):
        with mock.patch.object(tray.sys, "platform", "win32"), \
                mock.patch.object(tray, "_load",
                                  side_effect=OSError("user32 不可用")):
            icon = TrayIcon()
            icon.START_TIMEOUT = 0.3
            self.assertFalse(icon.start(lambda _a: None),
                             "加载 Win32 失败时 start 必须返回 False，不能抛")
            self.assertFalse(icon.is_alive())

    def test_start_returns_false_when_thread_fails(self):
        with mock.patch.object(tray.sys, "platform", "win32"), \
                mock.patch.object(TrayIcon, "_run",
                                  side_effect=RuntimeError("故意失败")):
            icon = TrayIcon()
            icon.START_TIMEOUT = 0.3
            self.assertFalse(icon.start(lambda _a: None))

    def test_start_is_idempotent_when_already_alive(self):
        icon = TrayIcon()
        icon._alive = True
        icon._thread = mock.Mock()
        icon._thread.is_alive.return_value = True
        try:
            self.assertTrue(icon.start(lambda _a: None))
        finally:
            icon._thread = None
            icon._alive = False

    def test_dispatch_maps_actions_to_callback(self):
        received: list[str] = []
        icon = TrayIcon()
        icon._on_action = received.append
        for action in ("show", "start", "stop", "exit", " SHOW "):
            icon._dispatch(action)
        self.assertEqual(received, ["show", "start", "stop", "exit", "show"])

    def test_dispatch_ignores_unknown_and_callback_errors(self):
        received: list[str] = []
        icon = TrayIcon()
        icon._on_action = received.append
        icon._dispatch("unknown")
        icon._dispatch("")
        icon._dispatch(None)
        self.assertEqual(received, [], "未知动作不应回调")

        def boom(_action):
            raise RuntimeError("回调坏了")

        icon._on_action = boom
        icon._dispatch("show")      # 不应抛异常
        icon._on_action = None
        icon._dispatch("show")      # 没有回调也不应抛

    def test_stop_is_safe_without_start(self):
        icon = TrayIcon()
        icon.stop()
        icon.stop()
        self.assertFalse(icon.is_alive())

    def test_notify_returns_false_without_start(self):
        self.assertFalse(TrayIcon().notify("标题", "内容"))

    def test_notify_returns_false_when_internal_state_missing(self):
        icon = TrayIcon()
        icon._alive = True
        icon._thread = mock.Mock()
        icon._thread.is_alive.return_value = True
        try:
            self.assertFalse(icon.notify("标题", "内容"))
        finally:
            icon._thread = None
            icon._alive = False

    def test_icon_path_prefers_app_root(self):
        with tempfile.TemporaryDirectory(prefix="tray_icon_") as tmp:
            icon_file = Path(tmp) / "app.ico"
            icon_file.write_bytes(b"fake-ico")
            with mock.patch.object(paths_mod, "app_root",
                                   return_value=Path(tmp)), \
                    mock.patch.object(paths_mod, "data_dir",
                                      return_value=Path(tmp) / "data"):
                found = tray.icon_path()
            self.assertEqual(found, icon_file)


# ---------------------------------------------------------------------------
# 2. GUI 接线（隐藏窗口，不创建真实托盘图标）
# ---------------------------------------------------------------------------

class _GuiTestBase(unittest.TestCase):
    _GLOBAL_NAMES = ("DATA_DIR", "CONFIG_PATH", "DB_PATH", "DEFAULT_OUT_DIR",
                     "DEFAULT_CONFIG")

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tray_gui_")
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
            self._cleanup_setup()
            self.skipTest(reason)
        self.app = gui.VideoApp(self.root)
        self._cancel_update_timer()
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

    def _cleanup_setup(self) -> None:
        try:
            self._logger_patch.stop()
        except Exception:  # noqa: BLE001
            pass
        for name, value in getattr(self, "_saved_globals", {}).items():
            setattr(gui, name, value)
        shutil.rmtree(getattr(self, "tmpdir", ""), ignore_errors=True)

    def _cancel_update_timer(self) -> None:
        timer = getattr(self.app, "_update_auto_after_id", None)
        if timer:
            try:
                self.root.after_cancel(timer)
            except Exception:  # noqa: BLE001
                pass
            self.app._update_auto_after_id = None

    def _pump(self, times: int = 3) -> None:
        for _ in range(times):
            try:
                self.root.update()
            except Exception:  # noqa: BLE001
                return
            time.sleep(0.01)

    def _pump_until(self, predicate, timeout: float = 2.0) -> bool:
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

    def _drain_events(self) -> list[tuple]:
        messages = []
        while True:
            try:
                messages.append(self.app.events.get_nowait())
            except queue.Empty:
                return messages

    def _log_text(self) -> str:
        return self.app.txt_log.get("1.0", "end")

    def _settings_widgets(self):
        self.app._open_settings()
        self._pump()
        win = self.app._settings_win
        self.assertIsNotNone(win, "设置窗口应已创建")
        return list(_iter_widgets(win))


class TrayGuiWiringTest(_GuiTestBase):
    def test_hidden_window_start_does_not_create_real_tray(self):
        # 隐藏窗口（测试/冒烟）启动时不应真的去创建系统托盘图标
        self.assertIsNone(self.app._tray)
        self.assertTrue(any("未开始监听" in line for line in
                            self._log_text().splitlines()))

    def test_default_close_to_tray_enabled(self):
        self.assertIs(gui.DEFAULT_CONFIG.get("close_to_tray"), True)
        self.assertTrue(self.app._close_to_tray)
        self.assertIs(self.app.var_close_to_tray.get(), True)

    def test_tray_callback_only_posts_event(self):
        # 托盘线程回调只投递事件字符串，不碰 tkinter
        self.app._on_tray_action("show")
        self.assertEqual(self.app.events.get_nowait(), ("tray", "show", ""))
        self.app._on_tray_action(None)
        self.assertEqual(self.app.events.get_nowait(), ("tray", "", ""))

    def test_handle_message_show(self):
        with mock.patch.object(self.app, "_restore_from_tray") as restore:
            self.app.events.put(("tray", "show", ""))
            self.assertTrue(self._pump_until(lambda: restore.called))
        restore.assert_called_once()

    def test_handle_message_start(self):
        self.app._listening = False
        with mock.patch.object(self.app, "_start_listen") as start:
            self.app.events.put(("tray", "start", ""))
            self.assertTrue(self._pump_until(lambda: start.called))
        start.assert_called_once()

    def test_handle_message_stop(self):
        self.app._listening = True
        with mock.patch.object(self.app, "_stop_listen") as stop:
            self.app.events.put(("tray", "stop", ""))
            self.assertTrue(self._pump_until(lambda: stop.called))
        stop.assert_called_once()

    def test_handle_message_exit_sets_force_quit(self):
        with mock.patch.object(self.app, "_on_close") as on_close:
            self.app.events.put(("tray", "exit", ""))
            self.assertTrue(self._pump_until(lambda: on_close.called))
        self.assertIs(self.app._force_quit, True)
        on_close.assert_called_once()

    def test_handle_message_unknown_action_is_safe(self):
        self.app._handle_message(("tray", "什么鬼", ""))
        self.assertFalse(self.app._closing)

    def test_restore_from_tray_calls_window_api(self):
        with mock.patch.object(self.app.root, "deiconify") as deiconify, \
                mock.patch.object(self.app.root, "state") as state, \
                mock.patch.object(self.app.root, "lift") as lift, \
                mock.patch.object(self.app.root, "focus_force") as focus:
            self.app._restore_from_tray()
        deiconify.assert_called_once()
        state.assert_called_once_with("normal")
        lift.assert_called_once()
        focus.assert_called_once()

    def test_init_tray_success_and_idempotent(self):
        fake = _FakeTray()
        with mock.patch.object(tray, "TrayIcon", return_value=fake) as cls:
            self.assertTrue(self.app._init_tray())
        self.assertIs(self.app._tray, fake)
        self.assertEqual(fake.start_calls, 1)
        self.assertEqual(fake.on_action, self.app._on_tray_action,
                         "托盘回调应绑定到 GUI 的 _on_tray_action")
        # 已存活时再次初始化不应重复 start
        with mock.patch.object(tray, "TrayIcon", return_value=fake):
            self.assertTrue(self.app._init_tray())
        self.assertEqual(fake.start_calls, 1)

    def test_init_tray_failure_falls_back(self):
        fake = _FakeTray()
        fake.start = lambda on_action=None: False   # type: ignore[method-assign]
        with mock.patch.object(tray, "TrayIcon", return_value=fake):
            self.assertFalse(self.app._init_tray())
        self.assertIsNone(self.app._tray)
        self.assertIn("托盘不可用", self._log_text())

    def test_stop_tray_removes_icon(self):
        fake = _FakeTray()
        self.app._tray = fake
        self.app._stop_tray()
        self.assertEqual(fake.stop_calls, 1)
        self.assertIsNone(self.app._tray)
        self.app._stop_tray()          # 重复调用安全
        self.assertEqual(fake.stop_calls, 1)

    def test_schedule_tray_init_skips_hidden_window(self):
        with mock.patch.object(self.app, "_init_tray") as init:
            self.app._schedule_tray_init()      # root 已 withdraw
        init.assert_not_called()

    def test_schedule_tray_init_respects_direct_exit(self):
        self.app._close_to_tray = False
        with mock.patch.object(self.app, "_window_visible",
                               return_value=True), \
                mock.patch.object(self.app, "_init_tray") as init:
            self.app._schedule_tray_init()
        init.assert_not_called()

    def test_schedule_tray_init_visible_window(self):
        with mock.patch.object(self.app, "_window_visible",
                               return_value=True), \
                mock.patch.object(self.app, "_init_tray",
                                  return_value=True) as init:
            self.app._schedule_tray_init()
        init.assert_called_once()

    def test_close_hides_to_tray_and_keeps_listening(self):
        fake = _FakeTray()
        self.app._tray = fake
        self.app._listening = True
        with mock.patch.object(self.app, "_window_visible",
                               return_value=True), \
                mock.patch.object(self.app.root, "withdraw") as withdraw:
            self.app._on_close()
        withdraw.assert_called_once()
        self.assertFalse(self.app._closing, "关窗到托盘不应真正退出")
        self.assertTrue(self.app._listening, "关窗后监听应保持")
        self.assertEqual(len(fake.notified), 1, "首次最小化应有气泡提示")
        self.assertIn("仍在运行", fake.notified[0][0])
        # 再次关窗不再重复气泡
        with mock.patch.object(self.app, "_window_visible",
                               return_value=True), \
                mock.patch.object(self.app.root, "withdraw"):
            self.app._on_close()
        self.assertEqual(len(fake.notified), 1)
        # 托盘「退出」：_force_quit -> 真正退出并停止托盘
        self.app._force_quit = True
        self.app._on_close()
        self.assertTrue(self.app._closing)
        self.assertEqual(fake.stop_calls, 1)

    def test_close_hidden_window_exits_directly(self):
        # 冒烟/测试场景：窗口本来就隐藏，_on_close 必须走真实退出
        fake = _FakeTray()
        self.app._tray = fake
        self.app._on_close()
        self.assertTrue(self.app._closing)
        self.assertEqual(fake.stop_calls, 1)

    def test_close_without_tray_falls_back_to_exit(self):
        self.app._tray = None
        captured: list[str] = []
        self.app._log = captured.append
        with mock.patch.object(self.app, "_window_visible",
                               return_value=True), \
                mock.patch.object(self.app, "_init_tray",
                                  return_value=False):
            self.app._on_close()
        self.assertTrue(self.app._closing)
        self.assertTrue(any("直接退出" in str(line) for line in captured))

    def test_close_when_close_to_tray_disabled(self):
        self.app._close_to_tray = False
        fake = _FakeTray()
        self.app._tray = fake
        with mock.patch.object(self.app, "_window_visible",
                               return_value=True):
            self.app._on_close()
        self.assertTrue(self.app._closing)
        self.assertEqual(fake.stop_calls, 1)

    # ---- 设置对话框 ----

    def test_settings_has_close_to_tray_radios(self):
        widgets = self._settings_widgets()
        radios = [w for w in widgets
                  if w.winfo_class() == "TRadiobutton"
                  and str(w.cget("variable")) == str(self.app.var_close_to_tray)]
        texts = sorted(str(w.cget("text")) for w in radios)
        self.assertEqual(texts, ["最小化到托盘（继续监听）", "直接退出"],
                         "设置里应有「关闭窗口时」两个单选")
        labels = [str(w.cget("text")) for w in widgets
                  if w.winfo_class() == "TLabel"]
        self.assertTrue(any("关闭窗口时" in text for text in labels))
        self.app._close_settings()

    def test_apply_close_to_tray_disabled_saves_config(self):
        self.app.var_close_to_tray.set(False)
        self.app._apply_close_to_tray()
        self.assertFalse(self.app._close_to_tray)
        self.app._save_config(quiet=True)
        saved = json.loads(gui.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertIs(saved["close_to_tray"], False)

    def test_apply_close_to_tray_enabled_starts_tray(self):
        self.app.var_close_to_tray.set(True)
        fake = _FakeTray()
        with mock.patch.object(tray, "TrayIcon", return_value=fake):
            self.app._apply_close_to_tray()
        self.assertTrue(self.app._close_to_tray)
        self.assertIs(self.app._tray, fake)


if __name__ == "__main__":
    unittest.main(verbosity=2)
