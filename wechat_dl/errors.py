#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公共错误模型：把下载/解密过程中各种底层异常归类成用户能看懂的类型。

被 grab.py（抛出）、tasks.py（分类重试）、gui.py（展示）共同使用。
本模块不依赖项目内其它模块，避免循环导入。
"""
from __future__ import annotations

import socket
import urllib.error

# 错误类型（对外稳定标识）
KIND_EXPIRED = "expired"        # 地址/令牌过期（HTTP 4xx）
KIND_PERMISSION = "permission"  # 无权限写文件
KIND_NETWORK = "network"        # 网络异常（超时/断连/5xx）
KIND_DISK = "disk"              # 磁盘空间不足
KIND_VERIFY = "verify"          # 解密/校验失败
KIND_UNKNOWN = "unknown"

ALL_KINDS = (KIND_EXPIRED, KIND_PERMISSION, KIND_NETWORK, KIND_DISK,
             KIND_VERIFY, KIND_UNKNOWN)

# 中文短标签（用于状态列/统计）
LABELS = {
    KIND_EXPIRED: "地址过期",
    KIND_PERMISSION: "权限不足",
    KIND_NETWORK: "网络异常",
    KIND_DISK: "磁盘空间不足",
    KIND_VERIFY: "校验失败",
    KIND_UNKNOWN: "未知错误",
}

# 给用户的操作建议
HINTS = {
    KIND_EXPIRED: "请在微信里重新播放该视频，再点「下载」；程序会自动尝试最新地址。",
    KIND_PERMISSION: "输出目录写不进去：换一个目录（如 D:\\视频号下载），或以管理员身份运行程序。",
    KIND_NETWORK: "网络不稳定，稍后点「重试失败项」即可。",
    KIND_DISK: "磁盘空间不足：清理空间或换一个输出目录。",
    KIND_VERIFY: "解密校验失败（密钥不匹配）：请重新播放该视频后再下载。",
    KIND_UNKNOWN: "未知错误，可展开日志查看详情。",
}


class VideoToolError(RuntimeError):
    """项目内所有可展示错误的基类"""


class ExpiredUrlError(VideoToolError):
    """地址已过期（兼容旧接口，等价于 DownloadError(KIND_EXPIRED)）"""


class DownloadError(VideoToolError):
    """带分类的下载错误"""

    def __init__(self, kind: str, message: str, hint: str = ""):
        self.kind = kind if kind in ALL_KINDS else KIND_UNKNOWN
        self.message = message or self.kind
        self.hint = hint or HINTS.get(self.kind, "")
        super().__init__(self.message)

    def __str__(self) -> str:  # GUI 直接 str(e) 就能显示
        return self.message


def make_error(kind: str, message: str, hint: str = "") -> DownloadError:
    return DownloadError(kind, message, hint)


def label_of(kind: str) -> str:
    """错误类型的中文短标签"""
    return LABELS.get(kind or KIND_UNKNOWN, LABELS[KIND_UNKNOWN])


def hint_of(kind: str) -> str:
    return HINTS.get(kind or KIND_UNKNOWN, HINTS[KIND_UNKNOWN])


def classify(exc: BaseException) -> DownloadError:
    """
    把任意底层异常归类成 DownloadError。

    - 已经是 DownloadError / ExpiredUrlError 的直接转换
    - urllib.error.HTTPError：4xx 视为地址过期，其余算网络
    - PermissionError / WinError 5、13、32：权限
    - OSError errno 28 / WinError 112：磁盘满
    - socket 超时 / URLError / 连接重置：网络
    """
    if isinstance(exc, DownloadError):
        return exc
    if isinstance(exc, ExpiredUrlError):
        return DownloadError(KIND_EXPIRED, str(exc) or "地址已过期")

    if isinstance(exc, urllib.error.HTTPError):
        code = getattr(exc, "code", 0) or 0
        if 400 <= code < 500 and code not in (408, 429):
            return DownloadError(KIND_EXPIRED, f"HTTP {code}（地址可能已过期）")
        return DownloadError(KIND_NETWORK, f"HTTP {code}")

    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.timeout):
            return DownloadError(KIND_NETWORK, "连接超时")
        return DownloadError(KIND_NETWORK, f"网络错误：{reason}")

    if isinstance(exc, PermissionError):
        return DownloadError(KIND_PERMISSION, f"无权限写入文件：{exc.filename or exc}")

    if isinstance(exc, OSError):
        errno = getattr(exc, "errno", None)
        winerr = getattr(exc, "winerror", None)
        if errno == 28 or winerr == 112:
            return DownloadError(KIND_DISK, "磁盘空间不足")
        if winerr in (5, 13, 32) or errno in (13, 32):
            return DownloadError(KIND_PERMISSION, f"文件被占用或无权限：{exc}")
        return DownloadError(KIND_NETWORK, f"IO 错误：{exc}")

    if isinstance(exc, socket.timeout):
        return DownloadError(KIND_NETWORK, "连接超时")

    return DownloadError(KIND_UNKNOWN, f"{type(exc).__name__}: {exc}")


def payload_of(err: DownloadError) -> dict:
    """给 GUI 的事件 payload（dict，兼容旧的字符串用法）"""
    return {"kind": err.kind, "message": err.message,
            "hint": err.hint, "label": label_of(err.kind)}
