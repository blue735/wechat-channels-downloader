#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
封面缩略图：下载 视频号封面（JPEG）→ 转 PNG 缓存 → 给界面转 PhotoImage。

设计要点：
  * Pillow 是**可选**依赖。没有 Pillow 时 available() 返回 False，
    fetch_png()/make_photo() 一律返回 None，界面自动退化为无封面模式，功能不受影响。
  * 网络请求强制直连（不读系统代理），带视频号所需的 UA / Referer。
  * 缓存落在 data/covers/<sha1>.png，同一封面只下一次。

对外接口：
    available() -> bool
    default_cache_dir() -> Path
    fetch_png(url, cache_dir=None, size=(320,180), timeout=15) -> Path | None
    make_photo(path, size=None) -> tkinter.PhotoImage | None   # 必须在主线程调用
    clear_cache(cache_dir=None) -> int
"""
from __future__ import annotations

import hashlib
import logging
import time
import urllib.request
from io import BytesIO
from pathlib import Path

logger = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36 NetType/WIFI "
      "MicroMessenger/7.0.20.1781(0x6700143B) WindowsWechat(0x63090a13) "
      "UnifiedPCWindowsWechat(0xf254210b) XWEB/26513 Flue")
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://channels.weixin.qq.com/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MAX_BYTES = 6 * 1024 * 1024

_pil_error: str | None = None


def available() -> bool:
    """Pillow 是否完整可用（必须有 Image，否则视为不可用）"""
    global _pil_error
    try:
        from PIL import Image  # noqa: F401
        import PIL
        return True
    except Exception as e:  # noqa: BLE001
        _pil_error = str(e)
        return False


def unavailable_reason() -> str:
    return _pil_error or "未安装 Pillow"


def default_cache_dir() -> Path:
    try:
        from .paths import data_dir
        return data_dir() / "covers"
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parent.parent / "data" / "covers"


def fetch_png(url: str, cache_dir: Path | None = None,
              size: tuple[int, int] = (320, 180),
              timeout: float = 15.0) -> Path | None:
    """下载封面并转成 PNG 缓存；成功返回路径，失败返回 None（不抛异常）"""
    if not url or not available():
        return None
    cache_dir = Path(cache_dir or default_cache_dir())
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:24]
    out = cache_dir / f"{key}.png"
    if out.exists() and out.stat().st_size > 0:
        return out

    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with _OPENER.open(req, timeout=timeout) as r:
            data = r.read(_MAX_BYTES)
        if len(data) < 128:
            return None
        from PIL import Image
        img = Image.open(BytesIO(data))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.thumbnail(size)
        tmp = cache_dir / f".{key}.{int(time.time() * 1000)}.tmp"
        img.save(tmp, "PNG")
        tmp.replace(out)
        return out
    except Exception as e:  # noqa: BLE001
        logger.debug("封面下载失败 %s: %s", url[:70], e)
        return None


def make_photo(path: Path | str, size: tuple[int, int] | None = None):
    """PNG → tkinter.PhotoImage；失败返回 None。必须在主线程调用（Tk 限制）"""
    try:
        from PIL import Image, ImageTk
        img = Image.open(str(path))
        if size:
            img.thumbnail(size)
        return ImageTk.PhotoImage(img)
    except Exception as e:  # noqa: BLE001
        logger.debug("封面渲染失败 %s: %s", path, e)
        return None


def clear_cache(cache_dir: Path | None = None) -> int:
    """清空封面缓存（含崩溃残留的临时文件），返回删除的文件数"""
    d = Path(cache_dir or default_cache_dir())
    if not d.exists():
        return 0
    n = 0
    for pattern in ("*.png", "*.tmp", ".*.tmp"):
        for f in d.glob(pattern):
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
    return n
