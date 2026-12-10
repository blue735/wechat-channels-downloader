#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从微信客户端本机数据中提取视频号媒体地址（source）

原理：微信 4.x 的视频号是 Chromium 轻应用，播放地址、URL token 会以明文形式
落在 %APPDATA%\\Tencent\\xwechat 下的日志/缓存里。本模块只读不写，不需要证书、
不需要代理、不需要登录态。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

APPDATA = Path(os.environ.get("APPDATA", ""))
CANDIDATE_ROOTS = [
    APPDATA / "Tencent" / "xwechat" / "radium",
    Path(r"D:\WeChatdata\xwechat_files"),
]

# finder.video.qq.com/251/20302/stodownload?encfilekey=...&token=...
_STODL = re.compile(rb"https?://finder\.video\.qq\.com/251/20302/stodownload\?"
                    rb"[^\x00-\x20\"'<>\\]{0,2000}")
_FEED = re.compile(rb"channels\.weixin\.qq\.com/web/pages/(feed|profile)\?"
                   rb"[^\x00-\x20\"'<>\\]{10,400}")

MAX_SCAN_BYTES = 100 * 1024 * 1024


@dataclass
class MediaUrl:
    url: str
    source: str          # 命中文件路径
    mtime: float         # 该文件最后修改时间，用于判断新鲜度
    has_token: bool

    @property
    def age_minutes(self) -> float:
        return (time.time() - self.mtime) / 60


def _roots(extra: list[str] | None = None) -> list[Path]:
    roots = list(CANDIDATE_ROOTS)
    if extra:
        roots.extend(Path(p) for p in extra)
    return [r for r in roots if r.exists()]


def _clean_url(raw: bytes) -> str:
    u = raw.decode("ascii", "ignore")
    # 去掉紧跟在 URL 后面的日志字段，例如 ",1833018893,13,1,[v1.2.61]"
    u = re.split(r",\d+,\d+,", u)[0]
    return u.rstrip(",)']\"")


def collect_media_urls(extra_roots: list[str] | None = None,
                       max_files: int | None = None) -> list[MediaUrl]:
    """扫描并返回去重后的媒体 URL，按新鲜度降序排列"""
    seen: dict[str, MediaUrl] = {}
    count = 0
    for root in _roots(extra_roots):
        for dirpath, _dirnames, filenames in os.walk(root, onerror=lambda e: None):
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    st = p.stat()
                    if st.st_size > MAX_SCAN_BYTES:
                        continue
                    data = p.read_bytes()
                except OSError:
                    continue
                count += 1
                if max_files and count > max_files:
                    break
                for m in _STODL.finditer(data):
                    url = _clean_url(m.group(0))
                    if not url.startswith("http"):
                        continue
                    prev = seen.get(url)
                    if prev is None or st.st_mtime > prev.mtime:
                        seen[url] = MediaUrl(url=url, source=str(p),
                                             mtime=st.st_mtime,
                                             has_token="&token=" in url)
    return sorted(seen.values(), key=lambda x: -x.mtime)


def collect_feed_pages(extra_roots: list[str] | None = None) -> list[str]:
    """提取视频号页面地址（含 oid/nid/exportkey），可用于定位作品"""
    found: dict[str, float] = {}
    for root in _roots(extra_roots):
        for dirpath, _dirnames, filenames in os.walk(root, onerror=lambda e: None):
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    st = p.stat()
                    if st.st_size > MAX_SCAN_BYTES:
                        continue
                    data = p.read_bytes()
                except OSError:
                    continue
                for m in _FEED.finditer(data):
                    url = "https://" + _clean_url(m.group(0))
                    found[url] = max(found.get(url, 0), st.st_mtime)
    return [u for u, _ in sorted(found.items(), key=lambda kv: -kv[1])]
