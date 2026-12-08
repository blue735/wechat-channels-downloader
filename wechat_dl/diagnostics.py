#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统诊断：给界面"诊断"按钮生成可读的中文报告。

collect()        采集运行环境 / 微信进程 / 扫描规则状态（很快，不扫内存）
scan_probe()     真正跑一次 scanner.scan_once()（约 1~3 秒，界面里请放后台线程）
format_report(d) 把 collect()（可并入 scan_probe()）的结果格式化成多行中文文本

用法示例（界面层）：
    d = diagnostics.collect()
    d["scan"] = diagnostics.scan_probe()   # 放到线程里调用
    text_widget.delete("1.0", "end")
    text_widget.insert("end", diagnostics.format_report(d))

注意：import 本模块不会触发扫描，只有显式调用 scan_probe() 才会扫内存。
"""
from __future__ import annotations

import logging
import platform
import re
import sys
import time
from datetime import datetime

from . import compat

logger = logging.getLogger(__name__)

#: 诊断报告里规则字段的中文标签
_FIELD_LABELS: dict[str, str] = {
    "decode_key": "decodeKey 密钥",
    "url": "媒体地址",
    "url_token": "urlToken",
    "title": "标题",
    "author": "作者",
    "duration": "时长",
}

#: 字段展示顺序（与 compat.py 保持一致）
_FIELD_ORDER: tuple[str, ...] = (
    "decode_key",
    "url",
    "url_token",
    "title",
    "author",
    "duration",
)


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------
def _collect_python() -> dict:
    return {
        "version": platform.python_version(),
        "executable": sys.executable or "",
        "bits": 64 if sys.maxsize > 2 ** 32 else 32,
    }


def _collect_platform() -> dict:
    try:
        return {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        }
    except Exception as exc:  # noqa: BLE001 —— 平台信息拿不到也不能让诊断崩
        logger.warning("读取平台信息失败：%s: %s", type(exc).__name__, exc)
        return {"system": "", "release": "", "machine": ""}


def _collect_wechat() -> dict:
    """枚举微信相关进程；失败降级为空列表并带上 error 文本。"""
    try:
        from .memory import list_wechat_pids

        pairs = list_wechat_pids()
        processes = [{"pid": int(pid), "name": str(name)} for pid, name in pairs]
        return {"count": len(processes), "processes": processes}
    except Exception as exc:  # noqa: BLE001
        logger.warning("枚举微信进程失败：%s: %s", type(exc).__name__, exc)
        return {
            "count": 0,
            "processes": [],
            "error": "%s: %s" % (type(exc).__name__, exc),
        }


def _collect_rules() -> dict:
    """规则来源 / compat.json 是否存在 / 窗口大小 / 各字段正则能否编译。"""
    path_exists = False
    try:
        path_exists = bool(compat.RULES_PATH.exists())
    except Exception:  # noqa: BLE001
        path_exists = False

    source = "default"
    window = int(compat.DEFAULT_RULES["window_chars"])
    rules: dict | None = None
    try:
        rules = compat.load_rules()
        source = compat.source()
        window = compat.window_chars()
    except Exception as exc:  # noqa: BLE001 —— compat 本身绝不抛，这里只是双保险
        logger.warning("读取兼容规则失败：%s: %s", type(exc).__name__, exc)

    ok: list[str] = []
    fail: list[str] = []
    raw_fields: object = rules.get("fields") if isinstance(rules, dict) else None
    for name in _FIELD_ORDER:
        pattern = raw_fields.get(name) if isinstance(raw_fields, dict) else None
        if not isinstance(pattern, str) or not pattern:
            fail.append(name)
            continue
        try:
            re.compile(pattern)
        except re.error as exc:
            logger.warning("诊断：字段 %s 的正则无法编译：%s", name, exc)
            fail.append(name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("诊断：字段 %s 的正则编译异常：%s: %s",
                           name, type(exc).__name__, exc)
            fail.append(name)
        else:
            ok.append(name)

    return {
        "source": source,
        "path_exists": path_exists,
        "window_chars": int(window),
        "compiled_ok": ok,
        "compiled_fail": fail,
    }


def collect() -> dict:
    """采集诊断信息（不触发内存扫描，通常几十毫秒内返回，可放主线程）。"""
    return {
        "python": _collect_python(),
        "platform": _collect_platform(),
        "wechat": _collect_wechat(),
        "rules": _collect_rules(),
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------------------
# 扫描探测（耗时，只在被调用时执行）
# ---------------------------------------------------------------------------
def scan_probe() -> dict:
    """实际执行一次 scanner.scan_once()，返回 {ok, elapsed, count, error}。

    耗时约 1~3 秒，界面里必须放到后台线程调用，不要卡主线程。
    """
    started = time.perf_counter()
    try:
        from .scanner import scan_once

        items = scan_once()
        count = len(items) if items is not None else 0
        return {
            "ok": True,
            "elapsed": round(time.perf_counter() - started, 2),
            "count": count,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001 —— 微信没开/权限不足都不能崩
        elapsed = round(time.perf_counter() - started, 2)
        logger.warning("扫描探测失败：%s: %s", type(exc).__name__, exc)
        return {
            "ok": False,
            "elapsed": elapsed,
            "count": 0,
            "error": "%s: %s" % (type(exc).__name__, exc),
        }


# ---------------------------------------------------------------------------
# 报告格式化
# ---------------------------------------------------------------------------
def _format_wechat_line(wechat: object) -> str:
    if not isinstance(wechat, dict):
        return "【微信进程】数据缺失"
    if wechat.get("error"):
        return "【微信进程】读取失败：%s" % wechat["error"]
    processes = wechat.get("processes") or []
    if not isinstance(processes, list) or not processes:
        return "【微信进程】未发现微信进程（微信未启动或未打开视频号）"

    counts: dict[str, int] = {}
    pids: list[str] = []
    for proc in processes:
        if not isinstance(proc, dict):
            continue
        name = str(proc.get("name") or "未知进程")
        counts[name] = counts.get(name, 0) + 1
        pid = proc.get("pid")
        if pid is not None:
            pids.append(str(pid))

    if len(counts) == 1:
        name, n = next(iter(counts.items()))
        head = "发现 %d 个 %s" % (n, name)
    else:
        detail = "、".join("%d 个 %s" % (n, name) for name, n in counts.items())
        head = "发现 %d 个进程（%s）" % (len(processes), detail)
    pid_part = "（PID %s）" % ", ".join(pids) if pids else ""
    return "【微信进程】%s%s" % (head, pid_part)


def _format_rules_lines(rules: object) -> list[str]:
    if not isinstance(rules, dict):
        return ["【扫描规则】数据缺失"]

    if rules.get("source") == "json":
        source_text = "compat.json"
    else:
        source_text = "内置默认值（compat.json 缺失或无法解析）"

    try:
        window = int(rules.get("window_chars") or 0)
    except (TypeError, ValueError):
        window = 0

    ok_names = rules.get("compiled_ok") or []
    fail_names = rules.get("compiled_fail") or []
    ok_count = len(ok_names) if isinstance(ok_names, list) else 0
    fail_labels = []
    if isinstance(fail_names, list):
        fail_labels = [_FIELD_LABELS.get(str(n), str(n)) for n in fail_names]

    if fail_labels:
        if ok_count:
            status = "字段编译失败：%s（已回退内置默认规则），其余 %d 个通过" % (
                "、".join(fail_labels), ok_count)
        else:
            status = "字段全部编译失败：%s（已回退内置默认规则）" % "、".join(fail_labels)
    else:
        status = "字段全部编译通过（%d 个）" % ok_count

    lines = ["【扫描规则】来源 %s，窗口 %d 字符，%s" % (source_text, window, status)]
    try:
        exists = "存在" if rules.get("path_exists") else "不存在"
        lines.append("【规则文件】%s（%s）" % (compat.RULES_PATH, exists))
    except Exception:  # noqa: BLE001
        pass
    return lines


def _format_scan_line(scan: dict) -> str:
    try:
        elapsed = float(scan.get("elapsed") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    if scan.get("ok"):
        count = scan.get("count", 0)
        return "【最近扫描】耗时 %.1fs，命中 %s 个作品" % (elapsed, count)
    error = scan.get("error") or "未知错误"
    return "【最近扫描】失败（耗时 %.1fs）：%s" % (elapsed, error)


def format_report(d: dict) -> str:
    """把 collect() 的结果格式化成多行中文报告；可并入 scan_probe() 结果。

    兼容三种入参：
      * collect() 的返回值；
      * collect() 返回值 + d["scan"] = scan_probe()；
      * 直接传 scan_probe() 的返回值。
    任何异常都只会降级成一行错误文本，绝不往界面层抛。
    """
    try:
        if not isinstance(d, dict) or not d:
            return "【诊断】没有可显示的数据"

        lines: list[str] = []

        python_info = d.get("python")
        if isinstance(python_info, dict):
            version = python_info.get("version") or sys.version.split()[0]
            bits = python_info.get("bits") or (64 if sys.maxsize > 2 ** 32 else 32)
            lines.append("【运行环境】Python %s (%s 位)" % (version, bits))
            executable = python_info.get("executable")
            if executable:
                lines.append("【解释器】%s" % executable)

        platform_info = d.get("platform")
        if isinstance(platform_info, dict):
            parts = [
                str(platform_info.get(key))
                for key in ("system", "release", "machine")
                if platform_info.get(key)
            ]
            if parts:
                lines.append("【系统平台】%s" % " / ".join(parts))

        if d.get("now"):
            lines.append("【当前时间】%s" % d["now"])

        if "wechat" in d:
            lines.append(_format_wechat_line(d.get("wechat")))

        if "rules" in d:
            lines.extend(_format_rules_lines(d.get("rules")))

        scan = d.get("scan")
        if isinstance(scan, dict):
            lines.append(_format_scan_line(scan))
        elif "ok" in d and ("elapsed" in d or "count" in d):
            # 直接传的就是 scan_probe() 的返回值
            lines.append(_format_scan_line(d))
        elif "scan" not in d:
            lines.append("【最近扫描】尚未执行（点击“扫描探测”按钮执行）")

        if not lines:
            lines.append("【诊断】没有可显示的数据")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001 —— 报告生成失败也不能让界面崩
        logger.warning("生成诊断报告失败：%s: %s", type(exc).__name__, exc)
        return "【诊断】报告生成失败：%s: %s" % (type(exc).__name__, exc)
