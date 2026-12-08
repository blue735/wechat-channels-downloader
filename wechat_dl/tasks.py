#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载队列：探大小 → 分片并发下载 → 解密 → 校验 → 归档"""
from __future__ import annotations

import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import grab as G
from .scanner import MediaItem


class Downloader:
    """
    单线程调度 + 线程池分片下载。
    事件通过 on_event(kind, item, payload) 回调给界面：
        kind = "status" | "done" | "error" | "log"
    """

    def __init__(self, out_dir: Path, workers: int = 6, on_event=None):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.workers = max(1, min(12, workers))
        self.on_event = on_event or (lambda *a: None)
        self._q: queue.Queue[MediaItem] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._busy: set[str] = set()
        self._lock = threading.Lock()

    # ---- 对外 ----
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.on_event("log", None, "下载队列已停止")

    def set_workers(self, n: int) -> None:
        self.workers = max(1, min(12, n))

    def submit(self, item: MediaItem) -> bool:
        with self._lock:
            if item.media_id in self._busy:
                return False
            self._busy.add(item.media_id)
        self._q.put(item)
        return True

    def pending(self) -> int:
        return self._q.qsize()

    # ---- 内部 ----
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._process(item)
            except G.ExpiredUrlError as e:
                self.on_event("error", item, f"地址已过期，请重新播放该视频（{e}）")
            except Exception as e:  # noqa: BLE001
                self.on_event("error", item, f"{type(e).__name__}: {e}")
            finally:
                with self._lock:
                    self._busy.discard(item.media_id)

    def _process(self, item: MediaItem) -> None:
        self.on_event("status", item, "探测中")
        size, supports_range = G.probe(item.url)   # 一次探测，避免重复请求
        if size <= 0:
            raise RuntimeError("拿不到文件大小（地址可能已过期，请重新播放）")
        item.size = size
        self.on_event("status", item, "下载中")

        safe_id = re.sub(r"[^0-9A-Za-z]", "", item.media_id)[:16] or "item"
        tmp = self.out_dir / f".tmp_{safe_id}.part"
        t0 = time.time()

        def _on_progress(done: int, total: int) -> None:
            pct = int(done * 100 / total) if total else 0
            self.on_event("progress", item, pct)

        G.download(item.url, tmp, workers=self.workers, progress=False,
                   total=size, supports_range=supports_range,
                   progress_cb=_on_progress)
        dt = time.time() - t0

        self.on_event("status", item, "解密中")
        changed = G.decrypt_file(tmp, item.decode_key)
        ok, msg = G.verify_mp4(tmp)
        if not ok:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"解密后校验失败: {msg}")

        final = self._unique_path(item)
        tmp.replace(final)
        item.path = str(final)
        item.status = "已完成"
        speed = size / max(dt, 1e-6) / 1024 / 1024
        self.on_event("done", item, f"{size/1024/1024:.1f}MB {dt:.1f}s {speed:.1f}MB/s "
                                    f"{'已解密' if changed else '明文'}")

    def _unique_path(self, item: MediaItem) -> Path:
        base = item.safe_name()
        # 原生链路抓到的条目没有标题/作者，用发现时间命名，避免一堆"未知作者_无标题"
        if base in ("未知作者_无标题", "未知作者", "无标题", ""):
            base = "视频号_" + time.strftime("%Y%m%d_%H%M%S",
                                             time.localtime(item.discovered))
        p = self.out_dir / f"{base}.mp4"
        n = 2
        while p.exists():
            p = self.out_dir / f"{base}_{n}.mp4"
            n += 1
        return p
