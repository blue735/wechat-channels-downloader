#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从微信进程内存中提取 (媒体地址, decodeKey) 配对。

背景：
  视频号的 feed JSON 由客户端私有网络栈获取，不走系统代理、也不落盘，
  但它会以 UTF-16 字符串驻留在 WebView 进程内存里。
  本模块只读（ReadProcessMemory），不注入、不修改目标进程。

配对规则：
  media 对象的字段顺序大致是
      {"url":".../251/20302/stodownload?...", ... "spec":[...], "coverUrl":"...",
       "decodeKey":"<十进制>", "urlToken":"&token=..."}
  url 与 decodeKey 之间可能隔着很长的 spec 数组，所以窗口要放大到 ±40K 字符。
  注意 url 的 host 可能是 wxapp.tc.qq.com，需替换为 finder.video.qq.com。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re

from .isaac64 import MAX_ENCRYPT_LENGTH, Isaac64Decryptor

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
READABLE = (0x02, 0x04, 0x08, 0x20, 0x40, 0x80)


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wt.DWORD),
                ("RegionSize", ctypes.c_size_t),
                ("State", wt.DWORD),
                ("Protect", wt.DWORD),
                ("Type", wt.DWORD)]


k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.VirtualQueryEx.argtypes = (wt.HANDLE, ctypes.c_void_p,
                               ctypes.POINTER(MBI), ctypes.c_size_t)
k32.ReadProcessMemory.restype = wt.BOOL
k32.ReadProcessMemory.argtypes = (wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
k32.CloseHandle.argtypes = (wt.HANDLE,)
k32.QueryFullProcessImageNameW.restype = wt.BOOL
k32.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD,
                                           wt.LPWSTR, ctypes.POINTER(wt.DWORD))

RE_KEY = re.compile(r'"decodeKey"\s*:\s*"(\d{1,20})"')
RE_VID = re.compile(r'"url"\s*:\s*"(https?://[^"]{10,60}?/251/20302/stodownload\?[^"]{20,3000})"')
RE_TOK = re.compile(r'"urlToken"\s*:\s*"([^"]{0,3000})"')
WINDOW = 40000


def list_wechat_pids() -> list[tuple[int, str]]:
    arr = (wt.DWORD * 8192)()
    needed = wt.DWORD()
    if not psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr),
                               ctypes.byref(needed)):
        return []
    n = needed.value // ctypes.sizeof(wt.DWORD)
    out: list[tuple[int, str]] = []
    buf = ctypes.create_unicode_buffer(1024)
    cb = wt.DWORD(1024)
    for pid in arr[:n]:
        if not pid:
            continue
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            cb.value = 1024
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(cb)):
                name = buf.value.rsplit("\\", 1)[-1]
                if re.match(r"^(Weixin|WeChat|WeChatAppEx)", name, re.I):
                    out.append((int(pid), name))
        finally:
            k32.CloseHandle(h)
    return out


def _iter_regions(handle):
    addr = 0
    mbi = MBI()
    while addr < 0x7FFFFFFF0000:
        if not k32.VirtualQueryEx(handle, ctypes.c_void_p(addr),
                                  ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        size = mbi.RegionSize or 0x1000
        if (mbi.State == MEM_COMMIT and not (mbi.Protect & PAGE_GUARD)
                and (mbi.Protect & 0xFF) in READABLE):
            yield addr, size
        addr += size


def _iter_chunks(handle, base: int, size: int, chunk: int = 4 << 20):
    off = 0
    while off < size:
        n = min(chunk, size - off)
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_size_t(0)
        if k32.ReadProcessMemory(handle, ctypes.c_void_p(base + off),
                                 buf, n, ctypes.byref(got)) and got.value:
            yield base + off, buf.raw[:got.value]
        off += n


def scan_pairs() -> list[dict]:
    """返回 [{url, decodeKey, proc}]，按出现次数/长度排序"""
    pairs: dict[tuple, dict] = {}
    for pid, name in list_wechat_pids():
        handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ,
                                 False, pid)
        if not handle:
            continue
        try:
            for base, size in _iter_regions(handle):
                for _addr, data in _iter_chunks(handle, base, size):
                    txt = data.decode("utf-16-le", "ignore")
                    if "decodeKey" not in txt:
                        continue
                    for m in RE_KEY.finditer(txt):
                        win = txt[max(0, m.start() - WINDOW): m.start() + WINDOW]
                        vids = RE_VID.findall(win)
                        if not vids:
                            continue
                        toks = RE_TOK.findall(win)
                        for url in dict.fromkeys(vids):
                            for tok in (toks or [""])[:2]:
                                key = (url, m.group(1))
                                if key in pairs:
                                    continue
                                pairs[key] = {
                                    "url": (url + tok).replace(
                                        "wxapp.tc.qq.com", "finder.video.qq.com"),
                                    "decodeKey": m.group(1),
                                    "proc": f"{name}({pid})",
                                }
        finally:
            k32.CloseHandle(handle)
    return list(pairs.values())


def try_decrypt_head(head: bytes, seed: str) -> tuple[bool, bytes]:
    """解密头部 128KB 并判断是否为 MP4"""
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return True, head
    plain = Isaac64Decryptor(seed).decrypt(head, 0)
    return (len(plain) >= 8 and plain[4:8] == b"ftyp"), plain
