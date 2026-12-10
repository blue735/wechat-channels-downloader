#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hotkey 单元测试：加速键解析 + 注册成功/失败降级。

不真正调用 RegisterHotKey、不依赖桌面会话：用 FakeUser32API + monkeypatch
模拟系统 API 的失败与成功两种路径，保证无桌面/无微信环境也能全绿。
"""
import queue
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import hotkey


class FakeUser32API:
    """模拟 user32 API：可控注册结果 + 可投递 WM_HOTKEY 消息。"""

    def __init__(self, register_ok=True, register_error=0):
        self.register_ok = register_ok
        self.register_error = register_error
        self.registered = []
        self.unregistered = []
        self.messages = queue.Queue()
        self.quit = threading.Event()
        self.prepared = False
        self.thread_id = 4242

    def current_thread_id(self):
        return self.thread_id

    def prepare_message_queue(self):
        self.prepared = True

    def register_hotkey(self, hotkey_id, modifiers, vk):
        self.registered.append((hotkey_id, modifiers, vk))
        return self.register_ok

    def unregister_hotkey(self, hotkey_id):
        self.unregistered.append(hotkey_id)
        return True

    def new_message(self):
        return types.SimpleNamespace(message=0, wParam=0)

    def get_message(self, message):
        while not self.quit.is_set():
            try:
                msg, wparam = self.messages.get(timeout=0.01)
            except queue.Empty:
                continue
            message.message = msg
            message.wParam = wparam
            return 1
        return 0

    def post_quit(self, thread_id):
        self.quit.set()
        return True

    def is_hotkey_message(self, message, hotkey_id):
        return (message.message == hotkey.WM_HOTKEY
                and message.wParam == hotkey_id)

    def last_error(self):
        return self.register_error


def _fake_env(fake):
    """同时 patch 平台判断与系统 API 加载，返回两个 patcher 上下文。"""
    return (
        mock.patch.object(hotkey, "_IS_WINDOWS", True),
        mock.patch.object(hotkey, "_get_api", return_value=fake),
    )


class ParseAcceleratorTest(unittest.TestCase):
    def test_constants_match_win32(self):
        self.assertEqual(hotkey.MOD_ALT, 1)
        self.assertEqual(hotkey.MOD_CONTROL, 2)
        self.assertEqual(hotkey.MOD_SHIFT, 4)
        self.assertEqual(hotkey.MOD_WIN, 8)
        self.assertEqual(hotkey.WM_HOTKEY, 0x0312)

    def test_default_combo_ctrl_alt_d(self):
        self.assertEqual(
            hotkey.parse_accelerator("ctrl+alt+d"),
            (hotkey.MOD_CONTROL | hotkey.MOD_ALT, ord("D")),
        )

    def test_case_and_spaces_are_ignored(self):
        expected = (hotkey.MOD_CONTROL | hotkey.MOD_ALT, ord("D"))
        for text in ("CTRL+ALT+D", "Ctrl + Alt + D", "  ctrl +alt+ d  "):
            with self.subTest(text=text):
                self.assertEqual(hotkey.parse_accelerator(text), expected)

    def test_win_shift_f12(self):
        modifiers, vk = hotkey.parse_accelerator("win+shift+f12")
        self.assertEqual(modifiers, hotkey.MOD_WIN | hotkey.MOD_SHIFT)
        self.assertEqual(vk, 0x7B)  # VK_F12

    def test_function_key_without_modifier(self):
        self.assertEqual(hotkey.parse_accelerator("f1"), (0, 0x70))
        self.assertEqual(hotkey.parse_accelerator("F5"), (0, 0x74))

    def test_digit_and_all_modifiers(self):
        modifiers, vk = hotkey.parse_accelerator("ctrl+alt+shift+win+1")
        self.assertEqual(modifiers, 1 | 2 | 4 | 8)
        self.assertEqual(vk, ord("1"))

    def test_invalid_expressions_raise_value_error(self):
        for text in ("", "   ", "ctrl+alt", "ctrl+alt+d+e", "ctrl+f13",
                     "ctrl+", "+d", "d+ctrl", "ctrl+ctrl+d", "ctrl+alt+space",
                     "ctrl+alt+", "ctrl++d", "新增键+d"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    hotkey.parse_accelerator(text)

    def test_non_string_input_raises_value_error(self):
        for value in (None, 123, b"ctrl+alt+d", ["ctrl", "alt", "d"]):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    hotkey.parse_accelerator(value)


class RegisterFailureTest(unittest.TestCase):
    def test_register_failure_calls_on_error_and_returns_none(self):
        fake = FakeUser32API(register_ok=False,
                             register_error=hotkey.ERROR_HOTKEY_ALREADY_REGISTERED)
        errors = []
        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api:
            handle = hotkey.register(lambda: None, "ctrl+alt+d",
                                     on_error=errors.append)
        self.assertIsNone(handle)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("占用", errors[0])
        # 仍然尝试过注册，且参数正确
        self.assertEqual(len(fake.registered), 1)
        self.assertEqual(fake.registered[0][1:],
                         (hotkey.MOD_CONTROL | hotkey.MOD_ALT, ord("D")))

    def test_register_failure_without_on_error_does_not_raise(self):
        fake = FakeUser32API(register_ok=False, register_error=87)
        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api:
            handle = hotkey.register(lambda: None)  # 不传 on_error
        self.assertIsNone(handle)

    def test_unknown_error_code_is_included_in_message(self):
        fake = FakeUser32API(register_ok=False, register_error=87)
        errors = []
        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api:
            hotkey.register(lambda: None, on_error=errors.append)
        self.assertIn("87", errors[0])

    def test_invalid_accelerator_does_not_touch_system_api(self):
        api_factory = mock.Mock(side_effect=AssertionError("不该调用系统 API"))
        errors = []
        with mock.patch.object(hotkey, "_IS_WINDOWS", True), \
                mock.patch.object(hotkey, "_get_api", api_factory):
            handle = hotkey.register(lambda: None, "ctrl+hyper+d",
                                     on_error=errors.append)
        self.assertIsNone(handle)
        self.assertFalse(api_factory.called)
        self.assertEqual(len(errors), 1)
        self.assertIn("配置无效", errors[0])

    def test_non_windows_reports_error_without_loading_api(self):
        api_factory = mock.Mock()
        errors = []
        with mock.patch.object(hotkey, "_IS_WINDOWS", False), \
                mock.patch.object(hotkey, "_get_api", api_factory):
            handle = hotkey.register(lambda: None, on_error=errors.append)
        self.assertIsNone(handle)
        api_factory.assert_not_called()
        self.assertIn("Windows", errors[0])

    def test_api_load_failure_reports_error(self):
        errors = []
        with mock.patch.object(hotkey, "_IS_WINDOWS", True), \
                mock.patch.object(hotkey, "_get_api",
                                  side_effect=OSError("user32 加载失败")):
            handle = hotkey.register(lambda: None, on_error=errors.append)
        self.assertIsNone(handle)
        self.assertIn("不可用", errors[0])
        self.assertIn("user32", errors[0])

    def test_non_callable_callback_reports_error(self):
        errors = []
        handle = hotkey.register(None, on_error=errors.append)
        self.assertIsNone(handle)
        self.assertIn("callback", errors[0])

    def test_on_error_raising_is_swallowed(self):
        fake = FakeUser32API(register_ok=False, register_error=1409)
        patch_os, patch_api = _fake_env(fake)

        def bad_on_error(message):
            raise RuntimeError("on_error 自己炸了")

        with patch_os, patch_api:
            handle = hotkey.register(lambda: None, on_error=bad_on_error)
        self.assertIsNone(handle)

    def test_thread_start_failure_reports_error(self):
        fake = FakeUser32API()
        errors = []
        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api, \
                mock.patch.object(hotkey.threading, "Thread",
                                  side_effect=RuntimeError("no thread")):
            handle = hotkey.register(lambda: None, on_error=errors.append)
        self.assertIsNone(handle)
        self.assertIn("线程启动失败", errors[0])

    def test_is_supported_false_on_non_windows(self):
        with mock.patch.object(hotkey, "_IS_WINDOWS", False):
            self.assertFalse(hotkey.is_supported())

    @unittest.skipUnless(sys.platform == "win32", "user32 只在 Windows 上加载")
    def test_is_supported_true_on_windows(self):
        with mock.patch.object(hotkey, "_API", None):  # 强制重新加载 user32
            self.assertTrue(hotkey.is_supported())


class RegisterSuccessTest(unittest.TestCase):
    def test_hotkey_message_fires_callback_and_unregister_is_idempotent(self):
        fake = FakeUser32API()
        fired = threading.Event()
        errors = []
        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api:
            handle = hotkey.register(fired.set, "ctrl+alt+d",
                                     on_error=errors.append)
            self.assertIsNotNone(handle, errors)
            self.assertTrue(handle.registered)
            self.assertTrue(handle.active)
            self.assertTrue(handle.thread.daemon, "消息线程必须是 daemon")
            self.assertTrue(fake.prepared, "应先为消息线程创建消息队列")
            self.assertEqual(fake.registered,
                             [(handle.hotkey_id,
                               hotkey.MOD_CONTROL | hotkey.MOD_ALT, ord("D"))])

            # 别的 hotkey id 的消息不能误触发
            fake.messages.put((hotkey.WM_HOTKEY, handle.hotkey_id + 1))
            time.sleep(0.05)
            self.assertFalse(fired.is_set(), "不同 id 的 WM_HOTKEY 不应触发回调")

            fake.messages.put((hotkey.WM_HOTKEY, handle.hotkey_id))
            self.assertTrue(fired.wait(2.0), "收到 WM_HOTKEY 后应触发回调")

            hotkey.unregister(handle)
            hotkey.unregister(handle)  # 幂等：第二次无操作
            hotkey.unregister(None)    # None 安全
            hotkey.unregister(object())  # 非法句柄安全
            self.assertFalse(handle.active)
            self.assertEqual(fake.unregistered, [handle.hotkey_id],
                             "退出时应只 UnregisterHotKey 一次")
            self.assertTrue(handle.thread_done.wait(2.0), "消息线程应退出")

    def test_default_accelerator_is_ctrl_alt_d(self):
        fake = FakeUser32API()
        errors = []
        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api:
            handle = hotkey.register(lambda: None, on_error=errors.append)
            self.assertIsNotNone(handle, errors)
            self.assertEqual(fake.registered[0][1],
                             hotkey.MOD_CONTROL | hotkey.MOD_ALT)
            self.assertEqual(fake.registered[0][2], ord("D"))
            hotkey.unregister(handle)

    def test_callback_exception_does_not_kill_message_thread(self):
        fake = FakeUser32API()
        errors = []

        def boom():
            raise RuntimeError("callback boom")

        patch_os, patch_api = _fake_env(fake)
        with patch_os, patch_api:
            handle = hotkey.register(boom, on_error=errors.append)
            self.assertIsNotNone(handle, errors)
            with mock.patch.object(hotkey.logger, "exception") as logged:
                fake.messages.put((hotkey.WM_HOTKEY, handle.hotkey_id))
                deadline = time.time() + 2.0
                while not logged.called and time.time() < deadline:
                    time.sleep(0.01)
                self.assertTrue(logged.called, "回调异常应写日志")
            self.assertEqual(handle.error, "")
            self.assertTrue(handle.thread.is_alive(), "回调异常不能杀死消息线程")
            # 消息线程仍能继续处理下一条消息
            fired = threading.Event()
            handle.callback = fired.set
            fake.messages.put((hotkey.WM_HOTKEY, handle.hotkey_id))
            self.assertTrue(fired.wait(2.0))
            hotkey.unregister(handle)


if __name__ == "__main__":
    unittest.main(verbosity=2)
