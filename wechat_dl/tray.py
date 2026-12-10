#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 系统托盘图标（纯 ctypes，无第三方依赖）。

v2.10.0 W3：关窗继续监听

设计约束
    * ``start(on_action) -> bool`` 失败一律返回 False，**绝不抛异常**；
    * 隐藏窗口 + ``Shell_NotifyIconW`` 全部在后台 daemon 线程里创建；
    * 回调 ``on_action`` 只收到字符串动作（``show`` / ``start`` / ``stop`` / ``exit``），
      本模块不 import tkinter，也绝不直接操作 GUI 控件；
    * ``stop()`` 可重复调用；``notify(title, msg)`` 可选，失败返回 False；
    * 非 Windows 平台 ``start()`` 直接返回 False。

导入本模块没有副作用：不加载 user32、不创建窗口、不启动线程。
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from pathlib import Path

try:                      # 所有平台都可导入；只有 Windows 才会真正用到
    from ctypes import wintypes
except Exception:         # pragma: no cover - 理论上不会发生
    wintypes = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

__all__ = [
    "TrayIcon",
    "ACTION_SHOW", "ACTION_START", "ACTION_STOP", "ACTION_EXIT",
    "MENU_LAYOUT", "ACTION_FOR_COMMAND", "action_for_mouse_event",
    "is_supported", "icon_path",
]

# ---------------------------------------------------------------- 动作与消息

ACTION_SHOW = "show"
ACTION_START = "start"
ACTION_STOP = "stop"
ACTION_EXIT = "exit"
VALID_ACTIONS = (ACTION_SHOW, ACTION_START, ACTION_STOP, ACTION_EXIT)

# 右键菜单：命令 ID -> (动作, 文案)；None 表示分隔线
ID_SHOW = 1001
ID_START = 1002
ID_STOP = 1003
ID_EXIT = 1004

MENU_LAYOUT = (
    (ID_SHOW, ACTION_SHOW, "显示窗口"),
    (ID_START, ACTION_START, "开始监听"),
    (ID_STOP, ACTION_STOP, "停止监听"),
    (None, None, None),               # 分隔线
    (ID_EXIT, ACTION_EXIT, "退出"),
)
ACTION_FOR_COMMAND = {command: action for command, action, _label in MENU_LAYOUT
                      if command is not None}

# Win32 常量
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_CONTEXTMENU = 0x007B
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_LBUTTONDBLCLK = 0x0203

WM_APP = 0x8000
WM_APP_TRAY = WM_APP + 1          # 托盘图标的回调消息
WM_APP_STOP = WM_APP + 2          # stop() 投递的退出消息

NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002

TRAY_UID = 1
TRAY_TOOLTIP = "视频号采集器 - 双击显示窗口，右键菜单"

START_TIMEOUT = 3.0               # start() 等待后台线程就绪的上限（秒）
STOP_TIMEOUT = 3.0                # stop() 等待消息线程退出的上限（秒）

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


# ---------------------------------------------------------------- 纯函数辅助

def is_supported() -> bool:
    """当前平台是否支持系统托盘（Windows）。"""
    return sys.platform == "win32"


def action_for_mouse_event(event_code) -> str:
    """托盘回调里鼠标消息 -> 动作字符串；双击=show，其它返回空串。

    右键菜单由后台线程直接弹出，不经过这里。
    """
    try:
        code = int(event_code) & 0xFFFF
    except (TypeError, ValueError):
        return ""
    if code == WM_LBUTTONDBLCLK:
        return ACTION_SHOW
    return ""


def icon_path() -> Path | None:
    """按优先级找 app.ico：打包临时目录 > 程序根目录 > data/ 目录。"""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "app.ico")
    try:
        from .paths import app_root, data_dir
        candidates.extend([app_root() / "app.ico", data_dir() / "app.ico"])
    except Exception:  # noqa: BLE001 - 路径模块异常不能影响托盘
        pass
    candidates.append(Path(__file__).resolve().parent.parent / "app.ico")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


# ---------------------------------------------------------------- Win32 加载

class _Win32:
    """一次性加载并声明 Win32 API（带 argtypes，64/32 位都安全）。"""

    def __init__(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                          wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG),
                                       wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.TranslateMessage.restype = wintypes.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                        wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.PostQuitMessage.restype = None
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.CreatePopupMenu.argtypes = []
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT,
                                       ctypes.c_size_t, wintypes.LPCWSTR]
        user32.AppendMenuW.restype = wintypes.BOOL
        user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT,
                                          ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                          wintypes.HWND, wintypes.LPVOID]
        user32.TrackPopupMenu.restype = wintypes.BOOL
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.DestroyMenu.restype = wintypes.BOOL
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                      wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                      wintypes.UINT]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPVOID]
        user32.LoadIconW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD,
                                              ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        self.wintypes = wintypes
        self.user32 = user32
        self.kernel32 = kernel32
        self.shell32 = shell32


_LIB: _Win32 | None = None
_LOAD_LOCK = threading.Lock()


def _load() -> _Win32:
    """加载 Win32 API（缓存在进程内）；非 Windows 或系统异常时抛 OSError。"""
    global _LIB
    with _LOAD_LOCK:
        if _LIB is not None:
            return _LIB
        if sys.platform != "win32":
            raise OSError("系统托盘仅支持 Windows")
        _LIB = _Win32()
        return _LIB


# ---------------------------------------------------------------- 托盘主类

class TrayIcon:
    """Windows 托盘图标：后台线程创建隐藏窗口 + Shell_NotifyIconW。

    典型用法::

        tray = TrayIcon()
        if tray.start(on_action):     # on_action(action: str)，在托盘线程调用
            ...
            tray.notify("标题", "内容")   # 可选，失败返回 False
            tray.stop()

    on_action 只会收到 ``show`` / ``start`` / ``stop`` / ``exit`` 字符串。
    调用方（GUI）必须把动作投递到自己的事件队列，**不能在这里碰 tkinter**。
    """

    START_TIMEOUT = START_TIMEOUT
    STOP_TIMEOUT = STOP_TIMEOUT

    def __init__(self) -> None:
        self._on_action = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_flag = threading.Event()
        self._alive = False
        self._error = ""
        self._lib: _Win32 | None = None
        self._hwnd = None
        self._hinstance = None
        self._menu = None
        self._hicon = None
        self._own_icon = False
        self._nid: NOTIFYICONDATAW | None = None
        self._thread_id = 0
        self._class_name = ""
        self._wndproc = None
        self._notify_lock = threading.Lock()

    # -------------------------------------------------- 生命周期（公开接口）

    def start(self, on_action=None) -> bool:
        """启动托盘；成功返回 True，任何失败返回 False（绝不抛异常）。"""
        try:
            if self._alive and self._thread is not None and self._thread.is_alive():
                self._on_action = on_action
                return True
            if not is_supported():
                logger.info("系统托盘不可用：当前平台不是 Windows")
                return False
            self._on_action = on_action
            self._error = ""
            self._stop_flag.clear()
            self._ready.clear()
            thread = threading.Thread(target=self._thread_main,
                                      name="wechat-tray", daemon=True)
            self._thread = thread
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001
                logger.warning("托盘线程启动失败：%s", exc)
                self._thread = None
                return False
            self._ready.wait(timeout=float(self.START_TIMEOUT))
            if self._alive and thread.is_alive():
                return True
            logger.warning("托盘初始化失败：%s", self._error or "未知原因")
            self.stop()
            return False
        except Exception as exc:  # noqa: BLE001 - start 绝不把异常抛给 GUI
            logger.warning("托盘启动出现意外错误：%s", exc)
            try:
                self.stop()
            except Exception:  # noqa: BLE001
                pass
            return False

    def stop(self) -> None:
        """停止托盘并清理图标；可重复调用，不抛异常。"""
        thread = self._thread
        self._stop_flag.set()
        if thread is not None and thread.is_alive():
            try:
                thread_id = int(self._thread_id or 0)
                hwnd = self._hwnd
                if self._lib is not None and thread_id:
                    self._lib.user32.PostThreadMessageW(
                        thread_id, WM_APP_STOP, 0, 0)
                elif self._lib is not None and hwnd:
                    self._lib.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass
            try:
                if thread is not threading.current_thread():
                    thread.join(timeout=float(self.STOP_TIMEOUT))
            except Exception:  # noqa: BLE001
                pass
        self._thread = None
        self._alive = False

    def is_alive(self) -> bool:
        """托盘是否仍在运行。"""
        try:
            return bool(self._alive and self._thread is not None
                        and self._thread.is_alive())
        except Exception:  # noqa: BLE001
            return False

    def notify(self, title: str, message: str, timeout_ms: int = 5000) -> bool:
        """弹一个托盘气泡；不可用/失败返回 False，绝不抛异常。"""
        nid = self._nid
        lib = self._lib
        if not self.is_alive() or nid is None or lib is None:
            return False
        try:
            with self._notify_lock:
                copy = NOTIFYICONDATAW.from_buffer_copy(nid)
            copy.uFlags = NIF_INFO
            copy.uVersion = max(1000, min(int(timeout_ms), 30000))
            copy.szInfo = str(message or "")[:255]
            copy.szInfoTitle = str(title or "")[:63]
            copy.dwInfoFlags = NIIF_INFO
            return bool(lib.shell32.Shell_NotifyIconW(NIM_MODIFY,
                                                      ctypes.byref(copy)))
        except Exception as exc:  # noqa: BLE001
            logger.debug("托盘气泡失败：%s", exc)
            return False

    # -------------------------------------------------- 后台线程

    def _thread_main(self) -> None:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - 后台线程失败只让 start() 返回 False
            self._error = f"{type(exc).__name__}: {exc}"
            logger.warning("托盘后台线程失败：%s", self._error)
        finally:
            self._alive = False
            try:
                self._cleanup()
            except Exception:  # noqa: BLE001
                pass
            self._ready.set()

    def _run(self) -> None:
        lib = _load()
        self._lib = lib
        user32 = lib.user32
        self._hinstance = lib.kernel32.GetModuleHandleW(None)
        self._class_name = f"WechatDLTray_{__name__.replace('.', '_')}_{id(self)}"

        self._wndproc = WNDPROC(self._on_wndproc)
        wc = WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = self._wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self._hinstance
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = self._class_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            raise OSError("RegisterClassW 失败"
                          f"（错误码 {ctypes.get_last_error()}）")

        hwnd = user32.CreateWindowExW(
            0, self._class_name, "wechat_dl_tray", 0,
            0, 0, 0, 0, None, None, self._hinstance, None)
        if not hwnd:
            raise OSError("CreateWindowExW 失败"
                          f"（错误码 {ctypes.get_last_error()}）")
        self._hwnd = hwnd
        self._menu = self._build_menu(lib)

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = TRAY_UID
        nid.uFlags = NIF_MESSAGE | NIF_TIP
        nid.uCallbackMessage = WM_APP_TRAY
        nid.szTip = TRAY_TOOLTIP
        self._hicon = self._load_icon(lib)
        if self._hicon:
            nid.uFlags |= NIF_ICON
            nid.hIcon = self._hicon
        if not lib.shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            raise OSError("Shell_NotifyIconW(NIM_ADD) 失败"
                          f"（错误码 {ctypes.get_last_error()}）")
        self._nid = nid
        self._thread_id = int(lib.kernel32.GetCurrentThreadId())
        self._alive = True
        self._ready.set()
        logger.info("系统托盘已启动（hwnd=%s, thread=%s）",
                    hwnd, self._thread_id)

        msg = wintypes.MSG()
        while not self._stop_flag.is_set():
            result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result == 0:            # WM_QUIT：窗口已销毁
                break
            if result == -1:           # 出错，退出循环
                break
            if msg.message == WM_APP_STOP:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _cleanup(self) -> None:
        """删除托盘图标、销毁窗口/菜单/图标；每一步失败都忽略。"""
        lib = self._lib
        if lib is None:
            return
        user32 = lib.user32
        if self._nid is not None:
            try:
                lib.shell32.Shell_NotifyIconW(NIM_DELETE,
                                              ctypes.byref(self._nid))
            except Exception:  # noqa: BLE001
                pass
            self._nid = None
        hwnd = self._hwnd
        self._hwnd = None
        if hwnd:
            try:
                if user32.IsWindow(hwnd):
                    user32.DestroyWindow(hwnd)
            except Exception:  # noqa: BLE001
                pass
        if self._menu:
            try:
                user32.DestroyMenu(self._menu)
            except Exception:  # noqa: BLE001
                pass
            self._menu = None
        if self._own_icon and self._hicon:
            try:
                user32.DestroyIcon(self._hicon)
            except Exception:  # noqa: BLE001
                pass
        self._hicon = None
        if self._class_name and self._hinstance:
            try:
                user32.UnregisterClassW(self._class_name, self._hinstance)
            except Exception:  # noqa: BLE001
                pass
        self._thread_id = 0
        logger.info("系统托盘已停止")

    # -------------------------------------------------- 窗口消息处理

    def _on_wndproc(self, hwnd, msg, wparam, lparam):  # noqa: ANN001
        lib = self._lib
        try:
            if msg == WM_APP_TRAY:
                action = action_for_mouse_event(lparam)
                if action:
                    self._dispatch(action)
                else:
                    try:
                        event_code = int(lparam) & 0xFFFF
                    except (TypeError, ValueError):
                        event_code = -1
                    if event_code in (WM_RBUTTONUP, WM_CONTEXTMENU):
                        self._show_menu(hwnd)
                return 0
            if msg == WM_COMMAND:
                self._dispatch(ACTION_FOR_COMMAND.get(int(wparam) & 0xFFFF, ""))
                return 0
            if msg == WM_CLOSE:
                if lib is not None:
                    lib.user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                if lib is not None:
                    lib.user32.PostQuitMessage(0)
                return 0
        except Exception as exc:  # noqa: BLE001 - 消息处理异常不能让消息循环崩
            logger.debug("托盘消息处理失败：%s", exc)
            return 0
        if lib is None:
            return 0
        try:
            return lib.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        except Exception:  # noqa: BLE001
            return 0

    def _dispatch(self, action) -> None:
        """把动作字符串交给回调；空动作/回调异常都安全忽略。"""
        text = str(action or "").strip().lower()
        if text not in VALID_ACTIONS:
            return
        callback = self._on_action
        if not callable(callback):
            return
        try:
            callback(text)
        except Exception as exc:  # noqa: BLE001 - 回调失败不能影响托盘线程
            logger.warning("托盘动作回调失败：%s", exc)

    def _show_menu(self, hwnd) -> None:  # noqa: ANN001
        lib = self._lib
        if lib is None or not self._menu:
            return
        user32 = lib.user32
        try:
            point = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(point)):
                return
            # 微软文档要求：TrackPopupMenu 前 SetForegroundWindow，
            # 结束后 PostMessage(WM_NULL) 否则菜单可能不消失。
            user32.SetForegroundWindow(hwnd)
            user32.TrackPopupMenu(self._menu, TPM_RIGHTBUTTON,
                                  int(point.x), int(point.y), 0, hwnd, None)
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("弹出托盘菜单失败：%s", exc)

    # -------------------------------------------------- 菜单 / 图标

    def _build_menu(self, lib: _Win32):
        user32 = lib.user32
        menu = user32.CreatePopupMenu()
        if not menu:
            raise OSError("CreatePopupMenu 失败")
        for command, _action, label in MENU_LAYOUT:
            if command is None:
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            else:
                user32.AppendMenuW(menu, MF_STRING, command, label)
        return menu

    def _load_icon(self, lib: _Win32):
        """优先用 app.ico，失败回退系统默认图标（返回句柄或 None）。"""
        user32 = lib.user32
        path = icon_path()
        if path is not None:
            try:
                handle = user32.LoadImageW(
                    None, str(path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            except Exception:  # noqa: BLE001
                handle = None
            if handle:
                self._own_icon = True
                return handle
            logger.info("加载 app.ico 失败，回退系统默认图标：%s", path)
        try:
            return user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
        except Exception:  # noqa: BLE001
            return None
