#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""theme 主题模块单元测试：模式解析、配色表、循环、中文文案、字体、Tk 应用。

不依赖网络与微信；Tk 不可用（无桌面 / 无显示）时相关用例自动 skipTest。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import theme

#: theme.palette() 必须提供的配色键（GUI 各控件依赖）
REQUIRED_KEYS = (
    "bg", "panel", "card", "fg", "sub", "border", "accent", "accent_fg",
    "sel_bg", "sel_fg", "hover", "ok", "warn", "err", "info",
)


def _make_tk():
    """创建隐藏的 Tk root 与 ttk.Style；返回 (root, style, 失败原因)。"""
    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception as exc:  # noqa: BLE001
        return None, None, "Tk 不可用：%s: %s" % (type(exc).__name__, exc)
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        return None, None, "无法创建 Tk root：%s: %s" % (type(exc).__name__, exc)
    root.withdraw()  # 隐藏窗口，不在测试时弹窗
    return root, ttk.Style(root), None


class ResolveTest(unittest.TestCase):
    def test_resolve_light_and_dark_are_identity(self):
        """明确指定 light / dark 时应原样返回，不受系统主题影响。"""
        self.assertEqual(theme.resolve("light"), "light")
        self.assertEqual(theme.resolve("dark"), "dark")

    def test_resolve_system_returns_valid_name(self):
        """system 读系统设置，只要求落回两个合法值之一（不依赖真实注册表内容）。"""
        self.assertIn(theme.resolve("system"), ("light", "dark"))

    def test_resolve_unknown_returns_valid_name_without_raising(self):
        """乱写 / 空值 / None 都不能抛异常，并返回合法主题名。"""
        for bad in ("乱写", "", None, "   "):
            with self.subTest(mode=bad):
                self.assertIn(theme.resolve(bad), ("light", "dark"))

    def test_resolve_is_case_and_space_insensitive(self):
        self.assertEqual(theme.resolve("  Light "), "light")
        self.assertEqual(theme.resolve("DARK"), "dark")


class PaletteTest(unittest.TestCase):
    def test_required_keys_present_in_both_palettes(self):
        for name in ("light", "dark"):
            with self.subTest(name=name):
                p = theme.palette(name)
                self.assertEqual(p["name"], name)
                for key in REQUIRED_KEYS:
                    self.assertIn(key, p, "配色 %s 缺少必需键 %s" % (name, key))
                    self.assertTrue(p[key], "配色 %s.%s 不应为空" % (name, key))

    def test_palette_returns_copy(self):
        """改返回值不能污染全局 PALETTES（GUI 拿到的应是副本）。"""
        original = theme.PALETTES["light"]["bg"]
        p = theme.palette("light")
        self.assertIsNot(p, theme.PALETTES["light"])
        p["bg"] = "#000000"
        p["accent"] = "#000000"
        self.assertEqual(theme.PALETTES["light"]["bg"], original)
        self.assertNotEqual(theme.PALETTES["light"]["accent"], "#000000")
        self.assertEqual(theme.palette("light")["bg"], original)

    def test_palette_unknown_falls_back_to_light(self):
        self.assertEqual(theme.palette("乱写"), theme.palette("light"))
        self.assertEqual(theme.palette(None), theme.palette("light"))


class CycleTest(unittest.TestCase):
    def test_cycle_three_steps_loops_back(self):
        self.assertEqual(theme.cycle("system"), "light")
        self.assertEqual(theme.cycle("light"), "dark")
        self.assertEqual(theme.cycle("dark"), "system")
        # 连按三次回到原点
        mode = "system"
        for _ in range(3):
            mode = theme.cycle(mode)
        self.assertEqual(mode, "system")

    def test_cycle_invalid_starts_from_system(self):
        """非法模式按 system 起点处理，即与 cycle("system") 结果一致。"""
        self.assertEqual(theme.cycle("system"), "light")
        self.assertEqual(theme.cycle("乱写"), theme.cycle("system"))
        self.assertEqual(theme.cycle(""), theme.cycle("system"))
        self.assertEqual(theme.cycle(None), theme.cycle("system"))


class ModeLabelAndFontTest(unittest.TestCase):
    def test_mode_label_chinese(self):
        self.assertEqual(theme.mode_label("system"), "跟随系统")
        self.assertEqual(theme.mode_label("light"), "浅色")
        self.assertEqual(theme.mode_label("dark"), "深色")

    def test_mode_label_invalid_falls_back_to_system(self):
        self.assertEqual(theme.mode_label("乱写"), "跟随系统")
        self.assertEqual(theme.mode_label(None), "跟随系统")

    def test_font_tuple(self):
        self.assertEqual(theme.font(10, True), (theme.FONT_FAMILY, 10, "bold"))
        self.assertEqual(theme.font(10, False), (theme.FONT_FAMILY, 10, "normal"))
        self.assertEqual(theme.font(), (theme.FONT_FAMILY, 10, "normal"))
        self.assertEqual(theme.font(13, True), (theme.FONT_FAMILY, 13, "bold"))


class ApplyTkTest(unittest.TestCase):
    """需要真实 Tk 的用例：创建隐藏 root 调 apply()，验证 clam 主题与配色一致。"""

    def setUp(self):
        self.root, self.style, reason = _make_tk()
        if reason is not None:
            self.skipTest(reason)

    def tearDown(self):
        if getattr(self, "root", None) is not None:
            try:
                self.root.destroy()
            except Exception:  # noqa: BLE001
                pass

    def test_apply_light_and_dark(self):
        for name in ("light", "dark"):
            with self.subTest(name=name):
                p = theme.apply(self.root, self.style, name)
                self.assertEqual(p, theme.palette(name))
                self.assertEqual(p["name"], name)
                self.assertEqual(self.style.theme_use(), "clam",
                                 "apply 后应切换到允许自定义颜色的 clam 主题")

    def test_apply_system_resolves_to_current_palette(self):
        p = theme.apply(self.root, self.style, "system")
        self.assertEqual(p, theme.palette(theme.resolve("system")))
        self.assertEqual(self.style.theme_use(), "clam")


if __name__ == "__main__":
    unittest.main(verbosity=2)
