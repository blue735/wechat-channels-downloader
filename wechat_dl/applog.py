#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日志落盘（v2.7 T4）：轮转文件日志 + URL 脱敏 + 未捕获异常钩子。

设计要点：
  * 日志只写 ``<data>/logs/app.log``（RotatingFileHandler，2MB x 5，UTF-8）；
  * 行格式：``2026-12-08 15:00:00.123 [INFO ] [scan] 本轮扫描命中 8 条``
    （时间精确到毫秒 / 级别固定 5 列 / logger 名 / 消息）；
  * :func:`setup_logging` **幂等**：重复调用不会重复挂 handler；
  * 数据目录不可写时回退 ``%TEMP%/wechat_dl_logs/app.log``，任何情况下都不抛异常；
  * :func:`redact` 去掉 URL 的 query / fragment，token、encfilekey 等不落盘；
  * :func:`setup_exception_hooks` 记录 sys / threading 未捕获异常的完整 traceback，
    记录后仍然调用原钩子（源码模式/控制台可见，窗口程序没有控制台时静默跳过）。

对外接口：
    setup_logging(data_dir=None, level="INFO", *,
                  max_bytes=MAX_BYTES, backup_count=BACKUP_COUNT) -> logging.Logger
    get_logger(name="wechat_dl") -> logging.Logger
    current_log_path() -> Path | None
    redact(text) -> str
    setup_exception_hooks(logger=None) -> None
    restore_exception_hooks() -> None
    log_environment(logger=None, data_dir=None, extra=None) -> None

本模块不依赖项目内其它模块（版本号在需要时懒加载），避免循环导入。
"""
from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

#: 项目统一 logger 名的根（各模块用 logging.getLogger(__name__) 时会自动继承）
LOGGER_NAME = "wechat_dl"

#: 日志目录 / 文件名 / 回退目录名
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "app.log"
FALLBACK_DIR_NAME = "wechat_dl_logs"

#: 轮转参数（开发计划 T4 规定：2MB x 5）
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 5

#: 行格式：时间 / 5 列级别 / logger 名 / 消息
LOG_FORMAT = "%(asctime)s [%(levelname)-5s] [%(name)s] %(message)s"

#: 标记 handler 由本模块创建，便于幂等清理
_OWNED_FLAG = "_wechat_dl_applog_owned"

#: setup_logging 的状态（同一时间只有一个文件 handler）
_LOCK = threading.RLock()
_STATE: dict[str, object] = {
    "handler": None,
    "path": None,
    "signature": None,
}

#: 异常钩子状态
_HOOK_LOCK = threading.RLock()
_HOOK_STATE: dict[str, object] = {
    "installed": False,
    "logger": None,
    "sys": None,
    "threading": None,
}


class AppLogFormatter(logging.Formatter):
    """把 asctime 固定成 ``YYYY-MM-DD HH:MM:SS.mmm``（毫秒三位）。

    另外在 :meth:`format` 里统一套一层 :func:`redact`：即使调用方忘了脱敏，
    URL 的 query/fragment（token、encfilekey 等）也不会落盘。
    """

    def formatTime(self, record, datefmt=None):  # noqa: N802 - logging 规定的方法名
        converter = self.converter or time.localtime
        try:
            created = converter(record.created)
        except (TypeError, ValueError, OSError):
            created = time.localtime()
        stamp = time.strftime(datefmt or "%Y-%m-%d %H:%M:%S", created)
        try:
            msecs = int(record.msecs)
        except (TypeError, ValueError):
            msecs = 0
        return f"{stamp}.{max(0, min(999, msecs)):03d}"

    def format(self, record):  # noqa: D401
        text = super().format(record)
        try:
            return redact(text)
        except Exception:  # noqa: BLE001 - 格式化阶段绝不能抛
            return text


_FORMATTER = AppLogFormatter(LOG_FORMAT)


# ---------------------------------------------------------------- 内部工具

def _as_path(value) -> Path | None:
    """把任意输入安全地转成 Path；失败返回 None（绝不抛异常）。"""
    if value is None:
        return None
    try:
        return Path(value).expanduser()
    except (TypeError, ValueError, OSError):
        return None


def _preferred_path(data_dir) -> Path | None:
    base = _as_path(data_dir)
    return None if base is None else base / LOG_DIR_NAME / LOG_FILE_NAME


def _fallback_path() -> Path:
    try:
        root = Path(tempfile.gettempdir())
    except Exception:  # noqa: BLE001 - 取不到临时目录也不能崩
        root = Path(".")
    return root / FALLBACK_DIR_NAME / LOG_FILE_NAME


def _coerce_level(level) -> int:
    """把 ``"INFO"`` / ``20`` / None 之类的输入统一成 logging 的数字级别。"""
    if isinstance(level, bool):
        return logging.INFO
    if isinstance(level, int):
        return level
    text = str(level or "").strip().upper()
    if not text:
        return logging.INFO
    if text.lstrip("+-").isdigit():
        try:
            return int(text)
        except ValueError:
            return logging.INFO
    value = logging.getLevelName(text)
    return value if isinstance(value, int) else logging.INFO


def _build_handler(path: Path, max_bytes: int, backup_count: int) -> logging.Handler:
    """建目录 + 建 RotatingFileHandler；不可写时由调用方捕获并回退。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        filename=str(path),
        maxBytes=int(max_bytes),
        backupCount=int(backup_count),
        encoding="utf-8",
    )
    handler.setFormatter(_FORMATTER)
    handler.setLevel(logging.NOTSET)  # 级别由 logger / root 控制
    setattr(handler, _OWNED_FLAG, True)
    return handler


def _remove_owned(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        if getattr(handler, _OWNED_FLAG, False):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass


def _detach_owned() -> None:
    """摘掉本模块以前挂上的所有 handler（含 root 与 wechat_dl 本身）。"""
    for logger in (logging.getLogger(), logging.getLogger(LOGGER_NAME)):
        _remove_owned(logger)


def _is_attached(handler: logging.Handler) -> bool:
    return any(item is handler for item in logging.getLogger().handlers)


# ---------------------------------------------------------------- 日志落盘

def setup_logging(data_dir=None, level="INFO", *, max_bytes=MAX_BYTES,
                  backup_count=BACKUP_COUNT) -> logging.Logger:
    """初始化文件日志（幂等，绝不抛异常）。

    参数：
        data_dir: 数据目录，日志写到 ``data_dir/logs/app.log``；
                  传 None 或目录不可写时回退到 ``%TEMP%/wechat_dl_logs/app.log``。
        level:    日志级别名（"DEBUG"/"INFO"/...）或数字级别，默认 INFO。
        max_bytes / backup_count: 仅供测试或诊断覆盖，生产用模块默认 2MB x 5。

    返回项目根 logger（``logging.getLogger("wechat_dl")``）；即使文件系统
    完全不可用也返回可用的 logger，只是不落盘。
    """
    lvl = _coerce_level(level)
    try:
        max_bytes = max(0, int(max_bytes))
    except (TypeError, ValueError):
        max_bytes = MAX_BYTES
    try:
        backup_count = max(0, int(backup_count))
    except (TypeError, ValueError):
        backup_count = BACKUP_COUNT

    preferred = _preferred_path(data_dir)
    signature = (str(preferred) if preferred is not None else "", max_bytes, backup_count)

    with _LOCK:
        logger = logging.getLogger(LOGGER_NAME)
        logger.setLevel(lvl)
        root = logging.getLogger()
        # root 级别调到目标级别，保证 logging.getLogger(__name__) 的模块 logger
        # （以及 get_logger("scan") 这类短名）都能被文件 handler 收到。
        try:
            root.setLevel(lvl)
        except (TypeError, ValueError):
            pass

        if (_STATE.get("signature") == signature
                and isinstance(_STATE.get("handler"), logging.Handler)
                and _is_attached(_STATE["handler"])):
            return logger  # 幂等：同一路径重复调用不再加 handler

        _detach_owned()

        handler = None
        chosen = None
        for candidate in (preferred, _fallback_path()):
            if candidate is None:
                continue
            try:
                handler = _build_handler(candidate, max_bytes, backup_count)
            except Exception:  # noqa: BLE001 - 目录不可写/盘满/被占用等一律回退
                handler = None
                continue
            chosen = candidate
            break

        if handler is not None:
            try:
                root.addHandler(handler)
            except Exception:  # noqa: BLE001
                try:
                    handler.close()
                except Exception:  # noqa: BLE001
                    pass
                handler = None
                chosen = None

        _STATE["handler"] = handler
        _STATE["path"] = chosen
        _STATE["signature"] = signature
        return logger


def get_logger(name: str = LOGGER_NAME) -> logging.Logger:
    """取 logger 的便捷函数；name 为空时返回项目根 logger。"""
    return logging.getLogger(name or LOGGER_NAME)


def current_log_path() -> Path | None:
    """当前实际落盘的日志路径；完全不可写（或还没初始化）时返回 None。"""
    with _LOCK:
        handler = _STATE.get("handler")
        path = _STATE.get("path")
    if not isinstance(handler, logging.Handler) or not _is_attached(handler):
        return None
    return path if isinstance(path, Path) else _as_path(path)


def shutdown_logging() -> None:
    """关闭文件日志（幂等）：摘掉并关闭 handler，之后可重新 setup_logging。

    退出/重启（打包前覆盖文件）时调用，保证 Windows 上日志文件不被占用。
    """
    with _LOCK:
        _detach_owned()
        _STATE["handler"] = None
        _STATE["path"] = None
        _STATE["signature"] = None


# ---------------------------------------------------------------- URL 脱敏

#: http(s) URL：遇到空白/引号/中文标点即结束（避免把正文一起吞掉）
_URL_RE = re.compile(
    r"(?P<scheme>https?)://"
    r"[^\s<>\"'`\\|，。；、！？：（）【】《》「」“”‘’]+",
    re.IGNORECASE,
)

#: 从 URL 尾部剥离的标点/括号（属于正文而不是 URL）
_URL_TAIL_CHARS = ".,;:!?)]}>"


def _redact_url(match: "re.Match[str]") -> str:
    raw = match.group(0)
    tail = ""
    while raw and raw[-1] in _URL_TAIL_CHARS:
        tail = raw[-1] + tail
        raw = raw[:-1]
    if not raw:
        return match.group(0)
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return match.group(0)
    netloc = parts.netloc
    if not netloc:
        return match.group(0)
    if "@" in netloc:  # 去掉 user:password@
        netloc = netloc.rsplit("@", 1)[1]
    scheme = match.group("scheme")
    # 只保留 scheme://host[:port]/path；query、fragment、userinfo 全部丢弃
    return f"{scheme}://{netloc}{parts.path}{tail}"


def redact(text) -> str:
    """日志脱敏：把文本里所有 http(s) URL 的 query / fragment 去掉。

    示例::

        https://finder.video.qq.com/251/20302/stodownload?m=ab&token=SECRET
        -> https://finder.video.qq.com/251/20302/stodownload

    非 URL 文本原样返回；任何异常情况下退回字符串化结果，绝不抛异常。
    """
    try:
        value = "" if text is None else str(text)
    except Exception:  # noqa: BLE001
        return ""
    try:
        return _URL_RE.sub(_redact_url, value)
    except Exception:  # noqa: BLE001
        return value


# ---------------------------------------------------------------- 未捕获异常

def _hook_logger(logger=None) -> logging.Logger:
    candidate = logger if logger is not None else _HOOK_STATE.get("logger")
    if isinstance(candidate, logging.Logger):
        return candidate
    return logging.getLogger(LOGGER_NAME)


def _write_crash_log(title: str, exc_type, exc_value, exc_tb) -> None:
    """把一条未捕获异常写进日志（traceback 也做脱敏），失败只吞不抛。"""
    logger = _hook_logger()
    try:
        trace = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    except Exception:  # noqa: BLE001
        trace = f"{exc_type!r}: {exc_value!r}"
    try:
        logger.critical("%s\n%s", title, redact(trace))
    except Exception:  # noqa: BLE001
        pass


def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
    _write_crash_log("未捕获异常", exc_type, exc_value, exc_tb)
    previous = _HOOK_STATE.get("sys")
    if callable(previous) and previous is not _sys_excepthook:
        try:
            previous(exc_type, exc_value, exc_tb)  # 保留控制台输出
        except Exception:  # noqa: BLE001 - 窗口程序没有 stderr 时不能崩
            pass


def _thread_excepthook(args) -> None:
    try:
        thread_name = getattr(getattr(args, "thread", None), "name", "?")
        _write_crash_log(
            f"线程 {thread_name} 未捕获异常",
            getattr(args, "exc_type", None),
            getattr(args, "exc_value", None),
            getattr(args, "exc_traceback", None),
        )
    except Exception:  # noqa: BLE001
        pass
    previous = _HOOK_STATE.get("threading")
    if callable(previous) and previous is not _thread_excepthook:
        try:
            previous(args)
        except Exception:  # noqa: BLE001
            pass


def setup_exception_hooks(logger=None) -> None:
    """安装 sys.excepthook / threading.excepthook 记录未捕获异常（幂等）。

    记录后仍会调用原钩子，所以源码模式控制台照常打印；窗口程序（pythonw /
    --noconsole）没有 stderr 时原钩子的异常会被吞掉，保证不影响退出流程。
    """
    target = _hook_logger(logger)
    with _HOOK_LOCK:
        _HOOK_STATE["logger"] = target
        if _HOOK_STATE.get("installed"):
            return
        _HOOK_STATE["sys"] = sys.excepthook
        previous_thread = getattr(threading, "excepthook", None)
        _HOOK_STATE["threading"] = previous_thread
        try:
            sys.excepthook = _sys_excepthook
            if previous_thread is not None:
                threading.excepthook = _thread_excepthook
        except Exception:  # noqa: BLE001 - 受限环境装不上也不能崩
            pass
        _HOOK_STATE["installed"] = True


def restore_exception_hooks() -> None:
    """把 sys / threading 的异常钩子还原（测试与退出清理用，幂等）。"""
    with _HOOK_LOCK:
        if not _HOOK_STATE.get("installed"):
            return
        previous_sys = _HOOK_STATE.get("sys")
        previous_thread = _HOOK_STATE.get("threading")
        try:
            sys.excepthook = previous_sys if callable(previous_sys) else sys.__excepthook__
        except Exception:  # noqa: BLE001
            pass
        if previous_thread is not None:
            try:
                threading.excepthook = previous_thread
            except Exception:  # noqa: BLE001
                pass
        _HOOK_STATE["installed"] = False
        _HOOK_STATE["sys"] = None
        _HOOK_STATE["threading"] = None


# ---------------------------------------------------------------- 启动环境信息

def log_environment(logger=None, data_dir=None, extra=None) -> None:
    """启动时写一行环境信息（版本 / frozen / Python / 数据目录等），失败不抛。"""
    log = _hook_logger(logger)
    try:
        import platform  # 延迟导入，保持模块导入轻量

        version = "?"
        try:
            from . import __version__ as package_version  # noqa: PLC0415
            version = str(package_version)
        except Exception:  # noqa: BLE001
            pass
        rows = [
            f"版本={version}",
            f"frozen={bool(getattr(sys, 'frozen', False))}",
            f"Python={platform.python_version()}",
            f"平台={platform.platform()}",
            f"可执行={sys.executable or '?'}",
            f"数据目录={_as_path(data_dir) or '?'}",
        ]
        if isinstance(extra, dict):
            for key, value in extra.items():
                try:
                    rows.append(f"{key}={value}")
                except Exception:  # noqa: BLE001
                    continue
        log.info("环境信息: %s", redact(" | ".join(rows)))
    except Exception:  # noqa: BLE001
        pass
