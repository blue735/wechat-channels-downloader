#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频号媒体下载 + 解密

已知事实（2026-12 实测，微信 4.2.1.11 / 视频号 web v1.2.61）：
  * 媒体地址形如 https://finder.video.qq.com/251/20302/stodownload?encfilekey=...&token=...
    直接 GET 即可，无需 Cookie，支持 Range（206）。
  * 只有**前 131072 字节 (128KB)** 是密文，之后为明文 MP4。
  * 密文 = ISAAC64(seed) 生成的密钥流异或，seed 即接口返回的 media.decodeKey。

v2.7 起下载与解密全部走流式：
  * 支持 Range 时按 CHUNK 分片并发「直写文件」（每分片独立句柄），先 truncate 预分配，
    不整文件进内存；失败只重试该分片；支持断点续传（<part>.json 清单）。
  * 不支持 Range 时单连接顺序流式读、每次 1MB 落盘。
  * decrypt_file 只读/写前 128KB，峰值内存与文件大小无关。
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .errors import (KIND_EXPIRED, KIND_NETWORK, DownloadError,
                     ExpiredUrlError, classify)
from .isaac64 import MAX_ENCRYPT_LENGTH, Isaac64Decryptor

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://channels.weixin.qq.com/",
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 分片大小（probe/bench_download.py 实测 512KB / 1MB 后选定）
CHUNK = 1024 * 1024

# 分片级重试：共 3 次重试（4 次尝试），退避 0.3 / 0.9 / 2.0 秒
_CHUNK_RETRIES = 3
_CHUNK_BACKOFFS = (0.3, 0.9, 2.0)
# 不支持 Range 时每次读写的块大小
_STREAM_BLOCK = 1024 * 1024
# 进度回调节流：每 100ms 最多一次
_PROGRESS_INTERVAL = 0.1
# 续传清单落盘节奏：每 16 个分片或每 2 秒
_MANIFEST_EVERY_CHUNKS = 16
_MANIFEST_EVERY_SECONDS = 2.0
# 解密时密钥流分块大小（控制解密峰值内存 < 1MB）
_KEY_BLOCK = 8192

# 强制直连：不走系统代理 / 环境变量代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

__all__ = [
    "download", "decrypt_file", "is_encrypted", "verify_mp4",
    "probe", "probe_head", "probe_size", "_request",
    "ExpiredUrlError", "DownloadError", "CHUNK", "UA", "HEADERS",
]


class _RangeIgnored(Exception):
    """内部信号：服务端忽略了 Range（返回 200 整包），需退回单连接流式下载。"""


def _as_error(exc: BaseException) -> DownloadError:
    """把底层异常归类成 DownloadError；连接半途中断（IncompleteRead）算网络异常。"""
    if isinstance(exc, DownloadError):
        return exc
    if isinstance(exc, (http.client.IncompleteRead,
                        http.client.RemoteDisconnected)):
        return DownloadError(KIND_NETWORK, f"连接中断：{type(exc).__name__}: {exc}")
    return classify(exc)


def _close_quietly(obj) -> None:
    """关闭 HTTPError 携带的响应对象，避免连接/句柄泄漏。"""
    try:
        obj.close()
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# HTTP 基础
# --------------------------------------------------------------------------
def _open(url: str, start: int | None = None, end: int | None = None,
          timeout: int = 30):
    """发起一次 GET（可选 Range），返回已打开的响应对象；异常由调用方归类。"""
    headers = dict(HEADERS)
    if start is not None:
        suffix = "" if end is None else str(end)
        headers["Range"] = f"bytes={start}-{suffix}"
    req = urllib.request.Request(url, headers=headers)
    return _OPENER.open(req, timeout=timeout)


def _request(url: str, start: int, end: int, retries: int = 4) -> bytes:
    """取回 [start, end] 区间（保留原有签名与语义：416 返回 b""，4xx 立即失败）。"""
    last: DownloadError | None = None
    for attempt in range(retries):
        try:
            with _open(url, start, end) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 416:      # 请求区间超出文件末尾
                _close_quietly(e)
                return b""
            err = _as_error(e)
            _close_quietly(e)
            if err.kind == KIND_EXPIRED:
                raise err from e
            last = err
        except Exception as e:     # noqa: BLE001
            last = _as_error(e)
        time.sleep(0.6 * (attempt + 1))
    if last is None:  # pragma: no cover - 只有 retries<=0 才会走到
        last = DownloadError(KIND_NETWORK, f"下载失败 [{start}-{end}]")
    raise last


def _read_exact(resp, n: int) -> bytes:
    """从响应里读满 n 字节；连接提前关闭则返回已读到的部分（长度由调用方校验）。"""
    parts: list[bytes] = []
    got = 0
    while got < n:
        part = resp.read(min(n - got, _STREAM_BLOCK))
        if not part:
            break
        parts.append(part)
        got += len(part)
    if not parts:
        return b""
    if len(parts) == 1:
        return parts[0]
    return b"".join(parts)


# --------------------------------------------------------------------------
# 探测（行为保持 v2.6 不变，其它模块依赖）
# --------------------------------------------------------------------------
def probe_head(url: str, n: int = 128 * 1024) -> tuple[int, bytes]:
    """只取头部若干字节，用于判断是否加密/能否解密"""
    req = urllib.request.Request(url, headers={**HEADERS, "Range": f"bytes=0-{n-1}"})
    try:
        with _OPENER.open(req, timeout=20) as r:
            return r.status, r.read(n)
    except urllib.error.HTTPError as e:
        _close_quietly(e)
        return e.code, b""
    except Exception:  # noqa: BLE001
        return -1, b""


def probe(url: str) -> tuple[int, bool]:
    """返回 (文件总长度, 服务端是否支持 Range)"""
    req = urllib.request.Request(url, headers={**HEADERS, "Range": "bytes=0-0"})
    try:
        with _OPENER.open(req, timeout=30) as r:
            status = r.status
            cr = r.headers.get("Content-Range", "")
            if status == 206 and "/" in cr:
                total = cr.rsplit("/", 1)[-1].strip()
                if total.isdigit():
                    return int(total), True
            cl = r.headers.get("Content-Length", "0")
            return (int(cl) if cl.isdigit() else 0), False
    except urllib.error.HTTPError as e:   # 4xx/5xx 交给调用方 classify
        _close_quietly(e)
        raise


def probe_size(url: str) -> int:
    """通过 Range: bytes=0-0 读取 Content-Range 得到总长度"""
    return probe(url)[0]


# --------------------------------------------------------------------------
# 进度（多线程共享计数 + 100ms 节流）
# --------------------------------------------------------------------------
class _Progress:
    """多线程共享的已下载字节计数；回调节流到每 100ms 最多一次。"""

    def __init__(self, cb, total: int, initial: int = 0):
        self.cb = cb
        self.total = total
        self.done = initial
        self._lock = threading.Lock()
        self._last_emit = 0.0

    def add(self, n: int) -> None:
        if self.cb is None:
            with self._lock:
                self.done += n
            return
        with self._lock:
            self.done += n
            now = time.monotonic()
            if now - self._last_emit < _PROGRESS_INTERVAL:
                return
            self._last_emit = now
            done = self.done
        self._emit(done)

    def flush(self) -> None:
        """强制发出最后一次进度（完成时用于把进度条推到 100%）。"""
        if self.cb is None:
            return
        with self._lock:
            done = self.done
            self._last_emit = time.monotonic()
        self._emit(done)

    def _emit(self, done: int) -> None:
        try:
            self.cb(done, self.total)
        except Exception:  # noqa: BLE001 - 回调失败不影响下载
            pass


def _build_progress_cb(progress: bool, progress_cb, total: int, t0: float):
    """组合控制台进度（progress=True 时）与调用方回调，返回统一回调或 None。"""
    if not progress and progress_cb is None:
        return None

    def _cb(done: int, total_: int) -> None:
        if progress:
            pct = done * 100 / total_ if total_ else 0.0
            speed = done / max(time.time() - t0, 1e-6) / 1024 / 1024
            print(f"\r  {pct:5.1f}%  {done/1024/1024:6.1f}/{total_/1024/1024:.1f}MB  "
                  f"{speed:5.1f}MB/s", end="", flush=True)
        if progress_cb is not None:
            progress_cb(done, total_)

    return _cb


# --------------------------------------------------------------------------
# 断点续传清单：<part>.json，原子写（临时文件 + os.replace）
# --------------------------------------------------------------------------
class _ResumeManifest:
    """续传清单 {"total","chunk","done":[分片索引...]}。任何异常都不影响下载主流程。"""

    def __init__(self, part_path: Path, total: int, chunk: int, n_chunks: int):
        self.path = Path(str(part_path) + ".json")
        self.total = total
        self.chunk = chunk
        self.n_chunks = n_chunks
        self._done: set[int] = set()
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending = 0
        self._last_flush = 0.0

    def load(self) -> set[int] | None:
        """读取清单；无效（损坏/长度或分片大小对不上）返回 None。"""
        try:
            with self.path.open("r", encoding="utf-8") as f:
                obj = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(obj, dict):
            return None
        if obj.get("total") != self.total or obj.get("chunk") != self.chunk:
            return None
        raw = obj.get("done")
        if not isinstance(raw, list):
            return None
        done = {x for x in raw if isinstance(x, int) and 0 <= x < self.n_chunks}
        self._done = done
        self._pending = 0
        self._last_flush = time.time()
        return set(done)

    def mark_done(self, index: int) -> None:
        """记录分片完成；每 16 个分片或每 2 秒落盘一次。"""
        with self._lock:
            self._done.add(index)
            self._pending += 1
            now = time.time()
            due = (self._pending >= _MANIFEST_EVERY_CHUNKS
                   or now - self._last_flush >= _MANIFEST_EVERY_SECONDS)
            if due:
                self._pending = 0
                self._last_flush = now
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            payload = {"total": self.total, "chunk": self.chunk,
                       "done": sorted(self._done)}
        text = json.dumps(payload)
        with self._write_lock:
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, self.path)   # 原子替换，避免半截清单
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def remove(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def _manifest_of(part: Path) -> Path:
    return Path(str(part) + ".json")


def _remove_manifest(part: Path) -> None:
    try:
        _manifest_of(part).unlink(missing_ok=True)
    except OSError:
        pass


# --------------------------------------------------------------------------
# 分片下载
# --------------------------------------------------------------------------
def _fetch_chunk(url: str, start: int, end: int, total: int) -> bytes:
    """取回一个分片；服务端忽略 Range 时抛 _RangeIgnored，其余失败按 3 次退避重试。"""
    expect = end - start + 1
    last: DownloadError | None = None
    for attempt in range(1 + _CHUNK_RETRIES):
        try:
            with _open(url, start, end) as resp:
                status = getattr(resp, "status", 200)
                if status == 200 and expect < total:
                    # 服务端不支持/忽略 Range：返回的是整包，必须走流式回退
                    raise _RangeIgnored()
                if status == 206:
                    cr = resp.headers.get("Content-Range", "")
                    if cr and "/" in cr:
                        got_start = cr.split(" ", 1)[-1].split("/", 1)[0].split("-", 1)[0]
                        if got_start.isdigit() and int(got_start) != start:
                            # 206 却回了别的区间：按"忽略 Range"处理，退回整包流式
                            raise _RangeIgnored()
                data = _read_exact(resp, expect)
            if len(data) == expect:
                return data
            last = DownloadError(
                KIND_NETWORK,
                f"分片长度不符 [{start}-{end}]：期望 {expect} 字节，实际 {len(data)} 字节")
        except _RangeIgnored:
            raise
        except urllib.error.HTTPError as e:
            _close_quietly(e)
            if e.code == 416:
                raise DownloadError(
                    KIND_NETWORK, f"分片超出文件范围 [{start}-{end}]") from e
            err = _as_error(e)
            if err.kind == KIND_EXPIRED:
                raise err from e
            last = err
        except Exception as e:     # noqa: BLE001 - 超时/断连/IncompleteRead 等统一重试
            last = _as_error(e)
        if attempt < _CHUNK_RETRIES:
            time.sleep(_CHUNK_BACKOFFS[attempt])
    if last is None:  # pragma: no cover
        last = DownloadError(KIND_NETWORK, f"分片下载失败 [{start}-{end}]")
    raise last


def _write_chunk(part: Path, offset: int, data: bytes) -> None:
    """把一个分片写到文件的指定偏移：**每分片独立句柄**，规避 Windows 共享指针问题。"""
    try:
        with part.open("r+b") as f:
            f.seek(offset)
            written = f.write(data)
    except OSError as exc:
        raise classify(exc) from exc
    if written != len(data):
        raise DownloadError(
            KIND_NETWORK, f"写入分片不完整 [{offset}]：期望 {len(data)}，实际 {written}")


def _download_ranges(url: str, part: Path, total: int, workers: int,
                     resume: bool, reporter: _Progress | None) -> None:
    """支持 Range：预分配 + 分片并发直写 + 断点续传。"""
    chunk = CHUNK
    n_chunks = (total + chunk - 1) // chunk
    manifest = _ResumeManifest(part, total, chunk, n_chunks)

    done: set[int] = set()
    prepared = False
    if resume and part.exists():
        try:
            size = part.stat().st_size
        except OSError:
            size = -1
        if size == total:                      # 只有大小对得上才可能续传
            loaded = manifest.load()
            if loaded is not None:
                done = loaded
                prepared = True
    if not prepared:
        manifest.remove()
        try:
            with part.open("wb") as f:         # 预分配：先建空文件再 truncate
                f.truncate(total)
        except OSError as exc:
            raise classify(exc) from exc

    if reporter is not None and done:
        finished = sum(min(chunk, total - i * chunk) for i in done)
        reporter.add(finished)                 # 续传时进度从断点开始

    remaining = [i for i in range(n_chunks) if i not in done]
    if not remaining:
        manifest.remove()
        return

    abort = threading.Event()
    range_ignored = threading.Event()

    def work(index: int) -> None:
        if abort.is_set():
            return
        start = index * chunk
        end = min(start + chunk, total) - 1
        try:
            data = _fetch_chunk(url, start, end, total)
        except _RangeIgnored:
            range_ignored.set()
            abort.set()
            return
        if abort.is_set():
            return
        _write_chunk(part, start, data)
        manifest.mark_done(index)
        if reporter is not None:
            reporter.add(len(data))

    errors: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(work, i) for i in remaining]
        for fut in futures:
            try:
                fut.result()
            except BaseException as exc:  # noqa: BLE001 - 收集后统一抛出
                errors.append(exc)
                abort.set()

    if range_ignored.is_set():
        # 服务端实际上忽略了 Range：退回单连接流式整包下载（会覆盖已写的分片）
        manifest.remove()
        _stream_to_file(url, part, total,
                        reporter.add if reporter is not None else None)
        return
    if errors:
        manifest.flush()       # 尽量把已完成分片记进清单，方便下次续传
        raise errors[0]
    manifest.remove()


def _stream_to_file(url: str, path: Path, total: int, add_bytes) -> int:
    """单连接流式下载整包并直接写盘（每次 1MB），返回实际写入字节数。"""
    expected = total if total > 0 else 0
    got = 0
    try:
        with _open(url, 0, expected - 1 if expected else None) as resp:
            if expected <= 0:
                cl = resp.headers.get("Content-Length", "")
                expected = int(cl) if cl.isdigit() else 0
                if expected <= 0:
                    raise DownloadError(KIND_NETWORK, "服务端未返回文件长度")
            cl = resp.headers.get("Content-Length", "")
            if cl.isdigit() and int(cl) != expected:
                # 例如服务端声明长度与探测到的不一致：宁可报错也不要写出坏文件
                raise DownloadError(
                    KIND_NETWORK,
                    f"整包长度不符：期望 {expected} 字节，服务端声明 {int(cl)} 字节")
            with path.open("wb") as f:
                while got < expected:
                    block = resp.read(min(_STREAM_BLOCK, expected - got))
                    if not block:
                        break
                    f.write(block)
                    got += len(block)
                    if add_bytes is not None:
                        add_bytes(len(block))
    except DownloadError:
        raise
    except urllib.error.HTTPError as exc:
        _close_quietly(exc)
        raise _as_error(exc) from exc
    except OSError as exc:
        raise _as_error(exc) from exc
    except Exception as exc:       # noqa: BLE001
        raise _as_error(exc) from exc
    if got != expected:
        raise DownloadError(
            KIND_NETWORK, f"整包下载长度不符：期望 {expected} 字节，实际 {got} 字节")
    return got


# --------------------------------------------------------------------------
# 对外：下载
# --------------------------------------------------------------------------
def download(url: str, out_path: Path, workers: int = 4,
             progress: bool = False, total: int | None = None,
             supports_range: bool | None = None,
             progress_cb=None, part_path: Path | None = None,
             resume: bool = True) -> Path:
    """
    流式分片下载。

    - 实际写入 `part_path`（None 时 = `out_path`）；**完成后不改名**，由调用方放置。
    - 支持 Range：先 truncate 预分配 total，再按 `CHUNK` 分片并发直写（每分片独立句柄），
      分片级重试 3 次；完成后校验文件大小 == total。
    - 不支持 Range：单连接流式读、每次 1MB 写盘，绝不整文件进内存。
    - `resume=True` 且 `<part_path>.json` 清单有效（total/chunk 一致）时跳过已完成分片；
      清单每 16 个分片或每 2 秒原子落盘；全部完成后删除清单。失败保留 .part/清单以便续传。
    - 进度回调 `progress_cb(done_bytes, total_bytes)`：多线程共享计数 + Lock，
      节流到每 100ms 最多回调一次。
    - 失败抛 `wechat_dl.errors.DownloadError`（expired/network/permission/disk/verify/unknown）。

    返回实际写入的路径（part_path）。
    """
    out_path = Path(out_path)
    part = Path(part_path) if part_path is not None else out_path
    workers = max(1, int(workers))
    t0 = time.time()

    try:
        if total is None or supports_range is None:
            probed_total, probed_range = probe(url)
            if total is None:
                total = probed_total
            if supports_range is None:
                supports_range = probed_range
        if not total or int(total) <= 0:
            raise DownloadError(KIND_EXPIRED, "无法获取文件大小（地址可能已过期）")
        total = int(total)

        for parent in {part.parent, out_path.parent}:
            parent.mkdir(parents=True, exist_ok=True)

        reporter = _Progress(
            _build_progress_cb(progress, progress_cb, total, t0), total)
        try:
            if supports_range:
                _download_ranges(url, part, total, workers, bool(resume), reporter)
            else:
                # 不支持 Range：无法续传，清掉旧清单后从 0 顺序流式写
                _remove_manifest(part)
                _stream_to_file(url, part, total,
                                reporter.add if reporter.cb is not None else None)
            size = part.stat().st_size
            if size != total:
                raise DownloadError(
                    KIND_NETWORK,
                    f"文件大小不符：期望 {total} 字节，实际 {size} 字节")
        finally:
            if reporter.cb is not None:
                reporter.flush()
    except DownloadError:
        if progress:
            print()
        raise
    except Exception as exc:       # noqa: BLE001 - 对外统一分类
        if progress:
            print()
        raise _as_error(exc) from exc

    if progress:
        print()
    return part


# --------------------------------------------------------------------------
# 解密（流式：只动前 128KB，峰值内存 < 1MB）
# --------------------------------------------------------------------------
def is_encrypted(data: bytes) -> bool:
    """MP4 明文第 4~8 字节是 ftyp"""
    return len(data) >= 8 and data[4:8] != b"ftyp"


def _xor_into(buf: bytearray, offset: int, src: bytes, key: bytes) -> None:
    """把 src 与 key 异或后写入 buf[offset:]，用大整数一次算完（比逐字节快一个量级）。"""
    m = min(len(src), len(key))
    if m <= 0:
        return
    mixed = int.from_bytes(src[:m], "big") ^ int.from_bytes(key[:m], "big")
    buf[offset:offset + m] = mixed.to_bytes(m, "big")


def _decrypt_head(data: bytes, seed: str) -> bytes:
    """
    用 ISAAC64 密钥流解密密文头部，结果与 `Isaac64Decryptor(seed).decrypt(data, 0)`
    逐字节等价；但密钥流按 _KEY_BLOCK 分块生成，避免一次性构造整段密钥流（128KB 头部
    的峰值分配从 ~1.1MB 降到 ~0.2MB）。

    ISAAC64 的 generate(n) 会对整段做字节反转：n 为 8 的倍数时等价于逐 8 字节词连续
    输出；n 不是 8 的倍数时首块只保留最后 r 字节（见推导与测试 test_decrypt_parity*）。
    """
    n = min(len(data), MAX_ENCRYPT_LENGTH)
    if n <= 0:
        return bytes(data)
    d = Isaac64Decryptor(seed)
    out = bytearray(n)
    q, r = divmod(n, 8)
    pos = 0
    if r:
        first = d.generate(8)[-r:]
        _xor_into(out, 0, data[:r], first)
        pos = r
    while q:
        k = min(_KEY_BLOCK // 8, q)
        ks = d.generate(k * 8)
        end = pos + k * 8
        _xor_into(out, pos, data[pos:end], ks)
        pos = end
        q -= k
    if n < len(data):          # 兼容超长输入（当前调用方最多传 128KB）
        out += data[n:]
    return bytes(out)


def decrypt_file(path: Path, seed: str) -> bool:
    """
    就地解密前 128KB（流式）；返回是否发生了改写。

    - 读前 8 字节判断：`data[4:8] == b"ftyp"` 说明已是明文，直接返回 False；
    - 否则读前 131072 字节 → ISAAC64 解密 → seek(0) 写回，返回 True；
    - 文件小于 8 字节视为明文，返回 False。
    """
    path = Path(path)
    try:
        with path.open("r+b") as f:
            head8 = f.read(8)
            if len(head8) < 8 or head8[4:8] == b"ftyp":
                return False
            f.seek(0)
            head = f.read(MAX_ENCRYPT_LENGTH)
            if len(head) < 8:      # 理论上不会走到
                return False
            plain = _decrypt_head(head, seed)
            f.seek(0)
            f.write(plain)
    except OSError as exc:
        raise classify(exc) from exc
    return True


def verify_mp4(path: Path) -> tuple[bool, str]:
    with path.open("rb") as f:
        head = f.read(16)
    if head[4:8] == b"ftyp":
        return True, f"ftyp={head[8:12].decode('ascii', 'replace')} 大小={path.stat().st_size:,}"
    return False, f"头部异常 {head[:8].hex()}"


if __name__ == "__main__":
    print(__doc__)
    sys.exit(0)
