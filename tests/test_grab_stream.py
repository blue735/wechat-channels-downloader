#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.7 流式下载 / 断点续传 / 流式解密 单元测试。

全部走本机 127.0.0.1 的 HTTP 服务（不联网、不依赖微信、不依赖 tests/test_grab_e2e.py
的内部函数）。覆盖：

  * 206 有 Range / 200 无 Range / 服务器假装支持 Range 却回整包
  * 连接中断后重试成功 / 分片长度不符报错 / 整包长度不符报错 / 0 字节
  * 断点续传跳过已完成分片 / 清单损坏时从头下 / 失败保留清单再续传
  * 流式解密：>200MB 大文件尾部不变 / 明文返回 False / 小文件边界 / 与旧算法逐字节一致
  * 内存断言：100MB 下载的 Python 峰值分配与进程工作集增量（按 500MB→200MB 比例缩放）
  * 契约锁定：download 签名、ExpiredUrlError 仍可从 grab 导入、grab.py 不再整文件读入

临时文件全部建在 %TEMP% 下，用例结束清理。
"""
from __future__ import annotations

import ctypes
import inspect
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import errors as E  # noqa: E402
from wechat_dl import grab  # noqa: E402
from wechat_dl.isaac64 import MAX_ENCRYPT_LENGTH, Isaac64Decryptor  # noqa: E402

SEED = "1833018893"
FTYP_HEAD = b"\x00\x00\x00\x20ftypisom"
MB = 1024 * 1024
READ_IO = 64 * 1024


# ---------------------------------------------------------------------------
# 进程内存（ctypes GetProcessMemoryInfo）
# ---------------------------------------------------------------------------
class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_PSAPI = None
if sys.platform == "win32":
    try:
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _psapi = ctypes.WinDLL("psapi", use_last_error=True)
        _kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        _psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), ctypes.c_ulong]
        _psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        _PSAPI = (ctypes.c_void_p(_kernel32.GetCurrentProcess()), _psapi)
    except Exception:  # noqa: BLE001 - 非 Windows/受限环境降级
        _PSAPI = None


def working_set_bytes() -> int | None:
    """当前进程工作集（字节）；拿不到返回 None。"""
    if _PSAPI is None:
        return None
    handle, psapi = _PSAPI
    counters = _PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
        return None
    return int(counters.WorkingSetSize)


# ---------------------------------------------------------------------------
# 合成数据（1MB 循环模式，便于大文件流式生成/校验）
# ---------------------------------------------------------------------------
_PATTERN = bytes(range(256)) * (MB // 256)


def pattern_bytes(n: int) -> bytes:
    return (_PATTERN * (n // MB + 1))[:n]


def write_pattern_file(path: Path, total: int) -> None:
    """把 total 字节的循环模式写到磁盘（每次 1MB，不整文件进内存）。"""
    with path.open("wb") as f:
        written = 0
        while written < total:
            block = _PATTERN[: min(MB, total - written)]
            f.write(block)
            written += len(block)


def read_at(path: Path, offset: int, n: int) -> bytes:
    with path.open("rb") as f:
        f.seek(offset)
        return f.read(n)


def manifest_path(part: Path) -> Path:
    return Path(str(part) + ".json")


# ---------------------------------------------------------------------------
# 本地 HTTP 服务（模拟各种 Range / 断连 / 短包行为）
# ---------------------------------------------------------------------------
class _State:
    """服务端行为开关 + 请求记录。"""

    def __init__(self, payload: bytes | None, path: Path | None):
        self.payload = payload
        self.payload_path = path
        self.total = len(payload) if payload is not None else path.stat().st_size
        self.honor_range = True        # False → 永远 200 整包（不支持 Range）
        self.probe_lie = False         # True → 只有 bytes=0-0 回 206，其余回 200
        self.abort_once: set[int] = set()   # 首次请求这些 start 时半途断连
        self.short_always: set[int] = set()  # 这些 start 永远只回一半长度
        self.stream_short = False      # 整包 200 声明的长度比实际短 100 字节
        self.status_override: int | None = None
        self.requests: list[tuple[int | None, int | None, int]] = []
        self.lock = threading.Lock()
        self._aborted: set[int] = set()

    def record(self, start, end, status) -> None:
        with self.lock:
            self.requests.append((start, end, status))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):  # noqa: A003 - 静默
        pass

    def do_GET(self):  # noqa: N802
        st = self.server.state
        try:
            self._serve(st)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    # -- 路由 --
    def _serve(self, st: _State) -> None:
        if st.status_override is not None:
            st.record(None, None, st.status_override)
            self.send_error(st.status_override, "override")
            return

        start = end = None
        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng.strip())
            if not m:
                self.send_error(400, "Bad Range")
                return
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else max(st.total - 1, 0)

        honor = st.honor_range
        if st.probe_lie and start is not None:
            honor = start == 0 and end == 0
        if start is not None and honor and st.total > 0:
            self._serve_range(st, start, end)
        else:
            self._serve_full(st, start, end)

    # -- 206 --
    def _serve_range(self, st: _State, start: int, end: int) -> None:
        if start >= st.total:
            st.record(start, end, 416)
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{st.total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        end = min(max(end, start), st.total - 1)
        full = end - start + 1
        abort = False
        with st.lock:
            if start in st.abort_once and start not in st._aborted:
                st._aborted.add(start)
                abort = True
        if start in st.short_always:
            declared = written = max(1, full // 2)
        elif abort:
            declared, written = full, max(1, full // 2)
        else:
            declared = written = full

        st.record(start, end, 206)
        self.send_response(206)
        self.send_header(
            "Content-Range", f"bytes {start}-{start + declared - 1}/{st.total}")
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(declared))
        self.end_headers()
        self._write_range(st, start, written)
        if abort:
            self.close_connection = True

    # -- 200 整包 --
    def _serve_full(self, st: _State, start, end) -> None:
        st.record(start, end, 200)
        body_len = 0 if st.total == 0 else st.total
        # 探测请求（bytes=0-0）照实回总长度，只让真正的整包流式响应变短
        is_probe = start == 0 and end == 0
        short = st.stream_short and not is_probe and body_len > 0
        if short:
            body_len -= 100
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(body_len))
        self.end_headers()
        if body_len:
            self._write_range(st, 0, body_len)
        if short:
            self.close_connection = True

    def _write_range(self, st: _State, start: int, n: int) -> None:
        if n <= 0:
            return
        if st.payload is not None:
            self.wfile.write(st.payload[start:start + n])
            return
        remaining = n
        with st.payload_path.open("rb") as f:
            f.seek(start)
            while remaining > 0:
                block = f.read(min(READ_IO, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)


class _MediaServer:
    """线程化本地 HTTP 服务，测试结束由 addCleanup 停止。"""

    def __init__(self, payload: bytes | None = None, path: Path | None = None,
                 **flags) -> None:
        self.state = _State(payload, path)
        for key, value in flags.items():
            if not hasattr(self.state, key):
                raise AttributeError(key)
            setattr(self.state, key, value)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.state = self.state
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        host, port = self._httpd.server_address[:2]
        self.url = (f"http://{host}:{port}/251/20302/stodownload"
                    f"?encfilekey=TEST&idx=1&m={'0' * 32}")

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        self._thread.join(timeout=5)

    # -- 便捷查询 --
    def requests(self) -> list[tuple[int | None, int | None, int]]:
        with self.state.lock:
            return list(self.state.requests)

    def request_starts(self) -> list[int]:
        return [r[0] for r in self.requests() if r[0] is not None]

    def request_count(self) -> int:
        return len(self.requests())


# ---------------------------------------------------------------------------
# 测试基类
# ---------------------------------------------------------------------------
class _StreamTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wechat_dl_stream_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._chunk0 = grab.CHUNK
        self._backoffs0 = grab._CHUNK_BACKOFFS
        self.addCleanup(self._restore_globals)

    def _restore_globals(self) -> None:
        grab.CHUNK = self._chunk0
        grab._CHUNK_BACKOFFS = self._backoffs0

    # -- 工具 --
    def serve(self, payload: bytes | None = None, path: Path | None = None,
              **flags) -> _MediaServer:
        server = _MediaServer(payload=payload, path=path, **flags)
        self.addCleanup(server.stop)
        return server

    def use_chunk(self, size: int) -> None:
        grab.CHUNK = size
        self.addCleanup(setattr, grab, "CHUNK", self._chunk0)

    def fast_retries(self) -> None:
        grab._CHUNK_BACKOFFS = (0.01, 0.01, 0.01)
        self.addCleanup(setattr, grab, "_CHUNK_BACKOFFS", self._backoffs0)

    def out(self, name: str = "out.bin") -> Path:
        return self.tmp / name


# ---------------------------------------------------------------------------
# 1) 分片下载（Range）
# ---------------------------------------------------------------------------
class DownloadRangeTest(_StreamTestBase):
    def test_range_206_writes_exact_bytes(self):
        total = 3 * MB + 123
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        calls: list[tuple[int, int]] = []
        part = self.out("a.bin")

        ret = grab.download(server.url, part, workers=3, total=total,
                            supports_range=True,
                            progress_cb=lambda d, t: calls.append((d, t)))

        self.assertEqual(ret, part)
        self.assertEqual(part.stat().st_size, total)
        self.assertEqual(part.read_bytes(), payload)
        self.assertFalse(manifest_path(part).exists(), "完成后应删除续传清单")
        # 3 个整片 + 1 个尾片，共 4 次 Range 请求（没触发额外探测）
        self.assertEqual(server.request_count(), 4)
        # 并行下载：请求到达顺序不确定，只校验"每个分片都请求到了"（对抗审查发现的 flaky 断言）
        self.assertEqual(sorted(server.request_starts()), [0, MB, 2 * MB, 3 * MB])
        self.assertEqual(calls[-1], (total, total), "最后一次进度应为 100%")
        self.assertTrue(all(t == total for _, t in calls))
        self.assertEqual([d for d, _ in calls], sorted(d for d, _ in calls))

    def test_auto_probe_uses_range(self):
        total = 2 * MB + 7
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        out = self.out("auto.bin")

        grab.download(server.url, out, workers=2)   # total/supports_range 都自动探测

        self.assertEqual(out.read_bytes(), payload)
        reqs = server.requests()
        self.assertEqual(reqs[0][:2], (0, 0), "第一次请求应是探测用的 bytes=0-0")
        self.assertEqual(reqs[0][2], 206)
        self.assertEqual(len([r for r in reqs if r[2] == 206]), 4)  # 探测 + 3 分片

    def test_small_file_single_chunk(self):
        total = 12345
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        out = self.out("small.bin")

        grab.download(server.url, out, workers=4, total=total, supports_range=True)

        self.assertEqual(out.read_bytes(), payload)
        self.assertEqual(server.request_count(), 1)

    def test_part_path_written_out_path_untouched(self):
        total = MB + 1
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        final = self.out("final.mp4")
        part = self.tmp / ".tmp_abc_1.part"

        ret = grab.download(server.url, final, workers=2, total=total,
                            supports_range=True, part_path=part)

        self.assertEqual(ret, part)
        self.assertTrue(part.exists())
        self.assertFalse(final.exists(), "download 不应自己改名为 out_path")
        self.assertEqual(part.read_bytes(), payload)
        part.replace(final)          # 调用方负责放置
        self.assertEqual(final.read_bytes(), payload)


class DownloadNoRangeTest(_StreamTestBase):
    def test_no_range_200_streams_whole_file(self):
        total = 2 * MB + 777
        payload = pattern_bytes(total)
        server = self.serve(payload=payload, honor_range=False)
        out = self.out("norange.bin")

        grab.download(server.url, out, workers=4)

        self.assertEqual(out.stat().st_size, total)
        self.assertEqual(out.read_bytes(), payload)
        self.assertFalse(manifest_path(out).exists())
        reqs = server.requests()
        self.assertEqual(reqs[0][:2], (0, 0), "探测：bytes=0-0")
        self.assertEqual(reqs[-1][:2], (0, total - 1), "整包：bytes=0-(total-1)")
        self.assertEqual(len(reqs), 2, "无 Range 时只应有一条流式连接")

    def test_server_ignores_range_after_probe_lie(self):
        """"服务器忽略 Range 回整包"：探测时回 206，真正分片却回 200。"""
        total = 3 * MB + 5
        payload = pattern_bytes(total)
        server = self.serve(payload=payload, probe_lie=True)
        out = self.out("lie.bin")

        grab.download(server.url, out, workers=4, total=total, supports_range=True)

        self.assertEqual(out.read_bytes(), payload)
        self.assertFalse(manifest_path(out).exists())
        # 至少一次分片请求 + 一次整包回退
        self.assertGreaterEqual(server.request_count(), 2)

    def test_zero_total_raises(self):
        server = self.serve(payload=b"", honor_range=False)
        with self.assertRaises(grab.DownloadError) as ctx:
            grab.download(server.url, self.out("zero.bin"))
        self.assertEqual(ctx.exception.kind, E.KIND_EXPIRED)

    def test_explicit_zero_total_raises(self):
        server = self.serve(payload=b"")
        with self.assertRaises(grab.DownloadError):
            grab.download(server.url, self.out("zero2.bin"), total=0,
                          supports_range=False)


# ---------------------------------------------------------------------------
# 2) 重试 / 错误分类
# ---------------------------------------------------------------------------
class DownloadRetryTest(_StreamTestBase):
    def test_retry_after_connection_abort(self):
        self.fast_retries()
        total = 2 * MB
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        server.state.abort_once = {MB}      # 第 2 片第一次请求半途断连
        out = self.out("retry.bin")

        grab.download(server.url, out, workers=2, total=total, supports_range=True)

        self.assertEqual(out.read_bytes(), payload)
        self.assertEqual(server.request_starts().count(MB), 2,
                         "断连的分片应被重试一次")

    def test_persistent_short_chunk_raises_network_error(self):
        self.fast_retries()
        total = 2 * MB
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        server.state.short_always = {MB}
        out = self.out("short.bin")

        with self.assertRaises(grab.DownloadError) as ctx:
            grab.download(server.url, out, workers=1, total=total,
                          supports_range=True)

        self.assertEqual(ctx.exception.kind, E.KIND_NETWORK)
        self.assertIn("分片长度不符", ctx.exception.message)
        # 1 次 + 3 次重试
        self.assertEqual(server.request_starts().count(MB), 4)

    def test_stream_length_mismatch_raises(self):
        total = 2 * MB
        payload = pattern_bytes(total)
        server = self.serve(payload=payload, honor_range=False, stream_short=True)
        out = self.out("badlen.bin")

        with self.assertRaises(grab.DownloadError) as ctx:
            grab.download(server.url, out, workers=1)

        self.assertEqual(ctx.exception.kind, E.KIND_NETWORK)
        self.assertIn("长度不符", ctx.exception.message)

    def test_http_404_maps_to_expired(self):
        server = self.serve(payload=b"x" * 100, status_override=404)
        with self.assertRaises(grab.DownloadError) as ctx:
            grab.download(server.url, self.out("404.bin"))
        self.assertEqual(ctx.exception.kind, E.KIND_EXPIRED)

    def test_http_500_maps_to_network(self):
        server = self.serve(payload=b"x" * 100, status_override=500)
        with self.assertRaises(grab.DownloadError) as ctx:
            grab.download(server.url, self.out("500.bin"))
        self.assertEqual(ctx.exception.kind, E.KIND_NETWORK)


# ---------------------------------------------------------------------------
# 3) 断点续传
# ---------------------------------------------------------------------------
class ResumeTest(_StreamTestBase):
    def _prepare_part(self, part: Path, total: int, payload: bytes,
                      done: list[int], chunk: int) -> None:
        with part.open("wb") as f:
            f.truncate(total)
        for index in done:
            start = index * chunk
            end = min(start + chunk, total)
            with part.open("r+b") as f:
                f.seek(start)
                f.write(payload[start:end])
        manifest_path(part).write_text(
            json.dumps({"total": total, "chunk": chunk, "done": done}),
            encoding="utf-8")

    def test_resume_skips_finished_chunks(self):
        chunk = 64 * 1024
        self.use_chunk(chunk)
        total = 5 * chunk + 17
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        part = self.out("resume.bin")
        self._prepare_part(part, total, payload, [0, 2, 4], chunk)

        progress: list[int] = []
        grab.download(server.url, part, workers=2, total=total, supports_range=True,
                      resume=True, progress_cb=lambda d, t: progress.append(d))

        self.assertEqual(part.read_bytes(), payload)
        # 只请求尚未完成的分片 1/3/5
        self.assertEqual(sorted(server.request_starts()),
                         [1 * chunk, 3 * chunk, 5 * chunk])
        self.assertFalse(manifest_path(part).exists())
        self.assertEqual(progress[0], 3 * chunk, "续传进度应从已完成字节开始")

    def test_resume_all_chunks_done_skips_network(self):
        chunk = 64 * 1024
        self.use_chunk(chunk)
        total = 2 * chunk
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        part = self.out("done.bin")
        self._prepare_part(part, total, payload, [0, 1], chunk)

        grab.download(server.url, part, workers=2, total=total, supports_range=True)

        self.assertEqual(part.read_bytes(), payload)
        self.assertEqual(server.request_count(), 0, "全部分片已完成则不应产生请求")
        self.assertFalse(manifest_path(part).exists())

    def test_corrupt_manifest_restarts_from_scratch(self):
        chunk = 64 * 1024
        self.use_chunk(chunk)
        total = 2 * chunk
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        part = self.out("corrupt.bin")
        with part.open("wb") as f:
            f.truncate(total)          # 预分配但内容全 0，清单损坏
        manifest_path(part).write_text("{ 这不是 json", encoding="utf-8")

        grab.download(server.url, part, workers=2, total=total, supports_range=True,
                      resume=True)

        self.assertEqual(part.read_bytes(), payload)
        self.assertEqual(sorted(server.request_starts()), [0, chunk])
        self.assertFalse(manifest_path(part).exists())

    def test_manifest_total_mismatch_restarts(self):
        chunk = 64 * 1024
        self.use_chunk(chunk)
        total = 2 * chunk
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        part = self.out("mismatch.bin")
        with part.open("wb") as f:
            f.truncate(total)
        manifest_path(part).write_text(
            json.dumps({"total": total + 123, "chunk": chunk, "done": [0]}),
            encoding="utf-8")

        grab.download(server.url, part, workers=2, total=total, supports_range=True,
                      resume=True)

        self.assertEqual(part.read_bytes(), payload)
        self.assertEqual(sorted(server.request_starts()), [0, chunk])

    def test_failure_keeps_manifest_then_resumes(self):
        """先失败（保留 .part + 清单），再续传：第二次只下缺失分片。"""
        chunk = 64 * 1024
        self.use_chunk(chunk)
        self.fast_retries()
        n_chunks = 40
        total = n_chunks * chunk
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        server.state.short_always = {(n_chunks - 1) * chunk}   # 最后一片永远短包
        part = self.out("fail_resume.bin")

        with self.assertRaises(grab.DownloadError):
            grab.download(server.url, part, workers=2, total=total,
                          supports_range=True, resume=True)

        manifest = manifest_path(part)
        self.assertTrue(manifest.exists(), "失败后应保留续传清单")
        saved = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(saved["total"], total)
        self.assertEqual(saved["chunk"], chunk)
        done_first = set(saved["done"])
        self.assertGreater(len(done_first), 0)

        # 第二次：不再短包 → 只请求清单里缺失的分片
        server.state.short_always = set()
        with server.state.lock:
            server.state.requests.clear()
        grab.download(server.url, part, workers=2, total=total,
                      supports_range=True, resume=True)

        self.assertEqual(part.read_bytes(), payload)
        missing = sorted(i * chunk for i in range(n_chunks) if i not in done_first)
        self.assertEqual(sorted(server.request_starts()), missing)
        self.assertFalse(manifest.exists())

    def test_resume_false_redownloads_everything(self):
        chunk = 64 * 1024
        self.use_chunk(chunk)
        total = 2 * chunk
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        part = self.out("noresume.bin")
        self._prepare_part(part, total, payload, [0, 1], chunk)

        grab.download(server.url, part, workers=2, total=total, supports_range=True,
                      resume=False)

        self.assertEqual(part.read_bytes(), payload)
        self.assertEqual(sorted(server.request_starts()), [0, chunk])
        self.assertFalse(manifest_path(part).exists())


# ---------------------------------------------------------------------------
# 4) 进度回调节流
# ---------------------------------------------------------------------------
class ProgressTest(_StreamTestBase):
    def test_progress_throttled_monotonic_and_complete(self):
        total = 8 * MB
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)
        calls: list[tuple[float, int, int]] = []
        t0 = time.monotonic()

        grab.download(server.url, self.out("progress.bin"), workers=2,
                      total=total, supports_range=True,
                      progress_cb=lambda d, t: calls.append(
                          (time.monotonic() - t0, d, t)))
        elapsed = time.monotonic() - t0

        self.assertTrue(calls)
        self.assertEqual(calls[-1][1], total, "最后一次回调应到 100%")
        self.assertTrue(all(t == total for _, _, t in calls))
        dones = [d for _, d, _ in calls]
        self.assertEqual(dones, sorted(dones), "done 必须单调不减")
        # 每 100ms 最多一次（+2 容差：首次立即回调与完成时强制 flush）
        self.assertLessEqual(len(calls), int(elapsed / 0.1) + 2)


# ---------------------------------------------------------------------------
# 5) 流式解密
# ---------------------------------------------------------------------------
class DecryptTest(_StreamTestBase):
    def _encrypt(self, plain: bytes) -> bytes:
        head = Isaac64Decryptor(SEED).decrypt(plain[:MAX_ENCRYPT_LENGTH], 0)
        return head + plain[MAX_ENCRYPT_LENGTH:]

    def test_plain_file_returns_false(self):
        path = self.out("plain.mp4")
        data = FTYP_HEAD + pattern_bytes(200_000)
        path.write_bytes(data)

        self.assertFalse(grab.decrypt_file(path, SEED))
        self.assertEqual(path.read_bytes(), data, "明文文件不应被改写")

    def test_tiny_files_treated_as_plain(self):
        for size in (0, 1, 7):
            with self.subTest(size=size):
                path = self.out(f"tiny_{size}.bin")
                path.write_bytes(b"\x01" * size)
                self.assertFalse(grab.decrypt_file(path, SEED))
                self.assertEqual(path.stat().st_size, size)

    def test_small_file_boundaries(self):
        sizes = [8, 9, 12, 100, 1000, 65536, MAX_ENCRYPT_LENGTH - 1,
                 MAX_ENCRYPT_LENGTH, MAX_ENCRYPT_LENGTH + 123]
        for size in sizes:
            with self.subTest(size=size):
                plain = (FTYP_HEAD + pattern_bytes(size))[:size]
                cipher = self._encrypt(plain)
                self.assertNotEqual(cipher[4:8], b"ftyp", "合成密文不应被误判为明文")
                path = self.out(f"boundary_{size}.mp4")
                path.write_bytes(cipher)

                self.assertTrue(grab.decrypt_file(path, SEED))
                self.assertEqual(path.read_bytes(), plain,
                                 "解密结果应与原始明文逐字节一致")
                ok, msg = grab.verify_mp4(path)
                self.assertTrue(ok, msg)

    def test_decrypt_parity_with_legacy_algorithm(self):
        """分块密钥流解密 == Isaac64Decryptor.decrypt(head, 0)（旧实现）。"""
        for size in (8, 12, 100, 4096, 131071, MAX_ENCRYPT_LENGTH, 300_000):
            with self.subTest(size=size):
                plain = (FTYP_HEAD + pattern_bytes(size))[:size]
                cipher = self._encrypt(plain)
                path = self.out(f"parity_{size}.bin")
                path.write_bytes(cipher)
                grab.decrypt_file(path, SEED)
                self.assertEqual(path.read_bytes(), plain)

    def test_big_file_tail_unchanged(self):
        """>200MB 文件：只改前 128KB，尾部字节与文件大小不变。"""
        total = 201 * MB + 12345
        path = self.out("big_decrypt.bin")
        head_plain = (FTYP_HEAD + pattern_bytes(MAX_ENCRYPT_LENGTH))[
            :MAX_ENCRYPT_LENGTH]
        head_cipher = Isaac64Decryptor(SEED).decrypt(head_plain, 0)
        with path.open("wb") as f:
            f.write(head_cipher)
            written = len(head_cipher)
            while written < total:
                block = _PATTERN[: min(MB, total - written)]
                f.write(block)
                written += len(block)
        tail_offsets = [MAX_ENCRYPT_LENGTH, MAX_ENCRYPT_LENGTH + 1,
                        total - 4096, total - 1]
        before = {off: read_at(path, off, 4096) for off in tail_offsets}

        self.assertTrue(grab.decrypt_file(path, SEED))

        self.assertEqual(path.stat().st_size, total)
        self.assertEqual(read_at(path, 0, MAX_ENCRYPT_LENGTH), head_plain)
        for off, expected in before.items():
            self.assertEqual(read_at(path, off, 4096), expected,
                             f"偏移 {off} 的尾部字节不应被改动")
        ok, msg = grab.verify_mp4(path)
        self.assertTrue(ok, msg)


# ---------------------------------------------------------------------------
# 6) 内存断言（100MB 下载；500MB 门槛 200MB → 按比例 40MB）
# ---------------------------------------------------------------------------
class MemoryTest(_StreamTestBase):
    def test_100mb_download_peak_memory(self):
        total = 100 * MB
        payload_path = self.tmp / "payload_100mb.bin"
        write_pattern_file(payload_path, total)
        server = self.serve(path=payload_path)
        out = self.tmp / "downloaded_100mb.bin"

        baseline_ws = working_set_bytes()
        samples: list[int] = []
        stop = threading.Event()

        def monitor() -> None:
            while not stop.is_set():
                ws = working_set_bytes()
                if ws is not None:
                    samples.append(ws)
                time.sleep(0.01)

        monitor_thread = threading.Thread(target=monitor, daemon=True)
        monitor_thread.start()

        tracemalloc.start()
        try:
            alloc_base = tracemalloc.get_traced_memory()[0]
            grab.download(server.url, out, workers=4)
            alloc_peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
            stop.set()
            monitor_thread.join(timeout=2)

        self.assertEqual(out.stat().st_size, total)
        limit = 200 * MB * (total / (500 * MB))     # 按比例：100MB → 40MB
        alloc_growth = (alloc_peak - alloc_base) / MB
        self.assertLess(alloc_growth, limit / MB,
                        f"Python 峰值分配增量 {alloc_growth:.1f}MB 应 < 40MB")
        if baseline_ws is not None and samples:
            ws_growth = (max(samples) - baseline_ws) / MB
            self.assertLess(ws_growth, limit / MB,
                            f"进程工作集增量 {ws_growth:.1f}MB 应 < 40MB")


# ---------------------------------------------------------------------------
# 7) 契约 / DoD 锁定
# ---------------------------------------------------------------------------
class ContractTest(_StreamTestBase):
    def test_download_signature(self):
        params = inspect.signature(grab.download).parameters
        expected = {
            "url": inspect.Parameter.empty,
            "out_path": inspect.Parameter.empty,
            "workers": 4,
            "progress": False,
            "total": None,
            "supports_range": None,
            "progress_cb": None,
            "part_path": None,
            "resume": True,
        }
        for name, default in expected.items():
            self.assertIn(name, params, f"download 缺少参数 {name}")
            self.assertEqual(params[name].default, default, f"参数 {name} 默认值不符")

    def test_expired_url_error_still_importable(self):
        from wechat_dl.grab import ExpiredUrlError as GrabExpired
        self.assertIs(GrabExpired, E.ExpiredUrlError)
        self.assertTrue(issubclass(E.DownloadError, RuntimeError))

    def test_probe_helpers_preserved(self):
        total = 1000
        payload = pattern_bytes(total)
        server = self.serve(payload=payload)

        self.assertEqual(grab.probe(server.url), (total, True))
        self.assertEqual(grab.probe_size(server.url), total)
        status, head = grab.probe_head(server.url, 100)
        self.assertEqual(status, 206)
        self.assertEqual(head, payload[:100])
        self.assertEqual(grab._request(server.url, 0, 9), payload[:10])
        # 416 保留旧行为：返回 b""
        self.assertEqual(grab._request(server.url, total + 10, total + 20), b"")

    def test_grab_source_has_no_whole_file_buffering(self):
        source = (ROOT / "wechat_dl" / "grab.py").read_text(encoding="utf-8")
        self.assertNotIn("bytearray(total)", source)
        self.assertNotIn("read_bytes()", source)
        self.assertNotIn("write_bytes(", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
