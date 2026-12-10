#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频号采集器 - tkinter 图形界面（左右分栏 + 深/浅色主题 + 封面缩略图）

界面结构:
    顶部工具条 : 监听状态圆点 + 状态文字 + [开始/停止监听]（主按钮）
                 搜索框（实时过滤）+ 状态筛选 + [主题: ...] + [设置] + [诊断]
    主体分栏   : 左（weight 3）作品列表 Treeview：状态 / 标题 / 作者 / 时长
                 右（weight 2）详情卡片：封面 320x180 / 标题 / 元信息 / 路径 / 操作按钮
    底部       : 队列进度条 + 统计文字 + [下载选中][全部下载][删除选中][打开输出目录][日志]
    日志面板   : 只读 Text，默认折叠，展开后约 120px
    空状态     : 列表为空时在左面板中央显示三步引导

线程模型（见 技术方案.md 第 5 节）:
    * 主线程: tkinter 事件循环；root.after(POLL_MS, _pump) 消费 queue.Queue
    * 扫描线程: 循环调用 scanner.scan_once()，结果只放进队列（带"代数"丢弃过期结果）
    * 下载线程: tasks.Downloader 内部线程；on_event 回调里只 queue.put
    * 封面线程: covers.fetch_png() 做网络与解码；make_photo() 必须回主线程执行
    * 诊断线程: diagnostics.collect() + scan_probe()，结果只进队列

约定: 任何非主线程代码都不得访问 tkinter 控件或变量。
导入本模块没有副作用：不创建窗口、不启动线程、不读写磁盘。
"""
from __future__ import annotations

import json
import os
import platform
import queue
import re
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import covers, theme
from .errors import hint_of, label_of
from .rules_update import GITHUB_RULES_URL
from .scanner import MediaItem, refresh_meta, scan_once
from .store import Store
from .tasks import Downloader
from .updater import GITHUB_UPDATE_URL

__all__ = ["VideoApp", "main"]


# ---------------------------------------------------------------- 路径与常量

def _app_root() -> Path:
    """源码运行时是项目根目录；PyInstaller 打包后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        try:
            return Path(sys.executable).resolve().parent
        except OSError:
            pass
    return Path(__file__).resolve().parent.parent


APP_ROOT = _app_root()
DATA_DIR = APP_ROOT / "data"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "index.db"
DEFAULT_OUT_DIR = APP_ROOT / "downloads"

APP_TITLE = "视频号采集器"
POLL_MS = 200                 # 主线程轮询事件队列的间隔（毫秒）
LOG_MAX_LINES = 2000          # 日志面板最多保留行数
COVER_W, COVER_H = 320, 180   # 封面区域尺寸
COVER_CACHE_LIMIT = 48        # 最多缓存多少张 PhotoImage（防止内存无限增长）

DEFAULT_GEOMETRY = "1180x720"
MIN_WIDTH, MIN_HEIGHT = 980, 620

SEARCH_PLACEHOLDER = "搜索作者或标题…"
EMPTY_TITLE = "还没有作品"
EMPTY_GUIDE = ("① 点上方「开始监听」\n"
               "② 在微信里播放一个视频号视频\n"
               "③ 几秒内会自动出现在这里\n\n"
               "只显示最近 1 小时有播放活动的作品（含正在播放的）")

# 列表只显示最近这段时间内有播放活动的作品，避免把很久以前的历史全倒出来
RECENT_WINDOW_SEC = 3600.0
EMPTY_NO_MATCH_TITLE = "没有匹配的作品"
EMPTY_NO_MATCH_BODY = "试试清空搜索关键词，或把筛选切回「全部」"

# 状态筛选下拉框（“下载中”包含 排队中/探测中/下载中/解密中 这些过渡态）
FILTER_CHOICES = ("全部", "待下载", "下载中", "已完成", "失败", "已过期")

# 重启后视为“待下载”的临时状态
TRANSIENT_STATUSES = {"排队中", "探测中", "下载中", "解密中"}

_STATUS_ORDER = ["待下载", "排队中", "探测中", "下载中", "解密中",
                 "已完成", "失败", "已过期"]
_STATUS_RANK = {name: idx for idx, name in enumerate(_STATUS_ORDER)}

# 状态 -> Treeview 彩色 tag
_STATUS_TAGS = {
    "待下载": "sub",
    "排队中": "info",
    "探测中": "info",
    "下载中": "info",
    "解密中": "info",
    "已完成": "ok",
    "失败": "err",
    "已过期": "warn",
}

# 状态 -> 调色板键（详情卡片的状态彩色标签）
_STATUS_COLORS = {
    "待下载": "sub",
    "排队中": "info",
    "探测中": "info",
    "下载中": "info",
    "解密中": "info",
    "已完成": "ok",
    "失败": "err",
    "已过期": "warn",
}

# ---- 缺失标题 UX（v2.8 W5）----
TITLE_PENDING = "标题获取中…"          # 发现 60 秒内、真实标题还没到
TITLE_NONE = "无标题"                  # 超过 60 秒仍是占位
TITLE_PENDING_SEC = 60.0               # 等待真实标题的阈值（秒）
TITLE_PLACEHOLDER_PREFIX = "视频号作品 "   # scanner 无标题时生成的占位标题前缀

# title_source（scanner / metaindex）-> 详情卡片里的中文来源说明
TITLE_SOURCE_LABELS = {
    "json": "JSON 数据",
    "media": "媒体地址",
    "feed": "feed 缓存",
    "cache": "本地缓存",
    "proto": "proto 原生",
}

META_CACHE_FILENAME = "meta_cache.json"     # 标题缓存文件名（放 data/ 下）
TITLE_TICK_SEC = 5.0                        # 刷新「标题获取中…/无标题」的检查间隔（秒）

# v2.9.1：规则热更新来源 -> 中文说明（设置/诊断展示用）
RULE_SOURCE_LABELS = {
    "local": "本地覆盖",
    "remote": "远程下载",
    "json": "内置 compat.json",
    "default": "内置默认值",
}

# v2.10.0：自动更新 / 托盘
UPDATE_AUTO_CHECK_DELAY_MS = 3000         # 主窗口启动后多久触发自动检查（毫秒）
UPDATE_CHECK_INTERVAL_SEC = 86400.0       # 自动检查每日最多一次
UPDATE_DOWNLOAD_DIRNAME = "updates"       # 更新包下载到 data/updates/
UPDATE_DEFAULT_TIMEOUT = 10.0

_SORT_COLUMNS = ("status", "title", "author", "duration")
_COLUMN_TITLES = {"status": "状态", "title": "标题", "author": "作者", "duration": "时长"}

_GEOMETRY_RE = re.compile(r"^\d{1,4}x\d{1,4}(?:[+-]\d{1,5}[+-]\d{1,5})?$")

# 快捷键需要避让的控件类型（这些控件里 Delete/Enter/Ctrl+A 有自己的含义）
_TEXT_INPUT_CLASSES = {
    "TEntry", "Entry", "Text", "TSpinbox", "Spinbox", "TCombobox",
    "TButton", "Button", "TCheckbutton", "Checkbutton",
    "TRadiobutton", "Radiobutton", "TMenubutton",
}

DEFAULT_CONFIG = {
    "out_dir": str(DEFAULT_OUT_DIR),
    "workers": 6,
    "interval": 2,
    "auto_download": False,
    "theme": "system",              # system / light / dark
    "monitor_autostart": False,     # 启动时自动开始监听（默认关，由用户手动点「开始监听」）
    "config_version": 3,            # 配置版本：v2 起默认不自动监听；v3 起有模板/日志/热键
    "window_geometry": "",          # 例如 1180x720+100+80
    "sash": 0,                      # 左右分栏位置（像素）
    "filename_template": "{author}_{title}_{dur}",  # 空=沿用 v2.6 命名
    "log_level": "INFO",            # 日志落盘级别（DEBUG/INFO/WARNING/ERROR）
    "hotkey_enabled": False,        # 全局热键 Ctrl+Alt+D 立即扫描
    "cache_titles": True,           # v2.8：标题缓存落盘 data/meta_cache.json
    "rules_url": GITHUB_RULES_URL,  # 自定义 HTTPS 文件地址，留空关闭规则检查
    "rules_auto_check": True,       # v2.9.1：启动时自动检查规则更新（每天一次）
    "network_proxy": "",            # v2.10.0：可选网络代理（如 http://127.0.0.1:<端口>）
    "close_to_tray": True,          # v2.10.0：关闭窗口时最小化到托盘（继续监听）
    "update_url": GITHUB_UPDATE_URL,  # 自定义 HTTPS 清单地址，留空关闭版本检查
    "update_auto_check": True,      # v2.10.0：启动后自动检查更新（每天一次）
    "update_last_check_ts": 0.0,    # v2.10.0：上次检查更新时间（每日节流，跨重启保留）
}

# 日志级别白名单（配置校验用）
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


# ---------------------------------------------------------------- 小工具函数

def _clamp_int(value, default: int, lo: int, hi: int) -> int:
    """把任意输入转成 [lo, hi] 内的整数，失败时返回 default。"""
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def _one_line(text, limit: int | None = None) -> str:
    """去掉换行/制表符，压缩空白，可选截断（用于单行显示）。"""
    value = str(text or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    value = re.sub(r"\s+", " ", value).strip()
    if limit and len(value) > limit:
        value = value[: max(1, limit - 1)] + "…"
    return value


def _shorten_path(path: str, limit: int = 72) -> str:
    """长路径中间省略，保留盘符/开头和文件名。"""
    value = str(path or "")
    if len(value) <= limit:
        return value
    head = max(8, limit // 2)
    tail = max(8, limit - head - 1)
    return value[:head] + "…" + value[-tail:]


def _fmt_duration(seconds) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "-"
    if total <= 0:
        return "-"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _fmt_size(num_bytes) -> str:
    try:
        size = int(num_bytes)
    except (TypeError, ValueError):
        return "-"
    if size <= 0:
        return "-"
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _fmt_time(timestamp) -> str:
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "-"


def _parse_ts(value) -> float:
    """把配置里的时间戳转成 float；坏值/负数返回 0.0（v2.10.0 自动更新用）。"""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return 0.0
    return ts if ts > 0 else 0.0


def _app_version() -> str:
    """当前程序版本（读 wechat_dl.__version__；失败返回 "?"）。"""
    try:
        from . import __version__
        return str(__version__ or "?")
    except Exception:  # noqa: BLE001 - 版本号读不到不能影响界面
        return "?"


def _open_in_explorer(path) -> bool:
    """在系统文件管理器里打开目录（Windows 用 os.startfile）；失败返回 False。"""
    target = str(path or "")
    if not target:
        return False
    try:
        if sys.platform == "win32":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", target])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception:  # noqa: BLE001 - 打不开文件夹只记日志
        return False


def _call_with_optional_proxy(func, *args, proxy: str = "", **kwargs):
    """调用支持 ``proxy`` 参数的拉取函数（v2.10.0）。

    代理为空时按旧签名调用（不传 proxy，兼容只接受旧参数的模块/测试替身）；
    配置了代理时传 ``proxy=...``，模块还没有该参数（TypeError）则退回旧签名。
    """
    text = str(proxy or "").strip()
    if text:
        try:
            return func(*args, proxy=text, **kwargs)
        except TypeError:
            pass
    return func(*args, **kwargs)


def _display_name(item: MediaItem) -> str:
    author = (item.author or "").strip()
    title = (item.title or "").strip() or "无标题"
    return f"{author} / {title}" if author else title


def _is_placeholder_title(title) -> bool:
    """是否是占位标题：空串 / `视频号作品 HH:MM:SS` / 「标题获取中…」/「无标题」。

    只有真实标题才返回 False；「标题获取中…」「无标题」也算占位，
    这样同一个作品被反复刷新时占位文案不会把真实标题覆盖掉。
    """
    text = str(title or "").strip()
    if not text:
        return True
    return text.startswith(TITLE_PLACEHOLDER_PREFIX) or text in (TITLE_PENDING, TITLE_NONE)


def _title_display(item: MediaItem, now: float | None = None) -> str:
    """列表/详情展示用的标题：真实标题 >「标题获取中…」（60 秒内）>「无标题」。"""
    title = str(getattr(item, "title", "") or "").strip()
    if not _is_placeholder_title(title):
        return title
    try:
        discovered = float(getattr(item, "discovered", 0.0) or 0.0)
    except (TypeError, ValueError):
        discovered = 0.0
    current = time.time() if now is None else float(now)
    if discovered > 0 and current - discovered <= TITLE_PENDING_SEC:
        return TITLE_PENDING
    return TITLE_NONE


def _should_replace_title(old_title, new_title) -> bool:
    """
    是否用新标题替换旧标题：

    * 占位 -> 真实：替换；
    * 真实 -> 真实：仅当新标题**不更短**且内容不同（v2.8 对抗审查 A3：
      先读到的截断/错配标题允许被更完整的新标题纠正，但不允许来回抖动成更短的坏标题）；
    * 绝不用占位文案覆盖真实标题。
    """
    new = str(new_title or "").strip()
    if not new or _is_placeholder_title(new):
        return False
    old = str(old_title or "").strip()
    if _is_placeholder_title(old):
        return True
    return new != old and len(new) >= len(old)


def _title_source_label(source) -> str:
    """json/media/feed/cache/proto -> 中文来源；未知或空返回空串。"""
    key = str(source or "").strip().lower()
    return TITLE_SOURCE_LABELS.get(key, "")


def _title_source_text(source) -> str:
    """详情卡片里的标题来源文案；未知/空来源返回空串（不显示该行）。"""
    label = _title_source_label(source)
    return f"标题来源：{label}" if label else ""


def _fmt_stats(stats) -> str:
    """把 Store.stats() 的 dict 格式化成“待下载 2，已完成 5”这样的文字。"""
    if not isinstance(stats, dict) or not stats:
        return "暂无作品"
    parts = [f"{key} {stats[key]}" for key in _STATUS_ORDER if key in stats]
    parts.extend(f"{key} {value}" for key, value in stats.items()
                 if key not in _STATUS_ORDER)
    return "，".join(parts)


def _check_writable(path: Path) -> tuple[bool, str]:
    """检查目录是否可写（会创建目录并写一个临时探测文件）。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"无法创建目录: {exc}"
    probe = path / f".write_test_{os.getpid()}_{int(time.time() * 1000)}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, ""
    except OSError as exc:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False, str(exc)


def _decode_json_bytes(raw: bytes):
    """配置文件优先 UTF-8，兼容旧版可能出现的 GBK 编码。"""
    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return json.loads(raw.decode(encoding))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_error = exc
            continue
    raise ValueError(f"无法解析配置文件: {last_error}")


def _match_filter(status: str, key: str) -> bool:
    status = status or "待下载"
    if key == "全部":
        return True
    if key == "下载中":
        return status in TRANSIENT_STATUSES
    if key == "失败":
        # 失败条目 status 恒为「失败」；兼容历史里可能出现的「失败·原因」写法
        return status == "失败" or status.startswith("失败")
    return status == key


def _failure_status_text(kind: str) -> str:
    """状态列失败文案：有分类时显示「失败·地址过期」，无分类沿用「失败」。"""
    kind = str(kind or "").strip()
    return f"失败·{label_of(kind)}" if kind else "失败"


def _error_payload_parts(payload) -> tuple[str, str, str, str]:
    """解析下载 error 事件 payload，返回 (kind, message, hint, label)。

    兼容两种格式：
      * 新格式 dict：{"kind","message","hint","label"}（wechat_dl.errors.payload_of）
      * 旧格式 str：整串当作 message，kind 为空
    """
    if isinstance(payload, dict):
        kind = str(payload.get("kind") or "").strip()
        message = str(payload.get("message") or payload.get("error") or "").strip()
        hint = str(payload.get("hint") or "").strip()
        label = str(payload.get("label") or "").strip()
        if kind and not label:
            label = label_of(kind)
        if kind and not hint:
            hint = hint_of(kind)
        if not message:
            message = label or kind or "下载失败"
        return kind, message, hint, label
    message = str(payload or "").strip()
    return "", message, "", ""


# ---------------------------------------------------------------- 诊断降级实现

def _fallback_diag_text(snapshot: dict) -> str:
    """wechat_dl.diagnostics 不可用时的降级诊断报告（在后台线程执行）。"""
    lines = ["===== 基础诊断（内置降级实现）====="]
    lines.append(f"Python 版本: {sys.version.split()[0]}  "
                 f"64 位: {sys.maxsize > 2 ** 32}")
    lines.append(f"解释器路径: {sys.executable}")
    lines.append(f"平台: {platform.platform()}")
    lines.append(f"当前时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    procs: list[tuple[int, str]] = []
    try:
        from .memory import list_wechat_pids
        procs = list_wechat_pids()
    except Exception as exc:  # noqa: BLE001 - 诊断不能因为取进程失败而崩
        lines.append(f"微信进程检测失败: {type(exc).__name__}: {exc}")
    lines.append(f"微信进程数: {len(procs)}")
    for pid, name in procs[:10]:
        lines.append(f"  - {name} (PID {pid})")

    out_dir = Path(snapshot.get("out_dir") or DEFAULT_OUT_DIR)
    writable, why = _check_writable(out_dir)
    lines.append(f"输出目录: {out_dir} -> {'可写' if writable else '不可写: ' + why}")
    lines.append(f"作品统计: {_fmt_stats(snapshot.get('stats'))}")
    lines.append(f"索引数据库: {snapshot.get('db_path')}")
    return "\n".join(lines)


def _runtime_diag_text(snapshot: dict) -> str:
    """界面自己的运行状态（最近扫描、队列、主题、封面、目录等）。"""
    last = snapshot.get("last_scan") or {}
    listening = bool(snapshot.get("listening"))
    count = _clamp_int(last.get("count"), 0, 0, 10 ** 9)
    try:
        elapsed = float(last.get("elapsed") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    when = _fmt_time(last.get("time")) if last.get("time") else "尚未扫描"

    lines = ["===== 界面运行状态 ====="]
    lines.append(f"监听状态: {'监听中' if listening else '已停止'}")
    lines.append(f"最近一次扫描: {count} 条 / {elapsed:.2f} 秒（{when}）")
    error = str(last.get("error") or "").strip()
    if error:
        lines.append(f"上次扫描错误: {error}")
    lines.append(f"主题: {theme.mode_label(str(snapshot.get('theme') or 'system'))}")
    if snapshot.get("cover_ok"):
        lines.append(f"封面: Pillow 可用，已缓存 {snapshot.get('cover_cached', 0)} 张")
    else:
        lines.append(f"封面: 不可用（{snapshot.get('cover_reason') or '未安装 Pillow'}）")
    lines.append(f"作品统计: {_fmt_stats(snapshot.get('stats'))}")
    # v2.9.0：解析健康摘要（版本号只是标签，判定看数据形状）
    try:
        from . import health as health_mod
        for line in (health_mod.RECORDER.summary_lines() or [])[:2]:
            text = str(line or "").strip()
            if text:
                lines.append("解析健康: " + text)
    except Exception:  # noqa: BLE001
        pass
    # v2.9.1：规则热更新来源（老 snapshot 没有 rules 键时整行跳过）
    rules_info = snapshot.get("rules")
    if isinstance(rules_info, dict):
        rules_source = str(rules_info.get("active_source") or "").strip()
        if rules_source:
            try:
                rules_version = int(rules_info.get("rules_version") or 0)
            except (TypeError, ValueError):
                rules_version = 0
            version_part = f"（v{rules_version}）" if rules_version > 0 else ""
            lines.append(f"规则来源: {rules_source}{version_part}")
    lines.append(f"列表条目: {snapshot.get('items', 0)} 条"
                 f"（当前筛选后 {snapshot.get('view', 0)} 条）；"
                 f"下载队列等待: {snapshot.get('pending', 0)} 个")
    lines.append(f"扫描间隔: {snapshot.get('interval')} 秒；"
                 f"并发数: {snapshot.get('workers')}")

    out_dir = Path(snapshot.get("out_dir") or DEFAULT_OUT_DIR)
    writable, why = _check_writable(out_dir)
    if writable:
        lines.append(f"输出目录: {out_dir} -> 可写")
    else:
        lines.append(f"输出目录: {out_dir} -> 不可写: {why}")
    lines.append(f"数据目录: {DATA_DIR}")
    cache_on = bool(snapshot.get("cache_titles"))
    cache_path = str(snapshot.get("meta_cache") or "")
    lines.append("标题缓存: " + ("开启" if cache_on else "关闭（不落盘，已有缓存保留）")
                 + (f"（{cache_path}）" if cache_path else ""))
    return "\n".join(lines)


def _rules_diag_text(data_dir=None) -> str:
    """v2.9.1：诊断报告里的「规则热更新」段（来源 / 生效文件 / 版本 / 最近检查）。

    只读本地状态（rules_update.status 不联网、不写盘），任何异常都降级成一行说明，
    绝不抛给诊断线程；data_dir 默认取界面用的 DATA_DIR。
    """
    lines = ["===== 规则热更新 ====="]
    target_dir = DATA_DIR if data_dir is None else data_dir
    try:
        from . import rules_update
    except Exception as exc:  # noqa: BLE001 - 模块不可用也要能出报告
        lines.append(f"规则模块不可用: {type(exc).__name__}: {exc}")
        return "\n".join(lines)
    try:
        info = rules_update.status(target_dir)
    except Exception as exc:  # noqa: BLE001 - 规则状态失败不能拖垮诊断
        lines.append(f"规则状态读取失败: {type(exc).__name__}: {exc}")
        return "\n".join(lines)
    if not isinstance(info, dict):
        lines.append("规则状态不可用")
        return "\n".join(lines)

    source = str(info.get("active_source") or "").strip() or "未知"
    source_label = RULE_SOURCE_LABELS.get(source, "")
    lines.append(f"生效来源: {source}" + (f"（{source_label}）" if source_label else ""))
    active_path = str(info.get("active_path") or "").strip()
    lines.append(f"生效文件: {active_path}" if active_path else "生效文件: （无，使用内置规则）")

    try:
        rules_version = int(info.get("rules_version") or 0)
    except (TypeError, ValueError):
        rules_version = 0
    if rules_version > 0:
        lines.append(f"远程规则版本: v{rules_version}")
    else:
        lines.append("远程规则版本: 尚未下载远程规则")
    lines.append("规则文件: 本地覆盖 %s / 远程下载 %s" % (
        "有" if info.get("local_exists") else "无",
        "有" if info.get("remote_exists") else "无"))

    checked_ts = info.get("checked_ts")
    if checked_ts:
        lines.append(f"最近检查: {_fmt_time(checked_ts)}")
        checked_url = str(info.get("url") or "").strip()
        if checked_url:
            lines.append(f"检查地址: {checked_url}")
    else:
        lines.append("最近检查: 尚未检查")
    result = str(info.get("result") or "").strip()
    lines.append(f"上次结果: {result or '无'}")
    error = str(info.get("error") or "").strip()
    lines.append("上次错误: " + (error if error else "无"))
    return "\n".join(lines)


def _coverage_from_scan(scan) -> dict | None:
    """从 scan_probe() 结果里取 coverage（兼容 dict / 对象、新老 diagnostics）。"""
    if scan is None:
        return None
    coverage = None
    if isinstance(scan, dict):
        coverage = scan.get("coverage")
    if coverage is None:
        coverage = getattr(scan, "coverage", None)
    return coverage if isinstance(coverage, dict) else None


def _coverage_report_lines(coverage, index_coverage=None) -> list[str]:
    """把标题覆盖率格式化成诊断报告行；coverage 缺失时降级成索引规模。

    measure-dev 的 diagnostics.format_report() 已经会输出覆盖率时，
    调用方应先判断文本里是否已有「标题覆盖率」，避免重复。
    """
    lines: list[str] = []
    if isinstance(coverage, dict):
        try:
            total = int(coverage.get("total") or 0)
            titled = int(coverage.get("titled") or 0)
        except (TypeError, ValueError):
            total = titled = 0
        if coverage:
            try:
                rate = float(coverage.get("rate"))
            except (TypeError, ValueError):
                rate = titled * 100.0 / total if total else 0.0
            if total == 0:
                rate = 0.0
            lines.append(f"标题覆盖率：{int(round(rate))}%（{titled}/{total}）")

            by_source = coverage.get("by_source")
            parts: list[str] = []
            if isinstance(by_source, dict):
                ordered = [key for key in TITLE_SOURCE_LABELS if key in by_source]
                ordered += [key for key in by_source if key not in TITLE_SOURCE_LABELS]
                for key in ordered:
                    try:
                        count = int(by_source.get(key) or 0)
                    except (TypeError, ValueError):
                        count = 0
                    label = TITLE_SOURCE_LABELS.get(str(key), str(key))
                    if count > 0:
                        parts.append(f"{label} {count}")
            if parts:
                lines.append("标题来源分布：" + " / ".join(parts))

            index = coverage.get("index")
            if not isinstance(index, dict) and isinstance(index_coverage, dict):
                index = index_coverage
            if isinstance(index, dict):
                try:
                    feeds = int(index.get("feeds") or 0)
                    media = int(index.get("media") or 0)
                except (TypeError, ValueError):
                    feeds = media = 0
                if feeds or media:
                    lines.append(f"标题索引：feeds {feeds} / media {media}")
            return lines

    # diagnostics 还没提供 coverage 时兜底：至少把本地索引规模显示出来
    if isinstance(index_coverage, dict):
        try:
            feeds = int(index_coverage.get("feeds") or 0)
            media = int(index_coverage.get("media") or 0)
            titled_feeds = int(index_coverage.get("titled_feeds") or 0)
            titled_media = int(index_coverage.get("titled_media") or 0)
        except (TypeError, ValueError):
            feeds = media = titled_feeds = titled_media = 0
        if feeds or media:
            lines.append("标题覆盖率：本次诊断未获取（诊断模块版本较旧）")
            lines.append(f"标题索引：feeds {feeds} / media {media}"
                         f"（有标题 feeds {titled_feeds} / media {titled_media}）")
    return lines


# ---------------------------------------------------------------- 主界面

class VideoApp:
    """图形界面主类。构造时只建控件，不启动扫描/下载线程，不打开可见窗口。"""

    def __init__(self, root: tk.Tk):
        self.root = root

        # 跨线程通信唯一通道
        self.events: queue.Queue = queue.Queue()

        # 数据
        self.items: dict[str, MediaItem] = {}       # media_id -> MediaItem
        self._view_ids: list[str] = []              # 当前列表实际渲染的 media_id（有序）
        self.store: Store | None = None
        self._db_path: Path = DB_PATH
        self.downloader: Downloader | None = None

        # 扫描线程
        self._scan_thread: threading.Thread | None = None
        self._scan_stop: threading.Event | None = None
        self._scan_trigger: threading.Event | None = None
        self._scan_gen = 0                          # 扫描线程代数：丢弃过期结果
        self._scan_interval = 2.0
        self._listening = False
        self._oneshot_pending = False
        self._force_full_next = False
        self._baseline: set[str] | None = None
        self._recent_window = RECENT_WINDOW_SEC
        self._latest_media: dict[str, MediaItem] = {}

        # 下载 / 进度
        self._workers_current = 6
        self._progress: dict[str, int] = {}         # media_id -> 0..100
        self._current_mid: str | None = None        # 当前正在下载的作品
        self._current_text = ""
        self._scan_text = ""

        # 最近一次扫描
        self.last_scan = {"elapsed": 0.0, "count": 0, "time": 0.0, "error": ""}
        self._last_scan_error = ""
        self._scan_error_count = 0

        # 封面缓存（PhotoImage 必须由 Python 侧持有引用，否则会被 GC 回收成空白）
        self._cover_photos: dict[str, object] = {}
        self._cover_failed: set[str] = set()
        self._cover_inflight: set[str] = set()
        self._cover_photo = None
        self._current_cover_url = ""
        self._cover_placeholder_text = ""

        # 搜索 / 筛选 / 排序
        self._search_ph_active = False
        self._sort_col: str | None = None
        self._sort_desc = False

        # 界面状态
        self._suppress_select = False
        self._sash_guard = False
        self._log_visible = False
        self._pump_after_id: str | None = None
        self._sash_after_id: str | None = None
        self._autostart_after_id: str | None = None
        self._diag_pending = False
        self._rules_check_pending = False    # v2.9.1：规则更新检查线程是否在跑
        self._settings_win: tk.Toplevel | None = None
        self._detail_ids: list[str] = []
        self._closing = False
        self._force_quit = False         # v2.10.0：托盘「退出」/更新安装时置 True，跳过最小化到托盘
        self._hotkey_handle = None       # 全局热键句柄（hotkey 模块可用时）
        self._file_logger = None         # 文件日志器（applog 模块可用时）

        # v2.10.0 W3：系统托盘（只在 Windows 且窗口可见时创建；失败自动回退直接退出）
        self._tray = None
        self._close_to_tray = True
        self._tray_tip_shown = False

        # v2.10.0 W2：自动更新（网络/下载全部在后台线程，结果只走 self.events）
        self._update_url = ""
        self._update_auto = True
        self._update_last_check_ts = 0.0
        self._update_last_result = ""
        self._update_info = None
        self._update_check_pending = False
        self._update_download_pending = False
        self._update_progress_pct = None   # None=没有更新下载；0..100=下载进度
        self._update_auto_after_id = None

        # v2.8 标题补全 / 本地缓存
        self._cache_titles = True                    # 标题缓存开关（cache_titles）
        self._title_refresh_pending = False          # 「重新补全标题」是否在跑
        self._title_tick_next = 0.0                  # 下次检查占位标题超时的时刻

        # 主题
        self._theme_mode = "system"
        self.palette = theme.palette(theme.resolve("system"))

        # 配置
        self._startup_notes: list[str] = []
        cfg = self._load_config()
        self._cfg = cfg
        self._theme_mode = cfg["theme"]
        self._cfg_geometry = cfg["window_geometry"]
        self._cfg_sash = int(cfg["sash"])

        self._build_vars(cfg)
        self._init_file_logger()          # 可选：日志落盘（applog 不存在时静默跳过）
        self._build_ui()
        self._open_store()
        self._apply_cache_titles(persist=False, notify=False)   # 按开关绑定/解绑缓存
        self._load_history()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.report_callback_exception = self._on_callback_error

        for note in self._startup_notes:
            self._log(note)
        self._log(f"程序已启动（主题: {theme.mode_label(self._theme_mode)}）")
        if self._cache_titles:
            self._log(f"标题缓存: 开（{self._meta_cache_path()}）")
        else:
            self._log("标题缓存: 关（不写 meta_cache.json，已有缓存保留）")
        self._log("操作顺序：点「开始监听」-> 在微信里播放视频号视频 -> "
                  "作品自动出现在左侧列表")

        self._refresh_stats()
        self._refresh_view()
        self._refresh_detail()
        self._set_listening_ui()
        self._pump()

        # v2.10.0：托盘常驻 + 启动约 3 秒后自动检查更新（不阻塞启动、不和首轮扫描抢资源）
        self._schedule_tray_init()
        self._schedule_auto_update_check()

        if self._hotkey_enabled:
            self._setup_hotkey()

        if cfg["monitor_autostart"]:
            self._autostart_after_id = self.root.after(200, self._autostart_monitor)
        else:
            self._log("未开始监听：请点上方「开始监听」按钮开始抓取")

    # ============================================================ 构建界面

    def _build_vars(self, cfg: dict) -> None:
        self.var_out_dir = tk.StringVar(value=str(cfg["out_dir"]))
        self.var_workers = tk.StringVar(value=str(cfg["workers"]))
        self.var_interval = tk.StringVar(value=str(cfg["interval"]))
        self.var_auto = tk.BooleanVar(value=bool(cfg["auto_download"]))
        self.var_autostart = tk.BooleanVar(value=bool(cfg["monitor_autostart"]))

        # v2.7 新增配置（v<3 的老配置缺失时由 DEFAULT_CONFIG 补齐，不覆盖已有值）
        self._filename_template = str(cfg.get("filename_template") or "")
        self._log_level = str(cfg.get("log_level") or "INFO")
        self._hotkey_enabled = bool(cfg.get("hotkey_enabled"))
        self.var_filename_template = tk.StringVar(value=self._filename_template)
        self.var_log_level = tk.StringVar(value=self._log_level)
        self.var_hotkey = tk.BooleanVar(value=self._hotkey_enabled)
        self._cache_titles = bool(cfg.get("cache_titles", True))
        self.var_cache_titles = tk.BooleanVar(value=self._cache_titles)
        self.var_template_preview = tk.StringVar(value="")
        self.var_filename_template.trace_add(
            "write", self._on_template_var_changed)

        # v2.9.1：规则热更新（配置只存地址/开关；规则文件在 data/rules/ 下）
        self._rules_url = str(cfg.get("rules_url") or "").strip()
        self._rules_auto = bool(cfg.get("rules_auto_check", True))
        self.var_rules_url = tk.StringVar(value=self._rules_url)
        self.var_rules_auto = tk.BooleanVar(value=self._rules_auto)

        # v2.10.0：可选网络代理（规则更新 / 自动更新访问 GitHub raw 用；空=直连）
        self._network_proxy = str(cfg.get("network_proxy") or "").strip()
        self.var_network_proxy = tk.StringVar(value=self._network_proxy)

        self.var_search = tk.StringVar()
        self.var_filter = tk.StringVar(value=FILTER_CHOICES[0])
        self.var_state = tk.StringVar(value="已停止")
        self.var_scan = tk.StringVar(value="尚未扫描")
        self.var_stats = tk.StringVar(value="完成 0 · 待下 0 · 失败 0 · 共 0")
        self.var_health = tk.StringVar(value="")      # v2.9.0：解析健康提示（异常时才显示）
        self._health_text = ""
        self.var_current = tk.StringVar(value="队列空闲")
        self.var_empty_title = tk.StringVar(value=EMPTY_TITLE)
        self.var_empty_body = tk.StringVar(value=EMPTY_GUIDE)
        self.var_detail_title = tk.StringVar(value="未选择作品")
        self.var_detail_meta = tk.StringVar(value="从左侧列表选择一条作品查看详情")
        self.var_detail_path = tk.StringVar(value="")

        self._scan_interval = float(_clamp_int(cfg["interval"],
                                               DEFAULT_CONFIG["interval"], 3, 60))
        self._workers_current = _clamp_int(cfg["workers"],
                                           DEFAULT_CONFIG["workers"], 1, 12)

        # v2.10.0 W3：托盘 / 关窗行为
        self._close_to_tray = bool(cfg.get("close_to_tray", True))
        self.var_close_to_tray = tk.BooleanVar(value=self._close_to_tray)

        # v2.10.0 W2：自动更新（清单地址 + 每日一次自动检查）
        self._update_url = str(cfg.get("update_url") or "").strip()
        self._update_auto = bool(cfg.get("update_auto_check", True))
        self._update_last_check_ts = _parse_ts(cfg.get("update_last_check_ts"))
        self._update_last_result = ""
        self.var_update_url = tk.StringVar(value=self._update_url)
        self.var_update_auto = tk.BooleanVar(value=self._update_auto)
        self.var_update_status = tk.StringVar(value=self._update_status_label())

    def _build_ui(self) -> None:
        root = self.root
        root.title(APP_TITLE)
        root.geometry(self._cfg_geometry or DEFAULT_GEOMETRY)
        root.minsize(MIN_WIDTH, MIN_HEIGHT)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=0)   # 工具条
        root.rowconfigure(1, weight=1)   # 主体分栏
        root.rowconfigure(2, weight=0)   # 底部队列 / 操作
        root.rowconfigure(3, weight=0)   # 日志（可折叠）

        self._setup_style()
        self._apply_theme()              # 先应用主题，让后续 tk 控件拿到配色
        self._set_window_icon()

        self._build_toolbar()
        self._build_main()
        self._build_bottom()
        self._build_log()
        self._build_menu()
        self._bind_shortcuts()

        self._apply_theme()              # 控件建好后再刷一遍自定义颜色
        self._sash_after_id = self.root.after(150, self._restore_sash)

    def _setup_style(self) -> None:
        self.style = ttk.Style(self.root)
        try:
            import tkinter.font as tkfont
            for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont",
                         "TkHeadingFont", "TkFixedFont"):
                try:
                    tkfont.nametofont(name).configure(family=theme.FONT_FAMILY,
                                                      size=10)
                except tk.TclError:
                    pass
        except Exception:  # noqa: BLE001 - 字体调整失败不影响使用
            pass

    def _set_window_icon(self) -> None:
        """有 app.ico 就设为窗口图标；没有就安静跳过。"""
        candidates: list[Path] = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "app.ico")
        candidates.extend([APP_ROOT / "app.ico", DATA_DIR / "app.ico"])
        seen: set[str] = set()
        for path in candidates:
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            try:
                if not path.is_file():
                    continue
                self.root.iconbitmap(default=str(path))
                return
            except (tk.TclError, OSError):
                continue

    # ------------------------------------------------------------ 工具条

    def _build_toolbar(self) -> None:
        p = self.palette
        bar = ttk.Frame(self.root, padding=(14, 12, 14, 4))
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)

        left = ttk.Frame(bar)
        left.grid(row=0, column=0, sticky="w")
        self._dot = tk.Label(left, text="●", font=theme.font(12), bd=0,
                             bg=p["bg"], fg=p["sub"])
        self._dot.pack(side="left", padx=(0, 5))
        ttk.Label(left, textvariable=self.var_state,
                  style="State.TLabel").pack(side="left")
        self.btn_listen = ttk.Button(left, text="开始监听", style="Accent.TButton",
                                     width=9, command=self._toggle_listen)
        self.btn_listen.pack(side="left", padx=(10, 8))
        ttk.Button(left, text="刷新", width=6,
                   command=self._request_scan_now).pack(side="left", padx=(0, 12))
        ttk.Label(left, textvariable=self.var_scan,
                  style="Sub.TLabel").pack(side="left")

        mid = ttk.Frame(bar)
        mid.grid(row=0, column=1, sticky="ew", padx=18)
        mid.columnconfigure(0, weight=1)
        self.ent_search = ttk.Entry(mid, textvariable=self.var_search, width=24)
        self.ent_search.grid(row=0, column=0, sticky="ew")
        self.ent_search.bind("<FocusIn>", self._on_search_focus_in)
        self.ent_search.bind("<FocusOut>", self._on_search_focus_out)
        self.var_search.trace_add("write", self._on_search_var_changed)
        self.cmb_filter = ttk.Combobox(mid, textvariable=self.var_filter,
                                       values=FILTER_CHOICES, state="readonly",
                                       width=8)
        self.cmb_filter.grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.cmb_filter.bind("<<ComboboxSelected>>", self._on_filter_changed)

        right = ttk.Frame(bar)
        right.grid(row=0, column=2, sticky="e")
        ttk.Button(right, text="诊断", width=7,
                   command=self._show_diagnostics).pack(side="right")
        ttk.Button(right, text="设置", width=7,
                   command=self._open_settings).pack(side="right", padx=(0, 8))
        self.btn_theme = ttk.Button(right, text=self._theme_button_text(),
                                    width=14, command=self._toggle_theme)
        self.btn_theme.pack(side="right", padx=(0, 8))

        self._set_search_placeholder()

    # ------------------------------------------------------------ 主体分栏

    def _build_main(self) -> None:
        self.paned = ttk.Panedwindow(self.root, orient="horizontal")
        self.paned.grid(row=1, column=0, sticky="nsew", padx=14, pady=(2, 4))
        self.paned.bind("<Configure>", self._on_paned_configure)

        left = ttk.Frame(self.paned, style="Panel.TFrame")
        right = ttk.Frame(self.paned, style="Panel.TFrame")
        self.paned.add(left, weight=3)
        self.paned.add(right, weight=2)

        self._build_list_panel(left)
        self._build_detail_panel(right)

    def _on_paned_configure(self, _event=None) -> None:
        """窗口缩小时保证右侧详情卡片不被挤扁（封面 320 宽必须放得下）。"""
        if self._sash_guard:
            return
        try:
            total = self.paned.winfo_width()
            if total < 300:
                return
            pos = int(self.paned.sashpos(0))
            target = max(340, min(pos, total - 374))
            if target != pos:
                self._sash_guard = True
                try:
                    self.paned.sashpos(0, target)
                finally:
                    self._sash_guard = False
        except (tk.TclError, ValueError):
            pass

    def _build_list_panel(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        wrap = ttk.Frame(parent, style="Panel.TFrame")
        wrap.grid(row=0, column=0, sticky="nsew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(wrap, columns=_SORT_COLUMNS, show="headings",
                                 selectmode="extended")
        self.tree.grid(row=0, column=0, sticky="nsew")
        for col in _SORT_COLUMNS:
            self.tree.heading(col, text=_COLUMN_TITLES[col],
                              command=lambda c=col: self._sort_by(c))
        self.tree.column("status", width=84, minwidth=72, anchor="center",
                         stretch=False)
        self.tree.column("title", width=320, minwidth=180, anchor="w",
                         stretch=True)
        self.tree.column("author", width=132, minwidth=90, anchor="w",
                         stretch=False)
        self.tree.column("duration", width=72, minwidth=64, anchor="center",
                         stretch=False)

        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=vsb.set)

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._on_right_click)

        # 空状态引导（覆盖在列表区域中央，列表为空时显示）
        self.empty_layer = ttk.Frame(wrap, style="Panel.TFrame", padding=18)
        ttk.Label(self.empty_layer, textvariable=self.var_empty_title,
                  style="EmptyTitle.TLabel").pack()
        ttk.Label(self.empty_layer, textvariable=self.var_empty_body,
                  style="EmptySub.TLabel", justify="left").pack(pady=(10, 0))
        self.empty_layer.place(relx=0.5, rely=0.44, anchor="center")

    def _build_detail_panel(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        card = ttk.Frame(parent, style="Panel.TFrame", padding=(18, 16, 18, 12))
        card.grid(row=0, column=0, sticky="nsew")
        card.columnconfigure(0, weight=1)
        card.rowconfigure(6, weight=1)      # 底部留白，把内容顶到上面
        self._detail_card = card
        card.bind("<Configure>", self._on_card_configure)

        # 封面 320x180
        p = self.palette
        self.cover_canvas = tk.Canvas(card, width=COVER_W, height=COVER_H,
                                      highlightthickness=1, bd=0,
                                      bg=p["card"], highlightbackground=p["border"])
        self.cover_canvas.grid(row=0, column=0)

        # 标题（自动换行，粗体 12）
        self._lbl_detail_title = ttk.Label(card, textvariable=self.var_detail_title,
                                           style="DetailTitle.TLabel",
                                           wraplength=300, justify="left",
                                           anchor="w")
        self._lbl_detail_title.grid(row=1, column=0, sticky="ew", pady=(14, 4))

        # 元信息 + 状态彩色标签
        meta = ttk.Frame(card, style="Panel.TFrame")
        meta.grid(row=2, column=0, sticky="ew")
        self._lbl_detail_meta = ttk.Label(meta, textvariable=self.var_detail_meta,
                                          style="DetailMeta.TLabel", wraplength=320,
                                          justify="left")
        self._lbl_detail_meta.pack(side="left")
        self.lbl_chip = tk.Label(meta, text="", bd=0, padx=8, pady=1,
                                 bg=p["chip_bg"], fg=p["sub"], font=theme.font(9))

        # 路径（可点击打开所在文件夹）
        self._lbl_detail_path = ttk.Label(card, textvariable=self.var_detail_path,
                                          style="DetailHint.TLabel", wraplength=320,
                                          justify="left", anchor="w",
                                          cursor="hand2")
        self._lbl_detail_path.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        self._lbl_detail_path.bind("<Button-1>",
                                   lambda _e: self._open_item_folder())

        # 操作按钮（2x2）
        btns = ttk.Frame(card, style="Panel.TFrame")
        btns.grid(row=4, column=0, sticky="ew", pady=(16, 0))
        btns.columnconfigure(0, weight=1)
        btns.columnconfigure(1, weight=1)
        self.btn_dl = ttk.Button(btns, text="下载", style="Accent.TButton",
                                 command=self._download_selected)
        self.btn_dl.grid(row=0, column=0, sticky="ew", padx=(0, 4), pady=(0, 6))
        self.btn_open = ttk.Button(btns, text="打开文件夹",
                                   command=self._open_item_folder)
        self.btn_open.grid(row=0, column=1, sticky="ew", padx=(4, 0), pady=(0, 6))
        self.btn_copy = ttk.Button(btns, text="复制链接",
                                   command=self._copy_selected_url)
        self.btn_copy.grid(row=1, column=0, sticky="ew", padx=(0, 4))
        self.btn_relink = ttk.Button(btns, text="重新获取地址",
                                     command=self._refresh_link_selected)
        self.btn_relink.grid(row=1, column=1, sticky="ew", padx=(4, 0))
        self._detail_buttons = [self.btn_dl, self.btn_open,
                                self.btn_copy, self.btn_relink]

        # 小提示
        ttk.Label(card, text="提示：双击列表可打开已下载文件；右键有更多操作",
                  style="DetailHint.TLabel", wraplength=320,
                  justify="left").grid(row=5, column=0, sticky="ew", pady=(14, 0))

        self._set_detail_buttons(False)
        self._draw_cover_placeholder("选择左侧作品查看详情")

    def _build_bottom(self) -> None:
        bottom = ttk.Frame(self.root, padding=(14, 6, 14, 6))
        bottom.grid(row=2, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)

        row0 = ttk.Frame(bottom)
        row0.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        row0.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(row0, mode="determinate", maximum=100,
                                        value=0)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 14))
        ttk.Label(row0, textvariable=self.var_current, style="StatSub.TLabel",
                  width=34, anchor="w").grid(row=0, column=1, sticky="w")
        ttk.Label(row0, textvariable=self.var_stats, style="Stat.TLabel",
                  anchor="e").grid(row=0, column=2, sticky="e", padx=(14, 0))

        row1 = ttk.Frame(bottom)
        row1.grid(row=1, column=0, sticky="ew")
        ttk.Button(row1, text="下载选中", width=10,
                   command=self._download_selected).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="全部下载", width=10,
                   command=self._download_all).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="重试失败项", width=10,
                   command=self._retry_failed).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="删除选中", width=10, style="Danger.TButton",
                   command=self._delete_selected).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="清空列表", width=10, style="Danger.TButton",
                   command=self._clear_list).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="打开输出目录", width=12,
                   command=self._open_out_dir).pack(side="left", padx=(0, 6))
        ttk.Label(row1, text="只读内存，不修改微信",
                  style="Sub.TLabel").pack(side="right")
        # v2.9.0：解析健康提示（平时为空，只在数据形状异常时显示一行）
        self.lbl_health = ttk.Label(row1, textvariable=self.var_health,
                                    style="Sub.TLabel")
        self.lbl_health.pack(side="right", padx=(0, 10))
        self.btn_log = ttk.Button(row1, text="日志▾", width=9,
                                  command=self._toggle_log)
        self.btn_log.pack(side="right", padx=(0, 10))

    def _build_log(self) -> None:
        self.log_frame = ttk.Frame(self.root, padding=(14, 0, 14, 10))
        self.log_frame.grid(row=3, column=0, sticky="ew")
        self.log_frame.columnconfigure(0, weight=1)

        inner = ttk.Frame(self.log_frame, style="Panel.TFrame",
                          padding=(8, 6, 8, 6))
        inner.grid(row=0, column=0, sticky="ew")
        inner.columnconfigure(0, weight=1)

        p = self.palette
        self.txt_log = tk.Text(inner, height=6, wrap="word", state="disabled",
                               font=(theme.FONT_FAMILY, 9), relief="flat", bd=0,
                               bg=p["panel"], fg=p["fg"],
                               insertbackground=p["fg"],
                               selectbackground=p["sel_bg"],
                               selectforeground=p["sel_fg"],
                               highlightthickness=1,
                               highlightbackground=p["border"])
        self.txt_log.grid(row=0, column=0, sticky="ew")
        sb = ttk.Scrollbar(inner, orient="vertical", command=self.txt_log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.txt_log.configure(yscrollcommand=sb.set)

        self.log_frame.grid_remove()
        self._log_visible = False

    def _build_menu(self) -> None:
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="下载", command=self._download_selected)
        self.menu.add_command(label="重试失败项", command=self._retry_failed)
        self.menu.add_command(label="打开所在文件夹", command=self._open_item_folder)
        self.menu.add_command(label="复制链接", command=self._copy_selected_url)
        self.menu.add_command(label="重新获取地址（提示重播）",
                              command=self._refresh_link_selected)
        self.menu.add_command(label="重新补全标题",
                              command=self._refresh_titles)
        self.menu.add_separator()
        self.menu.add_command(label="删除（并以后不再出现）",
                              command=self._delete_selected)
        self.menu.add_command(label="恢复已忽略的作品",
                              command=self._restore_ignored)
        self.menu.add_command(label="导入更早的历史内容（最近 24 小时）",
                              command=self._import_baseline)
        self._style_menu()

    def _style_menu(self) -> None:
        p = self.palette
        try:
            self.menu.configure(bg=p["panel"], fg=p["fg"],
                                activebackground=p["sel_bg"],
                                activeforeground=p["sel_fg"],
                                disabledforeground=p["sub"],
                                bd=0, relief="flat")
        except tk.TclError:
            pass

    def _bind_shortcuts(self) -> None:
        self.root.bind("<Control-a>", self._on_ctrl_a)
        self.root.bind("<Control-f>", self._on_ctrl_f)
        self.root.bind("<Delete>", self._on_delete_key)
        self.root.bind("<Return>", self._on_enter_key)
        self.root.bind("<KP_Enter>", self._on_enter_key)
        self.root.bind("<F5>", self._on_f5)

    # ============================================================ 主题

    def _theme_button_text(self) -> str:
        return f"主题: {theme.mode_label(self._theme_mode)}"

    def _apply_theme(self) -> None:
        """应用主题，并刷新所有“自绘”颜色（Treeview tag / Text / Canvas / 菜单）。"""
        p = theme.apply(self.root, self.style, self._theme_mode)
        self.palette = p

        def style_cfg(name: str, **kw) -> None:
            try:
                self.style.configure(name, **kw)
            except tk.TclError:
                pass

        style_cfg("State.TLabel", background=p["bg"], foreground=p["fg"],
                  font=theme.font(10, True))
        style_cfg("Stat.TLabel", background=p["bg"], foreground=p["fg"],
                  font=theme.font(9))
        style_cfg("StatSub.TLabel", background=p["bg"], foreground=p["sub"],
                  font=theme.font(9))
        style_cfg("DetailTitle.TLabel", background=p["panel"],
                  foreground=p["fg"], font=theme.font(12, True))
        style_cfg("DetailMeta.TLabel", background=p["panel"],
                  foreground=p["fg"], font=theme.font(9))
        style_cfg("DetailHint.TLabel", background=p["panel"],
                  foreground=p["sub"], font=theme.font(9))
        style_cfg("Link.TLabel", background=p["panel"],
                  foreground=p["accent"], font=theme.font(9))
        style_cfg("EmptyTitle.TLabel", background=p["panel"],
                  foreground=p["fg"], font=theme.font(14, True))
        style_cfg("EmptySub.TLabel", background=p["panel"],
                  foreground=p["sub"], font=theme.font(10))

        # Treeview 状态色 / 斑马纹
        if hasattr(self, "tree"):
            try:
                self.tree.tag_configure("sub", foreground=p["sub"])
                self.tree.tag_configure("info", foreground=p["info"])
                self.tree.tag_configure("ok", foreground=p["ok"])
                self.tree.tag_configure("err", foreground=p["err"])
                self.tree.tag_configure("warn", foreground=p["warn"])
                self.tree.tag_configure("stripe", background=p["stripe"])
            except tk.TclError:
                pass

        # 日志 Text
        if hasattr(self, "txt_log"):
            try:
                self.txt_log.configure(bg=p["panel"], fg=p["fg"],
                                       insertbackground=p["fg"],
                                       selectbackground=p["sel_bg"],
                                       selectforeground=p["sel_fg"],
                                       highlightbackground=p["border"])
            except tk.TclError:
                pass

        # 监听状态圆点
        if hasattr(self, "_dot"):
            try:
                self._dot.configure(bg=p["bg"],
                                    fg=p["ok"] if self._listening else p["sub"])
            except tk.TclError:
                pass

        # 主题按钮文案
        if hasattr(self, "btn_theme"):
            try:
                self.btn_theme.configure(text=self._theme_button_text())
            except tk.TclError:
                pass

        # 右键菜单
        if hasattr(self, "menu"):
            self._style_menu()

        # 下拉框弹出的列表（Tk 的 listbox，不受 ttk.Style 控制）
        try:
            self.root.option_add("*TCombobox*Listbox.background", p["panel"])
            self.root.option_add("*TCombobox*Listbox.foreground", p["fg"])
            self.root.option_add("*TCombobox*Listbox.selectBackground", p["sel_bg"])
            self.root.option_add("*TCombobox*Listbox.selectForeground", p["sel_fg"])
        except tk.TclError:
            pass

        # 搜索框占位提示颜色
        if hasattr(self, "ent_search") and self._search_ph_active:
            try:
                self.ent_search.configure(foreground=p["sub"])
            except tk.TclError:
                pass

        # 列表与详情重新着色（tag / Canvas / chip 都依赖 palette）
        self._refresh_view()
        self._refresh_detail()

    def _toggle_theme(self) -> None:
        self._theme_mode = theme.cycle(self._theme_mode)
        self._apply_theme()
        self._log(f"主题已切换为: {theme.mode_label(self._theme_mode)}")
        self._save_config(quiet=True)

    # ============================================================ 配置

    def _load_config(self) -> dict:
        """读取 data/config.json；坏文件/缺字段一律回退默认值，绝不抛异常。"""
        cfg = dict(DEFAULT_CONFIG)
        data: dict = {}
        loaded = False
        try:
            raw = CONFIG_PATH.read_bytes()
        except FileNotFoundError:
            pass
        except OSError as exc:
            self._startup_notes.append(
                f"读取配置失败，使用默认配置: {type(exc).__name__}: {exc}")
        else:
            try:
                parsed = _decode_json_bytes(raw)
            except Exception as exc:  # noqa: BLE001 - 配置坏了也要能启动
                self._startup_notes.append(
                    f"配置文件格式不对（{type(exc).__name__}），使用默认配置")
            else:
                if isinstance(parsed, dict):
                    data = parsed
                    loaded = True
                else:
                    self._startup_notes.append("配置文件格式不对（应为 JSON 对象），使用默认配置")

        out_dir = data.get("out_dir")
        if isinstance(out_dir, str) and out_dir.strip():
            cfg["out_dir"] = out_dir.strip()
        cfg["workers"] = _clamp_int(data.get("workers"),
                                    DEFAULT_CONFIG["workers"], 1, 12)
        cfg["interval"] = _clamp_int(data.get("interval"),
                                     DEFAULT_CONFIG["interval"], 3, 60)
        auto = data.get("auto_download")
        cfg["auto_download"] = (auto if isinstance(auto, bool)
                                else bool(DEFAULT_CONFIG["auto_download"]))
        mode = data.get("theme")
        if isinstance(mode, str) and mode.strip().lower() in theme.MODES:
            cfg["theme"] = mode.strip().lower()
        autostart = data.get("monitor_autostart")
        cfg["monitor_autostart"] = (autostart if isinstance(autostart, bool)
                                    else bool(DEFAULT_CONFIG["monitor_autostart"]))
        # v1 配置默认是"自动监听开"，升级到 v2 后统一回落到手动开启
        try:
            version = int(data.get("config_version", 1))
        except (TypeError, ValueError):
            version = 1
        if version < 2:
            cfg["monitor_autostart"] = False
        # v3 新增项：缺失时保持 DEFAULT_CONFIG 的默认值，已有值原样保留
        template = data.get("filename_template")
        if isinstance(template, str):
            cfg["filename_template"] = template.strip()
        level = data.get("log_level")
        if isinstance(level, str) and level.strip().upper() in LOG_LEVELS:
            cfg["log_level"] = level.strip().upper()
        hotkey = data.get("hotkey_enabled")
        if isinstance(hotkey, bool):
            cfg["hotkey_enabled"] = hotkey
        cache = data.get("cache_titles")
        if isinstance(cache, bool):
            cfg["cache_titles"] = cache
        # v2.9.1：规则热更新（缺失时用默认值；地址只接受字符串、自动去空白）
        rules_url = data.get("rules_url")
        if isinstance(rules_url, str):
            cfg["rules_url"] = rules_url.strip()
        rules_auto = data.get("rules_auto_check")
        if isinstance(rules_auto, bool):
            cfg["rules_auto_check"] = rules_auto
        # v2.10.0：托盘 / 自动更新（缺失时保持默认；地址只接受字符串、自动去空白）
        network_proxy = data.get("network_proxy")
        if isinstance(network_proxy, str):
            cfg["network_proxy"] = network_proxy.strip()
        close_to_tray = data.get("close_to_tray")
        if isinstance(close_to_tray, bool):
            cfg["close_to_tray"] = close_to_tray
        update_url = data.get("update_url")
        if isinstance(update_url, str):
            cfg["update_url"] = update_url.strip()
        update_auto = data.get("update_auto_check")
        if isinstance(update_auto, bool):
            cfg["update_auto_check"] = update_auto
        cfg["update_last_check_ts"] = _parse_ts(data.get("update_last_check_ts"))
        geometry = data.get("window_geometry")
        if isinstance(geometry, str) and _GEOMETRY_RE.match(geometry.strip()):
            cfg["window_geometry"] = geometry.strip()
        try:
            sash = int(data.get("sash") or 0)
        except (TypeError, ValueError):
            sash = 0
        if 60 <= sash <= 5000:
            cfg["sash"] = sash

        if loaded:
            self._startup_notes.append(f"已读取配置: {CONFIG_PATH}")
        return cfg

    def _save_config(self, quiet: bool = False) -> None:
        cfg = {
            "out_dir": str(self._out_dir_path()),
            "workers": self._read_workers(),
            "interval": self._read_interval(),
            "auto_download": self._auto_download_enabled(),
            "theme": self._theme_mode,
            "monitor_autostart": self._autostart_enabled(),
            "config_version": DEFAULT_CONFIG["config_version"],
            "window_geometry": self._current_geometry(),
            "sash": self._current_sash(),
            "filename_template": self._read_filename_template(),
            "log_level": self._read_log_level(),
            "hotkey_enabled": self._read_hotkey_enabled(),
            "cache_titles": self._read_cache_titles(),
            "rules_url": self._read_rules_url(),
            "rules_auto_check": self._read_rules_auto(),
            "network_proxy": self._read_network_proxy(),
            "close_to_tray": self._read_close_to_tray(),
            "update_url": self._read_update_url(),
            "update_auto_check": self._read_update_auto(),
            "update_last_check_ts": float(
                getattr(self, "_update_last_check_ts", 0.0) or 0.0),
        }
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
            if not quiet:
                self._log(f"配置已保存: {CONFIG_PATH}")
        except OSError as exc:
            self._log(f"保存配置失败: {exc}")

    def _current_geometry(self) -> str:
        try:
            state = self.root.state()
        except tk.TclError:
            return self._cfg_geometry
        if state not in ("normal", "zoomed"):
            return self._cfg_geometry
        try:
            geometry = self.root.geometry()
        except tk.TclError:
            return self._cfg_geometry
        return geometry if _GEOMETRY_RE.match(geometry) else self._cfg_geometry

    def _current_sash(self) -> int:
        try:
            pos = int(self.paned.sashpos(0))
        except (tk.TclError, ValueError):
            return int(self._cfg_sash)
        return pos if pos > 0 else int(self._cfg_sash)

    def _restore_sash(self) -> None:
        try:
            total = self.paned.winfo_width()
        except tk.TclError:
            return
        if total < 300:
            return
        try:
            target = int(self._cfg_sash) if self._cfg_sash > 0 else int(total * 0.60)
            target = max(240, min(target, total - 240))
            self.paned.sashpos(0, target)
        except tk.TclError:
            pass

    def _out_dir_path(self) -> Path:
        try:
            raw = self.var_out_dir.get().strip()
        except tk.TclError:
            raw = ""
        if not raw:
            return DEFAULT_OUT_DIR
        try:
            path = Path(raw)
        except (OSError, ValueError):
            return DEFAULT_OUT_DIR
        if not path.is_absolute():
            path = APP_ROOT / path
        return path

    def _resolve_out_dir(self, create: bool = True,
                         notify: bool = True) -> Path | None:
        path = self._out_dir_path()
        try:
            if create:
                path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._log(f"输出目录不可用: {path} ({exc})")
            if notify:
                try:
                    messagebox.showerror("输出目录不可用",
                                         f"无法创建或访问输出目录:\n{path}\n\n{exc}",
                                         parent=self.root)
                except tk.TclError:
                    pass
            return None
        return path

    def _browse_out_dir(self, parent=None) -> None:
        initial = self._out_dir_path()
        try:
            initial.mkdir(parents=True, exist_ok=True)
        except OSError:
            initial = APP_ROOT
        try:
            chosen = filedialog.askdirectory(
                parent=parent or self.root, title="选择输出目录",
                initialdir=str(initial), mustexist=False)
        except tk.TclError:
            chosen = ""
        if not chosen:
            return
        self.var_out_dir.set(str(Path(chosen)))
        self._log(f"输出目录已设置为: {chosen}")

    def _read_workers(self) -> int:
        try:
            value = self.var_workers.get()
        except tk.TclError:
            value = ""
        default = self._workers_current or DEFAULT_CONFIG["workers"]
        return _clamp_int(value, default, 1, 12)

    def _read_interval(self) -> int:
        try:
            value = self.var_interval.get()
        except tk.TclError:
            value = ""
        default = int(self._scan_interval) or DEFAULT_CONFIG["interval"]
        return _clamp_int(value, default, 3, 60)

    def _auto_download_enabled(self) -> bool:
        try:
            return bool(self.var_auto.get())
        except tk.TclError:
            return False

    def _autostart_enabled(self) -> bool:
        try:
            return bool(self.var_autostart.get())
        except tk.TclError:
            return True

    def _apply_workers(self) -> None:
        workers = self._read_workers()
        try:
            if self.var_workers.get().strip() != str(workers):
                self.var_workers.set(str(workers))
        except tk.TclError:
            pass
        if workers != self._workers_current:
            self._workers_current = workers
            if self.downloader is not None:
                try:
                    self.downloader.set_workers(workers)
                except Exception:  # noqa: BLE001
                    pass
            self._log(f"并发数已调整为 {workers}")

    def _apply_interval(self) -> None:
        interval = self._read_interval()
        try:
            if self.var_interval.get().strip() != str(interval):
                self.var_interval.set(str(interval))
        except tk.TclError:
            pass
        if float(interval) != self._scan_interval:
            self._scan_interval = float(interval)
            self._log(f"扫描间隔已调整为 {interval} 秒")

    def _on_auto_changed(self) -> None:
        if self._auto_download_enabled():
            self._log("自动下载已开启：新发现的作品会自动加入下载队列")
        else:
            self._log("自动下载已关闭")

    # ------------------------------------------------------- 文件名模板 / 日志 / 热键

    def _read_filename_template(self) -> str:
        try:
            return self.var_filename_template.get().strip()
        except tk.TclError:
            return self._filename_template

    def _read_log_level(self) -> str:
        try:
            value = self.var_log_level.get().strip().upper()
        except tk.TclError:
            value = self._log_level
        if value in LOG_LEVELS:
            return value
        return self._log_level if self._log_level in LOG_LEVELS else "INFO"

    def _read_hotkey_enabled(self) -> bool:
        try:
            return bool(self.var_hotkey.get())
        except tk.TclError:
            return self._hotkey_enabled

    # ------------------------------------------------------------ 标题缓存开关

    def _read_cache_titles(self) -> bool:
        try:
            return bool(self.var_cache_titles.get())
        except tk.TclError:
            return bool(self._cache_titles)

    def _meta_cache_path(self) -> Path:
        """标题缓存文件路径：<DATA_DIR>/meta_cache.json。"""
        return Path(DATA_DIR) / META_CACHE_FILENAME

    def _apply_cache_titles(self, persist: bool = True,
                            notify: bool = True) -> bool:
        """标题缓存开关：开 -> bind_cache(<DATA_DIR>/meta_cache.json)（可立即落盘）；
        关 -> bind_cache(None) 不再写盘，但不清空进程内索引、也不删已有缓存文件。
        """
        enabled = self._read_cache_titles()
        self._cache_titles = enabled
        try:
            from .metaindex import GLOBAL as meta
        except Exception:  # noqa: BLE001 - metaindex 不可用时开关静默跳过
            if notify and hasattr(self, "txt_log"):
                self._log("标题缓存模块不可用，已跳过（不影响其它功能）")
            return False
        try:
            if enabled:
                meta.bind_cache(self._meta_cache_path())
                if persist:
                    meta.save(force=True)
            else:
                meta.bind_cache(None)
            return True
        except Exception as exc:  # noqa: BLE001
            if notify and hasattr(self, "txt_log"):
                self._log(f"标题缓存设置失败: {type(exc).__name__}: {exc}")
            return False

    def _template_preview_item(self) -> MediaItem:
        """预览用的作品：优先当前选中项，否则用固定示例值。"""
        selected = self._selected_items()
        if selected:
            return selected[0]
        return MediaItem(media_id="0123456789abcdef", url="", decode_key="",
                         title="示例标题", author="示例作者", duration=339,
                         discovered=1700000000.0)

    def _update_template_preview(self, *_args) -> None:
        """实时刷新设置对话框里的文件名预览（模板或选中项变化时调用）。"""
        if not hasattr(self, "var_template_preview"):
            return
        try:
            template = self.var_filename_template.get().strip()
        except tk.TclError:
            return
        item = self._template_preview_item()
        try:
            name = item.safe_name(template) if template else item.safe_name()
        except Exception:  # noqa: BLE001 - 预览失败不能影响设置对话框
            name = ""
        source = "当前选中" if self._selected_items() else "示例值"
        try:
            if template:
                self.var_template_preview.set(f"预览（{source}）：{name}.mp4")
            else:
                self.var_template_preview.set(
                    f"预览（{source}，模板为空→旧命名）：{name}.mp4")
        except tk.TclError:
            pass

    def _on_template_var_changed(self, *_args) -> None:
        if self._settings_win is not None:
            self._update_template_preview()

    def _apply_filename_template(self) -> None:
        """保存文件名模板并同步给下载器（tasks 侧读取 filename_template 属性）。"""
        template = self._read_filename_template()
        if template != self._filename_template:
            self._log(f"文件名模板已更新: {template or '（空=沿用旧命名）'}")
        self._filename_template = template
        if self.downloader is not None:
            self._apply_downloader_options(self.downloader)

    def _apply_downloader_options(self, downloader) -> None:
        """把界面配置同步给下载器；失败不影响下载主流程。"""
        try:
            downloader.filename_template = self._filename_template
        except Exception:  # noqa: BLE001
            pass

    def _init_file_logger(self) -> None:
        """可选接入 applog（T4）：模块不可用/初始化失败时只保留面板日志。"""
        self._file_logger = None
        self._redact = None
        try:
            from . import applog
        except Exception:  # noqa: BLE001
            return
        redact = getattr(applog, "redact", None)
        self._redact = redact if callable(redact) else None
        try:
            setup = getattr(applog, "setup_logging", None)
            if callable(setup):
                try:
                    self._file_logger = setup(DATA_DIR, level=self._log_level)
                except TypeError:      # 兼容只有 data_dir 一个参数的旧签名
                    self._file_logger = setup(DATA_DIR)
            else:
                getter = getattr(applog, "get_logger", None)
                if callable(getter):
                    self._file_logger = getter()
        except Exception:  # noqa: BLE001
            self._file_logger = None
            return
        hooks = getattr(applog, "setup_exception_hooks", None)
        if callable(hooks) and self._file_logger is not None:
            try:
                hooks(self._file_logger)
            except Exception:  # noqa: BLE001
                pass
        log_env = getattr(applog, "log_environment", None)
        if callable(log_env) and self._file_logger is not None:
            try:
                log_env(self._file_logger, DATA_DIR)
            except TypeError:
                try:
                    log_env(self._file_logger)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass

    def _write_file_log(self, message: str) -> None:
        logger = getattr(self, "_file_logger", None)
        if logger is None:
            return
        text = str(message)
        redact = getattr(self, "_redact", None)
        if callable(redact):
            try:
                text = redact(text)   # URL 脱敏：token/encfilekey 不落盘
            except Exception:  # noqa: BLE001
                text = str(message)
        try:
            logger.info(text)
        except Exception:  # noqa: BLE001
            pass

    def _apply_log_level(self) -> None:
        level = self._read_log_level()
        self._log_level = level
        logger = getattr(self, "_file_logger", None)
        if logger is None:
            return
        try:
            import logging as _logging
            logger.setLevel(getattr(_logging, level, _logging.INFO))
        except Exception:  # noqa: BLE001
            pass

    def _setup_hotkey(self) -> None:
        """可选接入 hotkey（T6）：注册失败只记日志，不影响其它功能。"""
        self._hotkey_handle = None
        try:
            from .hotkey import register
        except Exception:  # noqa: BLE001 - 模块尚未提供
            self._log("全局热键模块不可用，已跳过（不影响其它功能）")
            return
        try:
            handle = register(self._hotkey_pressed, accelerator="ctrl+alt+d",
                              on_error=self._on_hotkey_error)
        except TypeError:       # 兼容 callback 单参数签名
            try:
                handle = register(self._hotkey_pressed)
            except Exception as exc:  # noqa: BLE001
                self._log(f"全局热键注册失败（可能被占用）: {exc}")
                return
        except Exception as exc:  # noqa: BLE001
            self._log(f"全局热键注册失败（可能被占用）: {exc}")
            return
        self._hotkey_handle = handle
        if handle is None:
            self._log("全局热键注册失败（可能被占用），已跳过")
        else:
            self._log("全局热键已注册: Ctrl+Alt+D（立即扫描）")

    def _teardown_hotkey(self) -> None:
        handle = getattr(self, "_hotkey_handle", None)
        self._hotkey_handle = None
        if handle is None:
            return
        try:
            from .hotkey import unregister
        except Exception:  # noqa: BLE001
            unregister = None
        try:
            if callable(unregister):
                unregister(handle)
            elif hasattr(handle, "unregister"):
                handle.unregister()
        except Exception:  # noqa: BLE001
            pass

    def _hotkey_pressed(self) -> None:
        """热键回调（hotkey 模块的线程）：只入队，主线程执行扫描。"""
        try:
            self.events.put(("hotkey", None, ""))
        except Exception:  # noqa: BLE001
            pass

    def _on_hotkey_error(self, message) -> None:
        try:
            self.events.put(("log", f"全局热键不可用: {message}"))
        except Exception:  # noqa: BLE001
            pass

    def _on_hotkey(self) -> None:
        self._log("热键 Ctrl+Alt+D 触发：立即扫描")
        self._request_scan_now()

    def _apply_hotkey_setting(self) -> None:
        enabled = self._read_hotkey_enabled()
        changed = enabled != self._hotkey_enabled
        self._hotkey_enabled = enabled
        if not changed:
            return
        if enabled:
            self._setup_hotkey()
        else:
            self._teardown_hotkey()
            self._log("全局热键已关闭")

    # ------------------------------------------------------------ 规则热更新（v2.9.1）

    def _read_rules_url(self) -> str:
        """设置里的规则更新地址；控件不可用时回落到上次保存的值。"""
        try:
            return self.var_rules_url.get().strip()
        except tk.TclError:
            return str(getattr(self, "_rules_url", "") or "").strip()

    def _read_rules_auto(self) -> bool:
        try:
            return bool(self.var_rules_auto.get())
        except tk.TclError:
            return bool(getattr(self, "_rules_auto", True))

    def _read_network_proxy(self) -> str:
        """可选网络代理（空=直连）；控件不可用时回落到上次保存的值。"""
        try:
            return str(self.var_network_proxy.get() or "").strip()
        except (tk.TclError, AttributeError):
            return str(getattr(self, "_network_proxy", "") or "").strip()

    def _apply_network_proxy(self) -> None:
        """保存设置时应用网络代理（只改内存/由 _save_config 落盘，不联网）。"""
        proxy = self._read_network_proxy()
        previous = str(getattr(self, "_network_proxy", "") or "")
        self._network_proxy = proxy
        if proxy != previous:
            self._log("网络代理已更新：" + (proxy or "直连（不使用代理）"))

    def _rules_snapshot(self) -> dict:
        """主线程收集规则状态快照（只读本地文件，不联网）；失败返回空 dict。"""
        try:
            from . import rules_update
            info = rules_update.status(DATA_DIR)
        except Exception:  # noqa: BLE001 - 规则状态失败不能影响界面
            return {}
        return info if isinstance(info, dict) else {}

    def _apply_rules_settings(self) -> None:
        """保存设置时应用规则更新配置。

        v2.9.1：地址从「空」变成「非空」时自动后台检查一次（非阻塞、遵守每日节流），
        让用户填完地址保存后马上知道能不能用；其它情况只保存，不联网。
        """
        url = self._read_rules_url()
        auto = self._read_rules_auto()
        first_configured = bool(url) and not str(
            getattr(self, "_rules_url", "") or "").strip()
        self._rules_url = url
        self._rules_auto = auto
        if first_configured:
            self._start_rules_check(url, force=False)

    def _start_rules_check(self, url=None, force: bool = False,
                           manual: bool = False) -> bool:
        """起后台线程检查规则更新；线程内只调 rules_update，结果走 self.events。

        主线程完成所有控件读取；后台线程绝不碰 tkinter。返回是否真的起了线程。
        """
        target = self._read_rules_url() if url is None else str(url or "")
        target = target.strip()
        if not target:
            if manual:
                self._log("规则更新：未配置规则更新地址"
                          "（在设置里填写 https 静态地址后再试）")
            return False
        if getattr(self, "_rules_check_pending", False):
            if manual:
                self._log("规则更新检查正在进行中，请稍候...")
            return False
        try:
            from . import rules_update
        except Exception as exc:  # noqa: BLE001 - 模块缺失不能影响其它功能
            self._log(f"规则更新模块不可用: {type(exc).__name__}: {exc}")
            return False

        self._rules_check_pending = True
        proxy = self._read_network_proxy()   # 主线程读控件；后台线程只用字符串

        def worker() -> None:
            """后台线程：只做网络/磁盘/热加载，结果放进队列。"""
            try:
                result = _call_with_optional_proxy(
                    rules_update.check_and_update, DATA_DIR, target,
                    force=bool(force), proxy=proxy)
            except Exception as exc:  # noqa: BLE001 - 双保险：模块本身不抛
                result = {"ok": False, "status": "error",
                          "message": f"{type(exc).__name__}: {exc}",
                          "rules_version": 0, "url": target}
            try:
                self.events.put(("rules_update", result, ""))
            except Exception:  # noqa: BLE001 - 队列已失效时只能放弃
                pass

        try:
            threading.Thread(target=worker, name="wechat-rules-check",
                             daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self._rules_check_pending = False
            self._log(f"规则更新检查启动失败: {type(exc).__name__}: {exc}")
            return False
        if manual:
            self._log("正在检查规则更新（后台进行，不阻塞界面）...")
        return True

    def _check_rules_now(self) -> None:
        """设置对话框「立即检查规则更新」按钮（只负责起线程，立即返回）。"""
        self._start_rules_check(force=True, manual=True)

    def _on_rules_update(self, result) -> None:
        """主线程处理规则检查结果：只写日志，绝不弹窗。"""
        self._rules_check_pending = False
        if not isinstance(result, dict):
            result = {}
        status = str(result.get("status") or "").strip()
        message = str(result.get("message") or "").strip()
        try:
            version = int(result.get("rules_version") or 0)
        except (TypeError, ValueError):
            version = 0
        url = str(result.get("url") or "").strip()
        if status == "ok_updated":
            head = f"规则已更新到 v{version}" if version > 0 else "规则已更新"
            self._log(head + (f"（来源：{url}）" if url else ""))
        elif status == "ok_unchanged":
            detail = f"v{version}，来源：{url}" if url and version > 0 else (
                f"来源：{url}" if url else (f"v{version}" if version > 0 else ""))
            self._log("规则已是最新" + (f"（{detail}）" if detail else ""))
        elif status == "skipped_interval":
            self._log("规则检查跳过：" + (message or "距上次检查不足 24 小时，稍后再试"))
        elif status == "not_configured":
            self._log("规则更新失败：" + (message or "未配置规则更新地址"))
        else:
            self._log("规则更新失败：" + (message or "未知错误"))

    # ------------------------------------------------------------ 托盘（v2.10.0 W3）

    def _window_visible(self) -> bool:
        """主窗口当前是否可见（隐藏/最小化时返回 False）。"""
        try:
            return str(self.root.state()) not in ("withdrawn", "iconic")
        except (tk.TclError, AttributeError):
            return False

    def _read_close_to_tray(self) -> bool:
        """设置里的「关闭窗口时最小化到托盘」；控件不可用时回落到上次保存的值。"""
        try:
            return bool(self.var_close_to_tray.get())
        except (tk.TclError, AttributeError):
            return bool(getattr(self, "_close_to_tray", True))

    def _schedule_tray_init(self) -> None:
        """启动时按配置创建托盘；隐藏窗口（测试/冒烟）不创建真实图标。"""
        if not self._close_to_tray:
            return
        if not self._window_visible():
            # 隐藏窗口启动（单元测试 / 冒烟测试）：不碰真实系统托盘
            return
        self._maybe_init_tray()

    def _maybe_init_tray(self) -> bool:
        """配置允许「关窗到托盘」时初始化托盘；失败返回 False（调用方回退直接退出）。"""
        if not bool(getattr(self, "_close_to_tray", True)):
            return False
        return self._init_tray()

    def _init_tray(self) -> bool:
        """初始化系统托盘；任何失败都返回 False 并记日志，绝不抛异常。"""
        tray = self._tray
        if tray is not None:
            try:
                if tray.is_alive():
                    return True
            except Exception:  # noqa: BLE001
                pass
            self._tray = None
        tray = None
        try:
            from .tray import TrayIcon
        except Exception as exc:  # noqa: BLE001 - 托盘模块缺失不能影响主程序
            self._log(f"托盘模块不可用: {type(exc).__name__}: {exc}"
                      "（关闭窗口将直接退出）")
            return False
        try:
            tray = TrayIcon()
            ok = bool(tray.start(self._on_tray_action))
        except Exception as exc:  # noqa: BLE001 - 双保险：start 本身不抛
            self._log(f"托盘初始化失败: {type(exc).__name__}: {exc}")
            ok = False
        if not ok:
            if tray is not None:
                try:
                    tray.stop()
                except Exception:  # noqa: BLE001
                    pass
            self._tray = None
            self._log("系统托盘不可用（可能被安全软件拦截），关闭窗口将直接退出")
            return False
        self._tray = tray
        self._tray_tip_shown = False
        self._log("系统托盘已启用：关闭窗口会最小化到托盘并继续监听"
                  "（双击图标恢复，右键菜单可退出）")
        return True

    def _stop_tray(self) -> None:
        """退出时停止托盘并移除图标；可重复调用。"""
        tray = self._tray
        self._tray = None
        if tray is None:
            return
        try:
            tray.stop()
        except Exception:  # noqa: BLE001 - 停止失败不影响退出
            pass
        try:
            self._log("系统托盘已停止")
        except Exception:  # noqa: BLE001
            pass

    def _on_tray_action(self, action: str) -> None:
        """托盘线程回调：只把动作字符串投递到事件队列，绝不碰 tkinter。"""
        try:
            self.events.put(("tray", str(action or ""), ""))
        except Exception:  # noqa: BLE001 - 队列已失效时只能放弃
            pass

    def _handle_tray_action(self, action) -> None:
        """主线程处理托盘动作：show / start / stop / exit。"""
        action = str(action or "").strip().lower()
        if action == "show":
            self._restore_from_tray()
        elif action == "start":
            if self._listening:
                self._log("托盘：已经在监听中")
            else:
                self._log("托盘：开始监听")
                self._start_listen()
        elif action == "stop":
            if self._listening:
                self._stop_listen()
            else:
                self._log("托盘：当前没有在监听")
        elif action == "exit":
            self._log("托盘：退出程序")
            self._force_quit = True
            self._on_close()
        else:
            self._log(f"托盘：未知动作 {action!r}")

    def _restore_from_tray(self) -> None:
        """从托盘恢复主窗口（deiconify + 前置 + 聚焦）。"""
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass
        self._log("已从托盘恢复窗口")

    def _apply_close_to_tray(self) -> None:
        """保存设置时应用「关闭窗口时」选项：开启则准备托盘，关闭则移除图标。"""
        enabled = self._read_close_to_tray()
        self._close_to_tray = enabled
        if enabled:
            if self._tray is None:
                self._init_tray()
        elif self._tray is not None:
            self._stop_tray()
            self._log("关闭窗口时改为直接退出（托盘图标已移除）")

    # ------------------------------------------------------------ 自动更新（v2.10.0 W2）

    def _read_update_url(self) -> str:
        """设置里的更新清单地址；控件不可用时回落到上次保存的值。"""
        try:
            return self.var_update_url.get().strip()
        except (tk.TclError, AttributeError):
            return str(getattr(self, "_update_url", "") or "").strip()

    def _read_update_auto(self) -> bool:
        try:
            return bool(self.var_update_auto.get())
        except (tk.TclError, AttributeError):
            return bool(getattr(self, "_update_auto", True))

    def _update_status_label(self) -> str:
        """「最近检查时间/结果」文案（设置对话框展示）。"""
        ts = _parse_ts(getattr(self, "_update_last_check_ts", 0.0))
        base = (f"上次检查：{_fmt_time(ts)}" if ts > 0 else "尚未检查更新")
        extra = str(getattr(self, "_update_last_result", "") or "").strip()
        return base + (" · " + extra if extra else "")

    def _set_update_status(self, result: str = "",
                           check_ts: float | None = None) -> None:
        """更新设置区状态文字（只在主线程调用）。"""
        if check_ts is not None:
            self._update_last_check_ts = _parse_ts(check_ts)
        self._update_last_result = str(result or "")
        try:
            self.var_update_status.set(self._update_status_label())
        except (tk.TclError, AttributeError):
            pass

    def _set_update_button_state(self, state: str) -> None:
        button = getattr(self, "btn_update_check", None)
        if button is None:
            return
        try:
            button.configure(state=state)
        except tk.TclError:
            pass

    def _apply_update_settings(self) -> None:
        """保存设置时应用更新配置（只改内存/由 _save_config 落盘，不联网）。"""
        url = self._read_update_url()
        auto = self._read_update_auto()
        self._update_url = url
        self._update_auto = auto
        self._log(f"更新设置: 自动检查 {'开' if auto else '关'}"
                  + (f"（清单: {url}）" if url else "（未配置清单地址）"))

    def _schedule_auto_update_check(self) -> None:
        """主窗口 mainloop 启动约 3 秒后触发一次自动检查（避免和首轮扫描抢资源）。"""
        if not bool(getattr(self, "_update_auto", True)):
            return
        try:
            self._update_auto_after_id = self.root.after(
                UPDATE_AUTO_CHECK_DELAY_MS, self._auto_update_check)
        except tk.TclError:
            self._update_auto_after_id = None

    def _auto_update_check(self) -> None:
        """定时器回调：按配置与每日节流发起后台检查；失败静默（只写日志）。"""
        self._update_auto_after_id = None
        if self._closing:
            return
        try:
            if not self._read_update_auto():
                return
            url = self._read_update_url()
            if not url:
                self._log("自动更新：未配置更新清单地址，跳过检查"
                          "（可在设置 → 关于/更新 里填写）")
                return
            self._start_update_check(manual=False)
        except Exception as exc:  # noqa: BLE001 - 定时器异常不能影响主循环
            self._log(f"自动更新检查出错: {type(exc).__name__}: {exc}")

    def _check_update_now(self) -> None:
        """设置对话框「立即检查更新」按钮（只起后台线程，立即返回）。"""
        self._start_update_check(manual=True)

    def _start_update_check(self, manual: bool = False) -> bool:
        """后台线程检查更新；线程内只调 updater + queue.put，绝不碰控件。

        返回是否真的起了检查线程。自动检查遵守「每天最多一次」节流。
        """
        if self._closing:
            return False
        if self._update_check_pending:
            if manual:
                self._log("更新检查正在进行中，请稍候...")
            return False
        target = self._read_update_url()
        if not target:
            if manual:
                self._log("未配置更新清单地址（设置 → 关于/更新 里填写 https 地址后再试）")
                self._set_update_status("未配置更新地址")
            return False
        last_ts = _parse_ts(getattr(self, "_update_last_check_ts", 0.0))
        if not manual and last_ts > 0 and \
                time.time() - last_ts < UPDATE_CHECK_INTERVAL_SEC:
            self._log("自动更新：距上次检查不足 24 小时，跳过"
                      "（可在设置里点「立即检查更新」）")
            return False
        try:
            from . import updater
        except Exception as exc:  # noqa: BLE001 - 模块缺失不能影响其它功能
            self._log(f"更新模块不可用: {type(exc).__name__}: {exc}")
            return False

        current = _app_version()
        proxy = self._read_network_proxy()   # 主线程读控件；后台线程只用字符串
        self._update_check_pending = True
        self._set_update_button_state("disabled")
        self._set_update_status("正在检查更新…")
        if manual:
            self._log("正在检查更新（后台进行，不阻塞界面）...")

        def worker() -> None:
            """后台线程：网络请求 + 版本比较，结果放进队列。"""
            try:
                info, error = _call_with_optional_proxy(
                    updater.check_for_update, current, target, proxy=proxy)
            except Exception as exc:  # noqa: BLE001 - updater 约定不抛，双保险
                info, error = None, f"{type(exc).__name__}: {exc}"
            try:
                self.events.put(("update", info, str(error or "")))
            except Exception:  # noqa: BLE001 - 队列已失效时只能放弃
                pass

        try:
            threading.Thread(target=worker, name="wechat-update-check",
                             daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self._update_check_pending = False
            self._set_update_button_state("normal")
            self._log(f"更新检查启动失败: {type(exc).__name__}: {exc}")
            return False
        return True

    def _on_update_result(self, info, error: str) -> None:
        """主线程处理检查结果：无更新/失败只写日志，有新版本弹确认框（默认否）。"""
        self._update_check_pending = False
        self._set_update_button_state("normal")
        current = _app_version()
        if error:
            self._update_last_check_ts = time.time()
            self._set_update_status("检查失败：" + _one_line(error, 60))
            self._save_config(quiet=True)
            self._log(f"检查更新失败（仅记录，不影响使用）：{error}")
            return
        self._update_last_check_ts = time.time()
        if info is None:
            self._set_update_status("已是最新版本")
            self._save_config(quiet=True)
            self._log(f"更新检查：已是最新版本 v{current}")
            return
        version = str(getattr(info, "version", "") or "?")
        self._update_info = info
        self._set_update_status(f"发现新版本 v{version}")
        self._save_config(quiet=True)   # 记住检查时间：每日一次节流跨重启有效
        notes = _one_line(getattr(info, "notes", ""), 80)
        self._log(f"发现新版本 v{version}（当前 v{current}）"
                  + (f"：{notes}" if notes else ""))
        # 窗口在托盘里时先还原，避免确认框弹在看不见的父窗口后面
        try:
            if not self._window_visible():
                tray = getattr(self, "_tray", None)
                if tray is not None and tray.is_alive():
                    self._restore_from_tray()
        except Exception:  # noqa: BLE001 - 还原窗口失败不影响提示
            pass
        if not self._confirm_update_download(info):
            self._log("用户选择暂不更新（可在设置里点「立即检查更新」再次检查）")
            self._set_update_status(f"发现新版本 v{version}（未下载）")
            return
        self._start_update_download(info)

    def _confirm_update_download(self, info) -> bool:
        """发现新版本后的确认框：默认「否」，只在主线程调用。"""
        version = str(getattr(info, "version", "") or "?")
        current = _app_version()
        portable = bool(getattr(info, "portable", False))
        lines = [f"发现新版本 v{version}（当前 v{current}）"]
        try:
            size = int(getattr(info, "size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        if size > 0:
            package = "绿色版压缩包" if portable else "安装包"
            lines.append(f"{package}大小：{_fmt_size(size)}")
        notes = _one_line(getattr(info, "notes", ""), 160)
        if notes:
            lines.append(f"更新说明：{notes}")
        lines.append("")
        lines.append("是否下载 Windows x64 绿色版？" if portable else "是否现在下载并安装？")
        try:
            return bool(messagebox.askyesno("发现新版本", "\n".join(lines),
                                            parent=self.root,
                                            default=messagebox.NO))
        except tk.TclError:
            return False

    def _start_update_download(self, info) -> bool:
        """在后台下载更新包，成功或失败都通过事件通知界面。"""
        if self._update_download_pending:
            self._log("更新包正在下载中，请稍候...")
            return False
        try:
            from . import updater
        except Exception as exc:  # noqa: BLE001
            self._log(f"更新模块不可用: {type(exc).__name__}: {exc}")
            return False
        version = str(getattr(info, "version", "") or "?")
        proxy = self._read_network_proxy()   # 主线程读控件；后台线程只用字符串
        self._update_download_pending = True
        self._update_progress_pct = 0
        self._set_update_button_state("disabled")
        self._set_update_status(f"正在下载更新包 v{version}…")
        self._log(f"开始下载更新包 v{version}（后台进行，进度显示在底部）...")

        def worker() -> None:
            def on_progress(pct) -> None:
                try:
                    self.events.put(("update_progress", int(pct), ""))
                except Exception:  # noqa: BLE001
                    pass

            try:
                dest_dir = DATA_DIR / UPDATE_DOWNLOAD_DIRNAME
                path = _call_with_optional_proxy(
                    updater.download_update, info, dest_dir,
                    progress_cb=on_progress, proxy=proxy)
            except Exception as exc:  # noqa: BLE001 - 失败只提示，不崩溃
                try:
                    self.events.put(
                        ("update_error", f"{type(exc).__name__}: {exc}", ""))
                except Exception:  # noqa: BLE001
                    pass
                return
            updater.cleanup_downloads(dest_dir, keep_path=path)
            try:
                self.events.put(("update_downloaded", str(path), info))
            except Exception:  # noqa: BLE001
                pass

        try:
            threading.Thread(target=worker, name="wechat-update-download",
                             daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self._update_download_pending = False
            self._update_progress_pct = None
            self._set_update_button_state("normal")
            self._log(f"更新下载启动失败: {type(exc).__name__}: {exc}")
            return False
        return True

    def _on_update_progress(self, pct) -> None:
        """主线程处理下载进度：底部状态栏 + 进度条。"""
        try:
            value = max(0, min(100, int(pct)))
        except (TypeError, ValueError):
            value = 0
        self._update_progress_pct = value
        self._set_update_status(f"正在下载更新包 {value}%")
        self._set_progress_value(value)
        try:
            self.var_current.set(f"更新包下载 {value}%")
        except (tk.TclError, AttributeError):
            pass

    def _on_update_error(self, message: str) -> None:
        """主线程处理下载失败：恢复界面状态，只记录日志 + 状态栏提示。"""
        self._update_download_pending = False
        self._update_progress_pct = None
        self._set_update_button_state("normal")
        self._set_progress_value(0)
        text = str(message or "未知错误")
        self._set_update_status("更新包下载失败")
        self._log(f"更新包下载失败（不影响继续使用）：{text}")

    def _on_update_downloaded(self, path_text, info) -> None:
        """主线程处理下载完成：安装版走安装流程，绿色版提示位置并打开文件夹。"""
        self._update_download_pending = False
        self._update_progress_pct = None
        self._set_progress_value(0)
        self._set_update_button_state("normal")
        version = str(getattr(info, "version", "") or "?")
        path_text = str(path_text or "")
        portable = bool(getattr(info, "portable", False))
        self._set_update_status(f"已下载 v{version}")
        self._log(f"更新包已下载并通过校验：{path_text}")
        try:
            from . import updater
            installed = not portable and updater.is_installed()
        except Exception as exc:  # noqa: BLE001 - 判断失败按绿色版处理
            installed = False
            self._log(f"判断安装版/绿色版失败（按绿色版处理）: "
                      f"{type(exc).__name__}: {exc}")
        if not installed:
            if portable:
                instructions = ("请将绿色版完整解压到新目录。退出旧程序后，"
                                "可以把原目录的 data 和 downloads 复制过去，再启动新版本。")
            else:
                instructions = "请在打开的文件夹中运行安装包完成更新。"
            self._log(f"绿色版：{instructions}")
            try:
                messagebox.showinfo(
                    "更新包已下载",
                    f"{path_text}\n\n{instructions}",
                    parent=self.root)
            except tk.TclError:
                pass
            self._open_update_folder(path_text)
            return
        if not self._confirm_install_update(version):
            self._log("用户选择稍后安装，安装包保留在：" + path_text)
            self._set_update_status(f"已下载 v{version}（等待安装）")
            return
        self._install_update(path_text)

    def _confirm_install_update(self, version: str) -> bool:
        try:
            return bool(messagebox.askyesno(
                "准备安装更新",
                f"更新包 v{version} 已准备好。\n\n"
                "将退出程序并启动安装程序，是否继续？",
                parent=self.root, default=messagebox.YES))
        except tk.TclError:
            return False

    def _install_update(self, path_text: str) -> bool:
        """保存配置 -> 标记强制退出 -> 启动安装器 -> 成功则退出程序。"""
        try:
            from . import updater
        except Exception as exc:  # noqa: BLE001
            self._log(f"更新模块不可用: {type(exc).__name__}: {exc}")
            return False
        self._save_config(quiet=True)
        self._force_quit = True
        try:
            error = str(updater.launch_installer(path_text) or "")
        except Exception as exc:  # noqa: BLE001 - launch_installer 约定不抛
            error = f"{type(exc).__name__}: {exc}"
        if error:
            self._force_quit = False
            self._set_update_status("启动安装程序失败")
            self._log(f"启动安装程序失败：{error}")
            try:
                messagebox.showerror("安装失败",
                                     f"无法启动安装程序：\n{error}",
                                     parent=self.root)
            except tk.TclError:
                pass
            return False
        self._log("已启动安装程序，程序即将退出并完成更新")
        self._on_close()
        return True

    def _open_update_folder(self, path_text: str) -> None:
        """打开更新包所在文件夹（绿色版提示用）。"""
        try:
            folder = Path(str(path_text or "")).expanduser().parent
        except (TypeError, ValueError, OSError):
            folder = Path(".")
        if _open_in_explorer(folder):
            self._log(f"已打开更新包所在文件夹：{folder}")
        else:
            self._log(f"打开文件夹失败，请手动打开：{folder}")

    # ------------------------------------------------------------ 设置对话框

    def _open_settings(self) -> None:
        if self._settings_win is not None:
            try:
                self._settings_win.lift()
                self._settings_win.focus_set()
            except tk.TclError:
                pass
            return
        p = self.palette
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.transient(self.root)
        win.resizable(False, False)
        win.configure(bg=p["bg"])
        self._settings_win = win

        frame = ttk.Frame(win, padding=18)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)
        row = 0

        ttk.Label(frame, text="输出目录",
                  style="Section.TLabel").grid(row=row, column=0, sticky="w")
        row += 1
        dir_row = ttk.Frame(frame)
        dir_row.grid(row=row, column=0, columnspan=2, sticky="ew",
                     pady=(4, 0))
        dir_row.columnconfigure(0, weight=1)
        ttk.Entry(dir_row, textvariable=self.var_out_dir).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(dir_row, text="浏览...", width=7,
                   command=lambda: self._browse_out_dir(win)).grid(
            row=0, column=1, padx=(8, 0))
        row += 1

        ttk.Label(frame, text="并发数（1-12）",
                  style="Section.TLabel").grid(row=row, column=0, sticky="w",
                                               pady=(14, 2))
        ttk.Spinbox(frame, from_=1, to=12, width=6, justify="center",
                    textvariable=self.var_workers).grid(row=row, column=1,
                                                        sticky="w",
                                                        pady=(14, 2))
        row += 1

        ttk.Label(frame, text="扫描间隔（3-60 秒）",
                  style="Section.TLabel").grid(row=row, column=0, sticky="w",
                                               pady=(6, 2))
        ttk.Spinbox(frame, from_=3, to=60, width=6, justify="center",
                    textvariable=self.var_interval).grid(row=row, column=1,
                                                         sticky="w",
                                                         pady=(6, 2))
        row += 1

        ttk.Label(frame, text="文件名模板",
                  style="Section.TLabel").grid(row=row, column=0, sticky="w",
                                               pady=(14, 2))
        ttk.Entry(frame, textvariable=self.var_filename_template).grid(
            row=row, column=1, sticky="ew", pady=(14, 2))
        row += 1
        ttk.Label(frame, textvariable=self.var_template_preview,
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w")
        row += 1
        ttk.Label(frame, text="占位符：{author} {title} {dur} {date} {time} "
                              "{feed_id} {media_id8}；留空=沿用旧命名",
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w", pady=(2, 0))
        row += 1

        ttk.Checkbutton(frame, text="发现新作品后自动下载",
                        variable=self.var_auto,
                        command=self._on_auto_changed).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(16, 2))
        row += 1
        ttk.Checkbutton(frame, text="启动时自动开始监听",
                        variable=self.var_autostart).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
        row += 1
        ttk.Checkbutton(frame, text="启用全局热键 Ctrl+Alt+D（立即扫描）",
                        variable=self.var_hotkey).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
        row += 1
        ttk.Checkbutton(frame, text="缓存标题到本地（data/meta_cache.json）",
                        variable=self.var_cache_titles).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
        row += 1
        ttk.Label(frame, text="关闭后不再写入标题缓存（已有缓存文件保留，不会删除）",
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w", pady=(0, 0))
        row += 1

        # v2.9.1：规则热更新（静态 https 地址，无需服务器）
        ttk.Label(frame, text="规则更新",
                  style="Section.TLabel").grid(row=row, column=0, sticky="w",
                                               pady=(14, 2))
        row += 1
        ttk.Label(frame, text="默认从 GitHub 获取兼容规则。支持自定义 HTTPS 地址，留空关闭规则检查。",
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w")
        row += 1
        rules_row = ttk.Frame(frame)
        rules_row.grid(row=row, column=0, columnspan=2, sticky="ew",
                       pady=(4, 2))
        rules_row.columnconfigure(0, weight=1)
        ttk.Entry(rules_row, textvariable=self.var_rules_url, width=44).grid(
            row=0, column=0, sticky="ew")
        self.btn_rules_check = ttk.Button(
            rules_row, text="立即检查规则更新", width=16,
            command=self._check_rules_now)
        self.btn_rules_check.grid(row=0, column=1, padx=(8, 0))
        row += 1
        ttk.Checkbutton(frame, text="启动时自动检查（每天一次）",
                        variable=self.var_rules_auto).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        row += 1

        # v2.10.0：可选网络代理（规则更新 / 自动更新访问 GitHub raw 用）
        proxy_row = ttk.Frame(frame)
        proxy_row.grid(row=row, column=0, columnspan=2, sticky="ew",
                       pady=(8, 2))
        proxy_row.columnconfigure(1, weight=1)
        ttk.Label(proxy_row, text="网络代理（可选）",
                  style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Entry(proxy_row, textvariable=self.var_network_proxy,
                  width=38).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        row += 1
        ttk.Label(frame, text="访问 GitHub raw / 更新清单用，"
                              "如 http://127.0.0.1:<端口>；留空=直连",
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w")
        row += 1

        # v2.10.0 W3：关闭窗口时最小化到托盘 / 直接退出
        ttk.Label(frame, text="关闭窗口时",
                  style="Section.TLabel").grid(row=row, column=0, sticky="w",
                                               pady=(14, 2))
        row += 1
        close_row = ttk.Frame(frame)
        close_row.grid(row=row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Radiobutton(close_row, text="最小化到托盘（继续监听）",
                        variable=self.var_close_to_tray,
                        value=True).pack(side="left")
        ttk.Radiobutton(close_row, text="直接退出",
                        variable=self.var_close_to_tray,
                        value=False).pack(side="left", padx=(14, 0))
        row += 1
        ttk.Label(frame, text="托盘不可用时（如被安全软件拦截）关闭窗口将直接退出。",
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w", pady=(2, 0))
        row += 1

        # v2.10.0 W2：关于 / 更新
        update_head = ttk.Frame(frame)
        update_head.grid(row=row, column=0, columnspan=2, sticky="ew",
                         pady=(14, 2))
        ttk.Label(update_head, text="关于 / 更新",
                  style="Section.TLabel").pack(side="left")
        ttk.Label(update_head, text=f"当前版本：v{_app_version()}",
                  style="Sub.TLabel").pack(side="right")
        row += 1
        ttk.Label(frame, textvariable=self.var_update_status,
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w")
        row += 1
        update_row = ttk.Frame(frame)
        update_row.grid(row=row, column=0, columnspan=2, sticky="ew",
                        pady=(4, 2))
        update_row.columnconfigure(0, weight=1)
        ttk.Entry(update_row, textvariable=self.var_update_url,
                  width=44).grid(row=0, column=0, sticky="ew")
        self.btn_update_check = ttk.Button(
            update_row, text="立即检查更新", width=12,
            command=self._check_update_now)
        self.btn_update_check.grid(row=0, column=1, padx=(8, 0))
        row += 1
        ttk.Checkbutton(frame, text="启动后自动检查更新（每天一次）",
                        variable=self.var_update_auto).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        row += 1
        ttk.Label(frame, text="默认从 GitHub Releases 检查 Windows x64 绿色版。"
                              "下载后请完整解压，再启动新版本。",
                  style="Sub.TLabel", wraplength=400,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w", pady=(0, 0))
        row += 1

        ttk.Label(frame, text="提示：修改输出目录后，排队中的任务需要重新提交。",
                  style="Sub.TLabel", wraplength=380,
                  justify="left").grid(row=row, column=0, columnspan=2,
                                       sticky="w", pady=(14, 0))
        row += 1

        btns = ttk.Frame(frame)
        btns.grid(row=row, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(btns, text="保存", style="Accent.TButton", width=8,
                   command=self._save_settings).pack(side="right")
        ttk.Button(btns, text="取消", width=8,
                   command=self._close_settings).pack(side="right", padx=(0, 8))

        win.protocol("WM_DELETE_WINDOW", self._close_settings)
        win.bind("<Escape>", lambda _e: self._close_settings())
        self._update_template_preview()
        try:
            win.update_idletasks()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{rx + max(0, (rw - w) // 2)}"
                         f"+{ry + max(0, (rh - h) // 3)}")
        except tk.TclError:
            pass
        try:
            win.grab_set()
        except tk.TclError:
            pass

    def _save_settings(self) -> None:
        self._apply_interval()
        self._apply_workers()
        self._apply_filename_template()
        self._apply_log_level()
        self._apply_hotkey_setting()
        self._apply_cache_titles(persist=True)
        self._apply_rules_settings()
        self._apply_network_proxy()
        self._apply_close_to_tray()
        self._apply_update_settings()
        self._save_config(quiet=True)
        rules_text = ("开（%s）" % self._rules_url
                      if self._rules_auto and self._rules_url else "关")
        self._log(f"设置已保存：并发 {self._read_workers()}，"
                  f"扫描间隔 {self._read_interval()} 秒，"
                  f"文件名模板 {self._filename_template or '（沿用旧命名）'}，"
                  f"自动下载 {'开' if self._auto_download_enabled() else '关'}，"
                  f"自动监听 {'开' if self._autostart_enabled() else '关'}，"
                  f"热键 {'开' if self._hotkey_enabled else '关'}，"
                  f"标题缓存 {'开' if self._read_cache_titles() else '关'}，"
                  f"规则更新 {rules_text}，"
                  f"网络代理 {self._read_network_proxy() or '直连'}，"
                  f"关闭窗口 {'最小化到托盘' if self._close_to_tray else '直接退出'}，"
                  f"自动更新 {'开' if self._read_update_auto() else '关'}")
        self._close_settings()

    def _close_settings(self) -> None:
        win = self._settings_win
        self._settings_win = None
        if hasattr(self, "btn_update_check"):
            self.btn_update_check = None
        if win is None:
            return
        try:
            win.grab_release()
        except tk.TclError:
            pass
        try:
            win.destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 数据库与列表

    def _open_store(self) -> None:
        self._db_path = DB_PATH
        try:
            self.store = Store(DB_PATH)
            self._log(f"索引数据库: {DB_PATH}")
            return
        except Exception as exc:  # noqa: BLE001 - 数据库打不开时降级
            self._log(f"打开索引数据库失败: {type(exc).__name__}: {exc}，改用临时数据库")
        try:
            tmp = Path(tempfile.gettempdir()) / f"wechat_dl_index_{os.getpid()}.db"
            self.store = Store(tmp)
            self._db_path = tmp
            self._log(f"临时索引数据库: {tmp}")
        except Exception as exc:  # noqa: BLE001
            self._log(f"临时数据库也不可用: {type(exc).__name__}: {exc}，本次运行不落盘")
            self.store = None

    def _load_history(self) -> None:
        if self.store is None:
            return
        try:
            self._ignored = self.store.ignored_ids()
        except Exception:  # noqa: BLE001
            self._ignored = set()
        # v2.10.0 W4：只清理瞬态记录（地址早已失效），失败项保留最近 200 条 / 14 天，
        # 这样重启后仍能看到上次为什么失败，也能点「重试失败项」继续下载。
        try:
            result = self.store.purge_unfinished()
        except Exception:  # noqa: BLE001 - 清理失败不影响加载历史
            result = None
        deleted_transient = deleted_failed = 0
        if isinstance(result, (tuple, list)) and len(result) >= 2:
            try:
                deleted_transient = max(int(result[0] or 0), 0)
                deleted_failed = max(int(result[1] or 0), 0)
            except (TypeError, ValueError):
                deleted_transient = deleted_failed = 0
        elif isinstance(result, int):   # 兼容旧 Store 返回值（只清理瞬态）
            deleted_transient = max(result, 0)
        if deleted_transient:
            self._log(f"已清理上次遗留的 {deleted_transient} 条未完成记录")
        if deleted_failed:
            self._log(f"已清理 {deleted_failed} 条超过保留期限/数量上限的失败记录")
        try:
            rows = self.store.all()
        except Exception as exc:  # noqa: BLE001
            self._log(f"读取历史记录失败: {type(exc).__name__}: {exc}")
            return
        failed_kept = 0
        for item in rows:
            if item.media_id in self._ignored:
                continue
            if item.status in TRANSIENT_STATUSES:
                # 正常流程下 purge 已删掉瞬态记录；这里兜底旧库/清理失败的情况
                item.status = "待下载"
                try:
                    self.store.update(item.media_id, status="待下载")
                except Exception:  # noqa: BLE001
                    pass
            if item.status == "失败":
                failed_kept += 1
            self.items[item.media_id] = item
        if rows:
            self._log(f"已加载历史记录 {len(rows)} 条")
            if failed_kept:
                self._log(f"其中失败记录 {failed_kept} 条已保留"
                          "（错误原因见详情，可点「重试失败项」重新下载）")
            upgraded = self._upgrade_titles_from_cache()
            if upgraded:
                self._log(f"已从标题缓存补全 {upgraded} 条历史标题")
        else:
            self._log("暂无历史记录，等待扫描发现新作品")

    def _upgrade_titles_from_cache(self) -> int:
        """启动时用本地 meta_cache / 内存索引补全历史条目里的占位标题。"""
        try:
            from .metaindex import GLOBAL as meta
        except Exception:  # noqa: BLE001
            return 0
        count = 0
        for item in list(self.items.values()):
            if not _is_placeholder_title(item.title):
                continue
            try:
                author, title, source = meta.lookup(
                    str(getattr(item, "feed_id", "") or ""), item.media_id)
            except Exception:  # noqa: BLE001
                continue
            if self._apply_title_update(item, title, author, source):
                count += 1
        return count

    def _apply_title_update(self, item: MediaItem, title: str,
                            author: str = "", source: str = "") -> bool:
        """把真实标题写回条目、数据库与列表行；返回是否发生了替换。"""
        title = str(title or "").strip()
        if not _should_replace_title(item.title, title):
            return False
        item.title = title[:200]
        updates: dict = {"title": item.title}
        source = str(source or "").strip()
        if source:
            item.title_source = source
            updates["title_source"] = source
        author_text = _one_line(author, 60)
        if author_text and not (item.author or "").strip():
            item.author = author_text
            updates["author"] = author_text
        if self.store is not None:
            try:
                self.store.update(item.media_id, **updates)
            except Exception:  # noqa: BLE001
                pass
        try:
            if hasattr(self, "tree") and self.tree.exists(item.media_id):
                self._update_row(item)
        except tk.TclError:
            pass
        return True

    def _status_column(self, item: MediaItem) -> str:
        status = item.status or "待下载"
        if status == "下载中":
            pct = self._progress.get(item.media_id)
            if pct is not None:
                return f"下载中 {pct}%"
        if status == "失败":
            return _failure_status_text(getattr(item, "error_kind", ""))
        return status

    def _row_values(self, item: MediaItem) -> tuple:
        title = _one_line(_title_display(item), 46) or TITLE_NONE
        author = _one_line(item.author, 24) or "-"
        return (self._status_column(item), title, author,
                _fmt_duration(item.duration))

    def _row_tags(self, item: MediaItem, index: int) -> tuple:
        tag = _STATUS_TAGS.get(item.status or "待下载", "sub")
        tags: list[str] = [tag]
        if index % 2 == 1:
            tags.append("stripe")
        return tuple(tags)

    def _tags_for(self, item: MediaItem, index: int, selected: bool) -> tuple:
        """选中行不加自定义 tag，避免 tag 颜色盖掉 ttk 的选中高亮。"""
        if selected:
            return ()
        return self._row_tags(item, index)

    def _restyle_rows(self) -> None:
        """根据当前选中状态重设每行 tag（斑马纹 / 状态色 / 选中高亮）。"""
        try:
            selected = set(self.tree.selection())
        except tk.TclError:
            return
        for index, media_id in enumerate(self._view_ids):
            item = self.items.get(media_id)
            if item is None:
                continue
            try:
                self.tree.item(media_id,
                               tags=self._tags_for(item, index,
                                                   media_id in selected))
            except tk.TclError:
                pass

    def _visible_media_ids(self) -> list[str]:
        """纯前端过滤 + 排序：全程只读 self.items，不碰 store。"""
        query = self._search_query()
        filter_key = self._filter_key()
        rows: list[MediaItem] = []
        for item in self.items.values():
            if not _match_filter(item.status or "待下载", filter_key):
                continue
            if query:
                haystack = ((item.title or "") + " " + (item.author or "")).casefold()
                if query not in haystack:
                    continue
            rows.append(item)

        col = self._sort_col
        desc = self._sort_desc
        if col == "status":
            rows.sort(key=lambda it: _STATUS_RANK.get(it.status or "待下载", 99),
                      reverse=desc)
        elif col == "duration":
            rows.sort(key=lambda it: int(it.duration or 0), reverse=desc)
        elif col == "title":
            rows.sort(key=lambda it: (it.title or "").casefold(), reverse=desc)
        elif col == "author":
            rows.sort(key=lambda it: (it.author or "").casefold(), reverse=desc)
        else:
            rows.sort(key=lambda it: float(it.discovered or 0), reverse=True)
        return [item.media_id for item in rows]

    def _refresh_view(self, keep_selection: bool = True) -> None:
        """按当前搜索/筛选/排序重建列表；保留选中项与滚动位置。"""
        if not hasattr(self, "tree"):
            return
        try:
            previous = set(self.tree.selection()) if keep_selection else set()
        except tk.TclError:
            previous = set()
        try:
            children = self.tree.get_children()
            scroll = self.tree.yview()[0] if children else 0.0
        except tk.TclError:
            children = ()
            scroll = 0.0

        self._view_ids = self._visible_media_ids()
        self._suppress_select = True
        try:
            if children:
                self.tree.delete(*children)
            for index, media_id in enumerate(self._view_ids):
                item = self.items[media_id]
                self.tree.insert("", "end", iid=media_id,
                                 values=self._row_values(item),
                                 tags=self._row_tags(item, index))
            keep = [mid for mid in self._view_ids if mid in previous]
            if keep:
                self.tree.selection_set(keep)
                self.tree.focus(keep[0])
        except tk.TclError:
            pass
        finally:
            self._suppress_select = False

        try:
            if scroll > 0:
                self.tree.yview_moveto(min(scroll, 1.0))
        except tk.TclError:
            pass
        self._restyle_rows()
        self._update_empty_state()
        self._refresh_detail()

    def _update_row(self, item: MediaItem) -> None:
        media_id = item.media_id
        try:
            if not self.tree.exists(media_id):
                return
            index = self.tree.index(media_id)
            selected = media_id in self.tree.selection()
            self.tree.item(media_id, values=self._row_values(item),
                           tags=self._tags_for(item, index, selected))
        except tk.TclError:
            pass

    def _update_row_status(self, item: MediaItem) -> None:
        """进度更新只改状态列，避免每个百分比都重绘整行。"""
        try:
            if self.tree.exists(item.media_id):
                self.tree.set(item.media_id, "status",
                              self._status_column(item))
        except tk.TclError:
            pass

    def _update_empty_state(self) -> None:
        if not hasattr(self, "empty_layer"):
            return
        if not self.items:
            self.var_empty_title.set(EMPTY_TITLE)
            self.var_empty_body.set(EMPTY_GUIDE)
            try:
                self.empty_layer.place(relx=0.5, rely=0.44, anchor="center")
            except tk.TclError:
                pass
        elif not self._view_ids:
            self.var_empty_title.set(EMPTY_NO_MATCH_TITLE)
            self.var_empty_body.set(EMPTY_NO_MATCH_BODY)
            try:
                self.empty_layer.place(relx=0.5, rely=0.44, anchor="center")
            except tk.TclError:
                pass
        else:
            try:
                self.empty_layer.place_forget()
            except tk.TclError:
                pass

    def _refresh_stats(self) -> None:
        total = len(self.items)
        done = waiting = failed = 0
        for item in self.items.values():
            status = item.status or "待下载"
            if status == "已完成":
                done += 1
            elif status == "待下载":
                waiting += 1
            elif status == "失败":
                failed += 1
        try:
            self.var_stats.set(f"完成 {done} · 待下 {waiting} · "
                               f"失败 {failed} · 共 {total}")
        except tk.TclError:
            pass

    def _selected_media_ids(self) -> list[str]:
        try:
            selection = self.tree.selection()
        except tk.TclError:
            return []
        return [mid for mid in selection if mid in self.items]

    def _selected_items(self) -> list[MediaItem]:
        return [self.items[mid] for mid in self._selected_media_ids()]

    def _sort_by(self, column: str) -> None:
        if column not in _SORT_COLUMNS:
            return
        if self._sort_col == column:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = column
            self._sort_desc = False
        self._update_headings()
        self._refresh_view()

    def _update_headings(self) -> None:
        for column in _SORT_COLUMNS:
            text = _COLUMN_TITLES[column]
            if column == self._sort_col:
                text += " ↓" if self._sort_desc else " ↑"
            try:
                self.tree.heading(column, text=text,
                                  command=lambda c=column: self._sort_by(c))
            except tk.TclError:
                pass

    # ------------------------------------------------------------ 搜索 / 筛选

    def _set_search_placeholder(self) -> None:
        self._search_ph_active = True
        self.var_search.set(SEARCH_PLACEHOLDER)
        try:
            self.ent_search.configure(foreground=self.palette["sub"])
        except tk.TclError:
            pass

    def _on_search_focus_in(self, _event=None) -> None:
        if not self._search_ph_active:
            return
        self._search_ph_active = False
        self.var_search.set("")
        try:
            self.ent_search.configure(foreground=self.palette["fg"])
        except tk.TclError:
            pass

    def _on_search_focus_out(self, _event=None) -> None:
        try:
            text = self.var_search.get()
        except tk.TclError:
            return
        if text.strip():
            return
        self._set_search_placeholder()
        self._refresh_view()

    def _on_search_var_changed(self, *_args) -> None:
        if self._search_ph_active:
            return
        self._refresh_view()

    def _on_filter_changed(self, _event=None) -> None:
        self._refresh_view()

    def _search_query(self) -> str:
        try:
            text = self.var_search.get()
        except tk.TclError:
            return ""
        if self._search_ph_active:
            return ""
        return text.strip().casefold()

    def _filter_key(self) -> str:
        try:
            key = self.var_filter.get()
        except tk.TclError:
            return FILTER_CHOICES[0]
        return key if key in FILTER_CHOICES else FILTER_CHOICES[0]

    # ------------------------------------------------------------ 详情卡片

    def _on_card_configure(self, event) -> None:
        if event.width < 120:
            return
        wrap = max(180, event.width - 40)
        for widget in (getattr(self, "_lbl_detail_title", None),
                       getattr(self, "_lbl_detail_meta", None),
                       getattr(self, "_lbl_detail_path", None)):
            if widget is None:
                continue
            try:
                widget.configure(wraplength=wrap)
            except tk.TclError:
                pass

    def _on_tree_select(self, _event=None) -> None:
        if self._suppress_select:
            return
        self._restyle_rows()
        self._refresh_detail()

    def _detail_error_text(self, item: MediaItem) -> str:
        """详情卡片失败文案：原因 + 换行 + 可操作提示（有分类时）。"""
        kind = str(getattr(item, "error_kind", "") or "")
        message = _one_line(getattr(item, "error", ""), 110) or "下载失败"
        label = label_of(kind) if kind else ""
        head = f"上次失败（{label}）：{message}" if label else f"上次失败：{message}"
        hint = str(getattr(item, "_error_hint", "") or "").strip()
        if not hint and kind:
            try:
                hint = hint_of(kind)
            except Exception:  # noqa: BLE001 - 提示缺失不影响展示
                hint = ""
        hint = _one_line(hint, 140)
        return head + ("\n" + hint if hint else "")

    def _refresh_detail(self) -> None:
        if not hasattr(self, "cover_canvas"):
            return
        ids = self._selected_media_ids()
        self._detail_ids = ids
        if getattr(self, "_settings_win", None) is not None:
            self._update_template_preview()   # 设置面板打开时同步模板预览

        if not ids:
            self.var_detail_title.set("未选择作品")
            self.var_detail_meta.set("从左侧列表选择一条作品查看详情")
            self.var_detail_path.set("")
            self._set_path_style(False)
            self._set_chip("")
            self._set_detail_buttons(False)
            self._render_cover_none("")
            return

        if len(ids) > 1:
            self.var_detail_title.set(f"已选择 {len(ids)} 条作品")
            self.var_detail_meta.set("可批量下载或删除；Ctrl+点击可继续增减选择")
            self.var_detail_path.set("")
            self._set_path_style(False)
            self._set_chip("")
            self._set_detail_buttons(True)
            self._render_cover_none("多选模式")
            return

        item = self.items.get(ids[0])
        if item is None:
            self.var_detail_title.set("未选择作品")
            self.var_detail_meta.set("从左侧列表选择一条作品查看详情")
            self.var_detail_path.set("")
            self._set_path_style(False)
            self._set_chip("")
            self._set_detail_buttons(False)
            self._render_cover_none("选择左侧作品查看详情")
            return

        title = _title_display(item)
        author = (item.author or "").strip() or "未知作者"
        self.var_detail_title.set(title)
        meta_line = (f"作者：{_one_line(author, 24)} · 时长：{_fmt_duration(item.duration)}"
                     f" · 大小：{_fmt_size(item.size)}")
        source_text = _title_source_text(getattr(item, "title_source", ""))
        if source_text:
            meta_line += "\n" + source_text
        self.var_detail_meta.set(meta_line)
        path = (item.path or "").strip()
        if path:
            self.var_detail_path.set("路径：" + _shorten_path(path, 76))
            self._set_path_style(True)
        elif getattr(item, "error", ""):
            self.var_detail_path.set(self._detail_error_text(item))
            self._set_path_style(False)
        else:
            self.var_detail_path.set("路径：尚未下载，点「下载」后自动保存")
            self._set_path_style(False)
        self._set_chip(item.status or "待下载")
        self._set_detail_buttons(True)
        self._render_cover(item)

    def _set_path_style(self, as_link: bool) -> None:
        try:
            self._lbl_detail_path.configure(
                style="Link.TLabel" if as_link else "DetailHint.TLabel",
                cursor="hand2" if as_link else "arrow")
        except tk.TclError:
            pass

    def _set_chip(self, status: str) -> None:
        if not status:
            try:
                self.lbl_chip.pack_forget()
            except tk.TclError:
                pass
            return
        color = self.palette.get(_STATUS_COLORS.get(status, "sub"),
                                 self.palette["sub"])
        try:
            self.lbl_chip.configure(text=status, fg=color,
                                    bg=self.palette["chip_bg"])
            if not self.lbl_chip.winfo_manager():
                self.lbl_chip.pack(side="left", padx=(12, 0))
        except tk.TclError:
            pass

    def _set_detail_buttons(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for button in getattr(self, "_detail_buttons", []):
            try:
                button.configure(state=state)
            except tk.TclError:
                pass

    # ------------------------------------------------------------ 封面

    def _render_cover_none(self, text: str) -> None:
        self._current_cover_url = ""
        self._draw_cover_placeholder(text)

    def _render_cover(self, item: MediaItem) -> None:
        url = (item.cover_url or "").strip()
        self._current_cover_url = url
        if not covers.available():
            self._draw_cover_placeholder("未安装 Pillow，无封面")
            return
        if not url:
            self._draw_cover_placeholder("无封面")
            return
        photo = self._cover_photos.get(url)
        if photo is not None:
            self._draw_cover_photo(photo)
            return
        if url in self._cover_failed:
            self._draw_cover_placeholder("无封面")
            return
        self._draw_cover_placeholder("加载中…")
        self._start_cover_load(url)

    def _draw_cover_placeholder(self, text: str) -> None:
        self._cover_placeholder_text = text
        self._cover_photo = None
        canvas = getattr(self, "cover_canvas", None)
        if canvas is None:
            return
        p = self.palette
        try:
            canvas.delete("all")
            canvas.configure(bg=p["card"])
            canvas.create_rectangle(2, 2, COVER_W - 2, COVER_H - 2,
                                    fill=p["chip_bg"], outline=p["border"])
            canvas.create_text(COVER_W // 2, COVER_H // 2, text=text,
                               fill=p["sub"], font=theme.font(10))
        except tk.TclError:
            pass

    def _draw_cover_photo(self, photo) -> None:
        self._cover_photo = photo          # 主线程强引用，防止被 GC
        canvas = getattr(self, "cover_canvas", None)
        if canvas is None:
            return
        try:
            canvas.delete("all")
            canvas.configure(bg=self.palette["card"])
            canvas.create_image(COVER_W // 2, COVER_H // 2, image=photo)
        except tk.TclError:
            pass

    def _start_cover_load(self, url: str) -> None:
        if url in self._cover_inflight:
            return
        self._cover_inflight.add(url)
        threading.Thread(target=self._cover_worker, args=(url,),
                         name="wechat-cover", daemon=True).start()

    def _cover_worker(self, url: str) -> None:
        """后台线程：只做网络下载 + PNG 转换，结果放队列。"""
        path = None
        try:
            path = covers.fetch_png(url, cache_dir=DATA_DIR / "covers",
                                    size=(COVER_W, COVER_H))
        except Exception:  # noqa: BLE001 - 封面失败不能影响主流程
            path = None
        self.events.put(("cover", url, str(path) if path else ""))

    def _on_cover_ready(self, url: str, path_text: str) -> None:
        self._cover_inflight.discard(url)
        if not path_text:
            self._cover_failed.add(url)
            if self._current_cover_url == url:
                self._draw_cover_placeholder("无封面")
            return
        photo = None
        try:
            photo = covers.make_photo(path_text, (COVER_W, COVER_H))
        except Exception:  # noqa: BLE001
            photo = None
        if photo is None:
            self._cover_failed.add(url)
            if self._current_cover_url == url:
                self._draw_cover_placeholder("无封面")
            return
        self._cover_photos[url] = photo
        # 简单的 LRU：超过上限时丢弃最早缓存的（当前显示的 self._cover_photo 仍持有引用）
        while len(self._cover_photos) > COVER_CACHE_LIMIT:
            oldest = next(iter(self._cover_photos))
            if oldest == url:
                break
            self._cover_photos.pop(oldest, None)
        if self._current_cover_url == url:
            self._draw_cover_photo(photo)

    # ------------------------------------------------------------ 日志 / 队列

    def _log(self, message: str) -> None:
        """写日志面板（只读 Text：写入时临时开启 state，写完恢复 disabled）。

        若 applog 可用，同时写一份到文件日志（失败不影响面板）。
        """
        if not hasattr(self, "txt_log"):
            return
        try:
            self._write_file_log(str(message))
        except Exception:  # noqa: BLE001
            pass
        text = f"[{time.strftime('%H:%M:%S')}] {message}\n"
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", text)
            line_count = int(self.txt_log.index("end-1c").split(".")[0])
            if line_count > LOG_MAX_LINES:
                self.txt_log.delete("1.0", f"{line_count - LOG_MAX_LINES + 200}.0")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        except tk.TclError:
            pass

    def _toggle_log(self) -> None:
        self._log_visible = not self._log_visible
        try:
            if self._log_visible:
                self.log_frame.grid()
                self.btn_log.configure(text="日志▴")
                self.txt_log.see("end")
            else:
                self.log_frame.grid_remove()
                self.btn_log.configure(text="日志▾")
        except tk.TclError:
            pass

    def _pump(self) -> None:
        """主线程定时消费事件队列；所有界面更新都在这里发生。"""
        try:
            for _ in range(400):
                try:
                    message = self.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_message(message)
                except Exception:  # noqa: BLE001 - 单条消息出错不能停掉轮询
                    self._log("处理界面事件时出错:\n" + traceback.format_exc())
        finally:
            try:
                self._update_runtime_labels()
            except Exception:  # noqa: BLE001
                pass
            if not self._closing:
                try:
                    self._pump_after_id = self.root.after(POLL_MS, self._pump)
                except tk.TclError:
                    pass

    def _handle_message(self, message: tuple) -> None:
        kind = message[0]
        if kind == "scan":
            self._on_scan_result(message[1], message[2], message[3])
        elif kind == "scan_error":
            self._on_scan_error(message[1], message[2], message[3])
        elif kind == "scan_stopped":
            self._on_scan_stopped(message[1])
        elif kind == "download":
            self._on_download_message(message[1], message[2], message[3])
        elif kind == "cover":
            self._on_cover_ready(message[1], message[2])
        elif kind == "diag":
            self._on_diag_ready(message[1])
        elif kind == "title_refresh":
            self._on_title_refresh(message[1], message[2])
        elif kind == "hotkey":
            self._on_hotkey()
        elif kind == "rules_update":
            self._on_rules_update(message[1])
        elif kind == "tray":
            self._handle_tray_action(message[1])
        elif kind == "update":
            self._on_update_result(message[1], str(message[2] or ""))
        elif kind == "update_progress":
            self._on_update_progress(message[1])
        elif kind == "update_error":
            self._on_update_error(str(message[1] or ""))
        elif kind == "update_downloaded":
            self._on_update_downloaded(message[1], message[2])
        elif kind == "log":
            self._log(str(message[1]))

    def _record_health(self) -> None:
        """
        v2.9.0：把 scanner 的数据形状指标交给 health 判定（版本号只作标签）。

        只在主线程调用；所有异常都吞掉——健康自检坏了不能影响抓取和列表。
        """
        try:
            from . import health as health_mod
            from . import scanner
        except Exception:  # noqa: BLE001
            return
        getter = getattr(scanner, "last_scan_stats", None)
        if not callable(getter):
            return
        try:
            raw = getter()
            stats = health_mod.ScanStats.from_dict(raw) if raw else None
        except Exception:  # noqa: BLE001
            return
        if stats is None:
            return
        try:
            alerts = health_mod.RECORDER.record(stats) or []
        except Exception:  # noqa: BLE001
            return
        errors: list[tuple[str, str]] = []
        warnings: list[tuple[str, str]] = []
        for alert in alerts:
            level = str(getattr(alert, "level", "") or "")
            message = str(getattr(alert, "message", "") or "")
            suggestion = str(getattr(alert, "suggestion", "") or "")
            if not message:
                continue
            if level == "error":
                errors.append((message, suggestion))
            elif level == "warn":
                warnings.append((message, suggestion))
        for message, suggestion in errors + warnings:
            extra = ("｜" + suggestion) if suggestion else ""
            self._log("解析健康提示：" + message + extra)
        text = ""
        if errors:
            text = "解析异常：" + _one_line(errors[0][0], 26)
        elif warnings:
            text = "解析提示：" + _one_line(warnings[0][0], 26)
        if text != self._health_text:
            self._health_text = text
            try:
                self.var_health.set(text)
            except tk.TclError:
                pass

    def _update_runtime_labels(self) -> None:
        last = self.last_scan
        if last.get("time"):
            scan_text = (f"最近扫描 {last.get('count', 0)} 条 · "
                         f"{float(last.get('elapsed') or 0.0):.1f}s")
        else:
            scan_text = "尚未扫描"
        if scan_text != self._scan_text:
            self._scan_text = scan_text
            try:
                self.var_scan.set(scan_text)
            except tk.TclError:
                pass

        pending = 0
        if self.downloader is not None:
            try:
                pending = self.downloader.pending()
            except Exception:  # noqa: BLE001
                pending = 0
        update_pct = getattr(self, "_update_progress_pct", None)
        if update_pct is not None:
            current_text = f"更新包下载 {int(update_pct)}%"
        elif self._current_mid and self._current_mid in self.items:
            item = self.items[self._current_mid]
            pct = self._progress.get(self._current_mid, 0)
            current_text = f"当前：{_one_line(_title_display(item), 24)} {pct}%"
        elif pending:
            current_text = f"队列等待 {pending} 个"
        else:
            current_text = "队列空闲"
        if current_text != self._current_text:
            self._current_text = current_text
            try:
                self.var_current.set(current_text)
            except tk.TclError:
                pass

        if not self._current_mid and not pending and update_pct is None:
            try:
                if float(self.progress.cget("value") or 0) != 0.0:
                    self.progress.configure(value=0)
            except (tk.TclError, ValueError, TypeError):
                pass

        # 占位标题超时自动从「标题获取中…」切到「无标题」（每 5 秒检查一次）
        self._refresh_title_placeholders()

    # ------------------------------------------------------------ 扫描线程

    def _autostart_monitor(self) -> None:
        if self._closing:
            return
        if not self._autostart_enabled():
            self._log("已按配置跳过自动监听")
            return
        self._log("按配置自动开始监听...")
        self._start_listen(notify=False)

    def _toggle_listen(self) -> None:
        if self._listening:
            self._stop_listen()
        else:
            self._start_listen()

    def _set_listening_ui(self) -> None:
        try:
            self.var_state.set("监听中" if self._listening else "已停止")
            self.btn_listen.configure(
                text="停止监听" if self._listening else "开始监听")
            self._dot.configure(text="●" if self._listening else "○",
                                bg=self.palette["bg"],
                                fg=self.palette["ok"] if self._listening
                                else self.palette["sub"])
        except tk.TclError:
            pass

    def _start_listen(self, notify: bool = True) -> None:
        if self._listening:
            return
        # 首次扫描是基线扫描（要读一遍微信内存，约 8 秒），先给个明确提示
        if not self.items and self._recent_window <= RECENT_WINDOW_SEC:
            try:
                self.var_empty_title.set("正在初始化扫描…")
                self.var_empty_body.set(
                    "首次启动需要读取一次微信内存（约 5~10 秒）\n"
                    "之后的视频通常 2~3 秒内出现在列表里")
                if hasattr(self, "empty_layer"):
                    self.empty_layer.place(relx=0.5, rely=0.44, anchor="center")
            except tk.TclError:
                pass
        if self._resolve_out_dir(create=True, notify=notify) is None:
            return
        if self._ensure_downloader() is None:
            return
        self._apply_interval()
        self._apply_workers()

        stop = threading.Event()
        trigger = threading.Event()
        self._scan_stop = stop
        self._scan_trigger = trigger
        self._scan_gen += 1
        generation = self._scan_gen
        self._listening = True
        self._set_listening_ui()
        self._scan_thread = threading.Thread(
            target=self._scan_loop, args=(stop, generation, trigger),
            name="wechat-scan", daemon=True)
        self._scan_thread.start()
        self._log(f"开始监听（每 {self._scan_interval:.0f} 秒扫描一次）")

    def _stop_listen(self) -> None:
        self._listening = False
        self._scan_gen += 1          # 让在途的旧结果失效
        if self._scan_stop is not None:
            self._scan_stop.set()
        self._scan_stop = None
        self._scan_trigger = None
        self._set_listening_ui()
        self._log("已停止监听")

    def _scan_loop(self, stop: threading.Event, generation: int,
                   trigger: threading.Event) -> None:
        """后台扫描线程：只调用 scanner 和 queue.put，绝不碰控件。"""
        while not stop.is_set():
            trigger.clear()
            force = self._force_full_next
            self._force_full_next = False
            # 后台静默补标题：只扫 feed 缓存那几个区域，通常 0.2~0.5 秒
            if not force:
                try:
                    refresh_meta(min_interval=15.0)
                except Exception:  # noqa: BLE001 - 补标题失败不影响抓取
                    pass
            started = time.perf_counter()
            try:
                items = scan_once(force_full=force)
            except Exception as exc:  # noqa: BLE001 - 扫描失败也不能让线程死掉
                elapsed = time.perf_counter() - started
                self.events.put(("scan_error", f"{type(exc).__name__}: {exc}",
                                 elapsed, generation))
            else:
                elapsed = time.perf_counter() - started
                self.events.put(("scan", items, elapsed, generation))

            interval = max(1.0, float(self._scan_interval or 2))
            deadline = time.monotonic() + interval
            while not stop.is_set():
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                if trigger.wait(min(remain, 0.4)):
                    break
        self.events.put(("scan_stopped", generation))

    def _request_scan_now(self) -> None:
        if self._listening and self._scan_trigger is not None:
            self._force_full_next = True
            self._scan_trigger.set()
            self._log("已请求立即全量扫描（在当前扫描结束后执行）")
            return
        if self._oneshot_pending:
            self._log("扫描正在进行中，请稍候...")
            return
        self._oneshot_pending = True
        self._log("立即扫描一次...")
        threading.Thread(target=self._oneshot_scan, name="wechat-scan-once",
                         daemon=True).start()

    def _oneshot_scan(self) -> None:
        generation = self._scan_gen
        started = time.perf_counter()
        try:
            # 手动刷新走全量扫描（重新发现热区），代价约 4~8 秒
            items = scan_once(force_full=True)
        except Exception as exc:  # noqa: BLE001
            elapsed = time.perf_counter() - started
            self.events.put(("scan_error", f"{type(exc).__name__}: {exc}",
                             elapsed, generation))
        else:
            elapsed = time.perf_counter() - started
            self.events.put(("scan", items, elapsed, generation))

    # ------------------------------------------------------------ 标题补全（v2.8）

    def _refresh_titles(self) -> None:
        """右键「重新补全标题」：后台 refresh_meta(force=True) 后再刷新列表。"""
        if self._title_refresh_pending:
            self._log("标题补全正在进行中，请稍候...")
            return
        pending = [(item.media_id, str(getattr(item, "feed_id", "") or ""))
                   for item in self.items.values()
                   if _is_placeholder_title(item.title)]
        if not pending:
            self._log("所有作品都已有标题，无需补全")
            return
        self._title_refresh_pending = True
        self._log(f"正在后台补全 {len(pending)} 条缺失标题...")
        threading.Thread(target=self._title_refresh_worker, args=(pending,),
                         name="wechat-title-refresh", daemon=True).start()

    def _title_refresh_worker(self, pending: list[tuple[str, str]]) -> None:
        """后台线程：强制刷新元数据索引，把能补到的标题放进事件队列。"""
        updates: list[tuple[str, str, str, str]] = []
        error = ""
        try:
            refresh_meta(force=True)
        except Exception as exc:  # noqa: BLE001 - 补标题失败不影响界面
            error = f"{type(exc).__name__}: {exc}"
        if not error:
            try:
                from .metaindex import GLOBAL as meta
            except Exception:  # noqa: BLE001
                meta = None
            if meta is not None:
                for media_id, feed_id in pending:
                    try:
                        author, title, source = meta.lookup(feed_id, media_id)
                    except Exception:  # noqa: BLE001
                        continue
                    if title:
                        updates.append((media_id, author, title, source))
        self.events.put(("title_refresh", updates, error))

    def _on_title_refresh(self, updates, error: str) -> None:
        self._title_refresh_pending = False
        if error:
            self._log(f"标题补全失败: {error}")
            return
        added = 0
        for media_id, author, title, source in updates or []:
            item = self.items.get(media_id)
            if item is None:
                continue
            if self._apply_title_update(item, title, author, source):
                added += 1
        if added:
            self._refresh_view()
            self._refresh_stats()
        self._log(f"标题补全完成，新增 {added} 条标题")

    def _refresh_title_placeholders(self) -> None:
        """占位标题到 60 秒后由「标题获取中…」自动切到「无标题」（列表+详情）。"""
        now = time.time()
        if now < self._title_tick_next:
            return
        self._title_tick_next = now + TITLE_TICK_SEC
        if not self.items:
            return
        changed = False
        for media_id in list(self._view_ids):
            item = self.items.get(media_id)
            if item is None or not _is_placeholder_title(item.title):
                continue
            expected = _one_line(_title_display(item, now), 46) or TITLE_NONE
            try:
                current = self.tree.set(media_id, "title")
            except tk.TclError:
                continue
            if current != expected:
                try:
                    self.tree.set(media_id, "title", expected)
                except tk.TclError:
                    pass
                changed = True
        if changed:
            try:
                if self._selected_media_ids():
                    self._refresh_detail()
            except tk.TclError:
                pass

    def _on_scan_result(self, items: list[MediaItem], elapsed: float,
                        generation: int) -> None:
        self._oneshot_pending = False
        if generation != self._scan_gen:
            return  # 旧扫描线程迟到的结果，丢弃
        self.last_scan = {"elapsed": elapsed, "count": len(items),
                          "time": time.time(), "error": ""}
        self._record_health()      # v2.9.0：数据形状健康采样（异常不影响列表）

        # 只显示"最近活跃"的作品（含此刻正在播放的），避免把几小时前的历史全倒出来。
        # 注意：不能用"启动时间"当分界——用户点监听之前就在播的视频也应该能看到。
        recent_window = float(getattr(self, "_recent_window", RECENT_WINDOW_SEC))
        now_ts = time.time()
        ignored = getattr(self, "_ignored", set())
        self._scan_error_count = 0
        self._last_scan_error = ""
        auto = self._auto_download_enabled()
        new_count = 0
        touched = False
        skipped_old = 0

        for item in items or []:
            if not item or not item.media_id:
                continue
            self._latest_media[item.media_id] = item   # 保留最新地址，供下载/重试使用
            if item.media_id in ignored:
                continue  # 用户清掉/删除过的作品，不再自动出现
            if item.discovered and now_ts - item.discovered > recent_window:
                skipped_old += 1
                continue
            existing = self.items.get(item.media_id)

            if existing is None:
                added = False
                if self.store is not None:
                    try:
                        added = self.store.add(item)
                    except Exception as exc:  # noqa: BLE001
                        self._log(f"写入索引失败: {type(exc).__name__}: {exc}")
                self.items[item.media_id] = item
                new_count += 1
                touched = True
                if added:
                    self._log(f"发现新作品: {_display_name(item)}")
                if auto:
                    self._submit_one(item, auto=True)
                continue

            # 已在列表里的老作品：刷新地址 / 封面链接 / 缺失的元信息
            updates: dict = {}
            if item.url and item.url != existing.url:
                existing.url = item.url
                updates["url"] = item.url
                if item.decode_key:
                    existing.decode_key = item.decode_key
                    updates["decode_key"] = item.decode_key
            if item.cover_url and item.cover_url != existing.cover_url:
                existing.cover_url = item.cover_url
                updates["cover_url"] = item.cover_url
                if self._current_cover_url == existing.cover_url:
                    touched = True
            incoming_title = str(item.title or "").strip()
            incoming_source = str(getattr(item, "title_source", "") or "").strip()
            if _should_replace_title(existing.title, incoming_title):
                existing.title = incoming_title[:200]
                updates["title"] = existing.title
                if incoming_source:
                    existing.title_source = incoming_source
                    updates["title_source"] = incoming_source
                touched = True
            elif (incoming_source and not existing.title_source
                  and not _is_placeholder_title(existing.title)):
                # 标题早已有，只是这次扫描才补上来源（诊断/详情要显示）
                existing.title_source = incoming_source
                updates["title_source"] = incoming_source
                touched = True
            if item.author and not existing.author:
                existing.author = item.author
                updates["author"] = item.author
                touched = True
            if item.duration and not existing.duration:
                existing.duration = item.duration
                updates["duration"] = item.duration
                touched = True
            if updates:
                if self.store is not None:
                    try:
                        self.store.update(item.media_id, **updates)
                    except Exception:  # noqa: BLE001
                        pass
                if self.tree.exists(item.media_id):
                    self._update_row(existing)

        if new_count or touched:
            self._refresh_view()
        if new_count:
            self._refresh_stats()
        self._log(f"本轮扫描: 命中 {len(items or [])} 条，新增 {new_count} 条，"
                  f"耗时 {elapsed:.2f}s")

    def _on_scan_error(self, message: str, elapsed: float,
                       generation: int) -> None:
        self._oneshot_pending = False
        if generation != self._scan_gen:
            return
        self.last_scan = {"elapsed": elapsed, "count": 0,
                          "time": time.time(), "error": message}
        if message == self._last_scan_error:
            self._scan_error_count += 1
            if self._scan_error_count % 20 == 0:
                self._log(f"扫描持续失败（第 {self._scan_error_count} 次）: {message}")
        else:
            self._last_scan_error = message
            self._scan_error_count = 1
            self._log(f"扫描失败: {message}")

    def _on_scan_stopped(self, generation: int) -> None:
        if generation != self._scan_gen:
            return
        if self._listening:
            self._listening = False
            self._set_listening_ui()
            self._log("扫描线程意外退出，已自动停止监听")

    # ------------------------------------------------------------ 下载

    def _on_download_event(self, kind: str, item: MediaItem | None,
                           payload) -> None:
        """Downloader 的回调（运行在下载线程）：只入队，绝不碰控件。"""
        self.events.put(("download", kind, item, payload))

    def _on_download_message(self, kind: str, item: MediaItem | None,
                             payload) -> None:
        if kind == "log" or item is None:
            if payload:
                self._log(f"下载器: {payload}")
            return

        media_id = item.media_id
        target = self.items.get(media_id) or item

        if kind == "status":
            target.status = str(payload or "下载中")
            if target.status in ("探测中", "下载中", "解密中"):
                self._current_mid = media_id
                self._progress.setdefault(media_id, 0)
                if target.status == "解密中":
                    self._progress[media_id] = 100
                    self._set_progress_value(100)
            self._update_row(target)
            self._persist_status(target)
            self._refresh_stats()
            self._refresh_detail()
            self._log(f"{_display_name(target)} -> {target.status}")

        elif kind == "progress":
            try:
                pct = max(0, min(100, int(payload)))
            except (TypeError, ValueError):
                pct = 0
            self._progress[media_id] = pct
            if self._current_mid is None:
                self._current_mid = media_id
            self._set_progress_value(pct)
            self._update_row_status(target)

        elif kind == "done":
            target.status = "已完成"
            target.error = ""
            target.error_kind = ""
            target._error_hint = ""
            if item.path:
                target.path = item.path
            if item.size:
                target.size = item.size
            self._progress.pop(media_id, None)
            if self._current_mid == media_id:
                self._current_mid = None
            self._set_progress_value(0)
            self._update_row(target)
            self._persist_status(target, path=target.path, size=target.size,
                                 error="", error_kind="")
            self._refresh_stats()
            self._refresh_detail()
            name = Path(target.path).name if target.path else "?"
            self._log(f"下载完成: {name} ({payload})")

        elif kind == "error":
            err_kind, message, hint, label = _error_payload_parts(payload)
            target.status = "失败"
            target.error = message
            target.error_kind = err_kind
            target._error_hint = hint          # 只在内存里用于详情提示
            self._progress.pop(media_id, None)
            if self._current_mid == media_id:
                self._current_mid = None
            self._set_progress_value(0)
            self._update_row(target)
            self._persist_status(target, error=target.error,
                                 error_kind=target.error_kind)
            self._refresh_stats()
            self._refresh_detail()
            detail = f"（{label}）{message}" if label else message
            self._log(f"下载失败: {_display_name(target)} | {detail}")

        else:
            self._log(f"下载事件[{kind}]: {payload}")

    def _set_progress_value(self, value: int) -> None:
        try:
            self.progress.configure(value=max(0, min(100, int(value))))
        except (tk.TclError, ValueError):
            pass

    def _persist_status(self, item: MediaItem, **extra) -> None:
        if self.store is None:
            return
        try:
            self.store.update(item.media_id, status=item.status, **extra)
        except Exception as exc:  # noqa: BLE001
            self._log(f"更新索引状态失败: {type(exc).__name__}: {exc}")

    def _ensure_downloader(self) -> Downloader | None:
        out_dir = self._resolve_out_dir(create=True, notify=False)
        if out_dir is None:
            return None

        if self.downloader is not None:
            try:
                same = Path(self.downloader.out_dir).resolve() == out_dir.resolve()
            except OSError:
                same = False
            if same:
                try:
                    self.downloader.set_workers(self._read_workers())
                except Exception:  # noqa: BLE001
                    pass
                # 文件名模板由 tasks._unique_path 读取：复用下载器时也要同步
                self._apply_downloader_options(self.downloader)
                return self.downloader
            self._log("输出目录已变化，重建下载队列（排队中的任务需重新提交）")
            try:
                self.downloader.stop()
            except Exception:  # noqa: BLE001
                pass
            self.downloader = None

        try:
            workers = self._read_workers()
            downloader = Downloader(out_dir, workers=workers,
                                    on_event=self._on_download_event)
            # 失败重试时用最新扫描到的地址；文件名模板供 _unique_path 使用
            downloader.url_resolver = self._resolve_fresh_url
            self._apply_downloader_options(downloader)
            downloader.start()
        except Exception as exc:  # noqa: BLE001
            self._log(f"创建下载器失败: {type(exc).__name__}: {exc}")
            return None
        self.downloader = downloader
        self._workers_current = workers
        self._log(f"下载器就绪: {out_dir}（并发 {workers}）")
        return downloader

    def _resolve_fresh_url(self, media_id: str) -> tuple[str, str] | None:
        """返回最近一次扫描看到的地址与密钥（用于失败重试）"""
        latest = getattr(self, "_latest_media", {}).get(media_id)
        if latest is None or not latest.url:
            return None
        return latest.url, latest.decode_key

    def _submit_one(self, item: MediaItem, auto: bool = False) -> bool:
        if not item.url:
            self._log(f"跳过（没有下载地址）: {_display_name(item)}")
            return False
        # 地址可能已经刷新过（同一作品重播会换 token），提交前用最新的
        fresh = self._latest_media.get(item.media_id)
        if fresh is not None and fresh.url and fresh.url != item.url:
            item.url = fresh.url
            if fresh.decode_key:
                item.decode_key = fresh.decode_key
        item.error = ""
        item.error_kind = ""
        item._error_hint = ""
        downloader = self._ensure_downloader()
        if downloader is None:
            return False
        if downloader.submit(item):
            item.status = "排队中"
            self._progress.pop(item.media_id, None)
            self._update_row(item)
            self._persist_status(item, error="", error_kind="")
            self._refresh_stats()
            self._refresh_detail()
            prefix = "自动下载" if auto else "已加入下载队列"
            self._log(f"{prefix}: {_display_name(item)}")
            return True
        self._log(f"已在下载队列中: {_display_name(item)}")
        return False

    def _submit_many(self, media_ids: list[str]) -> None:
        if not media_ids:
            return
        if self._ensure_downloader() is None:
            return
        submitted = 0
        skipped_done = 0
        skipped_other = 0
        for media_id in media_ids:
            item = self.items.get(media_id)
            if item is None:
                continue
            if item.status == "已完成" and item.path and Path(item.path).is_file():
                skipped_done += 1
                continue
            if self._submit_one(item):
                submitted += 1
            else:
                skipped_other += 1
        message = f"已提交 {submitted} 个下载任务"
        if skipped_done:
            message += f"，跳过已完成 {skipped_done} 个"
        if skipped_other:
            message += f"，跳过 {skipped_other} 个"
        self._log(message)

    def _download_selected(self) -> None:
        ids = self._selected_media_ids()
        if not ids:
            self._log("未选中任何作品，请先在列表中选中（Ctrl/Shift 可多选）")
            return
        self._submit_many(ids)

    def _download_all(self) -> None:
        ids = list(self.items.keys())
        if not ids:
            self._log("列表为空，暂无可下载的作品")
            return
        self._log(f"全部下载：共 {len(ids)} 条作品")
        self._submit_many(ids)

    def _retry_failed(self) -> None:
        """把所有失败的作品重新入队（复用 _submit_many）。"""
        failed = [media_id for media_id, item in self.items.items()
                  if (item.status or "") == "失败"]
        if not failed:
            self._log("没有失败的作品，无需重试")
            return
        failed.sort(key=lambda mid: float(getattr(self.items[mid],
                                                  "discovered", 0) or 0.0),
                    reverse=True)
        self._log(f"重试失败项：共 {len(failed)} 条失败作品重新加入下载队列")
        self._submit_many(failed)

    # ------------------------------------------------------------ 详情操作

    def _open_out_dir(self) -> None:
        path = self._resolve_out_dir(create=True, notify=True)
        if path is None:
            return
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
            self._log(f"已打开目录: {path}")
        except (OSError, AttributeError) as exc:
            self._log(f"打开目录失败: {exc}")

    def _open_item_folder(self) -> None:
        items = self._selected_items()
        if not items:
            self._log("未选中作品，改为打开输出目录")
            self._open_out_dir()
            return
        item = items[0]
        path = (item.path or "").strip()
        if path:
            target = Path(path)
            if target.is_file():
                try:
                    os.startfile(str(target.parent))  # type: ignore[attr-defined]
                    self._log(f"已打开所在文件夹: {target.parent}")
                    return
                except (OSError, AttributeError) as exc:
                    self._log(f"打开文件夹失败: {exc}")
                    return
            self._log("文件不存在（可能被移动或删除），改为打开输出目录")
        else:
            self._log("该作品尚未下载，改为打开输出目录")
        self._open_out_dir()

    def _copy_selected_url(self) -> None:
        items = self._selected_items()
        if not items:
            self._log("未选中任何作品，没有可复制的链接")
            return
        url = (items[0].url or "").strip()
        if not url:
            self._log("该作品没有可用的下载地址（请重新播放后再试）")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self._log(f"已复制链接: {_shorten_path(url, 80)}")
        except tk.TclError as exc:
            self._log(f"复制失败: {exc}")

    def _refresh_link_selected(self) -> None:
        items = self._selected_items()
        if not items:
            self._log("未选中任何作品")
            return
        item = items[0]
        self._log(f"重新获取地址：请在微信里重新播放《{_one_line(item.title, 30) or '无标题'}》")
        try:
            messagebox.showinfo(
                "重新获取地址",
                "请回到微信，重新播放该作品。\n\n"
                "程序会在下一次扫描时自动捕获新的下载地址。",
                parent=self.root)
        except tk.TclError:
            pass
        self._request_scan_now()

    def _clear_list(self) -> None:
        """清空列表：可选是否把这些作品加入忽略名单（避免扫描又加回来）"""
        total = len(self.items)
        if total == 0:
            self._log("列表已经是空的")
            return
        try:
            answer = messagebox.askyesnocancel(
                "清空列表",
                f"当前列表有 {total} 条作品，确定清空吗？\n\n"
                "「是」= 清空并忽略：这些作品以后不会再被扫描加回列表\n"
                "「否」= 只清空显示：下次扫描可能重新出现\n\n"
                "只清理索引，已下载的 mp4 文件不会被删除。",
                parent=self.root)
        except tk.TclError:
            answer = None
        if answer is None:
            return
        ids = list(self.items.keys())
        self.items.clear()
        self._progress.clear()
        self._current_mid = None
        if self.store is not None:
            try:
                self.store.clear_items()
                if answer:
                    self.store.ignore_many(ids)
                    self._ignored.update(ids)
            except Exception as exc:  # noqa: BLE001
                self._log(f"清空索引失败: {type(exc).__name__}: {exc}")
        self._refresh_view()
        self._refresh_stats()
        self._refresh_detail()
        self._log(f"已清空列表 {len(ids)} 条"
                  + ("，并加入忽略名单" if answer else "（仅清空显示）"))

    def _import_baseline(self) -> None:
        """放宽时间窗口，把内存里更早的内容也导入列表"""
        self._recent_window = 24 * 3600.0
        self._log("已放宽到最近 24 小时，正在重新扫描导入…")
        self._request_scan_now()

    def _restore_ignored(self) -> None:
        if self.store is None:
            return
        try:
            count = self.store.unignore_all()
        except Exception as exc:  # noqa: BLE001
            self._log(f"恢复忽略失败: {type(exc).__name__}: {exc}")
            return
        self._ignored = set()
        self._log(f"已恢复 {count} 条忽略记录，下次扫描会重新加入")
        self._request_scan_now()

    def _delete_selected(self) -> None:
        ids = self._selected_media_ids()
        if not ids:
            self._log("未选中任何作品，请先选中要删除的记录")
            return
        try:
            confirmed = messagebox.askyesno(
                "删除确认",
                f"确定从列表中移除 {len(ids)} 条记录吗？\n\n"
                "只删除索引记录，已经下载到磁盘的 mp4 文件不会被删除。\n"
                "移除后这些作品不会再被扫描重新加回列表（右键菜单可恢复）。",
                parent=self.root)
        except tk.TclError:
            confirmed = False
        if not confirmed:
            return
        for media_id in ids:
            self.items.pop(media_id, None)
            self._progress.pop(media_id, None)
            if self._current_mid == media_id:
                self._current_mid = None
            if self.store is not None:
                try:
                    self.store.delete(media_id)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"删除索引失败: {type(exc).__name__}: {exc}")
        if self.store is not None:
            try:
                self.store.ignore_many(ids)
                self._ignored.update(ids)
            except Exception as exc:  # noqa: BLE001
                self._log(f"写入忽略名单失败: {type(exc).__name__}: {exc}")
        self._refresh_view()
        self._refresh_stats()
        self._refresh_detail()
        self._log(f"已移除 {len(ids)} 条记录（磁盘文件保留）")

    def _on_tree_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        item = self.items.get(iid)
        if item is None:
            return
        path = (item.path or "").strip()
        if path and Path(path).is_file():
            try:
                os.startfile(path)  # type: ignore[attr-defined]
                self._log(f"已打开: {path}")
            except (OSError, AttributeError) as exc:
                self._log(f"打开文件失败: {exc}")
        else:
            self._log(f"文件未就绪: {_display_name(item)}（尚未下载）")

    def _on_right_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        try:
            if iid not in self.tree.selection():
                self.tree.selection_set(iid)
                self.tree.focus(iid)
        except tk.TclError:
            pass
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        except tk.TclError:
            pass
        finally:
            try:
                self.menu.grab_release()
            except tk.TclError:
                pass

    # ------------------------------------------------------------ 快捷键

    def _shortcut_target_ok(self) -> bool:
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return True
        if widget is None:
            return True
        try:
            return widget.winfo_class() not in _TEXT_INPUT_CLASSES
        except tk.TclError:
            return True

    def _on_ctrl_a(self, _event=None):
        if not self._shortcut_target_ok():
            return None
        ids = list(self._view_ids)
        if ids:
            try:
                self.tree.selection_set(ids)
                self.tree.focus(ids[0])
            except tk.TclError:
                pass
        return "break"

    def _on_delete_key(self, _event=None):
        if not self._shortcut_target_ok():
            return None
        self._delete_selected()
        return "break"

    def _on_enter_key(self, _event=None):
        if not self._shortcut_target_ok():
            return None
        self._download_selected()
        return "break"

    def _on_f5(self, _event=None):
        self._request_scan_now()
        return "break"

    def _on_ctrl_f(self, _event=None):
        try:
            self.ent_search.focus_set()
            self.ent_search.select_range(0, "end")
        except tk.TclError:
            pass
        return "break"

    # ------------------------------------------------------------ 诊断

    def _store_stats_snapshot(self) -> dict:
        if self.store is not None:
            try:
                return dict(self.store.stats())
            except Exception:  # noqa: BLE001
                pass
        stats: dict = {}
        for item in self.items.values():
            key = item.status or "待下载"
            stats[key] = stats.get(key, 0) + 1
        return stats

    def _show_diagnostics(self) -> None:
        if self._diag_pending:
            self._log("诊断信息正在收集中，请稍候...")
            return
        self._diag_pending = True
        cover_ok = covers.available()
        # 所有对界面 / 数据库的读取都在主线程完成，后台线程只做进程/系统探测
        snapshot = {
            "listening": self._listening,
            "last_scan": dict(self.last_scan),
            "pending": self.downloader.pending() if self.downloader is not None else 0,
            "out_dir": str(self._out_dir_path()),
            "items": len(self.items),
            "view": len(self._view_ids),
            "stats": self._store_stats_snapshot(),
            "workers": self._read_workers(),
            "interval": self._read_interval(),
            "db_path": str(self._db_path),
            "theme": self._theme_mode,
            "cover_ok": cover_ok,
            "cover_reason": "" if cover_ok else covers.unavailable_reason(),
            "cover_cached": len(self._cover_photos),
            "cache_titles": bool(self._cache_titles),
            "meta_cache": str(self._meta_cache_path()),
            "rules": self._rules_snapshot(),   # v2.9.1：规则来源/版本（只读快照）
        }
        self._log("正在收集诊断信息（后台线程，含一次扫描探测）...")
        threading.Thread(target=self._diag_worker, args=(snapshot,),
                         name="wechat-diag", daemon=True).start()

    def _diag_worker(self, snapshot: dict) -> None:
        """后台线程：收集诊断信息，结果只放队列。"""
        payload: dict = {}
        try:
            from . import diagnostics as diag
            payload = diag.collect()
            payload["scan"] = diag.scan_probe()
            text = diag.format_report(payload)
        except Exception as exc:  # noqa: BLE001 - 诊断模块坏掉也要有报告
            try:
                text = _fallback_diag_text(snapshot)
            except Exception:  # noqa: BLE001
                text = ""
            text += f"\n\n[诊断模块异常] {type(exc).__name__}: {exc}"
            text = text.strip()
        # v2.8：标题覆盖率。新版 diagnostics 已内置；老版本/异常时在这里兜底，
        # coverage 取自 scan_probe() 返回值（getattr 兜底），没有就用本地索引规模。
        try:
            if "标题覆盖率" not in text:
                scan = payload.get("scan") if isinstance(payload, dict) else None
                coverage = _coverage_from_scan(scan)
                index_cov = None
                try:
                    from .metaindex import GLOBAL as meta
                    index_cov = meta.coverage()
                except Exception:  # noqa: BLE001
                    index_cov = None
                extra_lines = _coverage_report_lines(coverage, index_cov)
                if extra_lines:
                    text = (text + "\n" + "\n".join(extra_lines)).strip()
        except Exception:  # noqa: BLE001 - 覆盖率展示失败不能影响诊断报告
            pass
        try:
            text = (text + "\n\n" + _runtime_diag_text(snapshot)).strip()
        except Exception:  # noqa: BLE001
            pass
        # v2.9.1：规则热更新段（来源 / 生效文件 / 远程版本 / 最近检查；只读本地状态）
        try:
            rules_text = _rules_diag_text(DATA_DIR)
            if rules_text:
                text = (text + "\n\n" + rules_text).strip()
        except Exception:  # noqa: BLE001 - 规则段失败不能拖垮整份诊断
            pass
        self.events.put(("diag", text))

    def _on_diag_ready(self, text: str) -> None:
        self._diag_pending = False
        self._log("诊断信息已生成")
        self._show_text_window("系统诊断", text)

    def _copy_to_clipboard(self, text: str, note: str = "已复制到剪贴板") -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._log(note)
        except tk.TclError as exc:
            self._log(f"复制失败: {exc}")

    def _show_text_window(self, title: str, text: str) -> None:
        p = self.palette
        window = tk.Toplevel(self.root)
        window.title(title)
        window.geometry("920x660")
        window.minsize(640, 420)
        window.transient(self.root)
        window.configure(bg=p["bg"])
        window.rowconfigure(1, weight=1)
        window.columnconfigure(0, weight=1)

        head = ttk.Frame(window, padding=(14, 12, 14, 4))
        head.grid(row=0, column=0, sticky="ew")
        ttk.Label(head, text="诊断报告（等宽字体，可全选复制）",
                  style="Section.TLabel").pack(side="left")

        frame = ttk.Frame(window, padding=(14, 4, 14, 8))
        frame.grid(row=1, column=0, sticky="nsew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        txt = tk.Text(frame, wrap="word", font=("Consolas", 9),
                      bg=p["panel"], fg=p["fg"],
                      insertbackground=p["fg"],
                      selectbackground=p["sel_bg"],
                      selectforeground=p["sel_fg"],
                      relief="flat", bd=0, highlightthickness=1,
                      highlightbackground=p["border"])
        txt.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
        sb.grid(row=0, column=1, sticky="ns")
        txt.configure(yscrollcommand=sb.set)
        txt.insert("1.0", text)
        txt.configure(state="disabled")

        buttons = ttk.Frame(window, padding=(14, 0, 14, 12))
        buttons.grid(row=2, column=0, sticky="ew")
        ttk.Button(buttons, text="复制到剪贴板",
                   command=lambda: self._copy_to_clipboard(text)).pack(side="left")
        ttk.Button(buttons, text="关闭", command=window.destroy).pack(side="right")
        window.bind("<Escape>", lambda _e: window.destroy())
        try:
            window.grab_set()
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 异常与退出

    def _on_callback_error(self, exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            self._log("界面回调异常:\n" + text)
        except Exception:  # noqa: BLE001
            pass
        try:
            if sys.stderr is not None:
                sys.stderr.write(text)
        except Exception:  # noqa: BLE001
            pass

    def _cancel_after(self) -> None:
        """退出前取消所有挂起的 after 回调，避免解释器销毁后残留定时器。"""
        for attr in ("_pump_after_id", "_sash_after_id", "_autostart_after_id",
                     "_update_auto_after_id"):
            callback_id = getattr(self, attr, None)
            setattr(self, attr, None)
            if not callback_id:
                continue
            try:
                self.root.after_cancel(callback_id)
            except (tk.TclError, ValueError):
                pass

    def _on_close(self) -> None:
        if self._closing:
            return
        # v2.10.0 W3：配置了「最小化到托盘」且窗口可见时，隐藏窗口并保持监听线程，
        # 由托盘菜单「退出」/更新安装（_force_quit=True）才真正退出。
        if not self._force_quit and self._close_to_tray and self._window_visible():
            tray = self._tray
            if tray is None or not tray.is_alive():
                self._init_tray()
                tray = self._tray
            if tray is not None and tray.is_alive():
                try:
                    self.root.withdraw()
                except tk.TclError:
                    pass
                self._log("窗口已最小化到托盘，监听继续在后台运行"
                          "（双击托盘图标恢复，右键菜单可停止监听/退出）")
                if not self._tray_tip_shown:
                    self._tray_tip_shown = True
                    try:
                        tray.notify("视频号采集器仍在运行",
                                    "窗口已最小化到托盘。双击图标恢复窗口，"
                                    "右键菜单可停止监听或退出。")
                    except Exception:  # noqa: BLE001 - 气泡失败不影响使用
                        pass
                return
            self._log("系统托盘不可用，按「直接退出」处理")
        self._closing = True
        self._stop_tray()
        self._cancel_after()
        self._teardown_hotkey()
        try:
            self._log("正在退出...")
        except Exception:  # noqa: BLE001
            pass
        self._listening = False
        if self._scan_stop is not None:
            self._scan_stop.set()
        scan_thread = self._scan_thread
        if scan_thread is not None and scan_thread.is_alive():
            scan_thread.join(timeout=0.2)   # 扫描最多 2 秒；daemon 线程随进程退出
        if self.downloader is not None:
            try:
                self.downloader.stop()
            except Exception:  # noqa: BLE001
                pass
            self.downloader = None
        self._close_settings()
        self._save_config(quiet=True)
        # v2.8：标题缓存退出落盘（cache_titles 关闭时已解绑，不会写盘）
        try:
            from .scanner import save_meta_cache as _save_meta_cache
            _save_meta_cache()
        except Exception:  # noqa: BLE001 - 缓存写盘失败不影响退出
            pass
        if self.store is not None:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                pass
            self.store = None
        try:
            from . import applog
            shutdown = getattr(applog, "shutdown_logging", None)
            if callable(shutdown):
                shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# ---------------------------------------------------------------- 入口

def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in args:
        print("自检请运行: python app.py --selftest")
        return 0
    if "--help" in args or "-h" in args:
        print("用法: python app.py             # 打开图形界面")
        print("      python app.py --selftest  # 无窗口自检")
        print("      python app.py --help      # 显示本帮助")
        return 0

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"无法创建窗口（当前环境没有可用的图形界面）: {exc}")
        return 1

    try:
        app = VideoApp(root)
    except Exception:  # noqa: BLE001 - 构造失败要打印原因并清理
        traceback.print_exc()
        try:
            root.destroy()
        except tk.TclError:
            pass
        return 1

    # v2.10.0：确保托盘已就绪（构造时已尝试；这里兜底，失败自动回退「直接退出」）
    try:
        app._maybe_init_tray()
    except Exception:  # noqa: BLE001 - 托盘失败绝不影响启动
        pass

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app._on_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
