#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地索引：去重、状态、路径（SQLite）"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from .scanner import MediaItem

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
    media_id   TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    decode_key TEXT NOT NULL,
    title      TEXT,
    author     TEXT,
    duration   INTEGER DEFAULT 0,
    size       INTEGER DEFAULT 0,
    status     TEXT,
    path       TEXT,
    discovered REAL,
    cover_url  TEXT
);
CREATE TABLE IF NOT EXISTS ignored(
    media_id TEXT PRIMARY KEY,
    ts       REAL
)
"""

FIELDS = ("url", "decode_key", "title", "author", "duration", "size",
          "status", "path", "discovered", "cover_url")

_SELECT = ("SELECT media_id,url,decode_key,title,author,duration,size,status,"
           "path,discovered,cover_url,feed_id,error,error_kind,title_source "
           "FROM items")


def _row_to_item(row) -> MediaItem:
    """数据库行 -> MediaItem；老库补列后残留的 NULL 统一成空串。"""
    item = MediaItem(*row)
    if item.error is None:
        item.error = ""
    if item.error_kind is None:
        item.error_kind = ""
    if item.title_source is None:
        item.title_source = ""
    return item



class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """老版本索引自动补列"""
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(items)")]
        if "cover_url" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN cover_url TEXT")
            self.conn.commit()
        if "feed_id" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN feed_id TEXT")
            self.conn.commit()
        if "error" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN error TEXT")
            self.conn.commit()
        if "error_kind" not in cols:
            # v2.7：失败分类（errors.KIND_*），老库自动补列
            self.conn.execute("ALTER TABLE items ADD COLUMN error_kind TEXT")
            self.conn.commit()
        if "title_source" not in cols:
            # v2.8：标题来源（json/media/feed/cache/proto），老库自动补列
            self.conn.execute("ALTER TABLE items ADD COLUMN title_source TEXT")
            self.conn.commit()

    def add(self, item: MediaItem) -> bool:
        """返回是否是新记录"""
        with self._lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO items(media_id,url,decode_key,title,author,"
                "duration,size,status,path,discovered,cover_url,feed_id,error,"
                "error_kind,title_source) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item.media_id, item.url, item.decode_key, item.title, item.author,
                 item.duration, item.size, item.status, item.path, item.discovered,
                 item.cover_url, item.feed_id, item.error,
                 getattr(item, "error_kind", "") or "",
                 getattr(item, "title_source", "") or ""))
            self.conn.commit()
            return cur.rowcount > 0

    def update(self, media_id: str, **kw) -> None:
        if not kw:
            return
        sets = ", ".join(f"{k}=?" for k in kw)
        with self._lock:
            self.conn.execute(f"UPDATE items SET {sets} WHERE media_id=?",
                              (*kw.values(), media_id))
            self.conn.commit()

    def touch_url(self, media_id: str, url: str) -> None:
        """同一作品重新播放后地址会变，保留最新的可用地址"""
        with self._lock:
            self.conn.execute("UPDATE items SET url=? WHERE media_id=?", (url, media_id))
            self.conn.commit()

    def all(self) -> list[MediaItem]:
        with self._lock:
            rows = self.conn.execute(_SELECT + " ORDER BY discovered DESC").fetchall()
        return [_row_to_item(r) for r in rows]

    def get(self, media_id: str) -> MediaItem | None:
        with self._lock:
            r = self.conn.execute(_SELECT + " WHERE media_id=?",
                                  (media_id,)).fetchone()
        return _row_to_item(r) if r else None

    def delete(self, media_id: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM items WHERE media_id=?", (media_id,))
            self.conn.commit()

    def stats(self) -> dict:
        with self._lock:
            cur = self.conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status")
            return dict(cur.fetchall())

    # ---- 忽略名单：清掉的作品不再被扫描重新发现 ----

    def ignored_ids(self) -> set[str]:
        with self._lock:
            rows = self.conn.execute("SELECT media_id FROM ignored").fetchall()
        return {r[0] for r in rows}

    def ignore_many(self, media_ids: list[str]) -> int:
        if not media_ids:
            return 0
        now = time.time()
        with self._lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO ignored(media_id, ts) VALUES(?,?)",
                [(m, now) for m in media_ids])
            self.conn.commit()
        return len(media_ids)

    def unignore_all(self) -> int:
        with self._lock:
            cur = self.conn.execute("DELETE FROM ignored")
            self.conn.commit()
            return cur.rowcount

    def delete_many(self, media_ids: list[str]) -> int:
        if not media_ids:
            return 0
        with self._lock:
            self.conn.executemany("DELETE FROM items WHERE media_id=?", 
                                  [(m,) for m in media_ids])
            self.conn.commit()
        return len(media_ids)

    def clear_items(self) -> int:
        with self._lock:
            cur = self.conn.execute("DELETE FROM items")
            self.conn.commit()
            return cur.rowcount

    # v2.10.0 W4：这些是“还没开始/正在跑”的瞬态状态，重启后地址早已失效，直接清掉
    TRANSIENT_STATUSES = ("待下载", "排队中", "探测中", "下载中", "解密中")
    FAILED_STATUS = "失败"

    def purge_unfinished(self, keep_failed: bool = True,
                         max_failed: int = 200,
                         max_age_days: float = 14.0) -> tuple[int, int]:
        """清理启动时遗留的未完成记录，但保留最近的失败项（v2.10.0 W4）。

        * 瞬态状态（待下载/排队中/探测中/下载中/解密中）全部删除——重启后地址已失效；
        * ``失败`` 记录默认保留：最近 ``max_failed`` 条且 ``discovered`` 在
          ``max_age_days`` 天内（跨重启仍可点「重试失败项」）；``keep_failed=False``
          时失败项也一并清掉；
        * 返回 ``(deleted_transient, deleted_failed)``，方便调用方分别记录日志。

        14 天/200 条只是防数据库无限膨胀的上限；正常使用远达不到。
        """
        deleted_transient = 0
        deleted_failed = 0
        transient = tuple(self.TRANSIENT_STATUSES)
        try:
            limit = max(0, int(max_failed))
        except (TypeError, ValueError):
            limit = 200
        try:
            age_days = float(max_age_days)
        except (TypeError, ValueError):
            age_days = 14.0
        with self._lock:
            if transient:
                marks = ",".join("?" for _ in transient)
                cur = self.conn.execute(
                    f"DELETE FROM items WHERE status IN ({marks})", transient)
                deleted_transient = max(int(cur.rowcount), 0)
            if keep_failed:
                if age_days > 0:
                    cutoff = time.time() - age_days * 86400.0
                    cur = self.conn.execute(
                        "DELETE FROM items WHERE status=? "
                        "AND COALESCE(discovered, 0) < ?",
                        (self.FAILED_STATUS, cutoff))
                    deleted_failed += max(int(cur.rowcount), 0)
                # 超出条数上限时只留 discovered 最新的 limit 条
                cur = self.conn.execute(
                    "DELETE FROM items WHERE status=? AND media_id NOT IN ("
                    "  SELECT media_id FROM items WHERE status=? "
                    "  ORDER BY COALESCE(discovered, 0) DESC, rowid DESC LIMIT ?)",
                    (self.FAILED_STATUS, self.FAILED_STATUS, limit))
                deleted_failed += max(int(cur.rowcount), 0)
            else:
                cur = self.conn.execute(
                    "DELETE FROM items WHERE status=?", (self.FAILED_STATUS,))
                deleted_failed = max(int(cur.rowcount), 0)
            self.conn.commit()
        return deleted_transient, deleted_failed

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
