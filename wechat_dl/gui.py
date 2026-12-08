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
from .scanner import MediaItem, refresh_meta, scan_once
from .store import Store
from .tasks import Downloader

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
    "config_version": 2,            # 配置版本：v2 起默认不自动监听
    "window_geometry": "",          # 例如 1180x720+100+80
    "sash": 0,                      # 左右分栏位置（像素）
}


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


def _display_name(item: MediaItem) -> str:
    author = (item.author or "").strip()
    title = (item.title or "").strip() or "无标题"
    return f"{author} / {title}" if author else title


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
    return status == key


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
    return "\n".join(lines)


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
        self._settings_win: tk.Toplevel | None = None
        self._detail_ids: list[str] = []
        self._closing = False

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
        self._build_ui()
        self._open_store()
        self._load_history()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.report_callback_exception = self._on_callback_error

        for note in self._startup_notes:
            self._log(note)
        self._log(f"程序已启动（主题: {theme.mode_label(self._theme_mode)}）")
        self._log("操作顺序：点「开始监听」-> 在微信里播放视频号视频 -> "
                  "作品自动出现在左侧列表")

        self._refresh_stats()
        self._refresh_view()
        self._refresh_detail()
        self._set_listening_ui()
        self._pump()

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

        self.var_search = tk.StringVar()
        self.var_filter = tk.StringVar(value=FILTER_CHOICES[0])
        self.var_state = tk.StringVar(value="已停止")
        self.var_scan = tk.StringVar(value="尚未扫描")
        self.var_stats = tk.StringVar(value="完成 0 · 待下 0 · 失败 0 · 共 0")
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
        ttk.Button(row1, text="删除选中", width=10, style="Danger.TButton",
                   command=self._delete_selected).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="清空列表", width=10, style="Danger.TButton",
                   command=self._clear_list).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="打开输出目录", width=12,
                   command=self._open_out_dir).pack(side="left", padx=(0, 6))
        ttk.Label(row1, text="只读内存，不修改微信",
                  style="Sub.TLabel").pack(side="right")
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
        self.menu.add_command(label="打开所在文件夹", command=self._open_item_folder)
        self.menu.add_command(label="复制链接", command=self._copy_selected_url)
        self.menu.add_command(label="重新获取地址（提示重播）",
                              command=self._refresh_link_selected)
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

        ttk.Checkbutton(frame, text="发现新作品后自动下载",
                        variable=self.var_auto,
                        command=self._on_auto_changed).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(16, 2))
        row += 1
        ttk.Checkbutton(frame, text="启动时自动开始监听",
                        variable=self.var_autostart).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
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
        self._save_config(quiet=True)
        self._log(f"设置已保存：并发 {self._read_workers()}，"
                  f"扫描间隔 {self._read_interval()} 秒，"
                  f"自动下载 {'开' if self._auto_download_enabled() else '关'}，"
                  f"自动监听 {'开' if self._autostart_enabled() else '关'}")
        self._close_settings()

    def _close_settings(self) -> None:
        win = self._settings_win
        self._settings_win = None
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
        # 每次启动只保留已下载完成的记录，未完成的（地址早过期了）全部清掉，
        # 避免列表一打开就是上次遗留的一堆东西
        try:
            purged = self.store.purge_unfinished()
            if purged:
                self._log(f"已清理上次遗留的 {purged} 条未完成记录")
        except Exception:  # noqa: BLE001
            pass
        try:
            rows = self.store.all()
        except Exception as exc:  # noqa: BLE001
            self._log(f"读取历史记录失败: {type(exc).__name__}: {exc}")
            return
        for item in rows:
            if item.media_id in self._ignored:
                continue
            if item.status in TRANSIENT_STATUSES:
                item.status = "待下载"
                try:
                    self.store.update(item.media_id, status="待下载")
                except Exception:  # noqa: BLE001
                    pass
            self.items[item.media_id] = item
        if rows:
            self._log(f"已加载历史记录 {len(rows)} 条")
        else:
            self._log("暂无历史记录，等待扫描发现新作品")

    def _status_column(self, item: MediaItem) -> str:
        status = item.status or "待下载"
        if status == "下载中":
            pct = self._progress.get(item.media_id)
            if pct is not None:
                return f"下载中 {pct}%"
        return status

    def _row_values(self, item: MediaItem) -> tuple:
        title = _one_line(item.title, 46) or "无标题"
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

    def _refresh_detail(self) -> None:
        if not hasattr(self, "cover_canvas"):
            return
        ids = self._selected_media_ids()
        self._detail_ids = ids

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

        title = (item.title or "").strip() or "无标题"
        author = (item.author or "").strip() or "未知作者"
        self.var_detail_title.set(title)
        self.var_detail_meta.set(
            f"作者：{_one_line(author, 24)} · 时长：{_fmt_duration(item.duration)}"
            f" · 大小：{_fmt_size(item.size)}")
        path = (item.path or "").strip()
        if path:
            self.var_detail_path.set("路径：" + _shorten_path(path, 76))
            self._set_path_style(True)
        elif getattr(item, "error", ""):
            self.var_detail_path.set("上次失败：" + _one_line(item.error, 90))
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
        """写日志面板（只读 Text：写入时临时开启 state，写完恢复 disabled）。"""
        if not hasattr(self, "txt_log"):
            return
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
        elif kind == "log":
            self._log(str(message[1]))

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
        if self._current_mid and self._current_mid in self.items:
            item = self.items[self._current_mid]
            pct = self._progress.get(self._current_mid, 0)
            current_text = f"当前：{_one_line(item.title or '无标题', 24)} {pct}%"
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

        if not self._current_mid and not pending:
            try:
                if float(self.progress.cget("value") or 0) != 0.0:
                    self.progress.configure(value=0)
            except (tk.TclError, ValueError, TypeError):
                pass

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

    def _on_scan_result(self, items: list[MediaItem], elapsed: float,
                        generation: int) -> None:
        self._oneshot_pending = False
        if generation != self._scan_gen:
            return  # 旧扫描线程迟到的结果，丢弃
        self.last_scan = {"elapsed": elapsed, "count": len(items),
                          "time": time.time(), "error": ""}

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
            if item.title and (not existing.title
                               or (existing.title.startswith("视频号作品 ")
                                   and not item.title.startswith("视频号作品 "))):
                existing.title = item.title
                updates["title"] = item.title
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
                                 error="")
            self._refresh_stats()
            self._refresh_detail()
            name = Path(target.path).name if target.path else "?"
            self._log(f"下载完成: {name} ({payload})")

        elif kind == "error":
            target.status = "失败"
            target.error = str(payload or "")
            self._progress.pop(media_id, None)
            if self._current_mid == media_id:
                self._current_mid = None
            self._set_progress_value(0)
            self._update_row(target)
            self._persist_status(target, error=target.error)
            self._refresh_stats()
            self._refresh_detail()
            self._log(f"下载失败: {_display_name(target)} | {payload}")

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
            # 失败重试时用最新扫描到的地址
            downloader.url_resolver = self._resolve_fresh_url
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
        downloader = self._ensure_downloader()
        if downloader is None:
            return False
        if downloader.submit(item):
            item.status = "排队中"
            self._progress.pop(item.media_id, None)
            self._update_row(item)
            self._persist_status(item)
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
        }
        self._log("正在收集诊断信息（后台线程，含一次扫描探测）...")
        threading.Thread(target=self._diag_worker, args=(snapshot,),
                         name="wechat-diag", daemon=True).start()

    def _diag_worker(self, snapshot: dict) -> None:
        """后台线程：收集诊断信息，结果只放队列。"""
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
        try:
            text = (text + "\n\n" + _runtime_diag_text(snapshot)).strip()
        except Exception:  # noqa: BLE001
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
        for attr in ("_pump_after_id", "_sash_after_id", "_autostart_after_id"):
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
        self._closing = True
        self._cancel_after()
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
        if self.store is not None:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                pass
            self.store = None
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

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app._on_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
