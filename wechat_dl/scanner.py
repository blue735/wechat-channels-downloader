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

import bisect
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .memory import (MEM_COMMIT, PAGE_GUARD, PROCESS_QUERY_INFORMATION,
                     PROCESS_VM_READ, _iter_chunks, k32, list_wechat_pids)
from .metaindex import GLOBAL as _META_INDEX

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
# v2.8 T2.1：转义一层的 JSON（\"nickname\"，UTF-8/JS 源码里常见）也要能被发现并解码
NEEDLE_META_ESC_ASCII = b'\\"nickname\\"'
RE_META_ID = re.compile(r'"id"\s*:\s*"(\d{15,25})"')
RE_META_NICK = re.compile(r'"nickname"\s*:\s*"((?:[^"\\]|\\.){0,80})"')
RE_META_DESC = re.compile(r'"description"\s*:\s*"((?:[^"\\]|\\.){0,20000})"')
# 转义一层的 JSON（反斜杠+引号）：成对还原 \" -> "、\\ -> \（见 _normalize_json_text）
RE_JSON_ESCAPE = re.compile(r'\\(["\\])')
# 元数据对象窗口（字符）："id" 允许在 nickname 前后 20k 内、description 在后 4k 内、
# "m=" media_id 归属离它最近的 nickname（同样 20k 窗口）。
META_ID_RADIUS = 20000
META_DESC_RADIUS = 4000
META_MEDIA_RADIUS = 20000
RE_FEED_ID = re.compile(rb"(\d{15,25}),\s*https?://")
# v2.9：遥测日志里的客户端视频号 bundle 版本标签（如 [v1.2.61]），只做标签统计
RE_FLOW_VERSION = re.compile(rb"\[v(\d+\.\d+\.\d+)\]")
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

# 文件名模板占位符（v2.7）：只识别下列名字，其它 {xxx} 渲染时原样保留
TEMPLATE_FIELDS = ("author", "title", "dur", "date", "time", "feed_id", "media_id8")
RE_TEMPLATE_FIELD = re.compile(r"\{([A-Za-z0-9_]+)\}")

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
    error_kind: str = ""       # 失败分类（errors.KIND_*，空=未分类/旧记录）
    title_source: str = ""     # v2.8：标题来源 json/media/feed/cache/proto，空=无标题

    # ---- 归档文件名 ----

    def _legacy_safe_name(self) -> str:
        """v2.6 的命名规则：作者_标题_时长（空值兜底中文）"""
        author = BAD_CHARS.sub("_", self.author)[:24] or "未知作者"
        title = BAD_CHARS.sub("_", self.title)[:40] or "无标题"
        dur = f"{self.duration}s" if self.duration else ""
        return "_".join(x for x in (author, title, dur) if x)

    def _template_value(self, name: str) -> str:
        """渲染单个占位符的值（非法字符已替换、作者/标题已截断）。"""
        if name == "author":
            return BAD_CHARS.sub("_", (self.author or "").strip())[:24]
        if name == "title":
            return BAD_CHARS.sub("_", (self.title or "").strip())[:40]
        if name == "dur":
            return f"{self.duration}s" if self.duration else ""
        if name == "feed_id":
            return BAD_CHARS.sub("_", (self.feed_id or "").strip())
        if name == "media_id8":
            return (self.media_id or "")[:8]
        if name in ("date", "time"):
            try:
                stamp = float(self.discovered)
            except (TypeError, ValueError):
                stamp = time.time()
            try:
                local = time.localtime(stamp)
            except (OSError, OverflowError, ValueError):
                local = time.localtime()
            return time.strftime("%Y%m%d" if name == "date" else "%H%M%S", local)
        return ""

    def safe_name(self, template: str = "") -> str:
        """生成归档文件名（不含扩展名）。

        template 为空 → 沿用旧行为：作者_标题_时长（空值兜底“未知作者/无标题”）。
        否则按模板渲染，支持 {author} {title} {dur} {date} {time}
        {feed_id} {media_id8}；未知占位符原样保留；某段为空时该段省略；
        渲染结果为空时回退旧命名。
        """
        raw = template if isinstance(template, str) else ""
        if not raw.strip():
            return self._legacy_safe_name()

        def _sub(match: "re.Match") -> str:
            name = match.group(1)
            if name not in TEMPLATE_FIELDS:
                return match.group(0)      # 未知占位符原样保留
            return self._template_value(name)

        rendered = RE_TEMPLATE_FIELD.sub(_sub, raw)
        rendered = BAD_CHARS.sub("_", rendered)     # 模板本身携带的非法字符
        rendered = re.sub(r"_+", "_", rendered)     # 空值留下的连续下划线合并
        rendered = re.sub(r"[ \t]{2,}", " ", rendered)
        rendered = rendered.strip().strip("_").strip()
        return rendered or self._legacy_safe_name()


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

    item = MediaItem(
        media_id=media_id,
        url=url,
        decode_key=key,
        title=_clean_text(desc),
        author=_clean_text(nick),
        duration=int(dur) if dur.isdigit() else 0,
        cover_url=_clean_text(cover),
    )
    # v2.8 T2.4 反向登记：JSON 直读路径已经拿到 (author, title, media_id)，
    # 条目构建后做一次 O(1) 登记即可，不重新解析大文本；原生链路之后可按 m= 复用。
    if item.title or item.author:
        try:
            _META_INDEX.add(media_ids=(item.media_id,), author=item.author,
                            title=item.title, source="json")
            if item.title:
                item.title_source = "json"
        except Exception:  # noqa: BLE001 - 登记失败不影响解析
            pass
    return item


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


def _normalize_json_text(txt: str) -> str:
    """
    把内存里"转义一层的 JSON"归一成普通 JSON 文本（T2.1）。

    微信 WebView 内存里的部分 feed 缓存是 JSON 字符串常量，真实内容是
    ``{\\"id\\":\\"123\\",\\"nickname\\":\\"作者\\"}``：反斜杠+引号（Python 源码里写作 ``\\\\\\"``）。
    本函数把 ``\\"`` 还原成 ``"``、把 ``\\\\`` 还原成 ``\\``；从左到右成对处理，
    因此 ``\\\\\\"``（转义反斜杠 + 转义引号）会正确变成 ``\\"``，不会把 JSON 内部的
    转义引号误当成结构引号（T2.1 边界）。
    非字符串/空串原样返回；任何异常都吞掉并返回原文。
    """
    try:
        if not isinstance(txt, str) or not txt or "\\" not in txt:
            return txt
        return RE_JSON_ESCAPE.sub(r"\1", txt)
    except Exception:  # noqa: BLE001 - 归一化失败不能影响扫描
        return txt


def _nearest_pos(pos_list: list[int], pos: int, radius: int) -> int:
    """在有序位置表里找离 pos 最近的下标；距离超过 radius 返回 -1。"""
    if not pos_list:
        return -1
    idx = bisect.bisect_left(pos_list, pos)
    best = -1
    best_dist = radius + 1
    for cand in (idx - 1, idx):
        if 0 <= cand < len(pos_list):
            dist = abs(pos_list[cand] - pos)
            if dist < best_dist:
                best_dist = dist
                best = cand
    return best if best_dist <= radius else -1


def _nearest_value(pairs: list[tuple[int, str]], pos: int) -> str:
    """在 [(位置, 值)] 里取离 pos 最近（绝对值）的值。"""
    if not pairs:
        return ""
    best = min(pairs, key=lambda item: abs(item[0] - pos))
    return best[1]


def _object_window(txt: str, pos: int,
                   back: int = 60000, forward: int = 200000) -> tuple[int, int]:
    """
    找出包含 pos 的最内层 JSON 对象 `{...}` 的起止下标（括号匹配、跳过字符串）。

    对抗审查 A1/A2 的根因：靠"距离最近"猜归属，缺 description 或字段顺序反转时
    会把上一个/下一个对象的字段配错。改为按**对象边界**归属：同名对象内的字段
    才是同一作品的。文本被截断（括号不闭合）时退化为 pos 附近的窗口，
    至少不会跨到很远的对象。
    """
    n = len(txt)
    start = max(0, pos - back)
    limit = min(n, pos + forward)
    stack: list[int] = []
    in_str = False
    esc = False
    target = -1
    depth_at_target = 0
    i = start
    while i < limit:
        ch = txt[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                stack.append(i)
            elif ch == "}":
                if stack:
                    stack.pop()
                    if target >= 0 and len(stack) < depth_at_target:
                        return target, i
        if i == pos and stack:
            target = stack[-1]
            depth_at_target = len(stack)
        i += 1
    if target >= 0:
        return target, limit - 1
    return start, limit - 1


def _iter_meta_objects_plain(txt: str, stats: dict | None = None):
    """
    对普通 JSON 文本做**对象边界**切分（对抗审查 A1/A2 修正版）。

    以每个 "nickname" 为锚点，找到它所在的最内层 `{...}` 对象，然后只在该对象
    范围内取 id / description / m=（url、thumb_url、coverUrl 都算），
    因此不会把相邻作品的标题/媒体配错。文本截断（括号不闭合）时退化为附近窗口。

    v2.9：stats 非 None 时，在**同一个 finditer 循环**里累加 nick_seen，
    不为了计数再做一次全量正则扫描。
    """
    seen: set[tuple[int, int]] = set()
    for match in RE_META_NICK.finditer(txt):
        if stats is not None:
            stats["nick_seen"] = stats.get("nick_seen", 0) + 1
        pos = match.start()
        start, end = _object_window(txt, pos)
        if (start, pos) in seen:
            continue
        seen.add((start, pos))
        seg = txt[start:end + 1]
        local = pos - start
        ids = [(m.start(), m.group(1)) for m in RE_META_ID.finditer(seg)]
        descs = [(m.start(), m.group(1)) for m in RE_META_DESC.finditer(seg)]
        media_ids: list[str] = []
        for m in RE_MEDIA_M.finditer(seg):
            mid = m.group(1)
            if mid and mid not in media_ids:
                media_ids.append(mid)
        yield (_nearest_value(ids, local), match.group(1),
               _nearest_value(descs, local), tuple(media_ids), "json")


def _iter_meta_objects(txt: str, stats: dict | None = None):
    """
    从 feed 缓存文本里逐个产出元数据对象（T2.2）。

    产出 ``(feed_id, nickname, description, media_ids, source)``：

    * feed_id：离 nickname 最近、且距离 ≤ META_ID_RADIUS 的 "id"（**前后都算**，T2.2）；
    * description：nickname 之后 META_DESC_RADIUS 内最近的 "description"，可缺失；
    * media_ids：归属该对象的窗口内所有 ``[?&]m=<32hex>``（url/thumb_url/coverUrl 都算），
      同一 (feed_id, m) 只产出一次；
    * source：固定 "json"（预留 media/proto 来源同构接入）。

    文本既可以是普通 JSON，也可以是内存里转义一层的 JSON。检测到转义锚点
    （``\\"nickname\\"``）时先归一化再解析；若归一化后一个对象都解析不出来（极少见），
    自动回退原文再试一遍，保证异常输入不抛异常、也不破坏正常 JSON。

    源文本里可能有重复对象（内存里同一段 JSON 被复制多份），这里按
    (feed_id, nickname, media_ids) 去重，同一 (feed_id, m) 只产出一次。

    v2.9：stats 非 None 时把 nickname 出现次数累加到 stats["nick_seen"]；
    回退重试那一遍不重复计数。
    """
    if not isinstance(txt, str) or not txt:
        return
    text = txt
    if '\\"nickname\\"' in txt:      # 只有确实存在转义锚点时才归一化，避免破坏正常 JSON
        try:
            normalized = _normalize_json_text(txt)
        except Exception:  # noqa: BLE001
            normalized = txt
        if normalized and normalized != txt:
            text = normalized

    seen: set[tuple] = set()

    def _dedup(source: str, count_nick: bool = True):
        for obj in _iter_meta_objects_plain(
                source, stats if count_nick else None):
            key = (obj[0], obj[1], obj[3], obj[2])   # 含 description：同键不同标题也要让后到的进入索引（可纠正）
            if key in seen:
                continue
            seen.add(key)
            yield obj

    produced = False
    try:
        for obj in _dedup(text):
            produced = True
            yield obj
    except Exception:  # noqa: BLE001 - 解析异常不影响已产出的对象
        return
    if not produced and text is not txt:
        # 归一化把文本弄坏了（极少见）：回退原文再试一遍（不重复统计 nick_seen）
        try:
            for obj in _dedup(txt, False):
                yield obj
        except Exception:  # noqa: BLE001
            return


def _collect_meta(txt: str, id_meta: dict[str, tuple[str, str]] | None,
                  stats: dict | None = None) -> bool:
    """
    从 feed 缓存的 JSON 文本里收集 feedId / media_id -> (作者, 标题)（T2.3）。

    兼容旧语义：
      * 返回"是否有新增"；
      * 同时写入传入的 id_meta（通常是 _ID_META，即 _META_INDEX.by_feed），
        传入其它 dict 时也照写，旧代码/脚本可直接读；
      * 所有新增统一走 _META_INDEX.add(source="json")，by_feed/by_media 双索引一起维护。

    v2.9：stats 非 None 时累加 stats["nick_seen"]（复用 _iter_meta_objects 的
    nickname finditer 循环，不额外扫描一遍正则）。
    """
    hit = False
    try:
        objects = _iter_meta_objects(txt, stats=stats)
        while True:
            try:
                fid, nick, desc, media_ids, source = next(objects)
            except StopIteration:
                break
            except Exception:  # noqa: BLE001 - 单个对象异常不影响其它对象
                break
            author = _clean_text(nick)
            title = _clean_text(desc)
            if _META_INDEX.add(feed_id=fid, media_ids=media_ids, author=author,
                               title=title, source=source):
                hit = True
            if id_meta is not None and fid:
                old = id_meta.get(fid)
                if old is None or (not old[1] and title):
                    id_meta[fid] = (author, title)
                    if old is None:
                        hit = True
    except Exception:  # noqa: BLE001 - 元数据收集绝不影响主扫描
        return hit
    return hit


def _collect_flow(data: bytes, pos: int,
                  flow_keys: dict[str, str],
                  full_urls: dict[str, str],
                  flow_feed: dict[str, str],
                  flow_ts: dict[str, float] | None = None,
                  stats: dict | None = None) -> None:
    """
    从遥测日志/网络缓存里收集两类信息，按 encfilekey 关联：

      1) 掩码日志：<id>,<url 被截断>,<decodeKey>,<...>,[v1.2.61][Flow][timestamp:...]
         —— URL 不可用，但 encfilekey 与 decodeKey 完整
      2) 播放器/网络层里的完整地址：...&encfilekey=xxx&...&token=...
         —— 有 token，可直接下载

    只有两者都齐的条目才可能被解析成作品（见 scan_once 末尾的关联）。

    v2.9：stats 非 None 时顺带把日志里的 bundle 版本标签（[v1.2.61]）收集进
    stats["bundle_versions"]（set 去重）；现有配对/地址/feed/时间戳逻辑不变。
    """
    url, end = _url_at(data, pos)
    if "/251/20302/stodownload?" not in url:
        return
    enc = _extract_enc(url)
    if not enc:
        return

    # v2.9 数据形状统计：客户端 bundle 版本只作标签，不参与任何判定；
    # 只在命中点附近的小窗口里 findall，不额外遍历数据。
    if stats is not None:
        try:
            lo = max(0, pos - 200)
            hi = max(end + 800, pos + 8)
            for version in RE_FLOW_VERSION.findall(data[lo:hi]):
                stats.setdefault("bundle_versions", set()).add(
                    "v" + version.decode("ascii", "ignore"))
        except Exception:  # noqa: BLE001 - 版本统计绝不影响扫描
            pass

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
# v2.8：改为统一由 metaindex.MetaIndex 持有；这里保留 dict 别名，旧代码/脚本照常可用。
_META_HOT: dict[int, list[tuple[int, int]]] = {}
_ID_META: dict[str, tuple[str, str]] = _META_INDEX.by_feed
_MEDIA_META: dict[str, tuple[str, str]] = _META_INDEX.by_media   # media_id(m 参数) -> (作者, 标题)
_ID_META_TS = 0.0
RE_MEDIA_M = re.compile(r'[?&]m=([0-9a-f]{32})')
_META_FULL_INTERVAL = 60.0     # T2.5：每 60 秒对 <8MB 小区域做一次全量元数据扫描
_META_FULL_BUDGET = 2.5        # T2.5：单次全量元数据扫描的时间预算（秒）；
                               # 留 0.5s 给进程枚举/读取抖动，保证端到端 ≤3s
_META_FULL_TS = 0.0            # 上次做小区域全量元数据扫描的时间
_META_PID_ROTATE = 0           # 全量扫描从第几个进程开始（预算有限时轮转，避免尾部进程饿死）
_last_full_ts = 0.0


def configure_meta_cache(data_dir) -> None:
    """把标题缓存绑定到 <data_dir>/meta_cache.json（由 app 在启动时调用）"""
    try:
        _META_INDEX.bind_cache(Path(data_dir) / "meta_cache.json")
        _META_INDEX.load()
    except Exception:  # noqa: BLE001 - 缓存失败不影响扫描
        pass


def save_meta_cache() -> None:
    """退出时落盘标题缓存（失败静默）"""
    try:
        _META_INDEX.save(force=True)
    except Exception:  # noqa: BLE001
        pass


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
                  flow_ts: dict[str, float] | None = None,
                  stats: dict | None = None) -> list[tuple[int, int]]:
    """扫描给定区域，返回其中真正出现过内容的区域（热区）。

    stats 为可选的可变计数 dict（由 _scan_once_impl 创建）：命中 decodeKey needle 时
    keys_seen +1，JSON 直读解析出条目时 json_items +1；只在现有命中循环里累加，
    不额外遍历数据。stats=None 时行为与之前完全一致。
    """
    hot: list[tuple[int, int]] = []
    for addr, size in regions:
        hit = False
        for _base, data in _iter_chunks(handle, addr, size):
            # JSON 两种编码：V8 堆(UTF-16) + 网络缓存(UTF-8)
            for needle, parser in ((NEEDLE_UTF16, _parse),
                                   (NEEDLE_ASCII, _parse_ascii)):
                p = data.find(needle)
                while p >= 0:
                    if stats is not None:
                        stats["keys_seen"] = stats.get("keys_seen", 0) + 1
                    item = parser(data, p, pats, win_bytes, hosts)
                    if item:
                        hit = True
                        if stats is not None:
                            stats["json_items"] = stats.get("json_items", 0) + 1
                        prev = found.get(item.media_id)
                        if prev is None or _score(item) > _score(prev):
                            found[item.media_id] = item
                    p = data.find(needle, p + len(needle))
            # 遥测日志(给 key) + 完整地址(给 token)，按 encfilekey 关联
            p = data.find(NEEDLE_FLOW)
            while p >= 0:
                before = (len(flow_keys), len(full_urls), len(flow_feed))
                _collect_flow(data, p, flow_keys, full_urls, flow_feed, flow_ts,
                              stats)
                if (len(flow_keys), len(full_urls), len(flow_feed)) != before:
                    hit = True
                p = data.find(NEEDLE_FLOW, p + len(NEEDLE_FLOW))
            # feed 缓存(给 标题/作者)：只有需要元数据时才解码（快扫跳过，保持 0.3 秒级）
            if id_meta is not None:
                meta_found = False
                if NEEDLE_META_UTF16 in data:
                    try:
                        meta_found = _collect_meta(
                            data.decode("utf-16-le", "ignore"), id_meta,
                            stats) or meta_found
                    except Exception:  # noqa: BLE001
                        pass
                if NEEDLE_META_ASCII in data or NEEDLE_META_ESC_ASCII in data:
                    try:
                        meta_found = _collect_meta(
                            data.decode("utf-8", "ignore"), id_meta,
                            stats) or meta_found
                    except Exception:  # noqa: BLE001
                        pass
                if meta_found and meta_hot is not None:
                    meta_hot.append((addr, size))
        if hit:
            hot.append((addr, size))
    return hot


_SCAN_LOCK = threading.Lock()          # 同一时刻只允许一个 scan_once（诊断/手动刷新/监听线程可能并发）
_LAST_RESULT: list = []                # 最近一次扫描结果（拿不到锁时的降级返回）

# ---------------------------------------------------------------------------
# v2.9.0：数据形状指标（health.ScanStats 的字段来源）
#
# 只记录"看到多少数据、配得上多少"，供 health.HealthRecorder 做抗更新自检；
# 不改变扫描策略/区域/热区/预算，也不额外遍历内存。_LAST_STATS 每次扫描结束时
# 整体替换（幂等完整快照），读者拿到的永远是某一次完整结果。
# ---------------------------------------------------------------------------
_LAST_STATS: dict = {}                 # 最近一次扫描的指标（字段见 _scan_once_impl 末尾）
_STATS_LOCK = threading.Lock()         # 保护 _LAST_STATS 快照的读/写；不阻塞正在进行的扫描

#: 指标字段（health.ScanStats 使用同名属性；测试用它对账）
_STATS_FIELDS = ("ts", "processes", "keys_seen", "urls_full", "paired",
                 "json_items", "native_total", "titled_native", "nick_seen",
                 "bundle_versions", "wx_version", "elapsed", "full")


def _store_last_stats(stats: dict) -> None:
    """整体替换最近一次指标快照（写指针是原子操作，另加锁保证一致性）。"""
    global _LAST_STATS
    with _STATS_LOCK:
        _LAST_STATS = stats


def _stats_snapshot() -> dict:
    """返回 _LAST_STATS 的浅拷贝；bundle_versions 统一成去重后的 list。"""
    with _STATS_LOCK:
        raw = _LAST_STATS
        data = dict(raw) if isinstance(raw, dict) else {}
    if not data:
        return {}                          # 尚未扫描过：与旧行为一致的空快照
    try:
        data["bundle_versions"] = sorted({str(v) for v in data.get("bundle_versions") or []})
    except (TypeError, ValueError):
        data["bundle_versions"] = []
    return data


def _mark_stats_error(message: str) -> None:
    """扫描失败：保留上一次指标，只附加 error 字段（不丢上一次的计数）。"""
    try:
        with _STATS_LOCK:
            prev = dict(_LAST_STATS) if isinstance(_LAST_STATS, dict) else {}
        prev["error"] = str(message)
        _store_last_stats(prev)
    except Exception:  # noqa: BLE001 - 统计失败绝不影响扫描
        pass


def last_scan_stats() -> dict:
    """
    返回最近一次扫描的"数据形状"指标（浅拷贝，调用方可随意修改，不影响内部）。

    字段与 health.ScanStats 一一对应：
    ts / processes / keys_seen / urls_full / paired / json_items / native_total /
    titled_native / nick_seen / bundle_versions / wx_version / elapsed / full。
    尚未扫描过时返回 {}；扫描失败时保留上一次指标并附加 error 字段。
    读取不会被正在进行的扫描阻塞（扫描结束时才整体替换快照）。
    """
    try:
        return _stats_snapshot()
    except Exception as exc:  # noqa: BLE001 - 统计读取异常降级为 error 字典
        try:
            with _STATS_LOCK:
                fallback = dict(_LAST_STATS) if isinstance(_LAST_STATS, dict) else {}
            fallback["error"] = "%s: %s" % (type(exc).__name__, exc)
            return fallback
        except Exception:  # noqa: BLE001
            return {"error": "%s: %s" % (type(exc).__name__, exc)}


def _cached_wx_version_safe() -> str:
    """读取微信 exe 版本（仅作标签记录）；.winver 缺失/读取失败时返回 ""。"""
    try:
        from .winver import cached_wx_version
        value = cached_wx_version()
        return str(value or "")
    except Exception:  # noqa: BLE001 - 版本只是标签，绝不能影响扫描
        return ""


def scan_once(include_wechat_main: bool = True,
              force_full: bool = False) -> list[MediaItem]:
    """
    （并发保护入口，实现见 _scan_once_impl）

    诊断线程、手动刷新线程与监听线程可能同时调用扫描；扫描器内部有模块级缓存
    （_HOT/_KNOWN/_ID_META 等），并发进入会在迭代中抛
    "dictionary changed size during iteration" 并丢掉整轮结果。
    这里用锁串行化：等锁最多 20 秒，超时则返回上一轮结果。
    """
    global _LAST_RESULT
    if not _SCAN_LOCK.acquire(timeout=20.0):
        # 扫描被占用：保留上一次指标，只标注本次未能执行的原因（不改变返回语义）
        _mark_stats_error("scan_busy")
        return list(_LAST_RESULT)
    try:
        items = _scan_once_impl(include_wechat_main, force_full)
        _LAST_RESULT = items
        return items
    except Exception as exc:  # noqa: BLE001 - 保留上一次指标并附加错误原因，异常照常上抛
        _mark_stats_error("%s: %s" % (type(exc).__name__, exc))
        raise
    finally:
        _SCAN_LOCK.release()


def _scan_once_impl(include_wechat_main: bool = True,
                    force_full: bool = False) -> list[MediaItem]:
    """
    扫一遍视频号相关进程，返回去重后的作品。

    force_full=True 时强制全量扫描（界面上的「刷新」按钮会用它）。
    平时调用走增量：只重读热区，速度比全量快一个数量级。
    """
    global _last_full_ts
    t0 = time.monotonic()              # v2.9：完整 scan 耗时（含指标组装）起点
    now = time.time()
    full = force_full or (now - _last_full_ts >= FULL_SCAN_INTERVAL) or not _HOT

    # v2.9 数据形状指标：只做计数累加，不收集任何标题/URL/token 内容。
    stats: dict = {
        "keys_seen": 0,
        "json_items": 0,
        "nick_seen": 0,
        "bundle_versions": set(),
    }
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
                                    hots, flow_ts, stats)
                _HOT[pid] = hot
                if hots:
                    _META_HOT[pid] = hots
            else:
                regions, current = _quick_regions(handle, pid)
                if regions:
                    hit = _scan_regions(handle, regions, pats, win_bytes, hosts,
                                        found, flow_keys, full_urls, flow_feed, id_meta,
                                        None, flow_ts, stats)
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
    native_total = 0
    titled_native = 0
    for enc, key in flow_keys.items():
        url = full_urls.get(enc)
        if not url:
            continue
        mid = _media_id_of(url)
        fid = flow_feed.get(enc, "")
        author, title, source = _META_INDEX.lookup(fid, mid)
        if not title:
            title = "视频号作品 " + time.strftime("%H:%M:%S", time.localtime())
            source = ""
        item = MediaItem(media_id=mid, url=url, decode_key=key, feed_id=fid,
                         title=title[:200], author=author[:60],
                         title_source=source,
                         discovered=flow_ts.get(enc) or time.time())
        # v2.9 数据形状统计：配对成功/原生条目数，以及其中标题是否真实（非占位）
        native_total += 1
        if item.title and (item.title_source
                           or not item.title.startswith("视频号作品 ")):
            titled_native += 1
        prev = found.get(mid)
        if prev is None or _score(item) > _score(prev):
            found[mid] = item

    # v2.9：组装本次扫描的数据形状快照（health.ScanStats 直接消费；不含标题/URL/token）
    _store_last_stats({
        "ts": time.time(),
        "processes": len(alive),
        "keys_seen": int(stats.get("keys_seen") or 0),
        "urls_full": len(full_urls),
        "paired": native_total,          # key<->完整地址配对成功数
        "json_items": int(stats.get("json_items") or 0),
        "native_total": native_total,
        "titled_native": titled_native,
        "nick_seen": int(stats.get("nick_seen") or 0),
        "bundle_versions": sorted(set(stats.get("bundle_versions") or ())),
        "wx_version": _cached_wx_version_safe(),
        "elapsed": round(time.monotonic() - t0, 3),
        "full": bool(full),
    })
    return list(found.values())


def _limit_meta_regions(regions, max_total: int) -> list[tuple[int, int]]:
    """按区域从小到大取，总字节数不超过 max_total（小区域内容密度高，优先扫）。"""
    out: list[tuple[int, int]] = []
    total = 0
    for region in sorted(regions, key=lambda r: r[1]):
        if total + region[1] > max_total:
            break
        out.append(region)
        total += region[1]
    return out


def _meta_regions_for(handle, pid: int, full: bool = False) -> list[tuple[int, int]]:
    """元数据扫描区域。

    * 普通调用：优先用全量扫描时收集的 _META_HOT 热区，否则退化为扫描 ≤8MB 小区域；
      总量限制在 48MB 以内，避免补标题拖慢后台。
    * full=True（T2.5，每 60 秒一次）：热区之外再补全部 ≤8MB 小区域，让新出现的
      微信进程 / 新写入的 feed 缓存也能被扫到；总读取量交给调用方的
      _META_FULL_BUDGET 时间预算兜底。
    """
    hot = list(_META_HOT.get(pid) or [])
    if not full:
        regions = hot or list(_all_regions(handle, MAX_FULL_REGION_BYTES))
        return _limit_meta_regions(regions, 48 << 20)
    regions = _limit_meta_regions(hot, 48 << 20)
    seen = set(regions)
    for region in _limit_meta_regions(
            _all_regions(handle, MAX_FULL_REGION_BYTES), 128 << 20):
        if region not in seen:
            seen.add(region)
            regions.append(region)
    return regions


def _scan_meta_regions(handle, regions, deadline: float | None = None) -> list[tuple[int, int]]:
    """扫给定区域里的 feed 缓存 JSON，返回本次真正命中元数据的区域（热区）。

    deadline 是 time.monotonic() 的截止时刻；到了立即收手，保证后台补标题不超预算。
    """
    hot: list[tuple[int, int]] = []
    for addr, size in regions:
        if deadline is not None and time.monotonic() >= deadline:
            break
        found = False
        for _base, data in _iter_chunks(handle, addr, size):
            if deadline is not None and time.monotonic() >= deadline:
                break
            if NEEDLE_META_UTF16 in data:
                try:
                    found = _collect_meta(
                        data.decode("utf-16-le", "ignore"), _ID_META) or found
                except Exception:  # noqa: BLE001
                    pass
            if NEEDLE_META_ASCII in data or NEEDLE_META_ESC_ASCII in data:
                try:
                    found = _collect_meta(
                        data.decode("utf-8", "ignore"), _ID_META) or found
                except Exception:  # noqa: BLE001
                    pass
        if found:
            hot.append((addr, size))
    return hot


_REFRESH_LOCK = threading.Lock()   # 同一时刻只允许一个补标题任务（扫描线程 + 右键补全可能并发）


def refresh_meta(min_interval: float = 30.0, force: bool = False) -> dict:
    """
    后台静默补全标题/作者（并发保护入口，具体实现见 _refresh_meta_impl）。

    同一时刻只允许一个补标题任务运行：
      - 非 force：拿不到锁就直接返回缓存，避免阻塞 2 秒一轮的扫描线程；
      - force（用户右键「重新补全标题」）：最多等 5 秒，避免和扫描线程的补标题重复扫同一批区域。
    """
    if force:
        acquired = _REFRESH_LOCK.acquire(timeout=5.0)
    else:
        acquired = _REFRESH_LOCK.acquire(blocking=False)
    if not acquired:
        return _ID_META
    try:
        return _refresh_meta_impl(min_interval, force)
    finally:
        _REFRESH_LOCK.release()


def _refresh_meta_impl(min_interval: float = 30.0, force: bool = False) -> dict:
    """
    后台静默补全标题/作者，两条路径：

    1) 每次调用扫 _META_HOT 热区（通常几 MB，0.2~0.5 秒，增量扫描路径不动）；
    2) 每 _META_FULL_INTERVAL（60 秒）或 force 时，额外对所有 ≤8MB 的小区域做一次
       全量元数据扫描（T2.5），时间预算 _META_FULL_BUDGET（2.5 秒，端到端 ≤3 秒）。
       每次都重新枚举微信进程，所以新出现的微信进程也会被扫到；预算不够时会
       轮转起始进程，保证多个 WebView 进程都能轮到。

    返回 feedId -> (作者, 标题) 缓存（即 _ID_META）。
    """
    global _ID_META_TS, _META_FULL_TS, _META_PID_ROTATE
    now = time.time()
    if not force and _ID_META and now - _ID_META_TS < min_interval:
        return _ID_META
    # 全量扫描刚刚做过（scan_once 全量分支本身会解析元数据）：不要立刻再扫一遍同样的区域，
    # 否则首扫期间会重复读 ~98% 的字节（对抗审查 C3）。
    if not force and _HOT and (now - _last_full_ts) < 10.0:
        _ID_META_TS = now
        return _ID_META
    full_due = force or now - _META_FULL_TS >= _META_FULL_INTERVAL
    # 无论是否 full_due 都设预算：_ID_META 为空时旧实现 deadline=None 会无上限扫全部区域
    # （对抗审查 C7：单次 1.36s/418MB，每 2 秒一轮可占满单核）。
    deadline = time.monotonic() + _META_FULL_BUDGET
    targets = []
    for pid, name in list_wechat_pids():
        low = name.lower()
        if low.startswith("wechatappex") or low.startswith("weixin"):
            targets.append((pid, name))
    if len(targets) > 1:
        start = _META_PID_ROTATE % len(targets)
        targets = targets[start:] + targets[:start]
        _META_PID_ROTATE = (start + 1) % len(targets)
    for pid, name in targets:
        if deadline is not None and time.monotonic() >= deadline:
            break
        handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not handle:
            continue
        try:
            regions = _meta_regions_for(handle, pid, full=full_due)
            if not regions:
                continue
            meta_hot = _scan_meta_regions(handle, regions, deadline)
            if full_due and _META_HOT.get(pid):
                # 全量扫描可能被预算截断：已有热区必须保留，避免越扫越少
                merged = {(a, s) for a, s in (_META_HOT.get(pid) or [])}
                merged.update(meta_hot)
                meta_hot = list(merged)
            if meta_hot:
                _META_HOT[pid] = meta_hot
        finally:
            k32.CloseHandle(handle)
    _ID_META_TS = now
    if full_due:
        _META_FULL_TS = now
    return _ID_META
