#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载队列：探大小 → 分片并发下载 → 解密 → 校验 → 归档"""
from __future__ import annotations

import os
import queue
import re
import shutil
import tempfile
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
                self._run_with_retry(item)
            finally:
                with self._lock:
                    self._busy.discard(item.media_id)

    def _run_with_retry(self, item: MediaItem) -> None:
        """下载一个作品；失败时用最新扫描到的地址重试一次（令牌过期是最常见原因）"""
        try:
            self._process(item)
            return
        except G.ExpiredUrlError as e:
            msg = f"地址已过期（{e}）"
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"

        resolver = getattr(self, "url_resolver", None)
        if resolver is not None:
            try:
                fresh = resolver(item.media_id)
            except Exception:  # noqa: BLE001
                fresh = None
            if fresh and fresh[0] and fresh[0] != item.url:
                item.url, item.decode_key = fresh
                self.on_event("log", None, "地址已刷新，正在重试下载…")
                try:
                    self._process(item)
                    return
                except G.ExpiredUrlError as e:
                    msg = f"地址已过期（{e}）"
                except Exception as e:  # noqa: BLE001
                    msg = f"{type(e).__name__}: {e}"

        item.status = "失败"
        item.error = msg
        self.on_event("error", item, msg)

    def _process(self, item: MediaItem) -> None:
        item.error = ""
        self.on_event("status", item, "探测中")
        size, supports_range = G.probe(item.url)   # 一次探测，避免重复请求
        if size <= 0:
            raise RuntimeError("拿不到文件大小（地址可能已过期，请重新播放）")
        item.size = size
        self.on_event("status", item, "下载中")

        safe_id = re.sub(r"[^0-9A-Za-z]", "", item.media_id)[:16] or "item"
        # 临时文件名带时间戳：避免上一次失败残留的同名文件被占用导致 PermissionError
        stamp = int(time.time() * 1000)
        work_dir = self._writable_dir(self.out_dir)
        tmp = work_dir / f".tmp_{safe_id}_{stamp}.part"
        t0 = time.time()

        def _on_progress(done: int, total: int) -> None:
            pct = int(done * 100 / total) if total else 0
            self.on_event("progress", item, pct)

        try:
            G.download(item.url, tmp, workers=self.workers, progress=False,
                       total=size, supports_range=supports_range,
                       progress_cb=_on_progress)
            dt = time.time() - t0

            self.on_event("status", item, "解密中")
            changed = G.decrypt_file(tmp, item.decode_key)
            ok, msg = G.verify_mp4(tmp)
            if not ok:
                raise RuntimeError(f"解密后校验失败: {msg}")

            final = self._unique_path(item)
            self._place_file(tmp, final)
        except BaseException:
            # 任何失败都清掉残留临时文件，避免越积越多或下次被占用
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        item.path = str(final)
        item.status = "已完成"
        speed = size / max(dt, 1e-6) / 1024 / 1024
        self.on_event("done", item, f"{size/1024/1024:.1f}MB {dt:.1f}s {speed:.1f}MB/s "
                                    f"{'已解密' if changed else '明文'}")

    def _writable_dir(self, preferred: Path) -> Path:
        """
        找一个真正能写的临时目录。

        用户可能把输出目录设到桌面/网盘同步目录/只读盘，写入时可能被安全软件或
        同步客户端短暂占用（表现为 PermissionError [Errno 13]）。
        依次尝试：输出目录 → 系统临时目录。
        """
        candidates = [preferred, Path(tempfile.gettempdir())]
        for cand in candidates:
            try:
                cand.mkdir(parents=True, exist_ok=True)
                probe = cand / f".wtest_{os.getpid()}_{int(time.time() * 1000)}"
                probe.write_bytes(b"x")
                probe.unlink(missing_ok=True)
                if cand != preferred:
                    self.on_event("log", None,
                                  f"输出目录不可写，临时文件改用: {cand}")
                return cand
            except OSError:
                continue
        raise RuntimeError("找不到可写入的临时目录（输出目录与系统临时目录都不可写）")

    def _place_file(self, src: Path, final: Path) -> None:
        """把下载好的临时文件放到最终位置；被占用时重试，跨盘时复制。"""
        final.parent.mkdir(parents=True, exist_ok=True)
        last: OSError | None = None
        for attempt in range(4):
            try:
                if src.drive.lower() == final.drive.lower():
                    src.replace(final)
                else:
                    shutil.copy2(src, final)
                    src.unlink(missing_ok=True)
                return
            except PermissionError as exc:      # 常见：杀软/索引器正在扫这个文件
                last = exc
                time.sleep(0.35 * (attempt + 1))
            except OSError as exc:
                last = exc
                time.sleep(0.2)
        raise RuntimeError(
            f"无法写入输出目录（可能是权限不足或被安全软件拦截）：{final.parent} | {last}")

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
