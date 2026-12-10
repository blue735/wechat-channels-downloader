#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全局热键（v2.7 T6）：ctypes RegisterHotKey + 独立线程 GetMessageW 循环。

纯标准库实现，不引入第三方包。Windows 行为要点：
  ``RegisterHotKey(hwnd=NULL)`` 把 WM_HOTKEY 投递到**调用它的线程**的消息队列，
  所以必须在跑 ``GetMessageW`` 的那个线程里注册、也在同一线程里注销。本模块让
  worker 线程完成注册，注册结果通过 Event 同步给 :func:`register` 的调用方。

使用方式（GUI 接入）::

    handle = hotkey.register(on_trigger, "ctrl+alt+d", on_error=log.warning)
    ...
    hotkey.unregister(handle)   # 退出时调用，幂等

注册失败（键位被占用 / 无桌面会话 / 非 Windows / 键位非法）只回调 ``on_error``
并返回 None，**绝不抛异常、不影响程序其它功能**。

对外接口：
    parse_accelerator("ctrl+alt+d") -> (modifiers, vk)   # 非法抛 ValueError
    register(callback, accelerator="ctrl+alt+d", on_error=None) -> HotkeyHandle | None
    unregister(handle) -> None                          # 幂等
    is_supported() -> bool
    MOD_ALT / MOD_CONTROL / MOD_SHIFT / MOD_WIN / WM_HOTKEY
"""
from __future__ import annotations

import ctypes
import itertools
import logging
import sys
import threading

logger = logging.getLogger(__name__)

#: RegisterHotKey 修饰符常量（与 Win32 一致）
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

#: Win32 消息常量
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

#: RegisterHotKey 失败错误码：热键已被其它程序占用
ERROR_HOTKEY_ALREADY_REGISTERED = 1409

#: register() 等待 worker 线程完成注册的超时（秒）
REGISTER_TIMEOUT = 3.0

#: unregister() 等待消息线程退出的超时（秒）
STOP_TIMEOUT = 2.0

_IS_WINDOWS = sys.platform == "win32"

#: 修饰键名 -> 位（大小写不敏感；多写几个别名方便配置）
_MODIFIER_NAMES = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "windows": MOD_WIN,
    "super": MOD_WIN,
    "meta": MOD_WIN,
}

#: F1..F12 -> 虚拟键码（F1 = 0x70）
_FUNCTION_KEYS = {f"f{index}": 0x70 + index - 1 for index in range(1, 13)}

#: 热键 id 从 0x4A00 起递增（0x0000~0xBFFF 是应用可用的区间）
_HOTKEY_ID_BASE = 0x4A00
_HOTKEY_SEQ = itertools.count(1)


# ---------------------------------------------------------------- 加速键解析

def parse_accelerator(accelerator) -> tuple[int, int]:
    """解析 ``"ctrl+alt+d"`` 这类加速键字符串，返回 (modifiers, vk)。

    支持：修饰键 ctrl/alt/shift/win（大小写不敏感，可多个）+ 单个按键
    A-Z、0-9、F1-F12。也接受 ``"Ctrl + Alt + D"`` 这种带空格的写法。
    非法表达式抛 :class:`ValueError`。
    """
    if not isinstance(accelerator, str) or not accelerator.strip():
        raise ValueError("热键表达式为空")

    parts = [part.strip() for part in accelerator.split("+")]
    if any(not part for part in parts):
        raise ValueError(f"热键表达式无效：{accelerator!r}")

    modifiers = 0
    vk = None
    for part in parts:
        key = part.lower()
        if key in _MODIFIER_NAMES:
            if vk is not None:
                raise ValueError(f"修饰键必须写在按键前面：{accelerator!r}")
            bit = _MODIFIER_NAMES[key]
            if modifiers & bit:
                raise ValueError(f"热键表达式有重复修饰键：{accelerator!r}")
            modifiers |= bit
            continue

        if vk is not None:
            raise ValueError(f"热键表达式只能有一个按键：{accelerator!r}")
        if len(key) == 1 and key.isascii() and (key.isalpha() or key.isdigit()):
            vk = ord(key.upper())          # A-Z -> VK_A..VK_Z，0-9 -> VK_0..VK_9
        elif key in _FUNCTION_KEYS:
            vk = _FUNCTION_KEYS[key]
        else:
            raise ValueError(f"不支持的按键：{part!r}（支持 A-Z、0-9、F1-F12）")

    if vk is None:
        raise ValueError(f"热键表达式缺少按键：{accelerator!r}")
    return modifiers, vk


def _next_hotkey_id() -> int:
    return (_HOTKEY_ID_BASE + next(_HOTKEY_SEQ)) & 0xFFFF


# ---------------------------------------------------------------- Win32 API

class _WinAPI:
    """user32/kernel32 的最小封装（懒加载，测试里可整体替换）。"""

    def __init__(self):
        if not _IS_WINDOWS:
            raise OSError("全局热键仅支持 Windows")
        from ctypes import wintypes  # 延迟导入：非 Windows 平台不碰 wintypes

        self.wintypes = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32, kernel32 = self.user32, self.kernel32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int,
                                          wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                       wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int  # 可能返回 -1，别用 BOOL
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                        wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT,
                                              wintypes.WPARAM, wintypes.LPARAM]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    def current_thread_id(self) -> int:
        return int(self.kernel32.GetCurrentThreadId())

    def prepare_message_queue(self) -> None:
        """PeekMessageW 会给当前线程创建消息队列，保证别的线程能 Post 唤醒它。"""
        message = self.wintypes.MSG()
        try:
            self.user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
        except Exception:  # noqa: BLE001 - 只是尽力而为
            pass

    def register_hotkey(self, hotkey_id, modifiers, vk) -> bool:
        return bool(self.user32.RegisterHotKey(None, int(hotkey_id),
                                              int(modifiers), int(vk)))

    def unregister_hotkey(self, hotkey_id) -> bool:
        return bool(self.user32.UnregisterHotKey(None, int(hotkey_id)))

    def new_message(self):
        return self.wintypes.MSG()

    def get_message(self, message) -> int:
        return int(self.user32.GetMessageW(ctypes.byref(message), None, 0, 0))

    def post_quit(self, thread_id) -> bool:
        if thread_id is None:
            return False
        return bool(self.user32.PostThreadMessageW(int(thread_id), WM_QUIT, 0, 0))

    def is_hotkey_message(self, message, hotkey_id) -> bool:
        return (int(message.message) == WM_HOTKEY
                and int(message.wParam) == int(hotkey_id))

    def last_error(self) -> int:
        return int(ctypes.get_last_error())


_API = None
_API_LOCK = threading.Lock()


def _get_api():
    global _API
    if _API is None:
        with _API_LOCK:
            if _API is None:
                _API = _WinAPI()
    return _API


def is_supported() -> bool:
    """当前环境能否用全局热键（Windows 且 user32 可加载）。"""
    if not _IS_WINDOWS:
        return False
    try:
        _get_api()
    except Exception:  # noqa: BLE001
        return False
    return True


# ---------------------------------------------------------------- 句柄 / 注册

def _report(on_error, message: str) -> None:
    """把失败原因交给调用方（on_error 自己抛异常也不能影响主流程）。"""
    if callable(on_error):
        try:
            on_error(message)
        except Exception:  # noqa: BLE001
            pass


def _describe_register_error(api) -> str:
    code = 0
    try:
        code = int(api.last_error())
    except Exception:  # noqa: BLE001
        code = 0
    if code == ERROR_HOTKEY_ALREADY_REGISTERED:
        return "全局热键已被其它程序占用（可在设置里关闭热键功能）"
    return f"全局热键注册失败（系统错误码 {code}）"


class HotkeyHandle:
    """注册成功返回的句柄：持有消息线程，调用 :meth:`unregister` 释放（幂等）。"""

    def __init__(self, callback, accelerator, modifiers, vk, hotkey_id, api,
                 on_error=None):
        self.callback = callback
        self.accelerator = accelerator
        self.modifiers = modifiers
        self.vk = vk
        self.hotkey_id = hotkey_id
        self.api = api
        self.on_error = on_error
        self.thread = None
        self.thread_id = None
        self.error = ""
        self.registered = False
        self.registration_done = threading.Event()
        self.thread_done = threading.Event()
        self.stop = threading.Event()
        self._lock = threading.RLock()
        self._closed = False

    @property
    def active(self) -> bool:
        return bool(self.registered) and not self.stop.is_set()

    def fire(self) -> None:
        """触发回调；回调异常只记日志，不能杀死消息线程。"""
        try:
            self.callback()
        except Exception:  # noqa: BLE001
            logger.exception("全局热键回调异常（已忽略，消息线程继续运行）")

    def unregister(self) -> None:
        """停止消息循环并注销热键（幂等，可从任意线程调用）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.stop.set()

        thread = self.thread
        can_join = thread is not None and thread is not threading.current_thread()
        if can_join:
            for _ in range(5):
                self._wake()
                if not thread.is_alive():
                    break
                thread.join(0.2)
            try:
                thread.join(STOP_TIMEOUT)
            except Exception:  # noqa: BLE001
                pass

        with self._lock:
            was_registered = self.registered
            self.registered = False
        if was_registered:  # 消息线程没来得及注销（例如 join 超时）时兜底
            try:
                self.api.unregister_hotkey(self.hotkey_id)
            except Exception:  # noqa: BLE001
                pass

    def _wake(self) -> None:
        """给消息线程投 WM_QUIT，Wake GetMessageW。"""
        try:
            self.api.post_quit(self.thread_id)
        except Exception:  # noqa: BLE001
            pass

    def __repr__(self) -> str:  # 调试用
        return f"HotkeyHandle({self.accelerator!r}, id={self.hotkey_id})"


def _message_loop(handle: HotkeyHandle) -> None:
    """worker 线程：注册 -> GetMessageW 循环 -> 注销。所有异常都在这里收口。"""
    api = handle.api
    try:
        handle.thread_id = api.current_thread_id()
        api.prepare_message_queue()  # 先建消息队列，unregister 才能 Post 唤醒
        if not api.register_hotkey(handle.hotkey_id, handle.modifiers, handle.vk):
            handle.error = _describe_register_error(api)
            _report(handle.on_error, handle.error)
            return
        with handle._lock:
            handle.registered = True
        handle.registration_done.set()

        message = api.new_message()
        while not handle.stop.is_set():
            result = api.get_message(message)
            if result == 0:      # WM_QUIT / 线程消息队列结束
                break
            if result == -1:     # GetMessageW 出错
                handle.error = "全局热键消息循环异常（GetMessageW 返回 -1）"
                _report(handle.on_error, handle.error)
                break
            if api.is_hotkey_message(message, handle.hotkey_id):
                handle.fire()
    except Exception as exc:  # noqa: BLE001 - 热键失败不能影响程序
        handle.error = f"{type(exc).__name__}: {exc}"
        _report(handle.on_error, f"全局热键异常：{handle.error}")
    finally:
        with handle._lock:
            was_registered = handle.registered
            handle.registered = False
        if was_registered:
            try:
                api.unregister_hotkey(handle.hotkey_id)
            except Exception:  # noqa: BLE001
                pass
        handle.registration_done.set()  # 保证等待方不会卡死
        handle.thread_done.set()


def register(callback, accelerator="ctrl+alt+d", on_error=None):
    """注册全局热键。

    参数：
        callback:    触发时调用的无参函数（在热键消息线程里执行，GUI 里请只投队列）。
        accelerator: "ctrl+alt+d" 这类加速键字符串。
        on_error:     失败回调，接收一条中文错误消息（可选）。

    返回 :class:`HotkeyHandle`；注册失败返回 None，**不抛异常**。
    """
    if not callable(callback):
        _report(on_error, "全局热键：callback 不是可调用对象")
        return None
    try:
        modifiers, vk = parse_accelerator(accelerator)
    except ValueError as exc:
        _report(on_error, f"全局热键配置无效（{exc}）")
        return None
    if not _IS_WINDOWS:
        _report(on_error, "全局热键仅支持 Windows")
        return None
    try:
        api = _get_api()
    except Exception as exc:  # noqa: BLE001
        _report(on_error, f"全局热键不可用：{type(exc).__name__}: {exc}")
        return None

    handle = HotkeyHandle(
        callback=callback,
        accelerator=accelerator,
        modifiers=modifiers,
        vk=vk,
        hotkey_id=_next_hotkey_id(),
        api=api,
        on_error=on_error,
    )
    try:
        thread = threading.Thread(
            target=_message_loop,
            args=(handle,),
            name=f"wechat-dl-hotkey-{handle.hotkey_id}",
            daemon=True,
        )
        handle.thread = thread
        thread.start()
    except Exception as exc:  # noqa: BLE001
        _report(on_error, f"全局热键线程启动失败：{type(exc).__name__}: {exc}")
        return None

    if not handle.registration_done.wait(REGISTER_TIMEOUT):
        _report(on_error, "全局热键注册超时（系统没有响应）")
        handle.unregister()
        return None
    if not handle.registered:  # 失败原因已由 _message_loop 通过 on_error 报过
        handle.unregister()
        return None
    return handle


def unregister(handle) -> None:
    """注销热键（幂等；handle 为 None 或非法时安全跳过，不抛异常）。"""
    if handle is None:
        return
    try:
        handle.unregister()
    except Exception:  # noqa: BLE001
        pass
