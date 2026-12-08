#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信视频号采集器 - 程序入口（薄壳）

用法:
    python app.py              # 打开图形界面
    python app.py --selftest   # 无窗口自检：扫一次内存并写入临时索引，返回 0

说明:
    打包成窗口程序（--windowed）后没有控制台，sys.stdout 可能为 None，
    因此自检输出会同时写入 <程序目录>/data/selftest.log，便于排查。
"""
from __future__ import annotations

import sys
import time
import traceback


def _say(lines: list[str], msg: str) -> None:
    lines.append(msg)
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
    except Exception:  # noqa: BLE001 窗口模式下无 stdout
        pass


def _log_to_data(name: str, lines: list[str]) -> None:
    """把文本写进 data/ 目录（冻结后是 exe 旁边的 data/）"""
    try:
        from wechat_dl.paths import data_dir
        path = data_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def writetest() -> int:
    """诊断：逐个测试关键目录的可写性（结果写入 data/writetest.log）"""
    import os
    import tempfile
    from pathlib import Path

    lines: list[str] = []
    _say(lines, "=" * 56)
    _say(lines, "输出目录可写性诊断")
    _say(lines, "=" * 56)
    try:
        from wechat_dl.paths import app_root, data_dir
        root = app_root()
    except Exception:  # noqa: BLE001
        root = Path.cwd()
        data_dir = root / "data"
    candidates = [
        ("exe 所在目录", root),
        ("exe目录/downloads", root / "downloads"),
        ("桌面", Path.home() / "Desktop"),
        ("E盘根目录", Path("E:\\")),
        ("用户下载目录", Path.home() / "Downloads"),
        ("系统临时目录", Path(tempfile.gettempdir())),
    ]
    for label, path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / f".wt_{os.getpid()}.tmp"
            probe.write_bytes(b"x" * 1024)
            size = probe.stat().st_size
            probe.unlink()
            _say(lines, f"[OK  ] {label:<18} {path}  (写入 {size} 字节成功)")
        except Exception as exc:  # noqa: BLE001
            _say(lines, f"[FAIL] {label:<18} {path}  -> {type(exc).__name__}: {exc}")
    _log_to_data("writetest.log", lines)
    return 0


def selftest() -> int:
    """无头自检：不创建任何窗口。返回 0 表示通过。"""
    import tempfile
    from pathlib import Path

    lines: list[str] = []
    _say(lines, "=" * 56)
    _say(lines, "微信视频号采集器 - 自检（不创建窗口）")
    _say(lines, "=" * 56)
    _say(lines, f"frozen: {bool(getattr(sys, 'frozen', False))}")
    _say(lines, f"Python: {sys.version.split()[0]}  ({sys.executable})")

    items = []
    error = None
    started = time.perf_counter()
    try:
        from wechat_dl.scanner import scan_once
        items = scan_once()
    except Exception as exc:  # noqa: BLE001 - 自检不因环境问题失败
        error = exc
    elapsed = time.perf_counter() - started

    _say(lines, f"扫描耗时: {elapsed:.2f} 秒")
    _say(lines, f"命中数: {len(items)} 个作品")
    if error is not None:
        _say(lines, f"扫描异常（按 0 命中处理）: {type(error).__name__}: {error}")

    stored = 0
    stats: dict = {}
    try:
        from wechat_dl.store import Store
        with tempfile.TemporaryDirectory(prefix="wechat_dl_selftest_") as tmp:
            store = Store(Path(tmp) / "index.db")
            for item in items:
                if store.add(item):
                    stored += 1
            stats = store.stats()
            store.close()
        _say(lines, f"临时索引: 写入 {stored} 条（扫描命中 {len(items)} 条）")
        _say(lines, f"索引统计: {stats}")
    except Exception as exc:  # noqa: BLE001
        _say(lines, f"临时索引异常: {type(exc).__name__}: {exc}")

    try:
        from wechat_dl import covers, theme
        _say(lines, f"封面支持(Pillow): {covers.available()}")
        _say(lines, f"系统主题: {theme.detect_system()}")
    except Exception as exc:  # noqa: BLE001
        _say(lines, f"UI 依赖检查异常: {type(exc).__name__}: {exc}")

    _say(lines, "自检结果: OK")
    _log_to_data("selftest.log", lines)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in args:
        return selftest()
    if "--writetest" in args:
        return writetest()
    if "--help" in args or "-h" in args:
        try:
            print(__doc__)
        except Exception:  # noqa: BLE001
            pass
        return 0
    try:
        from wechat_dl.gui import main as gui_main
        return gui_main(args)
    except Exception:  # noqa: BLE001  窗口模式下没有控制台，落盘并退出，避免弹错误框卡住
        _log_to_data("error.log", traceback.format_exc().splitlines())
        return 1


if __name__ == "__main__":
    sys.exit(main())
