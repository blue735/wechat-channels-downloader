#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频号媒体下载 + 解密

已知事实（2026-12 实测，微信 4.2.1.11 / 视频号 web v1.2.61）：
  * 媒体地址形如 https://finder.video.qq.com/251/20302/stodownload?encfilekey=...&token=...
    直接 GET 即可，无需 Cookie，支持 Range（206）。
  * 只有**前 131072 字节 (128KB)** 是密文，之后为明文 MP4。
  * 密文 = ISAAC64(seed) 生成的密钥流异或，seed 即接口返回的 media.decodeKey。
"""
from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .isaac64 import MAX_ENCRYPT_LENGTH, Isaac64Decryptor

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://channels.weixin.qq.com/",
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
CHUNK = 512 * 1024

# 强制直连：不走系统代理 / 环境变量代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ExpiredUrlError(RuntimeError):
    """4xx（除 408/429）属于永久性失败：地址过期或无权访问，重试没有意义"""


def _request(url: str, start: int, end: int, retries: int = 4) -> bytes:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={**HEADERS, "Range": f"bytes={start}-{end}"})
            with _OPENER.open(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 416:      # 请求区间超出文件末尾
                return b""
            if 400 <= e.code < 500 and e.code not in (408, 429):
                raise ExpiredUrlError(f"HTTP {e.code}（地址可能已过期）") from e
            last = e
        except Exception as e:     # noqa: BLE001
            last = e
        time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"下载失败 [{start}-{end}]: {last}")


def probe_head(url: str, n: int = 128 * 1024) -> tuple[int, bytes]:
    """只取头部若干字节，用于判断是否加密/能否解密"""
    req = urllib.request.Request(url, headers={**HEADERS, "Range": f"bytes=0-{n-1}"})
    try:
        with _OPENER.open(req, timeout=20) as r:
            return r.status, r.read(n)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:  # noqa: BLE001
        return -1, b""


def probe(url: str) -> tuple[int, bool]:
    """返回 (文件总长度, 服务端是否支持 Range)"""
    req = urllib.request.Request(url, headers={**HEADERS, "Range": "bytes=0-0"})
    with _OPENER.open(req, timeout=30) as r:
        status = r.status
        cr = r.headers.get("Content-Range", "")
        if status == 206 and "/" in cr:
            total = cr.rsplit("/", 1)[-1].strip()
            if total.isdigit():
                return int(total), True
        cl = r.headers.get("Content-Length", "0")
        return (int(cl) if cl.isdigit() else 0), False


def probe_size(url: str) -> int:
    """通过 Range: bytes=0-0 读取 Content-Range 得到总长度"""
    return probe(url)[0]


def download(url: str, out_path: Path, workers: int = 4,
             progress: bool = True, total: int | None = None,
             supports_range: bool | None = None,
             progress_cb=None) -> Path:
    """
    分片并发下载。
    total / supports_range 可由调用方通过 probe() 一次性取得后传入，避免重复探测。
    progress_cb(done_bytes, total_bytes) 可选，用于界面进度条。
    """
    if total is None or supports_range is None:
        probed_total, probed_range = probe(url)
        total = total or probed_total
        if supports_range is None:
            supports_range = probed_range
    if total <= 0:
        raise RuntimeError("无法获取文件大小（地址可能已过期）")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 服务端不支持 Range：只能整包下载
    if not supports_range:
        data = _request(url, 0, total - 1)
        if len(data) != total:
            raise RuntimeError(f"整包下载长度不符：期望 {total}，实际 {len(data)}")
        out_path.write_bytes(data)
        return out_path

    ranges = [(s, min(s + CHUNK, total) - 1) for s in range(0, total, CHUNK)]
    buf = bytearray(total)
    done = 0
    t0 = time.time()

    def work(rng: tuple[int, int]) -> None:
        nonlocal done
        s, e = rng
        data = _request(url, s, e)
        expect = e - s + 1
        if len(data) != expect:
            # 服务端忽略了 Range 直接回整包：整体替换后再校验
            if len(data) == total:
                buf[:] = data
                done = total
                return
            raise RuntimeError(f"分片长度不符 [{s}-{e}]：期望 {expect}，实际 {len(data)}")
        buf[s:s + len(data)] = data
        done += len(data)
        if progress_cb is not None:
            try:
                progress_cb(done, total)
            except Exception:  # noqa: BLE001  回调失败不影响下载
                pass
        if progress and (done == total or done // (4 * CHUNK) != (done - len(data)) // (4 * CHUNK)):
            pct = done * 100 / total
            speed = done / max(time.time() - t0, 1e-6) / 1024 / 1024
            print(f"\r  {pct:5.1f}%  {done/1024/1024:6.1f}/{total/1024/1024:.1f}MB  "
                  f"{speed:5.1f}MB/s", end="", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(work, ranges))
    if progress:
        print()
    out_path.write_bytes(bytes(buf))
    return out_path


def is_encrypted(data: bytes) -> bool:
    """MP4 明文第 4~8 字节是 ftyp"""
    return len(data) >= 8 and data[4:8] != b"ftyp"


def decrypt_file(path: Path, seed: str) -> bool:
    """就地解密前 128KB；返回是否发生了改写"""
    data = bytearray(path.read_bytes())
    head = bytes(data[:MAX_ENCRYPT_LENGTH])
    if not is_encrypted(head):
        return False
    plain = Isaac64Decryptor(seed).decrypt(head, 0)
    data[:MAX_ENCRYPT_LENGTH] = plain
    path.write_bytes(bytes(data))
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
