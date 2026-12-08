#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频号作品扫描器

从微信 WebView 进程内存里提取作品：媒体地址、decodeKey、作者、标题、时长。
只读（ReadProcessMemory），不注入、不修改目标进程。

性能要点：
  * 在原始字节上定位 UTF-16 的 "decodeKey"（bytes.find 是 C 实现，极快），
    只对命中点附近做 UTF-16 解码，避免整块解码。
  * 只扫描 MEM_PRIVATE 且可读写的堆区域，跳过镜像/代码段。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .memory import (MEM_COMMIT, PAGE_GUARD, PROCESS_QUERY_INFORMATION,
                     PROCESS_VM_READ, _iter_chunks, k32, list_wechat_pids)

MEM_PRIVATE = 0x20000
NEEDLE = "decodeKey".encode("utf-16-le")
NEEDLE_UTF16 = NEEDLE
# Chromium 网络层缓存的是原始响应字节（UTF-8/ASCII），与 V8 堆里的 UTF-16 字符串编码不同
NEEDLE_ASCII = b'"decodeKey"'
# 原生链路的遥测日志：<id>,<url>,<decodeKey>,<...>,[v1.2.61][Flow]...
NEEDLE_FLOW = b"/251/20302/stodownload?"
# 内存里的 feed 缓存（UTF-16 / UTF-8）：{"object":{"id":"...","nickname":"...","object_desc":{"description":"..."}}}
NEEDLE_META_UTF16 = "nickname".encode("utf-16-le")
NEEDLE_META_ASCII = b'"nickname"'
RE_META_ID = re.compile(r'"id"\s*:\s*"(\d{15,25})"')
RE_META_NICK = re.compile(r'"nickname"\s*:\s*"((?:[^"\\]|\\.){0,80})"')
RE_META_DESC = re.compile(r'"description"\s*:\s*"((?:[^"\\]|\\.){0,4000})"')
RE_FEED_ID = re.compile(rb"(\d{15,25}),\s*https?://")
# 遥测日志只收最近 N 小时内的，避免历史日志里的过期地址混进来
FLOW_MAX_AGE_SEC = 2 * 3600
WIN_CHARS = 45000          # 命中点前后各看 4.5 万字符（spec 数组很长）
WIN_BYTES = WIN_CHARS * 2

RE_KEY = re.compile(r'"decodeKey"\s*:\s*"(\d{1,20})"')
RE_VID = re.compile(r'"url"\s*:\s*"(https?://[^"]{10,60}?/251/20302/stodownload\?[^"]{20,3000})"')
RE_TOK = re.compile(r'"urlToken"\s*:\s*"([^"]{0,3000})"')
RE_DESC = re.compile(r'"description"\s*:\s*"([^"]{0,200})"')
RE_NICK = re.compile(r'"nickname"\s*:\s*"([^"]{0,80})"')
RE_LEN = re.compile(r'"videoPlayLen"\s*:\s*(\d{1,9})')
RE_M = re.compile(r"[?&]m=([0-9a-fA-F]{32})")
RE_IDX = re.compile(r"[?&]idx=(\d+)")

BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')

RE_COVER = re.compile(r'"(?:coverUrl|fullCoverUrl|thumbUrl)"\s*:\s*"(https?://[^"]{10,2000})"')

# 内置默认规则（compat.json 缺失/损坏时使用）
DEFAULT_HOSTS = {
    "wxapp.tc.qq.com": "finder.video.qq.com",
    "vweixinf.tc.qq.com": "finder.video.qq.com",
}
_DEFAULT_PATS = {
    "decode_key": RE_KEY,
    "url": RE_VID,
    "url_token": RE_TOK,
    "title": RE_DESC,
    "author": RE_NICK,
    "duration": RE_LEN,
    "cover": RE_COVER,
}


def current_rules() -> tuple[dict, int, dict]:
    """取当前生效的解析规则：优先 compat 外置配置，异常则回退内置默认值。

    返回 (字段正则表, 解析窗口字节数, 域名替换表)。
    注意：每次 scan_once 取一次即可，不要在命中点循环里反复调用。
    """
    try:
        from . import compat
        pats = compat.get_compiled()
        return ({k: pats[k] for k in _DEFAULT_PATS},
                compat.window_chars() * 2,
                compat.hosts_replace())
    except Exception:  # noqa: BLE001  compat 不可用时静默回退
        return _DEFAULT_PATS, WIN_BYTES, DEFAULT_HOSTS


@dataclass
class MediaItem:
    media_id: str
    url: str
    decode_key: str
    title: str = ""
    author: str = ""
    duration: int = 0          # 秒
    size: int = 0              # 字节，下载前探测
    status: str = "待下载"
    path: str = ""
    discovered: float = field(default_factory=time.time)
    cover_url: str = ""
    feed_id: str = ""          # 视频号对象 ID，用于后台关联标题/作者
    error: str = ""            # 最近一次失败原因（持久化，便于排查）

    def safe_name(self) -> str:
        author = BAD_CHARS.sub("_", self.author)[:24] or "未知作者"
        title = BAD_CHARS.sub("_", self.title)[:40] or "无标题"
        dur = f"{self.duration}s" if self.duration else ""
        return "_".join(x for x in (author, title, dur) if x)


def _nearest(hits: list[tuple[int, str]], pos: int) -> str:
    """取距离 pos 最近的命中"""
    if not hits:
        return ""
    return min(hits, key=lambda h: abs(h[0] - pos))[1]


def _clean_text(s: str) -> str:
    """JSON 里取出的字符串可能带字面量转义（\\n、\\t、\\" 等），显示前还原"""
    if not s:
        return ""
    for old, new in (("\\n", " "), ("\\r", " "), ("\\t", " "), ("\\/", "/")):
        s = s.replace(old, new)
    s = s.replace('\\"', '"')
    return re.sub(r"\s+", " ", s).strip()


def _pick_url(vids: list[tuple[int, str]], keys: list[tuple[int, str]],
              key_pos: int) -> tuple[int, str]:
    """
    选与当前 key 同属一个 media 对象的 url。

    关键：url 必须在「上一个 decodeKey 之后、当前 decodeKey 之前」，
    否则大窗口会跨到隔壁作品，把别人的地址配到这个 key 上（历史上的错配根因）。
    """
    prev_key = max([p for p, _ in keys if p < key_pos], default=-1)
    before = [v for v in vids if prev_key < v[0] < key_pos]
    if before:
        return before[-1]
    after = [v for v in vids if v[0] > key_pos]
    if after:
        return after[0]
    return min(vids, key=lambda v: abs(v[0] - key_pos))


def _parse_text(txt: str, center: int, pats: dict, hosts: dict) -> MediaItem | None:
    """在已解码的文本片段里，以 center（字符位置）为核心解析一个作品"""
    keys = [(m.start(), m.group(1)) for m in pats["decode_key"].finditer(txt)]
    if not keys:
        return None
    key_pos, key = min(keys, key=lambda k: abs(k[0] - center))

    vids = [(m.start(), m.group(1)) for m in pats["url"].finditer(txt)]
    if not vids:
        return None
    url_pos, url = _pick_url(vids, keys, key_pos)

    toks = [(m.start(), m.group(1)) for m in pats["url_token"].finditer(txt)]
    after_key = [t for t in toks if t[0] > key_pos]
    tok = after_key[0][1] if after_key else (_nearest(toks, key_pos) if toks else "")
    if tok and "token=" in tok and "&token=" not in url:
        url = url + tok
    for old, new in hosts.items():
        url = url.replace(old, new)

    m = RE_M.search(url)
    if m:
        media_id = m.group(1)
    else:
        idx = RE_IDX.search(url)
        enc = re.search(r"encfilekey=([^&]+)", url)
        media_id = (enc.group(1)[:20] if enc else url[:20]) + (idx.group(1) if idx else "")

    desc = _nearest([(x.start(), x.group(1)) for x in pats["title"].finditer(txt)], key_pos)
    nick = _nearest([(x.start(), x.group(1)) for x in pats["author"].finditer(txt)], key_pos)
    dur = _nearest([(x.start(), x.group(1)) for x in pats["duration"].finditer(txt)], key_pos)
    cover = _nearest([(x.start(), x.group(1)) for x in pats["cover"].finditer(txt)], key_pos)

    return MediaItem(
        media_id=media_id,
        url=url,
        decode_key=key,
        title=_clean_text(desc),
        author=_clean_text(nick),
        duration=int(dur) if dur.isdigit() else 0,
        cover_url=_clean_text(cover),
    )


def _parse(data: bytes, pos: int,
           pats: dict | None = None,
           win_bytes: int | None = None,
           hosts: dict | None = None) -> MediaItem | None:
    """UTF-16LE 编码的命中点（V8 堆里的 JS 字符串）。pats/win_bytes/hosts 省略时用默认值。"""
    pats = pats or _DEFAULT_PATS
    win_bytes = win_bytes or WIN_BYTES
    hosts = hosts or DEFAULT_HOSTS
    lo = max(0, pos - win_bytes)
    hi = min(len(data), pos + win_bytes)
    try:
        txt = data[lo:hi].decode("utf-16-le", "ignore")
    except Exception:  # noqa: BLE001
        return None
    return _parse_text(txt, (pos - lo) // 2, pats, hosts)


def _parse_ascii(data: bytes, pos: int,
                 pats: dict | None = None,
                 win_bytes: int | None = None,
                 hosts: dict | None = None) -> MediaItem | None:
    """UTF-8/ASCII 编码的命中点（Chromium 网络层缓存的原始响应字节）"""
    pats = pats or _DEFAULT_PATS
    win_bytes = win_bytes or WIN_BYTES
    hosts = hosts or DEFAULT_HOSTS
    lo = max(0, pos - win_bytes)
    hi = min(len(data), pos + win_bytes)
    try:
        txt = data[lo:hi].decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return None
    return _parse_text(txt, pos - lo, pats, hosts)


def _media_id_of(url: str) -> str:
    m = RE_M.search(url)
    if m:
        return m.group(1)
    idx = RE_IDX.search(url)
    enc = re.search(r"encfilekey=([^&]+)", url)
    return (enc.group(1)[:20] if enc else url[:20]) + (idx.group(1) if idx else "")


def _extract_enc(url: str) -> str:
    m = re.search(r"encfilekey=([^&]{16,160})", url)
    return m.group(1) if m else ""


def _url_at(data: bytes, pos: int) -> tuple[str, int]:
    """从 pos 处向前找 http 起点，向后取到分隔符，返回 (url, 结束位置)"""
    start = data.rfind(b"http", max(0, pos - 400), pos + 8)
    if start < 0:
        return "", pos
    i, n = pos, len(data)
    limit = min(n, start + 4096)
    seps = (0x2C, 0x22, 0x20, 0x0A, 0x0D, 0x00, 0x3B, 0x5D, 0x7D)  # , " space \n \r \0 ; ] }
    while i < limit and data[i] not in seps:
        i += 1
    return data[start:i].decode("ascii", "ignore"), i


def _collect_meta(txt: str, id_meta: dict[str, tuple[str, str]]) -> bool:
    """
    从 feed 缓存的 JSON 文本里收集 feedId -> (作者, 标题)。

    同一个窗口可能包含多个对象；"id" 在 "nickname" 之前、"description" 在之后，
    所以以 nickname 位置为锚，向前找最近的 id、向后找最近的 description。
    """
    hit = False
    nicks = [(m.start(), m.group(1)) for m in RE_META_NICK.finditer(txt)]
    if not nicks:
        return False
    ids = [(m.start(), m.group(1)) for m in RE_META_ID.finditer(txt)]
    if not ids:
        return False
    descs = [(m.start(), m.group(1)) for m in RE_META_DESC.finditer(txt)]
    ms = [(m.start(), m.group(1)) for m in RE_MEDIA_M.finditer(txt)]
    for pos, nick in nicks:
        ids_before = [i for i in ids if i[0] < pos]
        if not ids_before:
            continue
        fid = ids_before[-1][1]
        meta = None
        if fid in id_meta:
            meta = id_meta[fid]
        else:
            desc_after = [d for d in descs if d[0] > pos and d[0] - pos < 4000]
            desc = desc_after[0][1] if desc_after else ""
            meta = (_clean_text(nick), _clean_text(desc))
            id_meta[fid] = meta
            hit = True
        # 同一对象里的 media url 带 m=<32hex>，用它能直接把标题关联到作品
        if meta and meta[1]:
            for mpos, mid in ms:
                if pos < mpos < pos + 8000:
                    if mid not in _MEDIA_META:
                        _MEDIA_META[mid] = meta
                    break
    return hit


def _collect_flow(data: bytes, pos: int,
                  flow_keys: dict[str, str],
                  full_urls: dict[str, str],
                  flow_feed: dict[str, str],
                  flow_ts: dict[str, float] | None = None) -> None:
    """
    从遥测日志/网络缓存里收集两类信息，按 encfilekey 关联：

      1) 掩码日志：<id>,<url 被截断>,<decodeKey>,<...>,[v1.2.61][Flow][timestamp:...]
         —— URL 不可用，但 encfilekey 与 decodeKey 完整
      2) 播放器/网络层里的完整地址：...&encfilekey=xxx&...&token=...
         —— 有 token，可直接下载

    只有两者都齐的条目才可能被解析成作品（见 scan_once 末尾的关联）。
    """
    url, end = _url_at(data, pos)
    if "/251/20302/stodownload?" not in url:
        return
    enc = _extract_enc(url)
    if not enc:
        return

    if "&token=" in url and "&basedata=" in url:
        # 完整可下载地址，留最长的那份
        if len(url) > len(full_urls.get(enc, "")):
            full_urls[enc] = url
        return

    # 掩码日志：URL 后面紧跟 ",<decodeKey>,"
    m = re.match(rb",(\d{1,20}),", data[end:end + 40])
    if not m:
        return
    key = m.group(1).decode("ascii")
    if len(key) < 6 or not key.strip("0"):
        return
    ts_m = re.search(rb"\[timestamp:(\d{10,13})\]", data[end:end + 800])
    if ts_m:
        ts = int(ts_m.group(1))
        if ts > 10 ** 12:
            ts //= 1000
        if time.time() - ts > FLOW_MAX_AGE_SEC:
            return
        if flow_ts is not None:
            flow_ts[enc] = max(flow_ts.get(enc, 0.0), float(ts))
    flow_keys[enc] = key
    # 日志行开头是 feedId（与 feed 缓存的键一致），用于关联标题/作者
    before = data[max(0, pos - 400):pos]
    fid = RE_FEED_ID.search(before)
    if fid:
        flow_feed[enc] = fid.group(1).decode("ascii")


def _score(item: MediaItem) -> tuple:
    """元数据完整度，用于同一作品的多来源合并时择优"""
    return (bool(item.title), bool(item.author), bool(item.cover_url),
            item.duration > 0)


def _all_regions(handle, max_bytes: int | None = None):
    """
    枚举可读的私有内存区域（堆），并把地址相邻的区域合并成一次读。

    - 相邻合并：小区域非常多（实测 8000+ 个），逐个 ReadProcessMemory 的系统调用
      开销比数据量还大；合并后调用次数降一个数量级。
    - max_bytes：跳过超过该大小的区域。实测有内容的区域中位数只有 0.7MB，
      几十 MB 的大块基本是视频分片/大堆，扫描它纯属浪费。
    """
    from .memory import MBI, ctypes
    addr = 0
    mbi = MBI()
    cur_start = -1
    cur_end = -1

    def _flush():
        return (cur_start, cur_end - cur_start) if cur_start >= 0 else None

    while addr < 0x7FFFFFFF0000:
        if not k32.VirtualQueryEx(handle, ctypes.c_void_p(addr),
                                  ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        size = mbi.RegionSize or 0x1000
        readable = (mbi.State == MEM_COMMIT and not (mbi.Protect & PAGE_GUARD)
                    and (mbi.Protect & 0xFF) in (0x04, 0x40, 0x80))
        if readable and mbi.Type == MEM_PRIVATE:
            if max_bytes is not None and size > max_bytes:
                out = _flush()
                if out:
                    yield out
                cur_start = cur_end = -1
            elif cur_start >= 0 and addr == cur_end:
                cur_end += size
            else:
                out = _flush()
                if out:
                    yield out
                cur_start, cur_end = addr, addr + size
        else:
            out = _flush()
            if out:
                yield out
            cur_start = cur_end = -1
        addr += size
    out = _flush()
    if out:
        yield out




# ---------------------------------------------------------------------------
# 扫描：串行 + 热区增量
#
# 全量扫描要读 2.4GB 内存（约 4 秒），不可能每 3 秒做一次。
# 做法是记住"上次真正命中过的内存区域"（热区，通常只有几 MB ~ 几十 MB），
# 平时只重读热区（约 0.1~0.5 秒），每 FULL_SCAN_INTERVAL 秒才做一次全量刷新。
# 新播放的视频会写进同样的日志缓冲区（热区），所以增量扫描能立刻发现。
# ---------------------------------------------------------------------------

_HOT: dict[int, list[tuple[int, int]]] = {}
_KNOWN: dict[int, dict[int, int]] = {}
_BIG_DONE: set[int] = set()   # 已对哪些进程做过"大区域分类"
FULL_SCAN_INTERVAL = 300.0
# 全量扫描时跳过超过该大小的内存区域：实测有内容的区域中位数仅 0.7MB，
# 几十 MB 的大块基本都是视频分片缓冲区，读它只会拖慢扫描。
MAX_FULL_REGION_BYTES = 8 << 20

# 标题/作者缓存：feedId -> (作者, 标题)，由后台 refresh_meta() 静默补全
_META_HOT: dict[int, list[tuple[int, int]]] = {}
_ID_META: dict[str, tuple[str, str]] = {}
_MEDIA_META: dict[str, tuple[str, str]] = {}   # media_id(m 参数) -> (作者, 标题)
_ID_META_TS = 0.0
RE_MEDIA_M = re.compile(r'[?&]m=([0-9a-f]{32})')
_last_full_ts = 0.0


def _quick_regions(handle, pid: int) -> tuple[list[tuple[int, int]], dict[int, int]]:
    """
    增量扫描要读的区域 = 热区 + 新出现/变大的区域。

    新播放的视频数据往往写进新分配的缓冲区；只看热区会漏，
    所以用 VirtualQueryEx（很便宜）找出"上次没见过或变大了"的区域补扫。
    对变大的区域只重扫尾部（新数据通常追加在末尾），避免整块重读。
    返回 (要扫的区域, 当前区域表)，一次枚举同时得到两者。
    """
    known = _KNOWN.get(pid) or {}
    regions: list[tuple[int, int]] = list(_HOT.get(pid) or [])
    current: dict[int, int] = {}
    overlay = 512 << 10       # 变大区域向前多看 512KB
    extra_bytes = 0
    cap = 256 << 20           # 单进程补扫上限 256MB，防止一次读太多
    for addr, size in _all_regions(handle):
        current[addr] = size
        prev = known.get(addr)
        if prev is None:
            if extra_bytes + size <= cap:
                regions.append((addr, size))
                extra_bytes += size
        elif size > prev:
            start = addr + max(0, prev - overlay)
            length = addr + size - start
            if extra_bytes + length <= cap:
                regions.append((start, length))
                extra_bytes += length
        elif size < prev:
            regions.append((addr, size))
    return regions, current


def _scan_regions(handle, regions, pats, win_bytes, hosts,
                  found, flow_keys, full_urls, flow_feed, id_meta,
                  meta_hot: list | None = None,
                  flow_ts: dict[str, float] | None = None) -> list[tuple[int, int]]:
    """扫描给定区域，返回其中真正出现过内容的区域（热区）"""
    hot: list[tuple[int, int]] = []
    for addr, size in regions:
        hit = False
        for _base, data in _iter_chunks(handle, addr, size):
            # JSON 两种编码：V8 堆(UTF-16) + 网络缓存(UTF-8)
            for needle, parser in ((NEEDLE_UTF16, _parse),
                                   (NEEDLE_ASCII, _parse_ascii)):
                p = data.find(needle)
                while p >= 0:
                    item = parser(data, p, pats, win_bytes, hosts)
                    if item:
                        hit = True
                        prev = found.get(item.media_id)
                        if prev is None or _score(item) > _score(prev):
                            found[item.media_id] = item
                    p = data.find(needle, p + len(needle))
            # 遥测日志(给 key) + 完整地址(给 token)，按 encfilekey 关联
            p = data.find(NEEDLE_FLOW)
            while p >= 0:
                before = (len(flow_keys), len(full_urls), len(flow_feed))
                _collect_flow(data, p, flow_keys, full_urls, flow_feed, flow_ts)
                if (len(flow_keys), len(full_urls), len(flow_feed)) != before:
                    hit = True
                p = data.find(NEEDLE_FLOW, p + len(NEEDLE_FLOW))
            # feed 缓存(给 标题/作者)：只有需要元数据时才解码（快扫跳过，保持 0.3 秒级）
            if id_meta is not None:
                meta_found = False
                if NEEDLE_META_UTF16 in data:
                    try:
                        meta_found = _collect_meta(
                            data.decode("utf-16-le", "ignore"), id_meta) or meta_found
                    except Exception:  # noqa: BLE001
                        pass
                if NEEDLE_META_ASCII in data:
                    try:
                        meta_found = _collect_meta(
                            data.decode("utf-8", "ignore"), id_meta) or meta_found
                    except Exception:  # noqa: BLE001
                        pass
                if meta_found and meta_hot is not None:
                    meta_hot.append((addr, size))
        if hit:
            hot.append((addr, size))
    return hot


def scan_once(include_wechat_main: bool = True,
              force_full: bool = False) -> list[MediaItem]:
    """
    扫一遍视频号相关进程，返回去重后的作品。

    force_full=True 时强制全量扫描（界面上的「刷新」按钮会用它）。
    平时调用走增量：只重读热区，速度比全量快一个数量级。
    """
    global _last_full_ts
    now = time.time()
    full = force_full or (now - _last_full_ts >= FULL_SCAN_INTERVAL) or not _HOT

    pats, win_bytes, hosts = current_rules()
    found: dict[str, MediaItem] = {}
    flow_keys: dict[str, str] = {}
    full_urls: dict[str, str] = {}
    flow_feed: dict[str, str] = {}      # encfilekey -> feedId
    flow_ts: dict[str, float] = {}      # encfilekey -> 最近一次播放时间戳（来自日志）
    # 快扫不解析标题（id_meta=None），标题由后台 refresh_meta() 补；
    # 全量扫描顺便把 feed 缓存区域收集进 _META_HOT。
    id_meta = _ID_META if full else None
    alive: set[int] = set()

    for pid, name in list_wechat_pids():
        low = name.lower()
        if not (low.startswith("wechatappex") or (include_wechat_main and low.startswith("weixin"))):
            continue
        alive.add(pid)
        handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not handle:
            continue
        try:
            if full or pid not in _KNOWN:
                # 全量（或第一次见到的进程）：小区域全扫 + 大区域分类
                all_regions = list(_all_regions(handle))
                _KNOWN[pid] = {a: s for a, s in all_regions}
                small = [(a, s) for a, s in all_regions if s <= MAX_FULL_REGION_BYTES]
                big_hot = [(a, s) for a, s in (_HOT.get(pid) or [])
                           if s > MAX_FULL_REGION_BYTES]
                classify = pid not in _BIG_DONE
                if classify:
                    big = [(a, s) for a, s in all_regions if s > MAX_FULL_REGION_BYTES]
                    _BIG_DONE.add(pid)
                    scan_list = small + big
                else:
                    scan_list = small + big_hot
                hots: list = []
                hot = _scan_regions(handle, scan_list, pats, win_bytes, hosts,
                                    found, flow_keys, full_urls, flow_feed, id_meta,
                                    hots, flow_ts)
                _HOT[pid] = hot
                if hots:
                    _META_HOT[pid] = hots
            else:
                regions, current = _quick_regions(handle, pid)
                if regions:
                    hit = _scan_regions(handle, regions, pats, win_bytes, hosts,
                                        found, flow_keys, full_urls, flow_feed, id_meta,
                                        None, flow_ts)
                    if hit:
                        merged = {(a, s) for a, s in (_HOT.get(pid) or [])}
                        merged.update(hit)
                        _HOT[pid] = list(merged)
                _KNOWN[pid] = current
        finally:
            k32.CloseHandle(handle)

    if full:
        _last_full_ts = now
    for pid in [p for p in _HOT if p not in alive]:
        _HOT.pop(pid, None)
        _KNOWN.pop(pid, None)
        _META_HOT.pop(pid, None)
        _BIG_DONE.discard(pid)

    # 原生链路：只有 key 和完整地址都齐的条目才能下载
    for enc, key in flow_keys.items():
        url = full_urls.get(enc)
        if not url:
            continue
        mid = _media_id_of(url)
        author, title = "", ""
        fid = flow_feed.get(enc, "")
        meta = _MEDIA_META.get(mid)
        if meta is None and fid and fid in _ID_META:
            meta = _ID_META[fid]
        if meta:
            author, title = meta
        if not title:
            title = "视频号作品 " + time.strftime("%H:%M:%S", time.localtime())
        item = MediaItem(media_id=mid, url=url, decode_key=key, feed_id=fid,
                         title=title[:200], author=author[:60],
                         discovered=flow_ts.get(enc) or time.time())
        prev = found.get(mid)
        if prev is None or _score(item) > _score(prev):
            found[mid] = item
    return list(found.values())


def _meta_regions_for(handle, pid: int) -> list[tuple[int, int]]:
    """元数据扫描区域：优先用全量扫描时收集的 feed 缓存区域，否则退化为扫描小区域。
    总量限制在 48MB 以内，避免补标题拖慢后台。"""
    regions = list(_META_HOT.get(pid) or _all_regions(handle, MAX_FULL_REGION_BYTES))
    regions.sort(key=lambda r: r[1])
    out: list[tuple[int, int]] = []
    total = 0
    for region in regions:
        if total + region[1] > 48 << 20:
            break
        out.append(region)
        total += region[1]
    return out


def refresh_meta(min_interval: float = 30.0, force: bool = False) -> dict:
    """
    后台静默补全标题/作者：只扫 feed 缓存所在的那几个内存区域（通常几 MB），
    比全量扫描快得多。返回 feedId -> (作者, 标题) 缓存。
    """
    global _ID_META_TS
    now = time.time()
    if not force and _ID_META and now - _ID_META_TS < min_interval:
        return _ID_META
    for pid, name in list_wechat_pids():
        low = name.lower()
        if not (low.startswith("wechatappex") or low.startswith("weixin")):
            continue
        handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not handle:
            continue
        try:
            regions = _meta_regions_for(handle, pid)
            if not regions:
                continue
            meta_hot: list = []
            for addr, size in regions:
                for _base, data in _iter_chunks(handle, addr, size):
                    found_meta = False
                    if NEEDLE_META_UTF16 in data:
                        try:
                            found_meta = _collect_meta(
                                data.decode("utf-16-le", "ignore"), _ID_META) or found_meta
                        except Exception:  # noqa: BLE001
                            pass
                    if NEEDLE_META_ASCII in data:
                        try:
                            found_meta = _collect_meta(
                                data.decode("utf-8", "ignore"), _ID_META) or found_meta
                        except Exception:  # noqa: BLE001
                            pass
                    if found_meta:
                        meta_hot.append((addr, size))
            if meta_hot:
                _META_HOT[pid] = meta_hot
        finally:
            k32.CloseHandle(handle)
    _ID_META_TS = now
    return _ID_META
