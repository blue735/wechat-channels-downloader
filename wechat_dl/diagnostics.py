#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统诊断：给界面"诊断"按钮生成可读的中文报告。

collect()        采集运行环境 / 微信进程 / 扫描规则状态（很快，不扫内存）
scan_probe()     真正跑一次 scanner.scan_once()（约 1~3 秒，界面里请放后台线程），
                 v2.8 起返回值多一个 coverage 字段：标题覆盖率 + 来源分布 + 索引规模
title_coverage() 单独统计一批 MediaItem 的标题覆盖率（供 scan_probe / 度量脚本复用）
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

#: 无标题占位符（scanner 生成）：形如 "视频号作品 12:34:56"，不算真实标题
_PLACEHOLDER_TITLE_RE = re.compile(r"^视频号作品\s*\d{1,2}:\d{2}:\d{2}$")
#: by_source 里空来源的展示名
_UNKNOWN_SOURCE_LABEL = "未标注"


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
# 标题覆盖率（v2.8 W1）
# ---------------------------------------------------------------------------
def is_placeholder_title(title: object) -> bool:
    """判断标题是否为空或 scanner 生成的占位符（"视频号作品 HH:MM:SS"）。

    占位符 / 空标题都不算真实标题；其余任何非空文本都按真实标题计。
    """
    text = str(title or "").strip()
    if not text:
        return True
    return bool(_PLACEHOLDER_TITLE_RE.match(text))


def _collect_index() -> dict:
    """元数据索引规模（feeds / media）；取不到时降级为 0，绝不抛异常。"""
    try:
        from .metaindex import GLOBAL

        raw = GLOBAL.coverage()
        return {"feeds": int(raw.get("feeds") or 0), "media": int(raw.get("media") or 0)}
    except Exception as exc:  # noqa: BLE001 —— 诊断面板不能因为索引异常而崩
        logger.warning("读取元数据索引规模失败：%s: %s", type(exc).__name__, exc)
        return {"feeds": 0, "media": 0}


def empty_coverage() -> dict:
    """空覆盖率结构（扫描失败/还没有数据时使用），字段与正常结果一致。"""
    return {
        "total": 0,
        "titled": 0,
        "missing": 0,
        "rate": 0.0,
        "by_source": {},
        "index": _collect_index(),
    }


def title_coverage(items) -> dict:
    """统计一批 MediaItem 的标题覆盖率。

    返回 {total, titled, missing, rate, by_source, index}：
      * rate 为百分比（保留 1 位小数），没有条目时为 0.0；
      * by_source 只统计**有真实标题**的条目：来源为空时记为 "unknown"；
      * index 为 metaindex 索引规模 {feeds, media}。
    传入 None / 非法对象时返回全 0 结构，不抛异常。
    """
    total = 0
    titled = 0
    by_source: dict[str, int] = {}
    try:
        sequence = list(items or [])
    except TypeError:
        sequence = []
    for item in sequence:
        total += 1
        if is_placeholder_title(getattr(item, "title", "")):
            continue
        titled += 1
        source = str(getattr(item, "title_source", "") or "").strip() or "unknown"
        by_source[source] = by_source.get(source, 0) + 1
    missing = total - titled
    rate = round(titled * 100.0 / total, 1) if total else 0.0
    return {
        "total": total,
        "titled": titled,
        "missing": missing,
        "rate": rate,
        "by_source": by_source,
        "index": _collect_index(),
    }


# ---------------------------------------------------------------------------
# 扫描探测（耗时，只在被调用时执行）
# ---------------------------------------------------------------------------
def health_snapshot() -> dict:
    """
    v2.9.0：解析健康快照（数据形状指标 + 基线 + 最近正常 + 告警）。

    只读取 scanner.last_scan_stats() 与 health.RECORDER 的缓存状态，不额外扫描内存；
    任何异常都降级为 {"error": ...}，绝不抛给界面。
    """
    context: dict = {}
    try:
        from . import health as health_mod
        from . import scanner

        stats = None
        getter = getattr(scanner, "last_scan_stats", None)
        if callable(getter):
            try:
                raw = getter()
            except Exception:  # noqa: BLE001 - 扫描指标取不到不影响诊断结构
                raw = None
            stats = health_mod.ScanStats.from_dict(raw) if raw else None
        if stats is None:
            stats = health_mod.ScanStats()
        try:
            alerts = health_mod.RECORDER.record(stats)
        except Exception:  # noqa: BLE001
            alerts = []
        try:
            baseline = health_mod.RECORDER.baseline()
        except Exception:  # noqa: BLE001
            baseline = {}
        try:
            last_healthy = health_mod.RECORDER.last_healthy()
        except Exception:  # noqa: BLE001
            last_healthy = None
        try:
            summary = health_mod.RECORDER.summary_lines()
        except Exception:  # noqa: BLE001
            summary = []
        context = {
            "stats": stats.to_dict(),
            "baseline": baseline,
            "last_healthy": last_healthy,
            "alerts": [
                {"kind": getattr(a, "kind", ""), "level": getattr(a, "level", ""),
                 "message": getattr(a, "message", ""),
                 "suggestion": getattr(a, "suggestion", ""),
                 "evidence": getattr(a, "evidence", {})}
                for a in (alerts or [])
            ],
            "summary": summary,
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": "%s: %s" % (type(exc).__name__, exc)}
    return context


def _format_health_lines(health_block: object) -> list[str]:
    """把 health_snapshot() 格式化成诊断报告里的几行中文。"""
    if not isinstance(health_block, dict):
        return []
    if health_block.get("error"):
        return ["【解析健康】无法统计：%s" % health_block["error"]]
    stats = health_block.get("stats")
    if not isinstance(stats, dict):
        return []
    lines: list[str] = []
    try:
        keys = int(stats.get("keys_seen") or 0)
        paired = int(stats.get("paired") or 0)
        urls = int(stats.get("urls_full") or 0)
        native = int(stats.get("native_total") or 0)
        titled = int(stats.get("titled_native") or 0)
        nick = int(stats.get("nick_seen") or 0)
        lines.append(
            "【解析健康】本次 keys %d / 配对 %d / 完整地址 %d / 标题 %d/%d / nickname %d"
            % (keys, paired, urls, titled, native, nick))
        baseline = health_block.get("baseline") if isinstance(health_block.get("baseline"), dict) else {}
        keys_median = float(baseline.get("keys_median") or 0.0)
        samples = int(baseline.get("samples") or 0)
        last = health_block.get("last_healthy")
        if isinstance(last, dict) and last.get("ts"):
            when = datetime.fromtimestamp(float(last["ts"])).strftime("%H:%M")
            lines.append("【解析健康】基线 keys 中位 %.1f（%d 个有效样本）｜最近正常 %s"
                         % (keys_median, samples, when))
        else:
            lines.append("【解析健康】尚无有效基线（多播放几个视频后自动建立）")
        versions = stats.get("bundle_versions") or []
        wx_version = str(stats.get("wx_version") or "").strip() or "未知"
        if versions:
            lines.append("【解析健康】版本标签：微信 %s、视频号 %s（仅标签，不参与判定）"
                         % (wx_version, "/".join(str(v) for v in versions)))
        else:
            lines.append("【解析健康】版本标签：微信 %s（仅标签，不参与判定）" % wx_version)
        alerts = health_block.get("alerts") or []
        if alerts:
            for alert in alerts[:3]:
                if not isinstance(alert, dict):
                    continue
                lines.append("【解析健康】⚠ %s｜建议：%s"
                             % (alert.get("message") or "", alert.get("suggestion") or "查看日志"))
        else:
            lines.append("【解析健康】告警：无")
    except Exception as exc:  # noqa: BLE001
        lines.append("【解析健康】格式化失败：%s" % exc)
    return lines


def scan_probe() -> dict:
    """实际执行一次 scanner.scan_once()，返回 {ok, elapsed, count, error, coverage}。

    coverage（v2.8 新增）：
        {total, titled, missing, rate, by_source, index:{feeds, media}}
    扫描失败时 coverage 为全 0 的空结构（index 仍尽量给出），绝不抛异常。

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
            "coverage": title_coverage(items),
            "health": health_snapshot(),
        }
    except Exception as exc:  # noqa: BLE001 —— 微信没开/权限不足都不能崩
        elapsed = round(time.perf_counter() - started, 2)
        logger.warning("扫描探测失败：%s: %s", type(exc).__name__, exc)
        return {
            "ok": False,
            "elapsed": elapsed,
            "count": 0,
            "error": "%s: %s" % (type(exc).__name__, exc),
            "coverage": empty_coverage(),
            "health": health_snapshot(),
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


def _format_coverage_line(coverage: object, scan_ok: bool = True) -> str:
    """把覆盖率字典格式化成一行中文；数据缺失/异常时降级但不抛。"""
    if not scan_ok:
        return "标题覆盖率：无法统计（扫描失败）"
    if not isinstance(coverage, dict):
        return "标题覆盖率：数据缺失"

    try:
        total = int(coverage.get("total") or 0)
        titled = int(coverage.get("titled") or 0)
        rate = float(coverage.get("rate") or 0.0)
    except (TypeError, ValueError):
        return "标题覆盖率：数据无效"

    parts: list[str] = []
    by_source = coverage.get("by_source")
    if isinstance(by_source, dict):
        items: list[tuple[str, int]] = []
        for name, count in by_source.items():
            try:
                n = int(count or 0)
            except (TypeError, ValueError):
                n = 0
            label = _UNKNOWN_SOURCE_LABEL if str(name) in ("", "unknown") else str(name)
            items.append((label, n))
        items.sort(key=lambda pair: (-pair[1], pair[0]))
        parts = ["%s %d" % pair for pair in items if pair[1] > 0]
    source_text = "来源 %s" % " / ".join(parts) if parts else "来源 无"

    feeds = media = 0
    index = coverage.get("index")
    if isinstance(index, dict):
        try:
            feeds = int(index.get("feeds") or 0)
            media = int(index.get("media") or 0)
        except (TypeError, ValueError):
            feeds = media = 0

    return "标题覆盖率：%d%%（%d/%d）｜%s｜索引 feeds %d / media %d" % (
        int(round(rate)), titled, total, source_text, feeds, media)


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
        coverage: object = None
        scan_ok = True
        coverage = None
        health_block = None
        scan_ok = False
        if isinstance(scan, dict):
            lines.append(_format_scan_line(scan))
            coverage = scan.get("coverage")
            health_block = scan.get("health")
            scan_ok = bool(scan.get("ok"))
        elif "ok" in d and ("elapsed" in d or "count" in d):
            # 直接传的就是 scan_probe() 的返回值
            lines.append(_format_scan_line(d))
            coverage = d.get("coverage")
            health_block = d.get("health")
            scan_ok = bool(d.get("ok"))
        elif "scan" not in d:
            lines.append("【最近扫描】尚未执行（点击“扫描探测”按钮执行）")
        if health_block is None:
            health_block = d.get("health")

        # v2.8：标题覆盖率（只有拿到扫描结果/coverage 时才输出，保持旧行为不变）
        if coverage is not None:
            lines.append(_format_coverage_line(coverage, scan_ok))

        # v2.9.0：解析健康（数据形状 + 版本标签 + 告警）
        if health_block:
            lines.extend(_format_health_lines(health_block))

        if not lines:
            lines.append("【诊断】没有可显示的数据")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001 —— 报告生成失败也不能让界面崩
        logger.warning("生成诊断报告失败：%s: %s", type(exc).__name__, exc)
        return "【诊断】报告生成失败：%s: %s" % (type(exc).__name__, exc)
