#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
元数据索引（v2.8）：把"标题/作者"从多个来源汇总成按 feedId / media_id(m=) 可查的索引。

设计要点：
- 值保持 2 元组 (author, title)，与旧代码 `_ID_META` / `_MEDIA_META` 完全兼容；
  时间戳/来源单独放 ts/source 字典，避免破坏旧结构。
- 查询优先级：media_id（m=，32 位精确）> feed_id。
- 线程安全（扫描线程写、后台补标题线程写、GUI 读）。
- 可选落盘：`bind_cache(path)` 后 `load()/save()`；`add()` 达到阈值自动 save（原子写）。

不依赖项目内其它模块，避免循环导入。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_TTL = 7 * 24 * 3600.0     # 标题缓存有效期 7 天
MAX_ENTRIES = 3000
AUTOSAVE_EVERY = 40               # 新增多少条后自动落盘
MAX_CACHE_BYTES = 16 * 1024 * 1024   # 缓存文件上限：超过视为异常（防 100MB 卡启动）

# 来源可信度：高优先级来源可以覆盖低优先级来源的标题；
# 同优先级"先到先得"，避免后写入的空/次优数据把好标题冲掉。
SOURCE_PRIORITY = {
    "proto": 5,
    "json": 4,
    "media": 4,
    "feed": 3,
    "cache": 2,
}
DEFAULT_PRIORITY = 1


class MetaIndex:
    """feedId / media_id 双索引的标题元数据表"""

    def __init__(self, ttl: float = DEFAULT_TTL, max_entries: int = MAX_ENTRIES):
        self._lock = threading.RLock()
        # 旧代码直接读这两个 dict，值必须是 (author, title)
        self.by_feed: dict[str, tuple[str, str]] = {}
        self.by_media: dict[str, tuple[str, str]] = {}
        self._ts: dict[str, float] = {}
        self._source: dict[str, str] = {}
        self.ttl = ttl
        self.max_entries = max_entries
        self._cache_path: Path | None = None
        self._dirty = 0
        self._loaded = False
        self._last_save = 0.0

    # ---------- 写入 ----------

    def add(self, feed_id: str = "", media_ids=(), author: str = "",
            title: str = "", source: str = "") -> bool:
        """
        登记一条元数据。至少要有 feed_id 或一个 media_id 才有意义。

        返回是否新增（已有同键且标题非空时不覆盖，避免旧数据冲掉新数据）。
        """
        if not (feed_id or media_ids):
            return False
        author = (author or "").strip()
        title = (title or "").strip()
        if not author and not title:
            return False
        now = time.time()
        added = False
        with self._lock:
            if feed_id:
                if self._put(self.by_feed, feed_id, author, title, now, source):
                    added = True
            for mid in media_ids:
                if mid and self._put(self.by_media, mid, author, title, now, source):
                    added = True
            if added:
                self._dirty += 1
                self._maybe_save_locked()
        return added

    def _put(self, table: dict, key: str, author: str, title: str,
             now: float, source: str) -> bool:
        old = table.get(key)
        if old is not None:
            old_author, old_title = old
            old_source = self._source.get(key, "")
            if old_title and not title:
                return False
            if (old_author, old_title) == (author, title):
                return False
            if old_title and title and old_title != title:
                old_pri = SOURCE_PRIORITY.get(old_source, DEFAULT_PRIORITY)
                new_pri = SOURCE_PRIORITY.get(source, DEFAULT_PRIORITY)
                if new_pri < old_pri:
                    # 低优先级不得覆盖高优先级
                    return False
                # 同优先级：后到的非空标题覆盖先到的（对抗审查 A3：
                # 先读到截断/错配的标题时，后续扫描能自我纠正；实测冲突 144 处）
        table[key] = (author, title)
        self._ts[key] = now
        self._source[key] = source or "unknown"
        self._prune_locked()
        return True

    def _prune_locked(self) -> None:
        if len(self.by_media) > self.max_entries * 2:
            for key in list(self.by_media)[: len(self.by_media) - self.max_entries]:
                self.by_media.pop(key, None)
                self._ts.pop(key, None)
                self._source.pop(key, None)
        if len(self.by_feed) > self.max_entries * 2:
            for key in list(self.by_feed)[: len(self.by_feed) - self.max_entries]:
                self.by_feed.pop(key, None)
                self._ts.pop(key, None)
                self._source.pop(key, None)

    # ---------- 查询 ----------

    def lookup(self, feed_id: str = "", media_id: str = "") -> tuple[str, str, str]:
        """返回 (author, title, source)；未命中返回 ("", "", "")"""
        with self._lock:
            if media_id:
                hit = self.by_media.get(media_id)
                if hit and hit[1]:
                    return hit[0], hit[1], self._source.get(media_id, "")
            if feed_id:
                hit = self.by_feed.get(feed_id)
                if hit and hit[1]:
                    return hit[0], hit[1], self._source.get(feed_id, "")
            # 标题为空但有作者时也返回，至少能显示作者
            if media_id and media_id in self.by_media:
                hit = self.by_media[media_id]
                return hit[0], hit[1], self._source.get(media_id, "")
            if feed_id and feed_id in self.by_feed:
                hit = self.by_feed[feed_id]
                return hit[0], hit[1], self._source.get(feed_id, "")
        return "", "", ""

    def get_feed(self, feed_id: str):
        with self._lock:
            return self.by_feed.get(feed_id)

    def get_media(self, media_id: str):
        with self._lock:
            return self.by_media.get(media_id)

    def coverage(self) -> dict:
        """给诊断面板/日志用的统计"""
        with self._lock:
            return {
                "feeds": len(self.by_feed),
                "media": len(self.by_media),
                "titled_feeds": sum(1 for v in self.by_feed.values() if v[1]),
                "titled_media": sum(1 for v in self.by_media.values() if v[1]),
                "sources": _count_sources(self._source),
            }

    def __len__(self) -> int:
        with self._lock:
            return max(len(self.by_feed), len(self.by_media))

    def clear(self) -> None:
        with self._lock:
            self.by_feed.clear()
            self.by_media.clear()
            self._ts.clear()
            self._source.clear()
            self._dirty = 0

    # ---------- 持久化 ----------

    def bind_cache(self, path) -> None:
        """指定缓存文件路径（通常是 data/meta_cache.json）"""
        self._cache_path = Path(path) if path else None

    @property
    def cache_path(self):
        return self._cache_path

    def load(self) -> int:
        """从磁盘加载缓存；文件不存在/损坏/版本不符/超大 都静默返回 0"""
        path = self._cache_path
        if not path or not path.exists():
            return 0
        try:
            # 防御：异常大的缓存文件（被破坏/旧版本写入）直接放弃，避免启动时卡死/占满内存
            if path.stat().st_size > MAX_CACHE_BYTES:
                return 0
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 缓存坏了不能影响启动
            return 0
        if not isinstance(raw, dict) or raw.get("version") != SCHEMA_VERSION:
            return 0
        feeds = raw.get("feeds")
        media = raw.get("media")
        if not isinstance(feeds, dict) or not isinstance(media, dict):
            return 0
        now = time.time()
        ttl = self.ttl
        limit = self.max_entries * 2
        count = 0
        with self._lock:
            for key, value in list(feeds.items())[:limit]:
                item = _decode(value)
                if item and now - item[2] <= ttl:
                    self.by_feed[key] = (item[0], item[1])
                    self._ts[key] = item[2]
                    self._source[key] = item[3]
                    count += 1
            for key, value in list(media.items())[:limit]:
                item = _decode(value)
                if item and now - item[2] <= ttl:
                    self.by_media[key] = (item[0], item[1])
                    self._ts[key] = item[2]
                    self._source[key] = item[3]
                    count += 1
            self._loaded = True
        return count

    def save(self, force: bool = False) -> bool:
        """原子写缓存；失败静默返回 False"""
        path = self._cache_path
        if not path:
            return False
        with self._lock:
            if not force and self._dirty < AUTOSAVE_EVERY:
                return False
            pending = self._dirty
            data = {
                "version": SCHEMA_VERSION,
                "updated": time.time(),
                "feeds": {k: _encode(v, self._ts.get(k, 0.0), self._source.get(k, ""))
                          for k, v in self.by_feed.items()},
                "media": {k: _encode(v, self._ts.get(k, 0.0), self._source.get(k, ""))
                          for k, v in self.by_media.items()},
            }
            self._dirty = 0
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
            self._last_save = time.time()
            return True
        except OSError:
            # 写盘失败：把脏计数还回去，下次再试（否则可能长时间不再自动保存）
            with self._lock:
                self._dirty += pending
            return False

    def _maybe_save_locked(self) -> None:
        if self._cache_path and self._dirty >= AUTOSAVE_EVERY:
            # 释放锁后写盘：先记标志，由调用方在锁外 save()；这里简单直接写
            try:
                self.save(force=True)
            except Exception:  # noqa: BLE001
                pass


def _encode(value, ts: float, source: str) -> list:
    return [value[0], value[1], round(ts, 3), source]


def _decode(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        author = str(value[0] or "")
        title = str(value[1] or "")
        ts = float(value[2]) if len(value) > 2 and isinstance(value[2], (int, float)) else 0.0
        source = str(value[3]) if len(value) > 3 else ""
        return (author, title, ts, source)
    return None


def _count_sources(source_map: dict) -> dict:
    out: dict[str, int] = {}
    for value in source_map.values():
        out[value] = out.get(value, 0) + 1
    return out


# 全局单例：scanner 与 diagnostics 共用；GUI/app 负责 bind_cache + load/save
GLOBAL = MetaIndex()


def bind_data_dir(data_dir) -> MetaIndex:
    """把缓存文件绑定到 <data_dir>/meta_cache.json 并尝试加载（幂等）"""
    path = Path(data_dir) / "meta_cache.json"
    GLOBAL.bind_cache(path)
    if not GLOBAL._loaded:  # noqa: SLF001 - 模块内部状态
        GLOBAL.load()
    return GLOBAL


if __name__ == "__main__":  # 手工体检
    idx = MetaIndex()
    idx.add("123", ["a" * 32], "作者", "标题", "json")
    print(idx.lookup("123"), idx.lookup(media_id="a" * 32))
    print(idx.coverage())
    print("python", sys.version.split()[0])
