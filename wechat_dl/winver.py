#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读取微信版本号（v2.9.0，仅作标签）。

背景：v2.9.0 的健康判断只看"数据形状"，**版本号不参与任何告警**；
这里读到的 Weixin.exe 版本 / 视频号 bundle 版本只用于记录与展示。
所以本模块的所有接口都以"拿不到就返回空串"为准：不抛异常、不阻塞、不弹窗。

对外接口：
    file_version(path) -> str        PE 文件版本号，例如 "3.9.10.19"
    weixin_exe_path() -> str         正在运行的 Weixin.exe 完整路径
    cached_file_version(path) -> str 按 (规范化路径, mtime) 缓存的文件版本
    cached_wx_version() -> str       正在运行的微信版本（带缓存），拿不到返回 ""
    clear_cache() -> None            清空版本缓存（测试/诊断用）

实现：全部走 ctypes（kernel32），不依赖第三方库、不依赖 psutil。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import struct
import threading

logger = logging.getLogger(__name__)

_IS_WINDOWS = os.name == "nt"
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

#: (规范化路径) -> (mtime, version)
_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_LOCK = threading.Lock()


def _load_version_dll():
    """加载并声明 version.dll 的版本资源函数；非 Windows / 加载失败返回 None。

    注意：GetFileVersionInfoSizeW / GetFileVersionInfoW / VerQueryValueW 在
    version.dll（Version.lib）里，不是 kernel32。
    """
    if not _IS_WINDOWS:
        return None
    try:
        dll = ctypes.WinDLL("version", use_last_error=True)
        dll.GetFileVersionInfoSizeW.restype = wt.DWORD
        dll.GetFileVersionInfoSizeW.argtypes = (
            wt.LPCWSTR, ctypes.POINTER(wt.DWORD))
        dll.GetFileVersionInfoW.restype = wt.BOOL
        dll.GetFileVersionInfoW.argtypes = (
            wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p)
        dll.VerQueryValueW.restype = wt.BOOL
        dll.VerQueryValueW.argtypes = (
            ctypes.c_void_p, wt.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT))
        return dll
    except (OSError, AttributeError):  # pragma: no cover —— 非 Windows 才会走到
        logger.debug("加载 version.dll 失败", exc_info=True)
        return None


def _load_kernel32():
    """加载并声明 kernel32 里用到的进程函数；非 Windows / 加载失败返回 None。"""
    if not _IS_WINDOWS:
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wt.HANDLE
        k32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.QueryFullProcessImageNameW.argtypes = (
            wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
        k32.CloseHandle.restype = wt.BOOL
        k32.CloseHandle.argtypes = (wt.HANDLE,)
        return k32
    except (OSError, AttributeError):  # pragma: no cover —— 非 Windows 才会走到
        logger.debug("加载 kernel32 失败", exc_info=True)
        return None


_VERSION = _load_version_dll()
_K32 = _load_kernel32()


# ---------------------------------------------------------------------------
# PE 版本资源
# ---------------------------------------------------------------------------
def _query_string(buffer: ctypes.Array, sub_block: str) -> str:
    """VerQueryValueW 查一个字符串子块；失败返回 ""。"""
    if _VERSION is None:
        return ""
    try:
        pointer = ctypes.c_void_p()
        length = wt.UINT(0)
        ok = _VERSION.VerQueryValueW(
            ctypes.cast(buffer, ctypes.c_void_p),
            sub_block,
            ctypes.byref(pointer),
            ctypes.byref(length),
        )
        if not ok or not pointer.value or length.value <= 0:
            return ""
        text = ctypes.wstring_at(pointer.value, int(length.value))
        return text.split("\x00", 1)[0].strip()
    except Exception:  # noqa: BLE001 —— 版本资源千奇百怪，失败就回退
        logger.debug("查询版本字符串失败：%s", sub_block, exc_info=True)
        return ""


def _translations(buffer: ctypes.Array) -> list[tuple[int, int]]:
    """读 \\VarFileInfo\\Translation，返回 [(language_id, codepage), ...]。"""
    if _VERSION is None:
        return []
    try:
        pointer = ctypes.c_void_p()
        length = wt.UINT(0)
        ok = _VERSION.VerQueryValueW(
            ctypes.cast(buffer, ctypes.c_void_p),
            "\\VarFileInfo\\Translation",
            ctypes.byref(pointer),
            ctypes.byref(length),
        )
        size = int(length.value)
        if not ok or not pointer.value or size <= 0:
            return []
        raw = ctypes.string_at(pointer.value, size)
        pairs: list[tuple[int, int]] = []
        for offset in range(0, len(raw) - 3, 4):
            language, codepage = struct.unpack_from("<HH", raw, offset)
            pairs.append((int(language), int(codepage)))
        return pairs
    except Exception:  # noqa: BLE001
        logger.debug("读取版本资源 Translation 失败", exc_info=True)
        return []


def file_version(path) -> str:
    """读 PE 文件的 FileVersion 字符串；拿不到/异常一律返回 ""。

    先查常见的 en-US 表（040904B0），失败再按 Translation 枚举任意语言表。
    """
    try:
        raw = os.fspath(path)
    except TypeError:
        return ""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return ""
    if not isinstance(raw, str) or not raw or _VERSION is None:
        return ""
    try:
        ignored = wt.DWORD(0)
        size = int(_VERSION.GetFileVersionInfoSizeW(raw, ctypes.byref(ignored)))
        if size <= 0:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not _VERSION.GetFileVersionInfoW(raw, 0, size, buffer):
            return ""

        version = _query_string(buffer, "\\StringFileInfo\\040904B0\\FileVersion")
        if version:
            return version
        for language, codepage in _translations(buffer):
            version = _query_string(
                buffer,
                "\\StringFileInfo\\%04x%04x\\FileVersion" % (language, codepage),
            )
            if version:
                return version
        return ""
    except Exception:  # noqa: BLE001 —— 读版本号绝不能影响主流程
        logger.debug("读取文件版本失败：%r", path, exc_info=True)
        return ""


# ---------------------------------------------------------------------------
# 微信进程路径
# ---------------------------------------------------------------------------
def _pid_image_path(pid: int) -> str:
    """用 QueryFullProcessImageNameW 取进程完整路径；失败返回 ""。"""
    if _K32 is None:
        return ""
    try:
        handle = _K32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ""
        try:
            size = wt.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(int(size.value))
            if _K32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(size)):
                return buffer.value
            return ""
        finally:
            _K32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        logger.debug("读取进程路径失败：pid=%r", pid, exc_info=True)
        return ""


def weixin_exe_path() -> str:
    """找正在运行的 Weixin 进程并返回完整 exe 路径；没找到/异常返回 ""。

    复用 wechat_dl.memory.list_wechat_pids() 做进程枚举（不改 memory.py）。
    """
    try:
        from .memory import list_wechat_pids

        pairs = list(list_wechat_pids())
    except Exception:  # noqa: BLE001 —— 枚举失败就当微信没开
        logger.debug("枚举微信进程失败", exc_info=True)
        return ""
    try:
        for pid, name in pairs:
            if str(name or "").lower().startswith("weixin"):
                path = _pid_image_path(int(pid))
                if path:
                    return path
        for pid, name in pairs:  # 兜底：名字里带 weixin 的辅助进程
            if "weixin" in str(name or "").lower():
                path = _pid_image_path(int(pid))
                if path:
                    return path
    except Exception:  # noqa: BLE001
        logger.debug("定位微信 exe 路径失败", exc_info=True)
    return ""


# ---------------------------------------------------------------------------
# 带缓存的便捷接口
# ---------------------------------------------------------------------------
def _cache_key(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(path))
    except (OSError, ValueError):  # pragma: no cover
        return path


def cached_file_version(path) -> str:
    """按 (规范化路径, mtime) 缓存 file_version 结果；异常返回 ""。"""
    try:
        raw = os.fspath(path)
    except TypeError:
        return ""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return ""
    if not isinstance(raw, str):
        return ""
    try:
        key = _cache_key(raw)
        try:
            mtime = os.path.getmtime(raw)
        except OSError:
            mtime = -1.0
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit is not None and hit[0] == mtime:
                return hit[1]
        version = file_version(raw)
        with _CACHE_LOCK:
            _CACHE[key] = (mtime, version)
        return version
    except Exception:  # noqa: BLE001
        logger.debug("读取缓存版本失败：%r", path, exc_info=True)
        return ""


def cached_wx_version() -> str:
    """正在运行的微信 exe 版本；微信没开/读不到返回 ""。"""
    try:
        path = weixin_exe_path()
        if not path:
            return ""
        return cached_file_version(path)
    except Exception:  # noqa: BLE001 —— 只是标签，失败无妨
        logger.debug("读取微信版本失败", exc_info=True)
        return ""


def clear_cache() -> None:
    """清空版本缓存（测试与诊断用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()
