#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
运行路径适配：源码模式 vs PyInstaller 冻结模式

- 源码模式：项目根 = wechat_dl 的上一级，数据放 <项目根>/data
- 冻结模式（onedir / onefile）：可执行文件所在目录为根，
  数据放 <exe 所在目录>/data（绿色版可随目录整体搬走）

对外接口：
    is_frozen() -> bool
    app_root() -> Path
    data_dir() -> Path
    default_out_dir() -> Path
    ensure_dirs() -> tuple[Path, Path]
"""
from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """程序根目录：源码模式是项目根，冻结模式是 exe 所在目录"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    return app_root() / "data"


def default_out_dir() -> Path:
    return app_root() / "downloads"


def ensure_dirs() -> tuple[Path, Path]:
    d, o = data_dir(), default_out_dir()
    for p in (d, o):
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d, o
