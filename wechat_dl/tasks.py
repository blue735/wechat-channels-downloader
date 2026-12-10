#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载队列：探大小 → 分片并发下载 → 解密 → 校验 → 归档"""
from __future__ import annotations

import errno
import inspect
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

from . import errors as E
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
        # 由界面注入：失败时用最新扫描地址重试；文件名模板
        self.url_resolver = None
        self.filename_template = ""
        self._current_part: Path | None = None
        try:
            self.cleanup_stale_parts()      # 清理 24 小时前的残留断点
        except Exception:  # noqa: BLE001
            pass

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
        """
        下载一个作品，按错误类型决定重试策略：

        - expired（地址过期）→ 取最新扫描地址重试 1 次
        - network（网络异常）→ 原地重试 2 次（1s / 3s）
        - permission / disk / verify → 不重试，直接给出可操作提示
        """
        url_retried = False
        net_attempts = 0
        while True:
            try:
                self._process(item)
                item.error = ""
                item.error_kind = ""
                return
            except BaseException as exc:  # noqa: BLE001 - 统一归类后展示
                err = E.classify(exc)

            if err.kind == E.KIND_EXPIRED and not url_retried:
                url_retried = True
                fresh = self._fresh_url(item)
                if fresh and fresh[0] and fresh[0] != item.url:
                    item.url, item.decode_key = fresh
                    self.on_event("log", None, "地址已刷新，正在重试下载…")
                    continue

            if err.kind == E.KIND_NETWORK and net_attempts < 2:
                net_attempts += 1
                self.on_event("log", None,
                              f"网络异常，第 {net_attempts} 次重试（{err.message}）")
                time.sleep(1.0 if net_attempts == 1 else 3.0)
                continue

            item.status = "失败"
            item.error = err.message
            item.error_kind = err.kind
            part = getattr(self, "_current_part", None)
            if part is not None:
                if err.kind in (E.KIND_NETWORK, E.KIND_EXPIRED):
                    # 保留断点：下次重试/重启可续传
                    self.on_event("log", None,
                                  f"已保留断点文件，重试时继续：{part.name}")
                else:
                    self._cleanup_part(part)
                    self._current_part = None
            self.on_event("error", item, E.payload_of(err))
            return

    def _fresh_url(self, item: MediaItem):
        resolver = getattr(self, "url_resolver", None)
        if resolver is None:
            return None
        try:
            return resolver(item.media_id)
        except Exception:  # noqa: BLE001
            return None

    def _call_download(self, item: MediaItem, tmp: Path, size: int,
                       supports_range: bool, on_progress) -> None:
        """兼容新旧 grab.download 签名（新签名支持 part_path/resume）"""
        kwargs = dict(workers=self.workers, progress=False, total=size,
                      supports_range=supports_range, progress_cb=on_progress)
        try:
            params = inspect.signature(G.download).parameters
        except (TypeError, ValueError):
            params = {}
        if "part_path" in params:
            kwargs["part_path"] = tmp
            kwargs["resume"] = True
        G.download(item.url, tmp, **kwargs)

    def _part_path(self, work_dir: Path, safe_id: str) -> Path:
        """
        续传用固定临时名（同一作品多次重试/重启后能接着下）。

        若该文件正被别的进程占用（打不开），退回到带时间戳的唯一名字，
        避免历史上 PermissionError 再次发生。
        """
        stable = work_dir / f".tmp_{safe_id}.part"
        try:
            if stable.exists():
                with open(stable, "r+b"):
                    pass
            else:
                stable.touch()
            return stable
        except OSError:
            return work_dir / f".tmp_{safe_id}_{int(time.time() * 1000)}.part"

    def cleanup_stale_parts(self, max_age_hours: float = 24.0) -> int:
        """清理输出目录里超过 N 小时的残留临时文件与续传清单"""
        cutoff = time.time() - max_age_hours * 3600
        removed = 0
        try:
            for f in self.out_dir.glob(".tmp_*"):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
        except OSError:
            pass
        return removed

    def _cleanup_part(self, tmp: Path) -> None:
        for path in (tmp, Path(str(tmp) + ".json")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _process(self, item: MediaItem) -> None:
        item.error = ""
        item.error_kind = ""
        self.on_event("status", item, "探测中")
        size, supports_range = G.probe(item.url)   # 一次探测，避免重复请求
        if size <= 0:
            raise E.DownloadError(E.KIND_EXPIRED,
                                  "拿不到文件大小（地址可能已过期）")
        item.size = size
        self.on_event("status", item, "下载中")

        safe_id = re.sub(r"[^0-9A-Za-z]", "", item.media_id)[:16] or "item"
        work_dir = self._writable_dir(self.out_dir)
        tmp = self._part_path(work_dir, safe_id)
        self._current_part = tmp
        t0 = time.time()

        def _on_progress(done: int, total: int) -> None:
            pct = int(done * 100 / total) if total else 0
            self.on_event("progress", item, pct)

        try:
            self._call_download(item, tmp, size, supports_range, _on_progress)
            dt = time.time() - t0

            self.on_event("status", item, "解密中")
            changed = G.decrypt_file(tmp, item.decode_key)
            ok, msg = G.verify_mp4(tmp)
            if not ok:
                raise E.DownloadError(E.KIND_VERIFY, f"解密后校验失败: {msg}")

            final = self._unique_path(item)
            self._place_file(tmp, final)
        except BaseException:
            # 保留 .part 与续传清单，交给 _run_with_retry 决定是否清理：
            # 网络/地址类失败保留断点，权限/磁盘/校验类失败清理。
            raise
        item.path = str(final)
        item.status = "已完成"
        item.error = ""
        item.error_kind = ""
        self._current_part = None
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
        raise E.DownloadError(
            E.KIND_PERMISSION,
            f"找不到可写入的临时目录（输出目录与系统临时目录都不可写）")

    def _place_file(self, src: Path, final: Path) -> None:
        """完成写入后再公开最终路径，遇到占用或写入暂时失败时重试。"""
        final.parent.mkdir(parents=True, exist_ok=True)
        last: OSError | None = None
        for attempt in range(4):
            try:
                try:
                    src.replace(final)
                except OSError as exc:
                    if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                        raise
                    self._copy_across_volumes(src, final)
                return
            except PermissionError as exc:      # 常见：杀软/索引器正在扫这个文件
                last = exc
                time.sleep(0.35 * (attempt + 1))
            except OSError as exc:
                last = exc
                time.sleep(0.2)
        raise E.DownloadError(
            E.KIND_PERMISSION,
            f"无法写入输出目录（可能是权限不足或被安全软件拦截）：{final.parent} | {last}")

    @staticmethod
    def _copy_across_volumes(src: Path, final: Path) -> None:
        with tempfile.NamedTemporaryFile(
            dir=final.parent, prefix=".tmp_move_", suffix=".part", delete=False
        ) as stream:
            staged = Path(stream.name)
        try:
            shutil.copy2(src, staged)
            staged.replace(final)
        finally:
            with suppress(OSError):
                staged.unlink(missing_ok=True)

        # 已提交最终文件。临时源文件暂时被占用时，交给后续清理。
        with suppress(OSError):
            src.unlink(missing_ok=True)

    def _unique_path(self, item: MediaItem) -> Path:
        template = getattr(self, "filename_template", "") or ""
        if template:
            try:
                base = item.safe_name(template)      # v2.7：支持模板
            except TypeError:                        # 旧版 scanner 不支持模板参数
                base = item.safe_name()
        else:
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
