#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
解析健康自检（v2.9.0）：数据形状驱动的"抗更新"判断。

设计要点：
  * 只看"数据还在不在、还配不配得上"，**不按微信版本号判断**；
  * 版本号（Weixin.exe 版本、视频号 bundle v1.2.61）只作标签记录；
  * 样本不足（keys_seen < 5）只记录不报警，避免"这次没怎么播视频"误报；
  * 没有"近 30 分钟内的有效基线"时不报警，避免拿陈旧数据下结论；
  * data/health.json 只存计数/版本/时间戳，不存标题、URL、token；
  * 任何异常都在本模块内消化，绝不弹窗、绝不向上抛。

对外接口：
    ScanStats / Alert / HealthRecorder / RECORDER
    evaluate(stats, samples, now=None) -> list[Alert]   模块级纯函数，便于测试

判定规则（全部只依赖数据形状）：
    no_data          (error) processes>0 且 keys_seen==0，且有新鲜基线
    pairing_broken   (error) keys_seen>=5 且 paired==0 且 urls_full==0，且有新鲜基线
    pairing_degraded (warn)  keys_seen>=5 且 paired/keys_seen < 基线配对率的一半，
                             且有新鲜基线（pairing_broken 已命中时不再重复提示）
    title_broken     (warn)  native_total>=3 且 titled_native==0 且 nick_seen>0，
                             且有新鲜基线

基线：最近 BASELINE_SIZE(20) 条 keys_seen>=MIN_SAMPLE_KEYS(5) 的样本；
"新鲜"指基线里最新样本的 ts 距 now 不超过 BASELINE_FRESH_SEC(1800) 秒。
"""
from __future__ import annotations

import json
import logging
import math
import os
import statistics
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# 采样/基线参数
KEEP_SAMPLES = 200          # 最多保留 200 条（30 秒一条 ≈ 100 分钟）
MIN_INTERVAL = 30.0         # 最多 30 秒记录一次
MIN_SAMPLE_KEYS = 5         # 有效样本门槛：至少见到 5 个 decodeKey
BASELINE_SIZE = 20          # 基线取最近 20 条有效样本的中位数
ALERT_DEDUP_SEC = 600.0     # 同一类告警 10 分钟内只提示一次
BASELINE_FRESH_SEC = 1800.0  # 基线超过 30 分钟视为不新鲜 → 不报警
HEALTH_VERSION = 1
MAX_FILE_BYTES = 200 * 1024  # health.json 超过 200KB 视为损坏，丢弃重建


@dataclass
class ScanStats:
    """一次扫描的"数据形状"指标（由 scanner.last_scan_stats() 提供）"""

    ts: float = field(default_factory=time.time)
    processes: int = 0
    keys_seen: int = 0          # 本次扫描遇到的 decodeKey 次数
    urls_full: int = 0          # 带 token 的完整媒体地址数
    paired: int = 0             # key <-> url 配对成功数（原生链路）
    json_items: int = 0         # JSON 直读路径条目数
    native_total: int = 0       # 原生链路条目数
    titled_native: int = 0      # 原生条目中有标题的数量
    nick_seen: int = 0          # 内存里 nickname 出现次数
    bundle_versions: list = field(default_factory=list)   # ["v1.2.61"]
    wx_version: str = ""        # 微信 exe 版本（仅标签）
    elapsed: float = 0.0
    full: bool = False

    def to_dict(self) -> dict:
        data = asdict(self)
        data["bundle_versions"] = list(self.bundle_versions or [])
        return data

    @classmethod
    def from_dict(cls, raw: object) -> "ScanStats | None":
        if not isinstance(raw, dict):
            return None
        known = {f for f in cls.__dataclass_fields__}
        data = {k: v for k, v in raw.items() if k in known}
        try:
            stats = cls(**data)
        except (TypeError, ValueError):
            return None
        if not isinstance(stats.bundle_versions, list):
            stats.bundle_versions = []
        return stats


@dataclass
class Alert:
    kind: str          # no_data / pairing_broken / pairing_degraded / title_broken
    level: str         # error / warn / info
    message: str
    suggestion: str = ""
    evidence: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 内部工具：容错取值 / 样本归一化（health.json 只允许出现 ScanStats 里的计数字段）
# ---------------------------------------------------------------------------
def _safe_int(value: object, default: int = 0) -> int:
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(out):
        return default
    return out


def _sanitize_stats(stats: object) -> "ScanStats | None":
    """把任意入参归一化成干净的 ScanStats（丢弃未知字段/超长文本/非法数字）。"""
    if isinstance(stats, ScanStats):
        source = stats
    elif isinstance(stats, dict):
        source = ScanStats.from_dict(stats)
        if source is None:
            return None
    else:
        return None

    bundles: list[str] = []
    raw_bundles = source.bundle_versions
    if isinstance(raw_bundles, (list, tuple)):
        for raw in list(raw_bundles)[:8]:
            text = str(raw or "").strip()[:64]
            if text and text not in bundles:
                bundles.append(text)

    ts = _safe_float(source.ts, 0.0)
    if ts <= 0:
        ts = time.time()

    return ScanStats(
        ts=ts,
        processes=_safe_int(source.processes),
        keys_seen=_safe_int(source.keys_seen),
        urls_full=_safe_int(source.urls_full),
        paired=_safe_int(source.paired),
        json_items=_safe_int(source.json_items),
        native_total=_safe_int(source.native_total),
        titled_native=_safe_int(source.titled_native),
        nick_seen=_safe_int(source.nick_seen),
        bundle_versions=bundles,
        wx_version=str(source.wx_version or "").strip()[:64],
        elapsed=_safe_float(source.elapsed),
        full=bool(source.full),
    )


def _baseline_window(samples: object) -> list[ScanStats]:
    """最近 BASELINE_SIZE 条 keys_seen>=MIN_SAMPLE_KEYS 的样本，按 ts 升序。"""
    valid: list[ScanStats] = []
    try:
        raw_samples = list(samples or [])  # type: ignore[arg-type]
    except TypeError:
        raw_samples = []
    for raw in raw_samples:
        if isinstance(raw, ScanStats):
            item = raw
        else:
            item = ScanStats.from_dict(raw)
        if item is None:
            continue
        if _safe_int(item.keys_seen) < MIN_SAMPLE_KEYS:
            continue
        valid.append(item)
    valid.sort(key=lambda item: _safe_float(item.ts, 0.0))
    return valid[-BASELINE_SIZE:]


def _pairing_rate(samples: list[ScanStats]) -> float:
    """基线配对率：各有效样本 paired/keys_seen 的中位数（截断到 0~1）。"""
    rates: list[float] = []
    for item in samples:
        keys = _safe_int(item.keys_seen)
        if keys <= 0:
            continue
        rates.append(min(1.0, _safe_int(item.paired) / float(keys)))
    if not rates:
        return 0.0
    return float(statistics.median(rates))


def _format_ts(ts: object, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    try:
        return datetime.fromtimestamp(_safe_float(ts, 0.0)).strftime(fmt)
    except (OverflowError, OSError, ValueError):
        return ""


def _fresh_baseline(samples: list[ScanStats], now: float) -> bool:
    """基线是否新鲜：基线中最新样本的 ts 在 now-BASELINE_FRESH_SEC 之后。"""
    if not samples:
        return False
    newest = _safe_float(samples[-1].ts, 0.0)
    return (now - newest) <= BASELINE_FRESH_SEC


# ---------------------------------------------------------------------------
# 判定（模块级纯函数：不碰文件、不碰全局状态，便于单测）
# ---------------------------------------------------------------------------
def evaluate(stats: object, samples: object, now: float | None = None) -> list[Alert]:
    """按"数据形状"评估一次扫描，返回命中的告警列表（可能为空）。

    只做判断、不落盘、不改状态；任何异常都降级为返回 []。

    注意：**版本号（wx_version / bundle_versions）不参与任何判断**，
    与历史样本不同也不会单独报警——它们只是标签。
    """
    try:
        current = _sanitize_stats(stats)
        if current is None:
            return []
        if now is None:
            now = _safe_float(current.ts, 0.0)
        now = _safe_float(now, 0.0)

        baseline = _baseline_window(samples)
        if not baseline or not _fresh_baseline(baseline, now):
            # 样本不足 / 没有近 30 分钟内的有效数据：只记录，不下结论
            return []

        keys = _safe_int(current.keys_seen)
        paired = _safe_int(current.paired)
        urls_full = _safe_int(current.urls_full)
        processes = _safe_int(current.processes)
        native_total = _safe_int(current.native_total)
        titled_native = _safe_int(current.titled_native)
        nick_seen = _safe_int(current.nick_seen)

        alerts: list[Alert] = []

        # 1) 读不到数据：微信进程在，但一个 decodeKey 都没见到（且有健康历史可比）
        if processes > 0 and keys == 0:
            alerts.append(Alert(
                kind="no_data",
                level="error",
                message="读不到视频号数据（可能内存结构/日志格式变了）",
                suggestion=(
                    "先重启微信后重试；若仍读不到，请反馈诊断包"
                    "（诊断窗口→复制报告），以便更新解析规则。"
                ),
                evidence={
                    "processes": processes,
                    "keys_seen": keys,
                    "baseline_samples": len(baseline),
                },
            ))

        # 2) 配对彻底失效：密钥有、完整地址也有，但一条都配不上
        pairing_broken = False
        if keys >= MIN_SAMPLE_KEYS and paired == 0 and urls_full == 0:
            pairing_broken = True
            alerts.append(Alert(
                kind="pairing_broken",
                level="error",
                message="密钥与地址配对失败（视频号前端字段可能变了）",
                suggestion=(
                    "先在视频号里刷新并重新播放一次；稍后更新解析规则/程序后再试；"
                    "仍失败请反馈诊断包。"
                ),
                evidence={
                    "keys_seen": keys,
                    "paired": paired,
                    "urls_full": urls_full,
                },
            ))

        # 3) 配对率明显下降（不到基线的一半）：pairing_broken 已报的不再重复
        if keys >= MIN_SAMPLE_KEYS and not pairing_broken:
            base_rate = _pairing_rate(baseline)
            current_rate = min(1.0, paired / float(keys)) if keys else 0.0
            if base_rate > 0 and current_rate < base_rate / 2.0:
                alerts.append(Alert(
                    kind="pairing_degraded",
                    level="warn",
                    message="密钥与地址配对率明显下降（视频号前端字段可能部分变化）",
                    suggestion=(
                        "先刷新视频号并稍后重试；若配对率持续偏低，请反馈诊断包。"
                    ),
                    evidence={
                        "keys_seen": keys,
                        "paired": paired,
                        "current_rate": round(current_rate, 3),
                        "baseline_rate": round(base_rate, 3),
                    },
                ))

        # 4) 标题关联失效：原生条目不少却全都没标题，且内存里能看到 nickname
        if native_total >= 3 and titled_native == 0 and nick_seen > 0:
            alerts.append(Alert(
                kind="title_broken",
                level="warn",
                message="标题关联失效（feed 缓存结构可能变了）",
                suggestion=(
                    "在界面右键「重新补全标题」后再试；仍无标题请反馈诊断包。"
                ),
                evidence={
                    "native_total": native_total,
                    "titled_native": titled_native,
                    "nick_seen": nick_seen,
                },
            ))

        return alerts
    except Exception:  # noqa: BLE001 —— 判定绝不能影响主流程
        logger.warning("健康判定失败（已忽略）", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# 记录器：采样 + 判定 + 节流落盘（线程安全）
# ---------------------------------------------------------------------------
class HealthRecorder:
    """健康采样 + 判定 + 原子落盘。任何异常都不得影响主流程。

    线程安全：内部 RLock 保护样本/去重状态/写文件，可被扫描线程与 GUI 线程并发调用。
    落盘节流：两次落盘至少间隔 MIN_INTERVAL 秒；判定与告警去重每次调用都做
    （去重状态最迟随下一次落盘写入 health.json）。
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._samples: list[ScanStats] = []
        self._last_record_ts = 0.0
        self._last_alert: dict[str, float] = {}
        self._load()

    def bind(self, path: Path | None) -> None:
        with self._lock:
            self.path = Path(path) if path else None
            self._load()

    def load(self) -> None:
        """从当前 path 重新加载 health.json（bind 已自动加载；界面/脚本可显式再读）。"""
        with self._lock:
            self._load()

    # ---- 内部：读盘 / 写盘 ----
    def _load(self) -> None:
        """从 health.json 恢复样本与去重状态；坏 JSON / 超大文件一律丢弃重建。"""
        path = self.path
        if path is None:
            return
        try:
            if not path.is_file():
                return
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                logger.warning("health.json 过大（%d 字节），丢弃重建", size)
                return
            raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(raw, dict):
                logger.warning("health.json 格式异常，丢弃重建")
                return

            samples: list[ScanStats] = []
            raw_samples = raw.get("samples")
            if isinstance(raw_samples, list):
                for item in raw_samples:
                    parsed = ScanStats.from_dict(item)
                    if parsed is not None:
                        samples.append(parsed)
            samples.sort(key=lambda item: _safe_float(item.ts, 0.0))
            samples = samples[-KEEP_SAMPLES:]

            last_alert: dict[str, float] = {}
            raw_alerts = raw.get("last_alert")
            if isinstance(raw_alerts, dict):
                for kind, ts in raw_alerts.items():
                    value = _safe_float(ts, -1.0)
                    if value >= 0:
                        last_alert[str(kind)] = value

            self._samples = samples
            self._last_alert = last_alert
            # 重启后延续"最近一次记录时间"，避免启动瞬间重复写盘
            if samples:
                self._last_record_ts = min(
                    _safe_float(samples[-1].ts, 0.0), time.time())
            else:
                self._last_record_ts = 0.0
        except Exception:  # noqa: BLE001 —— 读盘失败就当没有历史
            logger.warning("读取 health.json 失败（已忽略）", exc_info=True)

    def _persist(self) -> None:
        """原子写 health.json：同目录 .tmp → os.replace；失败只记日志不抛。"""
        path = self.path
        if path is None:
            return
        tmp_path: Path | None = None
        try:
            payload = {
                "version": HEALTH_VERSION,
                "samples": [item.to_dict() for item in self._samples],
                "last_alert": {
                    str(kind): round(_safe_float(ts), 3)
                    for kind, ts in self._last_alert.items()
                },
            }
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            data = text.encode("utf-8")
            if len(data) > MAX_FILE_BYTES:
                # 理论上到不了（ScanStats 字段都很小），兜底：只留最近一半
                keep = max(1, len(self._samples) // 2)
                self._samples = self._samples[-keep:]
                payload["samples"] = [item.to_dict() for item in self._samples]
                text = json.dumps(payload, ensure_ascii=False,
                                  separators=(",", ":"))
                data = text.encode("utf-8")
                if len(data) > MAX_FILE_BYTES:
                    logger.warning("health.json 仍然过大，放弃本次落盘")
                    return

            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            tmp_path = path.with_name(path.name + ".tmp")
            with open(tmp_path, "wb") as fh:
                fh.write(data)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, path)
            tmp_path = None
        except Exception:  # noqa: BLE001 —— 写盘失败不能影响抓取
            logger.warning("写入 health.json 失败（已忽略）", exc_info=True)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ---- 对外接口 ----
    def record(self, stats: ScanStats) -> list[Alert]:
        """记录一次扫描：每次都评估，节流落盘（<=30 秒一次），返回去重后的告警。

        返回的列表只包含"10 分钟内没提示过"的同类告警；落盘失败也不抛异常。
        """
        try:
            current = _sanitize_stats(stats)
            if current is None:
                return []
            now = _safe_float(current.ts, 0.0)
            with self._lock:
                # 判定每次都做（基线只取本次之前的样本）
                raw_alerts = evaluate(current, list(self._samples), now)

                # 同类告警 10 分钟去重：去重状态照样更新/持久化
                returned: list[Alert] = []
                for alert in raw_alerts:
                    last = self._last_alert.get(alert.kind)
                    if last is not None and 0 <= now - float(last) < ALERT_DEDUP_SEC:
                        continue
                    self._last_alert[alert.kind] = now
                    returned.append(alert)

                # 落盘严格节流：两次写盘至少间隔 MIN_INTERVAL 秒（评估不受影响）
                if (self._last_record_ts <= 0
                        or now - self._last_record_ts >= MIN_INTERVAL):
                    self._samples.append(current)
                    if len(self._samples) > KEEP_SAMPLES:
                        self._samples = self._samples[-KEEP_SAMPLES:]
                    self._last_record_ts = now
                    self._persist()
                return returned
        except Exception:  # noqa: BLE001 —— 自检绝不影响抓取主流程
            logger.warning("健康采样记录失败（已忽略）", exc_info=True)
            return []

    def baseline(self) -> dict:
        """当前基线：最近 20 条有效样本的密钥中位数 / 配对率 / 时间 / 条数。"""
        try:
            with self._lock:
                window = _baseline_window(list(self._samples))
            if not window:
                return {"keys_median": 0.0, "pairing_rate": 0.0,
                        "ts": 0.0, "samples": 0}
            keys = [_safe_int(item.keys_seen) for item in window]
            return {
                "keys_median": float(statistics.median(keys)),
                "pairing_rate": round(_pairing_rate(window), 4),
                "ts": _safe_float(window[-1].ts, 0.0),
                "samples": len(window),
            }
        except Exception:  # noqa: BLE001
            logger.warning("读取健康基线失败（已忽略）", exc_info=True)
            return {"keys_median": 0.0, "pairing_rate": 0.0, "ts": 0.0,
                    "samples": 0}

    def last_healthy(self) -> dict | None:
        """最近一条有效样本（keys_seen>=5）的 dict，附带可读时间；没有则 None。"""
        try:
            with self._lock:
                samples = list(self._samples)
            valid = [item for item in samples
                     if _safe_int(item.keys_seen) >= MIN_SAMPLE_KEYS]
            if not valid:
                return None
            latest = max(valid, key=lambda item: _safe_float(item.ts, 0.0))
            data = latest.to_dict()
            data["time"] = _format_ts(latest.ts)
            return data
        except Exception:  # noqa: BLE001
            logger.warning("读取最近健康样本失败（已忽略）", exc_info=True)
            return None

    def summary_lines(self) -> list[str]:
        """诊断窗口用的 2~4 行中文摘要：最近正常时间 / 版本标签 / 当前告警。"""
        try:
            with self._lock:
                samples = list(self._samples)
            now = time.time()
            lines: list[str] = []

            valid = [item for item in samples
                     if _safe_int(item.keys_seen) >= MIN_SAMPLE_KEYS]
            if valid:
                latest = max(valid, key=lambda item: _safe_float(item.ts, 0.0))
                window = _baseline_window(samples)
                keys_median = (statistics.median(
                    [_safe_int(item.keys_seen) for item in window])
                    if window else 0.0)
                rate = _pairing_rate(window)
                clock = _format_ts(latest.ts, "%H:%M") or "--:--"
                lines.append(
                    "【健康自检】最近正常 %s｜有效样本 %d 条｜密钥中位数 %.0f｜配对率 %.0f%%"
                    % (clock, len(valid), keys_median, rate * 100.0))
            else:
                lines.append("【健康自检】最近正常：暂无（还没有足够有效的扫描样本）")

            newest_sample: ScanStats | None = None
            if samples:
                newest_sample = max(
                    samples, key=lambda item: _safe_float(item.ts, 0.0))
            wx_version = (newest_sample.wx_version if newest_sample else "") or ""
            bundles = (list(newest_sample.bundle_versions)
                       if newest_sample else [])
            lines.append("【版本标签】微信 %s｜视频号 %s（只做记录，不据此判断）"
                         % (wx_version or "未知",
                            "、".join(str(b) for b in bundles if b) or "未知"))

            alerts: list[Alert] = []
            if newest_sample is not None:
                earlier = [item for item in samples if item is not newest_sample]
                alerts = evaluate(newest_sample, earlier, now)
            if alerts:
                kinds = "、".join("%s(%s)" % (item.kind, item.level)
                                  for item in alerts)
                lines.append("告警：%s —— %s" % (kinds, alerts[0].message))
            else:
                lines.append("告警：无")

            if newest_sample is not None:
                gap = now - _safe_float(newest_sample.ts, now)
                if gap > BASELINE_FRESH_SEC:
                    lines.append(
                        "【提示】已有 %d 分钟没有新样本（超过 30 分钟暂不判断，"
                        "请先扫描一次）" % max(1, int(gap // 60)))
                elif not alerts and _safe_int(newest_sample.keys_seen) < MIN_SAMPLE_KEYS:
                    lines.append(
                        "【提示】最近一次扫描样本不足（密钥 %d 个），只记录不报警"
                        % _safe_int(newest_sample.keys_seen))
            return lines[:4]
        except Exception:  # noqa: BLE001
            logger.warning("生成健康摘要失败（已忽略）", exc_info=True)
            return ["【健康自检】读取失败（已忽略）"]

    def reset(self) -> None:
        """清空内存里的样本与告警去重状态（health.json 文件保留，可作基线）。"""
        with self._lock:
            self._samples = []
            self._last_alert = {}
            self._last_record_ts = 0.0


# 全局单例：GUI/app 启动时 bind 到 <data_dir>/health.json
RECORDER = HealthRecorder()
