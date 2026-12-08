#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
主题与配色：浅色 / 深色 / 跟随系统

对外接口（GUI 使用）：
    resolve(mode) -> "light" | "dark"      # system 时读注册表
    palette(name) -> dict                  # 取配色表
    apply(root, style, mode) -> dict       # 应用主题，返回配色表
    cycle(mode) -> str                     # system -> light -> dark -> system
    mode_label(mode) -> str                # 给按钮显示的中文
    font(size=10, bold=False) -> tuple
    detect_system() -> "light" | "dark"
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

MODES = ("system", "light", "dark")
FONT_FAMILY = "Microsoft YaHei UI"

PALETTES: dict[str, dict] = {
    "light": {
        "name": "light",
        "bg": "#f3f4f6",
        "panel": "#ffffff",
        "card": "#f7f8fa",
        "fg": "#1f2328",
        "sub": "#6b7280",
        "border": "#dfe3e8",
        "accent": "#1a73e8",
        "accent_hover": "#1668d6",
        "accent_fg": "#ffffff",
        "sel_bg": "#d6e4ff",
        "sel_fg": "#0b2e6b",
        "hover": "#eceff3",
        "stripe": "#fafbfc",
        "ok": "#1a7f37",
        "warn": "#9a6700",
        "err": "#cf222e",
        "info": "#0969da",
        "chip_bg": "#eef1f5",
    },
    "dark": {
        "name": "dark",
        "bg": "#1e1f22",
        "panel": "#26282c",
        "card": "#2d3035",
        "fg": "#e8eaed",
        "sub": "#9aa0a6",
        "border": "#3a3d42",
        "accent": "#4a9eff",
        "accent_hover": "#5eaaff",
        "accent_fg": "#0b1a2b",
        "sel_bg": "#33517a",
        "sel_fg": "#ffffff",
        "hover": "#34373c",
        "stripe": "#2a2c30",
        "ok": "#3fb950",
        "warn": "#d29922",
        "err": "#f85149",
        "info": "#58a6ff",
        "chip_bg": "#33363b",
    },
}


def font(size: int = 10, bold: bool = False) -> tuple:
    return (FONT_FAMILY, size, "bold" if bold else "normal")


def detect_system() -> str:
    """读 Windows 个性化设置判断系统是浅色还是深色"""
    try:
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(value) else "dark"
    except Exception:  # noqa: BLE001  非 Windows / 键不存在
        return "light"


def resolve(mode: str) -> str:
    mode = (mode or "system").strip().lower()
    if mode in ("light", "dark"):
        return mode
    return detect_system()


def palette(name: str) -> dict:
    return dict(PALETTES.get(name) or PALETTES["light"])


def cycle(mode: str) -> str:
    mode = (mode or "system").strip().lower()
    if mode not in MODES:
        mode = "system"
    return MODES[(MODES.index(mode) + 1) % len(MODES)]


def mode_label(mode: str) -> str:
    return {"system": "跟随系统", "light": "浅色", "dark": "深色"}.get(
        (mode or "system").strip().lower(), "跟随系统")


def apply(root, style, mode: str = "system") -> dict:
    """
    把主题应用到 Tk 根窗口与 ttk.Style，返回当前配色表。
    调用方拿到 palette 后可继续用它给 Canvas/Text/Tag 上色。
    """
    name = resolve(mode)
    p = palette(name)

    try:
        root.configure(bg=p["bg"])
    except Exception:  # noqa: BLE001
        pass

    try:
        style.theme_use("clam")   # clam 才允许自定义颜色
    except Exception:  # noqa: BLE001
        pass

    def cfg(widget, **kw):
        try:
            style.configure(widget, **kw)
        except Exception:  # noqa: BLE001
            pass

    def mp(widget, **kw):
        try:
            style.map(widget, **kw)
        except Exception:  # noqa: BLE001
            pass

    cfg(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["panel"],
        font=font(10), bordercolor=p["border"], focuscolor=p["accent"])
    cfg("TFrame", background=p["bg"])
    cfg("Panel.TFrame", background=p["panel"])
    cfg("Card.TFrame", background=p["card"])
    cfg("TLabel", background=p["bg"], foreground=p["fg"], font=font(10))
    cfg("Panel.TLabel", background=p["panel"], foreground=p["fg"])
    cfg("Sub.TLabel", background=p["bg"], foreground=p["sub"], font=font(9))
    cfg("PanelSub.TLabel", background=p["panel"], foreground=p["sub"], font=font(9))
    cfg("Title.TLabel", background=p["panel"], foreground=p["fg"], font=font(13, True))
    cfg("Section.TLabel", background=p["bg"], foreground=p["sub"], font=font(9, True))
    cfg("Chip.TLabel", background=p["chip_bg"], foreground=p["fg"], font=font(9))

    cfg("TButton", background=p["card"], foreground=p["fg"], borderwidth=0,
        focusthickness=0, padding=(12, 6), relief="flat", font=font(10))
    mp("TButton", background=[("active", p["hover"]), ("pressed", p["border"]),
                              ("disabled", p["bg"])],
       foreground=[("disabled", p["sub"])])
    cfg("Accent.TButton", background=p["accent"], foreground=p["accent_fg"],
        font=font(10, True))
    mp("Accent.TButton",
       background=[("disabled", p["card"]), ("pressed", p["accent_hover"]),
                   ("active", p["accent_hover"])],
       foreground=[("disabled", p["sub"]), ("active", p["accent_fg"]),
                   ("pressed", p["accent_fg"])])
    cfg("Danger.TButton", background=p["card"], foreground=p["err"])
    mp("Danger.TButton", background=[("active", p["hover"])],
       foreground=[("disabled", p["sub"])])

    cfg("Treeview", background=p["panel"], fieldbackground=p["panel"],
        foreground=p["fg"], rowheight=32, borderwidth=0, font=font(10))
    cfg("Treeview.Heading", background=p["card"], foreground=p["sub"],
        font=font(9, True), borderwidth=0, relief="flat", padding=(8, 6))
    mp("Treeview", background=[("selected", p["sel_bg"])],
       foreground=[("selected", p["sel_fg"])])
    mp("Treeview.Heading", background=[("active", p["hover"])])

    cfg("TEntry", fieldbackground=p["panel"], foreground=p["fg"],
        insertcolor=p["fg"], bordercolor=p["border"], padding=6,
        selectbackground=p["sel_bg"], selectforeground=p["sel_fg"])
    mp("TEntry", bordercolor=[("focus", p["accent"])],
       fieldbackground=[("readonly", p["panel"]), ("disabled", p["bg"])],
       foreground=[("disabled", p["sub"])])
    cfg("TCombobox", fieldbackground=p["panel"], background=p["panel"],
        foreground=p["fg"], arrowcolor=p["fg"], padding=4,
        bordercolor=p["border"], selectbackground=p["panel"],
        selectforeground=p["fg"])
    mp("TCombobox",
       fieldbackground=[("readonly", p["panel"]), ("disabled", p["bg"])],
       background=[("readonly", p["panel"]), ("active", p["hover"]),
                   ("disabled", p["bg"])],
       foreground=[("readonly", p["fg"]), ("disabled", p["sub"])],
       selectbackground=[("readonly", p["panel"])],
       selectforeground=[("readonly", p["fg"])],
       arrowcolor=[("readonly", p["fg"]), ("disabled", p["sub"])])
    cfg("TSpinbox", fieldbackground=p["panel"], background=p["panel"],
        foreground=p["fg"], arrowcolor=p["fg"], padding=4,
        bordercolor=p["border"], insertcolor=p["fg"])
    mp("TSpinbox",
       fieldbackground=[("readonly", p["panel"]), ("disabled", p["bg"])],
       background=[("readonly", p["panel"]), ("active", p["hover"])],
       foreground=[("disabled", p["sub"])],
       arrowcolor=[("disabled", p["sub"])])
    cfg("TCheckbutton", background=p["bg"], foreground=p["fg"], font=font(10))
    mp("TCheckbutton", background=[("active", p["bg"])],
       foreground=[("active", p["fg"])])
    cfg("TRadiobutton", background=p["bg"], foreground=p["fg"], font=font(10))

    cfg("TProgressbar", background=p["accent"], troughcolor=p["card"],
        borderwidth=0, thickness=6)
    cfg("TSeparator", background=p["border"])
    cfg("TPanedwindow", background=p["bg"])
    cfg("Sash", sashthickness=6, background=p["bg"])
    cfg("Vertical.TScrollbar", background=p["card"], troughcolor=p["bg"],
        bordercolor=p["bg"], arrowcolor=p["sub"], relief="flat", width=10)
    cfg("Horizontal.TScrollbar", background=p["card"], troughcolor=p["bg"],
        bordercolor=p["bg"], arrowcolor=p["sub"], relief="flat", width=10)
    cfg("TNotebook", background=p["bg"], borderwidth=0)
    cfg("TNotebook.Tab", background=p["card"], foreground=p["sub"], padding=(14, 6))

    try:
        root.option_add("*Font", font(10))
        root.option_add("*selectBackground", p["sel_bg"])
        root.option_add("*selectForeground", p["sel_fg"])
    except Exception:  # noqa: BLE001
        pass
    return p
